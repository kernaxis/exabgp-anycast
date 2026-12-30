"""The per-family state machine: rise, fall, structural withdrawal, blocking (T12)."""

from ipaddress import ip_address

import pytest

from anycast.config.checks import TcpCheck, Timing
from anycast.config.resolved import FamilyService
from anycast.dataplane import Want
from anycast.lifecycle import (
    BLOCKED,
    DOWN,
    UP,
    FamilyState,
    Verdict,
    interval,
    step,
    want,
)

TIMING = Timing(rise=2, fall=2, interval=5.0, fast_interval=1.0)
OK, FAILED, STRUCTURAL = Verdict.OK, Verdict.FAILED, Verdict.STRUCTURAL


def run(verdicts: list[Verdict], state: FamilyState = DOWN) -> list[str]:
    names = []
    for verdict in verdicts:
        state = step(state, verdict, TIMING)
        names.append(state.name)
    return names


def test_rise_needs_consecutive_successes() -> None:
    assert run([OK, OK]) == ["rising", "up"]
    assert run([OK, FAILED, OK, OK]) == ["rising", "down", "rising", "up"]


def test_fall_needs_consecutive_applicative_failures() -> None:
    assert run([FAILED, FAILED], UP) == ["falling", "down"]
    assert run([FAILED, OK, FAILED, FAILED], UP) == ["falling", "up", "falling", "down"]


def test_structural_error_withdraws_without_waiting_for_fall() -> None:
    assert run([STRUCTURAL], UP) == ["down"]
    assert run([FAILED, STRUCTURAL], UP) == ["falling", "down"]
    assert run([OK, STRUCTURAL, OK]) == ["rising", "down", "rising"]


def test_rise_and_fall_of_one_act_at_once() -> None:
    single = Timing(rise=1, fall=1)
    assert step(DOWN, OK, single) == UP
    assert step(UP, FAILED, single) == DOWN


def test_blocked_is_final_until_restart() -> None:
    assert run([OK, OK, STRUCTURAL], BLOCKED) == ["blocked"] * 3


def _entry(target: str, mode: str = "managed") -> FamilyService:
    return FamilyService(
        service="web",
        family="ipv4",
        vip=ip_address("10.200.100.30"),
        backend=ip_address("10.200.59.10"),
        vip_target=target,  # type: ignore[arg-type]
        routing_mode=mode,  # type: ignore[arg-type]
        next_hop="self",
        med=None,
        healthcheck=TcpCheck(scheme="tcp", port=80),
    )


@pytest.mark.parametrize(
    ("target", "state", "backend_ok", "expected"),
    [
        # The local path appears with the backend, before any announcement, and stays while up.
        ("host", DOWN, False, Want()),
        ("host", DOWN, True, Want(vip=True, route=True)),
        ("host", UP, False, Want(vip=True, route=True)),
        # D4: a container VIP stays while the service is active, whatever its health.
        ("container", DOWN, False, Want(vip=True)),
        ("container", DOWN, True, Want(vip=True, route=True)),
        ("container", BLOCKED, True, Want(vip=True)),
        ("host", BLOCKED, True, Want()),
    ],
)
def test_want(target: str, state: FamilyState, backend_ok: bool, expected: Want) -> None:
    assert want(_entry(target), state, backend_ok) == expected


def test_fast_interval_while_rising_or_falling() -> None:
    assert interval(TIMING, DOWN) == 5.0
    assert interval(TIMING, UP) == 5.0
    assert interval(TIMING, FamilyState(streak=1)) == 1.0
    assert interval(TIMING, FamilyState(announced=True, streak=1)) == 1.0
