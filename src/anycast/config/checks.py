"""Resolved healthchecks: the merged `healthcheck` objects, validated against their scheme.

A merged object only accepts the fields of its own scheme: `path` on a TCP check is an error, not
something silently ignored.
"""

import re
from ipaddress import IPv4Address, IPv6Address
from typing import Annotated, Literal, Self

import dns.exception
import dns.name
import dns.rdata
import dns.rdataclass
from pydantic import AfterValidator, BaseModel, ConfigDict, model_validator

from .model import DnsRcode, DnsType, StatusCode
from .types import Count, IPAddress, Port, PrintableText, SafePath, Seconds, parse_address

_LABEL = re.compile(r"^(?!-)[A-Za-z0-9_-]{1,63}(?<!-)$")


def _normalize_fqdn(name: str) -> str:
    absolute = name.rstrip(".")
    if not absolute or len(absolute) > 253:
        raise ValueError("dns.name must be a domain name of 1 to 253 characters")
    labels = absolute.split(".")
    if not all(_LABEL.fullmatch(label) for label in labels):
        raise ValueError(f"dns.name '{name}' is not a valid domain name")
    return absolute.lower() + "."


def dns_record(record_type: str, text: str) -> dns.rdata.Rdata:
    """A record in presentation format as DNS data: names absolute, compared case-insensitively.

    Raises dns.exception.SyntaxError (a ValueError) for text that is not a valid record.
    """
    return dns.rdata.from_text(
        dns.rdataclass.IN, record_type, text, origin=dns.name.root, relativize=False
    )


def _normalize_answer(value: object, record_type: str) -> object:
    if record_type in ("A", "AAAA"):
        return _normalize_address_answer(value, record_type)
    try:
        if not isinstance(value, str):
            raise ValueError("not a string")
        return dns_record(record_type, value).to_text()
    except (ValueError, dns.exception.DNSException):
        raise ValueError(
            f"expected_answers entry '{value}' is not a valid {record_type} value"
        ) from None


def _normalize_address_answer(value: object, record_type: str) -> object:
    address: IPAddress | None
    try:
        address = parse_address(value)
    except ValueError:
        address = None
    expected = IPv4Address if record_type == "A" else IPv6Address
    if not isinstance(address, expected):
        raise ValueError(f"expected_answers entry '{value}' is not a valid {record_type} value")
    return str(address)


def _check_request(host: str, path: str) -> None:
    """The HTTP request line and Host header are ASCII: a non-ASCII value cannot be sent as is."""
    if not path.startswith("/"):
        raise ValueError("path must start with '/'")
    if not path.isascii():
        raise ValueError("path must be ASCII (percent-encode other characters, e.g. %C3%A9)")
    if not host.isascii():
        raise ValueError("host must be ASCII (use the IDNA form, e.g. xn--caf-dma.test)")


class _Resolved(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Timing(_Resolved):
    """Probe cadence. Defaults are documented in the configuration specification."""

    interval: Seconds = 5.0
    fast_interval: Seconds = 1.0
    cycle_timeout: Seconds = 4.0
    probe_timeout: Seconds = 3.0
    rise: Count = 2
    fall: Count = 2

    @model_validator(mode="after")
    def _check_budget(self) -> Self:
        if not self.probe_timeout < self.cycle_timeout < self.interval:
            raise ValueError("timeouts must satisfy probe_timeout < cycle_timeout < interval")
        if self.fast_interval > self.interval:
            raise ValueError("fast_interval must not exceed interval")
        return self


class ExpectedStatus(_Resolved):
    min: StatusCode = 200
    max: StatusCode = 399

    @model_validator(mode="after")
    def _check_order(self) -> Self:
        if self.min > self.max:
            raise ValueError("expected_status.min must not exceed expected_status.max")
        return self


class TcpCheck(Timing):
    scheme: Literal["tcp"]
    port: Port


class HttpCheck(Timing):
    scheme: Literal["http"]
    port: Port
    host: PrintableText
    path: PrintableText = "/"
    expected_status: ExpectedStatus = ExpectedStatus()

    @model_validator(mode="after")
    def _check_path(self) -> Self:
        _check_request(self.host, self.path)
        return self


class HttpsCheck(Timing):
    scheme: Literal["https"]
    port: Port
    host: PrintableText
    path: PrintableText = "/"
    expected_status: ExpectedStatus = ExpectedStatus()
    verify_tls: bool = True
    ca_file: SafePath | None = None

    @model_validator(mode="after")
    def _check_fields(self) -> Self:
        _check_request(self.host, self.path)
        if self.ca_file is not None and not self.verify_tls:
            raise ValueError("ca_file is meaningless when verify_tls is false")
        return self


class DnsQuery(_Resolved):
    name: Annotated[PrintableText, AfterValidator(_normalize_fqdn)]
    type: DnsType = "A"
    transport: Literal["udp", "tcp"] = "udp"
    fallback_tcp: bool = True
    expected_rcode: DnsRcode = "NOERROR"
    # Absent: a NOERROR answer must carry a non-empty RRset for the name and type (ADR-0007).
    expected_answers: tuple[PrintableText, ...] | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_answers(cls, data: object) -> object:
        """Keep answers as a tuple, each record checked and in canonical presentation form."""
        if not isinstance(data, dict) or not isinstance(data.get("expected_answers"), list):
            return data
        answers = data["expected_answers"]
        record_type = data.get("type", "A")
        if isinstance(record_type, str):
            answers = [_normalize_answer(value, record_type) for value in answers]
        return {**data, "expected_answers": tuple(answers)}


class DnsCheck(Timing):
    scheme: Literal["dns"]
    port: Port = 53
    dns: DnsQuery


type Healthcheck = TcpCheck | HttpCheck | HttpsCheck | DnsCheck

CHECK_MODELS: dict[str, type[TcpCheck | HttpCheck | HttpsCheck | DnsCheck]] = {
    "tcp": TcpCheck,
    "http": HttpCheck,
    "https": HttpsCheck,
    "dns": DnsCheck,
}
