"""Parsing of `ip -j` output and the exact read-only commands issued."""

import json
from ipaddress import ip_address, ip_network

import pytest

from anycast.netns.iproute import Iproute, IprouteError, parse_addresses, parse_routes

from ..fakes import FakeRunner, namespace

ADDRESSES = json.dumps(
    [
        {
            "ifname": "lo",
            "flags": ["LOOPBACK", "UP", "LOWER_UP"],
            "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8}],
        },
        {
            "ifname": "eth0",
            "flags": ["BROADCAST", "UP", "LOWER_UP"],
            "addr_info": [
                {"family": "inet", "local": "10.200.59.10", "prefixlen": 24},
                {"family": "inet6", "local": "fd00:200:59:0::10", "prefixlen": 64},
                {"family": "inet6", "local": "fd00:200:59::11", "prefixlen": 64, "tentative": True},
                {"family": "inet6", "local": "fd00:200:59::12", "prefixlen": 64, "dadfailed": True},
            ],
        },
        {"ifname": "eth1", "flags": ["BROADCAST", "NO-CARRIER", "UP"], "addr_info": []},
        {
            "ifname": "can0",
            "flags": ["UP", "LOWER_UP"],
            "addr_info": [{"family": "can", "prefixlen": 0}],
        },
    ]
)


def test_addresses_are_parsed_and_normalized() -> None:
    lo, eth0, eth1, can0 = parse_addresses(ADDRESSES)

    assert lo.is_loopback
    assert lo.up
    assert eth0.up
    assert not eth1.up
    assert [str(a.ip) for a in eth0.addresses] == [
        "10.200.59.10",
        "fd00:200:59::10",
        "fd00:200:59::11",
        "fd00:200:59::12",
    ]
    assert [a.usable for a in eth0.addresses] == [True, True, False, False]
    assert can0.addresses == ()


def test_routes_are_parsed_with_numeric_protocols() -> None:
    text = json.dumps(
        [
            {"dst": "default", "gateway": "192.0.2.1", "dev": "eth0", "protocol": "4"},
            {"dst": "10.200.100.30", "gateway": "10.200.59.10", "dev": "br0", "protocol": "200"},
            {"dst": "10.200.59.0/24", "dev": "br0", "protocol": "2", "scope": "253"},
            {"type": "unreachable", "dst": "10.9.0.0/16", "protocol": "4"},
        ]
    )

    default, vip, connected, unreachable = parse_routes(text, "ipv4")

    assert default.destination == ip_network("0.0.0.0/0")
    assert (vip.destination, vip.gateway, vip.protocol) == (
        ip_network("10.200.100.30/32"),
        ip_address("10.200.59.10"),
        200,
    )
    assert connected.gateway is None
    assert unreachable.type == "unreachable"
    assert parse_routes(json.dumps([{"dst": "default", "protocol": "2"}]), "ipv6")[
        0
    ].destination == ip_network("::/0")


@pytest.mark.parametrize(
    "text",
    [
        '{"ifname": "x"}',
        '[{"flags": []}]',
        '[{"ifname": "x", "addr_info": [{"family": "inet", "local": "nope", "prefixlen": 1}]}]',
        "not json",
    ],
    ids=["not-a-list", "missing-name", "bad-address", "not-json"],
)
def test_malformed_address_output_is_an_error(text: str) -> None:
    with pytest.raises(IprouteError):
        parse_addresses(text)


def test_symbolic_protocol_is_an_error() -> None:
    with pytest.raises(IprouteError):
        parse_routes(json.dumps([{"dst": "10.0.0.0/8", "protocol": "kernel"}]), "ipv4")


def test_empty_output_means_nothing() -> None:
    assert parse_addresses("") == ()
    assert parse_routes("\n", "ipv6") == ()


def test_commands_are_read_only_and_target_the_pinned_descriptor() -> None:
    runner = FakeRunner(lambda _: "[]")
    iproute = Iproute(runner)
    pinned = namespace("abc", 7)

    iproute.addresses()
    iproute.addresses(pinned)
    iproute.routes("ipv4")
    iproute.routes("ipv6")

    assert runner.calls == [
        (("ip", "-j", "addr", "show"), ()),
        (("nsenter", f"--net=/proc/self/fd/{pinned.fd}", "ip", "-j", "addr", "show"), (pinned.fd,)),
        (("ip", "-N", "-j", "-4", "route", "show", "table", "main"), ()),
        (("ip", "-N", "-j", "-6", "route", "show", "table", "main"), ()),
    ]
