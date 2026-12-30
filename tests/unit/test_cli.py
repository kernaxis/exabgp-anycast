"""CLI contract (T17): exit codes, and no process or socket from `validate`, `render`, `schema`."""

import json
import socket
import subprocess
from pathlib import Path

import pytest

from anycast import __version__, cli
from anycast.cli import main
from anycast.doctor import SystemFacts
from anycast.exitcodes import ExitCode
from anycast.render import RenderError
from anycast.system.procfs import Mount

from .factory import base_config, write_config
from .fakes import FakeRunner


@pytest.fixture
def no_side_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail on any child process or socket: static commands must not reach the system."""

    def forbidden(*_: object, **__: object) -> None:
        raise AssertionError("static command attempted a process or socket")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)


@pytest.fixture
def validations(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Replace native validation (tested on its own, needs the bridge) by a recorder."""
    seen: list[Path] = []
    monkeypatch.setattr(cli, "native_validator", lambda _bridge: seen.append)
    return seen


def test_version_flag_prints_versions_revision_and_date(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])

    assert exit_info.value.code == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"exabgp-anycast {__version__}"
    assert lines[1] == "ExaBGP 5.0.15"
    assert lines[2].startswith("Revision ")
    assert lines[3].startswith("Date ")


def test_a_command_is_required() -> None:
    with pytest.raises(SystemExit) as exit_info:
        main([])

    assert exit_info.value.code == ExitCode.CONFIG


@pytest.mark.usefixtures("no_side_channel")
def test_validate_accepts_a_valid_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = write_config(tmp_path, base_config())

    assert main(["validate", "--config", str(path)]) == ExitCode.OK
    assert "OK, site test, 2 active service families" in capsys.readouterr().out


@pytest.mark.usefixtures("no_side_channel")
def test_validate_reports_every_issue(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = base_config()
    config["site"] = "Bad"
    config["extra"] = True
    path = write_config(tmp_path, config)

    assert main(["validate", "--config", str(path)]) == ExitCode.CONFIG
    errors = capsys.readouterr().err
    assert "site (line 2, column 1): String should match pattern" in errors
    assert "extra (line" in errors


@pytest.mark.usefixtures("no_side_channel")
def test_validate_missing_file_is_a_config_error(tmp_path: Path) -> None:
    assert main(["validate", "--config", str(tmp_path / "absent.yaml")]) == ExitCode.CONFIG


@pytest.mark.usefixtures("no_side_channel")
def test_render_works_without_the_runtime(tmp_path: Path, validations: list[Path]) -> None:
    path = write_config(tmp_path, base_config())

    assert main(["render", "--config", str(path), "--output", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "exabgp.conf").is_file()
    assert validations == []


@pytest.mark.usefixtures("no_side_channel")
def test_check_native_validates_before_writing(tmp_path: Path, validations: list[Path]) -> None:
    path = write_config(tmp_path, base_config())
    argv = ["render", "--config", str(path), "--output", str(tmp_path / "out"), "--check-native"]

    assert main(argv) == ExitCode.OK
    assert len(validations) == 1


@pytest.mark.usefixtures("no_side_channel")
def test_check_native_without_bridge_is_an_environment_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "DEFAULT_BRIDGE_PATH", str(tmp_path / "absent"))
    path = write_config(tmp_path, base_config())
    argv = ["render", "--config", str(path), "--output", str(tmp_path / "out"), "--check-native"]

    assert main(argv) == ExitCode.ENVIRONMENT
    assert "missing or not executable" in capsys.readouterr().err
    assert not (tmp_path / "out" / "exabgp.conf").exists()


@pytest.mark.usefixtures("no_side_channel", "validations")
def test_render_invalid_config_writes_nothing(tmp_path: Path) -> None:
    config = base_config()
    config["version"] = 2
    path = write_config(tmp_path, config)

    code = main(["render", "--config", str(path), "--output", str(tmp_path / "out")])

    assert code == ExitCode.CONFIG
    assert not (tmp_path / "out").exists()


@pytest.mark.usefixtures("no_side_channel", "validations")
def test_render_refusal_is_an_environment_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "other").write_text("")
    path = write_config(tmp_path, base_config())

    code = main(["render", "--config", str(path), "--output", str(tmp_path / "out")])

    assert code == ExitCode.ENVIRONMENT
    assert "not empty" in capsys.readouterr().err


@pytest.mark.usefixtures("no_side_channel")
def test_native_rejection_is_an_environment_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reject(_: Path) -> None:
        raise RenderError("ExaBGP rejected the configuration")

    monkeypatch.setattr(cli, "native_validator", lambda _bridge: reject)
    path = write_config(tmp_path, base_config())
    argv = ["render", "--config", str(path), "--output", str(tmp_path / "out"), "--check-native"]

    assert main(argv) == ExitCode.ENVIRONMENT


@pytest.mark.usefixtures("no_side_channel")
def test_schema_prints_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["schema"]) == ExitCode.OK
    assert json.loads(capsys.readouterr().out)["title"].startswith("exabgp-anycast")


@pytest.fixture
def fake_host(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    """Doctor against an empty host: no namespace, no address, no route."""
    runner = FakeRunner(lambda _: "[]")
    facts = SystemFacts((1 << 12) | (1 << 21), [Mount("/", ("master:1",), "ext4")])
    monkeypatch.setattr(cli, "SubprocessRunner", lambda: runner)
    monkeypatch.setattr(SystemFacts, "read", classmethod(lambda cls: facts))
    return runner


def _doctor_config(tmp_path: Path) -> Path:
    config = base_config()
    config["runtime"] = {"namespace_dir": str(tmp_path), "state_dir": str(tmp_path)}
    return write_config(tmp_path, config)


@pytest.mark.usefixtures("fake_host")
def test_doctor_reports_anomalies_with_exit_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["doctor", "--config", str(_doctor_config(tmp_path))]) == ExitCode.ANOMALY
    assert "ANOMALY     backend     web/ipv4" in capsys.readouterr().out


@pytest.mark.usefixtures("fake_host")
def test_doctor_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["doctor", "--config", str(_doctor_config(tmp_path)), "--json"])

    document = json.loads(capsys.readouterr().out)
    assert code == document["exit_code"] == ExitCode.ANOMALY


@pytest.mark.usefixtures("fake_host")
def test_doctor_invalid_config_is_exit_2(tmp_path: Path) -> None:
    config = base_config()
    config["version"] = 3

    assert main(["doctor", "--config", str(write_config(tmp_path, config))]) == ExitCode.CONFIG


def test_doctor_without_proc_is_exit_3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(cls: type) -> SystemFacts:
        raise OSError("no /proc")

    monkeypatch.setattr(SystemFacts, "read", classmethod(unreadable))

    assert main(["doctor", "--config", str(_doctor_config(tmp_path))]) == ExitCode.ENVIRONMENT
