"""Reconciliation against real namespaces and the host routing table (T04-T08, T15, T16)."""

import json
import subprocess
from collections.abc import Sequence
from ipaddress import ip_network
from pathlib import Path
from typing import Any

import pytest

from anycast.config import ResolvedConfig
from anycast.dataplane import AppliedStore, Outcome, Problem, Want, run_cycle
from anycast.dataplane.plan import FamilyKey
from anycast.doctor import SystemFacts, run_doctor
from anycast.doctor.report import Status
from anycast.system.commands import DEFAULT_TIMEOUT_SECONDS, CommandResult, SubprocessRunner

from ..lab.netns import Netns, run
from ..lab.site import Site

VIP, BACKEND = "10.200.100.10", "10.200.59.10"
LOOKALIKE = "10.200.59.102"
HOST_SIDE = "10.200.59.1/24"
BOTH = Want(vip=True, route=True)


def cycle(config: ResolvedConfig, wants: dict[FamilyKey, Want]) -> Outcome:
    store = AppliedStore(Path(config.runtime.state_dir))
    return run_cycle(config, wants, SubprocessRunner(), store)


def wanted(config: ResolvedConfig, want: Want = BOTH) -> dict[FamilyKey, Want]:
    return {(entry.service, entry.family): want for entry in config.active_families()}


def lo_addresses(netns: Netns | None) -> list[str]:
    argv = ("ip", "-j", "addr", "show", "dev", "lo")
    output = netns.ip(*argv[1:]) if netns is not None else run(*argv)
    return sorted(
        f"{info['local']}/{info['prefixlen']}"
        for link in json.loads(output)
        for info in link["addr_info"]
        if not info["local"].startswith(("127.", "::1"))
    )


def routes_to(prefix: str) -> list[dict[str, Any]]:
    flag = "-6" if ":" in prefix else "-4"
    network = ip_network(prefix)
    found = json.loads(run("ip", "-N", "-j", flag, "route", "show", "table", "main"))
    return [r for r in found if r["dst"] != "default" and ip_network(r["dst"]) == network]


def test_t04_t05_vip_moved_from_lookalike_and_stable_for_twenty_cycles(site: Site) -> None:
    """Exact address matching: our VIP next to the .102 backend moves to .10, then nothing
    changes for the next nineteen cycles."""
    lookalike = site.namespace("c102", f"{LOOKALIKE}/24")
    web = site.namespace("c10", f"{BACKEND}/24", host_cidr=HOST_SIDE)
    lookalike.ip("addr", "add", f"{VIP}/32", "dev", "lo")
    config = site.config({"web": (VIP, BACKEND)})

    first = cycle(config, wanted(config))
    state = (lo_addresses(web), lo_addresses(lookalike), routes_to(f"{VIP}/32"))
    later = [cycle(config, wanted(config)) for _ in range(19)]

    assert first.failed == []
    assert first.healthy(("web", "ipv4"))
    assert state[0] == [f"{VIP}/32"]
    assert state[1] == []
    assert [(r["gateway"], int(r["protocol"])) for r in state[2]] == [(BACKEND, 200)]
    assert all(outcome.done == [] for outcome in later)
    assert (lo_addresses(web), lo_addresses(lookalike), routes_to(f"{VIP}/32")) == state


@pytest.mark.usefixtures("ipv6", "namespace_check")
def test_t05_ipv6_container_vip(site: Site) -> None:
    web = site.namespace("c10", "fd00:200:59::10/64", host_cidr="fd00:200:59::1/64")
    site.namespace("c102", "fd00:200:59::102/64")
    config = site.config({"web": ("fd00:200:100::10", "fd00:200:59::10")}, family="ipv6")

    outcome = cycle(config, wanted(config))
    again = cycle(config, wanted(config))

    assert outcome.failed == []
    assert lo_addresses(web) == ["fd00:200:100::10/128"]
    assert [r["gateway"] for r in routes_to("fd00:200:100::10/128")] == ["fd00:200:59::10"]
    assert again.done == []


@pytest.mark.usefixtures("ipv6")
def test_ipv6_route_removal_spares_a_foreign_route_to_the_same_gateway(site: Site) -> None:
    """Same prefix, gateway and device, better metric, another protocol: Linux 4.4 deletes it
    first if the deletion relies on `proto` alone. The deletion names the metric too."""
    site.namespace("c10", "fd00:200:59::10/64", host_cidr="fd00:200:59::1/64")
    config = site.config({"web": ("fd00:200:100::10", "fd00:200:59::10")}, family="ipv6")
    prefix = "fd00:200:100::10/128"
    cycle(config, wanted(config))
    run("ip", "-6", "route", "add", prefix, "via", "fd00:200:59::10", "metric", "100", "proto",
        "static", "table", "main")  # fmt: skip

    outcome = cycle(config, {})

    assert outcome.failed == []
    # `ip -N -j` prints the protocol as a string of digits: 4 is static.
    assert [(r["protocol"], r.get("metric")) for r in routes_to(prefix)] == [("4", 100)]


def test_t04_foreign_vip_is_a_conflict_and_left_alone(site: Site) -> None:
    web = site.namespace("c10", f"{BACKEND}/24", host_cidr=HOST_SIDE)
    other = site.namespace("other", "10.200.59.20/24")
    other.ip("addr", "add", f"{VIP}/24", "dev", "lo")  # same address, not our signature
    config = site.config({"web": (VIP, BACKEND)})

    outcome = cycle(config, wanted(config))

    assert lo_addresses(other) == [f"{VIP}/24"]
    assert lo_addresses(web) == []
    assert Problem.CONFLICT in [issue.problem for issue in outcome.issues[("web", "ipv4")]]


def test_t06_recreated_container_gets_the_vip_and_vanished_one_is_an_error(site: Site) -> None:
    web = site.namespace("web", f"{BACKEND}/24", host_cidr=HOST_SIDE)
    config = site.config({"web": (VIP, BACKEND)})
    cycle(config, wanted(config, Want(vip=True)))
    assert lo_addresses(web) == [f"{VIP}/32"]

    # The container is recreated: same file name, new namespace, VIP gone with the old one.
    site.dir.close()
    web.delete()
    site.namespaces.remove(web)
    recreated = site.namespace("web", f"{BACKEND}/24", host_cidr=HOST_SIDE)
    outcome = cycle(config, wanted(config, Want(vip=True)))

    assert outcome.failed == []
    assert lo_addresses(recreated) == [f"{VIP}/32"]

    # The container disappears: the backend is absent, the family is in error.
    site.dir.close()
    recreated.delete()
    gone = cycle(config, wanted(config, Want(vip=True)))
    assert [issue.problem for issue in gone.issues[("web", "ipv4")]] == [Problem.ERROR]


def test_t07_foreign_route_conflicts_and_host_vip_has_no_route(site: Site) -> None:
    site.namespace("c10", f"{BACKEND}/24", host_cidr=HOST_SIDE)
    run("ip", "route", "add", f"{VIP}/32", "via", BACKEND, "proto", "static")
    config = site.config({"web": (VIP, BACKEND)})

    outcome = cycle(config, wanted(config))

    (route,) = routes_to(f"{VIP}/32")
    assert int(route["protocol"]) == 4  # RTPROT_STATIC, untouched (`ip -j` prints a string)
    assert Problem.CONFLICT in [issue.problem for issue in outcome.issues[("web", "ipv4")]]

    run("ip", "route", "del", f"{VIP}/32", "proto", "static")
    host_backend = "10.200.59.1"  # the host side of the veth is the host-target backend
    host_config = site.config({"web": (VIP, host_backend)}, target="host")
    host = cycle(host_config, wanted(host_config))
    try:
        assert host.failed == []
        assert f"{VIP}/32" in lo_addresses(None)
        assert routes_to(f"{VIP}/32") == []
    finally:
        cycle(host_config, {})
    assert f"{VIP}/32" not in lo_addresses(None)


def test_t08_external_mode_never_touches_a_route(site: Site) -> None:
    web = site.namespace("c10", f"{BACKEND}/24", host_cidr=HOST_SIDE)
    config = site.config({"web": (VIP, BACKEND)}, mode="external")
    before = run("ip", "-j", "-4", "route", "show", "table", "all")

    outcome = cycle(config, wanted(config))
    cycle(config, {})
    after = run("ip", "-j", "-4", "route", "show", "table", "all")

    assert outcome.healthy(("web", "ipv4"))
    assert [type(action).__name__ for action in outcome.done] == ["AddVip"]
    assert before == after
    assert lo_addresses(web) == []


class CrashingRunner(SubprocessRunner):
    """Dies (SystemExit) right after the n-th change reached the kernel."""

    def __init__(self, crash_after: int) -> None:
        self.remaining = crash_after

    def run(
        self,
        argv: Sequence[str],
        *,
        pass_fds: Sequence[int] = (),
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> CommandResult:
        result = super().run(argv, pass_fds=pass_fds, timeout=timeout)
        if "show" not in argv:
            self.remaining -= 1
            if self.remaining == 0:
                raise SystemExit("killed")
        return result


@pytest.mark.parametrize("crash_after", [1, 2])
def test_t15_crash_after_a_change_then_restart_converges(site: Site, crash_after: int) -> None:
    lookalike = site.namespace("c102", f"{LOOKALIKE}/24")
    web = site.namespace("c10", f"{BACKEND}/24", host_cidr=HOST_SIDE)
    lookalike.ip("addr", "add", f"{VIP}/32", "dev", "lo")
    config = site.config({"web": (VIP, BACKEND)})
    store = AppliedStore(Path(config.runtime.state_dir))

    with pytest.raises(SystemExit):
        run_cycle(config, wanted(config), CrashingRunner(crash_after), store)
    outcome = cycle(config, wanted(config))

    assert outcome.failed == []
    assert lo_addresses(web) == [f"{VIP}/32"]
    assert lo_addresses(lookalike) == []
    assert len(routes_to(f"{VIP}/32")) == 1


def test_t16_disabled_then_removed_services_are_cleaned_up(site: Site) -> None:
    web = site.namespace("web", f"{BACKEND}/24", host_cidr=HOST_SIDE)
    api = site.namespace("api", "10.200.59.40/24", host_cidr="10.200.59.41/24")
    services = {"web": (VIP, BACKEND), "api": ("10.200.100.40", "10.200.59.40")}
    config = site.config(services)
    cycle(config, wanted(config))
    assert lo_addresses(api) == ["10.200.100.40/32"]

    disabled = site.config(services, disabled=("web",))
    cycle(disabled, wanted(disabled))
    removed = site.config({"web": (VIP, BACKEND)}, disabled=("web",))
    cycle(removed, wanted(removed))

    assert lo_addresses(web) == []
    assert lo_addresses(api) == []
    assert routes_to(f"{VIP}/32") == []
    assert routes_to("10.200.100.40/32") == []
    assert json.loads(Path(config.runtime.state_dir, "applied.json").read_text()) == {
        "version": 1,
        "vips": [],
        "routes": [],
    }


def test_doctor_agrees_with_a_converged_dataplane(site: Site) -> None:
    site.namespace("c10", f"{BACKEND}/24", host_cidr=HOST_SIDE)
    config = site.config({"web": (VIP, BACKEND)})
    cycle(config, wanted(config))

    report = run_doctor(config, SubprocessRunner(), SystemFacts.read())

    statuses = {(f.check, f.status) for f in report.findings if f.subject in ("web/ipv4", VIP)}
    dataplane = {(check, status) for check, status in statuses if check != "probe"}
    assert dataplane == {("backend", Status.OK), ("vip", Status.OK), ("route", Status.OK)}
    assert ("probe", Status.ANOMALY) in statuses  # converged, but nothing listens in the lab


def test_no_lab_namespace_survives(site: Site) -> None:
    """Guard for the fixtures above: the lab leaves no namespace behind."""
    site.namespace("probe", f"{BACKEND}/24")
    names = subprocess.run(["ip", "netns", "list"], capture_output=True, text=True, check=True)
    assert "anyc-probe" in names.stdout
