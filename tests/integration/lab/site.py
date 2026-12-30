"""A lab site: namespaces under a private namespace directory, and the configuration for them."""

import itertools
import json
import os
import subprocess
from ipaddress import ip_interface, ip_network
from pathlib import Path
from typing import Any

import yaml

from anycast.config import ResolvedConfig, load_config

from .netns import NamespaceDir, Netns, run
from .wait import wait_until

PREFIX = "anyc"
# The lab's VIPs: cleanup removes whatever a failed test left of them in the host namespace.
VIP_RANGES = (ip_network("10.200.100.0/24"), ip_network("fd00:200:100::/64"))
# Namespace teardown frees veth peers asynchronously: never reuse a host interface name.
_interface_numbers = itertools.count()


class Site:
    """Namespaces under a private namespace directory, all removed on close."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.dir = NamespaceDir(root / "netns")
        self.dir.path.mkdir()
        self.namespaces: list[Netns] = []
        self.host_links: list[str] = []

    def namespace(
        self, name: str, *backends: str, carrier: bool = True, host_cidr: str | None = None
    ) -> Netns:
        netns = Netns(f"{PREFIX}-{name}")
        self.namespaces.append(netns)
        for cidr in backends:
            host_link = f"{PREFIX}{os.getpid() % 10000}h{next(_interface_numbers)}"
            self.host_links.append(host_link)
            netns.add_backend(cidr, host_link, carrier=carrier, host_cidr=host_cidr)
        self.dir.link(name, netns.path)
        return netns

    def config(
        self,
        services: dict[str, tuple[str, str]],
        *,
        family: str = "ipv4",
        mode: str = "managed",
        target: str = "container",
        disabled: tuple[str, ...] = (),
    ) -> ResolvedConfig:
        data: dict[str, Any] = {
            "version": 1,
            "site": "lab",
            "routing": {"mode": mode},
            "bgp": {
                "router_id": "192.0.2.2",
                "local_address": "192.0.2.2",
                "local_as": 64512,
                "hold_time": 30,
                "neighbors": [{"address": "192.0.2.1", "peer_as": 64512, "families": [family]}],
            },
            "defaults": {"vip_target": target},
            "runtime": {"namespace_dir": str(self.dir.path), "state_dir": str(self.root)},
            "services": {
                name: {
                    "enabled": name not in disabled,
                    "healthcheck": {"scheme": "tcp", "port": 80},
                    family: {"vip": vip, "backend": backend, "next_hop": "backend"},
                }
                for name, (vip, backend) in services.items()
            },
        }
        path = self.root / "config.yaml"
        path.write_text(yaml.safe_dump(data))
        return load_config(path)

    def close(self) -> None:
        self.dir.close()
        for netns in self.namespaces:
            netns.delete()
        # The kernel frees veth peers asynchronously. Until it has, a host side still holds its
        # subnet, and the next test's route through that subnet could bind to the dying link.
        wait_until(
            lambda: not any(Path("/sys/class/net", link).exists() for link in self.host_links),
            what="lab veth peers removed",
            timeout=10,
        )
        _remove_host_leftovers()


def _remove_host_leftovers() -> None:
    """A failed test may leave a lab VIP on the host's lo or a lab route: remove them.

    Best effort: a route through a deleted namespace's veth vanishes on its own, asynchronously,
    so it may be gone by the time it is deleted here.
    """
    for link in json.loads(run("ip", "-j", "addr", "show", "dev", "lo")):
        for info in link["addr_info"]:
            cidr = f"{info['local']}/{info['prefixlen']}"
            if any(ip_interface(cidr).ip in network for network in VIP_RANGES):
                _try("ip", "addr", "del", cidr, "dev", "lo")
    for flag in ("-4", "-6"):
        if flag == "-6" and not Path("/proc/sys/net/ipv6").exists():
            continue
        for route in json.loads(run("ip", "-j", flag, "route", "show", "table", "main")):
            if route["dst"] == "default":
                continue
            destination = ip_network(route["dst"], strict=False)
            if any(destination.network_address in network for network in VIP_RANGES):
                _try("ip", flag, "route", "del", route["dst"], "table", "main")


def _try(*argv: str) -> None:
    subprocess.run(argv, capture_output=True, check=False, timeout=10)
