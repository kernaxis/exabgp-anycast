"""Process topology proofs for ADR-0002 (option B): privileges, helper loss, SIGTERM.

Some tests pin upstream ExaBGP 5.0.15 behaviour the controller is designed around.
If one of them starts failing after an upgrade, revisit ADR-0002 before adapting it.
"""

import os
import pwd
import signal
import time
from pathlib import Path

from ..conftest import BgpLab
from ..lab.exabgp import process_uid
from ..lab.topology import LAB

EXABGP_USER = "nobody"
HELPER_LOSS_OBSERVATION = 5.0  # seconds: several ExaBGP reactor loops, below hold time


def bridge_pid(exabgp_pid: int) -> int:
    """The single helper process ExaBGP forked for the bridge."""
    children = Path(f"/proc/{exabgp_pid}/task/{exabgp_pid}/children").read_text().split()
    assert len(children) == 1, f"expected one helper, found {children}"
    return int(children[0])


def announce_vip4(lab: BgpLab) -> None:
    command = f"neighbor {LAB.peer_address} announce route {LAB.vip4} next-hop {LAB.backend4}"
    assert lab.api.send(command) == "done"
    lab.wait_route(LAB.vip4)


def test_exabgp_and_bridge_run_unprivileged(bgp_lab: BgpLab) -> None:
    """ExaBGP establishes an outbound session after dropping to its dedicated user,
    and the bridge reaches the group-restricted socket (checked with SO_PEERCRED)."""
    expected_uid = pwd.getpwnam(EXABGP_USER).pw_uid

    assert process_uid(bgp_lab.exabgp.pid) == expected_uid
    assert bgp_lab.api.peer_credentials().uid == expected_uid


def test_exabgp_silently_ignores_helper_loss_when_respawn_is_disabled(bgp_lab: BgpLab) -> None:
    """E16: with api.respawn=false a dead helper is dropped without being marked broken,
    so api.terminate never fires: ExaBGP keeps the session *and* the announced routes.

    This is why the controller, as parent and socket owner, must treat bridge EOF as
    fatal and stop ExaBGP itself (ADR-0002, option B).
    """
    announce_vip4(bgp_lab)

    os.kill(bridge_pid(bgp_lab.exabgp.pid), signal.SIGKILL)
    time.sleep(HELPER_LOSS_OBSERVATION)

    assert bgp_lab.exabgp.exit_code() is None
    assert bgp_lab.bird.session().state == "Established"
    assert LAB.vip4 in bgp_lab.bird.routes()


def test_controller_sees_bridge_loss_as_eof(bgp_lab: BgpLab) -> None:
    """The detection signal option B relies on: the socket reports the loss passively,
    without the controller having to send anything."""
    assert not bgp_lab.api.wait_disconnected(timeout=0.5)

    os.kill(bridge_pid(bgp_lab.exabgp.pid), signal.SIGKILL)

    assert bgp_lab.api.wait_disconnected(timeout=2)


def test_sigterm_withdraws_everything_and_exits_zero(bgp_lab: BgpLab) -> None:
    """E17: SIGTERM ends ExaBGP quickly with code 0. It closes TCP *without* a Cease
    NOTIFICATION; without graceful restart the peer still drops the routes at once."""
    announce_vip4(bgp_lab)

    bgp_lab.exabgp.signal(signal.SIGTERM)

    assert bgp_lab.exabgp.wait(timeout=5) == 0
    bgp_lab.wait_route(LAB.vip4, present=False)
    assert bgp_lab.bird.session().last_error == "Socket: Connection closed"
