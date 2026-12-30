"""Apply one planned action with iproute2, checked before and after (ADR-0003, T06).

Every change in a container namespace goes through the pinned descriptor, after checking that the
namespace is still the one its file names, and that the precondition still holds there. Every
change is read back. Additions use `add`, never `replace`: an object that appeared meanwhile
makes the command fail instead of being overwritten.
"""

from collections.abc import Callable

from ..config.types import IPAddress, family_of
from ..netns.discovery import PinnedNamespace
from ..netns.iproute import Address, Interface, IPNetwork, Iproute, Route, in_namespace
from ..system.commands import CommandRunner
from .ownership import has_vip_shape
from .plan import Action, AddRoute, AddVip, RemoveRoute, RemoveVip


class MutationError(Exception):
    """A precondition no longer holds, or the change is not visible after it was made."""


class Mutator:
    def __init__(
        self,
        runner: CommandRunner,
        route_protocol: int,
        is_current: Callable[[PinnedNamespace], bool],
    ) -> None:
        self._runner = runner
        self._iproute = Iproute(runner)
        self._protocol = route_protocol
        self._is_current = is_current

    def apply(self, action: Action) -> None:
        """Raises MutationError, CommandError or IprouteError; the next cycle starts afresh."""
        match action:
            case AddVip():
                self._add_vip(action)
            case RemoveVip():
                self._remove_vip(action)
            case AddRoute():
                self._add_route(action)
            case RemoveRoute():
                self._remove_route(action)

    def _add_vip(self, action: AddVip) -> None:
        namespace = action.location.namespace
        vip = action.vip
        before = self._addresses(namespace)
        if not _holds_backend(before, action.backend, container=namespace is not None):
            raise MutationError(f"backend {action.backend} left {action.location}")
        if _find(before, vip):
            raise MutationError(f"{vip} appeared in {action.location} meanwhile")
        self._ip(namespace, "addr", "add", f"{vip}/{vip.max_prefixlen}", "dev", "lo")
        if not any(has_vip_shape(address) for address in _find(self._addresses(namespace), vip)):
            raise MutationError(f"{vip} not visible on lo in {action.location} after adding it")

    def _remove_vip(self, action: RemoveVip) -> None:
        namespace = action.location.namespace
        target = action.address
        if not _present(self._addresses(namespace), target):
            return  # already gone: nothing to do
        self._ip(namespace, "addr", "del", f"{target.ip}/{target.prefixlen}", "dev", "lo")
        if _present(self._addresses(namespace), target):
            raise MutationError(f"{target.ip} still on lo in {action.location} after removing it")

    def _add_route(self, action: AddRoute) -> None:
        prefix, gateway = action.prefix, action.gateway
        self._ip(None, _flag(prefix), "route", "add", str(prefix), "via", str(gateway),
                 "proto", str(self._protocol), "table", "main")  # fmt: skip
        if not any(
            route.gateway == gateway and route.protocol == self._protocol
            for route in self._routes(prefix)
        ):
            raise MutationError(f"route {prefix} via {gateway} not visible after adding it")

    def _remove_route(self, action: RemoveRoute) -> None:
        route = action.route
        argv = [_flag(route.destination), "route", "del", str(route.destination)]
        if route.gateway is not None:
            argv += ["via", str(route.gateway)]
        if route.device is not None:
            argv += ["dev", route.device]
        # The observed metric too: before the stable backport of the protocol check, Linux 4.4
        # deletes the first IPv6 route matching prefix, gateway and device, whatever its protocol.
        # With the metric, only ours can match: two IPv6 routes cannot share all four.
        if route.metric is not None:
            argv += ["metric", str(route.metric)]
        argv += ["proto", str(self._protocol), "table", "main"]
        self._ip(None, *argv)
        if route in self._routes(route.destination):
            raise MutationError(f"route {route.destination} still present after removing it")

    def _addresses(self, namespace: PinnedNamespace | None) -> tuple[Interface, ...]:
        if namespace is not None and not self._is_current(namespace):
            raise MutationError(
                f"{namespace.name} no longer names namespace {namespace.identity} "
                "(container recreated or removed)"
            )
        return self._iproute.addresses(namespace)

    def _routes(self, prefix: IPNetwork) -> list[Route]:
        family = family_of(prefix.network_address)
        return [route for route in self._iproute.routes(family) if route.destination == prefix]

    def _ip(self, namespace: PinnedNamespace | None, *args: str) -> None:
        argv, fds = in_namespace(namespace, ["ip", *args])
        self._runner.run(argv, pass_fds=fds)


def _flag(prefix: IPNetwork) -> str:
    return "-4" if prefix.version == 4 else "-6"


def _find(interfaces: tuple[Interface, ...], ip: IPAddress) -> list[Address]:
    return [
        address for interface in interfaces for address in interface.addresses if address.ip == ip
    ]


def _present(interfaces: tuple[Interface, ...], target: Address) -> bool:
    return any(
        address.interface == target.interface and address.prefixlen == target.prefixlen
        for address in _find(interfaces, target.ip)
    )


def _holds_backend(
    interfaces: tuple[Interface, ...], backend: IPAddress, *, container: bool
) -> bool:
    """Same criteria as placement, including host-only loopback backends."""
    return any(
        interface.up and (not container or not interface.is_loopback) and address.usable
        for interface in interfaces
        for address in interface.addresses
        if address.ip == backend
    )
