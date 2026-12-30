"""Build identity: read from the image's build file, unknown elsewhere."""

import json
from pathlib import Path

from anycast.buildinfo import build_info

REVISION = "abc1234def5678abc1234def5678abc1234def56"


def test_text_from_the_build_file(tmp_path: Path) -> None:
    path = tmp_path / "build.json"
    path.write_text(json.dumps({"revision": REVISION, "date": "2026-11-07T09:30:00Z"}))

    info = build_info(path)

    assert info.exabgp == "5.0.15"
    assert info.text().splitlines()[1:] == [
        "ExaBGP 5.0.15",
        "Revision abc1234",
        "Date Sat 7 November 2026",
    ]
    assert info.log_fields()["revision"] == REVISION
    assert info.log_fields()["build_date"] == "2026-11-07T09:30:00Z"


def test_unknown_outside_the_image(tmp_path: Path) -> None:
    info = build_info(tmp_path / "missing.json")

    assert (info.revision, info.date) == ("unknown", "unknown")
    assert info.text().splitlines()[2:] == ["Revision unknown", "Date unknown"]


def test_invalid_file_is_unknown(tmp_path: Path) -> None:
    path = tmp_path / "build.json"
    path.write_text("[1, 2]")

    assert build_info(path).revision == "unknown"
