"""Turn the validated input into `ResolvedConfig`: apply inheritance, then cross-field rules.

Inheritance is `defaults < service < family` for `vip_target`, `routing`, `med` and `healthcheck`.
Healthcheck objects merge field by field (nested objects too); lists are replaced, never merged.
Every problem is collected, so one run reports all of them.
"""

from collections.abc import Mapping
from ipaddress import IPv4Address, IPv6Address
from typing import Any

from pydantic import ValidationError

from .checks import CHECK_MODELS, Healthcheck
from .errors import ConfigError, FieldPath, IssueCollector, issues_from_validation_error
from .model import BgpInput, ConfigInput, DefaultsInput, FamilyInput, RuntimeInput, ServiceInput
from .resolved import (
    BgpSession,
    FamilyService,
    Neighbor,
    NextHop,
    ResolvedConfig,
    Runtime,
    Service,
)
from .types import Family, IPAddress, family_of


def resolve(document: ConfigInput) -> ResolvedConfig:
    issues = IssueCollector()
    bgp = _resolve_bgp(document.bgp, issues)
    session_family = family_of(document.bgp.local_address)
    services = tuple(
        _resolve_service(name, service, document, session_family, issues)
        for name, service in sorted(document.services.items())
    )
    if bgp is not None:
        _check_families_carried(services, bgp.neighbor, issues)
    _check_address_conflicts(services, issues)
    issues.raise_if_any()
    if bgp is None:  # defensive: every reason for None is recorded as an issue
        raise ConfigError.single("invalid BGP session", ("bgp",))
    return ResolvedConfig(
        site=document.site,
        bgp=bgp,
        runtime=_resolve_runtime(document.runtime),
        services=services,
    )


# --- BGP session ---------------------------------------------------------------------------------


def _resolve_bgp(bgp: BgpInput, issues: IssueCollector) -> BgpSession | None:
    if bgp.router_id.is_unspecified:
        issues.add(("bgp", "router_id"), "must not be the unspecified address")
    local = bgp.local_address
    if not isinstance(local, IPv4Address):
        issues.add(("bgp", "local_address"), "V1 supports only an IPv4 BGP session")
    elif local.is_unspecified or local.is_multicast:
        issues.add(("bgp", "local_address"), "must be a unicast address")
    if len(bgp.neighbors) > 1:
        issues.add(("bgp", "neighbors"), "V1 supports exactly one neighbor")
    neighbor = bgp.neighbors[0]
    path = ("bgp", "neighbors", 0)
    if not isinstance(neighbor.address, IPv4Address):
        issues.add((*path, "address"), "V1 supports only an IPv4 BGP session")
    elif neighbor.address == local:
        issues.add((*path, "address"), "must differ from bgp.local_address")
    if len(set(neighbor.families)) != len(neighbor.families):
        issues.add((*path, "families"), "must not list a family twice")
    if not (isinstance(local, IPv4Address) and isinstance(neighbor.address, IPv4Address)):
        return None
    return BgpSession(
        router_id=bgp.router_id,
        local_address=local,
        local_as=bgp.local_as,
        hold_time=bgp.hold_time,
        neighbor=Neighbor(
            address=neighbor.address,
            peer_as=neighbor.peer_as,
            families=tuple(sorted(set(neighbor.families))),
        ),
    )


def _check_families_carried(
    services: tuple[Service, ...], neighbor: Neighbor, issues: IssueCollector
) -> None:
    for service in services:
        if not service.enabled:
            continue
        for entry in service.families:
            if entry.family not in neighbor.families:
                issues.add(
                    ("services", entry.service, entry.family),
                    f"family {entry.family} is not negotiated with the neighbor",
                )


# --- Services ------------------------------------------------------------------------------------


def _resolve_service(
    name: str,
    service: ServiceInput,
    document: ConfigInput,
    session_family: Family,
    issues: IssueCollector,
) -> Service:
    declared = service.families()
    if not declared:
        issues.add(("services", name), "declares neither ipv4 nor ipv6")
    families = []
    for family, config in declared:
        resolved = _resolve_family(name, family, service, config, document, session_family, issues)
        if resolved is not None:
            families.append(resolved)
    return Service(name=name, enabled=service.enabled, families=tuple(families))


def _resolve_family(
    name: str,
    family: Family,
    service: ServiceInput,
    config: FamilyInput,
    document: ConfigInput,
    session_family: Family,
    issues: IssueCollector,
) -> FamilyService | None:
    path: FieldPath = ("services", name, family)
    before = issues.count
    defaults = document.defaults

    vip_target = config.vip_target or service.vip_target or defaults.vip_target
    _check_address((*path, "vip"), config.vip, family, issues, allow_loopback=False)
    _check_address(
        (*path, "backend"), config.backend, family, issues, allow_loopback=vip_target == "host"
    )
    if config.vip == config.backend:
        issues.add((*path, "vip"), "must differ from the backend")

    if vip_target is None:
        issues.add(path, "vip_target is not set at family, service or defaults level")
    routing = config.routing or service.routing or document.routing
    next_hop = _resolve_next_hop((*path, "next_hop"), config, family, session_family, issues)
    healthcheck = _resolve_healthcheck((*path, "healthcheck"), defaults, service, config, issues)

    if issues.count != before or vip_target is None or next_hop is None or healthcheck is None:
        return None
    return FamilyService(
        service=name,
        family=family,
        vip=config.vip,
        backend=config.backend,
        vip_target=vip_target,
        routing_mode=routing.mode,
        next_hop=next_hop,
        med=_resolve_med(defaults, service, config),
        healthcheck=healthcheck,
    )


def _check_address(
    path: FieldPath,
    address: IPAddress,
    family: Family,
    issues: IssueCollector,
    *,
    allow_loopback: bool,
) -> None:
    if family_of(address) != family:
        issues.add(path, f"must be an {family} address")
        return
    # IPv6 ::1 is also described as reserved by ipaddress. Treat loopback by the
    # explicit placement rule, rather than accidentally rejecting valid host services.
    if address.is_loopback:
        problem = None if allow_loopback else "a loopback address"
    else:
        problem = _unusable_reason(address)
    if problem is not None:
        issues.add(path, f"must not be {problem}")


def _unusable_reason(address: IPAddress) -> str | None:
    if address.is_unspecified:
        return "the unspecified address"
    if address.is_multicast:
        return "a multicast address"
    if address.is_link_local:
        return "a link-local address"
    if address.is_reserved:
        return "a reserved address"
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return "an IPv4-mapped IPv6 address"
    return None


def _resolve_next_hop(
    path: FieldPath,
    config: FamilyInput,
    family: Family,
    session_family: Family,
    issues: IssueCollector,
) -> NextHop | None:
    value = config.next_hop
    if isinstance(value, str):
        if value == "backend":
            # Loopback backends are valid (host target) but never reachable from the peer.
            if config.backend.is_loopback:
                issues.add(
                    path, "'backend' is a loopback address; use 'self' or an explicit address"
                )
                return None
            return config.backend
        if family != session_family:
            # ExaBGP resolves `self` to the session's local address, of the other family (E3).
            issues.add(path, f"'self' is only valid for the session family ({session_family})")
            return None
        return "self"
    if family_of(value) != family:
        issues.add(path, f"must be an {family} address")
        return None
    problem = _unusable_reason(value) or ("a loopback address" if value.is_loopback else None)
    if problem is not None:
        issues.add(path, f"must not be {problem}")
        return None
    return value


def _resolve_med(defaults: DefaultsInput, service: ServiceInput, config: FamilyInput) -> int | None:
    med = defaults.med
    for level in (service, config):
        if "med" in level.model_fields_set:
            med = level.med
    return med


def _resolve_healthcheck(
    path: FieldPath,
    defaults: DefaultsInput,
    service: ServiceInput,
    config: FamilyInput,
    issues: IssueCollector,
) -> Healthcheck | None:
    merged: dict[str, Any] = {}
    for patch in (defaults.healthcheck, service.healthcheck, config.healthcheck):
        if patch is not None:
            merged = _merge(merged, patch)
    scheme = merged.get("scheme")
    if scheme is None:
        issues.add(path, "scheme is not set at family, service or defaults level")
        return None
    model = CHECK_MODELS[scheme]
    try:
        return model.model_validate(merged)
    except ValidationError as error:
        for issue in issues_from_validation_error(error, path):
            message = issue.message
            if message == "unknown field":
                message = f"not valid for scheme '{scheme}'"
            issues.add(issue.path, message)
        return None


def _merge(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _check_address_conflicts(services: tuple[Service, ...], issues: IssueCollector) -> None:
    """Among enabled services: VIPs are unique, and no VIP is another service's backend."""
    active = [entry for service in services if service.enabled for entry in service.families]
    vip_owner: dict[IPAddress, str] = {}
    backend_owners: dict[IPAddress, list[str]] = {}
    for entry in active:
        backend_owners.setdefault(entry.backend, []).append(entry.service)
    for entry in active:
        path = ("services", entry.service, entry.family, "vip")
        owner = vip_owner.setdefault(entry.vip, entry.service)
        if owner != entry.service:
            issues.add(path, f"{entry.vip} is already the VIP of service '{owner}'")
        others = [name for name in backend_owners.get(entry.vip, []) if name != entry.service]
        if others:
            issues.add(path, f"{entry.vip} is the backend of service '{others[0]}'")


# --- Runtime -------------------------------------------------------------------------------------


def _resolve_runtime(runtime: RuntimeInput) -> Runtime:
    return Runtime(
        namespace_dir=runtime.namespace_dir,
        state_dir=runtime.state_dir,
        generated_dir=runtime.generated_dir,
        route_protocol=runtime.route_protocol,
        probe_concurrency=runtime.probe_concurrency,
        drain_timeout=runtime.drain_timeout,
    )
