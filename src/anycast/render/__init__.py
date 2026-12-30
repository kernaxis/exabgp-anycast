"""Deterministic rendering of the resolved configuration into the files ExaBGP and the controller
read at start-up (ADR-0008). Rendering mutates nothing outside the output directory."""

from pathlib import Path

from ..config import ResolvedConfig
from .exabgp_conf import render_exabgp_conf
from .output import EXABGP_CONF, NativeValidator, RenderError, native_validator, write_rendered
from .runtime_json import render_runtime_json

__all__ = ["DEFAULT_BRIDGE_PATH", "RenderError", "native_validator", "render", "render_to"]

# Installed by the image (PR7). Rendering only writes this path; checking that it exists is the
# job of native validation, so `render` works on any machine.
DEFAULT_BRIDGE_PATH = "/usr/local/bin/anycast-bgp-bridge"
RUNTIME_JSON = "runtime.json"


def render(config: ResolvedConfig, bridge_path: str = DEFAULT_BRIDGE_PATH) -> dict[str, str]:
    return {
        EXABGP_CONF: render_exabgp_conf(config, bridge_path),
        RUNTIME_JSON: render_runtime_json(config),
    }


def render_to(
    config: ResolvedConfig,
    output: Path,
    *,
    bridge_path: str = DEFAULT_BRIDGE_PATH,
    validate: NativeValidator | None = None,
) -> None:
    """Render into `output`; `validate`, when given, must accept the staged files first."""
    write_rendered(render(config, bridge_path), output, validate)
