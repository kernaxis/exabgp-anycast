#!/usr/bin/env python3
"""Keep the 20 newest edge builds (sha-<commit> tags); never touch anything else.

A build that also carries another tag (edge, a version, an alias) is kept whatever its age.
Untagged manifests are deleted only when they demonstrably belong to an obsolete build alone
(children of its index); a candidate pushed by digest that never got a tag is left alone.

Environment: REPO_OWNER, REPO_NAME, GH_TOKEN; DOCKERHUB_IMAGE, DOCKERHUB_USERNAME and
DOCKERHUB_TOKEN when Docker Hub is published to. Standard library only, as in kernaxis repos.
"""

import json
import os
import re
import subprocess
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

SHA_TAG = re.compile(r"sha-[0-9a-f]{40}\Z")
KEEP = 20

Record = dict[str, Any]


def request(url: str, token: str = "", method: str = "GET", data: Any = None) -> Any:
    github = "api.github.com/" in url
    headers = {"Accept": "application/vnd.github+json" if github else "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode()
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=60) as response:
        raw = response.read()
        return json.loads(raw) if raw else None


def obsolete(
    records: list[Record], tags: Callable[[Record], list[str]], date: Callable[[Record], str]
) -> list[Record]:
    """Edge builds beyond the newest KEEP that carry nothing but sha- tags."""
    builds = [r for r in records if any(SHA_TAG.fullmatch(t) for t in tags(r))]
    builds.sort(key=lambda r: (date(r), str(r.get("id", r.get("name", "")))), reverse=True)
    return [r for r in builds[KEEP:] if all(SHA_TAG.fullmatch(t) for t in tags(r))]


def ghcr_tags(version: Record) -> list[str]:
    return list(version["metadata"]["container"]["tags"])


def ghcr_plan(versions: list[Record], children: Callable[[str], set[str]]) -> list[Record]:
    """Obsolete builds, then the untagged manifests that only they reference."""
    old = obsolete(versions, ghcr_tags, lambda v: str(v["created_at"]))
    if not old:
        return []
    old_ids = {v["id"] for v in old}
    exclusive: set[str] = set()
    protected: set[str] = set()
    for version in versions:
        if ghcr_tags(version):
            refs = {version["name"]} | children(version["name"])
            (exclusive if version["id"] in old_ids else protected).update(refs)
    orphans = [v for v in versions if not ghcr_tags(v) and v["name"] in exclusive - protected]
    return old + orphans


def descendants(image: str, digest: str, cache: dict[str, Any]) -> set[str]:
    if digest not in cache:
        raw = subprocess.check_output(
            ["docker", "buildx", "imagetools", "inspect", f"{image}@{digest}", "--raw"],
            text=True,
            timeout=60,
        )
        cache[digest] = json.loads(raw)
    found: set[str] = set()
    for child in cache[digest].get("manifests", []):
        found.add(child["digest"])
        found |= descendants(image, child["digest"], cache)
    return found


def ghcr_versions() -> tuple[str, list[Record]]:
    """The package's versions API URL and every version in it (also read by publish.py)."""
    owner, package, token = (
        os.environ["REPO_OWNER"],
        os.environ["REPO_NAME"],
        os.environ["GH_TOKEN"],
    )
    kind = request(f"https://api.github.com/users/{owner}", token)["type"]
    owner_path = "orgs" if kind == "Organization" else "users"
    quoted = urllib.parse.quote(package, safe="")
    base = f"https://api.github.com/{owner_path}/{owner}/packages/container/{quoted}/versions"
    versions: list[Record] = []
    for page in range(1, 101):
        batch = request(f"{base}?per_page=100&page={page}", token)
        versions.extend(batch)
        if len(batch) < 100:
            break
    else:
        raise SystemExit("package listing incomplete")
    return base, versions


def prune_ghcr() -> None:
    base, versions = ghcr_versions()
    token = os.environ["GH_TOKEN"]
    image = f"ghcr.io/{os.environ['REPO_OWNER']}/{os.environ['REPO_NAME']}"
    cache: dict[str, Any] = {}
    # Every read and reference check happens before the first deletion.
    plan = ghcr_plan(versions, lambda digest: descendants(image, digest, cache))
    for version in plan:
        current = request(f"{base}/{version['id']}", token)
        if set(ghcr_tags(current)) != set(ghcr_tags(version)):
            raise SystemExit("package tags changed during pruning; refusing to delete")
        print(f"GHCR: deleting obsolete edge build {version['id']}")
        request(f"{base}/{version['id']}", token, method="DELETE")


def prune_dockerhub() -> None:
    image = os.environ.get("DOCKERHUB_IMAGE", "")
    if not image:
        return
    namespace, repository = image.split("/", 1)
    credentials = {
        "identifier": os.environ["DOCKERHUB_USERNAME"],
        "secret": os.environ["DOCKERHUB_TOKEN"],
    }
    login = request("https://hub.docker.com/v2/auth/token", method="POST", data=credentials)
    token = login["access_token"]
    base = f"https://hub.docker.com/v2/namespaces/{namespace}/repositories/{repository}/tags"
    expected = urllib.parse.urlparse(base)
    records: list[Record] = []
    url: str | None = f"{base}?page_size=100"
    while url:
        parsed = urllib.parse.urlparse(url)
        if (parsed.scheme, parsed.netloc, parsed.path.rstrip("/")) != (
            expected.scheme,
            expected.netloc,
            expected.path,
        ):
            raise SystemExit("unexpected Docker Hub pagination URL")
        page = request(url, token)
        records.extend(page["results"])
        url = page.get("next")
    for tag in obsolete(records, lambda r: [r["name"]], lambda r: str(r["tag_last_pushed"])):
        print(f"Docker Hub: deleting obsolete edge tag {tag['name']}")
        # The tag deletion route is only on the legacy repository path.
        legacy = f"https://hub.docker.com/v2/repositories/{namespace}/{repository}"
        request(f"{legacy}/tags/{tag['name']}/", token, method="DELETE")


if __name__ == "__main__":
    prune_ghcr()
    prune_dockerhub()
