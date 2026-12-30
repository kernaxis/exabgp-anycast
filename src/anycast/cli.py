"""Declarative anycast controller built on ExaBGP.

`validate` and `render` are static: they read the configuration, write at most into the render
output directory, and never touch the network. `doctor` reads the live state and changes nothing.
`run` drives ExaBGP and the dataplane until it is stopped.
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from anycast.buildinfo import build_info
from anycast.config import ConfigError, ResolvedConfig, json_schema_text, load_config
from anycast.doctor import SystemFacts, run_doctor
from anycast.exitcodes import ExitCode
from anycast.logs import configure as configure_logs
from anycast.render import DEFAULT_BRIDGE_PATH, RenderError, native_validator, render_to
from anycast.supervisor import EXABGP_USER, RunOptions, run
from anycast.system.commands import SubprocessRunner


class _PrintVersion(argparse.Action):
    """argparse's own version action reflows text: these lines must stay lines."""

    def __call__(self, parser: argparse.ArgumentParser, *args: object, **kwargs: object) -> None:
        print(build_info().text())
        parser.exit()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="anycast", description=__doc__)
    parser.add_argument(
        "--version",
        action=_PrintVersion,
        nargs=0,
        help="show the versions, source revision and date of this build, and exit",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    validate = commands.add_parser("validate", help="check a configuration file")
    validate.add_argument("--config", type=Path, required=True, metavar="PATH")

    render = commands.add_parser("render", help="generate the ExaBGP and runtime files")
    render.add_argument("--config", type=Path, required=True, metavar="PATH")
    render.add_argument("--output", type=Path, required=True, metavar="DIR")
    render.add_argument(
        "--check-native",
        action="store_true",
        help="also have ExaBGP parse the result and check the bridge program is installed",
    )

    doctor = commands.add_parser("doctor", help="compare the live state with a configuration")
    doctor.add_argument("--config", type=Path, required=True, metavar="PATH")
    doctor.add_argument("--json", action="store_true", help="print the report as JSON")

    run_command = commands.add_parser("run", help="run the controller (in the image)")
    run_command.add_argument("--config", type=Path, required=True, metavar="PATH")
    run_command.add_argument(
        "--exabgp-user",
        default=EXABGP_USER,
        metavar="NAME",
        help=f"user ExaBGP drops to (default: {EXABGP_USER})",
    )
    run_command.add_argument(
        "--bridge",
        default=DEFAULT_BRIDGE_PATH,
        metavar="PATH",
        help=f"bridge program ExaBGP runs (default: {DEFAULT_BRIDGE_PATH})",
    )

    commands.add_parser("schema", help="print the configuration JSON Schema")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "schema":
        sys.stdout.write(json_schema_text())
        return ExitCode.OK
    try:
        config = load_config(args.config)
    except ConfigError as error:
        _report(f"{args.config}: invalid configuration", error.issues)
        return ExitCode.CONFIG
    if args.command == "run":
        configure_logs(config.site)
        return run(config, RunOptions(exabgp_user=args.exabgp_user, bridge_path=args.bridge))
    if args.command == "doctor":
        return _doctor(config, as_json=args.json)
    if args.command == "render":
        return _render(config, args.output, check_native=args.check_native)
    active = sum(1 for _ in config.active_families())
    print(f"{args.config}: OK, site {config.site}, {active} active service families")
    return ExitCode.OK


def _render(config: ResolvedConfig, output: Path, *, check_native: bool) -> int:
    validate = native_validator(DEFAULT_BRIDGE_PATH) if check_native else None
    try:
        render_to(config, output, validate=validate)
    except RenderError as error:
        _report(f"render failed: {error}")
        return ExitCode.ENVIRONMENT
    print(f"rendered site {config.site} into {output}")
    return ExitCode.OK


def _doctor(config: ResolvedConfig, *, as_json: bool) -> int:
    try:
        facts = SystemFacts.read()
    except (OSError, ValueError) as error:
        _report(f"doctor: cannot read /proc: {error}")
        return ExitCode.ENVIRONMENT
    report = run_doctor(config, SubprocessRunner(), facts)
    sys.stdout.write(report.to_json() if as_json else report.to_text())
    return report.exit_code


def _report(headline: str, details: Sequence[object] = ()) -> None:
    print(headline, file=sys.stderr)
    for detail in details:
        print(f"  {detail}", file=sys.stderr)
