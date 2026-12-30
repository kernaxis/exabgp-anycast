"""Doctor findings, their rendering (text or JSON) and the resulting exit code (SPEC §7)."""

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from ..exitcodes import ExitCode


class Status(StrEnum):
    OK = "ok"
    INFO = "info"  # observed and worth knowing, not a fault (e.g. VIP absent while DOWN)
    ANOMALY = "anomaly"  # the live state does not conform
    ERROR = "error"  # could not observe: the report is incomplete
    NOT_CHECKED = "not_checked"  # could not or need not be checked; the message says why


@dataclass(frozen=True)
class Finding:
    check: str
    status: Status
    subject: str
    message: str


@dataclass
class Report:
    site: str
    findings: list[Finding] = field(default_factory=list)

    def add(self, check: str, status: Status, subject: str, message: str) -> None:
        self.findings.append(Finding(check, status, subject, message))

    def add_all(self, *findings: Finding) -> None:
        self.findings.extend(findings)

    def extend(self, findings: Iterable[Finding]) -> None:
        self.findings.extend(findings)

    @property
    def exit_code(self) -> ExitCode:
        """An incomplete observation (3) outranks a detected anomaly (1)."""
        statuses = {finding.status for finding in self.findings}
        if Status.ERROR in statuses:
            return ExitCode.ENVIRONMENT
        if Status.ANOMALY in statuses:
            return ExitCode.ANOMALY
        return ExitCode.OK

    def to_text(self) -> str:
        lines = [f"site {self.site}"]
        for finding in self.findings:
            status, check = finding.status.upper(), finding.check
            lines.append(f"{status:<12}{check:<12}{finding.subject}: {finding.message}")
        counts = Counter(finding.status for finding in self.findings)
        summary = ", ".join(f"{counts[status]} {status}" for status in Status if counts[status])
        lines.append(f"result: {summary} (exit {int(self.exit_code)})")
        return "\n".join(lines) + "\n"

    def to_json(self) -> str:
        document = {
            "site": self.site,
            "exit_code": int(self.exit_code),
            "findings": [
                {
                    "check": finding.check,
                    "status": str(finding.status),
                    "subject": finding.subject,
                    "message": finding.message,
                }
                for finding in self.findings
            ],
        }
        return json.dumps(document, indent=2) + "\n"
