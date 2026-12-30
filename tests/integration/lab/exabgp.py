"""ExaBGP speaker: renders the configuration and environment the controller will use."""

import os
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .topology import Topology

# Policy from ADR-0002; individual tests override one field at a time.
_CONFIG = """\
process controller {{
  run /usr/bin/python3 {bridge} {socket};
  encoder text;
}}
neighbor {peer} {{
  router-id {speaker};
  local-address {speaker};
  local-as {asn};
  peer-as {asn};
  hold-time {hold_time};
  adj-rib-out true;
  family {{ ipv4 unicast; ipv6 unicast; }}
  api {{ processes [ controller ]; }}
}}
"""


@dataclass(frozen=True)
class ExabgpPolicy:
    user: str = "nobody"
    respawn: bool = False
    terminate: bool = True
    ack: bool = True

    def environment(self, port: int) -> dict[str, str]:
        def flag(value: bool) -> str:
            return "true" if value else "false"

        return {
            "exabgp_tcp_port": str(port),
            "exabgp_api_cli": "false",
            "exabgp_api_ack": flag(self.ack),
            "exabgp_api_respawn": flag(self.respawn),
            "exabgp_api_terminate": flag(self.terminate),
            "exabgp_daemon_user": self.user,
            "exabgp_daemon_drop": "true",
            "exabgp_log_destination": "stderr",
        }


class Exabgp:
    def __init__(
        self,
        workdir: Path,
        topology: Topology,
        *,
        bridge: Path,
        socket_path: Path,
        policy: ExabgpPolicy,
    ) -> None:
        self._config = workdir / "exabgp.conf"
        self._log = workdir / "exabgp.log"
        self._topology = topology
        self._bridge = bridge
        self._socket_path = socket_path
        self._policy = policy
        self._process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        topology = self._topology
        self._config.write_text(
            _CONFIG.format(
                bridge=self._bridge,
                socket=self._socket_path,
                peer=topology.peer_address,
                speaker=topology.speaker_address,
                asn=topology.asn,
                hold_time=topology.hold_time,
            )
        )
        with self._log.open("wb") as log:
            self._process = subprocess.Popen(
                [sys.executable, "-m", "exabgp", "server", str(self._config)],
                env={**os.environ, **self._policy.environment(topology.bgp_port)},
                stdout=log,
                stderr=subprocess.STDOUT,
            )

    @property
    def pid(self) -> int:
        return self._require_process().pid

    def signal(self, signum: signal.Signals) -> None:
        self._require_process().send_signal(signum)

    def exit_code(self) -> int | None:
        return self._require_process().poll()

    def wait(self, timeout: float) -> int:
        return self._require_process().wait(timeout=timeout)

    def stop(self) -> None:
        if self._process is None or self._process.poll() is not None:
            return
        self._process.terminate()
        try:
            self._process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait(timeout=5)

    def log(self) -> str:
        return self._log.read_text(errors="replace")

    def _require_process(self) -> subprocess.Popen[bytes]:
        if self._process is None:
            raise RuntimeError("ExaBGP is not started")
        return self._process


def process_uid(pid: int) -> int:
    """Real uid of a process, read from /proc (ExaBGP drops privileges after start)."""
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("Uid:"):
            return int(line.split()[1])
    raise LookupError(f"no Uid line for pid {pid}")
