"""JSON lines on stderr for `run` (SPEC §7): one object per event, UTC timestamps.

Fields come from `extra=` on each call; only the known ones are written, so a log call cannot
leak a whole configuration object by accident.
"""

import json
import logging
import sys
from datetime import UTC, datetime

FIELDS = (
    "service",
    "family",
    "event",
    "state",
    "reason",
    "duration_ms",
    "namespace",
    "version",
    "exabgp",
    "revision",
    "build_date",
)


class JsonFormatter(logging.Formatter):
    def __init__(self, site: str) -> None:
        super().__init__()
        self._site = site

    def format(self, record: logging.LogRecord) -> str:
        document: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "site": self._site,
            "message": record.getMessage(),
        }
        for name in FIELDS:
            value = record.__dict__.get(name)
            if value is not None:
                document[name] = value
        if record.exc_info:
            document["exception"] = self.formatException(record.exc_info)
        return json.dumps(document, default=str)


def configure(site: str) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter(site))
    root = logging.getLogger("anycast")
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    root.propagate = False
