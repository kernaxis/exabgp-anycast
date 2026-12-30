"""ExaBGP 5.0.15 API: route attributes as received by BIRD (spike E1-E6, ADR-0004)."""

from ..conftest import BgpLab
from ..lab.topology import LAB


def announce(lab: BgpLab, prefix: str, attributes: str) -> str:
    return lab.api.send(f"neighbor {LAB.peer_address} announce route {prefix} {attributes}".strip())


def test_route_without_next_hop_is_rejected(bgp_lab: BgpLab) -> None:
    """E1: there is no 'implicit' next-hop; the SPEC mode is replaced by 'self'."""
    assert announce(bgp_lab, LAB.vip4, "") == "error"


def test_next_hop_self_resolves_to_session_local_address(bgp_lab: BgpLab) -> None:
    """E2: IPv4 session local-address behaviour."""
    assert announce(bgp_lab, LAB.vip4, "next-hop self") == "done"
    bgp_lab.wait_route(LAB.vip4)

    assert bgp_lab.bird.routes()[LAB.vip4].next_hop == LAB.speaker_address


def test_next_hop_self_is_rejected_for_ipv6_over_ipv4_session(bgp_lab: BgpLab) -> None:
    """E3: validation must refuse 'self' for IPv6 while the session is IPv4."""
    assert announce(bgp_lab, LAB.vip6, "next-hop self") == "error"


def test_explicit_ipv6_next_hop_over_ipv4_session(bgp_lab: BgpLab) -> None:
    """E4"""
    assert announce(bgp_lab, LAB.vip6, f"next-hop {LAB.backend6}") == "done"
    bgp_lab.wait_route(LAB.vip6)

    assert bgp_lab.bird.routes()[LAB.vip6].next_hop == LAB.backend6


def test_med_is_sent_only_when_configured(bgp_lab: BgpLab) -> None:
    """E5: 'med: null' must mean the attribute is absent on the wire."""
    assert announce(bgp_lab, LAB.vip4, f"next-hop {LAB.backend4} med 100") == "done"
    assert announce(bgp_lab, LAB.vip6, f"next-hop {LAB.backend6}") == "done"
    bgp_lab.wait_route(LAB.vip4)
    bgp_lab.wait_route(LAB.vip6)

    routes = bgp_lab.bird.routes()
    assert routes[LAB.vip4].med == 100
    assert routes[LAB.vip6].med is None


def test_local_preference_defaults_to_100_on_ibgp(bgp_lab: BgpLab) -> None:
    """E6: parity with legacy without configuring it."""
    assert announce(bgp_lab, LAB.vip4, f"next-hop {LAB.backend4}") == "done"
    bgp_lab.wait_route(LAB.vip4)

    assert bgp_lab.bird.routes()[LAB.vip4].local_pref == 100


def test_withdraw_by_prefix_removes_the_route(bgp_lab: BgpLab) -> None:
    """The controller withdraws by prefix only, without repeating attributes."""
    assert announce(bgp_lab, LAB.vip4, f"next-hop {LAB.backend4} med 100") == "done"
    bgp_lab.wait_route(LAB.vip4)

    withdraw = f"neighbor {LAB.peer_address} withdraw route {LAB.vip4}"
    assert bgp_lab.api.send(withdraw) == "done"
    bgp_lab.wait_route(LAB.vip4, present=False)
