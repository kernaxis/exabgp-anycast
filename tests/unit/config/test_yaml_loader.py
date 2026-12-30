"""Strict YAML loading (T01): constructs that could change a file's meaning are refused."""

from pathlib import Path

import pytest

from anycast.config import ConfigError
from anycast.config.yaml_loader import MAX_CONFIG_BYTES, load_yaml


def _load(tmp_path: Path, text: str | bytes) -> object:
    path = tmp_path / "config.yaml"
    if isinstance(text, str):
        path.write_text(text, encoding="utf-8")
    else:
        path.write_bytes(text)
    return load_yaml(path).data


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a: 1\na: 2\n", "duplicate key 'a'"),
        ("a:\n  b: 1\n  b: 1\n", "duplicate key 'b'"),
        ("a: &x 1\nb: *x\n", "anchors are not allowed"),
        ("a: !!str 1\n", "explicit tags are not allowed"),
        ("a: !custom 1\n", "explicit tags are not allowed"),
        ("a:\n  <<: {b: 1}\n", "merge keys"),
        ("1: a\n", "mapping keys must be strings"),
        ("a: 1\n---\nb: 2\n", "expected a single document"),
        ("- a\n- b\n", "must be a YAML mapping"),
        ("", "must be a YAML mapping"),
        ("a: [1\n", "expected ',' or ']'"),
    ],
    ids=[
        "duplicate-key",
        "nested-duplicate-key",
        "anchor-alias",
        "standard-tag",
        "custom-tag",
        "merge-key",
        "non-string-key",
        "multiple-documents",
        "not-a-mapping",
        "empty",
        "syntax-error",
    ],
)
def test_refused_constructs(tmp_path: Path, text: str, expected: str) -> None:
    with pytest.raises(ConfigError, match=expected):
        _load(tmp_path, text)


def test_duplicate_key_reports_its_line(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as error:
        _load(tmp_path, "a: 1\nb: 2\na: 3\n")

    (issue,) = error.value.issues
    assert (issue.line, issue.column) == (3, 1)


def test_oversized_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="larger than"):
        _load(tmp_path, "a: " + "x" * MAX_CONFIG_BYTES + "\n")


def test_invalid_utf8_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not valid UTF-8"):
        _load(tmp_path, b"a: \xff\n")


def test_missing_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        load_yaml(tmp_path / "absent.yaml")


def test_plain_document_loads_with_positions(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("a:\n  b: [x, y]\n", encoding="utf-8")

    document = load_yaml(path)

    assert document.data == {"a": {"b": ["x", "y"]}}
    position = document.position_of(("a", "b", 1))
    assert position is not None
    assert position.line == 2
    # An unknown path falls back to its closest known ancestor.
    assert document.position_of(("a", "missing")) == document.position_of(("a",))


def test_dates_are_not_implicit_timestamps(tmp_path: Path) -> None:
    assert _load(tmp_path, "a: 2026-13-01\nb: 2026-01-01\n") == {
        "a": "2026-13-01",
        "b": "2026-01-01",
    }
