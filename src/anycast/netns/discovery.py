"""Discover network namespaces in `namespace_dir`, pinned by file descriptor (ADR-0005).

A namespace is identified by `(st_dev, st_ino)` of its nsfs file, never by name: the host namespace
is excluded by identity, and several files naming the same namespace collapse into one entry.
Each kept namespace holds an open descriptor, so later commands reach that exact namespace even
if its file is replaced meanwhile.

A file is recognized as a network namespace by NS_GET_NSTYPE (Linux 4.11) when the kernel has it,
otherwise by entering it with setns(CLONE_NEWNET) (Linux 4.4, Synology DSM). Which one is detected
once per process (`type_check`), never configured.
"""

import errno
import fcntl
import functools
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from .enter import call_in_namespace

HOST_NETNS = Path("/proc/self/ns/net")
NS_GET_NSTYPE = 0xB703  # _IO(0xb7, 0x3), linux/nsfs.h: returns the CLONE_NEW* type of an nsfs fd


class TypeCheck(StrEnum):
    """How a file is recognized as a network namespace."""

    IOCTL = "NS_GET_NSTYPE"
    SETNS = "setns"


@functools.cache
def type_check() -> TypeCheck:
    """The check this kernel supports, detected once per process.

    NS_GET_NSTYPE answers ENOTTY for a file outside nsfs, and before Linux 4.11 for every file:
    one answer cannot tell which. Detection therefore asks about a file known to be a network
    namespace, the process's own. Raises OSError if even that cannot be observed: an error, not
    a missing feature.
    """
    fd = os.open(HOST_NETNS, os.O_RDONLY | os.O_CLOEXEC)
    try:
        kind = fcntl.ioctl(fd, NS_GET_NSTYPE)
    except OSError as exc:
        if exc.errno == errno.ENOTTY:
            return TypeCheck.SETNS
        raise
    finally:
        os.close(fd)
    if kind != os.CLONE_NEWNET:
        raise OSError(f"NS_GET_NSTYPE on {HOST_NETNS} answered {kind:#x}, not CLONE_NEWNET")
    return TypeCheck.IOCTL


@dataclass(frozen=True, order=True)
class NetnsId:
    dev: int
    ino: int

    def __str__(self) -> str:
        return f"{self.dev}:{self.ino}"


@dataclass(frozen=True)
class PinnedNamespace:
    """A namespace reached through `fd`; `names` are the files under `namespace_dir` for it."""

    identity: NetnsId
    names: tuple[str, ...]
    fd: int

    @property
    def name(self) -> str:
        return self.names[0]

    @property
    def fd_path(self) -> str:
        return f"/proc/self/fd/{self.fd}"


@dataclass
class Discovery:
    namespaces: list[PinnedNamespace] = field(default_factory=list)
    host_aliases: list[str] = field(default_factory=list)  # files naming the host namespace
    skipped: dict[str, str] = field(default_factory=dict)  # not a network namespace: name -> why
    # Could not be opened or identified: it may be a namespace that cannot be seen.
    unopened: dict[str, str] = field(default_factory=dict)


def host_identity() -> NetnsId:
    return _identity(os.stat(HOST_NETNS))


@contextmanager
def discover(
    namespace_dir: Path, host: NetnsId | None = None, check: TypeCheck | None = None
) -> Iterator[Discovery]:
    """Pin every network namespace in `namespace_dir`; descriptors close on exit.

    `check` defaults to the one detected for this kernel. Raises OSError if the directory itself
    cannot be listed, or if no check can be detected.
    """
    host = host or host_identity()
    check = check or type_check()
    discovery = Discovery()
    by_identity: dict[NetnsId, tuple[list[str], int]] = {}
    try:
        for entry in sorted(os.scandir(namespace_dir), key=lambda item: item.name):
            try:
                # O_NONBLOCK: a FIFO dropped in the directory must not block discovery.
                fd = os.open(entry.path, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
            except OSError as exc:
                discovery.unopened[entry.name] = f"cannot open: {exc.strerror}"
                continue
            identity = _identity(os.fstat(fd))
            try:
                is_netns = _is_network_namespace(fd, check)
            except OSError as exc:
                # Not "not a namespace": it may be one that cannot be entered (permissions).
                discovery.unopened[entry.name] = f"cannot identify: {exc.strerror or exc}"
                os.close(fd)
                continue
            if not is_netns:
                discovery.skipped[entry.name] = "not a network namespace"
                os.close(fd)
            elif identity == host:
                discovery.host_aliases.append(entry.name)
                os.close(fd)
            elif identity in by_identity:
                by_identity[identity][0].append(entry.name)
                os.close(fd)
            else:
                by_identity[identity] = ([entry.name], fd)
        discovery.namespaces = [
            PinnedNamespace(identity, tuple(names), fd)
            for identity, (names, fd) in sorted(by_identity.items(), key=lambda item: item[1][0])
        ]
        yield discovery
    finally:
        for _, fd in by_identity.values():
            os.close(fd)


def still_named(namespace_dir: Path, namespace: PinnedNamespace) -> bool:
    """True if one of the namespace's files still names the pinned namespace.

    False once the container is recreated (its file now names a new namespace) or removed: a
    change made through the pinned descriptor would land in a namespace no longer in use (T06).
    """
    for name in namespace.names:
        try:
            if _identity(os.stat(namespace_dir / name)) == namespace.identity:
                return True
        except OSError:
            continue
    return False


def _is_network_namespace(fd: int, check: TypeCheck) -> bool:
    """False for any other file; raises OSError when the kernel cannot tell."""
    if check is TypeCheck.IOCTL:
        try:
            return fcntl.ioctl(fd, NS_GET_NSTYPE) == os.CLONE_NEWNET
        except OSError as exc:
            if exc.errno == errno.ENOTTY:  # not an nsfs file
                return False
            raise
    try:
        call_in_namespace(fd, lambda: None)
    except OSError as exc:
        if exc.errno == errno.EINVAL:  # not a namespace, or not a network one
            return False
        raise
    return True


def _identity(stat: os.stat_result) -> NetnsId:
    return NetnsId(stat.st_dev, stat.st_ino)
