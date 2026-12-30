"""The resolved configuration: inheritance applied, every rule checked, immutable.

This is the only configuration form the rest of the controller sees (ADR-0008). Services and
families are sorted, so anything derived from it is deterministic.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from ipaddress import IPv4Address
from typing import Literal

from .checks import Healthcheck
from .model import RoutingMode, VipTarget
from .types import Family, IPAddress

type NextHop = IPAddress | Literal["self"]


@dataclass(frozen=True)
class Neighbor:
    address: IPv4Address
    peer_as: int
    families: tuple[Family, ...]


@dataclass(frozen=True)
class BgpSession:
    router_id: IPv4Address
    local_address: IPv4Address
    local_as: int
    hold_time: int
    neighbor: Neighbor


@dataclass(frozen=True)
class Runtime:
    namespace_dir: str
    state_dir: str
    generated_dir: str
    route_protocol: int
    probe_concurrency: int
    drain_timeout: float

    @property
    def bgp_socket(self) -> str:
        """UNIX socket the controller listens on for the bridge helper (ADR-0002)."""
        return f"{self.generated_dir}/bgp/bgp.sock"


@dataclass(frozen=True)
class FamilyService:
    """One (service, family) pair: the unit of state, probing and announcement (ADR-0006)."""

    service: str
    family: Family
    vip: IPAddress
    backend: IPAddress
    vip_target: VipTarget
    routing_mode: RoutingMode
    next_hop: NextHop
    med: int | None
    healthcheck: Healthcheck


@dataclass(frozen=True)
class Service:
    name: str
    enabled: bool
    families: tuple[FamilyService, ...]


@dataclass(frozen=True)
class ResolvedConfig:
    site: str
    bgp: BgpSession
    runtime: Runtime
    services: tuple[Service, ...]

    def active_families(self) -> Iterator[FamilyService]:
        for service in self.services:
            if service.enabled:
                yield from service.families
