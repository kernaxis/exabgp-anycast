"""`anycast doctor`: a read-only look at the live state against the configuration (SPEC §7).

Doctor only reads: /proc, the namespace directory, and `ip -j ... show`. It never changes an
address, a route or a namespace (T17).
"""

from pathlib import Path

from ..config import ResolvedConfig
from ..config.types import FAMILIES
from ..dataplane import Applied, AppliedStore, Owned, StateError
from ..netns.discovery import Discovery, NetnsId, TypeCheck, discover, type_check
from ..netns.inventory import Inventory, take_inventory
from ..netns.iproute import Iproute, IprouteError, Route
from ..system.commands import CommandError, CommandRunner
from .environment import (
    SystemFacts,
    check_capabilities,
    check_kernel,
    check_namespace_dir,
    check_state_dir,
)
from .placement import check_family, check_leftovers
from .probes import check_probes
from .report import Finding, Report, Status

__all__ = ["Report", "Status", "SystemFacts", "diagnose", "run_doctor"]

# Shown so that a clean report is not read as covering more than it does.
# The bridge accepts one connection, held by `run`: doctor cannot ask ExaBGP anything.
_NOT_OBSERVABLE = (("bgp", "BGP session state"),)


def run_doctor(
    config: ResolvedConfig,
    runner: CommandRunner,
    facts: SystemFacts,
    host: NetnsId | None = None,
) -> Report:
    report = Report(config.site)
    runtime = config.runtime
    check: TypeCheck | OSError
    try:
        check = type_check()
    except OSError as exc:
        check = exc
    report.add_all(
        check_kernel(check),
        check_capabilities(facts),
        check_namespace_dir(Path(runtime.namespace_dir), facts),
        check_state_dir(Path(runtime.state_dir), facts),
    )
    applied = _read_applied(report, Path(runtime.state_dir))
    if not isinstance(check, OSError):  # else namespaces cannot be told apart: already an error
        _inspect(report, config, runner, host, check, applied)
    for name, what in _NOT_OBSERVABLE:
        report.add(name, Status.NOT_CHECKED, "-", f"{what}: not observable from doctor")
    return report


def _inspect(
    report: Report,
    config: ResolvedConfig,
    runner: CommandRunner,
    host: NetnsId | None,
    check: TypeCheck,
    applied: Applied | None,
) -> None:
    runtime = config.runtime
    iproute = Iproute(runner)
    try:
        with discover(Path(runtime.namespace_dir), host, check) as discovery:
            inventory = take_inventory(iproute, discovery)
            routes = [route for family in FAMILIES for route in iproute.routes(family)]
            report.extend(diagnose(config, discovery, inventory, routes, applied))
            for entry in config.active_families():  # inside: probes use the pinned namespaces
                report.extend(check_probes(entry, inventory))
    except OSError as exc:
        report.add("netns", Status.ERROR, runtime.namespace_dir, f"cannot list: {exc.strerror}")
    except (CommandError, IprouteError) as exc:
        report.add("netns", Status.ERROR, "host", f"cannot read the host namespace: {exc}")


def diagnose(
    config: ResolvedConfig,
    discovery: Discovery,
    inventory: Inventory,
    routes: list[Route],
    applied: Applied | None = None,
) -> list[Finding]:
    """Pure part of doctor: judge an inventory already taken."""
    findings = [_discovery_summary(discovery)]
    for name, reason in sorted(discovery.skipped.items()):
        findings.append(Finding("netns", Status.INFO, name, f"ignored: {reason}"))
    for name, reason in sorted(discovery.unopened.items()):
        # It may hold a backend or a VIP: placement below is judged without it.
        findings.append(Finding("netns", Status.ERROR, name, reason))
    for name, error in sorted(inventory.unreadable.items()):
        findings.append(Finding("netns", Status.ERROR, name, f"cannot be read: {error}"))
    protocol = config.runtime.route_protocol
    for entry in config.active_families():
        family_routes = [
            route for route in routes if route.destination.version == entry.vip.version
        ]
        findings.extend(check_family(entry, inventory, family_routes, protocol))
    owned = Owned.of(config, applied or Applied())
    findings.extend(check_leftovers(config, owned, inventory, routes))
    return findings


def _read_applied(report: Report, state_dir: Path) -> Applied | None:
    """`applied.json`, read only to recognize what a removed service left behind."""
    store = AppliedStore(state_dir)
    try:
        applied = store.load()
    except StateError as exc:
        report.add("state", Status.ERROR, str(store.path), f"{exc}: the controller will not start")
        return None
    if not store.path.exists():
        report.add("state", Status.INFO, str(store.path), "absent: nothing applied yet")
    else:
        report.add(
            "state",
            Status.INFO,
            str(store.path),
            f"{len(applied.vips)} VIPs and {len(applied.routes)} routes recorded",
        )
    return applied


def _discovery_summary(discovery: Discovery) -> Finding:
    aliases = sum(len(namespace.names) - 1 for namespace in discovery.namespaces)
    parts = [f"{len(discovery.namespaces)} namespaces"]
    if aliases:
        parts.append(f"{aliases} alias files merged")
    if discovery.host_aliases:
        parts.append(f"host namespace excluded ({', '.join(discovery.host_aliases)})")
    return Finding("netns", Status.INFO, "discovery", ", ".join(parts))
