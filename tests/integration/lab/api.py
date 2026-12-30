"""Controller-side end of the API bridge: a UNIX socket only ExaBGP's group may reach."""

import os
import socket
import struct
from dataclasses import dataclass
from pathlib import Path

ACK_TIMEOUT = 5.0


@dataclass(frozen=True)
class PeerCredentials:
    pid: int
    uid: int
    gid: int


class ApiServer:
    """Accepts exactly one bridge connection and exchanges line-based API commands."""

    def __init__(self, directory: Path, *, group_id: int) -> None:
        # ADR-0002: directory 0750 root:<exabgp group>, socket 0660 root:<exabgp group>.
        directory.mkdir(mode=0o750)
        os.chown(directory, 0, group_id)
        self.path = directory / "bgp.sock"
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(self.path))
        os.chown(self.path, 0, group_id)
        self.path.chmod(0o660)
        self._listener.listen(1)
        self._connection: socket.socket | None = None
        self._reader: socket.SocketIO | None = None

    def accept(self, timeout: float) -> PeerCredentials:
        self._listener.settimeout(timeout)
        connection, _ = self._listener.accept()
        connection.settimeout(ACK_TIMEOUT)
        self._connection = connection
        self._reader = socket.SocketIO(connection, "rb")
        return self.peer_credentials()

    def peer_credentials(self) -> PeerCredentials:
        raw = self._require_connection().getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
        return PeerCredentials(*struct.unpack("3i", raw))

    def send(self, command: str) -> str:
        """Send one API command and return ExaBGP's acknowledgement (``done``/``error``)."""
        self._require_connection().sendall(command.encode() + b"\n")
        return self._read_line()

    def wait_disconnected(self, timeout: float) -> bool:
        """Passively wait for the bridge to go away (EOF or reset), as a supervisor would."""
        connection = self._require_connection()
        connection.settimeout(timeout)
        try:
            return connection.recv(1, socket.MSG_PEEK) == b""
        except ConnectionResetError:
            return True
        except TimeoutError:
            return False
        finally:
            connection.settimeout(ACK_TIMEOUT)

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
        self._listener.close()

    def _read_line(self) -> str:
        line = bytearray()
        while not line.endswith(b"\n"):
            assert self._reader is not None
            chunk = self._reader.read(1)
            if not chunk:
                raise ConnectionError("bridge closed while waiting for an acknowledgement")
            line += chunk
        return line.decode().strip()

    def _require_connection(self) -> socket.socket:
        if self._connection is None:
            raise RuntimeError("no bridge connected")
        return self._connection
