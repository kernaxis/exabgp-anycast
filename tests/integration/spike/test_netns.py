"""Namespace mechanics behind ADR-0005 (pinned fd) and ADR-0007 (sockets in a netns)."""

import json
import os
import socket
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from ..lab.netns import Netns, identity, socket_in_netns
from ..lab.wait import wait_until

VIP = "10.200.100.30"
PORT = 8080
LISTENER = "import socket, time\nserver = socket.create_server(('0.0.0.0', 8080))\ntime.sleep(60)\n"


@pytest.fixture
def netns() -> Iterator[Netns]:
    namespace = Netns("anycast-spike")
    try:
        yield namespace
    finally:
        namespace.delete()


def open_pinned(path: Path) -> int:
    return os.open(path, os.O_RDONLY | os.O_CLOEXEC)


def can_connect(sock: socket.socket, address: tuple[str, int]) -> bool:
    sock.settimeout(1)
    try:
        sock.connect(address)
    except OSError:
        return False
    finally:
        sock.close()
    return True


def loopback_addresses(netns_fd: int) -> set[str]:
    """Addresses on ``lo`` of the pinned namespace, through ``nsenter`` and ``ip -j``."""
    output = subprocess.run(
        ["nsenter", f"--net=/proc/self/fd/{netns_fd}", "ip", "-j", "addr", "show", "dev", "lo"],
        pass_fds=(netns_fd,),
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    ).stdout
    return {address["local"] for link in json.loads(output) for address in link["addr_info"]}


def test_socket_created_in_netns_reaches_the_local_vip(netns: Netns) -> None:
    """A VIP installed only in the namespace is reachable from a socket created there,
    and not from the host namespace (guard against probing another site, T20)."""
    netns.ip("addr", "add", f"{VIP}/32", "dev", "lo")
    listener = netns.spawn("python3", "-c", LISTENER)
    netns_fd = open_pinned(netns.path)
    try:
        wait_until(
            lambda: can_connect(socket_in_netns(netns_fd, socket.AF_INET), (VIP, PORT)),
            what="listener inside the namespace",
            timeout=10,
        )
        host_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        assert not can_connect(host_socket, (VIP, PORT))
    finally:
        os.close(netns_fd)
        listener.kill()
        listener.wait(timeout=5)


def test_entering_a_netns_does_not_leak_into_the_caller(netns: Netns) -> None:
    own_namespace = Path("/proc/thread-self/ns/net")
    before = identity(own_namespace)
    netns_fd = open_pinned(netns.path)
    try:
        socket_in_netns(netns_fd, socket.AF_INET).close()
    finally:
        os.close(netns_fd)

    assert identity(own_namespace) == before


def test_pinned_fd_keeps_targeting_the_original_namespace(netns: Netns) -> None:
    """A container recreated under the same netns name must not receive a mutation
    meant for the old one: commands go through the pinned fd, and the path identity
    no longer matches, which is how the race is detected (ADR-0005, T06)."""
    netns.ip("addr", "add", "10.200.59.10/32", "dev", "lo")
    netns_fd = open_pinned(netns.path)
    pinned_identity = os.fstat(netns_fd).st_dev, os.fstat(netns_fd).st_ino
    try:
        netns.delete()
        recreated = Netns(netns.name)
        recreated.ip("addr", "add", "10.200.59.99/32", "dev", "lo")

        assert identity(recreated.path) != pinned_identity
        addresses = loopback_addresses(netns_fd)
        assert "10.200.59.10" in addresses
        assert "10.200.59.99" not in addresses
    finally:
        os.close(netns_fd)
