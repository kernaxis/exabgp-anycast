"""Backend and address placement (T02, T03, T04) on fabricated inventories."""

from ipaddress import ip_address

import pytest

from anycast.netns.discovery import Discovery, PinnedNamespace
from anycast.netns.inventory import (
    HOST,
    BackendStatus,
    Inventory,
    Location,
    locate_address,
    locate_backend,
    take_inventory,
)
from anycast.netns.iproute import Interface, Iproute
from anycast.system.commands import CommandError

from ..fakes import FakeRunner, address, interface, namespace

LO = interface("lo", "127.0.0.1/8")
NS10, NS101, NS102 = namespace("ns10", 10), namespace("ns101", 101), namespace("ns102", 102)


def _inventory(
    *namespaces: tuple[PinnedNamespace, tuple[Interface, ...]],
    host: tuple[Interface, ...] = (LO,),
) -> Inventory:
    return Inventory(host=host, namespaces=list(namespaces))


@pytest.mark.parametrize("reverse", [False, True], ids=["ordered", "reversed"])
@pytest.mark.parametrize(
    ("backend", "expected"),
    [("10.200.59.10", NS10), ("10.200.59.101", NS101), ("10.200.59.102", NS102)],
)
def test_t02_ipv4_prefix_lookalikes_select_the_exact_namespace(
    reverse: bool, backend: str, expected: PinnedNamespace
) -> None:
    entries = [
        (NS10, (LO, interface("eth0", "10.200.59.10/24"))),
        (NS101, (LO, interface("eth0", "10.200.59.101/24"))),
        (NS102, (LO, interface("eth0", "10.200.59.102/24"))),
    ]
    inventory = _inventory(*(reversed(entries) if reverse else entries))

    placement = locate_backend(inventory, ip_address(backend), container=True)

    assert placement.status is BackendStatus.FOUND
    assert placement.location == Location(expected)


@pytest.mark.parametrize("reverse", [False, True], ids=["ordered", "reversed"])
def test_t02_ipv6_lookalikes_select_the_exact_namespace(reverse: bool) -> None:
    entries = [
        (NS10, (interface("eth0", "fd00:200:59::10/64"),)),
        (NS102, (interface("eth0", "fd00:200:59::102/64"),)),
    ]
    inventory = _inventory(*(reversed(entries) if reverse else entries))

    placement = locate_backend(inventory, ip_address("fd00:200:59::10"), container=True)

    assert placement.location == Location(NS10)


def test_t03_expanded_and_compressed_notations_are_equal() -> None:
    inventory = _inventory(
        (NS10, (interface("eth0", "fd00:0200:0059:0000:0000:0000:0000:0010/64"),))
    )

    placement = locate_backend(inventory, ip_address("fd00:200:59::10"), container=True)

    assert placement.location == Location(NS10)


def test_t04_absent_backend() -> None:
    inventory = _inventory((NS10, (interface("eth0", "10.200.59.11/24"),)))

    placement = locate_backend(inventory, ip_address("10.200.59.10"), container=True)

    assert (placement.status, placement.matches, placement.on_host) == (
        BackendStatus.ABSENT,
        (),
        False,
    )
    with pytest.raises(ValueError, match="absent"):
        _ = placement.location


def test_t04_backend_in_two_namespaces_is_ambiguous() -> None:
    inventory = _inventory(
        (NS10, (interface("eth0", "10.200.59.10/24"),)),
        (NS101, (interface("eth1", "10.200.59.10/24"),)),
    )

    placement = locate_backend(inventory, ip_address("10.200.59.10"), container=True)

    assert placement.status is BackendStatus.AMBIGUOUS
    assert placement.matches == (Location(NS10), Location(NS101))


def test_t04_backend_on_the_host_is_not_a_container() -> None:
    inventory = _inventory(host=(LO, interface("br0", "10.200.59.10/24")))

    placement = locate_backend(inventory, ip_address("10.200.59.10"), container=True)

    assert placement.status is BackendStatus.ABSENT
    assert placement.on_host


@pytest.mark.parametrize(
    "unusable",
    [
        interface("eth0", "10.200.59.10/24", up=False),
        interface("eth0", address("fd00::10/64", "eth0", tentative=True)),
        interface("eth0", address("fd00::10/64", "eth0", dadfailed=True)),
    ],
    ids=["interface-down", "ipv6-tentative", "ipv6-dadfailed"],
)
def test_t04_unusable_backend_is_absent_with_a_reason(unusable: Interface) -> None:
    backend = unusable.addresses[0].ip
    inventory = _inventory((NS10, (unusable,)))

    placement = locate_backend(inventory, backend, container=True)

    assert placement.status is BackendStatus.ABSENT
    assert [location for location, _ in placement.unusable] == [Location(NS10)]


def test_backend_on_loopback_is_ignored() -> None:
    inventory = _inventory((NS10, (interface("lo", "10.200.59.10/32"),)))

    placement = locate_backend(inventory, ip_address("10.200.59.10"), container=True)

    assert placement.status is BackendStatus.ABSENT


@pytest.mark.parametrize("backend", ["127.0.0.1/8", "::1/128"])
def test_host_loopback_backend_is_accepted(backend: str) -> None:
    lo = interface("lo", backend)
    ip = lo.addresses[0].ip
    inventory = _inventory((NS10, (lo,)), host=(lo,))
    assert locate_backend(inventory, ip, container=False).location == HOST
    assert locate_backend(inventory, ip, container=True).status is BackendStatus.ABSENT


def test_host_target_looks_only_at_the_host() -> None:
    inventory = _inventory(
        (NS10, (interface("eth0", "192.0.2.10/24"),)),
        host=(LO, interface("eth0", "192.0.2.10/24")),
    )

    placement = locate_backend(inventory, ip_address("192.0.2.10"), container=False)

    assert placement.location == HOST
    assert not placement.on_host


def test_locate_address_sees_every_interface_everywhere() -> None:
    inventory = _inventory(
        (NS10, (interface("lo", "10.200.100.30/32"),)),
        host=(interface("lo", "127.0.0.1/8", "10.200.100.30/32"),),
    )

    found = locate_address(inventory, ip_address("10.200.100.30"))

    assert [location for location, _ in found] == [HOST, Location(NS10)]


def test_unreadable_namespace_is_recorded() -> None:
    gone = namespace("gone", 9)

    def respond(argv: tuple[str, ...]) -> str | Exception:
        if argv[0] == "nsenter" and str(gone.fd) in argv[1]:
            return CommandError("nsenter: cannot open namespace")
        return "[]"

    inventory = take_inventory(Iproute(FakeRunner(respond)), Discovery([NS10, gone]))

    assert [ns.name for ns, _ in inventory.namespaces] == ["ns10"]
    assert inventory.unreadable == {"gone": "nsenter: cannot open namespace"}


def test_backend_on_two_interfaces_of_one_namespace_is_found_once() -> None:
    """Multihomed container: exactly one namespace holds the backend, whatever the interfaces."""
    inventory = _inventory(
        (NS10, (interface("eth0", "10.200.59.10/24"), interface("eth1", "10.200.59.10/24")))
    )

    placement = locate_backend(inventory, ip_address("10.200.59.10"), container=True)

    assert placement.status is BackendStatus.FOUND
    assert placement.matches == (Location(NS10),)
