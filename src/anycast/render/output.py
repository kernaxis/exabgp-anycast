"""Write rendered files: staged, optionally validated by ExaBGP, then moved in place one at a time.

`render` only ever writes into a directory it manages, marked by a sentinel file, so a mistyped
`--output` cannot overwrite unrelated files. Each file is replaced atomically (`os.replace`); the
set is not, which is acceptable because the controller reads it only at start-up.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

SENTINEL = ".anycast-managed"
EXABGP_CONF = "exabgp.conf"
_VALIDATION_TIMEOUT_SECONDS = 60

type NativeValidator = Callable[[Path], None]


class RenderError(Exception):
    """The output could not be written or ExaBGP rejected it. The previous output is untouched."""


def native_validator(bridge_path: str) -> NativeValidator:
    """Check against the runtime: the bridge is installed and ExaBGP accepts the file.

    Optional for `render` (an operator inspects output anywhere); mandatory before `run` starts.
    """

    def validate(conf: Path) -> None:
        bridge = Path(bridge_path)
        if not bridge.is_file() or not os.access(bridge, os.X_OK):
            raise RenderError(
                f"bridge program {bridge_path} is missing or not executable: native validation "
                "needs the runtime environment (the controller image)"
            )
        exabgp_validate(conf)

    return validate


def exabgp_validate(conf: Path) -> None:
    """Run ExaBGP's own parser on the file (`exabgp validate`, checked on 5.0.15)."""
    command = [sys.executable, "-m", "exabgp", "validate", str(conf)]
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell
            command,
            capture_output=True,
            text=True,
            timeout=_VALIDATION_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RenderError(f"cannot run ExaBGP validation: {exc}") from None
    if result.returncode != 0:
        details = (result.stdout + result.stderr).strip().splitlines()[-5:]
        raise RenderError("ExaBGP rejected the configuration:\n" + "\n".join(details))


def write_rendered(
    files: Mapping[str, str], output: Path, validate: NativeValidator | None = None
) -> None:
    if EXABGP_CONF not in files:
        raise ValueError(f"{EXABGP_CONF} is missing from the rendered files")
    try:
        _claim_output_dir(output)
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=output))
    except OSError as exc:
        raise RenderError(f"cannot prepare {output}: {exc.strerror}") from None
    try:
        for name, content in sorted(files.items()):
            _write_private(staging / name, content)
        if validate is not None:
            validate(staging / EXABGP_CONF)
        for name in sorted(files):
            os.replace(staging / name, output / name)
    except OSError as exc:
        raise RenderError(f"cannot write into {output}: {exc.strerror}") from None
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _claim_output_dir(output: Path) -> None:
    if output.is_symlink():
        raise RenderError(f"{output} is a symbolic link; refusing to write through it")
    if not output.exists():
        output.mkdir(mode=0o700, parents=True)
    elif not output.is_dir():
        raise RenderError(f"{output} exists and is not a directory")
    elif not (output / SENTINEL).is_file() and any(output.iterdir()):
        raise RenderError(
            f"{output} is not empty and was not created by anycast render ({SENTINEL} missing)"
        )
    _write_private(output / SENTINEL, "Managed by `anycast render`; files here are overwritten.\n")


def _write_private(path: Path, content: str) -> None:
    """Create or truncate with mode 0600; never follow a symbolic link at the destination."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)  # an existing file keeps its mode otherwise
        stream.write(content)
