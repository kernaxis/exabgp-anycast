"""Integration fixtures: a disposable ExaBGP <-> BIRD lab on loopback.

These tests need root (ExaBGP drops to ``nobody``, netns creation), iproute2,
``nsenter`` and BIRD 2. When anything is missing the whole directory is skipped
with an explicit reason: a skipped test is reported as not executed, never passed.
CI sets ``ANYCAST_REQUIRE_INTEGRATION=1`` so that a missing requirement fails the
run instead of silently skipping it.
"""

import grp
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from anycast import doctor, supervisor
from anycast.netns import discovery
from anycast.netns.discovery import TypeCheck

from .lab.api import ApiServer
from .lab.bird import Bird
from .lab.exabgp import Exabgp, ExabgpPolicy
from .lab.site import Site
from .lab.topology import LAB
from .lab.wait import wait_until

REQUIRED_TOOLS = ("bird", "birdc", "ip", "nsenter")
REQUIRE_ENV = "ANYCAST_REQUIRE_INTEGRATION"
BRIDGE_SOURCE = Path(__file__).parent / "lab" / "bridge.py"
EXABGP_GROUP = "nogroup"  # primary group of the lab's ExaBGP user (nobody)


def _missing_requirements() -> list[str]:
    missing = [tool for tool in REQUIRED_TOOLS if shutil.which(tool) is None]
    if os.geteuid() != 0:
        missing.append("root privileges")
    return missing


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    here = Path(__file__).parent
    missing = _missing_requirements()
    if missing and os.environ.get(REQUIRE_ENV) == "1":
        raise pytest.UsageError(
            f"{REQUIRE_ENV}=1 but integration requirements are missing: {missing}"
        )
    for item in items:
        if here not in item.path.parents:
            continue
        item.add_marker(pytest.mark.integration)
        if missing:
            item.add_marker(pytest.mark.skip(reason=f"missing: {', '.join(missing)}"))


@pytest.fixture
def ipv6() -> None:
    """Skip without kernel IPv6 support, unless integration is required (then it is a failure)."""
    if Path("/proc/sys/net/ipv6").exists():
        return
    if os.environ.get(REQUIRE_ENV) == "1":
        pytest.fail("IPv6 is required for this test but the kernel has no IPv6 support")
    pytest.skip("kernel without IPv6 support")


@pytest.fixture
def lab_dir() -> Iterator[Path]:
    """A world-traversable directory: ExaBGP's unprivileged helper must read the bridge."""
    directory = Path(tempfile.mkdtemp(prefix="anycast-lab-", dir="/tmp"))
    directory.chmod(0o755)
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


@dataclass
class BgpLab:
    bird: Bird
    exabgp: Exabgp
    api: ApiServer

    def wait_established(self) -> None:
        wait_until(
            lambda: self.bird.session().state == "Established",
            what="BGP session established",
            timeout=30,
        )

    def wait_route(self, prefix: str, *, present: bool = True) -> None:
        wait_until(
            lambda: (prefix in self.bird.routes()) == present,
            what=f"route {prefix} {'present' if present else 'absent'} in BIRD",
            timeout=10,
        )


@contextmanager
def running_lab(lab_dir: Path, policy: ExabgpPolicy) -> Iterator[BgpLab]:
    """Start BIRD, the API socket and ExaBGP; stop whatever started, even if startup fails."""
    bridge = lab_dir / "bridge.py"
    shutil.copyfile(BRIDGE_SOURCE, bridge)
    bridge.chmod(0o644)

    with ExitStack() as cleanup:
        bird = Bird(lab_dir, LAB)
        bird.start()
        cleanup.callback(bird.stop)
        wait_until(bird.is_ready, what="BIRD control socket", timeout=10)

        api = ApiServer(lab_dir / "bgp", group_id=grp.getgrnam(EXABGP_GROUP).gr_gid)
        cleanup.callback(api.close)

        exabgp = Exabgp(lab_dir, LAB, bridge=bridge, socket_path=api.path, policy=policy)
        exabgp.start()
        cleanup.callback(exabgp.stop)
        api.accept(timeout=20)

        yield BgpLab(bird=bird, exabgp=exabgp, api=api)


@pytest.fixture
def bgp_lab(lab_dir: Path) -> Iterator[BgpLab]:
    """ExaBGP with the ADR-0002 policy, bridge connected, session established."""
    with running_lab(lab_dir, ExabgpPolicy()) as lab:
        lab.wait_established()
        yield lab


@pytest.fixture(params=list(TypeCheck), ids=str)
def namespace_check(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> TypeCheck:
    """Both ways of recognizing a namespace, whatever the CI kernel has: NS_GET_NSTYPE, and the
    setns fallback that Linux < 4.11 (Synology DSM) needs. `run` and doctor detect it alone."""
    check: TypeCheck = request.param
    for module in (discovery, doctor, supervisor):  # each looks the detection up by name
        monkeypatch.setattr(module, "type_check", lambda: check)
    return check


@pytest.fixture
def site() -> Iterator[Site]:
    """A lab site (private namespace directory and namespaces), removed after each test."""
    root = Path(tempfile.mkdtemp(prefix="anycast-site-"))
    lab = Site(root)
    try:
        yield lab
    finally:
        try:
            lab.close()
        finally:
            shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def bird(site: Site) -> Iterator[Bird]:
    """The BGP peer of `anycast run`, in its own directory of the site."""
    workdir = site.root / "bird"
    workdir.mkdir()
    peer = Bird(workdir, LAB)
    peer.start()
    try:
        wait_until(peer.is_ready, what="BIRD control socket", timeout=10)
        yield peer
    finally:
        peer.stop()
