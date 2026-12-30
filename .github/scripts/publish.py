#!/usr/bin/env python3
"""Promote the verified candidate digest to its tags, registry to registry, never rebuilding.

    publish.py immutable   # sha-<commit> (edge) or X.Y.Z (release) in every registry
    publish.py aliases     # edge, latest, X, X.Y recomputed from what is published

Environment: GHCR_IMAGE, DOCKERHUB_IMAGE (optional), CHANNEL, VERSION, REVISION and, for
`immutable`, CANDIDATE_DIGEST; for `aliases`, REPO_OWNER, REPO_NAME and GH_TOKEN (GHCR package
listing). Every copy is checked: a tag must end on the exact digest that
was tested, or the run fails. Aliases are recomputed from scratch on every run, so a run that
was cancelled or finished out of order is repaired by the next one. Standard library only.
"""

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable

import prune

RELEASE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
CANDIDATE = re.compile(r"sha256:[0-9a-f]{64}")
DIGEST = re.compile(r"^Digest:\s+(sha256:[0-9a-f]{64})\s*$", re.MULTILINE)
MISSING = ("not found", "manifest unknown", "404")
EDGE_LOOKBACK = 50  # commits of main searched for the newest published build

Version = tuple[int, int, int]


def run(*argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=300, check=False)


def digest(ref: str) -> str | None:
    """Registry digest of `ref`, None if the tag does not exist."""
    result = run("docker", "buildx", "imagetools", "inspect", ref)
    if result.returncode:
        if any(message in result.stderr.lower() for message in MISSING):
            return None
        raise SystemExit(f"cannot inspect {ref}: {result.stderr.strip()}")
    match = DIGEST.search(result.stdout)
    if not match:
        raise SystemExit(f"cannot read the digest of {ref}")
    return match.group(1)


def copy(source: str, wanted: str, destination: str) -> None:
    """Point `destination` at `source@wanted` and check it really does."""
    if digest(destination) == wanted:
        return
    result = run(
        # A carbon copy: by default a single manifest is wrapped in a new index (another digest).
        "docker", "buildx", "imagetools", "create", "--prefer-index=false",
        "--tag", destination, f"{source}@{wanted}",
    )  # fmt: skip
    if result.returncode:
        raise SystemExit(f"cannot tag {destination}: {result.stderr.strip()}")
    if (landed := digest(destination)) != wanted:
        raise SystemExit(f"{destination} is {landed}, expected {wanted}: refusing to go on")
    print(f"{destination} -> {wanted}")


def images() -> list[str]:
    dockerhub = os.environ.get("DOCKERHUB_IMAGE", "")
    return [os.environ["GHCR_IMAGE"], *([dockerhub] if dockerhub else [])]


def immutable_tag() -> str:
    channel = os.environ["CHANNEL"]
    return os.environ["VERSION"] if channel == "release" else f"sha-{os.environ['REVISION']}"


def check_immutable(tag: str, wanted: str, current: Iterable[str | None]) -> None:
    """An immutable tag is created once: re-running on the same digest is fine, moving is not."""
    for found in current:
        if found is not None and found != wanted:
            raise SystemExit(f"{tag} already exists with {found}; it is immutable")


def immutable() -> None:
    wanted, tag = os.environ["CANDIDATE_DIGEST"], immutable_tag()
    if not CANDIDATE.fullmatch(wanted):
        raise SystemExit(f"CANDIDATE_DIGEST {wanted!r} is not a sha256 digest")
    names = images()
    check_immutable(tag, wanted, (digest(f"{name}:{tag}") for name in names))
    for name in names:
        copy(names[0], wanted, f"{name}:{tag}")


def index_children(ref: str) -> dict[str, str]:
    result = run("docker", "buildx", "imagetools", "inspect", ref, "--raw")
    if result.returncode:
        raise SystemExit(f"cannot inspect index {ref}: {result.stderr.strip()}")
    document = json.loads(result.stdout)
    manifests = document.get("manifests")
    if not isinstance(manifests, list) or len(manifests) != 2:
        raise SystemExit(f"{ref} is not a two-platform image index")
    children: dict[str, str] = {}
    for entry in manifests:
        platform = entry.get("platform", {})
        arch = platform.get("architecture")
        child = entry.get("digest")
        if (
            platform.get("os") != "linux"
            or arch not in ("amd64", "arm64")
            or arch in children
            or not isinstance(child, str)
            or not CANDIDATE.fullmatch(child)
        ):
            raise SystemExit(f"{ref} has an unexpected platform descriptor")
        children[arch] = child
    return children


def multiarch() -> None:
    """Assemble exactly the two verified candidates and never overwrite an immutable tag."""
    wanted = {arch: os.environ[f"{arch.upper()}_DIGEST"] for arch in ("amd64", "arm64")}
    if not all(CANDIDATE.fullmatch(value) for value in wanted.values()):
        raise SystemExit("both valid platform digests are required")
    if len(set(wanted.values())) != 2:
        raise SystemExit("the two platform digests must differ")
    names = images()
    source = names[0]
    tag = immutable_tag()
    target = f"{source}:{tag}"
    existing = [digest(f"{name}:{tag}") for name in names]
    if existing[0] is None:
        if any(value is not None for value in existing[1:]):
            raise SystemExit("an immutable mirror tag already exists; reconcile it manually")
        result = run(
            "docker", "buildx", "imagetools", "create", "--tag", target,
            f"{source}@{wanted['amd64']}", f"{source}@{wanted['arm64']}",
        )  # fmt: skip
        if result.returncode:
            raise SystemExit(f"cannot create {target}: {result.stderr.strip()}")
    if index_children(target) != wanted:
        raise SystemExit(f"{target} does not contain exactly the tested platform digests")
    landed = digest(target)
    if landed is None:
        raise SystemExit(f"{target} has no registry digest")
    check_immutable(tag, landed, existing)
    for name in names[1:]:
        copy(source, landed, f"{name}:{tag}")
        if index_children(f"{name}:{tag}") != wanted:
            raise SystemExit(f"{name}:{tag} does not contain exactly the tested platform digests")
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print(f"digest={landed}", file=out)


def release_versions(tags: Iterable[str]) -> set[Version]:
    """Release versions among image tags: X.Y.Z only, not sha-, edge or the aliases."""
    found: set[Version] = set()
    for tag in tags:
        if match := RELEASE.fullmatch(tag):
            major, minor, patch = map(int, match.groups())
            found.add((major, minor, patch))
    return found


def desired_aliases(versions: Iterable[Version]) -> dict[str, Version]:
    """latest, X and X.Y each name the highest published version they cover."""
    aliases: dict[str, Version] = {}
    for version in sorted(versions, reverse=True):
        for alias in ("latest", f"{version[0]}", f"{version[0]}.{version[1]}"):
            aliases.setdefault(alias, version)
    return aliases


def edge_digest(history: Iterable[str], lookup: Callable[[str], str | None]) -> str | None:
    """The build of the newest commit of main, in history order, that has one."""
    return next((found for commit in history if (found := lookup(commit))), None)


def git(*argv: str) -> list[str]:
    return subprocess.run(["git", *argv], capture_output=True, text=True, check=True).stdout.split()


def aliases() -> None:
    names, ghcr = images(), images()[0]
    if os.environ["CHANNEL"] == "edge":
        # History order, not run completion order: an older run finishing last changes nothing.
        history = git("rev-list", f"--max-count={EDGE_LOOKBACK}", "origin/main")
        wanted = edge_digest(history, lambda commit: digest(f"{ghcr}:sha-{commit}"))
        if wanted:
            for name in names:
                copy(ghcr, wanted, f"{name}:edge")
        return
    # The registry, not git, says what is published: a release's tag is created after its
    # publication, outside the serialized job, and another publisher must not miss it.
    _, versions = prune.ghcr_versions()
    tags = {tag for version in versions for tag in prune.ghcr_tags(version)}
    published: dict[Version, str] = {}
    for version in release_versions(tags | {os.environ["VERSION"]}):
        if found := digest(f"{ghcr}:{'.'.join(map(str, version))}"):
            published[version] = found
    for alias, version in desired_aliases(published).items():
        for name in names:
            copy(ghcr, published[version], f"{name}:{alias}")


if __name__ == "__main__":
    commands = {"immutable": immutable, "multiarch": multiarch, "aliases": aliases}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        raise SystemExit(__doc__)
    commands[sys.argv[1]]()
