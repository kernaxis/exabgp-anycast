"""Addresses of the loopback lab. Documentation ranges only (RFC 5737, ULA)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Topology:
    speaker_address: str = "127.0.0.2"  # ExaBGP local-address and router-id
    peer_address: str = "127.0.0.3"  # BIRD local address and router-id
    bgp_port: int = 1179  # unprivileged port: ExaBGP does not need to bind
    asn: int = 64512
    hold_time: int = 9

    vip4: str = "10.200.100.30/32"
    backend4: str = "10.200.59.10"
    vip6: str = "fd00:200:100::30/128"
    backend6: str = "fd00:200:59::10"


LAB = Topology()
