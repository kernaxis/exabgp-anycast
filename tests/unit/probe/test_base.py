"""The probe contract: deadlines, registry, and errors turned into failures."""

from ipaddress import ip_address

import pytest

from anycast.config.checks import CHECK_MODELS, TcpCheck
from anycast.probe import Deadline, Endpoint, ProbeFailure, probe, register, schemes
from anycast.probe.base import _PROBES

ENDPOINT = Endpoint(ip_address("127.0.0.1"))


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_every_configurable_scheme_has_a_probe() -> None:
    """A new check model without its probe (or the reverse) fails here, not in production."""
    assert schemes() == frozenset(CHECK_MODELS)


def test_deadline_counts_down_and_then_fails() -> None:
    clock = FakeClock()
    deadline = Deadline(2.0, clock)

    clock.now += 0.5
    assert deadline.remaining() == pytest.approx(1.5)
    assert deadline.within(10).remaining() == pytest.approx(1.5)  # never later than its parent
    assert deadline.within(0.25).remaining() == pytest.approx(0.25)
    clock.now += 2
    with pytest.raises(ProbeFailure, match="deadline exceeded"):
        deadline.remaining()
    with pytest.raises(ProbeFailure):
        deadline.within(1).remaining()


def test_a_scheme_cannot_be_registered_twice() -> None:
    with pytest.raises(ValueError, match="already registered"):
        register("tcp")(lambda check, endpoint, deadline: "")


def test_unknown_scheme_is_a_programming_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(_PROBES, "tcp")
    with pytest.raises(LookupError):
        probe(TcpCheck(scheme="tcp", port=1), ENDPOINT, Deadline(1))


@pytest.mark.parametrize(
    "error", [ProbeFailure("bad answer"), ConnectionRefusedError(111, "Connection refused")]
)
def test_failures_are_results_not_exceptions(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def failing(check: object, endpoint: Endpoint, deadline: Deadline) -> str:
        raise error

    monkeypatch.setitem(_PROBES, "tcp", failing)
    result = probe(TcpCheck(scheme="tcp", port=1), ENDPOINT, Deadline(1))

    assert not result.ok
    assert result.detail.startswith("127.0.0.1 from host: ")
    assert result.detail.endswith(("bad answer", "Connection refused"))


def test_probe_budget_is_the_smaller_of_probe_timeout_and_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[float] = []

    def record(check: object, endpoint: Endpoint, deadline: Deadline) -> str:
        seen.append(deadline.remaining())
        return "ok"

    monkeypatch.setitem(_PROBES, "tcp", record)
    check = TcpCheck(scheme="tcp", port=1)  # probe_timeout 3 s

    assert probe(check, ENDPOINT, Deadline(60)).ok
    assert probe(check, ENDPOINT, Deadline(0.5)).ok
    assert seen[0] == pytest.approx(3.0, abs=0.1)
    assert seen[1] == pytest.approx(0.5, abs=0.1)
