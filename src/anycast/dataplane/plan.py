"""From what each family wants and what is observed, the mutations to converge (ADR-0003).

Pure: it reads a configuration, an inventory and routes, and returns actions and per-family
issues. It decides nothing about health: the caller (the lifecycle, ADR-0006) says what each
(service, family) wants installed, and gets back the conflicts and errors that make it DOWN.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from ..config import FamilyService, ResolvedConfig
from ..config.types import Family, IPAddress
from ..netns.inventory import BackendStatus, Inventory, Location, locate_address, locate_backend
from ..netns.iproute import Address, IPNetwork, Route
from .ownership import Owned, has_vip_shape, host_prefix
from .state import Applied

type FamilyKey = tuple[str, Family]


@dataclass(frozen=True)
class Want:
    """What the lifecycle wants installed for one (service, family). `route` only applies to a
    managed container family; other families own no route."""

    vip: bool = False
    route: bool = False


NOTHING = Want()


class Problem(StrEnum):
    CONFLICT = "conflict"  # a foreign object holds our address or prefix: never touched
    ERROR = "error"  # the dataplane cannot be judged or changed safely this cycle


@dataclass(frozen=True)
class Issue:
    problem: Problem
    reason: str


@dataclass(frozen=True)
class AddVip:
    key: FamilyKey
    location: Location
    vip: IPAddress
    backend: IPAddress  # revalidated in the namespace just before the change


@dataclass(frozen=True)
class RemoveVip:
    key: FamilyKey | None  # None: a VIP of a service no longer configured
    location: Location
    address: Address


@dataclass(frozen=True)
class AddRoute:
    key: FamilyKey
    prefix: IPNetwork
    gateway: IPAddress


@dataclass(frozen=True)
class RemoveRoute:
    key: FamilyKey | None
    route: Route


type Action = AddVip | RemoveVip | AddRoute | RemoveRoute


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)  # removals first, then additions
    issues: dict[FamilyKey, list[Issue]] = field(default_factory=dict)

    def recorded(self, applied: Applied) -> Applied:
        """`applied` plus what this plan installs: written before any addition."""
        vips = {action.vip for action in self.actions if isinstance(action, AddVip)}
        routes = {action.prefix for action in self.actions if isinstance(action, AddRoute)}
        return applied | Applied(frozenset(vips), frozenset(routes))


def make_plan(
    config: ResolvedConfig,
    wants: Mapping[FamilyKey, Want],
    inventory: Inventory,
    routes: Iterable[Route],
    applied: Applied,
    *,
    complete: bool,
) -> Plan:
    """`complete` is False when a namespace could not be opened or read: then no container
    family is changed, since its backend or VIP may be in the namespace not seen."""
    owned = Owned.of(config, applied)
    routes = list(routes)
    desired = _Desired()
    issues: defaultdict[FamilyKey, list[Issue]] = defaultdict(list)
    for service in config.services:
        for entry in service.families:
            key = (service.name, entry.family)
            want = wants.get(key, NOTHING) if service.enabled else NOTHING
            issues[key] = _plan_family(entry, want, inventory, routes, owned, desired, complete)

    removals: list[Action] = []
    additions: list[Action] = []
    _vip_actions(inventory, owned, desired, removals, additions)
    _route_actions(routes, owned, desired, removals, additions)
    return Plan(removals + additions, dict(issues))


@dataclass
class _Desired:
    vips: dict[IPAddress, tuple[FamilyKey, Location, IPAddress]] = field(default_factory=dict)
    routes: dict[IPNetwork, tuple[FamilyKey, IPAddress]] = field(default_factory=dict)
    owners: dict[IPAddress, FamilyKey] = field(default_factory=dict)
    frozen: set[IPAddress] = field(default_factory=set)  # VIPs left as they are this cycle


def _plan_family(
    entry: FamilyService,
    want: Want,
    inventory: Inventory,
    routes: list[Route],
    owned: Owned,
    desired: _Desired,
    complete: bool,
) -> list[Issue]:
    key = (entry.service, entry.family)
    desired.owners[entry.vip] = key
    container = entry.vip_target == "container"
    owns_route = entry.routing_mode == "managed" and container
    prefix = host_prefix(entry.vip)
    issues: list[Issue] = []

    vip_conflicts = [
        (location, address)
        for location, address in locate_address(inventory, entry.vip)
        if not has_vip_shape(address)
    ]
    for location, address in vip_conflicts:
        issues.append(
            Issue(
                Problem.CONFLICT,
                f"{entry.vip}/{address.prefixlen} on {address.interface} in {location} "
                "is not the controller's: left untouched",
            )
        )
    route_conflicts = [
        route
        for route in routes
        if owns_route and route.destination == prefix and route.protocol != owned.route_protocol
    ]
    for route in route_conflicts:
        issues.append(
            Issue(
                Problem.CONFLICT,
                f"route {prefix} proto {route.protocol} is not the controller's: left untouched",
            )
        )

    if container and not complete:
        desired.frozen.add(entry.vip)
        issues.append(
            Issue(Problem.ERROR, "a namespace could not be read: placement cannot be proven")
        )
        return issues
    if not (want.vip or (want.route and owns_route)):
        return issues

    placement = locate_backend(inventory, entry.backend, container=container)
    if placement.status is not BackendStatus.FOUND:
        where = ", ".join(str(location) for location in placement.matches)
        detail = f" ({where})" if where else ""
        issues.append(Issue(Problem.ERROR, f"backend {entry.backend} {placement.status}{detail}"))
        return issues
    if want.vip and not vip_conflicts:
        desired.vips[entry.vip] = (key, placement.location, entry.backend)
    if want.route and owns_route and not route_conflicts:
        desired.routes[prefix] = (key, entry.backend)
    return issues


def _vip_actions(
    inventory: Inventory,
    owned: Owned,
    desired: _Desired,
    removals: list[Action],
    additions: list[Action],
) -> None:
    installed: set[tuple[IPAddress, Location]] = set()
    for location, interfaces in inventory.views():
        for interface in interfaces:
            for address in interface.addresses:
                if not owned.is_our_vip(address) or address.ip in desired.frozen:
                    continue
                wanted = desired.vips.get(address.ip)
                if wanted is not None and wanted[1] == location:
                    installed.add((address.ip, location))
                else:
                    removals.append(RemoveVip(desired.owners.get(address.ip), location, address))
    for vip, (key, location, backend) in desired.vips.items():
        if (vip, location) not in installed:
            additions.append(AddVip(key, location, vip, backend))


def _route_actions(
    routes: list[Route],
    owned: Owned,
    desired: _Desired,
    removals: list[Action],
    additions: list[Action],
) -> None:
    installed: set[IPNetwork] = set()
    for route in routes:
        if not owned.is_our_route(route):
            continue
        vip = route.destination.network_address
        if vip in desired.frozen:
            continue
        wanted = desired.routes.get(route.destination)
        if (
            wanted is not None
            and route.gateway == wanted[1]
            and route.type == "unicast"
            and route.destination not in installed
        ):
            installed.add(route.destination)
        else:  # not wanted, stale gateway (backend moved), or a duplicate
            removals.append(RemoveRoute(desired.owners.get(vip), route))
    for prefix, (key, gateway) in desired.routes.items():
        if prefix not in installed:
            additions.append(AddRoute(key, prefix, gateway))
