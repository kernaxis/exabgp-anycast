"""Polling helper: every wait in the lab has an explicit deadline and a description."""

import time
from collections.abc import Callable


def wait_until[T](
    probe: Callable[[], T | None],
    *,
    what: str,
    timeout: float,
    interval: float = 0.2,
) -> T:
    """Return the first truthy value of ``probe()``, or fail after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        value = probe()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(interval)
