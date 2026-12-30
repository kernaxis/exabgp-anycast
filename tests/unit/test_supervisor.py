"""Supervisor parts that run without ExaBGP: environment policy, kernel preflight, ExaBGP's exit
through SIGCHLD (no pidfd before Linux 5.3) and the watchdog."""

import contextlib
import errno
import logging
import os
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from anycast import supervisor
from anycast.config import load_config
from anycast.netns.discovery import TypeCheck
from anycast.supervisor import RunOptions, exabgp_environment

from .factory import base_config, write_config
from .fakes import FakeRunner


def test_environment_enforces_the_adr_0002_policy() -> None:
    environment = exabgp_environment("exabgp")
    assert environment["exabgp_api_ack"] == "true"
    assert environment["exabgp_api_respawn"] == "false"
    assert environment["exabgp_api_cli"] == "false"
    assert environment["exabgp_daemon_user"] == "exabgp"
    assert environment["exabgp_daemon_drop"] == "true"


def _supervisor(tmp_path: Path) -> supervisor._Supervisor:
    config = load_config(write_config(tmp_path, base_config()))
    watched = supervisor._Supervisor(config, RunOptions(), FakeRunner(lambda argv: ""))
    watched._generated = tmp_path  # where the loop touches its heartbeat
    return watched


def _stalled_watchdog(
    watched: supervisor._Supervisor,
    exabgp: subprocess.Popen[bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run the watchdog on a loop that never beats; returns once it would have exited."""
    exited = threading.Event()

    def fake_exit(code: int) -> None:
        exited.set()
        watched._done.set()  # the real os._exit never returns; end the loop instead

    monkeypatch.setattr(supervisor, "WATCHDOG_MARGIN", -100.0)  # any gap is too long
    monkeypatch.setattr(os, "_exit", fake_exit)
    watched._beat = time.monotonic() - 1
    thread = threading.Thread(target=watched._watchdog, args=(exabgp,), daemon=True)
    thread.start()
    assert exited.wait(timeout=5)


def test_watchdog_kills_exabgp_and_exits_when_the_loop_stalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    watched = _supervisor(tmp_path)
    with subprocess.Popen(["sleep", "60"]) as exabgp:
        _stalled_watchdog(watched, exabgp, monkeypatch)
        assert exabgp.wait(timeout=5) == -signal.SIGKILL


def test_watchdog_never_signals_a_reaped_exabgp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once reaped, ExaBGP's PID may already name another process."""
    watched = _supervisor(tmp_path)
    killed: list[tuple[int, int]] = []
    with subprocess.Popen(["true"]) as exabgp:
        exabgp.wait(timeout=5)
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))

    _stalled_watchdog(watched, exabgp, monkeypatch)

    assert killed == []


def test_watchdog_never_signals_while_exabgp_may_be_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loop holds the lock while it waits for ExaBGP: past the bound, nothing is signalled."""
    watched = _supervisor(tmp_path)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(supervisor, "REAP_LOCK_TIMEOUT", 0.1)
    with subprocess.Popen(["sleep", "60"]) as exabgp:
        with monkeypatch.context() as patched, watched._reap_lock:
            patched.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
            _stalled_watchdog(watched, exabgp, monkeypatch)
        exabgp.kill()

    assert killed == []


@pytest.fixture
def wake() -> Iterator[socket.socket]:
    """The signal plumbing of `run`: SIGCHLD reaches a wake-up socket."""
    wake_r, wake_w = socket.socketpair()
    wake_r.setblocking(False)
    wake_w.setblocking(False)
    previous_fd = signal.set_wakeup_fd(wake_w.fileno(), warn_on_full_buffer=False)
    previous = signal.signal(signal.SIGCHLD, lambda signum, frame: None)
    yield wake_r
    signal.signal(signal.SIGCHLD, previous)
    signal.set_wakeup_fd(previous_fd)
    wake_r.close()
    wake_w.close()


def _no_pidfd(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux < 5.3."""

    def enosys(pid: int, flags: int = 0) -> int:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))

    monkeypatch.setattr(os, "pidfd_open", enosys, raising=False)


def _loop_until_fatal(
    watched: supervisor._Supervisor, exabgp: subprocess.Popen[bytes], wake: socket.socket
) -> str:
    """Run the loop with no cycle due for an hour: only SIGCHLD can end it."""
    watched._cycle = lambda controller: 3600.0  # type: ignore[method-assign]
    bridge, peer = socket.socketpair()
    with bridge, peer, pytest.raises(supervisor.Fatal) as raised:
        watched._loop(None, exabgp, bridge, wake)  # type: ignore[arg-type]
    return str(raised.value)


def test_exabgp_exit_is_noticed_through_sigchld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wake: socket.socket
) -> None:
    _no_pidfd(monkeypatch)
    watched = _supervisor(tmp_path)
    with subprocess.Popen(["sh", "-c", "sleep 0.3; exit 3"]) as exabgp:
        started = time.monotonic()
        message = _loop_until_fatal(watched, exabgp, wake)

    assert message == "ExaBGP exited with code 3"
    assert time.monotonic() - started < 5


def test_exabgp_exit_before_the_loop_is_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wake: socket.socket
) -> None:
    """Its SIGCHLD was consumed before the loop ran: the loop still checks once."""
    _no_pidfd(monkeypatch)
    watched = _supervisor(tmp_path)
    with subprocess.Popen(["sh", "-c", "exit 4"]) as exabgp:
        time.sleep(0.3)
        with contextlib.suppress(BlockingIOError):
            while wake.recv(64):
                pass
        assert _loop_until_fatal(watched, exabgp, wake) == "ExaBGP exited with code 4"


def test_other_children_do_not_stop_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wake: socket.socket
) -> None:
    """Commands' children raise SIGCHLD too: ExaBGP alive, the loop goes on until asked to stop."""
    watched = _supervisor(tmp_path)
    cycles: list[float] = []

    def cycle(controller: object) -> float:
        cycles.append(time.monotonic())
        subprocess.run(["true"], check=True)  # a command's child: SIGCHLD
        if len(cycles) == 3:
            watched._stopping = True
        return 0.0

    watched._cycle = cycle  # type: ignore[method-assign]
    bridge, peer = socket.socketpair()
    with subprocess.Popen(["sleep", "60"]) as exabgp, bridge, peer:
        watched._loop(None, exabgp, bridge, wake)  # type: ignore[arg-type]
        assert exabgp.poll() is None
        exabgp.kill()
    assert len(cycles) == 3


def test_preflight_logs_the_namespace_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="anycast")
    monkeypatch.setattr(supervisor, "type_check", lambda: TypeCheck.SETNS)

    _supervisor(tmp_path)._preflight()

    (record,) = [r for r in caplog.records if getattr(r, "event", None) == "kernel"]
    assert record.levelno == logging.WARNING
    assert getattr(record, "namespace_check", None) == "setns"
    assert "NS_GET_NSTYPE unavailable" in record.getMessage()


def test_preflight_on_a_modern_kernel(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="anycast")

    _supervisor(tmp_path)._preflight()

    (record,) = [r for r in caplog.records if getattr(r, "event", None) == "kernel"]
    assert record.levelno == logging.INFO
    assert getattr(record, "namespace_check", None) == "NS_GET_NSTYPE"


def test_preflight_failure_stops_the_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused observation is not a missing feature: `run` does not start (exit code 3)."""

    def refused() -> TypeCheck:
        raise OSError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr(supervisor, "type_check", refused)

    with pytest.raises(supervisor.StartupError, match="Operation not permitted"):
        _supervisor(tmp_path)._preflight()


def test_watchdog_limit_follows_the_longest_bounded_step(tmp_path: Path) -> None:
    """Default timings: the longest step is waiting 10 s for ExaBGP to stop."""
    config = load_config(write_config(tmp_path, base_config()))
    assert supervisor.watchdog_limit(config) == 10.0 + 2 * 10.0

    data = base_config()
    data["services"]["web"]["healthcheck"].update(interval=30, cycle_timeout=20, probe_timeout=10)
    slow = load_config(write_config(tmp_path, data, "slow.yaml"))
    assert supervisor.watchdog_limit(slow) == 10.0 + 2 * 30.0


def test_every_command_is_a_beat(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, base_config()))
    runner = FakeRunner(lambda argv: "")
    watched = supervisor._Supervisor(config, RunOptions(), runner)
    watched._beat = 0.0

    watched._runner.run(["ip", "-j", "addr", "show"])

    assert watched._beat > 0.0
    assert runner.calls == [(("ip", "-j", "addr", "show"), ())]
