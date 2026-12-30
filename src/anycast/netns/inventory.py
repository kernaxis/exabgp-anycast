"""One read of every namespace's addresses, and the placement questions asked of it (ADR-0005).

The inventory is taken once per cycle (or per `doctor` run) and shared by every service and
family. Placement is pure: it only looks at the inventory, so it is tested without namespaces.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum

from ..config.types import IPAddress
from ..system.commands import CommandError
from .discovery import Discovery, PinnedNamespace
from .iproute import Address, Interface, Iproute, IprouteError


@dataclass(frozen=True)
class Location:
    """Where an address was seen: the host namespace (`namespace is None`) or a pinned one."""

    namespace: PinnedNamespace | None

    @property
    def is_host(self) -> bool:
        return self.namespace is None

    def __str__(self) -> str:
        if self.namespace is None:
            return "host"
        return f"{self.namespace.name} ({self.namespace.identity})"


HOST = Location(None)


@dataclass
class Inventory:
    host: tuple[Interface, ...]
    namespaces: list[tuple[PinnedNamespace, tuple[Interface, ...]]] = field(default_factory=list)
    unreadable: dict[str, str] = field(default_factory=dict)  # namespace name -> error

    def views(self) -> Iterator[tuple[Location, tuple[Interface, ...]]]:
        yield HOST, self.host
        for namespace, interfaces in self.namespaces:
            yield Location(namespace), interfaces


def take_inventory(iproute: Iproute, discovery: Discovery) -> Inventory:
    """Read the host, then each discovered namespace. A namespace that cannot be read (it may
    have vanished since discovery) is recorded as unreadable, not silently dropped.

    Raises CommandError or IprouteError if the host namespace itself cannot be read.
    """
    inventory = Inventory(host=iproute.addresses())
    for namespace in discovery.namespaces:
        try:
            inventory.namespaces.append((namespace, iproute.addresses(namespace)))
        except (CommandError, IprouteError) as exc:
            inventory.unreadable[namespace.name] = str(exc)
    return inventory


class BackendStatus(StrEnum):
    FOUND = "found"
    ABSENT = "absent"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class BackendPlacement:
    status: BackendStatus
    matches: tuple[Location, ...]
    # Present but not usable (interface down, IPv6 tentative or DAD failed): explains an ABSENT.
    unusable: tuple[tuple[Location, Address], ...]
    # Container target only: the backend is on the host namespace, which is never a candidate.
    on_host: bool

    @property
    def location(self) -> Location:
        if self.status is not BackendStatus.FOUND:
            raise ValueError(f"backend is {self.status}, it has no single location")
        return self.matches[0]


def locate_backend(
    inventory: Inventory, backend: IPAddress, *, container: bool
) -> BackendPlacement:
    """Find the namespace holding `backend` on a usable interface.

    A container backend must be in exactly one discovered namespace; a host backend must be in the
    host namespace, where a loopback-only service is valid. Ignore loopback interfaces only
    for container targets, to avoid confusing a container VIP with its backend.
    """
    matches: list[Location] = []
    unusable: list[tuple[Location, Address]] = []
    for location, interfaces in inventory.views():
        if location.is_host == container:  # host target: host only; container: every other one
            continue
        for interface in interfaces:
            if container and interface.is_loopback:
                continue
            for address in interface.addresses:
                if address.ip != backend:
                    continue
                if interface.up and address.usable:
                    if location not in matches:  # placement counts namespaces, not interfaces
                        matches.append(location)
                else:
                    unusable.append((location, address))
    if len(matches) == 1:
        status = BackendStatus.FOUND
    elif matches:
        status = BackendStatus.AMBIGUOUS
    else:
        status = BackendStatus.ABSENT
    on_host = container and _holds(inventory.host, backend)
    return BackendPlacement(status, tuple(matches), tuple(unusable), on_host)


def locate_address(inventory: Inventory, ip: IPAddress) -> list[tuple[Location, Address]]:
    """Every occurrence of `ip`, on any interface of any namespace, the host included."""
    return [
        (location, address)
        for location, interfaces in inventory.views()
        for interface in interfaces
        for address in interface.addresses
        if address.ip == ip
    ]


def _holds(interfaces: tuple[Interface, ...], ip: IPAddress) -> bool:
    return any(
        address.ip == ip
        for interface in interfaces
        if not interface.is_loopback
        for address in interface.addresses
    )
