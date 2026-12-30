"""Fakes and builders for dataplane tests: no namespace, no process."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from ipaddress import ip_address

from anycast.netns.discovery import NetnsId, PinnedNamespace
from anycast.netns.iproute import Address, Interface
from anycast.system.commands import DEFAULT_TIMEOUT_SECONDS, CommandResult

NSFS_DEV = 4


def namespace(name: str, ino: int, *aliases: str) -> PinnedNamespace:
    """A pinned namespace whose descriptor is never used (fd numbers are fake)."""
    return PinnedNamespace(NetnsId(NSFS_DEV, ino), (name, *aliases), fd=1000 + ino)


def address(text: str, interface: str = "eth0", **flags: bool) -> Address:
    ip, _, prefix = text.partition("/")
    parsed = ip_address(ip)
    return Address(interface, parsed, int(prefix or parsed.max_prefixlen), **flags)


def interface(name: str, *addresses: str | Address, up: bool = True) -> Interface:
    built = tuple(item if isinstance(item, Address) else address(item, name) for item in addresses)
    return Interface(name, up, built)


@dataclass
class FakeRunner:
    """Answers commands through `respond(argv)`; records every call with its passed fds."""

    respond: Callable[[tuple[str, ...]], str | Exception]
    calls: list[tuple[tuple[str, ...], tuple[int, ...]]] = field(default_factory=list)

    def run(
        self,
        argv: Sequence[str],
        *,
        pass_fds: Sequence[int] = (),
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> CommandResult:
        command = tuple(argv)
        self.calls.append((command, tuple(pass_fds)))
        output = self.respond(command)
        if isinstance(output, Exception):
            raise output
        return CommandResult(command, 0, output, "")
