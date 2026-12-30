"""DNS probe against a local server: rcode, answers, CNAME chains, truncation, timeouts (T09)."""

import time
from collections.abc import Callable, Iterator
from ipaddress import ip_address
from typing import Any

import dns.flags
import dns.message
import dns.rcode
import dns.rrset
import pytest

from anycast.config.checks import DnsCheck
from anycast.probe import Deadline, Endpoint, probe

from .servers import LOCALHOST, DnsServer

ENDPOINT = Endpoint(ip_address(LOCALHOST))
NAME = "health.example.test."
MX_LOWERCASE = {"type": "MX", "expected_answers": ["10 mail.example.test."]}
type Answer = Callable[[dns.message.Message, bool], dns.message.Message | None]


@pytest.fixture
def serve() -> Iterator[Callable[[Answer], DnsServer]]:
    started: list[DnsServer] = []

    def start(answer: Answer) -> DnsServer:
        server = DnsServer(answer)
        started.append(server)
        return server

    yield start
    for server in started:
        server.close()


def records(*texts: str) -> Answer:
    """Answer with RRsets given as zone-file lines: 'name ttl class type rdata'."""

    def answer(query: dns.message.Message, over_tcp: bool) -> dns.message.Message:
        reply = dns.message.make_response(query)
        for text in texts:
            name, ttl, rdclass, rdtype, rdata = text.split(maxsplit=4)
            reply.answer.append(dns.rrset.from_text(name, int(ttl), rdclass, rdtype, rdata))
        return reply

    return answer


def _check(port: int, **query: Any) -> DnsCheck:
    timing = query.pop("timing", {})
    return DnsCheck.model_validate(
        {"scheme": "dns", "port": port, "dns": {"name": NAME, **query}, **timing}
    )


@pytest.mark.parametrize(
    ("served", "query", "ok"),
    [
        ([f"{NAME} 60 IN A 192.0.2.1"], {}, True),
        ([f"{NAME} 60 IN A 192.0.2.1"], {"expected_answers": ["192.0.2.1"]}, True),
        ([f"{NAME} 60 IN A 192.0.2.9"], {"expected_answers": ["192.0.2.1"]}, False),
        ([f"{NAME} 60 IN A 192.0.2.1"], {"type": "AAAA"}, False),  # no RRset of the asked type
        ([], {}, False),  # NOERROR without an answer
        (
            [f"{NAME} 60 IN CNAME target.example.test.", "target.example.test. 60 IN A 192.0.2.1"],
            {"expected_answers": ["192.0.2.1"]},
            True,
        ),
        ([f"{NAME} 60 IN MX 10 Mail.Example.Test."], MX_LOWERCASE, True),
        ([f'{NAME} 60 IN TXT "OK"'], {"type": "TXT", "expected_answers": ['"ok"']}, False),
        (["other.example.test. 60 IN A 192.0.2.1"], {}, False),  # answer for another name
    ],
    ids=[
        "a", "a-expected", "a-mismatch", "wrong-type", "empty", "cname-chain", "mx-case",
        "txt-case-sensitive", "other-name",
    ],
)  # fmt: skip
def test_answers(
    serve: Callable[[Answer], DnsServer], served: list[str], query: dict[str, Any], ok: bool
) -> None:
    server = serve(records(*served))

    result = probe(_check(server.port, **query), ENDPOINT, Deadline(5))

    assert result.ok is ok, result.detail


@pytest.mark.parametrize(
    ("rcode", "expected", "ok"),
    [
        ("NXDOMAIN", "NXDOMAIN", True),
        ("SERVFAIL", "NOERROR", False),
        ("NOERROR", "NXDOMAIN", False),
    ],
)
def test_rcode(serve: Callable[[Answer], DnsServer], rcode: str, expected: str, ok: bool) -> None:
    def answer(query: dns.message.Message, over_tcp: bool) -> dns.message.Message:
        reply = records(f"{NAME} 60 IN A 192.0.2.1")(query, over_tcp)
        assert reply is not None
        reply.set_rcode(dns.rcode.from_text(rcode))
        return reply

    server = serve(answer)

    result = probe(_check(server.port, expected_rcode=expected), ENDPOINT, Deadline(5))

    assert result.ok is ok, result.detail


def _truncated_over_udp(query: dns.message.Message, over_tcp: bool) -> dns.message.Message:
    reply = records(f"{NAME} 60 IN A 192.0.2.1")(query, over_tcp)
    assert reply is not None
    if not over_tcp:
        reply.answer.clear()
        reply.flags |= dns.flags.TC
    return reply


@pytest.mark.parametrize(("fallback", "ok"), [(True, True), (False, False)])
def test_truncated_answer_falls_back_to_tcp(
    serve: Callable[[Answer], DnsServer], fallback: bool, ok: bool
) -> None:
    server = serve(_truncated_over_udp)

    result = probe(_check(server.port, fallback_tcp=fallback), ENDPOINT, Deadline(5))

    assert result.ok is ok, result.detail


def test_tcp_transport(serve: Callable[[Answer], DnsServer]) -> None:
    transports: list[bool] = []

    def answer(query: dns.message.Message, over_tcp: bool) -> dns.message.Message | None:
        transports.append(over_tcp)
        return records(f"{NAME} 60 IN A 192.0.2.1")(query, over_tcp)

    server = serve(answer)

    assert probe(_check(server.port, transport="tcp"), ENDPOINT, Deadline(5)).ok
    assert transports == [True]


def test_reply_to_another_query_fails(serve: Callable[[Answer], DnsServer]) -> None:
    """An answer with another id is rejected (each probe uses a fresh socket, so it is abnormal)."""

    def wrong_id(query: dns.message.Message, over_tcp: bool) -> dns.message.Message | None:
        reply = records(f"{NAME} 60 IN A 192.0.2.1")(query, over_tcp)
        assert reply is not None
        reply.id = (query.id + 1) % 65536
        return reply

    server = serve(wrong_id)

    result = probe(_check(server.port), ENDPOINT, Deadline(5))

    assert not result.ok
    assert "does not respond to the question" in result.detail


def test_silent_server_fails_within_the_deadline(serve: Callable[[Answer], DnsServer]) -> None:
    server = serve(lambda query, over_tcp: None)
    timing = {"probe_timeout": 0.5, "cycle_timeout": 1.0, "interval": 2.0, "fast_interval": 1.0}

    started = time.monotonic()
    result = probe(_check(server.port, timing=timing), ENDPOINT, Deadline(5))

    assert not result.ok
    assert "timed out" in result.detail
    assert time.monotonic() - started < 0.8
