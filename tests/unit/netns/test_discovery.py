"""Discovery on plain files and on the process's own namespaces, with both ways of recognizing a
network namespace: NS_GET_NSTYPE, and setns where the kernel lacks it (Linux 4.4). What is not a
namespace is skipped; what cannot be opened or identified is kept apart (it may be one).
Namespaces created for the purpose are covered by the integration tests."""

import errno
import os
from pathlib import Path

import pytest

from anycast.netns import discovery as discovery_module
from anycast.netns.discovery import (
    NetnsId,
    PinnedNamespace,
    TypeCheck,
    discover,
    host_identity,
    still_named,
    type_check,
)

# setns(2) checks the namespace type before privileges: refusals need none, entering needs root.
needs_setns = pytest.mark.skipif(os.geteuid() != 0, reason="entering a namespace needs root")


def _raise(error: int):  # type: ignore[no-untyped-def]
    def fail(*args: object) -> None:
        raise OSError(error, os.strerror(error))

    return fail


def test_detection_on_a_modern_kernel() -> None:
    assert type_check.__wrapped__() is TypeCheck.IOCTL


def test_detection_without_ns_get_nstype(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux < 4.11: ENOTTY even on the process's own network namespace."""
    monkeypatch.setattr("anycast.netns.discovery.fcntl.ioctl", _raise(errno.ENOTTY))
    assert type_check.__wrapped__() is TypeCheck.SETNS


@pytest.mark.parametrize("error", [errno.EPERM, errno.EACCES, errno.EIO])
def test_detection_failure_is_an_error_not_a_missing_feature(
    monkeypatch: pytest.MonkeyPatch, error: int
) -> None:
    monkeypatch.setattr("anycast.netns.discovery.fcntl.ioctl", _raise(error))
    with pytest.raises(OSError, match=os.strerror(error)) as raised:
        type_check.__wrapped__()
    assert raised.value.errno == error


def test_detection_rejects_an_impossible_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("anycast.netns.discovery.fcntl.ioctl", lambda fd, request: os.CLONE_NEWUTS)
    with pytest.raises(OSError, match="not CLONE_NEWNET"):
        type_check.__wrapped__()


@pytest.mark.parametrize("check", list(TypeCheck))
def test_plain_files_and_fifos_are_skipped_without_blocking(
    tmp_path: Path, check: TypeCheck
) -> None:
    (tmp_path / "regular").write_text("")
    os.mkfifo(tmp_path / "fifo")

    with discover(tmp_path, host=NetnsId(4, 1), check=check) as discovery:
        assert discovery.namespaces == []
        assert discovery.skipped == {
            "fifo": "not a network namespace",
            "regular": "not a network namespace",
        }
        assert discovery.unopened == {}


@pytest.mark.parametrize("check", list(TypeCheck))
def test_another_namespace_type_is_skipped(tmp_path: Path, check: TypeCheck) -> None:
    """setns(CLONE_NEWNET) refuses a UTS namespace with EINVAL, as it does /dev/null."""
    (tmp_path / "uts").symlink_to("/proc/self/ns/uts")
    (tmp_path / "null").symlink_to("/dev/null")

    with discover(tmp_path, host=NetnsId(4, 1), check=check) as discovery:
        assert discovery.skipped == {
            "null": "not a network namespace",
            "uts": "not a network namespace",
        }
        assert discovery.unopened == {}


@pytest.mark.parametrize(
    "check", [TypeCheck.IOCTL, pytest.param(TypeCheck.SETNS, marks=needs_setns)]
)
def test_host_namespace_is_excluded_by_identity(tmp_path: Path, check: TypeCheck) -> None:
    (tmp_path / "default").symlink_to("/proc/self/ns/net")

    with discover(tmp_path, check=check) as discovery:
        assert discovery.host_aliases == ["default"]
        assert discovery.namespaces == []
        assert discovery.skipped == {}


@pytest.mark.parametrize(
    "check", [TypeCheck.IOCTL, pytest.param(TypeCheck.SETNS, marks=needs_setns)]
)
def test_network_namespace_is_pinned_by_identity(tmp_path: Path, check: TypeCheck) -> None:
    """With a stand-in host identity, the process's own namespace counts as a container's."""
    (tmp_path / "web").symlink_to("/proc/self/ns/net")
    (tmp_path / "web-alias").symlink_to("/proc/self/ns/net")

    with discover(tmp_path, host=NetnsId(4, 1), check=check) as discovery:
        (namespace,) = discovery.namespaces
        assert namespace.identity == host_identity()
        assert namespace.names == ("web", "web-alias")


@pytest.mark.parametrize(
    ("check", "target", "error"),
    [
        (TypeCheck.SETNS, "call_in_namespace", errno.EPERM),
        (TypeCheck.SETNS, "call_in_namespace", errno.ENOMEM),
        (TypeCheck.IOCTL, "fcntl.ioctl", errno.EPERM),
    ],
)
def test_identification_error_is_not_a_skipped_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check: TypeCheck, target: str, error: int
) -> None:
    """A refusal is not an answer: the entry may be a namespace that cannot be entered."""
    (tmp_path / "web").symlink_to("/proc/self/ns/net")
    monkeypatch.setattr(f"anycast.netns.discovery.{target}", _raise(error))

    with discover(tmp_path, host=NetnsId(4, 1), check=check) as discovery:
        assert discovery.unopened == {"web": f"cannot identify: {os.strerror(error)}"}
        assert discovery.skipped == {}
        assert discovery.namespaces == []


def test_check_defaults_to_the_detected_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    used: list[TypeCheck] = []
    monkeypatch.setattr(discovery_module, "type_check", lambda: TypeCheck.SETNS)

    def record(fd: int, check: TypeCheck) -> bool:
        used.append(check)
        return False

    monkeypatch.setattr(discovery_module, "_is_network_namespace", record)
    (tmp_path / "regular").write_text("")

    with discover(tmp_path, host=NetnsId(4, 1)):
        assert used == [TypeCheck.SETNS]


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any file")
def test_unopenable_entry_is_reported_apart(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.write_text("")
    locked.chmod(0)

    with discover(tmp_path, host=NetnsId(4, 1), check=TypeCheck.IOCTL) as discovery:
        assert discovery.unopened == {"locked": "cannot open: Permission denied"}
        assert discovery.skipped == {}


def test_still_named_follows_the_file_not_the_descriptor(tmp_path: Path) -> None:
    """T06: once the file names something else (container recreated), the pin is stale."""
    path = tmp_path / "web"
    path.write_text("")
    stat = os.stat(path)
    pinned = PinnedNamespace(NetnsId(stat.st_dev, stat.st_ino), ("web",), fd=-1)

    assert still_named(tmp_path, pinned)
    path.unlink()
    assert not still_named(tmp_path, pinned)
    path.write_text("")  # a new file: a new inode
    replaced = os.stat(path).st_ino != pinned.identity.ino
    assert still_named(tmp_path, pinned) is not replaced
