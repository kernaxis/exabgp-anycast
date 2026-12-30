"""Reads from /proc used by `doctor`: effective capabilities and the mount table."""

from dataclasses import dataclass
from pathlib import Path

CAP_NET_ADMIN = 12
CAP_SYS_ADMIN = 21

# Filesystems on which flock() is not reliable, or whose data does not survive the host (ADR-0003).
NETWORK_FILESYSTEMS = frozenset(
    {"nfs", "nfs4", "cifs", "smb3", "smbfs", "9p", "ceph", "glusterfs", "fuse.sshfs", "afs"}
)


def effective_capabilities(status: str) -> int:
    """`CapEff` bitmask from the text of /proc/<pid>/status."""
    for line in status.splitlines():
        if line.startswith("CapEff:"):
            return int(line.split(":", 1)[1].strip(), 16)
    raise ValueError("no CapEff line in process status")


def has_capability(mask: int, capability: int) -> bool:
    return bool(mask >> capability & 1)


@dataclass(frozen=True)
class Mount:
    mount_point: str
    optional_fields: tuple[str, ...]
    fs_type: str

    @property
    def receives_propagation(self) -> bool:
        """True for a slave mount (`master:N`): mounts made on the host side appear here."""
        return any(field.startswith("master:") for field in self.optional_fields)


def parse_mountinfo(text: str) -> list[Mount]:
    """Parse /proc/<pid>/mountinfo (proc(5)): fields, optional fields, '-', fs type, source."""
    mounts = []
    for line in text.splitlines():
        before, separator, after = line.partition(" - ")
        if not separator:
            continue
        fields = before.split()
        if len(fields) < 6:
            continue
        mounts.append(
            Mount(
                mount_point=_unescape(fields[4]),
                optional_fields=tuple(fields[6:]),
                fs_type=after.split()[0],
            )
        )
    return mounts


def covering_mount(mounts: list[Mount], path: Path) -> Mount | None:
    """The mount `path` lives on: the longest mount point that is `path` or one of its parents.

    The last matching entry wins, as later mounts hide earlier ones on the same point.
    """
    best: Mount | None = None
    for mount in mounts:
        point = Path(mount.mount_point)
        if (point == path or point in path.parents) and (
            best is None or len(point.parts) >= len(Path(best.mount_point).parts)
        ):
            best = mount
    return best


def _unescape(field: str) -> str:
    """mountinfo escapes space, tab, newline and backslash as octal sequences."""
    for escaped, char in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
        field = field.replace(escaped, char)
    return field
