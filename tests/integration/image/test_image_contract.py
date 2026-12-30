"""What the image promises without running the controller: identity, content, defaults."""

import json
import re
import tomllib
from pathlib import Path
from typing import Any

from .conftest import docker

ROOT = Path(__file__).parents[3]
DEV_TOOLS = ("pytest", "mypy", "ruff", "uv", "pip", "pip3", "gcc", "cc", "make")


def locked_exabgp() -> str:
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    (version,) = [p["version"] for p in lock["package"] if p["name"] == "exabgp"]
    return str(version)


def config(image: str) -> dict[str, Any]:
    found: dict[str, Any] = json.loads(docker("image", "inspect", image).stdout)[0]["Config"]
    return found


def test_version_lines_match_the_labels(image: str) -> None:
    lines = docker("run", "--rm", image, "--version").stdout.splitlines()
    labels = config(image)["Labels"]
    assert len(lines) == 4, lines
    assert lines[0] == f"exabgp-anycast {labels['org.opencontainers.image.version']}"
    assert lines[1] == f"ExaBGP {locked_exabgp()}"
    assert labels["io.github.kernaxis.exabgp.version"] == locked_exabgp()
    revision = labels["org.opencontainers.image.revision"]
    assert re.fullmatch(r"[0-9a-f]{40}", revision)
    assert lines[2] == f"Revision {revision[:7]}"
    assert re.fullmatch(r"Date (Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{1,2} [A-Z][a-z]+ \d{4}", lines[3])
    assert labels["org.opencontainers.image.licenses"] == "MIT"
    assert labels["org.opencontainers.image.source"] == "https://github.com/kernaxis/exabgp-anycast"
    assert labels["org.opencontainers.image.created"]


def test_debian_packages_come_from_the_pinned_snapshot(image: str) -> None:
    """The label names the Dockerfile's date, and apt's sources point at that snapshot only."""
    (pinned,) = re.findall(
        r"^ARG DEBIAN_SNAPSHOT=(\d{8}T\d{6}Z)$", (ROOT / "Dockerfile").read_text(), re.MULTILINE
    )
    assert config(image)["Labels"]["io.github.kernaxis.debian.snapshot"] == pinned
    sources = docker(
        "run", "--rm", "--entrypoint", "cat", image, "/etc/apt/sources.list.d/debian.sources"
    ).stdout
    uris = re.findall(r"^URIs: (\S+)$", sources, re.MULTILINE)
    assert uris == [
        f"https://snapshot.debian.org/archive/debian/{pinned}",
        f"https://snapshot.debian.org/archive/debian-security/{pinned}",
    ]


def test_runtime_defaults(image: str) -> None:
    cfg = config(image)
    assert cfg["Entrypoint"] == ["tini", "--", "anycast"]
    assert cfg["Cmd"] == ["run", "--config", "/config/config.yaml"]
    assert "/run/anycast/heartbeat" in " ".join(cfg["Healthcheck"]["Test"])
    assert not cfg.get("Volumes")  # mounts are the operator's choice (compose example)


def test_no_build_or_test_tooling(image: str) -> None:
    script = "; ".join(f"command -v {tool}" for tool in DEV_TOOLS) + "; true"
    found = docker("run", "--rm", "--entrypoint", "sh", image, "-c", script).stdout.split()
    assert found == []
    modules = (
        "import importlib.util as u;"
        "print([m for m in ('pytest', 'mypy', 'ruff', 'pip') if u.find_spec(m)])"
    )
    assert (
        docker("run", "--rm", "--entrypoint", "python", image, "-c", modules).stdout.strip() == "[]"
    )


def test_exabgp_user_and_bridge(image: str) -> None:
    """ExaBGP runs as `exabgp` and execs the bridge: both must work under that user."""
    assert (
        docker("run", "--rm", "--entrypoint", "id", image, "-u", "exabgp").stdout.strip() == "10179"
    )
    check = (
        "test -x /usr/local/bin/anycast-bgp-bridge"
        " && /opt/anycast/bin/python -c 'import exabgp' && echo ok"
    )
    result = docker("run", "--rm", "--user", "exabgp", "--entrypoint", "sh", image, "-c", check)
    assert result.stdout.strip() == "ok"


def test_render_check_native_on_a_read_only_rootfs(image: str) -> None:
    result = docker(
        "run",
        "--rm",
        "--read-only",
        "--tmpfs",
        "/tmp",
        "-v",
        f"{ROOT / 'examples'}:/config:ro",
        image,
        "render",
        "--config",
        "/config/external-container.yaml",
        "--output",
        "/tmp/out",
        "--check-native",
        check=False,
    )
    assert result.returncode == 0, result.stderr
