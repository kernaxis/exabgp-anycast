"""Golden-file comparison. `ANYCAST_UPDATE_GOLDEN=1` rewrites the files instead of comparing;
review the diff before committing it."""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = REPO_ROOT / "tests" / "golden"
EXAMPLES_DIR = REPO_ROOT / "examples"
UPDATE = os.environ.get("ANYCAST_UPDATE_GOLDEN") == "1"


def assert_matches_golden(path: Path, actual: str) -> None:
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8")
        return
    assert path.is_file(), f"{path} is missing; run with ANYCAST_UPDATE_GOLDEN=1 to create it"
    assert actual == path.read_text(encoding="utf-8"), f"{path} is out of date"
