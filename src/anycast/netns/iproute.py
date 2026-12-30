"""Read addresses and routes with `ip -j` (JSON), in the host or a pinned namespace (ADR-0005).

Only read commands live here; the dataplane builds its changes with `in_namespace`. Addresses
are parsed with `ipaddress`, so every later comparison is between normalized values, never
between strings.
"""

import json
from dataclasses import dataclass
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network
from typing import Any

from ..config.types import Family, IPAddress, family_of
from ..system.commands import CommandRunner
from .discovery import PinnedNamespace

type IPNetwork = IPv4Network | IPv6Network

_FAMILY_NAMES = {"inet": "ipv4", "inet6": "ipv6"}


class IprouteError(Exception):
    """`ip` produced output this module cannot interpret."""


@dataclass(frozen=True)
class Address:
    interface: str
    ip: IPAddress
    prefixlen: int
    tentative: bool = False
    dadfailed: bool = False

    @property
    def usable(self) -> bool:
        """An IPv6 address in duplicate address detection, or that failed it, carries no traffic."""
        return not (self.tentative or self.dadfailed)


@dataclass(frozen=True)
class Interface:
    name: str
    up: bool  # administratively up and with carrier (UP and LOWER_UP)
    addresses: tuple[Address, ...]

    @property
    def is_loopback(self) -> bool:
        return self.name == "lo"


@dataclass(frozen=True)
class Route:
    destination: IPNetwork
    gateway: IPAddress | None
    device: str | None
    protocol: int | None
    type: str = "unicast"
    metric: int | None = None


def parse_addresses(text: str) -> tuple[Interface, ...]:
    try:
        return tuple(_interface(entry) for entry in _json_list(text))
    except (KeyError, TypeError, ValueError) as exc:
        raise IprouteError(f"unexpected `ip -j addr` output: {exc!r}") from None


def parse_routes(text: str, family: Family) -> tuple[Route, ...]:
    try:
        return tuple(_route(entry, family) for entry in _json_list(text))
    except (KeyError, TypeError, ValueError) as exc:
        raise IprouteError(f"unexpected `ip -j route` output: {exc!r}") from None


class Iproute:
    """Read-only iproute2 queries through an injectable command runner."""

    def __init__(self, runner: CommandRunner) -> None:
        self._runner = runner

    def addresses(self, namespace: PinnedNamespace | None = None) -> tuple[Interface, ...]:
        """Interfaces and addresses of `namespace`, or of the host namespace when None."""
        argv, fds = in_namespace(namespace, ["ip", "-j", "addr", "show"])
        return parse_addresses(self._runner.run(argv, pass_fds=fds).stdout)

    def routes(self, family: Family) -> tuple[Route, ...]:
        """Routes of the host's main table; `-N` keeps protocols numeric."""
        flag = "-4" if family == "ipv4" else "-6"
        result = self._runner.run(["ip", "-N", "-j", flag, "route", "show", "table", "main"])
        return parse_routes(result.stdout, family)

    def route_get(self, ip: IPAddress) -> Route:
        """The route the host namespace would use to reach `ip` (`ip route get`)."""
        result = self._runner.run(["ip", "-N", "-j", "route", "get", str(ip)])
        routes = parse_routes(result.stdout, family_of(ip))
        if len(routes) != 1:
            raise IprouteError(f"`ip route get {ip}` returned {len(routes)} routes")
        return routes[0]


def in_namespace(
    namespace: PinnedNamespace | None, argv: list[str]
) -> tuple[list[str], tuple[int, ...]]:
    """`argv` run in `namespace` (the host when None), with the descriptors to pass along.

    nsenter targets the pinned descriptor, not the file name (E20).
    """
    if namespace is None:
        return argv, ()
    return ["nsenter", f"--net={namespace.fd_path}", *argv], (namespace.fd,)


def _json_list(text: str) -> list[Any]:
    data = json.loads(text) if text.strip() else []
    if not isinstance(data, list):
        raise ValueError("expected a JSON list")
    return data


def _interface(entry: dict[str, Any]) -> Interface:
    name = entry["ifname"]
    flags = set(entry.get("flags", []))
    addresses = []
    for info in entry.get("addr_info", []):
        if info.get("family") not in _FAMILY_NAMES or "local" not in info:
            continue
        addresses.append(
            Address(
                interface=name,
                ip=ip_address(info["local"]),
                prefixlen=int(info["prefixlen"]),
                tentative=bool(info.get("tentative", False)),
                dadfailed=bool(info.get("dadfailed", False)),
            )
        )
    return Interface(name=name, up={"UP", "LOWER_UP"} <= flags, addresses=tuple(addresses))


def _route(entry: dict[str, Any], family: Family) -> Route:
    destination = entry["dst"]
    if destination == "default":
        destination = "0.0.0.0/0" if family == "ipv4" else "::/0"
    gateway = entry.get("gateway")
    protocol = entry.get("protocol")
    metric = entry.get("metric")
    return Route(
        destination=ip_network(destination, strict=False),
        gateway=ip_address(gateway) if gateway is not None else None,
        device=entry.get("dev"),
        protocol=int(protocol) if protocol is not None else None,
        type=entry.get("type", "unicast"),
        metric=int(metric) if metric is not None else None,
    )
