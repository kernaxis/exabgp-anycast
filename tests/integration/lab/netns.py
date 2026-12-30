"""Named network namespaces managed with iproute2 (files under /run/netns)."""

import json
import os
import socket
import subprocess
import threading
from pathlib import Path

from .wait import wait_until

NETNS_DIR = Path("/run/netns")


def run(*argv: str) -> str:
    return subprocess.run(argv, capture_output=True, text=True, check=True, timeout=10).stdout


class Netns:
    """A named namespace with loopback up. Deleted by ``delete`` (idempotent)."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.path = NETNS_DIR / name
        run("ip", "netns", "add", name)
        self.ip("link", "set", "lo", "up")

    def ip(self, *args: str) -> str:
        return run("ip", "-n", self.name, *args)

    def add_backend(
        self, cidr: str, host_ifname: str, *, carrier: bool = True, host_cidr: str | None = None
    ) -> None:
        """Put `cidr` on a veth with its peer in the host; no carrier keeps IPv6 tentative.

        `host_cidr` addresses the host side, as a Docker bridge does, so that a host route can
        use the backend as its gateway.
        """
        run(
            "ip",
            "link",
            "add",
            host_ifname,
            "type",
            "veth",
            "peer",
            "name",
            "eth0",
            "netns",
            self.name,
        )
        if carrier:
            run("ip", "link", "set", host_ifname, "up")
        if host_cidr is not None:
            nodad = ["nodad"] if ":" in host_cidr else []  # usable as a gateway at once
            run("ip", "addr", "add", host_cidr, "dev", host_ifname, *nodad)
        self.ip("link", "set", "eth0", "up")
        self.ip("addr", "add", cidr, "dev", "eth0")
        if carrier and ":" in cidr:
            # IPv6 duplicate address detection keeps the address tentative for about a second.
            wait_until(
                lambda: not self._tentative("eth0"),
                what=f"{cidr} out of duplicate address detection",
                timeout=10,
            )

    def _tentative(self, ifname: str) -> bool:
        links = json.loads(self.ip("-j", "addr", "show", "dev", ifname))
        return any(info.get("tentative") for link in links for info in link["addr_info"])

    def spawn(self, *argv: str) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            ["ip", "netns", "exec", self.name, *argv],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def delete(self) -> None:
        """Deleting the namespace also deletes its veth pairs, host side included."""
        if self.path.exists():
            run("ip", "netns", "del", self.name)


class NamespaceDir:
    """A private stand-in for /var/run/docker/netns: bind mounts of namespace files."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._mounts: list[Path] = []

    def link(self, name: str, source: Path) -> None:
        target = self.path / name
        target.touch()
        run("mount", "--bind", str(source), str(target))
        self._mounts.append(target)

    def link_host(self, name: str) -> None:
        self.link(name, Path(f"/proc/{os.getpid()}/ns/net"))

    def close(self) -> None:
        for target in reversed(self._mounts):
            subprocess.run(["umount", str(target)], check=False, timeout=10)
        self._mounts.clear()


def identity(path: Path) -> tuple[int, int]:
    """Namespace identity as (st_dev, st_ino), the key used by ADR-0005."""
    stat = path.stat()
    return stat.st_dev, stat.st_ino


def socket_in_netns(netns_fd: int, family: socket.AddressFamily) -> socket.socket:
    """Create a TCP socket inside the namespace referenced by ``netns_fd`` (ADR-0007).

    ``setns`` only affects the calling thread, and a socket keeps the namespace it
    was created in. A short-lived thread therefore enters the namespace, creates the
    socket and exits; the caller then uses the socket from its own namespace.
    """
    created: list[socket.socket] = []
    failure: list[BaseException] = []

    def create() -> None:
        try:
            os.setns(netns_fd, os.CLONE_NEWNET)
            created.append(socket.socket(family, socket.SOCK_STREAM))
        except BaseException as error:
            failure.append(error)

    worker = threading.Thread(target=create, name="netns-socket")
    worker.start()
    worker.join()
    if failure:
        raise failure[0]
    return created[0]
