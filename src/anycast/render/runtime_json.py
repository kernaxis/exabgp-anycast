"""`runtime.json`: the resolved configuration in canonical JSON.

Every inherited value is spelled out and every address normalized, so two configurations that mean
the same thing render to the same bytes. Operators diff it to compare a site with its baseline.
"""

import dataclasses
import json
from ipaddress import IPv4Address, IPv6Address
from typing import Any

from pydantic import BaseModel

from ..config import ResolvedConfig

FORMAT_VERSION = 1


def render_runtime_json(config: ResolvedConfig) -> str:
    document = {"format": FORMAT_VERSION, **_jsonable(config)}
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


def _jsonable(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _jsonable(getattr(value, field.name)) for field in dataclasses.fields(value)
        }
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, IPv4Address | IPv6Address):
        return str(value)
    if isinstance(value, tuple | list):
        return [_jsonable(item) for item in value]
    return value
