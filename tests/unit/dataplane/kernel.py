"""An in-memory iproute2: the commands the dataplane runs, against addresses and host routes.

Only the argv shapes the controller produces are understood; anything else fails the test.
"""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from ipaddress import ip_address, ip_interface, ip_network
from typing import Any

from anycast.netns.discovery import PinnedNamespace
from anycast.system.commands import DEFAULT_TIMEOUT_SECONDS, CommandError, CommandResult

type Key = int | None  # namespace descriptor, None for the host
READ_VERBS = frozenset({"show"})


@dataclass
class Link:
    up: bool = True
    addresses: list[str] = field(default_factory=list)  # "ip/prefixlen", as given to `ip addr`


@dataclass
class FakeKernel:
    links: dict[Key, dict[str, Link]] = field(default_factory=lambda: {None: {"lo": Link()}})
    routes: list[dict[str, Any]] = field(default_factory=list)
    calls: list[tuple[str, ...]] = field(default_factory=list)
    # Called before each command; may change the kernel, or return an exception to raise.
    before: Callable[["FakeKernel", tuple[str, ...]], Exception | None] | None = None
    # Called after each successful change (a crash right after the kernel applied it).
    after: Callable[["FakeKernel", tuple[str, ...]], Exception | None] | None = None
    # Linux 4.4 before the stable backport: an IPv6 route deletion ignores `proto` and removes
    # the first match, by metric, on prefix, gateway, device and metric (when given).
    ipv6_delete_ignores_protocol: bool = False

    # -- set-up helpers --------------------------------------------------------------------

    def add_namespace(self, namespace: PinnedNamespace, **links: Link) -> None:
        self.links[namespace.fd] = {"lo": Link(), **links}

    def address(self, key: Key, ifname: str, cidr: str) -> None:
        self.links[key].setdefault(ifname, Link()).addresses.append(_normal(cidr))

    def route(
        self,
        dst: str,
        gateway: str | None = None,
        protocol: int = 200,
        dev: str = "br0",
        metric: int | None = None,
    ) -> None:
        entry: dict[str, Any] = {"dst": str(ip_network(dst)), "dev": dev, "protocol": protocol}
        if gateway is not None:
            entry["gateway"] = gateway
        if metric is not None:
            entry["metric"] = metric
        self.routes.append(entry)

    def has(self, key: Key, ifname: str, cidr: str) -> bool:
        link = self.links.get(key, {}).get(ifname)
        return link is not None and _normal(cidr) in link.addresses

    def mutations(self) -> list[tuple[str, ...]]:
        return [argv for argv in self.calls if not READ_VERBS & set(argv)]

    # -- CommandRunner ---------------------------------------------------------------------

    def run(
        self,
        argv: Sequence[str],
        *,
        pass_fds: Sequence[int] = (),
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> CommandResult:
        command = tuple(argv)
        self.calls.append(command)
        if self.before is not None and (error := self.before(self, command)) is not None:
            raise error
        key: Key = None
        ip = list(command)
        if ip[0] == "nsenter":
            key = int(ip[1].rsplit("/", 1)[1])
            assert key in pass_fds, "the pinned descriptor must be passed to nsenter"
            ip = ip[2:]
        output = self._ip(key, ip[1:])
        mutation = not READ_VERBS & set(command)
        if mutation and self.after is not None and (error := self.after(self, command)):
            raise error
        return CommandResult(command, 0, output, "")

    def _ip(self, key: Key, args: list[str]) -> str:
        if key not in self.links:
            raise CommandError("nsenter: namespace gone")
        match args:
            case ["-j", "addr", "show"]:
                return json.dumps(self._addr_json(key))
            case ["-N", "-j", flag, "route", "show", "table", "main"]:
                version = 4 if flag == "-4" else 6
                return json.dumps([r for r in self._route_json() if r["_v"] == version])
            case ["addr", verb, cidr, "dev", ifname]:
                return self._addr_change(key, verb, _normal(cidr), ifname)
            case [_, "route", verb, dst, *rest] if key is None:
                return self._route_change(verb, str(ip_network(dst)), _options(rest))
        raise AssertionError(f"unexpected ip command: {args}")

    def _addr_change(self, key: Key, verb: str, cidr: str, ifname: str) -> str:
        link = self.links[key].get(ifname)
        if link is None:
            raise CommandError(f"Cannot find device {ifname}")
        if verb == "add":
            if cidr in link.addresses:
                raise CommandError("RTNETLINK answers: File exists")
            link.addresses.append(cidr)
        elif verb == "del":
            if cidr not in link.addresses:
                raise CommandError("RTNETLINK answers: Cannot assign requested address")
            link.addresses.remove(cidr)
        else:
            raise AssertionError(f"unexpected addr verb {verb}")
        return ""

    def _route_change(self, verb: str, dst: str, options: dict[str, str]) -> str:
        assert options.get("table") == "main"
        protocol = int(options["proto"])
        if verb == "add":
            if any(route["dst"] == dst for route in self.routes):
                raise CommandError("RTNETLINK answers: File exists")
            self.route(dst, options["via"], protocol)
            return ""
        assert verb == "del", verb
        ignores_protocol = self.ipv6_delete_ignores_protocol and ip_network(dst).version == 6
        for route in sorted(self.routes, key=lambda route: route.get("metric", 0)):
            if (
                route["dst"] == dst
                and (ignores_protocol or route["protocol"] == protocol)
                and route.get("gateway") == options.get("via")
                and options.get("dev", route["dev"]) == route["dev"]
                and ("metric" not in options or int(options["metric"]) == route.get("metric"))
            ):
                self.routes.remove(route)
                return ""
        raise CommandError("RTNETLINK answers: No such process")

    def _addr_json(self, key: Key) -> list[dict[str, Any]]:
        result = []
        for name, link in self.links[key].items():
            infos = []
            for cidr in link.addresses:
                interface = ip_interface(cidr)
                infos.append(
                    {
                        "family": "inet" if interface.version == 4 else "inet6",
                        "local": str(interface.ip),
                        "prefixlen": interface.network.prefixlen,
                    }
                )
            flags = ["UP", "LOWER_UP"] if link.up else []
            result.append({"ifname": name, "flags": flags, "addr_info": infos})
        return result

    def _route_json(self) -> list[dict[str, Any]]:
        result = []
        for route in self.routes:
            network = ip_network(route["dst"])
            entry = {**route, "_v": network.version}
            if network.prefixlen == network.max_prefixlen:
                entry["dst"] = str(network.network_address)  # as `ip` prints host routes
            result.append(entry)
        return result


def _normal(cidr: str) -> str:
    interface = ip_interface(cidr)
    return f"{interface.ip}/{interface.network.prefixlen}"


def _options(rest: list[str]) -> dict[str, str]:
    assert len(rest) % 2 == 0, rest
    options = dict(zip(rest[::2], rest[1::2], strict=True))
    if "via" in options:
        options["via"] = str(ip_address(options["via"]))
    return options
