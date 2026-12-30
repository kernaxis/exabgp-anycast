"""TCP: the connection is accepted."""

from ..config.checks import TcpCheck
from .base import Deadline, Endpoint, register
from .sockets import connect


@register("tcp")
def probe_tcp(check: TcpCheck, endpoint: Endpoint, deadline: Deadline) -> str:
    with connect(endpoint, check.port, deadline):
        return f"tcp/{check.port} accepted"
