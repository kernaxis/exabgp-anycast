"""One reconciliation cycle: observe, plan, record, apply, record what remains (ADR-0003).

Idempotent and stateless apart from `applied.json`: a cycle interrupted at any point (crash,
SIGKILL, failed command) leaves objects that the next cycle recognizes by their signature.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from ..config import ResolvedConfig
from ..config.types import FAMILIES
from ..netns.discovery import Discovery, NetnsId, PinnedNamespace, discover, still_named
from ..netns.inventory import Inventory, take_inventory
from ..netns.iproute import Iproute, IprouteError, Route
from ..system.commands import CommandError, CommandRunner
from .mutate import MutationError, Mutator
from .ownership import Owned
from .plan import (
    Action,
    AddRoute,
    AddVip,
    FamilyKey,
    Issue,
    Plan,
    Problem,
    RemoveRoute,
    RemoveVip,
    Want,
    make_plan,
)
from .state import AppliedStore

type BeforeApply = Callable[[Plan], Mapping[FamilyKey, Want] | None]


@dataclass
class Outcome:
    """What a cycle found and did. A family with any issue is not safe to announce.

    `inventory` is the observation made after the changes: the lifecycle probes VIPs where it
    shows them, while the namespaces are still pinned.
    """

    issues: dict[FamilyKey, list[Issue]]
    inventory: Inventory
    done: list[Action] = field(default_factory=list)
    failed: list[tuple[Action, str]] = field(default_factory=list)

    def healthy(self, key: FamilyKey) -> bool:
        return not self.issues.get(key)


def reconcile(
    config: ResolvedConfig,
    wants: Mapping[FamilyKey, Want],
    runner: CommandRunner,
    store: AppliedStore,
    discovery: Discovery,
    is_current: Callable[[PinnedNamespace], bool],
    *,
    before_apply: BeforeApply | None = None,
) -> Outcome:
    """Converge the dataplane once. The caller holds the instance lock.

    Raises StateError if `applied.json` cannot be read or written (nothing is changed then), and
    CommandError or IprouteError if the host namespace itself cannot be read.
    """
    iproute = Iproute(runner)
    inventory, routes = _observe(iproute, discovery)
    complete = not (discovery.unopened or inventory.unreadable)
    applied = store.load()
    plan = make_plan(config, wants, inventory, routes, applied, complete=complete)
    # The controller must withdraw affected advertisements before a destructive plan is
    # applied. A rejected withdrawal propagates before either recording or mutating anything.
    # Replan on the same pinned observation if a withdrawal changes the desired local paths.
    if before_apply is not None and (revised := before_apply(plan)) is not None:
        wants = revised
        plan = make_plan(config, wants, inventory, routes, applied, complete=complete)

    recorded = plan.recorded(applied)
    if recorded != applied:  # remembered before installing, so a crash cannot orphan it
        store.save(recorded)
    outcome = _apply(plan, Mutator(runner, config.runtime.route_protocol, is_current), inventory)

    # Judge the families on what is observed after the changes, not before: a namespace may have
    # become unreadable, or a backend left, while the cycle ran.
    inventory, routes = _observe(iproute, discovery)
    outcome.inventory = inventory
    complete_after = complete and not inventory.unreadable
    _add_final_issues(
        outcome, make_plan(config, wants, inventory, routes, recorded, complete=complete_after)
    )

    # Forget what is no longer installed, unless a namespace was not seen: it may still hold it.
    present = Owned.of(config, recorded).present(inventory, routes)
    final = present if complete_after else recorded | present
    if final != recorded:
        store.save(final)
    return outcome


def run_cycle(
    config: ResolvedConfig,
    wants: Mapping[FamilyKey, Want],
    runner: CommandRunner,
    store: AppliedStore,
    host: NetnsId | None = None,
) -> Outcome:
    """`reconcile` on a fresh discovery of `namespace_dir`; descriptors are closed on return.

    Raises OSError if `namespace_dir` cannot be listed.
    """
    namespace_dir = Path(config.runtime.namespace_dir)
    with discover(namespace_dir, host) as discovery:
        return reconcile(
            config, wants, runner, store, discovery, partial(still_named, namespace_dir)
        )


def _observe(iproute: Iproute, discovery: Discovery) -> tuple[Inventory, list[Route]]:
    inventory = take_inventory(iproute, discovery)
    routes = [route for family in FAMILIES for route in iproute.routes(family)]
    return inventory, routes


def _add_final_issues(outcome: Outcome, check: Plan) -> None:
    """Issues found by planning again on the final observation, and changes still needed."""
    for key, issues in check.issues.items():
        known = outcome.issues.setdefault(key, [])
        known.extend(issue for issue in issues if issue not in known)
    for action in check.actions:
        issue = Issue(Problem.ERROR, f"not converged at the end of the cycle: {action}")
        if action.key is not None and issue not in outcome.issues[action.key]:
            outcome.issues[action.key].append(issue)


def _apply(plan: Plan, mutator: Mutator, inventory: Inventory) -> Outcome:
    outcome = Outcome({key: list(issues) for key, issues in plan.issues.items()}, inventory)
    blocked: set[FamilyKey] = set()  # a removal failed: adding now could duplicate (moved VIP)
    for action in plan.actions:
        if isinstance(action, (AddVip, AddRoute)) and action.key in blocked:
            outcome.failed.append((action, "skipped: a removal for this family failed"))
            continue
        try:
            mutator.apply(action)
        except (MutationError, CommandError, IprouteError) as exc:
            outcome.failed.append((action, str(exc)))
            if action.key is not None:
                outcome.issues.setdefault(action.key, []).append(Issue(Problem.ERROR, str(exc)))
                if isinstance(action, (RemoveVip, RemoveRoute)):
                    blocked.add(action.key)
        else:
            outcome.done.append(action)
    return outcome
