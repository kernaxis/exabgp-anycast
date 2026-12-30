"""API commands from normalized values, and the acknowledgement protocol over the bridge."""

import socket
import threading
from collections.abc import Iterator
from ipaddress import ip_address

import pytest

from anycast.bgp import (
    BgpChannel,
    BridgeError,
    CommandRejected,
    announce_command,
    withdraw_command,
)
from anycast.config.checks import TcpCheck
from anycast.config.resolved import FamilyService

PEER = ip_address("192.0.2.1")


def _entry(vip: str, next_hop: str, med: int | None) -> FamilyService:
    return FamilyService(
        service="web",
        family="ipv6" if ":" in vip else "ipv4",
        vip=ip_address(vip),
        backend=ip_address("10.200.59.10"),
        vip_target="container",
        routing_mode="managed",
        next_hop="self" if next_hop == "self" else ip_address(next_hop),
        med=med,
        healthcheck=TcpCheck(scheme="tcp", port=80),
    )


def test_announce_ipv4_with_med() -> None:
    entry = _entry("10.200.100.30", "10.200.59.10", 100)
    assert announce_command(PEER, entry) == (
        "neighbor 192.0.2.1 announce route 10.200.100.30/32 next-hop 10.200.59.10 med 100"
    )


def test_announce_self_without_med() -> None:
    entry = _entry("10.200.100.30", "self", None)
    assert announce_command(PEER, entry) == (
        "neighbor 192.0.2.1 announce route 10.200.100.30/32 next-hop self"
    )


def test_ipv6_is_normalized() -> None:
    entry = _entry("fd00:200:100:0::30", "fd00:200:59:0:0::10", None)
    assert announce_command(PEER, entry) == (
        "neighbor 192.0.2.1 announce route fd00:200:100::30/128 next-hop fd00:200:59::10"
    )
    assert withdraw_command(PEER, entry) == "neighbor 192.0.2.1 withdraw route fd00:200:100::30/128"


@pytest.fixture
def pair() -> Iterator[tuple[BgpChannel, socket.socket]]:
    ours, theirs = socket.socketpair()
    channel = BgpChannel(ours, ack_timeout=0.5)
    yield channel, theirs
    channel.close()
    theirs.close()


def _answer(theirs: socket.socket, reply: bytes) -> threading.Thread:
    def serve() -> None:
        theirs.recv(4096)
        theirs.sendall(reply)

    thread = threading.Thread(target=serve)
    thread.start()
    return thread


def test_done_is_an_acknowledgement(pair: tuple[BgpChannel, socket.socket]) -> None:
    channel, theirs = pair
    thread = _answer(theirs, b"done\n")
    assert channel.send("announce") == []
    thread.join()


def test_stray_lines_are_returned(pair: tuple[BgpChannel, socket.socket]) -> None:
    channel, theirs = pair
    thread = _answer(theirs, b"something\ndo")
    threading.Timer(0.05, lambda: theirs.sendall(b"ne\n")).start()
    assert channel.send("announce") == ["something"]
    thread.join()


def test_error_is_a_rejection(pair: tuple[BgpChannel, socket.socket]) -> None:
    channel, theirs = pair
    thread = _answer(theirs, b"error\n")
    with pytest.raises(CommandRejected):
        channel.send("announce")
    thread.join()


def test_silence_is_fatal(pair: tuple[BgpChannel, socket.socket]) -> None:
    channel, _ = pair
    with pytest.raises(BridgeError, match="in time"):
        channel.send("announce")


def test_eof_is_fatal(pair: tuple[BgpChannel, socket.socket]) -> None:
    channel, theirs = pair
    theirs.close()
    with pytest.raises(BridgeError):
        channel.send("announce")


def test_pending_reads_without_blocking(pair: tuple[BgpChannel, socket.socket]) -> None:
    channel, theirs = pair
    theirs.sendall(b"one\ntwo")
    assert channel.pending() == ["one"]
    theirs.close()
    with pytest.raises(BridgeError, match="closed"):
        channel.pending()
