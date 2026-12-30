"""Running external programs: argv only, never a shell, always a timeout and an output bound.

`CommandRunner` is the seam tests replace with a fake (architecture.md, "Interfaces de test").
"""

import os
import selectors
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import IO, Protocol, cast

DEFAULT_TIMEOUT_SECONDS = 5.0
# `ip -j` output for a few dozen interfaces or routes is a few KiB; anything near this is abnormal.
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
_READ_SIZE = 64 * 1024


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


class CommandError(Exception):
    """The command could not run, timed out, failed, or produced an oversized output."""


class CommandRunner(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        pass_fds: Sequence[int] = (),
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> CommandResult:
        """Run `argv` and return its result if it exited 0; raise `CommandError` otherwise."""
        ...


class SubprocessRunner:
    def run(
        self,
        argv: Sequence[str],
        *,
        pass_fds: Sequence[int] = (),
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> CommandResult:
        command = tuple(argv)
        deadline = time.monotonic() + timeout
        try:
            process = subprocess.Popen(  # noqa: S603 - argv from code, no shell
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=tuple(pass_fds),
            )
        except OSError as exc:
            raise CommandError(f"{command[0]}: {exc}") from None
        with process:
            try:
                stdout, stderr = _read_bounded(process, deadline)
                returncode = process.wait(timeout=max(deadline - time.monotonic(), 0))
            except (CommandError, subprocess.TimeoutExpired) as exc:
                process.kill()  # the context manager then reaps it
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise CommandError(f"{command[0]}: timed out after {timeout}s") from None
                raise CommandError(f"{command[0]}: {exc}") from None
        out = stdout.decode("utf-8", errors="replace")
        err = stderr.decode("utf-8", errors="replace")
        if returncode != 0:
            detail = err.strip().splitlines()[-1:] or [f"exit code {returncode}"]
            raise CommandError(f"{' '.join(command)}: {detail[0]}")
        return CommandResult(command, returncode, out, err)


def _read_bounded(process: subprocess.Popen[bytes], deadline: float) -> tuple[bytes, bytes]:
    """Read stdout and stderr together until both close, failing as soon as the combined size
    passes MAX_OUTPUT_BYTES or the deadline passes: memory stays bounded whatever the child does."""
    # Both are pipes: the caller created the process with stdout=PIPE and stderr=PIPE.
    out_fd = cast(IO[bytes], process.stdout).fileno()
    err_fd = cast(IO[bytes], process.stderr).fileno()
    chunks: dict[int, list[bytes]] = {out_fd: [], err_fd: []}
    total = 0
    with selectors.DefaultSelector() as selector:
        for fd in chunks:
            selector.register(fd, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, 0)
            for key, _ in selector.select(remaining):
                data = os.read(key.fd, _READ_SIZE)
                if not data:
                    selector.unregister(key.fd)
                    continue
                total += len(data)
                if total > MAX_OUTPUT_BYTES:
                    raise CommandError(f"output larger than {MAX_OUTPUT_BYTES} bytes")
                chunks[key.fd].append(data)
    return b"".join(chunks[out_fd]), b"".join(chunks[err_fd])
