"""The controller cycle with a fake network, dataplane and BGP channel (T10, T11, T12, T20)."""

import logging
import time
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from anycast.bgp import CommandRejected
from anycast.config import ResolvedConfig, load_config
from anycast.config.checks import Healthcheck
from anycast.config.types import IPAddress
from anycast.cycle import Controller
from anycast.dataplane import (
    AppliedStore,
    BeforeApply,
    FamilyKey,
    Issue,
    Outcome,
    Plan,
    Problem,
    Want,
    reconcile,
)
from anycast.netns.discovery import Discovery
from anycast.netns.inventory import Inventory
from anycast.probe import Deadline, Endpoint, ProbeResult

from .dataplane.kernel import FakeKernel, Link
from .factory import base_config, write_config
from .fakes import interface, namespace

V4: FamilyKey = ("web", "ipv4")
V6: FamilyKey = ("web", "ipv6")
VIP4, VIP6 = "10.200.100.30", "fd00:200:100::30"
ANNOUNCE4 = "neighbor 192.0.2.1 announce route 10.200.100.30/32 next-hop 10.200.59.10 med 100"
WITHDRAW4 = "neighbor 192.0.2.1 withdraw route 10.200.100.30/32"
WITHDRAW6 = "neighbor 192.0.2.1 withdraw route fd00:200:100::30/128"


@dataclass
class FakeNetwork:
    """Every probe succeeds unless its address (from host or namespace) is listed as down."""

    down: set[str] = field(default_factory=set)
    backend_problems: dict[str, str] = field(default_factory=dict)
    vip_problems: dict[str, str] = field(default_factory=dict)
    routed: bool = True
    probed: list[str] = field(default_factory=list)

    def probe(self, check: Healthcheck, endpoint: Endpoint, deadline: Deadline) -> ProbeResult:
        self.probed.append(str(endpoint))
        ok = str(endpoint.ip) not in self.down
        return ProbeResult(ok, f"{endpoint}: {'open' if ok else 'refused'}", 0.0)

    def backend_path_problem(self, backend: IPAddress) -> str | None:
        return self.backend_problems.get(str(backend))

    def vip_path_problem(self, vip: IPAddress, backend: IPAddress) -> str | None:
        return self.vip_problems.get(str(vip))

    def has_route(self, ip: IPAddress) -> bool:
        return self.routed


@dataclass
class FakeBgp:
    sent: list[str] = field(default_factory=list)
    reject: bool = False

    def send(self, command: str) -> list[str]:
        if self.reject:
            raise CommandRejected(command)
        self.sent.append(command)
        return []


@dataclass
class FakeDataplane:
    """Installs exactly what is wanted, in the backends' namespace, unless told otherwise."""

    issues: dict[FamilyKey, list[Issue]] = field(default_factory=dict)
    misplace: bool = False  # VIPs end up somewhere else (T20)
    calls: list[dict[FamilyKey, Want]] = field(default_factory=list)

    def __call__(self, wants: Mapping[FamilyKey, Want], before_apply: BeforeApply) -> Outcome:
        if (revised := before_apply(Plan(issues=self.issues))) is not None:
            wants = revised
        self.calls.append(dict(wants))
        vips = [vip for key, vip in ((V4, VIP4), (V6, VIP6)) if wants[key].vip]
        backends = interface("eth0", "10.200.59.10/24", "fd00:200:59::10/64")
        loopback = interface("lo", *vips)
        if self.misplace:
            inventory = Inventory(
                host=(),
                namespaces=[
                    (namespace("web", 1), (backends,)),
                    (namespace("other", 2), (loopback,)),
                ],
            )
        else:
            inventory = Inventory(host=(), namespaces=[(namespace("web", 1), (backends, loopback))])
        return Outcome({key: list(v) for key, v in self.issues.items()}, inventory)


@pytest.fixture
def config(tmp_path: Path) -> ResolvedConfig:
    data: dict[str, Any] = base_config()
    data["routing"] = {"mode": "managed"}
    return load_config(write_config(tmp_path, data))


@pytest.fixture
def executor() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor(2) as pool:
        yield pool


@dataclass
class World:
    controller: Controller
    network: FakeNetwork
    bgp: FakeBgp
    dataplane: FakeDataplane

    def cycles(self, count: int) -> None:
        for _ in range(count):
            self.controller.cycle(self.dataplane)

    def state(self, key: FamilyKey) -> str:
        return self.controller.states[key].name


@pytest.fixture
def world(config: ResolvedConfig, executor: ThreadPoolExecutor) -> World:
    network, bgp, dataplane = FakeNetwork(), FakeBgp(), FakeDataplane()
    return World(Controller(config, network, bgp, executor), network, bgp, dataplane)


def test_announced_after_rise_successes_of_backend_and_vip(world: World) -> None:
    world.cycles(1)
    assert world.bgp.sent == []
    assert world.state(V4) == "rising"

    world.cycles(1)
    assert world.bgp.sent[0] == ANNOUNCE4
    assert len(world.bgp.sent) == 2  # both families
    assert world.state(V4) == "up"


def test_vip_is_probed_inside_its_namespace(world: World) -> None:
    world.cycles(1)
    assert "10.200.59.10 from host" in world.network.probed
    assert f"{VIP4} from web" in world.network.probed


def test_local_path_is_installed_before_the_announcement(world: World) -> None:
    world.cycles(1)
    assert world.dataplane.calls[0][V4] == Want(vip=True, route=True)
    assert world.bgp.sent == []


def test_vip_failure_prevents_announcement(world: World) -> None:
    """T10: a healthy backend is not enough."""
    world.network.down.add(VIP4)
    world.cycles(3)
    assert all("10.200.100.30/32" not in command for command in world.bgp.sent)
    assert world.state(V4) == "down"


def test_vip_only_failure_removes_managed_route_and_recovers(world: World) -> None:
    world.cycles(2)
    world.network.down.add(VIP4)
    world.cycles(1)
    assert world.state(V4) == "falling"
    assert world.dataplane.calls[-1][V4].route
    world.cycles(1)
    assert world.state(V4) == "down"
    assert world.bgp.sent[-1] == WITHDRAW4
    assert world.dataplane.calls[-1][V4] == Want(vip=True, route=False)
    assert world.state(V6) == "up"
    world.cycles(1)
    assert world.dataplane.calls[-1][V4] == Want(vip=True, route=False)
    world.network.down.remove(VIP4)
    world.cycles(1)
    assert world.state(V4) == "rising"
    world.cycles(1)
    assert world.state(V4) == "up"
    assert world.bgp.sent[-1] == ANNOUNCE4


def test_host_loopback_vip_only_failure_removes_host_vip(
    tmp_path: Path, executor: ThreadPoolExecutor
) -> None:
    data = base_config()
    data["routing"] = {"mode": "managed"}
    data["defaults"] = {"vip_target": "host"}
    data["runtime"] = {"state_dir": str(tmp_path)}
    data["services"]["web"]["ipv4"].update(backend="127.0.0.1", next_hop="self")
    data["services"]["web"]["ipv6"].update(backend="::1", next_hop="fd00:200:59::10")
    config = load_config(write_config(tmp_path, data))
    network, bgp = FakeNetwork(), FakeBgp()
    controller = Controller(config, network, bgp, executor)
    kernel = FakeKernel()
    kernel.address(None, "lo", "127.0.0.1/8")
    kernel.address(None, "lo", "::1/128")
    store = AppliedStore(tmp_path)

    def converge(wants: Mapping[FamilyKey, Want], before_apply: BeforeApply) -> Outcome:
        return reconcile(
            config,
            wants,
            kernel,
            store,
            Discovery([]),
            lambda _: True,
            before_apply=before_apply,
        )

    controller.cycle(converge)
    controller.cycle(converge)
    assert controller.states[V4].announced
    assert controller.states[V6].announced
    assert kernel.has(None, "lo", f"{VIP4}/32")
    network.down.add(VIP4)
    controller.cycle(converge)
    assert kernel.has(None, "lo", f"{VIP4}/32")
    controller.cycle(converge)
    assert WITHDRAW4 in bgp.sent
    assert not kernel.has(None, "lo", f"{VIP4}/32")
    assert kernel.has(None, "lo", f"{VIP6}/128")
    assert kernel.has(None, "lo", "127.0.0.1/8")
    controller.cycle(converge)
    assert not kernel.has(None, "lo", f"{VIP4}/32")
    network.down.remove(VIP4)
    controller.cycle(converge)
    controller.cycle(converge)
    assert controller.states[V4].announced
    assert kernel.has(None, "lo", f"{VIP4}/32")


@pytest.mark.parametrize("reject", [False, True])
def test_withdrawal_precedes_real_reconcile_removal(
    tmp_path: Path, executor: ThreadPoolExecutor, reject: bool
) -> None:
    data = base_config()
    data["routing"] = {"mode": "managed"}
    data["runtime"] = {"state_dir": str(tmp_path)}
    config = load_config(write_config(tmp_path, data))
    network, bgp = FakeNetwork(), FakeBgp()
    controller = Controller(config, network, bgp, executor)
    ns = namespace("web", 1)
    kernel = FakeKernel()
    kernel.add_namespace(ns, eth0=Link(addresses=["10.200.59.10/24", "fd00:200:59::10/64"]))
    store = AppliedStore(tmp_path)

    def converge(wants: Mapping[FamilyKey, Want], before_apply: BeforeApply) -> Outcome:
        return reconcile(
            config, wants, kernel, store, Discovery([ns]), lambda _: True, before_apply=before_apply
        )

    controller.cycle(converge)
    controller.cycle(converge)
    assert controller.states[V4].announced
    assert kernel.has(ns.fd, "lo", f"{VIP4}/32")
    kernel.links[ns.fd]["eth0"].addresses.remove("10.200.59.10/24")
    bgp.reject = reject
    mutations = len(kernel.mutations())

    def assert_withdrawn(_kernel: FakeKernel, argv: tuple[str, ...]) -> None:
        if "del" in argv and f"{VIP4}/32" in argv:
            assert WITHDRAW4 in bgp.sent, "local path removed before BGP withdrawal"

    kernel.before = assert_withdrawn
    if reject:
        with pytest.raises(CommandRejected):
            controller.cycle(converge)
        assert len(kernel.mutations()) == mutations
        assert kernel.has(ns.fd, "lo", f"{VIP4}/32")
    else:
        controller.cycle(converge)
        assert WITHDRAW4 in bgp.sent
        assert not kernel.has(ns.fd, "lo", f"{VIP4}/32")
        assert controller.states[V6].announced
        assert WITHDRAW6 not in bgp.sent


def test_misplaced_vip_is_never_probed(world: World) -> None:
    """T20: a VIP seen elsewhere than its backend's namespace is a structural error."""
    world.dataplane.misplace = True
    world.cycles(2)
    assert world.bgp.sent == []
    assert not any(probed.startswith(VIP4) for probed in world.network.probed)


def test_fall_then_immediate_cleanup(world: World) -> None:
    world.cycles(2)
    world.network.down.add("10.200.59.10")
    world.cycles(1)
    assert world.state(V4) == "falling"
    assert WITHDRAW4 not in world.bgp.sent

    calls_before = len(world.dataplane.calls)
    world.cycles(1)
    assert world.bgp.sent[-1] == WITHDRAW4
    # Converged again in the same cycle: the local path goes now, the container VIP stays (D4).
    assert len(world.dataplane.calls) == calls_before + 2
    assert world.dataplane.calls[-1][V4] == Want(vip=True, route=False)


def test_structural_error_withdraws_at_once(world: World) -> None:
    world.cycles(2)
    world.dataplane.issues[V4] = [Issue(Problem.CONFLICT, "foreign route")]
    world.cycles(1)
    assert world.bgp.sent[-1] == WITHDRAW4
    assert world.state(V4) == "down"


def test_families_are_independent(world: World) -> None:
    """T11: IPv6 down does not touch IPv4, and the other way round."""
    world.cycles(2)
    world.network.down.add("fd00:200:59::10")
    world.cycles(2)
    assert world.state(V4) == "up"
    assert world.state(V6) == "down"
    assert world.bgp.sent[-1] == WITHDRAW6
    assert WITHDRAW4 not in world.bgp.sent


def test_backend_behind_a_gateway_is_structural(world: World) -> None:
    world.network.backend_problems["10.200.59.10"] = "reached through 192.0.2.254"
    world.cycles(3)
    assert world.state(V4) == "down"
    assert world.dataplane.calls[-1][V4] == Want(vip=True, route=False)
    assert "10.200.59.10 from host" not in world.network.probed


def test_rejected_announcement_blocks_the_family(world: World) -> None:
    world.bgp.reject = True
    world.cycles(2)
    assert world.state(V4) == "blocked"
    world.bgp.reject = False
    world.cycles(3)
    assert world.bgp.sent == []


def test_rejected_withdrawal_is_fatal(world: World) -> None:
    world.cycles(2)
    world.bgp.reject = True
    world.dataplane.issues[V4] = [Issue(Problem.ERROR, "iproute2 failed")]
    with pytest.raises(CommandRejected):
        world.cycles(1)


def test_missing_fallback_route_is_reported(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="anycast")
    world.cycles(2)
    world.network.routed = False
    world.dataplane.issues[V4] = [Issue(Problem.ERROR, "iproute2 failed")]
    world.cycles(1)
    assert any(getattr(r, "event", None) == "no_fallback_route" for r in caplog.records)


def test_fail_all_and_withdraw_all(world: World) -> None:
    world.cycles(2)
    world.controller.fail_all("namespace directory unreadable")
    assert {WITHDRAW4, WITHDRAW6} <= set(world.bgp.sent)
    assert world.controller.withdraw_all() is False

    world.cycles(2)
    assert world.controller.withdraw_all() is True
    assert world.state(V4) == "down"


def test_fast_interval_during_transitions(world: World) -> None:
    assert world.controller.cycle(world.dataplane) == 1.0  # rising
    assert world.controller.cycle(world.dataplane) == 5.0  # up


def test_logs_only_on_change(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="anycast")
    world.cycles(2)
    assert [r for r in caplog.records if getattr(r, "event", None) == "check"]
    caplog.clear()
    world.cycles(3)
    assert not [r for r in caplog.records if getattr(r, "event", None) == "check"]


@dataclass
class SlowFirstNetwork(FakeNetwork):
    """The first probe takes longer than a family's whole budget; the others are instant but
    fail if their own deadline has already passed when they start."""

    first: list[bool] = field(default_factory=lambda: [True])

    def probe(self, check: Healthcheck, endpoint: Endpoint, deadline: Deadline) -> ProbeResult:
        if self.first and self.first.pop():
            time.sleep(0.35)
            return ProbeResult(False, "slow", 0.35)
        deadline.remaining()  # raises ProbeFailure once the budget is spent
        return super().probe(check, endpoint, deadline)


def test_queued_probe_gets_its_whole_budget(tmp_path: Path) -> None:
    """With fewer workers than families, a probe's deadline starts when it runs, not when it is
    queued: a slow family cannot starve the next one."""
    data: dict[str, Any] = base_config()
    data["routing"] = {"mode": "managed"}
    data["runtime"] = {"probe_concurrency": 1}
    data["services"]["web"]["healthcheck"].update(
        interval=1, fast_interval=0.5, cycle_timeout=0.3, probe_timeout=0.2
    )
    config = load_config(write_config(tmp_path, data))
    network = SlowFirstNetwork()
    with ThreadPoolExecutor(1) as pool:
        controller = Controller(config, network, FakeBgp(), pool)
        controller.cycle(FakeDataplane())

    assert controller.states[V4].name == "down"  # the slow one
    assert controller.states[V6].name == "rising"  # not starved by it


def test_progress_is_reported_during_a_cycle(config: ResolvedConfig) -> None:
    """The watchdog sees each probe result and each acknowledgement, not only whole cycles."""
    beats: list[float] = []
    with ThreadPoolExecutor(1) as pool:
        controller = Controller(
            config, FakeNetwork(), FakeBgp(), pool, progress=lambda: beats.append(time.monotonic())
        )
        controller.cycle(FakeDataplane())
        first = len(beats)
        controller.cycle(FakeDataplane())  # announces both families

    assert first >= 2  # at least once per probe phase (results may arrive together)
    assert len(beats) - first >= 2 + 2  # plus one per acknowledgement
