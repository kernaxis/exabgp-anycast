"""`anycast run`: render, start ExaBGP, run the cycles, stop in order (ADR-0002, ADR-0009).

One thread drives everything: it waits on a selector for a signal, data or EOF on the bridge, or
the next cycle. ExaBGP's exit arrives as SIGCHLD on the signal wake-up socket and is confirmed with
a non-blocking wait, on every kernel (pidfd needs Linux 5.3). Every blocking call it makes is
bounded (command and probe timeouts, acknowledgement timeout). A watchdog thread covers what
bounds cannot: if the loop stops beating, it kills ExaBGP, so the peer drops our routes, and
exits. It never touches the dataplane; the next start reconciles it by signature (ADR-0003).

Stop (SIGTERM, SIGINT): withdraw what is announced, drain, stop ExaBGP, remove what we own.
Failure (ExaBGP or bridge gone, refused withdrawal, unexpected error): same without the drain,
and a non-zero exit so that the runtime restarts the controller.
"""

import contextlib
import logging
import os
import pwd
import selectors
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import FrameType

from .bgp import ACK_TIMEOUT, BgpChannel, BridgeError, CommandRejected
from .buildinfo import build_info
from .config import ResolvedConfig
from .cycle import Controller, HostNetwork, describe
from .dataplane import (
    AppliedStore,
    BeforeApply,
    FamilyKey,
    Outcome,
    StateError,
    Want,
    instance_lock,
    reconcile,
    run_cycle,
)
from .exitcodes import ExitCode
from .netns.discovery import TypeCheck, discover, still_named, type_check
from .netns.iproute import Iproute, IprouteError
from .render import DEFAULT_BRIDGE_PATH, RenderError, native_validator, render_to
from .render.output import EXABGP_CONF
from .system.commands import (
    DEFAULT_TIMEOUT_SECONDS,
    CommandError,
    CommandResult,
    CommandRunner,
    SubprocessRunner,
)

log = logging.getLogger("anycast.supervisor")

EXABGP_USER = "exabgp"  # created by the image (PR7)
ACCEPT_TIMEOUT = 30.0  # seconds for ExaBGP to start its helper and the bridge to connect
EXABGP_STOP_TIMEOUT = 10.0
WATCHDOG_MARGIN = 10.0  # on top of twice the longest bounded step
REAP_LOCK_TIMEOUT = 2 * EXABGP_STOP_TIMEOUT + 1.0  # the longest the loop holds the reap lock
HEARTBEAT_FILE = "heartbeat"


class StartupError(Exception):
    """`run` cannot start: nothing was announced and the dataplane was not touched."""


class Fatal(Exception):
    """ExaBGP can no longer be trusted to follow the controller."""


@dataclass(frozen=True)
class RunOptions:
    exabgp_user: str = EXABGP_USER
    bridge_path: str = DEFAULT_BRIDGE_PATH


def exabgp_environment(user: str) -> dict[str, str]:
    """ADR-0002 policy, passed as variables: no environment file is rendered (ADR-0008)."""
    return {
        "exabgp_api_ack": "true",
        "exabgp_api_cli": "false",
        "exabgp_api_respawn": "false",
        "exabgp_api_terminate": "true",
        "exabgp_daemon_daemonize": "false",
        "exabgp_daemon_drop": "true",
        "exabgp_daemon_user": user,
        "exabgp_log_destination": "stderr",
    }


def watchdog_limit(config: ResolvedConfig) -> float:
    """The loop beats at every bounded step: a command, a probe result, an acknowledgement, the
    wait for the next cycle, each wait for ExaBGP to stop. A gap of twice the longest of them,
    plus a margin, is a stall, however much work a cycle has to do."""
    checks = [entry.healthcheck for entry in config.active_families()]
    longest_step = max(
        DEFAULT_TIMEOUT_SECONDS,
        ACK_TIMEOUT,
        EXABGP_STOP_TIMEOUT,
        *(check.interval for check in checks),
        *(check.cycle_timeout for check in checks),
    )
    return WATCHDOG_MARGIN + 2 * longest_step


class _BeatingRunner:
    """Every command is a bounded step: report progress around it."""

    def __init__(self, runner: CommandRunner, beat: Callable[[], None]) -> None:
        self._runner = runner
        self._beat = beat

    def run(
        self,
        argv: Sequence[str],
        *,
        pass_fds: Sequence[int] = (),
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> CommandResult:
        self._beat()
        try:
            return self._runner.run(argv, pass_fds=pass_fds, timeout=timeout)
        finally:
            self._beat()


def run(config: ResolvedConfig, options: RunOptions) -> ExitCode:
    try:
        with instance_lock(Path(config.runtime.state_dir)):
            return _Supervisor(config, options, SubprocessRunner()).run()
    except (StartupError, StateError) as exc:
        log.error("cannot start: %s", exc, extra={"event": "startup_failed"})
        return ExitCode.ENVIRONMENT


class _Supervisor:
    def __init__(self, config: ResolvedConfig, options: RunOptions, runner: CommandRunner):
        self._config = config
        self._options = options
        self._runner = _BeatingRunner(runner, self._progress)
        self._store = AppliedStore(Path(config.runtime.state_dir))
        self._generated = Path(config.runtime.generated_dir)
        self._stopping = False
        self._beat = time.monotonic()
        self._done = threading.Event()
        # Held to reap ExaBGP and to signal it: once reaped, its PID may name another process.
        self._reap_lock = threading.Lock()

    def run(self) -> ExitCode:
        self._preflight()
        user = self._user()
        self._render()
        wake_r, wake_w = socket.socketpair()
        wake_r.setblocking(False)
        wake_w.setblocking(False)
        signal.set_wakeup_fd(wake_w.fileno(), warn_on_full_buffer=False)
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, self._on_signal)
        # Before the spawn, so an early exit still wakes the loop. Commands' children wake it too;
        # the loop then finds ExaBGP alive. Never SIG_IGN: it would reap children behind Popen.
        signal.signal(signal.SIGCHLD, self._on_child)
        with self._listen(user) as listener:
            exabgp = self._spawn(user)
            try:
                channel = BgpChannel(self._accept(listener, user))
            except StartupError:
                self._stop_exabgp(exabgp)
                raise
            return self._serve(exabgp, channel, wake_r)

    def _serve(
        self, exabgp: subprocess.Popen[bytes], channel: BgpChannel, wake: socket.socket
    ) -> ExitCode:
        network = HostNetwork(Iproute(self._runner))
        workers = self._config.runtime.probe_concurrency
        with ThreadPoolExecutor(workers, thread_name_prefix="probe") as executor:
            controller = Controller(self._config, network, channel, executor, self._progress)
            threading.Thread(
                target=self._watchdog, args=(exabgp,), name="watchdog", daemon=True
            ).start()
            log.info("started", extra={"event": "started", **build_info().log_fields()})
            graceful = False
            try:
                self._loop(controller, exabgp, channel, wake)
                graceful = True
            except Exception as exc:  # fail closed on anything, bugs included
                log.critical(
                    "stopping on failure: %s", exc, extra={"event": "fatal"}, exc_info=True
                )
            clean = self._shutdown(controller, exabgp, graceful=graceful)
            channel.close()
        self._done.set()
        log.info("stopped", extra={"event": "stopped", "reason": "clean" if clean else "unclean"})
        return ExitCode.OK if graceful and clean else ExitCode.ANOMALY

    # --- Start-up --------------------------------------------------------------------------------

    def _preflight(self) -> None:
        """Kernel features, detected before anything is started or changed."""
        try:
            check = type_check()
        except OSError as exc:
            raise StartupError(f"cannot tell how to identify network namespaces: {exc}") from None
        # One line says which compatibility path this kernel needs; a fallback is worth a warning.
        fallback = check is TypeCheck.SETNS
        log.log(
            logging.WARNING if fallback else logging.INFO,
            "kernel %s: namespaces identified by %s%s; ExaBGP supervised by SIGCHLD",
            os.uname().release,
            check,
            " (NS_GET_NSTYPE unavailable, Linux < 4.11)" if fallback else "",
            extra={"event": "kernel", "namespace_check": str(check)},
        )

    def _user(self) -> pwd.struct_passwd:
        try:
            return pwd.getpwnam(self._options.exabgp_user)
        except KeyError:
            raise StartupError(f"user {self._options.exabgp_user} does not exist") from None

    def _render(self) -> None:
        """Native validation is mandatory: nothing runs on a file ExaBGP would refuse."""
        try:
            render_to(
                self._config,
                self._generated,
                bridge_path=self._options.bridge_path,
                validate=native_validator(self._options.bridge_path),
            )
        except RenderError as exc:
            raise StartupError(str(exc)) from None

    def _listen(self, user: pwd.struct_passwd) -> socket.socket:
        """The bridge socket: reachable by ExaBGP's group only (ADR-0002)."""
        path = Path(self._config.runtime.bgp_socket)
        try:
            # The bridge must traverse the generated directory; listing it stays private.
            self._generated.chmod(0o711)
            if path.parent.is_symlink():
                raise StartupError(f"{path.parent} is a symbolic link")
            path.parent.mkdir(mode=0o750, exist_ok=True)
            os.chown(path.parent, os.getuid(), user.pw_gid)
            path.parent.chmod(0o750)
            path.unlink(missing_ok=True)  # left by a previous run
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(path))
            os.chown(path, os.getuid(), user.pw_gid)
            path.chmod(0o660)
            listener.listen(1)
        except OSError as exc:
            raise StartupError(f"cannot listen on {path}: {exc}") from None
        return listener

    def _spawn(self, user: pwd.struct_passwd) -> subprocess.Popen[bytes]:
        """ExaBGP in its own session, so a terminal's Ctrl-C reaches only the controller, which
        withdraws before stopping it. Its logs go to our stderr."""
        command = [sys.executable, "-m", "exabgp", "server", str(self._generated / EXABGP_CONF)]
        return subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            command,
            env={**os.environ, **exabgp_environment(user.pw_name)},
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )

    def _accept(self, listener: socket.socket, user: pwd.struct_passwd) -> socket.socket:
        listener.settimeout(ACCEPT_TIMEOUT)
        try:
            connection, _ = listener.accept()
        except TimeoutError:
            raise StartupError("the bridge did not connect in time; see ExaBGP's log") from None
        credentials = connection.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
        _, uid, _ = struct.unpack("3i", credentials)
        if uid != user.pw_uid:
            connection.close()
            raise StartupError(f"bridge connected as uid {uid}, expected {user.pw_uid}")
        return connection

    # --- Loop ------------------------------------------------------------------------------------

    def _on_signal(self, signum: int, frame: FrameType | None) -> None:
        self._stopping = True

    def _on_child(self, signum: int, frame: FrameType | None) -> None:
        """Only there so that SIGCHLD reaches the wake-up socket; the loop checks ExaBGP."""

    def _loop(
        self,
        controller: Controller,
        exabgp: subprocess.Popen[bytes],
        channel: BgpChannel,
        wake: socket.socket,
    ) -> None:
        """Returns on a stop signal; raises on failure."""
        with selectors.DefaultSelector() as selector:
            selector.register(wake, selectors.EVENT_READ, "signal")
            selector.register(channel, selectors.EVENT_READ, "bridge")
            next_cycle = time.monotonic()
            while not self._stopping:
                self._progress()
                timeout = max(next_cycle - time.monotonic(), 0.0)
                for key, _ in selector.select(timeout):
                    self._handle(key.data, channel, wake)
                # Every wake-up, SIGCHLD included, and every cycle: a SIGCHLD that arrived
                # before the loop started, or during a cycle, is not lost.
                if (code := self._exabgp_exit_code(exabgp)) is not None:
                    raise Fatal(f"ExaBGP exited with code {code}")
                if not self._stopping and time.monotonic() >= next_cycle:
                    next_cycle = time.monotonic() + self._cycle(controller)
                    (self._generated / HEARTBEAT_FILE).touch()
        log.info("stop requested", extra={"event": "stopping"})

    def _handle(self, source: str, channel: BgpChannel, wake: socket.socket) -> None:
        if source == "signal":
            with contextlib.suppress(BlockingIOError):  # empty: every wake-up byte read
                while wake.recv(64):
                    pass
        else:  # bridge readable between commands: only its end is expected
            for line in channel.pending():
                log.warning("unexpected output from ExaBGP: %s", line, extra={"event": "api"})

    def _cycle(self, controller: Controller) -> float:
        config = self._config
        namespace_dir = Path(config.runtime.namespace_dir)
        try:
            with discover(namespace_dir) as discovery:

                def converge(wants: Mapping[FamilyKey, Want], before_apply: BeforeApply) -> Outcome:
                    return reconcile(
                        config,
                        wants,
                        self._runner,
                        self._store,
                        discovery,
                        lambda namespace: still_named(namespace_dir, namespace),
                        before_apply=before_apply,
                    )

                return controller.cycle(converge)
        except (StateError, CommandError, IprouteError, OSError) as exc:
            # Nothing can be judged this cycle: withdraw everything, keep running, retry.
            controller.fail_all(f"cannot observe the dataplane: {exc}")
            return controller.next_interval()

    # --- Stop ------------------------------------------------------------------------------------

    def _shutdown(
        self, controller: Controller, exabgp: subprocess.Popen[bytes], *, graceful: bool
    ) -> bool:
        """Withdraw and drain (graceful only), stop ExaBGP, then remove what we own."""
        if graceful and self._exabgp_exit_code(exabgp) is None:
            try:
                if controller.withdraw_all():
                    self._sleep(self._config.runtime.drain_timeout)
            except (BridgeError, CommandRejected) as exc:
                log.error("withdrawal failed: %s", exc, extra={"event": "withdraw_failed"})
        self._stop_exabgp(exabgp)
        return self._cleanup()

    def _cleanup(self) -> bool:
        """Converge on nothing wanted: every owned VIP and route goes (D4 included, at stop)."""
        try:
            outcome = run_cycle(self._config, {}, self._runner, self._store)
            remaining = self._store.load()
        except (StateError, CommandError, IprouteError, OSError) as exc:
            log.error("cleanup failed: %s", exc, extra={"event": "cleanup_failed"})
            return False
        for action, error in outcome.failed:
            log.error("cleanup: %s: %s", describe(action), error, extra={"event": "cleanup_failed"})
        if remaining.vips or remaining.routes:
            left = sorted(map(str, remaining.vips | remaining.routes))
            log.error("cleanup incomplete: %s", ", ".join(left), extra={"event": "cleanup_failed"})
            return False
        return True

    def _stop_exabgp(self, exabgp: subprocess.Popen[bytes]) -> None:
        """SIGTERM closes the session at once (E17); SIGKILL if it does not exit in time."""
        with self._reap_lock:
            if exabgp.poll() is not None:
                return
            self._progress()
            exabgp.terminate()
            try:
                exabgp.wait(timeout=EXABGP_STOP_TIMEOUT)
            except subprocess.TimeoutExpired:
                self._progress()
                exabgp.kill()
                exabgp.wait(timeout=EXABGP_STOP_TIMEOUT)
            self._progress()

    def _exabgp_exit_code(self, exabgp: subprocess.Popen[bytes]) -> int | None:
        """Non-blocking; reaps ExaBGP once it has exited."""
        with self._reap_lock:
            return exabgp.poll()

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            self._progress()
            time.sleep(min(left, 1.0))

    # --- Watchdog --------------------------------------------------------------------------------

    def _progress(self) -> None:
        self._beat = time.monotonic()

    def _watchdog(self, exabgp: subprocess.Popen[bytes]) -> None:
        """If the loop stops beating, nothing guarantees the announcements are still true: stop
        ExaBGP, so the peer drops them, and exit without touching the dataplane."""
        limit = watchdog_limit(self._config)
        while not self._done.wait(1.0):
            if time.monotonic() - self._beat > limit:
                log.critical(
                    "controller loop stalled for more than %.0fs: stopping ExaBGP",
                    limit,
                    extra={"event": "watchdog"},
                )
                try:
                    self._kill_exabgp(exabgp)
                finally:
                    os._exit(ExitCode.ANOMALY)

    def _kill_exabgp(self, exabgp: subprocess.Popen[bytes]) -> None:
        """SIGKILL ExaBGP only while it is not reaped: under the lock, `poll() is None` means its
        PID is still its own (alive or a zombie), never a reused one."""
        if not self._reap_lock.acquire(timeout=REAP_LOCK_TIMEOUT):
            log.critical("ExaBGP's state is unknown: not signalled", extra={"event": "watchdog"})
            return
        try:
            if exabgp.poll() is None:
                os.kill(exabgp.pid, signal.SIGKILL)
        finally:
            self._reap_lock.release()
