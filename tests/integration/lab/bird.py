"""BIRD 2 peer: renders its configuration, runs it in the foreground, parses ``birdc``."""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .topology import Topology

_CONFIG = """\
router id {peer};
protocol device {{}}
protocol bgp speaker {{
  local {peer} port {port} as {asn};
  neighbor {speaker} port {port} as {asn};
  passive on;
  hold time {hold_time};
  ipv4 {{ import all; export none; gateway recursive; igp table master4; }};
  ipv6 {{ import all; export none; gateway recursive; igp table master6; }};
}}
"""

PROTOCOL = "speaker"


@dataclass(frozen=True)
class ReceivedRoute:
    """BGP attributes of a route as BIRD stored it."""

    prefix: str
    next_hop: str
    med: int | None
    local_pref: int | None


@dataclass(frozen=True)
class SessionInfo:
    state: str
    last_error: str | None
    neighbor_capabilities: tuple[str, ...]


class Bird:
    def __init__(self, workdir: Path, topology: Topology) -> None:
        self._config = workdir / "bird.conf"
        self._control = workdir / "bird.ctl"
        self._topology = topology
        self._process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        topology = self._topology
        self._config.write_text(
            _CONFIG.format(
                peer=topology.peer_address,
                speaker=topology.speaker_address,
                port=topology.bgp_port,
                asn=topology.asn,
                hold_time=topology.hold_time,
            )
        )
        self._process = subprocess.Popen(
            ["bird", "-f", "-c", str(self._config), "-s", str(self._control)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def stop(self) -> None:
        if self._process is None:
            return
        self._process.terminate()
        self._process.wait(timeout=10)
        self._process = None

    def is_ready(self) -> bool:
        return self._control.exists() and self._birdc("show", "status").returncode == 0

    def routes(self) -> dict[str, ReceivedRoute]:
        return parse_routes(self._birdc_text("show", "route", "all"))

    def session(self) -> SessionInfo:
        return parse_session(self._birdc_text("show", "protocols", "all", PROTOCOL))

    def _birdc(self, *command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["birdc", "-s", str(self._control), *command],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )

    def _birdc_text(self, *command: str) -> str:
        result = self._birdc(*command)
        result.check_returncode()
        return result.stdout


_ROUTE_HEADER = re.compile(r"^(?P<prefix>\S+/\d+)\s")
_ATTRIBUTE = re.compile(r"^\s+BGP\.(?P<name>\w+):\s*(?P<value>.*)$")


def parse_routes(text: str) -> dict[str, ReceivedRoute]:
    """Parse ``birdc show route all`` into routes keyed by prefix."""
    routes: dict[str, ReceivedRoute] = {}
    prefix: str | None = None
    attributes: dict[str, str] = {}

    def flush() -> None:
        if prefix is not None:
            routes[prefix] = _route_from_attributes(prefix, attributes)

    for line in text.splitlines():
        if header := _ROUTE_HEADER.match(line):
            flush()
            prefix, attributes = header["prefix"], {}
        elif attribute := _ATTRIBUTE.match(line):
            attributes[attribute["name"]] = attribute["value"].strip()
    flush()
    return routes


def _route_from_attributes(prefix: str, attributes: dict[str, str]) -> ReceivedRoute:
    def optional_int(name: str) -> int | None:
        return int(attributes[name]) if name in attributes else None

    return ReceivedRoute(
        prefix=prefix,
        next_hop=attributes["next_hop"],
        med=optional_int("med"),
        local_pref=optional_int("local_pref"),
    )


def parse_session(text: str) -> SessionInfo:
    """Parse ``birdc show protocols all <bgp>`` into the fields the tests need."""
    state = re.search(r"BGP state:\s+(\S+)", text)
    last_error = re.search(r"Last error:\s+(.+)", text)
    return SessionInfo(
        state=state[1] if state else "unknown",
        last_error=last_error[1].strip() if last_error else None,
        neighbor_capabilities=_capability_block(text, "Neighbor capabilities"),
    )


def _capability_block(text: str, title: str) -> tuple[str, ...]:
    """Return the capability names listed under ``title`` (deeper-indented lines)."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == title:
            indent = len(line) - len(line.lstrip())
            block = []
            for entry in lines[index + 1 :]:
                if len(entry) - len(entry.lstrip()) <= indent:
                    break
                block.append(entry.strip())
            return tuple(block)
    return ()
