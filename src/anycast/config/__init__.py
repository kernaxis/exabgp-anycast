"""Configuration: strict YAML loading, validation, inheritance and JSON Schema (ADR-0008)."""

import json
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .errors import ConfigError, ConfigIssue, issues_from_validation_error
from .model import ConfigInput
from .resolve import resolve
from .resolved import BgpSession, FamilyService, Neighbor, ResolvedConfig, Runtime, Service
from .yaml_loader import load_yaml

__all__ = [
    "BgpSession",
    "ConfigError",
    "ConfigIssue",
    "FamilyService",
    "Neighbor",
    "ResolvedConfig",
    "Runtime",
    "Service",
    "json_schema",
    "load_config",
]


def load_config(path: Path) -> ResolvedConfig:
    """Read, validate and resolve a configuration file. Raises `ConfigError`; never mutates."""
    document = load_yaml(path)
    try:
        model = ConfigInput.model_validate(document.data)
        return resolve(model)
    except ValidationError as error:
        raise ConfigError(document.locate(issues_from_validation_error(error))) from None
    except ConfigError as error:
        raise ConfigError(document.locate(list(error.issues))) from None


def json_schema() -> dict[str, Any]:
    schema = ConfigInput.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["title"] = "exabgp-anycast configuration, version 1"
    return schema


def json_schema_text() -> str:
    return json.dumps(json_schema(), indent=2, sort_keys=True) + "\n"
