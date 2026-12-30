import time

import pytest

from anycast.system.commands import MAX_OUTPUT_BYTES, CommandError, SubprocessRunner


def test_successful_command_returns_its_output() -> None:
    result = SubprocessRunner().run(["printf", "hello"])

    assert (result.returncode, result.stdout) == (0, "hello")


def test_failing_command_raises_with_stderr() -> None:
    with pytest.raises(CommandError, match="boom"):
        SubprocessRunner().run(["sh", "-c", "echo boom >&2; exit 3"])


def test_timeout_raises() -> None:
    with pytest.raises(CommandError, match="timed out"):
        SubprocessRunner().run(["sleep", "5"], timeout=0.2)


def test_missing_program_raises() -> None:
    with pytest.raises(CommandError, match="No such file"):
        SubprocessRunner().run(["/nonexistent/program"])


def test_oversized_output_is_cut_short() -> None:
    with pytest.raises(CommandError, match="output larger than"):
        SubprocessRunner().run(["head", "-c", str(MAX_OUTPUT_BYTES + 1), "/dev/zero"])


def test_endless_output_is_stopped_by_the_bound_not_the_timeout() -> None:
    start = time.monotonic()

    with pytest.raises(CommandError, match="output larger than"):
        SubprocessRunner().run(["cat", "/dev/zero"], timeout=30)

    assert time.monotonic() - start < 10


def test_stderr_is_kept_on_success() -> None:
    result = SubprocessRunner().run(["sh", "-c", "echo out; echo err >&2"])

    assert (result.stdout, result.stderr) == ("out\n", "err\n")
