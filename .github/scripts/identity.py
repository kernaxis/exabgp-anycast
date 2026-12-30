#!/usr/bin/env python3
"""Build identity of the checked-out commit, written as KEY=value lines (for $GITHUB_ENV).

    identity.py edge            # push to main: <last release>.post<N>+g<sha7>
    identity.py release X.Y.Z   # dispatch or tag: the version, checked against existing tags

Needs the full history and tags (checkout with fetch-depth: 0). Standard library only.
"""

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

RELEASE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
RELEASE_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")


def git(*argv: str) -> str:
    # TZ=UTC: `--date=format-local` renders the commit date in UTC whatever the runner's zone.
    env = {**os.environ, "TZ": "UTC"}
    result = subprocess.run(["git", *argv], capture_output=True, text=True, check=True, env=env)
    return result.stdout.strip()


def release_tags(tags: list[str]) -> list[tuple[tuple[int, int, int], str]]:
    """Release tags (vX.Y.Z only), newest version first."""
    found = [
        (tuple(map(int, m.groups())), tag) for tag in tags if (m := RELEASE_TAG.fullmatch(tag))
    ]
    return sorted(found, reverse=True)  # type: ignore[arg-type]


def edge_version(last: str | None, distance: int, revision: str) -> str:
    """PEP 440, ordered after the release it follows: 0.1.0.post3+gabc1234."""
    return f"{last or '0.0.0'}.post{distance}+g{revision[:7]}"


def check_release(version: str, revision: str, tags: dict[str, str]) -> None:
    """A release names a new version, or re-runs the tag already on this very commit."""
    if not RELEASE.fullmatch(version):
        raise SystemExit(f"invalid release version {version!r}: expected X.Y.Z")
    existing = tags.get(f"v{version}")
    if existing is not None and existing != revision:
        raise SystemExit(f"v{version} already exists on another commit ({existing[:7]})")


def locked_exabgp(lock: Path = Path("uv.lock")) -> str:
    packages = tomllib.loads(lock.read_text())["package"]
    (version,) = [p["version"] for p in packages if p["name"] == "exabgp"]
    return str(version)


def main(argv: list[str]) -> None:
    revision = git("rev-parse", "HEAD")
    if argv == ["edge"]:
        merged = release_tags(git("tag", "--merged", "HEAD").splitlines())
        last = merged[0][1] if merged else None
        since = f"{last}..HEAD" if last else "HEAD"
        version = edge_version(last and last[1:], int(git("rev-list", "--count", since)), revision)
        channel = "edge"
    elif len(argv) == 2 and argv[0] == "release":
        version = argv[1].removeprefix("v")
        tags = {tag: git("rev-list", "-n", "1", tag) for tag in git("tag", "--list", "v*").split()}
        check_release(version, revision, tags)
        channel = "release"
    else:
        raise SystemExit(__doc__)
    date = git("show", "-s", "--format=%cd", "--date=format-local:%Y-%m-%dT%H:%M:%SZ", "HEAD")
    print(f"CHANNEL={channel}")
    print(f"VERSION={version}")
    print(f"REVISION={revision}")
    print(f"BUILD_DATE={date}")
    print(f"EXABGP_VERSION={locked_exabgp()}")


if __name__ == "__main__":
    main(sys.argv[1:])
