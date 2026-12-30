"""Doctor's judgement of fabricated live states, and its read-only contract (T17)."""

import errno
import json
import os
from ipaddress import ip_address, ip_network
from pathlib import Path

import pytest

from anycast import doctor
from anycast.config import ResolvedConfig, load_config
from anycast.dataplane import Applied
from anycast.doctor import SystemFacts, diagnose, run_doctor
from anycast.doctor.report import Finding, Status
from anycast.netns.discovery import Discovery, NetnsId, PinnedNamespace, TypeCheck
from anycast.netns.inventory import Inventory
from anycast.netns.iproute import Interface, Route
from anycast.system.procfs import Mount

from ..factory import base_config, write_config
from ..fakes import FakeRunner, interface, namespace

VIP = "10.200.100.30"
BACKEND = "10.200.59.10"
WEB = namespace("web", 10)
OTHER = namespace("other", 11)
LO = interface("lo", "127.0.0.1/8")


def _config(tmp_path: Path, *, mode: str = "managed", target: str = "container") -> ResolvedConfig:
    data = base_config()
    data["routing"] = {"mode": mode}
    data["defaults"]["vip_target"] = target
    del data["services"]["web"]["ipv6"]
    return load_config(write_config(tmp_path, data))


def _route(gateway: str | None = BACKEND, protocol: int = 200, dst: str = VIP) -> Route:
    return Route(
        ip_network(dst),
        ip_address(gateway) if gateway else None,
        "br0",
        protocol,
    )


def _diagnose(
    config: ResolvedConfig,
    *namespaces: tuple[PinnedNamespace, tuple[Interface, ...]],
    host: tuple[Interface, ...] = (LO,),
    routes: tuple[Route, ...] = (),
) -> dict[tuple[str, str], list[Finding]]:
    inventory = Inventory(host=host, namespaces=list(namespaces))
    discovery = Discovery([ns for ns, _ in namespaces])
    grouped: dict[tuple[str, str], list[Finding]] = {}
    for finding in diagnose(config, discovery, inventory, list(routes)):
        grouped.setdefault((finding.check, finding.subject), []).append(finding)
    return grouped


def _statuses(findings: dict[tuple[str, str], list[Finding]], check: str) -> list[Status]:
    return [finding.status for finding in findings.get((check, "web/ipv4"), [])]


def test_conforming_managed_container_family(tmp_path: Path) -> None:
    findings = _diagnose(
        _config(tmp_path),
        (WEB, (interface("lo", f"{VIP}/32"), interface("eth0", f"{BACKEND}/24"))),
        routes=(_route(),),
    )

    assert _statuses(findings, "backend") == [Status.OK]
    assert _statuses(findings, "vip") == [Status.OK]
    assert _statuses(findings, "route") == [Status.OK]


def test_vip_and_route_absent_are_information(tmp_path: Path) -> None:
    findings = _diagnose(_config(tmp_path), (WEB, (interface("eth0", f"{BACKEND}/24"),)))

    assert _statuses(findings, "vip") == [Status.INFO]
    assert _statuses(findings, "route") == [Status.INFO]


def test_vip_installed_elsewhere_is_an_anomaly(tmp_path: Path) -> None:
    """The legacy incident: VIP in the namespace of a look-alike backend (.102 for .10)."""
    findings = _diagnose(
        _config(tmp_path),
        (WEB, (interface("eth0", f"{BACKEND}/24"),)),
        (OTHER, (interface("lo", f"{VIP}/32"), interface("eth0", "10.200.59.102/24"))),
    )

    assert sorted(_statuses(findings, "vip")) == [Status.ANOMALY, Status.INFO]
    message = findings[("vip", "web/ipv4")][0].message
    assert "other" in message


@pytest.mark.parametrize(
    "placed",
    [interface("eth0", f"{VIP}/32"), interface("lo", f"{VIP}/24")],
    ids=["not-on-lo", "wrong-prefix"],
)
def test_vip_with_wrong_attributes_is_an_anomaly(tmp_path: Path, placed: Interface) -> None:
    findings = _diagnose(_config(tmp_path), (WEB, (placed, interface("eth1", f"{BACKEND}/24"))))

    assert _statuses(findings, "vip") == [Status.ANOMALY]


def test_vip_without_placed_backend_is_an_anomaly(tmp_path: Path) -> None:
    findings = _diagnose(_config(tmp_path), (WEB, (interface("lo", f"{VIP}/32"),)))

    assert _statuses(findings, "backend") == [Status.ANOMALY]
    assert _statuses(findings, "vip") == [Status.ANOMALY]


def test_ambiguous_backend_is_reported_with_both_places(tmp_path: Path) -> None:
    findings = _diagnose(
        _config(tmp_path),
        (WEB, (interface("eth0", f"{BACKEND}/24"),)),
        (OTHER, (interface("eth0", f"{BACKEND}/24"),)),
    )

    (backend,) = findings[("backend", "web/ipv4")]
    assert backend.status is Status.ANOMALY
    assert "web" in backend.message
    assert "other" in backend.message


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        (_route(protocol=4), Status.ANOMALY),  # foreign route in the way
        (_route(gateway="10.200.59.99"), Status.ANOMALY),  # ours, wrong gateway
    ],
    ids=["foreign", "wrong-gateway"],
)
def test_managed_route_conflicts(tmp_path: Path, route: Route, expected: Status) -> None:
    findings = _diagnose(
        _config(tmp_path), (WEB, (interface("eth0", f"{BACKEND}/24"),)), routes=(route,)
    )

    assert _statuses(findings, "route") == [expected]


def test_external_mode_never_owns_a_route(tmp_path: Path) -> None:
    config = _config(tmp_path, mode="external")
    web = (WEB, (interface("eth0", f"{BACKEND}/24"),))

    foreign = _diagnose(config, web, routes=(_route(protocol=12),))
    ours = _diagnose(config, web, routes=(_route(),))
    none = _diagnose(config, web)

    assert _statuses(foreign, "route") == [Status.INFO]
    assert _statuses(ours, "route") == [Status.ANOMALY]
    assert _statuses(none, "route") == []


def test_host_target(tmp_path: Path) -> None:
    findings = _diagnose(
        _config(tmp_path, target="host"),
        host=(interface("lo", "127.0.0.1/8", f"{VIP}/32"), interface("eth0", f"{BACKEND}/24")),
        routes=(_route(protocol=200),),
    )

    assert _statuses(findings, "backend") == [Status.OK]
    assert _statuses(findings, "vip") == [Status.OK]
    assert _statuses(findings, "route") == [Status.ANOMALY]  # a host VIP needs no route


def test_route_with_our_protocol_and_no_vip_is_an_anomaly(tmp_path: Path) -> None:
    findings = _diagnose(
        _config(tmp_path),
        (WEB, (interface("eth0", f"{BACKEND}/24"),)),
        routes=(_route(dst="10.200.100.99"),),
    )

    (stale,) = findings[("route", "10.200.100.99/32")]
    assert stale.status is Status.ANOMALY


def test_discovery_summary_and_skipped_files(tmp_path: Path) -> None:
    config = _config(tmp_path)
    inventory = Inventory(host=(LO,), unreadable={"gone": "vanished"})
    discovery = Discovery(
        [namespace("web", 10, "web-alias")],
        host_aliases=["default"],
        skipped={"x": "not a ns"},
        unopened={"locked": "cannot open: Permission denied"},
    )

    findings = diagnose(config, discovery, inventory, [])

    summary = findings[0]
    assert (
        summary.message == "1 namespaces, 1 alias files merged, host namespace excluded (default)"
    )
    assert ("netns", Status.INFO, "x") in [(f.check, f.status, f.subject) for f in findings]
    assert ("netns", Status.ERROR, "gone") in [(f.check, f.status, f.subject) for f in findings]
    assert ("netns", Status.ERROR, "locked") in [(f.check, f.status, f.subject) for f in findings]


def test_run_doctor_only_issues_read_commands(tmp_path: Path) -> None:
    """T17: every command doctor runs is an `ip ... show`, in the host or through nsenter."""
    data = base_config()
    data["runtime"] = {"namespace_dir": str(tmp_path), "state_dir": str(tmp_path)}
    config = load_config(write_config(tmp_path, data))
    runner = FakeRunner(lambda _: "[]")
    facts = SystemFacts((1 << 12) | (1 << 21), [Mount("/", ("master:1",), "ext4")])

    report = run_doctor(config, runner, facts, host=NetnsId(4, 1))

    for argv, _ in runner.calls:
        ip_argv = argv[2:] if argv[0] == "nsenter" else argv
        assert ip_argv[0] == "ip"
        assert "show" in ip_argv
        assert not {"add", "del", "delete", "replace", "change", "flush", "set"} & set(ip_argv)
    assert len(runner.calls) == 3  # host addresses, IPv4 routes, IPv6 routes
    checks = {(f.check, f.status) for f in report.findings}
    assert ("bgp", Status.NOT_CHECKED) in checks
    assert report.exit_code == 1  # backends are absent from the empty inventory
    assert json.loads(report.to_json())["site"] == "test"


def test_namespaces_are_not_inspected_when_they_cannot_be_told_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = base_config()
    data["runtime"] = {"namespace_dir": str(tmp_path), "state_dir": str(tmp_path)}
    config = load_config(write_config(tmp_path, data))
    runner = FakeRunner(lambda _: "[]")

    def refused() -> TypeCheck:
        raise OSError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr(doctor, "type_check", refused)

    report = run_doctor(config, runner, SystemFacts(0, []), host=NetnsId(4, 1))

    assert ("kernel", Status.ERROR) in {(f.check, f.status) for f in report.findings}
    assert runner.calls == []
    assert report.exit_code == 3


def test_doctor_discovers_with_the_detected_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux 4.4: the setns fallback, reported as such; plain files are still skipped."""
    data = base_config()
    data["runtime"] = {"namespace_dir": str(tmp_path / "netns"), "state_dir": str(tmp_path)}
    (tmp_path / "netns").mkdir()
    (tmp_path / "netns" / "regular").write_text("")
    config = load_config(write_config(tmp_path, data))
    monkeypatch.setattr(doctor, "type_check", lambda: TypeCheck.SETNS)

    report = run_doctor(config, FakeRunner(lambda _: "[]"), SystemFacts(0, []), NetnsId(4, 1))

    statuses = {(f.check, f.subject): f for f in report.findings}
    kernel = next(f for f in report.findings if f.check == "kernel")
    assert kernel.status is Status.INFO
    assert "setns" in kernel.message
    assert statuses[("netns", "regular")].message == "ignored: not a network namespace"


def test_unlistable_namespace_dir_is_an_environment_error(tmp_path: Path) -> None:
    data = base_config()
    data["runtime"] = {"namespace_dir": str(tmp_path / "absent")}
    config = load_config(write_config(tmp_path, data))
    facts = SystemFacts((1 << 12) | (1 << 21), [])

    report = run_doctor(config, FakeRunner(lambda _: "[]"), facts, host=NetnsId(4, 1))

    assert report.exit_code == 3


def test_vip_of_a_disabled_service_is_a_leftover(tmp_path: Path) -> None:
    data = base_config()
    data["services"]["web"]["enabled"] = False
    config = load_config(write_config(tmp_path, data))

    findings = _diagnose(config, (WEB, (interface("lo", f"{VIP}/32"),)))

    (leftover,) = findings[("vip", VIP)]
    assert leftover.status is Status.ANOMALY
    assert "removed at the next cycle" in leftover.message


def test_resources_of_a_removed_service_are_found_through_applied(tmp_path: Path) -> None:
    gone = "10.200.100.40"
    applied = Applied(frozenset({ip_address(gone)}), frozenset({ip_network(f"{gone}/32")}))
    inventory = Inventory(host=(LO,), namespaces=[(OTHER, (interface("lo", f"{gone}/32"),))])
    routes = [_route(dst=gone, gateway="10.200.59.40")]
    config = _config(tmp_path)

    remembered = diagnose(config, Discovery([OTHER]), inventory, routes, applied)
    forgotten = diagnose(config, Discovery([OTHER]), inventory, routes)

    def about(findings: list[Finding]) -> list[str]:
        return [f.message for f in findings if f.subject in (gone, f"{gone}/32")]

    assert len(about(remembered)) == 2
    assert all("removed at the next cycle" in message for message in about(remembered))
    assert about(forgotten) == [
        "protocol 200 towards a prefix the controller does not own: never deleted "
        "(stale, or another tool uses this protocol number)"
    ]


def test_invalid_applied_json_is_an_environment_error(tmp_path: Path) -> None:
    data = base_config()
    data["runtime"] = {"namespace_dir": str(tmp_path), "state_dir": str(tmp_path)}
    config = load_config(write_config(tmp_path, data))
    (tmp_path / "applied.json").write_text("{")
    facts = SystemFacts((1 << 12) | (1 << 21), [Mount("/", ("master:1",), "ext4")])

    report = run_doctor(config, FakeRunner(lambda _: "[]"), facts, host=NetnsId(4, 1))

    states = [f for f in report.findings if f.check == "state" and f.status is Status.ERROR]
    assert len(states) == 1
    assert report.exit_code == 3
    assert all(f.check != "ownership" for f in report.findings)  # judged, not "not_checked"
