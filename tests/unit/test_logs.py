"""JSON log lines: known fields only, UTC time, the site on every line."""

import json
import logging

from anycast.logs import JsonFormatter


def test_known_fields_only() -> None:
    record = logging.LogRecord("anycast", logging.WARNING, __file__, 1, "web %s", ("down",), None)
    record.service = "web"
    record.event = "withdraw"
    record.payload = "not logged"

    document = json.loads(JsonFormatter("lab").format(record))

    assert document["site"] == "lab"
    assert document["level"] == "warning"
    assert document["message"] == "web down"
    assert (document["service"], document["event"]) == ("web", "withdraw")
    assert "payload" not in document
    assert document["time"].endswith("+00:00")
