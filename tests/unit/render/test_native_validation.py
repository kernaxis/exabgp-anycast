"""Native validation (`render --check-native`, and `run` before any mutation): ExaBGP's own
parser accepts every rendered example, and a missing bridge is reported as such.

ExaBGP refuses a configuration whose `run` program does not exist (E21), so tests supply a stub
bridge. Runs the pinned ExaBGP from the project environment; no privilege, no network.
"""

from pathlib import Path

import pytest

from anycast.config import load_config
from anycast.render import RenderError, render_to
from anycast.render.output import exabgp_validate, native_validator

from ..factory import base_config, write_config
from ..golden import EXAMPLES_DIR

EXAMPLES = sorted(EXAMPLES_DIR.glob("*.yaml"))


@pytest.fixture
def bridge(tmp_path: Path) -> str:
    path = tmp_path / "bridge"
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return str(path)


@pytest.mark.parametrize("example", EXAMPLES, ids=[path.stem for path in EXAMPLES])
def test_exabgp_accepts_rendered_example(tmp_path: Path, bridge: str, example: Path) -> None:
    validate = native_validator(bridge)

    render_to(load_config(example), tmp_path / "out", bridge_path=bridge, validate=validate)

    assert (tmp_path / "out" / "exabgp.conf").is_file()


def test_missing_bridge_is_reported_before_running_exabgp(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, base_config()))
    absent = str(tmp_path / "absent")

    with pytest.raises(RenderError, match="missing or not executable"):
        render_to(config, tmp_path / "out", bridge_path=absent, validate=native_validator(absent))

    assert not (tmp_path / "out" / "exabgp.conf").exists()


def test_exabgp_itself_refuses_a_missing_run_program(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, base_config()))
    absent = str(tmp_path / "absent")

    with pytest.raises(RenderError, match="rejected"):
        render_to(config, tmp_path / "out", bridge_path=absent, validate=exabgp_validate)


def test_exabgp_refuses_an_invalid_file(tmp_path: Path) -> None:
    conf = tmp_path / "exabgp.conf"
    conf.write_text("neighbor 192.0.2.1 { hold-time 2; }\n")

    with pytest.raises(RenderError, match="rejected"):
        exabgp_validate(conf)
