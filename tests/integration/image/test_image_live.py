"""The image end to end, as compose runs it: host network, read-only rootfs, tmpfs, mounts.

BIRD and the backend namespace live on the host as in the netns tests; only the controller and
its ExaBGP run in the container. Checks announce, then `docker stop` (SIGTERM through tini):
withdraw, cleanup of everything owned, exit 0.
"""

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from ..lab.bird import Bird
from ..lab.netns import Netns
from ..lab.site import Site
from ..lab.topology import LAB
from ..lab.wait import wait_until
from ..netns.test_probe_live import serving
from ..netns.test_reconcile_live import lo_addresses, routes_to
from ..netns.test_run_live import BACKEND, HOST_SIDE, PORT, PREFIX, VIP
from .conftest import docker


def write_config(site: Site) -> Path:
    """The netns tests' service, with the image's own runtime paths (only the drain shortened)."""
    directory = site.root / "config"
    directory.mkdir()
    data: dict[str, Any] = {
        "version": 1,
        "site": "lab",
        "routing": {"mode": "managed"},
        "bgp": {
            "router_id": LAB.speaker_address,
            "local_address": LAB.speaker_address,
            "local_as": LAB.asn,
            "hold_time": LAB.hold_time,
            "neighbors": [{"address": LAB.peer_address, "peer_as": LAB.asn, "families": ["ipv4"]}],
        },
        "defaults": {"vip_target": "container"},
        "runtime": {"drain_timeout": 1},
        "services": {
            "web": {
                "healthcheck": {
                    "scheme": "tcp",
                    "port": PORT,
                    "interval": 2,
                    "fast_interval": 0.5,
                    "cycle_timeout": 1.5,
                    "probe_timeout": 1,
                },
                "ipv4": {"vip": VIP, "backend": BACKEND, "next_hop": "backend"},
            }
        },
    }
    (directory / "config.yaml").write_text(yaml.safe_dump(data))
    return directory


class Container:
    def __init__(self, image: str, site: Site) -> None:
        self.name = f"anycast-test-{uuid.uuid4().hex[:8]}"
        self.state = site.root / "state"
        self.state.mkdir()
        docker(
            "run", "--detach", "--name", self.name,
            "--network", "host",
            "--cap-add", "NET_ADMIN", "--cap-add", "SYS_ADMIN",
            "--read-only", "--tmpfs", "/run/anycast", "--tmpfs", "/tmp",
            "-v", f"{write_config(site)}:/config:ro",
            # Production mounts /var/run/docker/netns with rslave to see later containers; the
            # lab's namespaces all exist before the start, a plain recursive bind is enough.
            "-v", f"{site.dir.path}:/host-netns:ro",
            "-v", f"{self.state}:/var/lib/anycast",
            "-e", f"exabgp_tcp_port={LAB.bgp_port}",
            image,
        )  # fmt: skip

    def events(self) -> list[dict[str, Any]]:
        lines = self.logs().splitlines()
        return [json.loads(line) for line in lines if line.startswith("{")]

    def logs(self) -> str:
        result = docker("logs", self.name, check=False)
        return (result.stdout + result.stderr)[-4000:]

    def remove(self) -> None:
        docker("rm", "--force", self.name, check=False)


@pytest.fixture
def container(image: str, site: Site, web: Netns) -> Iterator[Container]:
    """Started once the backend namespace exists: the netns mount is not propagated."""
    running = Container(image, site)
    try:
        yield running
    finally:
        running.remove()


@pytest.fixture
def web(site: Site) -> Netns:
    return site.namespace("web", f"{BACKEND}/24", host_cidr=HOST_SIDE)


def wait_route(bird: Bird, container: Container, *, present: bool) -> None:
    try:
        wait_until(lambda: (PREFIX in bird.routes()) == present, what=PREFIX, timeout=45)
    except AssertionError as exc:
        raise AssertionError(f"{exc}\ncontainer log:\n{container.logs()}") from None


def test_announce_then_docker_stop_withdraws_and_cleans_up(
    bird: Bird, web: Netns, container: Container
) -> None:
    with serving(web, "http", "0.0.0.0", PORT):
        wait_route(bird, container, present=True)
        route = bird.routes()[PREFIX]
        assert (route.next_hop, route.med) == (BACKEND, 100)
        assert lo_addresses(web) == [PREFIX]
        assert [r["gateway"] for r in routes_to(PREFIX)] == [BACKEND]

        (started,) = [e for e in container.events() if e["event"] == "started"]
        assert {"version", "exabgp", "revision", "build_date"} <= started.keys()
        healthcheck = 'test -n "$(find /run/anycast/heartbeat -mmin -1)"'
        assert docker("exec", container.name, "sh", "-c", healthcheck, check=False).returncode == 0

        docker("stop", "--time", "60", container.name, timeout=90)

    exit_code = docker("inspect", "--format", "{{.State.ExitCode}}", container.name).stdout
    assert exit_code.strip() == "0", container.logs()
    assert PREFIX not in bird.routes()
    assert lo_addresses(web) == []
    assert routes_to(PREFIX) == []
    applied = json.loads((container.state / "applied.json").read_text())
    assert (applied["vips"], applied["routes"]) == ([], [])
    events = [event["event"] for event in container.events()]
    assert events.index("withdraw") < events.index("stopped")
