"""Rendering: golden output for the three topologies, determinism, and safe writing."""

import stat
from pathlib import Path

import pytest

from anycast.config import load_config
from anycast.render import RenderError, render, render_to
from anycast.render.output import SENTINEL

from ..factory import base_config, write_config
from ..golden import EXAMPLES_DIR, GOLDEN_DIR, assert_matches_golden

EXAMPLES = sorted(EXAMPLES_DIR.glob("*.yaml"))


def _accept(_: Path) -> None:
    """Stand-in for ExaBGP's validation, which needs the bridge program installed."""


def _reject(_: Path) -> None:
    raise RenderError("ExaBGP rejected the configuration")


@pytest.mark.parametrize("example", EXAMPLES, ids=[path.stem for path in EXAMPLES])
def test_example_renders_to_golden_files(example: Path) -> None:
    files = render(load_config(example))

    assert sorted(files) == ["exabgp.conf", "runtime.json"]
    for name, content in files.items():
        assert_matches_golden(GOLDEN_DIR / example.stem / name, content)


def test_render_is_deterministic(tmp_path: Path) -> None:
    config = base_config()
    first = render(load_config(write_config(tmp_path, config)))
    config["services"] = dict(reversed(list(config["services"].items())))
    config["bgp"]["neighbors"][0]["families"] = ["ipv6", "ipv4"]

    assert render(load_config(write_config(tmp_path, config, "other.yaml"))) == first


def test_run_line_holds_only_controlled_paths(tmp_path: Path) -> None:
    config = base_config()
    config["runtime"] = {"generated_dir": "/run/custom"}

    conf = render(load_config(write_config(tmp_path, config)), "/opt/bridge")["exabgp.conf"]

    assert "  run /opt/bridge /run/custom/bgp/bgp.sock;\n" in conf


def test_unsafe_bridge_path_is_refused(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, base_config()))

    with pytest.raises(ValueError, match="absolute path"):
        render(config, "/opt/bridge; reboot")


def test_files_are_written_private_with_a_sentinel(tmp_path: Path) -> None:
    output = tmp_path / "out"
    config = load_config(write_config(tmp_path, base_config()))

    render_to(config, output, validate=_accept)

    assert sorted(path.name for path in output.iterdir()) == [
        SENTINEL,
        "exabgp.conf",
        "runtime.json",
    ]
    for path in output.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
    assert (output / "exabgp.conf").read_text() == render(config)["exabgp.conf"]


def test_rendering_again_overwrites_a_managed_directory(tmp_path: Path) -> None:
    output = tmp_path / "out"
    data = base_config()
    render_to(load_config(write_config(tmp_path, data)), output, validate=_accept)
    (output / "exabgp.conf").chmod(0o644)
    data["bgp"]["hold_time"] = 90

    render_to(load_config(write_config(tmp_path, data)), output, validate=_accept)

    conf = output / "exabgp.conf"
    assert "hold-time 90;" in conf.read_text()
    assert stat.S_IMODE(conf.stat().st_mode) == 0o600


def test_unmanaged_non_empty_directory_is_refused(tmp_path: Path) -> None:
    output = tmp_path / "out"
    output.mkdir()
    (output / "precious.txt").write_text("keep me")
    config = load_config(write_config(tmp_path, base_config()))

    with pytest.raises(RenderError, match="not empty"):
        render_to(config, output, validate=_accept)

    assert sorted(path.name for path in output.iterdir()) == ["precious.txt"]


def test_symbolic_link_output_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    config = load_config(write_config(tmp_path, base_config()))

    with pytest.raises(RenderError, match="symbolic link"):
        render_to(config, link, validate=_accept)

    assert list(target.iterdir()) == []


def test_rejected_render_leaves_previous_output_untouched(tmp_path: Path) -> None:
    output = tmp_path / "out"
    data = base_config()
    render_to(load_config(write_config(tmp_path, data)), output, validate=_accept)
    before = {path.name: path.read_bytes() for path in output.iterdir()}
    data["bgp"]["hold_time"] = 90

    with pytest.raises(RenderError, match="rejected"):
        render_to(load_config(write_config(tmp_path, data)), output, validate=_reject)

    assert {path.name: path.read_bytes() for path in output.iterdir()} == before


def test_native_validation_sees_the_staged_configuration(tmp_path: Path) -> None:
    output = tmp_path / "out"
    seen: list[str] = []
    config = load_config(write_config(tmp_path, base_config()))

    render_to(config, output, validate=lambda conf: seen.append(conf.read_text()))

    assert seen == [render(config)["exabgp.conf"]]
