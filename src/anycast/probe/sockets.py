"""Sockets created inside a network namespace, with every wait bounded by a deadline.

A socket belongs to the namespace it was created in: it is created inside the pinned namespace,
then used from the controller's own (ADR-0007, proven by E19).
"""

import socket

from ..netns.enter import call_in_namespace
from .base import Deadline, Endpoint


def open_socket(endpoint: Endpoint, kind: socket.SocketKind) -> socket.socket:
    family = socket.AF_INET if endpoint.ip.version == 4 else socket.AF_INET6
    namespace = endpoint.namespace
    if namespace is None:
        return socket.socket(family, kind)
    return call_in_namespace(namespace.fd, lambda: socket.socket(family, kind))


def connect(endpoint: Endpoint, port: int, deadline: Deadline) -> socket.socket:
    """A TCP connection to `endpoint` on `port`, opened within the deadline."""
    sock = open_socket(endpoint, socket.SOCK_STREAM)
    try:
        sock.settimeout(deadline.remaining())
        sock.connect((str(endpoint.ip), port))
    except BaseException:
        sock.close()
        raise
    return sock


def receive_until(sock: socket.socket, marker: bytes, limit: int, deadline: Deadline) -> bytes:
    """Read until `marker`, end of stream or `limit` bytes, whichever comes first."""
    data = b""
    while marker not in data and len(data) < limit:
        sock.settimeout(deadline.remaining())
        chunk = sock.recv(limit - len(data))
        if not chunk:
            break
        data += chunk
    return data
