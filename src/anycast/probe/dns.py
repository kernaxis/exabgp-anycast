"""DNS: one query to the literal address, judged on rcode and answer (ADR-0007, D12).

The answer must be the RRset of the queried name and type (CNAME chains followed within the
response); with `expected_answers`, it must hold exactly those records, compared as DNS data
(names case-insensitive). The system resolver is never used.
"""

import socket

import dns.exception
import dns.flags
import dns.message
import dns.query
import dns.rcode

from ..config.checks import DnsCheck, dns_record
from .base import Deadline, Endpoint, ProbeFailure, register
from .sockets import connect, open_socket


@register("dns")
def probe_dns(check: DnsCheck, endpoint: Endpoint, deadline: Deadline) -> str:
    query = check.dns
    request = dns.message.make_query(query.name, query.type)
    try:
        if query.transport == "udp":
            response = _udp(request, endpoint, check.port, deadline)
            if response.flags & dns.flags.TC:
                if not query.fallback_tcp:
                    raise ProbeFailure("truncated UDP answer and fallback_tcp is false")
                response = _tcp(request, endpoint, check.port, deadline)
        else:
            response = _tcp(request, endpoint, check.port, deadline)
    except dns.exception.Timeout:
        raise ProbeFailure("timed out") from None
    except dns.exception.DNSException as exc:
        raise ProbeFailure(f"invalid DNS answer: {exc}") from None
    return _judge(check, response)


def _udp(
    request: dns.message.Message, endpoint: Endpoint, port: int, deadline: Deadline
) -> dns.message.Message:
    with open_socket(endpoint, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)  # dnspython waits with its own deadline
        return dns.query.udp(
            request, str(endpoint.ip), deadline.remaining(), port, sock=sock,
            ignore_unexpected=True,
        )  # fmt: skip


def _tcp(
    request: dns.message.Message, endpoint: Endpoint, port: int, deadline: Deadline
) -> dns.message.Message:
    with connect(endpoint, port, deadline) as sock:
        sock.setblocking(False)
        return dns.query.tcp(request, str(endpoint.ip), deadline.remaining(), port, sock=sock)


def _judge(check: DnsCheck, response: dns.message.Message) -> str:
    query = check.dns
    rcode = dns.rcode.to_text(response.rcode())
    if rcode != query.expected_rcode:
        raise ProbeFailure(f"rcode {rcode}, expected {query.expected_rcode}")
    if rcode != "NOERROR":
        return f"rcode {rcode}"
    if not isinstance(response, dns.message.QueryMessage):
        raise ProbeFailure("answer is not a query response")
    try:
        answer = response.resolve_chaining().answer
    except dns.exception.DNSException as exc:
        raise ProbeFailure(f"invalid answer chain: {exc}") from None
    if not answer:
        raise ProbeFailure(f"no {query.type} record for {query.name}")
    if query.expected_answers is not None:
        expected = {dns_record(query.type, text) for text in query.expected_answers}
        if set(answer) != expected:
            got = ", ".join(sorted(rdata.to_text() for rdata in answer))
            raise ProbeFailure(f"{query.type} answer is [{got}], not the expected records")
    return f"{query.type} {query.name} answered ({len(answer)} records)"
