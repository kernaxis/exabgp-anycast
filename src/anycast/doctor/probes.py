"""Backend and VIP probes, as the controller runs them (ADR-0007). They only connect: no change."""

from collections.abc import Iterator

from ..config import FamilyService
from ..dataplane import vip_installed
from ..netns.inventory import BackendStatus, Inventory, locate_backend
from ..probe import Deadline, Endpoint, ProbeResult, probe
from .report import Finding, Status


def check_probes(entry: FamilyService, inventory: Inventory) -> Iterator[Finding]:
    """Backend from the host, then the VIP from inside the namespace it must be in."""
    subject = f"{entry.service}/{entry.family}"
    placement = locate_backend(inventory, entry.backend, container=entry.vip_target == "container")
    if placement.status is not BackendStatus.FOUND:
        yield Finding("probe", Status.NOT_CHECKED, subject, "backend not placed: nothing to probe")
        return
    check = entry.healthcheck
    deadline = Deadline(check.cycle_timeout)  # one budget for both, as in a controller cycle
    yield _finding("backend", subject, probe(check, Endpoint(entry.backend), deadline))
    location = placement.location
    if not vip_installed(inventory, entry.vip, location):
        yield Finding(
            "probe", Status.NOT_CHECKED, subject, f"VIP not installed in {location}: not probed"
        )
        return
    yield _finding("VIP", subject, probe(check, Endpoint(entry.vip, location.namespace), deadline))


def _finding(what: str, subject: str, result: ProbeResult) -> Finding:
    status = Status.OK if result.ok else Status.ANOMALY
    return Finding("probe", status, subject, f"{what} {result.detail} ({result.duration:.2f}s)")
