"""What this build is: versions, source revision and date, for `--version`, logs and labels.

The image writes `build.json` at build time from the same values as its OCI labels. A file, not
environment variables: `docker run -e` must not be able to change what a build claims to be.
Outside the image, the revision and the date are unknown.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from importlib.metadata import version
from pathlib import Path

BUILD_FILE = Path("/usr/share/exabgp-anycast/build.json")
UNKNOWN = "unknown"
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


@dataclass(frozen=True)
class BuildInfo:
    version: str
    exabgp: str
    revision: str  # full commit SHA
    date: str  # commit date, RFC 3339 UTC

    def text(self) -> str:
        """The `--version` output, one fact per line."""
        return "\n".join(
            (
                f"exabgp-anycast {self.version}",
                f"ExaBGP {self.exabgp}",
                f"Revision {self.revision[:7]}",
                f"Date {_human(self.date)}",
            )
        )

    def log_fields(self) -> dict[str, str]:
        return {
            "version": self.version,
            "exabgp": self.exabgp,
            "revision": self.revision,
            "build_date": self.date,
        }


def build_info(path: Path = BUILD_FILE) -> BuildInfo:
    revision = date = UNKNOWN
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict):
        revision = str(data.get("revision") or UNKNOWN)
        date = str(data.get("date") or UNKNOWN)
    return BuildInfo(version("exabgp-anycast"), version("exabgp"), revision, date)


def _human(date: str) -> str:
    """`Sat 7 November 2026`, independent of the locale."""
    try:
        moment = datetime.fromisoformat(date)
    except ValueError:
        return date
    return f"{_DAYS[moment.weekday()]} {moment.day} {_MONTHS[moment.month - 1]} {moment.year}"
