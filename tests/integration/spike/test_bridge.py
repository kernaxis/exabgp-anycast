"""The bridge prototype ends on EOF from either side (ADR-0002 failure signal)."""

import socket
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

BRIDGE = Path(__file__).parent.parent / "lab" / "bridge.py"


@pytest.fixture
def bridge(tmp_path: Path) -> Iterator[tuple[subprocess.Popen[bytes], socket.socket]]:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(tmp_path / "bgp.sock"))
    listener.listen(1)
    process = subprocess.Popen(
        ["python3", str(BRIDGE), str(tmp_path / "bgp.sock")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    listener.settimeout(5)
    connection, _ = listener.accept()
    connection.settimeout(5)
    try:
        yield process, connection
    finally:
        process.kill()
        process.wait(timeout=5)
        connection.close()
        listener.close()


def test_exabgp_side_eof_reaches_the_controller(
    bridge: tuple[subprocess.Popen[bytes], socket.socket],
) -> None:
    process, connection = bridge
    assert process.stdin is not None

    process.stdin.close()  # ExaBGP went away

    assert connection.recv(1) == b""
    assert process.wait(timeout=5) == 0


def test_controller_side_eof_ends_the_bridge(
    bridge: tuple[subprocess.Popen[bytes], socket.socket],
) -> None:
    process, connection = bridge

    connection.shutdown(socket.SHUT_RDWR)

    assert process.wait(timeout=5) == 0
