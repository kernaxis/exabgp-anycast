"""Configuration errors carrying every problem found, each with the path of the offending field."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from pydantic import ValidationError

type FieldPath = tuple[str | int, ...]


@dataclass(frozen=True)
class ConfigIssue:
    path: FieldPath
    message: str
    line: int | None = None
    column: int | None = None

    def __str__(self) -> str:
        location = ".".join(str(part) for part in self.path) or "<document>"
        if self.line is not None:
            location += f" (line {self.line}, column {self.column})"
        return f"{location}: {self.message}"


class ConfigError(Exception):
    """Raised when a configuration file cannot be accepted. Nothing has been mutated."""

    def __init__(self, issues: Sequence[ConfigIssue]) -> None:
        if not issues:
            raise ValueError("ConfigError needs at least one issue")
        self.issues = tuple(issues)
        super().__init__("\n".join(str(issue) for issue in self.issues))

    @classmethod
    def single(cls, message: str, path: FieldPath = ()) -> "ConfigError":
        return cls([ConfigIssue(path, message)])


class IssueCollector:
    """Accumulates semantic issues so one run reports all of them, not only the first."""

    def __init__(self) -> None:
        self._issues: list[ConfigIssue] = []

    def add(self, path: FieldPath, message: str) -> None:
        self._issues.append(ConfigIssue(path, message))

    @property
    def count(self) -> int:
        return len(self._issues)

    def extend(self, issues: Iterable[ConfigIssue]) -> None:
        self._issues.extend(issues)

    def raise_if_any(self) -> None:
        if self._issues:
            raise ConfigError(self._issues)


def issues_from_validation_error(
    error: ValidationError, prefix: FieldPath = ()
) -> list[ConfigIssue]:
    issues = []
    for detail in error.errors(include_url=False):
        path = (*prefix, *(part for part in detail["loc"] if part != "[key]"))
        message = detail["msg"].removeprefix("Value error, ")
        if detail["type"] == "extra_forbidden":
            message = "unknown field"
        issues.append(ConfigIssue(path, message))
    return issues
