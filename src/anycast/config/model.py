"""Input models: the YAML contract, version 1, as the operator writes it.

These models only check shape and scalar ranges. Inheritance (defaults < service < family) and
rules that span several fields are applied by `resolve`, which turns them into `ResolvedConfig`.

Overridable fields left out are `None`; writing `null` for them is refused, because "inherit" and
"explicitly nothing" must not look alike. The one exception is `med`, where `null` means "send no
MED attribute" and absence means "inherit": the two are told apart through `model_fields_set`.
"""

from ipaddress import IPv4Address, IPv6Address
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, with_config

from .types import (
    AnyIP,
    Asn,
    Count,
    DrainSeconds,
    Family,
    HoldTime,
    IPv4,
    Med,
    Name,
    Port,
    PrintableText,
    RouteProtocol,
    SafePath,
    Seconds,
    parse_address,
)

_STRICT = ConfigDict(strict=True, extra="forbid", frozen=True)

type RoutingMode = Literal["managed", "external"]
type VipTarget = Literal["host", "container"]
type Scheme = Literal["tcp", "http", "https", "dns"]
type DnsType = Literal["A", "AAAA", "CAA", "CNAME", "MX", "NS", "PTR", "SOA", "SRV", "TXT"]
type DnsRcode = Literal["NOERROR", "NXDOMAIN", "SERVFAIL", "REFUSED"]
StatusCode = Annotated[int, Field(ge=100, le=599)]


def _drop_null(schema: dict[str, Any]) -> None:
    variants = [variant for variant in schema.pop("anyOf") if variant != {"type": "null"}]
    schema.pop("default", None)
    if len(variants) == 1:
        schema.update(variants[0])
    else:
        schema["anyOf"] = variants


def _optional_not_null() -> Any:
    """Default for a field that may be left out but not set to null (null refused by a validator).

    `None` stands for "absent" internally; the JSON Schema does not advertise null.
    """
    return Field(default=None, json_schema_extra=_drop_null)


def _reject_null(value: Any) -> Any:
    if value is None:
        raise ValueError("cannot be null; leave the field out instead")
    return value


class StrictModel(BaseModel):
    model_config = _STRICT


# --- Healthcheck patches -------------------------------------------------------------------------
# Patches are TypedDicts: a validated patch only holds the keys the operator wrote, which is exactly
# what a field-by-field merge needs. Which keys are valid for which scheme is checked once merged.


@with_config(_STRICT)
class ExpectedStatusPatch(TypedDict, total=False):
    min: StatusCode
    max: StatusCode


@with_config(_STRICT)
class DnsPatch(TypedDict, total=False):
    name: PrintableText
    type: DnsType
    transport: Literal["udp", "tcp"]
    fallback_tcp: bool
    expected_rcode: DnsRcode
    expected_answers: Annotated[list[PrintableText], Field(min_length=1, max_length=32)]


@with_config(_STRICT)
class HealthcheckPatch(TypedDict, total=False):
    scheme: Scheme
    port: Port
    interval: Seconds
    fast_interval: Seconds
    cycle_timeout: Seconds
    probe_timeout: Seconds
    rise: Count
    fall: Count
    host: PrintableText
    path: PrintableText
    expected_status: ExpectedStatusPatch
    verify_tls: bool
    ca_file: SafePath
    dns: DnsPatch


# --- Next hop ------------------------------------------------------------------------------------


def _parse_next_hop(value: object) -> object:
    if not isinstance(value, str):
        raise ValueError("must be 'backend', 'self' or an IP address")
    if value == "implicit":
        raise ValueError(
            "'implicit' is not supported: use 'self' to announce the session's local address"
        )
    if value in ("backend", "self"):
        return value
    return parse_address(value)


NextHopInput = Annotated[
    Literal["backend", "self"] | IPv4Address | IPv6Address, BeforeValidator(_parse_next_hop)
]


# --- Sections ------------------------------------------------------------------------------------


class RoutingInput(StrictModel):
    mode: RoutingMode


class _Overrides(StrictModel):
    """Fields that can be set in `defaults`, then overridden per service, then per family."""

    vip_target: VipTarget | None = _optional_not_null()
    routing: RoutingInput | None = _optional_not_null()
    med: Med | None = None
    healthcheck: HealthcheckPatch | None = _optional_not_null()

    _not_null = field_validator("vip_target", "routing", "healthcheck", mode="before")(_reject_null)


class FamilyInput(_Overrides):
    vip: AnyIP
    backend: AnyIP
    next_hop: NextHopInput


class ServiceInput(_Overrides):
    enabled: bool = True
    ipv4: FamilyInput | None = _optional_not_null()
    ipv6: FamilyInput | None = _optional_not_null()

    _family_not_null = field_validator("ipv4", "ipv6", mode="before")(_reject_null)

    def families(self) -> list[tuple[Family, FamilyInput]]:
        declared: list[tuple[Family, FamilyInput | None]] = [
            ("ipv4", self.ipv4),
            ("ipv6", self.ipv6),
        ]
        return [(family, config) for family, config in declared if config is not None]


class DefaultsInput(StrictModel):
    vip_target: VipTarget | None = _optional_not_null()
    med: Med | None = 100
    healthcheck: HealthcheckPatch = Field(default_factory=lambda: HealthcheckPatch())

    _not_null = field_validator("vip_target", mode="before")(_reject_null)


class NeighborInput(StrictModel):
    address: AnyIP
    peer_as: Asn
    families: Annotated[list[Family], Field(min_length=1, max_length=2)]


class BgpInput(StrictModel):
    router_id: IPv4
    local_address: AnyIP
    local_as: Asn
    hold_time: HoldTime
    neighbors: Annotated[list[NeighborInput], Field(min_length=1)]


class RuntimeInput(StrictModel):
    namespace_dir: SafePath = "/host-netns"
    state_dir: SafePath = "/var/lib/anycast"
    generated_dir: SafePath = "/run/anycast"
    route_protocol: RouteProtocol = 200
    probe_concurrency: Annotated[int, Field(ge=1, le=64)] = 8
    drain_timeout: DrainSeconds = 5.0


class ConfigInput(StrictModel):
    version: Literal[1]
    site: Name
    routing: RoutingInput
    bgp: BgpInput
    defaults: DefaultsInput = Field(default_factory=DefaultsInput)
    runtime: RuntimeInput = Field(default_factory=RuntimeInput)
    services: Annotated[dict[Name, ServiceInput], Field(min_length=1, max_length=64)]
