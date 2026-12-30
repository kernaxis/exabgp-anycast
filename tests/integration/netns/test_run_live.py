"""`anycast run` end to end: real namespaces, ExaBGP and a BIRD peer (T11-T16, T18).

The controller runs as PID 1 of its own PID namespace (`unshare --pid --kill-child`), as it does
under the image's init: killing it takes ExaBGP down with it, as a container stop would.
"""

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml

import anycast.bridge

from ..lab.bird import Bird
from ..lab.netns import Netns
from ..lab.site import Site
from ..lab.topology import LAB
from ..lab.wait import wait_until
from .test_probe_live import serving
from .test_reconcile_live import lo_addresses, routes_to

VIP, BACKEND, HOST_SIDE = "10.200.100.30", "10.200.59.10", "10.200.59.1/24"
PREFIX = f"{VIP}/32"
PORT = 8080
_MAIN = "import sys; from anycast.cli import main; sys.exit(main())"


@pytest.fixture
def bridge(site: Site) -> Path:
    """The bridge as the image installs it: a standalone script ExaBGP's user can run."""
    site.root.chmod(0o755)  # ExaBGP's user must reach the bridge and the socket below
    path = site.root / "anycast-bgp-bridge"
    source = Path(anycast.bridge.__file__).read_text()
    path.write_text(f"#!/usr/bin/python3\n{source}")
    path.chmod(0o755)
    return path


def write_config(
    site: Site,
    services: dict[str, tuple[str, str]],
    *,
    family: str = "ipv4",
    disabled: tuple[str, ...] = (),
) -> Path:
    (site.root / "state").mkdir(exist_ok=True)
    data: dict[str, Any] = {
        "version": 1,
        "site": "lab",
        "routing": {"mode": "managed"},
        "bgp": {
            "router_id": LAB.speaker_address,
            "local_address": LAB.speaker_address,
            "local_as": LAB.asn,
            "hold_time": LAB.hold_time,
            "neighbors": [
                {"address": LAB.peer_address, "peer_as": LAB.asn, "families": ["ipv4", "ipv6"]}
            ],
        },
        "defaults": {"vip_target": "container"},
        "runtime": {
            "namespace_dir": str(site.dir.path),
            "state_dir": str(site.root / "state"),
            "generated_dir": str(site.root / "run"),
            "drain_timeout": 1,
        },
        "services": {
            name: {
                "enabled": name not in disabled,
                "healthcheck": {
                    "scheme": "tcp",
                    "port": PORT,
                    "interval": 2,
                    "fast_interval": 0.5,
                    "cycle_timeout": 1.5,
                    "probe_timeout": 1,
                },
                family: {"vip": vip, "backend": backend, "next_hop": "backend"},
            }
            for name, (vip, backend) in services.items()
        },
    }
    path = site.root / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def children(pid: int) -> list[int]:
    try:
        text = Path(f"/proc/{pid}/task/{pid}/children").read_text()
    except FileNotFoundError:
        return []
    return [int(child) for child in text.split()]


def cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
    except FileNotFoundError:
        return ""


class Controller:
    """`anycast run` in its own PID namespace; its stderr (JSON logs) goes to a file."""

    def __init__(self, site: Site, config: Path, bridge: Path, name: str = "controller") -> None:
        self.log_path = site.root / f"{name}.log"
        with self.log_path.open("wb") as log:
            self.process = subprocess.Popen(
                [
                    "unshare",
                    "--pid",
                    "--kill-child",
                    sys.executable,
                    "-c",
                    _MAIN,
                    "run",
                    "--config",
                    str(config),
                    "--exabgp-user",
                    "nobody",
                    "--bridge",
                    str(bridge),
                ],
                env={**os.environ, "exabgp_tcp_port": str(LAB.bgp_port)},
                stdout=subprocess.DEVNULL,
                stderr=log,
            )

    @property
    def pid(self) -> int:
        (pid,) = wait_until(lambda: children(self.process.pid), what="controller", timeout=10)
        return pid

    def exabgp_pid(self) -> int:
        def find() -> int | None:
            found = [p for p in children(self.pid) if "exabgp server" in cmdline(p)]
            return found[0] if found else None

        return wait_until(find, what="ExaBGP process", timeout=10)

    def events(self) -> list[dict[str, Any]]:
        lines = self.log_path.read_text(errors="replace").splitlines()
        return [json.loads(line) for line in lines if line.startswith("{")]

    def wait(self, timeout: float = 30) -> int:
        try:
            return self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"controller still running; log:\n{self.log()}") from None

    def log(self) -> str:
        return self.log_path.read_text(errors="replace")[-4000:]

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.kill()  # --kill-child: the whole PID namespace goes
            self.process.wait(timeout=10)


@contextmanager
def controller(
    site: Site, config: Path, bridge: Path, name: str = "controller"
) -> Iterator[Controller]:
    running = Controller(site, config, bridge, name)
    try:
        yield running
    finally:
        running.stop()


def wait_route(bird: Bird, prefix: str, *, present: bool, running: Controller) -> None:
    try:
        wait_until(
            lambda: (prefix in bird.routes()) == present,
            what=f"{prefix} {'announced' if present else 'withdrawn'}",
            timeout=30,
        )
    except AssertionError as exc:
        raise AssertionError(f"{exc}\ncontroller log:\n{running.log()}") from None


@pytest.fixture
def web(site: Site) -> Netns:
    return site.namespace("web", f"{BACKEND}/24", host_cidr=HOST_SIDE)


@pytest.fixture
def server(web: Netns) -> Iterator[ExitStack]:
    """The service in `web`, on the backend and on the VIP; `close()` stops it."""
    with ExitStack() as stack:
        stack.enter_context(serving(web, "http", "0.0.0.0", PORT))
        yield stack


def test_announced_with_exact_attributes_then_withdrawn_on_failure(
    site: Site, bird: Bird, bridge: Path, web: Netns, server: ExitStack
) -> None:
    """T12/T13: announced once backend and VIP answer, with the backend as next hop and MED 100.
    The backend failing withdraws the route and removes the managed route, not the VIP (D4)."""
    config = write_config(site, {"web": (VIP, BACKEND)})
    with controller(site, config, bridge) as running:
        wait_route(bird, PREFIX, present=True, running=running)
        route = bird.routes()[PREFIX]
        assert (route.next_hop, route.med, route.local_pref) == (BACKEND, 100, 100)
        assert lo_addresses(web) == [PREFIX]
        assert [r["gateway"] for r in routes_to(PREFIX)] == [BACKEND]

        server.close()  # the service stops answering; the backend stays in place
        wait_route(bird, PREFIX, present=False, running=running)
        wait_until(lambda: routes_to(PREFIX) == [], what="managed route removed", timeout=10)
        assert lo_addresses(web) == [PREFIX]
        events = [event["event"] for event in running.events()]
        assert events.count("announce") == 1
        assert events.count("withdraw") == 1


def test_vip_only_failure_withdraws_and_removes_the_local_route(
    site: Site, bird: Bird, bridge: Path, web: Netns
) -> None:
    """The backend remains reachable, but a failed VIP must not keep the local route."""
    config = write_config(site, {"web": (VIP, BACKEND)})
    web.ip("addr", "add", PREFIX, "dev", "lo")
    with serving(web, "http", BACKEND, PORT), ExitStack() as vip_server:
        vip_server.enter_context(serving(web, "http", VIP, PORT))
        with controller(site, config, bridge) as running:
            wait_route(bird, PREFIX, present=True, running=running)
            assert [r["gateway"] for r in routes_to(PREFIX)] == [BACKEND]
            vip_server.close()
            wait_route(bird, PREFIX, present=False, running=running)
            wait_until(lambda: routes_to(PREFIX) == [], what="failed VIP route removed", timeout=10)
            assert lo_addresses(web) == [PREFIX]  # container VIP remains for recovery
            with serving(web, "http", VIP, PORT):
                wait_route(bird, PREFIX, present=True, running=running)
                assert [r["gateway"] for r in routes_to(PREFIX)] == [BACKEND]


def test_host_loopback_backend_announces_a_host_vip(site: Site, bird: Bird, bridge: Path) -> None:
    """A host service can use an actual loopback backend and a reachable BGP next hop."""
    config = write_config(site, {"web": (VIP, "127.0.0.1")})
    data = yaml.safe_load(config.read_text())
    data["defaults"]["vip_target"] = "host"
    data["services"]["web"]["ipv4"]["next_hop"] = "self"
    config.write_text(yaml.safe_dump(data))
    with serving(None, "http", "0.0.0.0", PORT), controller(site, config, bridge) as running:
        wait_route(bird, PREFIX, present=True, running=running)
        assert PREFIX in lo_addresses(None)
        assert routes_to(PREFIX) == []
        os.kill(running.pid, signal.SIGTERM)
        assert running.wait() == 0, running.log()
    assert PREFIX not in lo_addresses(None)


def test_sigterm_withdraws_drains_and_cleans_up(
    site: Site, bird: Bird, bridge: Path, web: Netns, server: ExitStack
) -> None:
    """T14: withdrawal first, then ExaBGP stops, then every owned object goes; exit 0."""
    config = write_config(site, {"web": (VIP, BACKEND)})
    with controller(site, config, bridge) as running:
        wait_route(bird, PREFIX, present=True, running=running)
        exabgp = running.exabgp_pid()

        os.kill(running.pid, signal.SIGTERM)

        assert running.wait() == 0, running.log()
    assert PREFIX not in bird.routes()
    assert not Path(f"/proc/{exabgp}").exists()
    assert lo_addresses(web) == []
    assert routes_to(PREFIX) == []
    applied = json.loads((site.root / "state" / "applied.json").read_text())
    assert (applied["vips"], applied["routes"]) == ([], [])
    events = [event["event"] for event in running.events()]
    assert events.index("withdraw") < events.index("stopped")


def test_sigkill_then_restart_reuses_the_dataplane(
    site: Site, bird: Bird, bridge: Path, web: Netns, server: ExitStack
) -> None:
    """T15: killed without cleanup, the peer still drops the route (the session closes); the next
    start recognizes its VIP and route by signature and announces again without duplicates."""
    config = write_config(site, {"web": (VIP, BACKEND)})
    with controller(site, config, bridge) as first:
        wait_route(bird, PREFIX, present=True, running=first)
        first.process.kill()
        first.process.wait(timeout=10)
        wait_route(bird, PREFIX, present=False, running=first)
    assert lo_addresses(web) == [PREFIX]  # left as it was

    with controller(site, config, bridge, "restarted") as second:
        wait_route(bird, PREFIX, present=True, running=second)
        assert lo_addresses(web) == [PREFIX]
        assert len(routes_to(PREFIX)) == 1
        assert not [e for e in second.events() if e["event"] == "dataplane"]


def test_service_disabled_after_restart_is_cleaned_and_never_announced(
    site: Site, bird: Bird, bridge: Path, web: Netns, server: ExitStack
) -> None:
    """T16: what a killed controller left behind for a now disabled service is removed."""
    config = write_config(site, {"web": (VIP, BACKEND)})
    with controller(site, config, bridge) as first:
        wait_route(bird, PREFIX, present=True, running=first)
        first.process.kill()
        first.process.wait(timeout=10)

    disabled = write_config(site, {"web": (VIP, BACKEND)}, disabled=("web",))
    with controller(site, disabled, bridge, "restarted") as second:
        wait_until(lambda: lo_addresses(web) == [], what="VIP removed", timeout=20)
        wait_until(lambda: routes_to(PREFIX) == [], what="route removed", timeout=10)
        time.sleep(2)
        assert PREFIX not in bird.routes()
        assert not [e for e in second.events() if e["event"] == "announce"]


@pytest.mark.parametrize("victim", ["exabgp", "bridge"])
def test_losing_exabgp_or_the_bridge_is_fatal(
    site: Site, bird: Bird, bridge: Path, web: Netns, server: ExitStack, victim: str
) -> None:
    """ExaBGP ignores the death of its helper (E16): the controller sees the end of the socket,
    stops ExaBGP, cleans up without draining, and exits non-zero."""
    config = write_config(site, {"web": (VIP, BACKEND)})
    with controller(site, config, bridge) as running:
        wait_route(bird, PREFIX, present=True, running=running)
        exabgp = running.exabgp_pid()
        target = exabgp if victim == "exabgp" else children(exabgp)[0]

        os.kill(target, signal.SIGKILL)

        assert running.wait() == 1, running.log()
        wait_route(bird, PREFIX, present=False, running=running)
    assert lo_addresses(web) == []
    assert routes_to(PREFIX) == []
    assert "fatal" in [event["event"] for event in running.events()]


def test_refuses_to_start_without_a_valid_bridge(site: Site, bird: Bird, web: Netns) -> None:
    """Native validation is mandatory: nothing is started or changed (exit 3)."""
    config = write_config(site, {"web": (VIP, BACKEND)})
    site.root.chmod(0o755)
    with controller(site, config, site.root / "missing-bridge") as running:
        assert running.wait() == 3, running.log()
    assert lo_addresses(web) == []
    assert "missing" in running.log()


@pytest.mark.usefixtures("server")
def test_second_instance_refuses_to_start(site: Site, bird: Bird, bridge: Path) -> None:
    config = write_config(site, {"web": (VIP, BACKEND)})
    with controller(site, config, bridge) as running:
        wait_route(bird, PREFIX, present=True, running=running)
        with controller(site, config, bridge, "second") as second:
            assert second.wait() == 3
            assert "another controller" in second.log()
        assert PREFIX in bird.routes()


@pytest.mark.usefixtures("ipv6")
def test_ipv6_is_independent_of_ipv4(site: Site, bird: Bird, bridge: Path) -> None:
    """T11: the IPv6 family failing withdraws its route only."""
    web = site.namespace("web", f"{BACKEND}/24", host_cidr=HOST_SIDE)
    web6 = site.namespace("web6", "fd00:200:59::10/64", host_cidr="fd00:200:59::1/64")
    config_path = write_config(site, {"web": (VIP, BACKEND)})
    data = yaml.safe_load(config_path.read_text())
    data["services"]["web6"] = {
        # A copy: a shared object would be dumped as a YAML anchor, which the loader refuses.
        "healthcheck": dict(data["services"]["web"]["healthcheck"]),
        "ipv6": {"vip": "fd00:200:100::30", "backend": "fd00:200:59::10", "next_hop": "backend"},
    }
    config_path.write_text(yaml.safe_dump(data))
    with (
        serving(web, "http", "0.0.0.0", PORT),
        serving(web6, "http", "::", PORT),
        controller(site, config_path, bridge) as running,
    ):
        wait_route(bird, PREFIX, present=True, running=running)
        wait_route(bird, "fd00:200:100::30/128", present=True, running=running)

        web6.ip("link", "set", "eth0", "down")

        wait_route(bird, "fd00:200:100::30/128", present=False, running=running)
        assert PREFIX in bird.routes()


def test_t18_many_namespaces_and_families_without_leaks(
    site: Site, bird: Bird, bridge: Path
) -> None:
    """T18: 8 families over 25+ namespaces converge, and descriptors and threads stay flat."""
    services: dict[str, tuple[str, str]] = {}
    servers = []
    for index in range(8):
        backend = f"10.200.{60 + index}.10"
        netns = site.namespace(f"s{index}", f"{backend}/24", host_cidr=f"10.200.{60 + index}.1/24")
        servers.append(serving(netns, "http", "0.0.0.0", PORT))
        services[f"svc{index}"] = (f"10.200.100.{40 + index}", backend)
    for index in range(18):
        site.namespace(f"idle{index}", f"10.200.{80 + index}.10/24")
    config = write_config(site, services)
    for server in servers:
        server.__enter__()
    try:
        with controller(site, config, bridge) as running:
            for vip, _ in services.values():
                wait_route(bird, f"{vip}/32", present=True, running=running)
            pid = running.pid
            before = (len(os.listdir(f"/proc/{pid}/fd")), len(os.listdir(f"/proc/{pid}/task")))
            time.sleep(10)  # several cycles at the 2 s interval
            after = (len(os.listdir(f"/proc/{pid}/fd")), len(os.listdir(f"/proc/{pid}/task")))
            assert after[0] <= before[0] + 2, (before, after)  # a cycle may be in flight
            assert after[1] <= before[1] + 2, (before, after)
    finally:
        for server in servers:
            server.__exit__(None, None, None)
