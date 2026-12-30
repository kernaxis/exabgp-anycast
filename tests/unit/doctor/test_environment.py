import errno
import os
from pathlib import Path

from anycast.doctor.environment import (
    SystemFacts,
    check_capabilities,
    check_kernel,
    check_namespace_dir,
    check_state_dir,
)
from anycast.doctor.report import Status
from anycast.netns.discovery import TypeCheck
from anycast.system.procfs import Mount

ALL_CAPABILITIES = (1 << 12) | (1 << 21)


def _facts(*mounts: Mount, capabilities: int = ALL_CAPABILITIES) -> SystemFacts:
    return SystemFacts(capabilities, list(mounts))


def test_kernel_reports_how_namespaces_are_identified() -> None:
    modern = check_kernel(TypeCheck.IOCTL)
    assert (modern.check, modern.status) == ("kernel", Status.OK)
    assert modern.subject == f"Linux {os.uname().release}"
    assert "NS_GET_NSTYPE" in modern.message
    assert "SIGCHLD" in modern.message

    old = check_kernel(TypeCheck.SETNS)
    assert old.status is Status.INFO  # a supported compatibility path, not a fault
    assert "NS_GET_NSTYPE unavailable" in old.message
    assert "setns" in old.message


def test_kernel_detection_failure_is_an_error() -> None:
    finding = check_kernel(OSError(errno.EPERM, os.strerror(errno.EPERM)))
    assert finding.status is Status.ERROR
    assert "Operation not permitted" in finding.message


def test_capabilities() -> None:
    assert check_capabilities(_facts()).status is Status.OK
    missing = check_capabilities(_facts(capabilities=1 << 12))
    assert missing.status is Status.ANOMALY
    assert "SYS_ADMIN" in missing.message


def test_namespace_dir_must_receive_propagation(tmp_path: Path) -> None:
    slave = Mount(str(tmp_path), ("master:7",), "tmpfs")
    private = Mount(str(tmp_path), (), "tmpfs")

    assert check_namespace_dir(tmp_path, _facts(slave)).status is Status.OK
    assert check_namespace_dir(tmp_path, _facts(private)).status is Status.ANOMALY
    assert check_namespace_dir(tmp_path / "absent", _facts(slave)).status is Status.ERROR


def test_state_dir_must_be_local_and_persistent(tmp_path: Path) -> None:
    def status(fs_type: str) -> Status:
        return check_state_dir(tmp_path, _facts(Mount("/", (), fs_type))).status

    assert status("ext4") is Status.OK
    assert status("nfs4") is Status.ANOMALY
    assert status("tmpfs") is Status.ANOMALY
    assert check_state_dir(tmp_path / "absent", _facts()).status is Status.ANOMALY
