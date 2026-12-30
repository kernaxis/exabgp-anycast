"""Run a function inside a pinned network namespace (ADR-0007).

`setns` only moves the calling thread: a short-lived thread enters the namespace, runs the function
and exits, so no other thread ever leaves the controller's namespace. Probes use it to create
sockets there; discovery uses it to identify namespaces on kernels without NS_GET_NSTYPE.
"""

import os
import threading
from collections.abc import Callable


def call_in_namespace[T](fd: int, function: Callable[[], T]) -> T:
    """`function()` run in the network namespace `fd`; its exception, or setns's, is re-raised."""
    outcome: list[tuple[bool, object]] = []

    def enter_and_call() -> None:
        try:
            os.setns(fd, os.CLONE_NEWNET)
            outcome.append((True, function()))
        except BaseException as exc:  # handed to the caller's thread
            outcome.append((False, exc))

    worker = threading.Thread(target=enter_and_call, name="netns", daemon=True)
    worker.start()
    worker.join()
    ((ok, value),) = outcome
    if not ok:
        raise value  # type: ignore[misc]  # a BaseException, stored by enter_and_call
    return value  # type: ignore[return-value]  # function's result
