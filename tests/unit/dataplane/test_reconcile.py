"""Reconciliation cycles against an in-memory kernel: convergence, crashes, revalidation."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from anycast.config import ResolvedConfig, load_config
from anycast.dataplane import Applied, AppliedStore, Outcome, Problem, StateError, Want, reconcile
from anycast.dataplane.plan import FamilyKey
from anycast.netns.discovery import Discovery, PinnedNamespace
from anycast.system.commands import CommandError

from ..factory import base_config, write_config
from ..fakes import namespace
from .kernel import FakeKernel, Link

VIP, BACKEND = "10.200.100.30", "10.200.59.10"
API_VIP, API_BACKEND = "10.200.100.40", "10.200.59.40"
WEB = namespace("web", 10)
API = namespace("api", 11)
WEB4: FamilyKey = ("web", "ipv4")
API4: FamilyKey = ("api", "ipv4")
BOTH = Want(vip=True, route=True)


def _config(tmp_path: Path, *, api: bool = True, web_enabled: bool = True) -> ResolvedConfig:
    data = base_config()
    data["routing"] = {"mode": "managed"}
    data["runtime"] = {"state_dir": str(tmp_path)}
    web = data["services"]["web"]
    del web["ipv6"]
    web["enabled"] = web_enabled
    if api:
        data["services"]["api"] = {
            "healthcheck": {"scheme": "tcp", "port": 80},
            "ipv4": {"vip": API_VIP, "backend": API_BACKEND, "next_hop": "backend"},
        }
    return load_config(write_config(tmp_path, data))


def _kernel() -> FakeKernel:
    kernel = FakeKernel()
    kernel.add_namespace(WEB, eth0=Link(addresses=[f"{BACKEND}/24"]))
    kernel.add_namespace(API, eth0=Link(addresses=[f"{API_BACKEND}/24"]))
    return kernel


def _cycle(
    config: ResolvedConfig,
    kernel: FakeKernel,
    wants: dict[FamilyKey, Want],
    *,
    is_current: Callable[[PinnedNamespace], bool] = lambda _: True,
    discovery: Discovery | None = None,
) -> Outcome:
    discovery = discovery or Discovery([WEB, API])
    store = AppliedStore(Path(config.runtime.state_dir))
    return reconcile(config, wants, kernel, store, discovery, is_current)


def _snapshot(kernel: FakeKernel) -> tuple[Any, ...]:
    links = {
        key: {n: sorted(link.addresses) for n, link in v.items()} for key, v in kernel.links.items()
    }
    routes = sorted((r["dst"], r.get("gateway"), r["protocol"]) for r in kernel.routes)
    return links, routes


def test_twenty_cycles_converge_once_and_never_drift(tmp_path: Path) -> None:
    """T05: the first cycle installs, the next nineteen only read."""
    config, kernel = _config(tmp_path), _kernel()
    wants = {WEB4: BOTH, API4: Want(vip=True)}

    first = _cycle(config, kernel, wants)
    installed = _snapshot(kernel)
    mutations = len(kernel.mutations())
    for _ in range(19):
        assert _cycle(config, kernel, wants).done == []

    assert first.failed == []
    assert first.healthy(WEB4)
    assert first.healthy(API4)
    assert kernel.has(WEB.fd, "lo", f"{VIP}/32")
    assert kernel.has(API.fd, "lo", f"{API_VIP}/32")
    assert kernel.routes == [
        {"dst": f"{VIP}/32", "dev": "br0", "protocol": 200, "gateway": BACKEND}
    ]
    assert mutations == 3
    assert len(kernel.mutations()) == 3
    assert _snapshot(kernel) == installed


def test_mutations_target_the_pinned_namespace(tmp_path: Path) -> None:
    config, kernel = _config(tmp_path), _kernel()

    _cycle(config, kernel, {WEB4: Want(vip=True)})

    (add,) = kernel.mutations()
    assert add == (
        "nsenter",
        f"--net=/proc/self/fd/{WEB.fd}",
        "ip",
        "addr",
        "add",
        f"{VIP}/32",
        "dev",
        "lo",
    )


def test_applied_json_records_then_forgets(tmp_path: Path) -> None:
    config, kernel = _config(tmp_path), _kernel()
    store = AppliedStore(tmp_path)

    _cycle(config, kernel, {WEB4: BOTH})
    recorded = store.load()
    _cycle(config, kernel, {})

    assert {str(vip) for vip in recorded.vips} == {VIP}
    assert {str(prefix) for prefix in recorded.routes} == {f"{VIP}/32"}
    assert store.load() == Applied()
    assert _snapshot(kernel) == _snapshot(_kernel())


def test_removed_service_is_cleaned_up_after_restart(tmp_path: Path) -> None:
    """T16: the configuration loses `api`; its VIP is found through applied.json and removed."""
    kernel = _kernel()
    _cycle(_config(tmp_path), kernel, {WEB4: BOTH, API4: Want(vip=True)})

    outcome = _cycle(_config(tmp_path, api=False), kernel, {WEB4: BOTH})

    assert not kernel.has(API.fd, "lo", f"{API_VIP}/32")
    assert kernel.has(WEB.fd, "lo", f"{VIP}/32")
    assert [str(vip) for vip in AppliedStore(tmp_path).load().vips] == [VIP]
    assert outcome.failed == []


def test_disabled_service_is_cleaned_up(tmp_path: Path) -> None:
    kernel = _kernel()
    _cycle(_config(tmp_path), kernel, {WEB4: BOTH})

    _cycle(_config(tmp_path, web_enabled=False), kernel, {WEB4: BOTH})

    assert not kernel.has(WEB.fd, "lo", f"{VIP}/32")
    assert kernel.routes == []


def _mutation_count(tmp_path: Path) -> int:
    config, kernel = _config(tmp_path / "count"), _kernel()
    _cycle(config, kernel, {WEB4: BOTH, API4: Want(vip=True)})
    return len(kernel.mutations())


@pytest.mark.parametrize("applied_first", [False, True], ids=["before-change", "after-change"])
@pytest.mark.parametrize("victim", range(3))
def test_crash_at_any_mutation_then_restart_converges(
    tmp_path: Path, victim: int, applied_first: bool
) -> None:
    """T15: the process dies at one command, before or after the kernel applied it; the next
    cycle, from a fresh inventory, reaches the same state as an uninterrupted one."""
    (tmp_path / "count").mkdir()
    assert _mutation_count(tmp_path) == 3
    config, kernel = _config(tmp_path), _kernel()
    wants = {WEB4: BOTH, API4: Want(vip=True)}
    reference = _kernel()
    _cycle(_config(tmp_path / "count"), reference, wants)
    seen = 0

    def crash(_: FakeKernel, argv: tuple[str, ...]) -> Exception | None:
        nonlocal seen
        if "show" in argv:
            return None
        seen += 1
        if seen == victim + 1:
            raise SystemExit("killed")  # not an error the cycle handles: the process is gone
        return None

    if applied_first:
        kernel.after = crash
    else:
        kernel.before = crash
    with pytest.raises(SystemExit):
        _cycle(config, kernel, wants)
    kernel.before = kernel.after = None

    outcome = _cycle(config, kernel, wants)

    assert outcome.failed == []
    assert _snapshot(kernel) == _snapshot(reference)
    assert {str(vip) for vip in AppliedStore(tmp_path).load().vips} == {VIP, API_VIP}


def test_failed_command_marks_only_its_family(tmp_path: Path) -> None:
    config, kernel = _config(tmp_path), _kernel()

    def refuse_api(_: FakeKernel, argv: tuple[str, ...]) -> Exception | None:
        if "add" in argv and f"{API_VIP}/32" in argv:
            return CommandError("RTNETLINK answers: Operation not permitted")
        return None

    kernel.before = refuse_api
    outcome = _cycle(config, kernel, {WEB4: BOTH, API4: Want(vip=True)})

    assert outcome.healthy(WEB4)
    reasons = [issue.reason for issue in outcome.issues[API4]]
    assert {issue.problem for issue in outcome.issues[API4]} == {Problem.ERROR}
    assert "Operation not permitted" in reasons[0]
    assert "not converged" in reasons[1]  # the end-of-cycle check sees the VIP still missing
    assert len(outcome.failed) == 1


def test_recreated_namespace_is_not_changed(tmp_path: Path) -> None:
    """T06: the file now names another namespace; the pinned one is left alone."""
    config, kernel = _config(tmp_path), _kernel()

    outcome = _cycle(config, kernel, {WEB4: Want(vip=True)}, is_current=lambda ns: ns != WEB)

    assert kernel.mutations() == []
    first, *rest = outcome.issues[WEB4]
    assert "no longer names" in first.reason
    assert all("not converged" in issue.reason for issue in rest)


def test_backend_leaving_before_the_change_stops_it(tmp_path: Path) -> None:
    """T06: the backend disappears between the inventory and the mutation."""
    config, kernel = _config(tmp_path), _kernel()
    reads = 0

    def remove_backend(k: FakeKernel, argv: tuple[str, ...]) -> Exception | None:
        nonlocal reads
        if argv[:2] == ("nsenter", f"--net=/proc/self/fd/{WEB.fd}") and "show" in argv:
            reads += 1
            if reads == 2:  # the revalidation read, after the inventory read
                k.links[WEB.fd]["eth0"].addresses.clear()
        return None

    kernel.before = remove_backend
    outcome = _cycle(config, kernel, {WEB4: Want(vip=True)})

    assert kernel.mutations() == []
    assert "left" in outcome.issues[WEB4][0].reason


def test_invalid_applied_json_changes_nothing(tmp_path: Path) -> None:
    config, kernel = _config(tmp_path), _kernel()
    (tmp_path / "applied.json").write_text("{")

    with pytest.raises(StateError):
        _cycle(config, kernel, {WEB4: BOTH})

    assert kernel.mutations() == []


def test_incomplete_observation_keeps_the_record(tmp_path: Path) -> None:
    kernel = _kernel()
    _cycle(_config(tmp_path), kernel, {WEB4: BOTH, API4: Want(vip=True)})
    before = AppliedStore(tmp_path).load()
    partial = Discovery([WEB], unopened={"api": "cannot open: Permission denied"})

    outcome = _cycle(_config(tmp_path, api=False), kernel, {WEB4: BOTH}, discovery=partial)

    assert outcome.issues[WEB4][0].problem is Problem.ERROR
    assert AppliedStore(tmp_path).load() == before  # the api VIP may still be where it was


def test_failed_removal_blocks_the_family_additions(tmp_path: Path) -> None:
    """A VIP that cannot leave the wrong namespace is not added to the right one: never twice."""
    config, kernel = _config(tmp_path, api=False), _kernel()
    kernel.address(API.fd, "lo", f"{VIP}/32")  # our signature, wrong namespace

    def refuse_delete(_: FakeKernel, argv: tuple[str, ...]) -> Exception | None:
        if "del" in argv:
            return CommandError("RTNETLINK answers: Operation not permitted")
        return None

    kernel.before = refuse_delete
    outcome = _cycle(config, kernel, {WEB4: Want(vip=True)})

    assert kernel.has(API.fd, "lo", f"{VIP}/32")
    assert not kernel.has(WEB.fd, "lo", f"{VIP}/32")
    assert not outcome.healthy(WEB4)


def test_backend_lost_after_the_change_is_reported(tmp_path: Path) -> None:
    """The outcome reflects the state observed after the mutations, not the one before."""
    config, kernel = _config(tmp_path, api=False), _kernel()
    reads = 0

    def lose_backend_after_add(k: FakeKernel, argv: tuple[str, ...]) -> Exception | None:
        nonlocal reads
        if argv[:2] == ("nsenter", f"--net=/proc/self/fd/{WEB.fd}") and "show" in argv:
            reads += 1
            if reads == 4:  # inventory, pre-check, post-check, then the final observation
                k.links[WEB.fd]["eth0"].addresses.clear()
        return None

    kernel.before = lose_backend_after_add
    outcome = _cycle(config, kernel, {WEB4: Want(vip=True)})

    assert outcome.failed == []
    assert not outcome.healthy(WEB4)


def test_namespace_unreadable_after_the_change_is_reported(tmp_path: Path) -> None:
    config, kernel = _config(tmp_path, api=False), _kernel()
    reads = 0

    def vanish(k: FakeKernel, argv: tuple[str, ...]) -> Exception | None:
        nonlocal reads
        if argv[:2] == ("nsenter", f"--net=/proc/self/fd/{API.fd}") and "show" in argv:
            reads += 1
            if reads == 2:  # the final observation
                return CommandError("nsenter: namespace gone")
        return None

    kernel.before = vanish
    outcome = _cycle(config, kernel, {WEB4: Want(vip=True)})

    assert kernel.has(WEB.fd, "lo", f"{VIP}/32")
    assert not outcome.healthy(WEB4)
