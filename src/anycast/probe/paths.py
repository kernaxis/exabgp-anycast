"""Structural checks on the host's path to a backend or a VIP, made before probing (ADR-0007).

They return the problem found, or None. A probe that succeeds through an unexpected path proves
nothing: the backend must be reached directly, and a managed VIP through the controller's route.
"""

from ..config.types import IPAddress
from ..netns.iproute import Iproute


def backend_path_problem(iproute: Iproute, backend: IPAddress) -> str | None:
    """The backend is on a connected network of the host, not behind a gateway."""
    route = iproute.route_get(backend)
    if route.gateway is not None:
        return f"backend {backend} is reached through {route.gateway}, not directly"
    return None


def managed_vip_path_problem(iproute: Iproute, vip: IPAddress, backend: IPAddress) -> str | None:
    """A managed container VIP is reached through the controller's route to its backend."""
    route = iproute.route_get(vip)
    if route.gateway != backend:
        via = route.gateway or f"dev {route.device or '?'}"
        return f"VIP {vip} is reached through {via}, not through backend {backend}"
    return None
