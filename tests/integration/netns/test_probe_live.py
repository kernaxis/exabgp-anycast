"""Probes through real namespaces: the socket lives where the VIP must be (T09, T10, T20)."""

import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from ipaddress import ip_address

import pytest

from anycast.config.checks import DnsCheck, HttpCheck, TcpCheck
from anycast.netns.discovery import PinnedNamespace, discover
from anycast.netns.iproute import Iproute
from anycast.probe import Deadline, Endpoint, probe
from anycast.probe.paths import backend_path_problem
from anycast.system.commands import SubprocessRunner

from ..lab.netns import Netns, run
from ..lab.site import Site

VIP, BACKEND = "10.200.100.10", "10.200.59.10"
PORT = 8080

# A one-file server run inside a namespace: prints "ready" once listening.
_SERVER = r"""
import socket, sys
import dns.message, dns.rrset
kind, host, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
family = socket.AF_INET6 if ":" in host else socket.AF_INET
if kind == "http":
    server = socket.create_server((host, port), family=family)
    print("ready", flush=True)
    while True:
        conn, _ = server.accept()
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        conn.close()
else:
    server = socket.socket(family, socket.SOCK_DGRAM)
    server.bind((host, port))
    print("ready", flush=True)
    while True:
        wire, peer = server.recvfrom(65535)
        query = dns.message.from_wire(wire)
        reply = dns.message.make_response(query)
        reply.answer.append(dns.rrset.from_text(query.question[0].name, 60, "IN", "A", "192.0.2.7"))
        server.sendto(reply.to_wire(), peer)
"""


@contextmanager
def serving(netns: Netns | None, kind: str, host: str, port: int = PORT) -> Iterator[None]:
    """`kind` ("http" or "dns") listening on host:port inside `netns` (the host when None)."""
    prefix = ["ip", "netns", "exec", netns.name] if netns is not None else []
    process = subprocess.Popen(
        [*prefix, sys.executable, "-c", _SERVER, kind, host, str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "ready"
        yield
    finally:
        process.kill()
        process.wait(timeout=10)


@contextmanager
def pinned(site: Site, name: str) -> Iterator[PinnedNamespace]:
    with discover(site.dir.path) as discovery:
        (namespace,) = [ns for ns in discovery.namespaces if name in ns.names]
        yield namespace


def http_check() -> HttpCheck:
    return HttpCheck(scheme="http", port=PORT, host="svc.test")


def test_vip_probed_inside_its_namespace(site: Site) -> None:
    web = site.namespace("web", f"{BACKEND}/24")
    web.ip("addr", "add", f"{VIP}/32", "dev", "lo")

    with serving(web, "http", VIP), pinned(site, "web") as namespace:
        http = probe(http_check(), Endpoint(ip_address(VIP), namespace), Deadline(5))
        tcp = probe(
            TcpCheck(scheme="tcp", port=PORT), Endpoint(ip_address(VIP), namespace), Deadline(5)
        )

    assert http.ok, http.detail
    assert tcp.ok, tcp.detail
    assert "from web" in http.detail


def test_dns_over_udp_inside_a_namespace(site: Site) -> None:
    web = site.namespace("web", f"{BACKEND}/24")
    web.ip("addr", "add", f"{VIP}/32", "dev", "lo")
    check = DnsCheck.model_validate(
        {
            "scheme": "dns",
            "port": 5353,
            "dns": {"name": "a.test", "expected_answers": ["192.0.2.7"]},
        }
    )

    with serving(web, "dns", VIP, 5353), pinned(site, "web") as namespace:
        result = probe(check, Endpoint(ip_address(VIP), namespace), Deadline(5))

    assert result.ok, result.detail


def test_t10_vip_installed_in_another_namespace_fails(site: Site) -> None:
    """The service answers on the VIP, but in the wrong namespace: the probe must fail."""
    site.namespace("web", f"{BACKEND}/24")
    other = site.namespace("other", "10.200.59.11/24")
    other.ip("addr", "add", f"{VIP}/32", "dev", "lo")

    with serving(other, "http", VIP), pinned(site, "web") as namespace:
        result = probe(http_check(), Endpoint(ip_address(VIP), namespace), Deadline(5))

    assert not result.ok
    assert "from web" in result.detail


def test_t20_no_fallback_to_the_host_or_global_routing(site: Site) -> None:
    """The VIP answers on the host itself; probed from the container, it must still fail."""
    site.namespace("web", f"{BACKEND}/24", host_cidr="10.200.59.1/24")
    run("ip", "addr", "add", f"{VIP}/32", "dev", "lo")
    try:
        with serving(None, "http", VIP), pinned(site, "web") as namespace:
            from_container = probe(http_check(), Endpoint(ip_address(VIP), namespace), Deadline(5))
            from_host = probe(http_check(), Endpoint(ip_address(VIP)), Deadline(5))
    finally:
        run("ip", "addr", "del", f"{VIP}/32", "dev", "lo")

    assert from_host.ok, from_host.detail  # the server is there...
    assert not from_container.ok  # ...but not where the VIP must be


def test_backend_probed_directly_from_the_host(site: Site) -> None:
    web = site.namespace("web", f"{BACKEND}/24", host_cidr="10.200.59.1/24")

    with serving(web, "http", BACKEND):
        problem = backend_path_problem(Iproute(SubprocessRunner()), ip_address(BACKEND))
        result = probe(http_check(), Endpoint(ip_address(BACKEND)), Deadline(5))

    assert problem is None
    assert result.ok, result.detail


@pytest.mark.usefixtures("ipv6")
def test_ipv6_vip_probed_inside_its_namespace(site: Site) -> None:
    web = site.namespace("web", "fd00:200:59::10/64")
    web.ip("addr", "add", "fd00:200:100::10/128", "dev", "lo")

    with serving(web, "http", "fd00:200:100::10"), pinned(site, "web") as namespace:
        result = probe(
            http_check(), Endpoint(ip_address("fd00:200:100::10"), namespace), Deadline(5)
        )

    assert result.ok, result.detail
