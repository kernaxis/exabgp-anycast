"""`applied.json` and the instance lock (ADR-0003)."""

import os
import stat
from ipaddress import ip_address, ip_network
from pathlib import Path

import pytest

from anycast.dataplane import Applied, AppliedStore, StateError, instance_lock

APPLIED = Applied(
    frozenset({ip_address("10.0.0.10"), ip_address("10.0.0.9"), ip_address("fd00::1")}),
    frozenset({ip_network("10.0.0.10/32"), ip_network("fd00::1/128")}),
)


def test_absent_file_means_nothing_applied(tmp_path: Path) -> None:
    assert AppliedStore(tmp_path).load() == Applied()


def test_round_trip_is_sorted_and_private(tmp_path: Path) -> None:
    store = AppliedStore(tmp_path)

    store.save(APPLIED)

    assert store.load() == APPLIED
    text = store.path.read_text()
    assert text.index("10.0.0.9") < text.index("10.0.0.10")  # numeric order, not textual
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert [entry.name for entry in tmp_path.iterdir()] == ["applied.json"]  # no temporary left


@pytest.mark.parametrize(
    "content",
    [
        "{",
        "[]",
        '{"version": 2, "vips": [], "routes": []}',
        '{"version": 1, "vips": []}',
        '{"version": 1, "vips": [], "routes": [], "extra": 1}',
        '{"version": 1, "vips": ["10.0.0.300"], "routes": []}',
        '{"version": 1, "vips": [167772170], "routes": []}',
        '{"version": 1, "vips": [], "routes": ["10.0.0.1/24"]}',
        '{"version": 1, "vips": "10.0.0.1", "routes": []}',
    ],
)
def test_invalid_file_is_refused(tmp_path: Path, content: str) -> None:
    """Never guessed: an unreadable record stops the controller instead of being ignored."""
    (tmp_path / "applied.json").write_text(content)

    with pytest.raises(StateError):
        AppliedStore(tmp_path).load()


def test_oversized_or_binary_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "applied.json"
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(StateError, match="UTF-8"):
        AppliedStore(tmp_path).load()
    path.write_bytes(b" " * (1024 * 1024 + 1))
    with pytest.raises(StateError, match="larger"):
        AppliedStore(tmp_path).load()


def test_unwritable_directory_is_a_state_error(tmp_path: Path) -> None:
    with pytest.raises(StateError, match="cannot write"):
        AppliedStore(tmp_path / "absent").save(APPLIED)


def test_instance_lock_is_exclusive_and_released(tmp_path: Path) -> None:
    with (
        instance_lock(tmp_path),
        pytest.raises(StateError, match="another controller"),
        instance_lock(tmp_path),
    ):
        pass
    with instance_lock(tmp_path):  # released on exit
        pass
    assert stat.S_IMODE(os.stat(tmp_path / "instance.lock").st_mode) == 0o600
