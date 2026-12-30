"""Constrained scalar types shared by the input models.

Addresses are parsed with `ipaddress` from strings only (never from integers) and kept as address
objects, so every later comparison is between normalized values, never between strings.
"""

import re
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Annotated, Literal

from pydantic import AfterValidator, BeforeValidator, Field

type Family = Literal["ipv4", "ipv6"]
FAMILIES: tuple[Family, ...] = ("ipv4", "ipv6")

type IPAddress = IPv4Address | IPv6Address

NAME_PATTERN = r"^[a-z][a-z0-9_-]{0,62}$"
Name = Annotated[str, Field(pattern=NAME_PATTERN)]

# 0 and 4294967295 are excluded by the range. 23456 is AS_TRANS (RFC 6793), 65535 is reserved
# (RFC 7300): neither can identify a real speaker.
_RESERVED_ASNS = frozenset({23456, 65535})


def _check_asn(value: int) -> int:
    if value in _RESERVED_ASNS:
        raise ValueError(f"AS {value} is reserved")
    return value


Asn = Annotated[int, Field(ge=1, le=4294967294), AfterValidator(_check_asn)]
Port = Annotated[int, Field(ge=1, le=65535)]
Count = Annotated[int, Field(ge=1, le=100)]
Med = Annotated[int, Field(ge=0, le=4294967295)]


def _check_hold_time(value: int) -> int:
    if value in (1, 2):
        raise ValueError("hold_time must be 0 or at least 3 seconds (RFC 4271)")
    return value


HoldTime = Annotated[int, Field(ge=0, le=65535), AfterValidator(_check_hold_time)]


Seconds = Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)]
DrainSeconds = Annotated[float, Field(ge=0, le=300, allow_inf_nan=False)]

# Route protocol numbers defined by linux/rtnetlink.h, or used by known routing daemons.
_RESERVED_ROUTE_PROTOCOLS = frozenset({*range(19), 42, 99, *range(186, 193)})


def _check_route_protocol(value: int) -> int:
    if value in _RESERVED_ROUTE_PROTOCOLS:
        raise ValueError(f"route protocol {value} is reserved by the kernel or a routing daemon")
    return value


RouteProtocol = Annotated[int, Field(ge=0, le=255), AfterValidator(_check_route_protocol)]


def parse_address(value: object) -> IPAddress:
    if not isinstance(value, str):
        raise ValueError("must be an IP address written as a string")  # ipaddress accepts ints
    try:
        address = ip_address(value)
    except ValueError:
        raise ValueError(f"'{value}' is not a valid IP address") from None
    if isinstance(address, IPv6Address) and address.scope_id is not None:
        raise ValueError("scoped IPv6 addresses are not allowed")
    return address


IPv4 = Annotated[IPv4Address, BeforeValidator(parse_address)]
AnyIP = Annotated[IPv4Address | IPv6Address, BeforeValidator(parse_address)]

# Paths end up in the ExaBGP `run` line and in argv: keep them to a shell-inert alphabet.
_SAFE_PATH = re.compile(r"^/[A-Za-z0-9._/-]*$")


def check_safe_path(value: str) -> str:
    if not _SAFE_PATH.fullmatch(value):
        raise ValueError("must be an absolute path made of letters, digits, '.', '_', '-', '/'")
    if any(part in (".", "..") for part in value.split("/")):
        raise ValueError("must not contain '.' or '..' segments")
    return value.rstrip("/") or "/"


SafePath = Annotated[str, Field(max_length=200), AfterValidator(check_safe_path)]


def _check_no_control(value: str) -> str:
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise ValueError("must not contain control characters")
    return value


PrintableText = Annotated[
    str, Field(min_length=1, max_length=255), AfterValidator(_check_no_control)
]


def family_of(address: IPAddress) -> Family:
    return "ipv4" if address.version == 4 else "ipv6"
