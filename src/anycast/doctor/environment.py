"""Checks on the controller's environment: kernel, privileges, namespace mount, state directory."""

import os
from dataclasses import dataclass
from pathlib import Path

from ..netns.discovery import TypeCheck
from ..system.procfs import (
    CAP_NET_ADMIN,
    CAP_SYS_ADMIN,
    NETWORK_FILESYSTEMS,
    Mount,
    covering_mount,
    effective_capabilities,
    has_capability,
    parse_mountinfo,
)
from .report import Finding, Status

VOLATILE_FILESYSTEMS = frozenset({"tmpfs", "ramfs"})


@dataclass(frozen=True)
class SystemFacts:
    """What doctor reads from /proc, gathered once so checks stay pure and testable."""

    capabilities: int
    mounts: list[Mount]

    @classmethod
    def read(cls) -> "SystemFacts":
        status = Path("/proc/self/status").read_text()
        mountinfo = Path("/proc/self/mountinfo").read_text()
        return cls(effective_capabilities(status), parse_mountinfo(mountinfo))


def check_kernel(check: TypeCheck | OSError) -> Finding:
    """How namespaces are identified on this kernel; `run` uses the same detection."""
    release = f"Linux {os.uname().release}"
    if isinstance(check, OSError):
        return Finding(
            "kernel", Status.ERROR, release, f"cannot tell how to identify namespaces: {check}"
        )
    if check is TypeCheck.SETNS:
        return Finding(
            "kernel",
            Status.INFO,
            release,
            "NS_GET_NSTYPE unavailable (Linux < 4.11): namespaces identified with setns; "
            "ExaBGP supervised by SIGCHLD",
        )
    return Finding(
        "kernel",
        Status.OK,
        release,
        "namespaces identified with NS_GET_NSTYPE; ExaBGP supervised by SIGCHLD",
    )


def check_capabilities(facts: SystemFacts) -> Finding:
    missing = [
        name
        for name, capability in (("NET_ADMIN", CAP_NET_ADMIN), ("SYS_ADMIN", CAP_SYS_ADMIN))
        if not has_capability(facts.capabilities, capability)
    ]
    if missing:
        return Finding(
            "privileges",
            Status.ANOMALY,
            "capabilities",
            f"missing {', '.join(missing)}: namespaces cannot be entered or changed",
        )
    return Finding("privileges", Status.OK, "capabilities", "NET_ADMIN and SYS_ADMIN present")


def check_namespace_dir(path: Path, facts: SystemFacts) -> Finding:
    if not path.is_dir():
        return Finding(
            "netns", Status.ERROR, str(path), "namespace_dir is not a readable directory"
        )
    mount = covering_mount(facts.mounts, path)
    if mount is None or not mount.receives_propagation:
        # Without propagation, a container recreated after start-up never appears here (C13).
        return Finding(
            "netns",
            Status.ANOMALY,
            str(path),
            "not a slave mount: namespaces created after start-up stay invisible "
            "(mount it with ro,rslave)",
        )
    return Finding("netns", Status.OK, str(path), "slave mount, receives new namespaces")


def check_state_dir(path: Path, facts: SystemFacts) -> Finding:
    if not path.is_dir():
        return Finding("state", Status.ANOMALY, str(path), "state_dir does not exist")
    mount = covering_mount(facts.mounts, path)
    fs_type = mount.fs_type if mount is not None else "unknown"
    if fs_type in VOLATILE_FILESYSTEMS:
        return Finding(
            "state",
            Status.ANOMALY,
            str(path),
            f"volatile ({fs_type}): applied.json would not survive a restart",
        )
    if fs_type in NETWORK_FILESYSTEMS:
        # flock() is not reliable on network filesystems (ADR-0003).
        return Finding("state", Status.ANOMALY, str(path), f"on a network filesystem ({fs_type})")
    return Finding("state", Status.OK, str(path), f"local filesystem ({fs_type})")
