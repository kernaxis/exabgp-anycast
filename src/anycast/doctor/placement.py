"""Per (service, family) checks of the live dataplane: backend, VIP and local route placement.

Read-only. Ownership is judged by signature, with the rules the reconciliation applies
(ADR-0003): an object of the controller's signature in the wrong place is removed at the next
cycle; any other object on a VIP address or prefix is foreign, never changed, and keeps the
family down.
"""

from collections.abc import Iterable, Iterator

from ..config import FamilyService, ResolvedConfig
from ..dataplane import Owned, has_vip_shape, host_prefix
from ..netns.inventory import (
    BackendPlacement,
    BackendStatus,
    Inventory,
    Location,
    locate_address,
    locate_backend,
)
from ..netns.iproute import Address, Route
from .report import Finding, Status


def check_family(
    entry: FamilyService,
    inventory: Inventory,
    routes: Iterable[Route],
    route_protocol: int,
) -> Iterator[Finding]:
    subject = f"{entry.service}/{entry.family}"
    container = entry.vip_target == "container"
    placement = locate_backend(inventory, entry.backend, container=container)
    yield _backend_finding(subject, entry, placement)

    expected: Location | None = None
    if placement.status is BackendStatus.FOUND:
        expected = placement.location
    yield from _vip_findings(subject, entry, inventory, expected)
    yield from _route_findings(subject, entry, placement, routes, route_protocol)


def check_leftovers(
    config: ResolvedConfig, owned: Owned, inventory: Inventory, routes: Iterable[Route]
) -> Iterator[Finding]:
    """Objects outside every active family: of the controller's signature (a disabled or removed
    service, removed at the next cycle), or carrying its protocol towards a prefix it does not
    own (never deleted)."""
    active = list(config.active_families())
    active_vips = {entry.vip for entry in active}
    expected_routes = {
        host_prefix(entry.vip)
        for entry in active
        if entry.routing_mode == "managed" and entry.vip_target == "container"
    }
    for location, interfaces in inventory.views():
        for interface in interfaces:
            for address in interface.addresses:
                if owned.is_our_vip(address) and address.ip not in active_vips:
                    yield Finding(
                        "vip",
                        Status.ANOMALY,
                        str(address.ip),
                        f"on lo in {location}, owned by no active service "
                        "(disabled or removed): removed at the next cycle",
                    )
    for route in routes:
        if route.protocol != owned.route_protocol or route.destination in expected_routes:
            continue
        if owned.is_our_route(route):
            message = "owned by no active service (disabled or removed): removed at the next cycle"
        else:
            message = (
                f"protocol {owned.route_protocol} towards a prefix the controller does not own: "
                "never deleted (stale, or another tool uses this protocol number)"
            )
        yield Finding("route", Status.ANOMALY, str(route.destination), message)


def _backend_finding(subject: str, entry: FamilyService, placement: BackendPlacement) -> Finding:
    backend = entry.backend
    if placement.status is BackendStatus.FOUND:
        return Finding("backend", Status.OK, subject, f"{backend} in {placement.location}")
    if placement.status is BackendStatus.AMBIGUOUS:
        where = ", ".join(str(location) for location in placement.matches)
        return Finding("backend", Status.ANOMALY, subject, f"{backend} in several places: {where}")
    reasons = []
    for location, address in placement.unusable:
        state = "tentative" if address.tentative else "dadfailed" if address.dadfailed else "down"
        reasons.append(f"{location} on {address.interface} ({state})")
    if placement.on_host:
        reasons.append("host namespace, which is never a container (vip_target: host?)")
    where = "not found" if entry.vip_target == "container" else "not on a host interface"
    detail = f"; seen in: {'; '.join(reasons)}" if reasons else ""
    return Finding("backend", Status.ANOMALY, subject, f"{backend} {where}{detail}")


def _vip_findings(
    subject: str, entry: FamilyService, inventory: Inventory, expected: Location | None
) -> Iterator[Finding]:
    vip = entry.vip
    occurrences = locate_address(inventory, vip)
    at_expected = [(location, address) for location, address in occurrences if location == expected]
    elsewhere = [(location, address) for location, address in occurrences if location != expected]

    if expected is None:
        if occurrences:
            where = ", ".join(str(location) for location, _ in occurrences)
            yield Finding(
                "vip",
                Status.ANOMALY,
                subject,
                f"{vip} present ({where}) but the backend is not placed: the family stays down",
            )
        return
    for location, address in elsewhere:
        yield Finding(
            "vip",
            Status.ANOMALY,
            subject,
            f"{vip}/{address.prefixlen} also on {address.interface} in {location} "
            f"(expected only in {expected}): {_fate(address)}",
        )
    if not at_expected:
        yield Finding(
            "vip",
            Status.INFO,
            subject,
            f"{vip} not installed in {expected} (normal while the family is down or stopped)",
        )
        return
    for location, address in at_expected:
        if has_vip_shape(address):
            yield Finding(
                "vip", Status.OK, subject, f"{vip}/{address.prefixlen} on lo in {location}"
            )
        else:
            yield Finding(
                "vip",
                Status.ANOMALY,
                subject,
                f"{vip}/{address.prefixlen} on {address.interface} in {location}, "
                f"expected {vip}/{vip.max_prefixlen} on lo: {_fate(address)}",
            )


def _route_findings(
    subject: str,
    entry: FamilyService,
    placement: BackendPlacement,
    routes: Iterable[Route],
    route_protocol: int,
) -> Iterator[Finding]:
    prefix = host_prefix(entry.vip)
    matching = [route for route in routes if route.destination == prefix]
    owns_route = entry.routing_mode == "managed" and entry.vip_target == "container"

    for route in matching:
        ours = route.protocol == route_protocol
        description = (
            f"{prefix} via {route.gateway or '-'} dev {route.device or '-'} proto {route.protocol}"
        )
        if owns_route and ours:
            if placement.status is BackendStatus.FOUND and route.gateway != entry.backend:
                yield Finding(
                    "route",
                    Status.ANOMALY,
                    subject,
                    f"{description}: gateway is not the backend, replaced at the next cycle",
                )
            else:
                yield Finding("route", Status.OK, subject, description)
        elif ours:
            mode = "external routing" if entry.routing_mode == "external" else "a host VIP"
            yield Finding(
                "route",
                Status.ANOMALY,
                subject,
                f"{description}: no route is owned for {mode}, so it is never deleted",
            )
        elif owns_route:
            yield Finding(
                "route",
                Status.ANOMALY,
                subject,
                f"{description}: foreign route, never changed; the family stays down",
            )
        else:
            yield Finding("route", Status.INFO, subject, f"{description} (not managed here)")
    if owns_route and not matching:
        yield Finding(
            "route",
            Status.INFO,
            subject,
            f"{prefix} has no route (normal while the family is down or stopped)",
        )


def _fate(address: Address) -> str:
    if has_vip_shape(address):
        return "the controller's signature, removed at the next cycle"
    return "foreign (not /32 or /128 on lo), never changed; the family stays down"
