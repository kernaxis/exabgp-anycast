"""Throw-away local servers for probe tests: each serves in a daemon thread until closed."""

import contextlib
import socket
import ssl
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import dns.exception
import dns.message

LOCALHOST = "127.0.0.1"


class TcpServer:
    """Accepts connections and hands each one to `handle` (default: close at once)."""

    def __init__(
        self,
        handle: Callable[[socket.socket], None] = lambda conn: None,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        self._listener = socket.create_server((LOCALHOST, 0))
        self.port: int = self._listener.getsockname()[1]
        self._handle = handle
        self._tls = tls
        self.requests: list[bytes] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn: socket.socket) -> None:
        try:
            if self._tls is not None:
                conn = self._tls.wrap_socket(conn, server_side=True)
            with conn:
                self._handle(conn)
        except OSError:
            pass

    def close(self) -> None:
        _stop_listening(self._listener)


def http_responder(
    server_requests: list[bytes], response: bytes
) -> Callable[[socket.socket], None]:
    def handle(conn: socket.socket) -> None:
        conn.settimeout(5)
        request = b""
        while b"\r\n\r\n" not in request:
            chunk = conn.recv(4096)
            if not chunk:
                return
            request += chunk
        server_requests.append(request)
        conn.sendall(response)

    return handle


@dataclass
class Pki:
    """A CA and a server certificate for `name`, made with the openssl command line."""

    directory: Path
    name: str = "svc.test"
    ca: Path = field(init=False)
    cert: Path = field(init=False)
    key: Path = field(init=False)

    def __post_init__(self) -> None:
        d = self.directory
        self.ca, self.cert, self.key = d / "ca.pem", d / "cert.pem", d / "key.pem"
        _openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                 "-nodes", "-days", "1", "-subj", "/CN=test-ca", "-keyout", str(d / "ca.key"),
                 "-addext", "basicConstraints=critical,CA:TRUE",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign",  # strict X.509 (3.13)
                 "-out", str(self.ca))  # fmt: skip
        _openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                 "-subj", f"/CN={self.name}", "-keyout", str(self.key),
                 "-out", str(d / "req.pem"))  # fmt: skip
        (d / "ext.cnf").write_text(f"subjectAltName=DNS:{self.name}\n")
        _openssl("x509", "-req", "-in", str(d / "req.pem"), "-CA", str(self.ca), "-CAkey",
                 str(d / "ca.key"), "-CAcreateserial", "-days", "1", "-extfile",
                 str(d / "ext.cnf"), "-out", str(self.cert))  # fmt: skip

    def server_context(self, seen_sni: list[str | None]) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, self.key)
        context.sni_callback = lambda sock, name, ctx: seen_sni.append(name)
        return context


def _openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=30)


def _tcp_and_udp_on_one_port(attempts: int = 20) -> tuple[socket.socket, socket.socket]:
    """A free TCP port is not necessarily free in UDP: try again until both bind."""
    for _ in range(attempts):
        tcp = socket.create_server((LOCALHOST, 0))
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            udp.bind((LOCALHOST, tcp.getsockname()[1]))
        except OSError:
            tcp.close()
            udp.close()
            continue
        return tcp, udp
    raise OSError("no port free in both TCP and UDP")


class DnsServer:
    """Answers UDP and TCP queries on one port with `answer(query, over_tcp)`; None is silence."""

    def __init__(
        self, answer: Callable[[dns.message.Message, bool], dns.message.Message | None]
    ) -> None:
        self._answer = answer
        self._tcp, self._udp = _tcp_and_udp_on_one_port()
        self.port: int = self._tcp.getsockname()[1]
        # close() from another thread does not wake a blocked recvfrom: poll a stop flag instead.
        self._udp.settimeout(0.1)
        self._stopped = threading.Event()
        threading.Thread(target=self._serve_udp, daemon=True).start()
        threading.Thread(target=self._serve_tcp, daemon=True).start()

    def _serve_udp(self) -> None:
        while not self._stopped.is_set():
            try:
                wire, peer = self._udp.recvfrom(65535)
                reply = self._answer(dns.message.from_wire(wire), False)
                if reply is not None:
                    self._udp.sendto(reply.to_wire(), peer)
            except TimeoutError:
                continue
            except (OSError, dns.exception.DNSException):
                return

    def _serve_tcp(self) -> None:
        while True:
            try:
                conn, _ = self._tcp.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                size = int.from_bytes(conn.recv(2), "big")
                wire = b""
                while len(wire) < size:
                    wire += conn.recv(size - len(wire))
                reply = self._answer(dns.message.from_wire(wire), True)
                if reply is not None:
                    data = reply.to_wire()
                    conn.sendall(len(data).to_bytes(2, "big") + data)

    def close(self) -> None:
        self._stopped.set()
        _stop_listening(self._tcp)
        self._udp.close()


def _stop_listening(listener: socket.socket) -> None:
    """shutdown() wakes a thread blocked in accept(); close() alone does not."""
    with contextlib.suppress(OSError):
        listener.shutdown(socket.SHUT_RDWR)
    listener.close()
