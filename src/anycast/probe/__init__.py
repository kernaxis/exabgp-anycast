"""Probes: TCP, HTTP, HTTPS and DNS, from the host or from inside a namespace (ADR-0007).

Built-in probes register themselves on import. A new protocol is a module in this package with a
`@register("<scheme>")` function, imported below, and its check model in `config/checks.py`.
"""

from . import dns, http, tcp  # noqa: F401 - imported for their registration
from .base import Deadline, Endpoint, ProbeFailure, ProbeResult, probe, register, schemes

__all__ = [
    "Deadline",
    "Endpoint",
    "ProbeFailure",
    "ProbeResult",
    "probe",
    "register",
    "schemes",
]
