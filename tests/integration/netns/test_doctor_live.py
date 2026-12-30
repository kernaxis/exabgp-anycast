"""Doctor against real namespaces: exact backend placement (T02, T03, T04), no mutation (T17)."""

import json
import subprocess
from typing import Any

import pytest

from anycast.config import ResolvedConfig
from anycast.doctor import SystemFacts, run_doctor
from anycast.doctor.report import Report, Status
from anycast.system.commands import SubprocessRunner

from ..lab.netns import run
from ..lab.site import Site


def doctor(config: ResolvedConfig) -> Report:
    return run_doctor(config, SubprocessRunner(), SystemFacts.read())


def findings(report: Report, check: str, subject: str) -> list[tuple[Status, str]]:
    return [
        (f.status, f.message) for f in report.findings if (f.check, f.subject) == (check, subject)
    ]


def test_t02_ipv4_lookalike_backends_resolve_to_their_own_namespace(site: Site) -> None:
    # Created in reverse order, so that discovery order is not the answer.
    site.namespace("c102", "10.200.59.102/24")
    site.namespace("c101", "10.200.59.101/24")
    site.namespace("c10", "10.200.59.10/24")
    config = site.config(
        {
            "a": ("10.200.100.10", "10.200.59.10"),
            "b": ("10.200.100.11", "10.200.59.101"),
            "c": ("10.200.100.12", "10.200.59.102"),
        }
    )

    report = doctor(config)

    for service, namespace in (("a", "c10 "), ("b", "c101 "), ("c", "c102 ")):
        ((status, message),) = findings(report, "backend", f"{service}/ipv4")
        assert status is Status.OK, message
        assert f" in {namespace}" in message


@pytest.mark.usefixtures("ipv6")
def test_t02_ipv6_lookalike_backends_resolve_to_their_own_namespace(site: Site) -> None:
    site.namespace("c102", "fd00:200:59::102/64")
    site.namespace("c10", "fd00:200:59::10/64")
    config = site.config({"a": ("fd00:200:100::10", "fd00:200:59:0:0:0:0:10")}, family="ipv6")

    ((status, message),) = findings(doctor(config), "backend", "a/ipv6")

    assert status is Status.OK, message
    assert " in c10 " in message


@pytest.mark.usefixtures("namespace_check")
def test_t03_aliases_merge_and_the_host_is_excluded(site: Site) -> None:
    web = site.namespace("web", "10.200.59.10/24")
    site.dir.link("web-alias", web.path)
    site.dir.link_host("default")
    config = site.config({"a": ("10.200.100.10", "10.200.59.10")})

    report = doctor(config)

    ((_, summary),) = findings(report, "netns", "discovery")
    assert summary == "1 namespaces, 1 alias files merged, host namespace excluded (default)"
    ((status, _),) = findings(report, "backend", "a/ipv4")
    assert status is Status.OK


def test_t04_absent_and_duplicated_backends_are_anomalies(site: Site) -> None:
    site.namespace("one", "10.200.59.20/24")
    site.namespace("two", "10.200.59.20/24")
    config = site.config(
        {"dup": ("10.200.100.20", "10.200.59.20"), "gone": ("10.200.100.21", "10.200.59.21")}
    )

    report = doctor(config)

    ((dup, dup_message),) = findings(report, "backend", "dup/ipv4")
    ((gone, _),) = findings(report, "backend", "gone/ipv4")
    assert (dup, gone) == (Status.ANOMALY, Status.ANOMALY)
    assert "several places" in dup_message
    assert report.exit_code == 1


@pytest.mark.usefixtures("ipv6")
def test_t04_tentative_ipv6_backend_is_not_usable(site: Site) -> None:
    site.namespace("dad", "fd00:200:59::30/64", carrier=False)
    config = site.config({"a": ("fd00:200:100::30", "fd00:200:59::30")}, family="ipv6")

    ((status, message),) = findings(doctor(config), "backend", "a/ipv6")

    assert status is Status.ANOMALY
    assert "tentative" in message or "down" in message


def test_t17_doctor_changes_nothing(site: Site) -> None:
    web = site.namespace("web", "10.200.59.10/24")
    web.ip("addr", "add", "10.200.100.10/32", "dev", "lo")
    site.namespace("other", "10.200.59.11/24")
    # onlink: the host side of the veth has no address, the route is for doctor to read only.
    route = ("10.200.100.99/32", "via", "10.200.59.10", "dev", "lo", "onlink", "proto", "200")
    run("ip", "route", "add", *route)
    try:
        config = site.config({"a": ("10.200.100.10", "10.200.59.10")})
        before = snapshot(site)

        report = doctor(config)

        assert snapshot(site) == before
        assert ("route", "10.200.100.99/32") in {(f.check, f.subject) for f in report.findings}
    finally:
        run("ip", "route", "del", "10.200.100.99/32", "proto", "200")


def snapshot(site: Site) -> dict[str, Any]:
    """What doctor could change: addresses of every interface, IPv4 routes, namespace files.

    Kernel-driven state (IPv6 duplicate address detection flags, address lifetimes, operational
    state) is left out: it changes on its own while doctor runs its probes.
    """

    def ip_json(*argv: str) -> Any:
        output = subprocess.run(argv, capture_output=True, text=True, check=True, timeout=10)
        return json.loads(output.stdout or "[]")

    def addresses(*argv: str) -> dict[str, list[str]]:
        return {
            link["ifname"]: sorted(
                f"{info['local']}/{info['prefixlen']}" for info in link.get("addr_info", [])
            )
            for link in ip_json(*argv)
        }

    state: dict[str, Any] = {
        "files": sorted(path.name for path in site.dir.path.iterdir()),
        "host-addr": addresses("ip", "-j", "addr", "show"),
        "host-route4": ip_json("ip", "-j", "-4", "route", "show", "table", "all"),
    }
    for netns in site.namespaces:
        state[netns.name] = addresses("ip", "-n", netns.name, "-j", "addr", "show")
    return state
