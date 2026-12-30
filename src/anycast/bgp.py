"""Talking to ExaBGP through the bridge: text API commands, one acknowledgement each (ADR-0001).

Commands are built only from validated, normalized values (`ipaddress` objects and integers);
no configuration text reaches them. `done` means ExaBGP accepted the command, never that the peer
received it (E10).
"""

import socket

from .config import FamilyService
from .config.types import IPAddress
from .dataplane import host_prefix

ACK_TIMEOUT = 5.0  # seconds: ExaBGP answers within a reactor loop
_LINE_LIMIT = 4096


class BridgeError(Exception):
    """The bridge is gone or does not answer: ExaBGP can no longer be controlled. Fatal."""


class CommandRejected(Exception):
    """ExaBGP answered `error`: a bug or an incompatibility, never a network condition."""


def announce_command(peer: IPAddress, entry: FamilyService) -> str:
    next_hop = "self" if entry.next_hop == "self" else str(entry.next_hop)
    command = f"neighbor {peer} announce route {host_prefix(entry.vip)} next-hop {next_hop}"
    return command if entry.med is None else f"{command} med {entry.med}"


def withdraw_command(peer: IPAddress, entry: FamilyService) -> str:
    """By prefix only: ExaBGP finds the route without its attributes (checked in PR1)."""
    return f"neighbor {peer} withdraw route {host_prefix(entry.vip)}"


class BgpChannel:
    """The controller's end of the bridge socket. Only the controller loop uses it."""

    def __init__(self, connection: socket.socket, ack_timeout: float = ACK_TIMEOUT) -> None:
        self._connection = connection
        self._ack_timeout = ack_timeout
        self._buffer = bytearray()

    def fileno(self) -> int:
        return self._connection.fileno()

    def send(self, command: str) -> list[str]:
        """Send one command and wait for its acknowledgement.

        Returns any unexpected lines read before it. Raises CommandRejected on `error`, and
        BridgeError if the bridge closes or the acknowledgement does not arrive in time.
        """
        try:
            self._connection.settimeout(self._ack_timeout)
            self._connection.sendall(command.encode("ascii") + b"\n")
        except OSError as exc:
            raise BridgeError(f"cannot send to ExaBGP: {exc}") from None
        stray: list[str] = []
        while True:
            line = self._read_line()
            if line == "done":
                return stray
            if line == "error":
                raise CommandRejected(f"ExaBGP refused: {command}")
            stray.append(line)

    def pending(self) -> list[str]:
        """Lines ExaBGP sent unprompted, read without blocking. Raises BridgeError on EOF.

        Called when the socket is readable between commands: with acknowledgements on and no
        event subscription, only the end of the bridge is expected there.
        """
        self._connection.settimeout(0)
        lines: list[str] = []
        try:
            self._receive()
            while b"\n" in self._buffer:
                lines.append(self._pop_line())
        except BlockingIOError:
            pass
        return lines

    def close(self) -> None:
        self._connection.close()

    def _read_line(self) -> str:
        while b"\n" not in self._buffer:
            try:
                self._receive()
            except TimeoutError:
                raise BridgeError("no acknowledgement from ExaBGP in time") from None
        return self._pop_line()

    def _receive(self) -> None:
        try:
            chunk = self._connection.recv(_LINE_LIMIT)
        except (BlockingIOError, TimeoutError):
            raise
        except OSError as exc:
            raise BridgeError(f"bridge connection lost: {exc}") from None
        if not chunk:
            raise BridgeError("the bridge closed the connection")
        self._buffer += chunk
        if len(self._buffer) > _LINE_LIMIT and b"\n" not in self._buffer:
            raise BridgeError("oversized line from ExaBGP")

    def _pop_line(self) -> str:
        line, _, rest = self._buffer.partition(b"\n")
        self._buffer = bytearray(rest)
        return line.decode("utf-8", errors="replace").strip()
