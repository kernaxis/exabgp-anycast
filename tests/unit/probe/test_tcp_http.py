"""TCP, HTTP and HTTPS probes against local servers (T09)."""

import socket
import time
from collections.abc import Iterator
from ipaddress import ip_address
from pathlib import Path
from typing import Any

import pytest

from anycast.config.checks import HttpCheck, HttpsCheck, TcpCheck
from anycast.probe import Deadline, Endpoint, probe

from .servers import LOCALHOST, Pki, TcpServer, http_responder

ENDPOINT = Endpoint(ip_address(LOCALHOST))
FAST = {"probe_timeout": 0.5, "cycle_timeout": 1.0, "interval": 2.0, "fast_interval": 1.0}


@pytest.fixture
def servers() -> Iterator[list[TcpServer]]:
    started: list[TcpServer] = []
    yield started
    for server in started:
        server.close()


def _http(servers: list[TcpServer], response: bytes) -> tuple[TcpServer, list[bytes]]:
    requests: list[bytes] = []
    server = TcpServer(http_responder(requests, response))
    servers.append(server)
    return server, requests


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOCALHOST, 0))
        port: int = sock.getsockname()[1]
    return port  # closed: nothing listens there


def test_tcp_accepted_and_refused(servers: list[TcpServer]) -> None:
    server = TcpServer()
    servers.append(server)

    accepted = probe(TcpCheck(scheme="tcp", port=server.port), ENDPOINT, Deadline(5))
    refused = probe(TcpCheck(scheme="tcp", port=_free_port()), ENDPOINT, Deadline(5))

    assert accepted.ok
    assert not refused.ok
    assert "refused" in refused.detail.lower()


@pytest.mark.parametrize(
    ("status_line", "expected", "ok"),
    [
        (b"HTTP/1.1 200 OK", {}, True),
        (b"HTTP/1.1 302 Found", {}, True),  # redirects count as up, never followed
        (b"HTTP/1.1 503 Service Unavailable", {}, False),
        (b"HTTP/1.0 204 No Content", {"min": 204, "max": 204}, True),
        (b"HTTP/1.1 200 OK", {"min": 204, "max": 204}, False),
        (b"SSH-2.0-OpenSSH", {}, False),
    ],
)
def test_http_status(
    servers: list[TcpServer], status_line: bytes, expected: dict[str, int], ok: bool
) -> None:
    server, requests = _http(servers, status_line + b"\r\nContent-Length: 0\r\n\r\n")
    fields: dict[str, Any] = {"scheme": "http", "port": server.port, "host": "svc.test"}
    check = HttpCheck.model_validate({**fields, "path": "/health", "expected_status": expected})

    result = probe(check, ENDPOINT, Deadline(5))

    assert result.ok is ok, result.detail
    (request,) = requests
    assert request.startswith(b"GET /health HTTP/1.1\r\n")
    assert f"\r\nHost: svc.test:{server.port}\r\n".encode() in request


def test_http_status_line_is_read_with_a_size_limit(servers: list[TcpServer]) -> None:
    server, _ = _http(servers, b"X" * 100_000)

    result = probe(
        HttpCheck(scheme="http", port=server.port, host="svc.test"), ENDPOINT, Deadline(5)
    )

    assert not result.ok
    assert "8192 bytes" in result.detail


def test_silent_server_fails_within_the_deadline(servers: list[TcpServer]) -> None:
    """T09: a server that accepts and never answers costs at most the probe timeout."""
    server = TcpServer(lambda conn: time.sleep(3))
    servers.append(server)
    check = HttpCheck.model_validate(
        {"scheme": "http", "port": server.port, "host": "svc.test", **FAST}
    )

    started = time.monotonic()
    result = probe(check, ENDPOINT, Deadline(5))

    assert not result.ok
    assert time.monotonic() - started < FAST["probe_timeout"] + 0.3
    assert result.duration < FAST["probe_timeout"] + 0.3


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> Pki:
    return Pki(tmp_path_factory.mktemp("pki"))


def _https(servers: list[TcpServer], pki: Pki) -> tuple[TcpServer, list[str | None]]:
    seen: list[str | None] = []
    requests: list[bytes] = []
    server = TcpServer(
        http_responder(requests, b"HTTP/1.1 200 OK\r\n\r\n"), tls=pki.server_context(seen)
    )
    servers.append(server)
    return server, seen


def _https_check(port: int, **fields: Any) -> HttpsCheck:
    return HttpsCheck(scheme="https", port=port, **{"host": "svc.test", **fields})


def test_https_with_configured_ca_and_sni(servers: list[TcpServer], pki: Pki) -> None:
    server, seen = _https(servers, pki)

    result = probe(_https_check(server.port, ca_file=str(pki.ca)), ENDPOINT, Deadline(5))

    assert result.ok, result.detail
    assert seen == ["svc.test"]


@pytest.mark.parametrize(
    ("fields", "ok"),
    [
        ({}, False),  # system trust store: the test CA is unknown
        ({"host": "other.test", "ca_file": "CA"}, False),  # certificate is not for this name
        ({"verify_tls": False}, True),  # explicit migration parity (D12)
    ],
    ids=["unknown-ca", "wrong-name", "verify-off"],
)
def test_https_verification(
    servers: list[TcpServer], pki: Pki, fields: dict[str, Any], ok: bool
) -> None:
    server, _ = _https(servers, pki)
    if fields.get("ca_file") == "CA":
        fields["ca_file"] = str(pki.ca)

    result = probe(_https_check(server.port, **fields), ENDPOINT, Deadline(5))

    assert result.ok is ok, result.detail


def test_tls_handshake_is_bounded(servers: list[TcpServer], tmp_path: Path) -> None:
    server = TcpServer(lambda conn: time.sleep(3))  # accepts TCP, never speaks TLS
    servers.append(server)

    started = time.monotonic()
    result = probe(_https_check(server.port, verify_tls=False, **FAST), ENDPOINT, Deadline(5))

    assert not result.ok
    assert time.monotonic() - started < FAST["probe_timeout"] + 0.3
