"""HTTP and HTTPS: one `GET`, judged on the status line only (ADR-0007).

No redirect is followed, no body is read. The status line is read with a size limit. HTTPS
connects to the literal address and sends `host` as SNI; certificates are verified unless the
configuration says `verify_tls: false`.
"""

import re
import socket
import ssl
from functools import lru_cache

from ..config.checks import HttpCheck, HttpsCheck
from .base import Deadline, Endpoint, ProbeFailure, register
from .sockets import connect, receive_until

STATUS_LINE_LIMIT = 8 * 1024
_STATUS = re.compile(rb"HTTP/1\.[01] ([1-5][0-9]{2})[ \r]")
_DEFAULT_PORTS = {"http": 80, "https": 443}


@register("http")
def probe_http(check: HttpCheck, endpoint: Endpoint, deadline: Deadline) -> str:
    with connect(endpoint, check.port, deadline) as sock:
        return _get(sock, check, deadline)


@register("https")
def probe_https(check: HttpsCheck, endpoint: Endpoint, deadline: Deadline) -> str:
    context = _tls_context(check.verify_tls, check.ca_file)
    with connect(endpoint, check.port, deadline) as raw:
        raw.settimeout(deadline.remaining())  # bounds the handshake
        with context.wrap_socket(raw, server_hostname=check.host) as sock:
            return _get(sock, check, deadline)


def _get(sock: socket.socket, check: HttpCheck | HttpsCheck, deadline: Deadline) -> str:
    host = check.host
    if check.port != _DEFAULT_PORTS[check.scheme]:
        host = f"{host}:{check.port}"
    request = (
        f"GET {check.path} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: anycast-probe\r\n"
        "Accept: */*\r\nConnection: close\r\n\r\n"
    )
    sock.settimeout(deadline.remaining())
    sock.sendall(request.encode("ascii"))
    head = receive_until(sock, b"\r\n", STATUS_LINE_LIMIT, deadline)
    match = _STATUS.match(head)
    if match is None:
        raise ProbeFailure(f"no HTTP status line in the first {len(head)} bytes")
    status = int(match.group(1))
    expected = check.expected_status
    if not expected.min <= status <= expected.max:
        raise ProbeFailure(f"HTTP {status}, expected {expected.min}..{expected.max}")
    return f"HTTP {status}"


@lru_cache(maxsize=8)
def _tls_context(verify: bool, ca_file: str | None) -> ssl.SSLContext:
    """Built once per setting: loading the trust store is the slow part of a TLS probe."""
    if verify:
        context = ssl.create_default_context(cafile=ca_file)
    else:  # explicit `verify_tls: false` only (migration parity, D12)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context
