#!/usr/bin/env python3
"""Move the Debian snapshot date of the image (ARG DEBIAN_SNAPSHOT in the Dockerfile).

    debian_snapshot.py             # today, 00:00 UTC
    debian_snapshot.py 20261215    # that day, 00:00 UTC

Checks that both archives are served at that date, rewrites the ARG line and prints the change.
Commit the result: the pull request's CI (image tests, Grype) validates the new date.
Standard library only.
"""

import re
import sys
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parents[2] / "Dockerfile"
ARG = re.compile(r"^ARG DEBIAN_SNAPSHOT=(\d{8}T\d{6}Z)$", re.MULTILINE)
SUITES = {"debian": "trixie", "debian-security": "trixie-security"}


def snapshot_id(day: str | None, now: datetime) -> str:
    """`20261215T000000Z` for the given day (YYYYMMDD), or for today; never in the future."""
    date = datetime.strptime(day, "%Y%m%d").replace(tzinfo=UTC) if day else now
    if date > now:
        raise SystemExit(f"{day} is in the future")
    return date.strftime("%Y%m%dT000000Z")


def replace(text: str, snapshot: str) -> tuple[str, str]:
    """The Dockerfile with its snapshot moved, and the previous snapshot."""
    found = ARG.findall(text)
    if len(found) != 1:
        raise SystemExit(f"expected one `ARG DEBIAN_SNAPSHOT=` line, found {len(found)}")
    return ARG.sub(f"ARG DEBIAN_SNAPSHOT={snapshot}", text), found[0]


def check_served(snapshot: str) -> None:
    for archive, suite in SUITES.items():
        url = f"https://snapshot.debian.org/archive/{archive}/{snapshot}/dists/{suite}/InRelease"
        with urllib.request.urlopen(url, timeout=60) as response:
            if response.status != 200:
                raise SystemExit(f"{url}: HTTP {response.status}")


def main(argv: list[str]) -> None:
    if len(argv) > 1:
        raise SystemExit(__doc__)
    snapshot = snapshot_id(argv[0] if argv else None, datetime.now(UTC))
    text, previous = replace(DOCKERFILE.read_text(), snapshot)
    if previous > snapshot:
        raise SystemExit(f"{snapshot} would move the snapshot back from {previous}")
    check_served(snapshot)
    DOCKERFILE.write_text(text)
    print(f"DEBIAN_SNAPSHOT {previous} -> {snapshot}")


if __name__ == "__main__":
    main(sys.argv[1:])
