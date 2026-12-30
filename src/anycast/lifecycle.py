"""Health state of one (service, family) and what follows from it (ADR-0006).

Pure: no I/O, no clock. The cycle feeds a verdict per family; `step` returns the new state, and
the cycle announces or withdraws when `announced` changes.
"""

from dataclasses import dataclass
from enum import StrEnum

from .config import FamilyService
from .config.checks import Timing
from .dataplane import Want


class Verdict(StrEnum):
    OK = "ok"  # backend and VIP answered
    FAILED = "failed"  # applicative: a probe failed; counts towards `fall`
    STRUCTURAL = "structural"  # placement, conflict, path or iproute2: withdrawn at once


@dataclass(frozen=True)
class FamilyState:
    """`streak` counts consecutive results against the current state: successes while not
    announced (rising), failures while announced (falling). `blocked` is set when ExaBGP refused
    an announcement: never announced again until the controller restarts."""

    announced: bool = False
    streak: int = 0
    blocked: bool = False

    @property
    def name(self) -> str:
        if self.blocked:
            return "blocked"
        if self.announced:
            return "falling" if self.streak else "up"
        return "rising" if self.streak else "down"


DOWN = FamilyState()
UP = FamilyState(announced=True)
BLOCKED = FamilyState(blocked=True)


def step(state: FamilyState, verdict: Verdict, timing: Timing) -> FamilyState:
    """No optimistic UP: `rise` consecutive successes before announcing, `fall` consecutive
    applicative failures before withdrawing, and a structural error withdraws at once."""
    if state.blocked:
        return state
    if verdict is Verdict.STRUCTURAL:
        return DOWN
    if state.announced:
        if verdict is Verdict.OK:
            return UP
        failures = state.streak + 1
        return DOWN if failures >= timing.fall else FamilyState(announced=True, streak=failures)
    if verdict is not Verdict.OK:
        return DOWN
    successes = state.streak + 1
    return UP if successes >= timing.rise else FamilyState(streak=successes)


def want(entry: FamilyService, state: FamilyState, backend_ok: bool) -> Want:
    """What to install for a family this cycle.

    The local path (host VIP, managed route) exists while the family is announced, and as soon as
    its backend answers, so that the VIP can be probed before the first announcement. A container
    VIP stays while the service is active, whatever its health (D4): removing it on DOWN would
    make the dataplane oscillate for as long as the cause persists.
    """
    local = not state.blocked and (state.announced or backend_ok)
    return Want(vip=local or entry.vip_target == "container", route=local)


def steady_want(entry: FamilyService, state: FamilyState) -> Want:
    """After probing, keep the local path only while announced or confirmed rising.

    Backend health alone permits a temporary path for recovery probes, not a persistent route
    or host VIP after the VIP has failed. Keep the container VIP while its backend is placed.
    """
    local = not state.blocked and (state.announced or state.streak > 0)
    return Want(vip=local or entry.vip_target == "container", route=local)


def interval(timing: Timing, state: FamilyState) -> float:
    """`fast_interval` while rising or falling, `interval` otherwise."""
    return timing.fast_interval if state.streak else timing.interval
