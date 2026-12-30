"""The controller's only persistent state: `applied.json` and the instance lock (ADR-0003).

`applied.json` lists the VIPs and route prefixes the controller may have installed. It exists for
one case: a service removed from the configuration, whose resources nothing else identifies.
It is not a journal: no per-resource state, no recovery protocol.
"""

import fcntl
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from pathlib import Path

from ..config.types import IPAddress
from ..netns.iproute import IPNetwork

APPLIED_FILE = "applied.json"
LOCK_FILE = "instance.lock"
_VERSION = 1
_MAX_BYTES = 1024 * 1024


class StateError(Exception):
    """The state directory cannot be used: unreadable or invalid file, lock already held."""


@dataclass(frozen=True)
class Applied:
    vips: frozenset[IPAddress] = frozenset()
    routes: frozenset[IPNetwork] = frozenset()

    def __or__(self, other: "Applied") -> "Applied":
        return Applied(self.vips | other.vips, self.routes | other.routes)

    def to_json(self) -> str:
        data = {
            "version": _VERSION,
            "vips": [str(vip) for vip in sorted(self.vips, key=_address_key)],
            "routes": [str(prefix) for prefix in sorted(self.routes, key=_network_key)],
        }
        return json.dumps(data, indent=2) + "\n"

    @classmethod
    def from_json(cls, text: str) -> "Applied":
        try:
            data = json.loads(text)
            if not isinstance(data, dict) or data.get("version") != _VERSION:
                raise ValueError(f"expected version {_VERSION}")
            if set(data) != {"version", "vips", "routes"}:
                raise ValueError("expected exactly the keys version, vips, routes")
            vips = frozenset(ip_address(_text(item)) for item in _list(data["vips"]))
            routes = frozenset(ip_network(_text(item)) for item in _list(data["routes"]))
        except ValueError as exc:  # JSONDecodeError and ipaddress errors included
            raise StateError(f"{APPLIED_FILE} is invalid: {exc}") from None
        return cls(vips, routes)


class AppliedStore:
    """`state_dir/applied.json`, written atomically. Absent means nothing was applied."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / APPLIED_FILE

    def load(self) -> Applied:
        try:
            with self.path.open("rb") as handle:
                raw = handle.read(_MAX_BYTES + 1)
        except FileNotFoundError:
            return Applied()
        except OSError as exc:
            raise StateError(f"cannot read {self.path}: {exc.strerror}") from None
        if len(raw) > _MAX_BYTES:
            raise StateError(f"{self.path} is larger than {_MAX_BYTES} bytes")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise StateError(f"{APPLIED_FILE} is invalid: not UTF-8") from None
        return Applied.from_json(text)

    def save(self, applied: Applied) -> None:
        """Temporary file, fsync, rename, fsync of the directory: a crash leaves either version."""
        directory = self.path.parent
        try:
            fd, temporary = tempfile.mkstemp(prefix=".applied-", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(applied.to_json())
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.path)
            except BaseException:
                Path(temporary).unlink(missing_ok=True)
                raise
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError as exc:
            raise StateError(f"cannot write {self.path}: {exc.strerror}") from None


@contextmanager
def instance_lock(state_dir: Path) -> Iterator[None]:
    """Hold `state_dir/instance.lock` exclusively: two controllers would undo each other."""
    try:
        fd = os.open(state_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise StateError(f"cannot open {state_dir / LOCK_FILE}: {exc.strerror}") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StateError(f"another controller holds {state_dir / LOCK_FILE}") from None
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


def _list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError("expected a list")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"expected a string, got {value!r}")
    return value


def _address_key(ip: IPAddress) -> tuple[int, int]:
    return ip.version, int(ip)


def _network_key(network: IPNetwork) -> tuple[int, int, int]:
    return network.version, int(network.network_address), network.prefixlen
