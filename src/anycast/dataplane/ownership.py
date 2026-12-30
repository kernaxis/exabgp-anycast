"""What belongs to the controller: a resource with its exact signature (ADR-0003).

- a VIP: an owned VIP address, full-length prefix (/32 or /128), on `lo`, in any namespace;
- a route: table main (the only one read), `route_protocol`, destination an owned host prefix.

Anything else, even on the same address or prefix, is foreign and never changed.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from ipaddress import ip_network

from ..config import ResolvedConfig
from ..config.types import IPAddress
from ..netns.inventory import Inventory, Location, locate_address
from ..netns.iproute import Address, IPNetwork, Route
from .state import Applied


def host_prefix(ip: IPAddress) -> IPNetwork:
    return ip_network(f"{ip}/{ip.max_prefixlen}")


def has_vip_shape(address: Address) -> bool:
    return address.interface == "lo" and address.prefixlen == address.ip.max_prefixlen


def vip_installed(inventory: Inventory, vip: IPAddress, location: Location) -> bool:
    """`vip` is on `lo`, full length, at `location`. Probing a VIP anywhere else would follow the
    namespace's routing and could reach another site (T20)."""
    return any(
        found == location and has_vip_shape(address)
        for found, address in locate_address(inventory, vip)
    )


@dataclass(frozen=True)
class Owned:
    vips: frozenset[IPAddress]
    routes: frozenset[IPNetwork]
    route_protocol: int

    @classmethod
    def of(cls, config: ResolvedConfig, applied: Applied) -> "Owned":
        """Every configured VIP (disabled services included) and every managed container route
        prefix, plus what `applied.json` remembers of services since removed. External and host
        families own no route: their prefixes are never written nor deleted, even when
        `applied.json` remembers one from before the family changed mode."""
        entries = [entry for service in config.services for entry in service.families]
        vips = {entry.vip for entry in entries}
        routes: set[IPNetwork] = set()
        unowned: set[IPNetwork] = set()
        for entry in entries:
            owns = entry.routing_mode == "managed" and entry.vip_target == "container"
            (routes if owns else unowned).add(host_prefix(entry.vip))
        return cls(
            frozenset(vips | applied.vips),
            frozenset(routes | (applied.routes - unowned)),
            config.runtime.route_protocol,
        )

    def is_our_vip(self, address: Address) -> bool:
        return address.ip in self.vips and has_vip_shape(address)

    def is_our_route(self, route: Route) -> bool:
        return route.protocol == self.route_protocol and route.destination in self.routes

    def present(self, inventory: Inventory, routes: Iterable[Route]) -> Applied:
        """The owned resources actually installed, as `applied.json` should record them."""
        vips = {
            address.ip
            for _, interfaces in inventory.views()
            for interface in interfaces
            for address in interface.addresses
            if self.is_our_vip(address)
        }
        prefixes = {route.destination for route in routes if self.is_our_route(route)}
        return Applied(frozenset(vips), frozenset(prefixes))
