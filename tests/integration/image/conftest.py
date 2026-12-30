"""Tests of a built image, named by ``ANYCAST_IMAGE`` (a tag or a digest reference).

Without it every test here is skipped: they check an artefact, not the source tree. CI's image
job sets it to the image it just built, the release workflow to the digest it is about to promote.
"""

import os
import shutil
import subprocess

import pytest

IMAGE_ENV = "ANYCAST_IMAGE"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if os.environ.get(IMAGE_ENV) and shutil.which("docker"):
        return
    reason = f"{IMAGE_ENV} is not set" if shutil.which("docker") else "docker is missing"
    for item in items:
        if "image" in item.path.parts:
            item.add_marker(pytest.mark.skip(reason=reason))


@pytest.fixture(scope="session")
def image() -> str:
    return os.environ[IMAGE_ENV]


def docker(
    *argv: str, check: bool = True, timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *argv], capture_output=True, text=True, check=check, timeout=timeout
    )
