"""Structural path checks made before probing (ADR-0007)."""

import json
from ipaddress import ip_address

import pytest

from anycast.netns.iproute import Iproute, IprouteError
from anycast.probe.paths import backend_path_problem, managed_vip_path_problem

from ..fakes import FakeRunner

BACKEND = ip_address("10.200.59.10")
VIP = ip_address("10.200.100.30")


def _iproute(*routes: dict[str, object]) -> Iproute:
    return Iproute(FakeRunner(lambda argv: json.dumps(list(routes))))


def test_directly_connected_backend() -> None:
    assert backend_path_problem(_iproute({"dst": str(BACKEND), "dev": "br0"}), BACKEND) is None


def test_backend_behind_a_gateway_is_a_problem() -> None:
    iproute = _iproute({"dst": str(BACKEND), "gateway": "192.0.2.1", "dev": "eth0"})

    problem = backend_path_problem(iproute, BACKEND)

    assert problem is not None
    assert "192.0.2.1" in problem


def test_managed_vip_goes_through_its_backend() -> None:
    ours = _iproute({"dst": str(VIP), "gateway": str(BACKEND), "dev": "br0"})
    elsewhere = _iproute({"dst": str(VIP), "gateway": "192.0.2.1", "dev": "eth0"})
    local = _iproute({"type": "2", "dst": str(VIP), "dev": "lo"})

    assert managed_vip_path_problem(ours, VIP, BACKEND) is None
    assert managed_vip_path_problem(elsewhere, VIP, BACKEND) is not None
    assert "dev lo" in (managed_vip_path_problem(local, VIP, BACKEND) or "")


def test_route_get_runs_a_read_command_and_expects_one_route() -> None:
    runner = FakeRunner(lambda argv: "[]")

    with pytest.raises(IprouteError):
        Iproute(runner).route_get(VIP)
    assert runner.calls[0][0] == ("ip", "-N", "-j", "route", "get", str(VIP))
