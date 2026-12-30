"""The published JSON Schema is current, and every shipped example is a valid configuration."""

import json
from pathlib import Path

import pytest

from anycast.config import json_schema_text, load_config

from ..golden import EXAMPLES_DIR, REPO_ROOT, assert_matches_golden

EXAMPLES = sorted(EXAMPLES_DIR.glob("*.yaml"))


def test_schema_file_is_current() -> None:
    assert_matches_golden(REPO_ROOT / "schema" / "config-v1.schema.json", json_schema_text())


def test_schema_refuses_unknown_fields_and_null_overrides() -> None:
    schema = json.loads(json_schema_text())
    family = schema["$defs"]["FamilyInput"]

    assert schema["additionalProperties"] is False
    assert family["additionalProperties"] is False
    assert family["properties"]["vip_target"] == {"$ref": "#/$defs/VipTarget"}
    assert {"type": "null"} in family["properties"]["med"]["anyOf"]


def test_there_are_three_examples() -> None:
    assert [path.stem for path in EXAMPLES] == [
        "external-container",
        "external-single",
        "managed-host",
    ]


@pytest.mark.parametrize("example", EXAMPLES, ids=[path.stem for path in EXAMPLES])
def test_example_is_valid(example: Path) -> None:
    load_config(example)
