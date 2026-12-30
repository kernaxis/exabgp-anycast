"""What every probe shares: the endpoint, the deadline, the result, and the registry (ADR-0007).

A probe is a function registered for a healthcheck `scheme`. It returns a short description of
what it proved, or raises `ProbeFailure`. Adding a protocol is one module with one registered
function, plus its check model in `config/checks.py`; nothing else changes.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..config.checks import Healthcheck
from ..config.types import IPAddress
from ..netns.discovery import PinnedNamespace


class ProbeFailure(Exception):
    """The probe ran and the service did not answer as expected."""


@dataclass(frozen=True)
class Endpoint:
    """An address probed from a namespace: the host's when `namespace` is None."""

    ip: IPAddress
    namespace: PinnedNamespace | None = None

    def __str__(self) -> str:
        where = "host" if self.namespace is None else self.namespace.name
        return f"{self.ip} from {where}"


class Deadline:
    """A monotonic point in time. Every blocking call gets the time left, never a fixed timeout."""

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._end = clock() + seconds

    def remaining(self) -> float:
        """Seconds left; raises ProbeFailure once the deadline has passed."""
        left = self._end - self._clock()
        if left <= 0:
            raise ProbeFailure("deadline exceeded")
        return left

    def within(self, seconds: float) -> "Deadline":
        """A deadline at most `seconds` away, and never later than this one."""
        return Deadline(min(seconds, max(self._end - self._clock(), 0.0)), self._clock)


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    detail: str
    duration: float  # seconds


type ProbeFunction = Callable[[Any, Endpoint, Deadline], str]
_PROBES: dict[str, ProbeFunction] = {}


def register(scheme: str) -> Callable[[ProbeFunction], ProbeFunction]:
    """Register the probe for `scheme` (the `scheme` field of its check model)."""

    def decorate(function: ProbeFunction) -> ProbeFunction:
        if scheme in _PROBES:
            raise ValueError(f"a probe is already registered for scheme '{scheme}'")
        _PROBES[scheme] = function
        return function

    return decorate


def schemes() -> frozenset[str]:
    return frozenset(_PROBES)


def probe(check: Healthcheck, endpoint: Endpoint, deadline: Deadline) -> ProbeResult:
    """Run the probe for `check` against `endpoint` within `probe_timeout` and `deadline`.

    Network errors, timeouts and unexpected answers are failures, never exceptions. A scheme with
    no registered probe is a programming error and raises LookupError.
    """
    function = _PROBES.get(check.scheme)
    if function is None:
        raise LookupError(f"no probe registered for scheme '{check.scheme}'")
    started = time.monotonic()
    try:
        detail = function(check, endpoint, deadline.within(check.probe_timeout))
    except ProbeFailure as exc:
        return ProbeResult(False, f"{endpoint}: {exc}", time.monotonic() - started)
    except OSError as exc:  # refused, unreachable, timed out, TLS errors (ssl.SSLError)
        reason = exc.strerror or str(exc) or type(exc).__name__
        return ProbeResult(False, f"{endpoint}: {reason}", time.monotonic() - started)
    return ProbeResult(True, f"{endpoint}: {detail}", time.monotonic() - started)
