"""The pure reconciliation plan: ownership by signature, conflicts, fail-closed cases (ADR-0003)."""

from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Any

import pytest

from anycast.config import ResolvedConfig, load_config
from anycast.dataplane import Applied, Plan, Problem, Want, make_plan
from anycast.dataplane.plan import AddRoute, AddVip, FamilyKey, RemoveRoute, RemoveVip
from anycast.netns.discovery import PinnedNamespace
from anycast.netns.inventory import HOST, Inventory, Location
from anycast.netns.iproute import Interface, Route

from ..factory import base_config, write_config
from ..fakes import address, interface, namespace

VIP = "10.200.100.30"
BACKEND = "10.200.59.10"
VIP6 = "fd00:200:100::30"
BACKEND6 = "fd00:200:59::10"
WEB = namespace("web", 10)
OTHER = namespace("other", 11)
WEB4: FamilyKey = ("web", "ipv4")
WEB6: FamilyKey = ("web", "ipv6")
NO_APPLIED = Applied()
BOTH = Want(vip=True, route=True)


def _config(
    tmp_path: Path,
    *,
    mode: str = "managed",
    target: str = "container",
    enabled: bool = True,
    extra: dict[str, Any] | None = None,
) -> ResolvedConfig:
    data = base_config()
    data["routing"] = {"mode": mode}
    data["defaults"]["vip_target"] = target
    data["services"]["web"]["enabled"] = enabled
    data["services"].update(extra or {})
    return load_config(write_config(tmp_path, data))


type View = tuple[PinnedNamespace, tuple[Interface, ...]]


def _ns(pinned: PinnedNamespace, *interfaces: Interface) -> View:
    return pinned, interfaces


def _route(dst: str = VIP, gateway: str | None = BACKEND, protocol: int = 200) -> Route:
    return Route(ip_network(dst), ip_address(gateway) if gateway else None, "br0", protocol)


def _plan(
    config: ResolvedConfig,
    wants: dict[FamilyKey, Want],
    *namespaces: View,
    host: tuple[Interface, ...] = (interface("lo", "127.0.0.1/8"),),
    routes: tuple[Route, ...] = (),
    applied: Applied = NO_APPLIED,
    complete: bool = True,
) -> Plan:
    inventory = Inventory(host=host, namespaces=list(namespaces))
    return make_plan(config, wants, inventory, routes, applied, complete=complete)


def _problems(plan: Plan, key: FamilyKey = WEB4) -> list[Problem]:
    return [issue.problem for issue in plan.issues.get(key, [])]


WEB_BACKENDS = _ns(WEB, interface("eth0", f"{BACKEND}/24", f"{BACKEND6}/64"))


def test_wanted_vip_and_route_are_added_in_the_backend_namespace(tmp_path: Path) -> None:
    plan = _plan(_config(tmp_path), {WEB4: BOTH}, WEB_BACKENDS)

    assert plan.actions == [
        AddVip(WEB4, Location(WEB), ip_address(VIP), ip_address(BACKEND)),
        AddRoute(WEB4, ip_network(f"{VIP}/32"), ip_address(BACKEND)),
    ]
    assert _problems(plan) == []
    assert plan.recorded(Applied()) == Applied(
        frozenset({ip_address(VIP)}), frozenset({ip_network(f"{VIP}/32")})
    )


def test_converged_state_plans_nothing(tmp_path: Path) -> None:
    """T05: once converged, a cycle changes nothing."""
    web = _ns(WEB, interface("lo", f"{VIP}/32"), interface("eth0", f"{BACKEND}/24"))

    plan = _plan(_config(tmp_path), {WEB4: BOTH}, web, routes=(_route(),))

    assert plan.actions == []
    assert _problems(plan) == []


def test_vip_of_our_signature_in_the_wrong_namespace_is_moved(tmp_path: Path) -> None:
    """Exact address matching: the VIP sits next to a look-alike backend (.102 for .10)."""
    other = _ns(OTHER, interface("lo", f"{VIP}/32"), interface("eth0", "10.200.59.102/24"))

    plan = _plan(_config(tmp_path), {WEB4: Want(vip=True)}, WEB_BACKENDS, other)

    assert plan.actions == [
        RemoveVip(WEB4, Location(OTHER), address(f"{VIP}/32", "lo")),
        AddVip(WEB4, Location(WEB), ip_address(VIP), ip_address(BACKEND)),
    ]


def test_vip_of_our_signature_on_the_host_is_removed(tmp_path: Path) -> None:
    host = (interface("lo", "127.0.0.1/8", f"{VIP}/32"),)

    plan = _plan(_config(tmp_path), {WEB4: Want(vip=True)}, WEB_BACKENDS, host=host)

    assert RemoveVip(WEB4, HOST, address(f"{VIP}/32", "lo")) in plan.actions


@pytest.mark.parametrize(
    "foreign",
    [interface("eth1", f"{VIP}/32"), interface("lo", f"{VIP}/24")],
    ids=["other-interface", "other-prefix"],
)
def test_foreign_vip_shape_is_a_conflict_and_never_touched(
    tmp_path: Path, foreign: Interface
) -> None:
    """T04: an object on our address but not of our signature belongs to someone else."""
    other = _ns(OTHER, foreign)

    plan = _plan(_config(tmp_path), {WEB4: Want(vip=True)}, WEB_BACKENDS, other)

    assert plan.actions == []
    assert _problems(plan) == [Problem.CONFLICT]


def test_absent_backend_is_an_error_and_its_vip_is_removed(tmp_path: Path) -> None:
    """D4: a container VIP stays while its backend is there, and goes once it disappears."""
    web = _ns(WEB, interface("lo", f"{VIP}/32"))

    plan = _plan(_config(tmp_path), {WEB4: BOTH}, web, routes=(_route(),))

    assert _problems(plan) == [Problem.ERROR]
    assert plan.actions == [
        RemoveVip(WEB4, Location(WEB), address(f"{VIP}/32", "lo")),
        RemoveRoute(WEB4, _route()),
    ]


def test_ambiguous_backend_is_an_error_and_nothing_is_added(tmp_path: Path) -> None:
    other = _ns(OTHER, interface("eth0", f"{BACKEND}/24"))

    plan = _plan(_config(tmp_path), {WEB4: BOTH}, WEB_BACKENDS, other)

    assert plan.actions == []
    (issue,) = plan.issues[WEB4]
    assert issue.problem is Problem.ERROR
    assert "ambiguous" in issue.reason


def test_unwanted_resources_are_removed(tmp_path: Path) -> None:
    web = _ns(WEB, interface("lo", f"{VIP}/32"), interface("eth0", f"{BACKEND}/24"))

    plan = _plan(_config(tmp_path), {}, web, routes=(_route(),))

    assert plan.actions == [
        RemoveVip(WEB4, Location(WEB), address(f"{VIP}/32", "lo")),
        RemoveRoute(WEB4, _route()),
    ]


def test_container_vip_kept_while_route_withdrawn(tmp_path: Path) -> None:
    """ADR-0006 D4: DOWN keeps the container VIP and removes the managed route."""
    web = _ns(WEB, interface("lo", f"{VIP}/32"), interface("eth0", f"{BACKEND}/24"))

    plan = _plan(_config(tmp_path), {WEB4: Want(vip=True)}, web, routes=(_route(),))

    assert plan.actions == [RemoveRoute(WEB4, _route())]


def test_disabled_service_resources_are_removed(tmp_path: Path) -> None:
    """T16: `enabled: false` wants nothing, whatever the caller asks."""
    web = _ns(WEB, interface("lo", f"{VIP}/32"), interface("eth0", f"{BACKEND}/24"))

    plan = _plan(_config(tmp_path, enabled=False), {WEB4: BOTH}, web, routes=(_route(),))

    assert [type(action) for action in plan.actions] == [RemoveVip, RemoveRoute]


def test_removed_service_resources_are_found_through_applied(tmp_path: Path) -> None:
    """T16: a service gone from the configuration is known only from applied.json."""
    gone_vip, gone_backend = "10.200.100.40", "10.200.59.40"
    other = _ns(OTHER, interface("lo", f"{gone_vip}/32"), interface("eth0", f"{gone_backend}/24"))
    route = _route(gone_vip, gone_backend)
    applied = Applied(frozenset({ip_address(gone_vip)}), frozenset({route.destination}))

    remembered = _plan(_config(tmp_path), {}, other, routes=(route,), applied=applied)
    forgotten = _plan(_config(tmp_path), {}, other, routes=(route,))

    assert remembered.actions == [
        RemoveVip(None, Location(OTHER), address(f"{gone_vip}/32", "lo")),
        RemoveRoute(None, route),
    ]
    assert forgotten.actions == []  # applied.json lost: left in place, never guessed


def test_unknown_full_length_address_on_lo_is_never_touched(tmp_path: Path) -> None:
    other = _ns(OTHER, interface("lo", "10.200.100.99/32"))

    plan = _plan(_config(tmp_path), {WEB4: Want(vip=True)}, WEB_BACKENDS, other)

    assert all(not isinstance(action, RemoveVip) for action in plan.actions)


def test_managed_route_with_stale_gateway_is_replaced(tmp_path: Path) -> None:
    stale = _route(gateway="10.200.59.99")

    plan = _plan(_config(tmp_path), {WEB4: Want(route=True)}, WEB_BACKENDS, routes=(stale,))

    assert plan.actions == [
        RemoveRoute(WEB4, stale),
        AddRoute(WEB4, ip_network(f"{VIP}/32"), ip_address(BACKEND)),
    ]


def test_duplicate_owned_routes_keep_one(tmp_path: Path) -> None:
    first, second = _route(), Route(ip_network(f"{VIP}/32"), ip_address(BACKEND), "br1", 200)

    plan = _plan(_config(tmp_path), {WEB4: Want(route=True)}, WEB_BACKENDS, routes=(first, second))

    assert plan.actions == [RemoveRoute(WEB4, second)]


def test_foreign_route_on_our_prefix_is_a_conflict(tmp_path: Path) -> None:
    """T07: a static or BIRD route to the VIP is never overwritten nor deleted."""
    foreign = _route(protocol=4)

    plan = _plan(_config(tmp_path), {WEB4: BOTH}, WEB_BACKENDS, routes=(foreign,))

    assert plan.actions == [AddVip(WEB4, Location(WEB), ip_address(VIP), ip_address(BACKEND))]
    assert _problems(plan) == [Problem.CONFLICT]


def test_our_protocol_towards_an_unowned_prefix_is_never_touched(tmp_path: Path) -> None:
    unrelated = _route(dst="10.200.100.99", gateway="10.200.59.99")

    plan = _plan(_config(tmp_path), {}, WEB_BACKENDS, routes=(unrelated,))

    assert plan.actions == []


def test_external_mode_never_writes_nor_deletes_a_route(tmp_path: Path) -> None:
    """T08: external routing owns no route, not even one carrying our protocol."""
    config = _config(tmp_path, mode="external")

    plan = _plan(config, {WEB4: BOTH}, WEB_BACKENDS, routes=(_route(),))

    assert plan.actions == [AddVip(WEB4, Location(WEB), ip_address(VIP), ip_address(BACKEND))]
    assert _problems(plan) == []


def test_host_target_puts_the_vip_on_the_host_and_owns_no_route(tmp_path: Path) -> None:
    """T07: a host VIP needs no route (no gateway through itself)."""
    host = (interface("lo", "127.0.0.1/8"), interface("eth0", f"{BACKEND}/24"))

    plan = _plan(_config(tmp_path, target="host"), {WEB4: BOTH}, host=host, routes=(_route(),))

    assert plan.actions == [AddVip(WEB4, HOST, ip_address(VIP), ip_address(BACKEND))]


def test_incomplete_observation_freezes_container_families(tmp_path: Path) -> None:
    """A namespace not seen may hold the backend or the VIP: nothing is changed for them."""
    other = _ns(OTHER, interface("lo", f"{VIP}/32"))

    plan = _plan(_config(tmp_path), {WEB4: BOTH}, WEB_BACKENDS, other, complete=False)

    assert plan.actions == []
    assert _problems(plan) == [Problem.ERROR]


def test_incomplete_observation_does_not_stop_host_families(tmp_path: Path) -> None:
    host = (interface("lo", "127.0.0.1/8"), interface("eth0", f"{BACKEND}/24"))

    plan = _plan(_config(tmp_path, target="host"), {WEB4: BOTH}, host=host, complete=False)

    assert [type(action) for action in plan.actions] == [AddVip]


def test_families_are_independent(tmp_path: Path) -> None:
    """T11: an IPv6 conflict leaves IPv4 untouched, and the reverse."""
    web = _ns(
        WEB,
        interface("lo", f"{VIP}/32", f"{VIP6}/64"),  # IPv6 VIP with a foreign prefix length
        interface("eth0", f"{BACKEND}/24", f"{BACKEND6}/64"),
    )

    plan = _plan(_config(tmp_path), {WEB4: BOTH, WEB6: BOTH}, web, routes=(_route(),))

    assert _problems(plan, WEB4) == []
    assert _problems(plan, WEB6) == [Problem.CONFLICT]
    assert plan.actions == [AddRoute(WEB6, ip_network(f"{VIP6}/128"), ip_address(BACKEND6))]


def test_remembered_route_of_a_family_now_external_is_never_deleted(tmp_path: Path) -> None:
    """A managed family switched to external: its old route stays, external never touches one."""
    applied = Applied(frozenset({ip_address(VIP)}), frozenset({ip_network(f"{VIP}/32")}))
    config = _config(tmp_path, mode="external")

    plan = _plan(config, {WEB4: BOTH}, WEB_BACKENDS, routes=(_route(),), applied=applied)

    assert all(not isinstance(action, RemoveRoute) for action in plan.actions)
