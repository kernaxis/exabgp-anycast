"""Strict YAML loading: one plain document, no duplicate keys, anchors, aliases, tags or merge keys.

Each refused construct is valid YAML that could make the file mean something other than what it
reads as (a silently overridden key, a value pulled in from elsewhere). The loader keeps the
position of every node, so later validation errors can point at a line.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from .errors import ConfigError, ConfigIssue, FieldPath

MAX_CONFIG_BYTES = 64 * 1024

_MERGE_TAG = "tag:yaml.org,2002:merge"
_TIMESTAMP_TAG = "tag:yaml.org,2002:timestamp"


@dataclass(frozen=True)
class Position:
    line: int
    column: int


@dataclass(frozen=True)
class YamlDocument:
    data: Any
    positions: dict[FieldPath, Position]

    def position_of(self, path: FieldPath) -> Position | None:
        """Position of the field, or of its closest ancestor present in the file."""
        for length in range(len(path), -1, -1):
            position = self.positions.get(path[:length])
            if position is not None:
                return position
        return None

    def locate(self, issues: list[ConfigIssue]) -> list[ConfigIssue]:
        located = []
        for issue in issues:
            position = self.position_of(issue.path)
            if position is None:
                located.append(issue)
            else:
                located.append(
                    ConfigIssue(issue.path, issue.message, position.line, position.column)
                )
        return located


class _StrictLoader(yaml.SafeLoader):
    # No implicit timestamps: the contract has no dates, and PyYAML's timestamp constructor raises
    # a bare ValueError on values such as 2026-13-01. Such values stay strings for the model.
    yaml_implicit_resolvers = {  # noqa: RUF012 - PyYAML reads this class-level table
        first: [(tag, regexp) for tag, regexp in resolvers if tag != _TIMESTAMP_TAG]
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            if key_node.tag == _MERGE_TAG:
                raise _error("merge keys ('<<') are not allowed", key_node)
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise _error("mapping keys must be strings", key_node)
            if key in seen:
                raise _error(f"duplicate key '{key}'", key_node)
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _error(message: str, node: Node) -> ConfigError:
    return _located_error(message, node.start_mark)


def _located_error(message: str, mark: Any) -> ConfigError:
    """`mark` is a PyYAML Mark (pure-Python or libyaml flavour): both carry 0-based line/column."""
    if mark is None:
        return ConfigError.single(message)
    return ConfigError([ConfigIssue((), message, mark.line + 1, mark.column + 1)])


def load_yaml(path: Path) -> YamlDocument:
    text = _read_bounded_utf8(path)
    try:
        _reject_indirection(text)
        loader = _StrictLoader(text)
        try:
            node = loader.get_single_node()
            data = loader.construct_document(node) if node is not None else None
        finally:
            loader.dispose()
    except yaml.MarkedYAMLError as exc:
        raise _from_yaml_error(exc) from None
    except yaml.YAMLError as exc:
        raise ConfigError.single(f"invalid YAML: {exc}") from None

    if node is None or not isinstance(data, dict):
        raise ConfigError.single("the configuration must be a YAML mapping")
    positions: dict[FieldPath, Position] = {}
    _index_positions(node, (), positions)
    return YamlDocument(data, positions)


def _read_bounded_utf8(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        raise ConfigError.single(f"cannot read {path}: {exc.strerror}") from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise ConfigError.single(f"file is larger than {MAX_CONFIG_BYTES} bytes")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ConfigError.single(f"file is not valid UTF-8 (byte offset {exc.start})") from None


def _reject_indirection(text: str) -> None:
    """Refuse anchors, aliases and explicit tags at the event level, before any construction."""
    for event in yaml.parse(text, Loader=yaml.SafeLoader):
        if isinstance(event, yaml.AliasEvent):
            raise _located_error("aliases are not allowed", event.start_mark)
        if getattr(event, "anchor", None) is not None:
            raise _located_error("anchors are not allowed", event.start_mark)
        if getattr(event, "tag", None) is not None:
            raise _located_error("explicit tags are not allowed", event.start_mark)


def _from_yaml_error(exc: yaml.MarkedYAMLError) -> ConfigError:
    message = ", ".join(part for part in (exc.context, exc.problem) if part) or "invalid YAML"
    return _located_error(message, exc.problem_mark or exc.context_mark)


def _index_positions(node: Node, path: FieldPath, positions: dict[FieldPath, Position]) -> None:
    positions[path] = Position(node.start_mark.line + 1, node.start_mark.column + 1)
    if isinstance(node, MappingNode):
        for key_node, value_node in node.value:
            if isinstance(key_node, ScalarNode):
                child = (*path, key_node.value)
                _index_positions(value_node, child, positions)
                # Point at the key rather than the value: it is where a reader looks first.
                positions[child] = Position(
                    key_node.start_mark.line + 1, key_node.start_mark.column + 1
                )
    elif isinstance(node, SequenceNode):
        for index, item in enumerate(node.value):
            _index_positions(item, (*path, index), positions)
