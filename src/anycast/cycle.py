"""One controller cycle: probe backends, converge the dataplane, probe VIPs, decide, announce.

Order matters (ADR-0006):
1. backends are probed from the host, after a check that the host reaches them directly;
2. plan the dataplane and withdraw affected advertisements before destructive changes;
   a temporary local path allows probing a recovering VIP before any announcement;
3. VIPs are probed only where they are installed, from inside that namespace (T20);
4. each family takes one step; announcements and withdrawals follow the change of `announced`;
5. converge on the final health state, removing speculative paths after failed probes and
   withdrawing any newly affected announcements before destructive changes.

All I/O goes through `Network` (probes and host routes), the `reconcile` callable and the BGP
channel, so the cycle is tested with fakes and a fake clock.
"""

import logging
import math
import time
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Executor, Future, wait
from dataclasses import dataclass
from typing import Protocol

from .bgp import CommandRejected, announce_command, withdraw_command
from .config import FamilyService, ResolvedConfig
from .config.checks import Healthcheck
from .config.types import IPAddress
from .dataplane import BeforeApply, FamilyKey, Outcome, Plan, Want, vip_installed
from .dataplane.plan import Action, AddRoute, AddVip, RemoveRoute, RemoveVip
from .lifecycle import BLOCKED, DOWN, FamilyState, Verdict, interval, steady_want, step, want
from .netns.inventory import BackendStatus, locate_backend
from .netns.iproute import Iproute, IprouteError
from .probe import Deadline, Endpoint, ProbeResult, probe
from .probe.paths import backend_path_problem, managed_vip_path_problem
from .system.commands import CommandError

log = logging.getLogger("anycast.cycle")

type Reconcile = Callable[[Mapping[FamilyKey, Want], BeforeApply], Outcome]


class Network(Protocol):
    """Read-only access to the network: probes and the host's routing decisions."""

    def probe(self, check: Healthcheck, endpoint: Endpoint, deadline: Deadline) -> ProbeResult: ...

    def backend_path_problem(self, backend: IPAddress) -> str | None: ...

    def vip_path_problem(self, vip: IPAddress, backend: IPAddress) -> str | None: ...

    def has_route(self, ip: IPAddress) -> bool: ...


class Bgp(Protocol):
    def send(self, command: str) -> list[str]: ...


class HostNetwork:
    """`Network` on the real host: probes from PR5, path checks through `ip route get`."""

    def __init__(self, iproute: Iproute) -> None:
        self._iproute = iproute

    def probe(self, check: Healthcheck, endpoint: Endpoint, deadline: Deadline) -> ProbeResult:
        return probe(check, endpoint, deadline)

    def backend_path_problem(self, backend: IPAddress) -> str | None:
        try:
            return backend_path_problem(self._iproute, backend)
        except (CommandError, IprouteError) as exc:
            return f"no usable route to backend {backend}: {exc}"

    def vip_path_problem(self, vip: IPAddress, backend: IPAddress) -> str | None:
        try:
            return managed_vip_path_problem(self._iproute, vip, backend)
        except (CommandError, IprouteError) as exc:
            return f"no usable route to VIP {vip}: {exc}"

    def has_route(self, ip: IPAddress) -> bool:
        try:
            return self._iproute.route_get(ip).type == "unicast"
        except (CommandError, IprouteError):
            return False


@dataclass(frozen=True)
class Result:
    verdict: Verdict
    reason: str


def _key(entry: FamilyService) -> FamilyKey:
    return (entry.service, entry.family)


class Controller:
    """Holds the state of every active family across cycles. Not thread-safe: only the
    controller loop calls it; probes run on `executor` and only return results.

    `progress` is called at each bounded step (a probe result, an acknowledgement), so that the
    watchdog judges the longest step, not the length of a whole cycle.
    """

    def __init__(
        self,
        config: ResolvedConfig,
        network: Network,
        bgp: Bgp,
        executor: Executor,
        progress: Callable[[], None] = lambda: None,
    ) -> None:
        self._config = config
        self._network = network
        self._bgp = bgp
        self._executor = executor
        self._progress = progress
        self._entries = list(config.active_families())
        self.states: dict[FamilyKey, FamilyState] = {_key(e): DOWN for e in self._entries}
        self._seen: dict[FamilyKey, tuple[str, str]] = {}  # last (state, reason) logged
        self._failed: set[str] = set()  # dataplane failures last logged

    def cycle(self, reconcile: Reconcile) -> float:
        """Run one cycle; returns the delay before the next one.

        Raises BridgeError (ExaBGP out of control) or CommandRejected on a withdrawal: the
        caller stops ExaBGP, which withdraws everything.
        """
        backends = self._probe_backends()
        backend_ok = {key: result.verdict is Verdict.OK for key, result in backends.items()}
        withdrawn: set[FamilyKey] = set()

        # Structural backend failures are already known, before planning or VIP probing.
        for entry in self._entries:
            key = _key(entry)
            if (
                self.states[key].announced
                and backends[key].verdict is Verdict.STRUCTURAL
                and self._advance(entry, backends[key])
            ):
                withdrawn.add(key)

        probe_wants = self._wants(backend_ok)
        outcome = reconcile(probe_wants, self._before_apply(probe_wants, withdrawn))
        self._log_dataplane(outcome)
        vips = self._probe_vips(backends, outcome, withdrawn)

        for entry in self._entries:
            key = _key(entry)
            # Structural withdrawal during planning is final for this cycle. A refreshed
            # placement cannot silently bypass a fresh recovery sequence.
            if key in withdrawn:
                continue
            result = self._judge(key, backends[key], vips.get(key), outcome)
            if self._advance(entry, result):
                withdrawn.add(key)

        final_wants = {_key(e): steady_want(e, self.states[_key(e)]) for e in self._entries}
        if withdrawn or final_wants != probe_wants:
            self._log_dataplane(reconcile(final_wants, self._before_apply(final_wants, withdrawn)))
        if withdrawn:
            self._report_fallbacks([e for e in self._entries if _key(e) in withdrawn])
        return self.next_interval()

    def fail_all(self, reason: str) -> None:
        """The cycle could not observe the dataplane: every family is a structural failure."""
        for entry in self._entries:
            self._advance(entry, Result(Verdict.STRUCTURAL, reason))

    def withdraw_all(self) -> bool:
        """Withdraw every announced family (graceful stop). Returns whether any was announced."""
        announced = [e for e in self._entries if self.states[_key(e)].announced]
        for entry in announced:
            self._send(self._withdraw(entry))
            self.states[_key(entry)] = DOWN
            self._log(entry, "withdraw", "down", "controller stopping")
        return bool(announced)

    def next_interval(self) -> float:
        """One cadence for all families: the shortest any of them asks for."""
        return min(
            (interval(e.healthcheck, self.states[_key(e)]) for e in self._entries), default=5.0
        )

    # --- Phases ----------------------------------------------------------------------------------

    def _probe_backends(self) -> dict[FamilyKey, Result]:
        results: dict[FamilyKey, Result] = {}
        pending: dict[FamilyKey, Future[ProbeResult]] = {}
        for entry in self._entries:
            problem = self._network.backend_path_problem(entry.backend)
            if problem is not None:
                results[_key(entry)] = Result(Verdict.STRUCTURAL, problem)
            else:
                pending[_key(entry)] = self._submit(entry, Endpoint(entry.backend))
        results.update(self._collect("backend", pending))
        return results

    def _before_apply(
        self, wants: Mapping[FamilyKey, Want], withdrawn: set[FamilyKey]
    ) -> BeforeApply:
        """Withdraw advertised families whose observed plan is structural or destructive.

        This runs inside reconciliation before any mutation. Replanning drops the temporary
        local path for each withdrawn family but preserves its desired container VIP.
        """

        def guard(plan: Plan) -> Mapping[FamilyKey, Want] | None:
            removals = {
                action.key
                for action in plan.actions
                if isinstance(action, (RemoveVip, RemoveRoute)) and action.key is not None
            }
            revised = dict(wants)
            changed = False
            for entry in self._entries:
                key = _key(entry)
                issues = plan.issues.get(key, [])
                if not self.states[key].announced or not (issues or key in removals):
                    continue
                reason = "; ".join(issue.reason for issue in issues) or "local path must be removed"
                if self._advance(entry, Result(Verdict.STRUCTURAL, reason)):
                    withdrawn.add(key)
                    revised[key] = steady_want(entry, self.states[key])
                    changed = True
            return revised if changed else None

        return guard

    def _probe_vips(
        self, backends: Mapping[FamilyKey, Result], outcome: Outcome, withdrawn: set[FamilyKey]
    ) -> dict[FamilyKey, Result]:
        """VIPs of families whose backend answered and whose dataplane is clean."""
        results: dict[FamilyKey, Result] = {}
        pending: dict[FamilyKey, Future[ProbeResult]] = {}
        for entry in self._entries:
            key = _key(entry)
            if (
                key in withdrawn
                or backends[key].verdict is not Verdict.OK
                or not outcome.healthy(key)
            ):
                continue
            container = entry.vip_target == "container"
            placement = locate_backend(outcome.inventory, entry.backend, container=container)
            if placement.status is not BackendStatus.FOUND:
                results[key] = Result(Verdict.STRUCTURAL, f"backend {placement.status}")
                continue
            location = placement.location
            if not vip_installed(outcome.inventory, entry.vip, location):
                results[key] = Result(Verdict.STRUCTURAL, f"VIP not installed in {location}")
                continue
            if entry.routing_mode == "managed" and container:
                problem = self._network.vip_path_problem(entry.vip, entry.backend)
                if problem is not None:
                    results[key] = Result(Verdict.STRUCTURAL, problem)
                    continue
            pending[key] = self._submit(entry, Endpoint(entry.vip, location.namespace))
        results.update(self._collect("VIP", pending))
        return results

    def _submit(self, entry: FamilyService, endpoint: Endpoint) -> Future[ProbeResult]:
        """The deadline starts when a worker runs the probe, not when it is queued: with more
        families than workers, a slow family must not eat the budget of the next one."""
        check, network = entry.healthcheck, self._network

        def run() -> ProbeResult:
            return network.probe(check, endpoint, Deadline(check.cycle_timeout))

        return self._executor.submit(run)

    def _collect(
        self, what: str, pending: Mapping[FamilyKey, Future[ProbeResult]]
    ) -> dict[FamilyKey, Result]:
        """Wait for the probes, in as many rounds as the pool needs. Each probe is bounded by its
        own deadline, so this wait is too; the margin only guards against a probe that does not
        honor it: it then counts as failed."""
        rounds = math.ceil(len(pending) / self._config.runtime.probe_concurrency)
        longest = max((e.healthcheck.cycle_timeout for e in self._entries), default=0.0)
        end = time.monotonic() + rounds * longest + 1.0
        waiting = set(pending.values())
        while waiting and (left := end - time.monotonic()) > 0:
            done, waiting = wait(waiting, timeout=left, return_when=FIRST_COMPLETED)
            if done:
                self._progress()
        results: dict[FamilyKey, Result] = {}
        for key, future in pending.items():
            if not future.done():
                results[key] = Result(Verdict.FAILED, f"{what} probe did not finish in time")
                continue
            probed = future.result()
            verdict = Verdict.OK if probed.ok else Verdict.FAILED
            results[key] = Result(verdict, f"{what} {probed.detail}")
        return results

    def _judge(
        self, key: FamilyKey, backend: Result, vip: Result | None, outcome: Outcome
    ) -> Result:
        """Structural problems of the dataplane come first: they withdraw without waiting."""
        if not outcome.healthy(key):
            reasons = "; ".join(issue.reason for issue in outcome.issues[key])
            return Result(Verdict.STRUCTURAL, reasons)
        if backend.verdict is not Verdict.OK or vip is None:
            return backend
        return vip

    def _advance(self, entry: FamilyService, result: Result) -> bool:
        """Step one family and send what its change requires. Returns True on a withdrawal."""
        key = _key(entry)
        before = self.states[key]
        after = step(before, result.verdict, entry.healthcheck)
        if after.announced and not before.announced:
            try:
                self._send(self._announce(entry))
            except CommandRejected as exc:
                # Not announced, and retrying the same command would fail the same way.
                self.states[key] = BLOCKED
                self._log(entry, "announce_rejected", BLOCKED.name, str(exc), logging.ERROR)
                return False
            self._log(entry, "announce", after.name, result.reason)
        elif before.announced and not after.announced:
            self._send(self._withdraw(entry))
            self._log(entry, "withdraw", after.name, result.reason)
        self.states[key] = after
        if self._seen.get(key) != (after.name, result.reason):
            self._seen[key] = (after.name, result.reason)
            level = logging.INFO if result.verdict is Verdict.OK else logging.WARNING
            self._log(entry, "check", after.name, result.reason, level)
        return before.announced and not after.announced

    def _report_fallbacks(self, withdrawn: list[FamilyService]) -> None:
        for entry in withdrawn:
            managed = entry.routing_mode == "managed" and entry.vip_target == "container"
            if managed and not self._network.has_route(entry.vip):
                self._log(entry, "no_fallback_route", "down", "no local route left to the VIP")

    def _wants(self, backend_ok: Mapping[FamilyKey, bool]) -> dict[FamilyKey, Want]:
        return {
            _key(e): want(e, self.states[_key(e)], backend_ok.get(_key(e), False))
            for e in self._entries
        }

    def _send(self, command: str) -> None:
        try:
            self._bgp.send(command)
        finally:
            self._progress()

    def _announce(self, entry: FamilyService) -> str:
        return announce_command(self._config.bgp.neighbor.address, entry)

    def _withdraw(self, entry: FamilyService) -> str:
        return withdraw_command(self._config.bgp.neighbor.address, entry)

    # --- Logs ------------------------------------------------------------------------------------

    def _log(
        self,
        entry: FamilyService,
        event: str,
        state: str,
        reason: str,
        level: int = logging.INFO,
    ) -> None:
        extra = {
            "service": entry.service,
            "family": entry.family,
            "event": event,
            "state": state,
            "reason": reason,
        }
        log.log(level, "%s/%s %s: %s", entry.service, entry.family, event, reason, extra=extra)

    def _log_dataplane(self, outcome: Outcome) -> None:
        for action in outcome.done:
            log.info("dataplane: %s", describe(action), extra={"event": "dataplane"})
        failed = {f"{describe(action)}: {error}" for action, error in outcome.failed}
        for failure in sorted(failed - self._failed):  # once per distinct failure, no spam
            log.warning("dataplane failed: %s", failure, extra={"event": "dataplane_failed"})
        self._failed = failed


def describe(action: Action) -> str:
    match action:
        case AddVip():
            return f"add VIP {action.vip} in {action.location}"
        case RemoveVip():
            return f"remove VIP {action.address.ip} from {action.location}"
        case AddRoute():
            return f"add route {action.prefix} via {action.gateway}"
        case RemoveRoute():
            return f"remove route {action.route.destination}"
