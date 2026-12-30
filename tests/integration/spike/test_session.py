"""Session behaviour the controller relies on (spike E10, E11, D11)."""

from ..conftest import BgpLab
from ..lab.topology import LAB
from ..lab.wait import wait_until


def announce(lab: BgpLab, prefix: str, next_hop: str) -> None:
    command = f"neighbor {LAB.peer_address} announce route {prefix} next-hop {next_hop}"
    assert lab.api.send(command) == "done"


def test_graceful_restart_is_not_advertised(bgp_lab: BgpLab) -> None:
    """D11: no GR capability, so the peer never keeps stale routes after a crash."""
    capabilities = bgp_lab.bird.session().neighbor_capabilities

    assert capabilities, "BIRD did not report neighbor capabilities"
    assert not any("graceful restart" in capability.lower() for capability in capabilities)


def test_ack_does_not_mean_sent_on_the_wire(bgp_lab: BgpLab) -> None:
    """E10: 'done' is returned for a withdraw issued while the session is down."""
    announce(bgp_lab, LAB.vip4, LAB.backend4)
    bgp_lab.wait_route(LAB.vip4)
    bgp_lab.bird.stop()

    withdraw = f"neighbor {LAB.peer_address} withdraw route {LAB.vip4}"
    assert bgp_lab.api.send(withdraw) == "done"


def test_adj_rib_out_is_replayed_after_reconnect(bgp_lab: BgpLab) -> None:
    """E11: after reconnect ExaBGP resends its current RIB, without routes withdrawn meanwhile."""
    announce(bgp_lab, LAB.vip4, LAB.backend4)
    announce(bgp_lab, LAB.vip6, LAB.backend6)
    bgp_lab.wait_route(LAB.vip4)
    bgp_lab.wait_route(LAB.vip6)

    bgp_lab.bird.stop()
    assert bgp_lab.api.send(f"neighbor {LAB.peer_address} withdraw route {LAB.vip4}") == "done"
    bgp_lab.bird.start()
    wait_until(bgp_lab.bird.is_ready, what="BIRD restarted", timeout=10)
    bgp_lab.wait_established()

    bgp_lab.wait_route(LAB.vip6)
    assert LAB.vip4 not in bgp_lab.bird.routes()
