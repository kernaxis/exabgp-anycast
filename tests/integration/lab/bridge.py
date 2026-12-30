"""API bridge prototype (ADR-0002, option B), run by ExaBGP as its helper process.

Relays ExaBGP's helper stdin/stdout to a UNIX socket served by the controller.
It holds no logic: any EOF on either side ends the process, which ExaBGP must
treat as fatal (``exabgp.api.terminate=true``).

Standard library only, because it runs with ExaBGP's unprivileged user and the
system interpreter: the project virtualenv may not be readable by that user.
"""

import os
import socket
import sys
import threading


def _pump(read_fd: int, write_fd: int) -> None:
    while chunk := os.read(read_fd, 65536):
        os.write(write_fd, chunk)


def _pump_then_hang_up(read_fd: int, write_fd: int, connection: socket.socket) -> None:
    """Relay ExaBGP -> controller; when ExaBGP goes away, hang up so the controller sees EOF
    and the main relay below returns."""
    try:
        _pump(read_fd, write_fd)
    except OSError:
        pass  # the controller side is already gone: hanging up is all that is left to do
    finally:
        connection.shutdown(socket.SHUT_RDWR)


def main(socket_path: str) -> None:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.connect(socket_path)
    to_controller = threading.Thread(
        target=_pump_then_hang_up,
        args=(sys.stdin.fileno(), connection.fileno(), connection),
        daemon=True,
    )
    to_controller.start()
    # Controller -> ExaBGP. Returns on controller EOF or after the hang-up above; either way
    # the process exits, which is the only failure signal the bridge gives.
    _pump(connection.fileno(), sys.stdout.fileno())


if __name__ == "__main__":
    main(sys.argv[1])
