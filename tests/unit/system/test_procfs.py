from pathlib import Path

import pytest

from anycast.system.procfs import (
    CAP_NET_ADMIN,
    CAP_SYS_ADMIN,
    covering_mount,
    effective_capabilities,
    has_capability,
    parse_mountinfo,
)

MOUNTINFO = """\
22 1 254:0 / / rw,relatime shared:1 - ext4 /dev/vda rw
30 22 0:5 / /run rw,nosuid shared:5 - tmpfs tmpfs rw
41 30 0:4 / /host-netns ro,relatime master:7 - tmpfs tmpfs rw
42 22 0:40 / /var/lib/anycast rw - nfs4 server:/export rw
43 22 0:41 / /with\\040space rw - ext4 /dev/vdb rw
44 30 0:42 / /run rw - tmpfs tmpfs rw
"""


def test_effective_capabilities() -> None:
    mask = effective_capabilities("Name:\tx\nCapEff:\t0000000000201000\n")

    assert has_capability(mask, CAP_NET_ADMIN)
    assert has_capability(mask, CAP_SYS_ADMIN)
    assert not has_capability(mask, 0)


def test_missing_capeff_is_an_error() -> None:
    with pytest.raises(ValueError, match="CapEff"):
        effective_capabilities("Name:\tx\n")


def test_mountinfo_fields_and_propagation() -> None:
    mounts = parse_mountinfo(MOUNTINFO)

    netns = covering_mount(mounts, Path("/host-netns"))
    assert netns is not None
    assert (netns.fs_type, netns.receives_propagation) == ("tmpfs", True)
    root = covering_mount(mounts, Path("/etc"))
    assert root is not None
    assert (root.mount_point, root.receives_propagation) == ("/", False)


def test_covering_mount_prefers_deepest_then_latest() -> None:
    mounts = parse_mountinfo(MOUNTINFO)

    state = covering_mount(mounts, Path("/var/lib/anycast/sub"))
    assert state is not None
    assert state.fs_type == "nfs4"
    run = covering_mount(mounts, Path("/run/anycast"))
    assert run is not None
    assert run.optional_fields == ()  # mount 44 hides mount 30 on /run


def test_mount_points_are_unescaped() -> None:
    mount = covering_mount(parse_mountinfo(MOUNTINFO), Path("/with space/x"))

    assert mount is not None
    assert mount.mount_point == "/with space"
