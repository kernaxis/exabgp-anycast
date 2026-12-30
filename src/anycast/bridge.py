"""The API bridge (ADR-0002, option B), run by ExaBGP as its helper process.

Relays ExaBGP's helper stdin/stdout to the UNIX socket the controller listens on. It holds no
logic: an EOF on either side ends the process, and the controller treats the end of the
connection as fatal (ExaBGP itself ignores the death of its helper, E16).

Standard library only and no package imports: it runs under ExaBGP's unprivileged user, possibly
with the system interpreter, as a standalone file.
"""

import os
import socket
import sys
import threading


def _pump(read_fd: int, write_fd: int) -> None:
    while chunk := os.read(read_fd, 65536):
        os.write(write_fd, chunk)


def _pump_then_hang_up(read_fd: int, write_fd: int, connection: socket.socket) -> None:
    """Relay ExaBGP -> controller; when ExaBGP goes away, hang up so the controller sees EOF."""
    try:
        _pump(read_fd, write_fd)
    except OSError:
        pass  # the controller side is already gone: hanging up is all that is left to do
    finally:
        connection.shutdown(socket.SHUT_RDWR)


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        sys.exit("usage: anycast-bgp-bridge SOCKET")
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.connect(args[0])
    to_controller = threading.Thread(
        target=_pump_then_hang_up,
        args=(sys.stdin.fileno(), connection.fileno(), connection),
        daemon=True,
    )
    to_controller.start()
    # Controller -> ExaBGP: returns on controller EOF or after the hang-up above; either way the
    # process exits, which is the only failure signal the bridge gives.
    _pump(connection.fileno(), sys.stdout.fileno())


if __name__ == "__main__":
    main()
