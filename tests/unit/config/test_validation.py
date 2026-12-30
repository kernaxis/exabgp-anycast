"""Validation table (T01): each mutation of a valid configuration is refused at the right field."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from anycast.config import ConfigError, load_config

from ..factory import base_config, write_config

type Mutation = Callable[[dict[str, Any]], None]


def _set(path: str, value: Any) -> Mutation:
    """Set a dotted path; numeric segments index lists."""

    def mutate(config: dict[str, Any]) -> None:
        *parents, last = path.split(".")
        node: Any = config
        for part in parents:
            node = node[int(part)] if isinstance(node, list) else node[part]
        node[last] = value

    return mutate


def _delete(path: str) -> Mutation:
    def mutate(config: dict[str, Any]) -> None:
        *parents, last = path.split(".")
        node: Any = config
        for part in parents:
            node = node[part]
        del node[last]

    return mutate


def _add_service(name: str, service: dict[str, Any]) -> Mutation:
    return _set(f"services.{name}", service)


def _v4_service(vip: str, backend: str, **extra: Any) -> dict[str, Any]:
    family = {"vip": vip, "backend": backend, "next_hop": "backend"}
    return {"healthcheck": {"scheme": "tcp", "port": 53}, "ipv4": family, **extra}


WEB4 = "services.web.ipv4"
WEB6 = "services.web.ipv6"
HC = "services.web.healthcheck"

CASES: list[tuple[str, Mutation, str, str]] = [
    # Shape and scalar types
    ("unknown-top-level-key", _set("extra", 1), "extra", "unknown field"),
    ("unknown-nested-key", _set(f"{WEB4}.weight", 1), f"{WEB4}.weight", "unknown field"),
    ("version-2", _set("version", 2), "version", "Input should be 1"),
    ("version-as-string", _set("version", "1"), "version", "Input should be 1"),
    ("site-uppercase", _set("site", "Lab"), "site", "should match pattern"),
    (
        "service-name-invalid",
        _add_service("Bad", _v4_service("10.200.100.40", "10.200.59.40")),
        "services.Bad",
        "should match pattern",
    ),
    ("hold-time-1", _set("bgp.hold_time", 2), "bgp.hold_time", "0 or at least 3"),
    ("hold-time-string", _set("bgp.hold_time", "30"), "bgp.hold_time", "valid integer"),
    ("asn-as-trans", _set("bgp.local_as", 23456), "bgp.local_as", "reserved"),
    ("asn-zero", _set("bgp.neighbors.0.peer_as", 0), "bgp.neighbors.0.peer_as", "greater than"),
    ("port-zero", _set(f"{HC}.port", 0), f"{HC}.port", "greater than or equal to 1"),
    ("port-too-large", _set(f"{HC}.port", 65536), f"{HC}.port", "less than or equal"),
    ("port-bool", _set(f"{HC}.port", True), f"{HC}.port", "valid integer"),
    ("med-negative", _set("defaults.med", -1), "defaults.med", "greater than or equal to 0"),
    ("med-too-large", _set(f"{WEB4}.med", 2**32), f"{WEB4}.med", "less than or equal"),
    ("enabled-string", _set("services.web.enabled", "true"), "services.web.enabled", "boolean"),
    ("vip-target-null", _set("defaults.vip_target", None), "defaults.vip_target", "cannot be null"),
    ("family-null", _set(WEB6, None), WEB6, "cannot be null"),
    # Addresses
    ("vip-with-prefix", _set(f"{WEB4}.vip", "10.200.100.30/32"), f"{WEB4}.vip", "not a valid IP"),
    ("vip-as-integer", _set(f"{WEB4}.vip", 180000000), f"{WEB4}.vip", "written as a string"),
    ("vip-wrong-family", _set(f"{WEB4}.vip", "fd00::30"), f"{WEB4}.vip", "ipv4 address"),
    ("backend-wrong-family", _set(f"{WEB6}.backend", "10.0.0.1"), f"{WEB6}.backend", "ipv6"),
    ("vip-unspecified", _set(f"{WEB4}.vip", "0.0.0.0"), f"{WEB4}.vip", "unspecified"),
    ("vip-multicast", _set(f"{WEB6}.vip", "ff02::1"), f"{WEB6}.vip", "multicast"),
    ("vip-loopback", _set(f"{WEB4}.vip", "127.0.0.30"), f"{WEB4}.vip", "loopback"),
    ("vip-link-local", _set(f"{WEB6}.vip", "fe80::30"), f"{WEB6}.vip", "link-local"),
    ("vip-scoped", _set(f"{WEB6}.vip", "fe80::30%eth0"), f"{WEB6}.vip", "scoped"),
    ("vip-v4-mapped", _set(f"{WEB6}.vip", "::ffff:10.200.100.30"), f"{WEB6}.vip", "IPv4-mapped"),
    ("backend-link-local", _set(f"{WEB4}.backend", "169.254.1.1"), f"{WEB4}.backend", "link-local"),
    ("vip-equals-backend", _set(f"{WEB4}.backend", "10.200.100.30"), f"{WEB4}.vip", "differ"),
    (
        "duplicate-vip",
        _add_service("dns", _v4_service("10.200.100.30", "10.200.59.53")),
        "services.web.ipv4.vip",
        "already the VIP of service 'dns'",
    ),
    (
        "duplicate-vip-other-notation",
        _add_service(
            "dns",
            {
                "healthcheck": {"scheme": "tcp", "port": 53},
                "ipv6": {
                    "vip": "fd00:0200:0100:0000:0000:0000:0000:0030",
                    "backend": "fd00:200:59::53",
                    "next_hop": "backend",
                },
            },
        ),
        "services.web.ipv6.vip",
        "already the VIP of service 'dns'",
    ),
    (
        "vip-is-other-backend",
        _add_service("dns", _v4_service("10.200.100.53", "10.200.100.30")),
        "services.web.ipv4.vip",
        "backend of service 'dns'",
    ),
    # Next hop (ADR-0004)
    ("next-hop-implicit", _set(f"{WEB4}.next_hop", "implicit"), f"{WEB4}.next_hop", "use 'self'"),
    ("next-hop-self-ipv6", _set(f"{WEB6}.next_hop", "self"), f"{WEB6}.next_hop", "session family"),
    ("next-hop-wrong-family", _set(f"{WEB4}.next_hop", "fd00::1"), f"{WEB4}.next_hop", "ipv4"),
    (
        "next-hop-unspecified",
        _set(f"{WEB4}.next_hop", "0.0.0.0"),
        f"{WEB4}.next_hop",
        "unspecified",
    ),
    (
        "next-hop-loopback-backend",
        _set(WEB4, {"vip": "10.200.100.30", "backend": "127.0.0.1", "next_hop": "backend"}),
        f"{WEB4}.next_hop",
        "loopback",
    ),
    ("next-hop-missing", _delete(f"{WEB4}.next_hop"), f"{WEB4}.next_hop", "Field required"),
    # BGP session
    (
        "two-neighbors",
        _set(
            "bgp.neighbors",
            [
                {"address": "192.0.2.1", "peer_as": 64512, "families": ["ipv4"]},
                {"address": "192.0.2.3", "peer_as": 64512, "families": ["ipv4"]},
            ],
        ),
        "bgp.neighbors",
        "exactly one neighbor",
    ),
    ("no-neighbor", _set("bgp.neighbors", []), "bgp.neighbors", "at least 1 item"),
    ("ipv6-session", _set("bgp.local_address", "fd00::2"), "bgp.local_address", "IPv4 BGP session"),
    ("router-id-ipv6", _set("bgp.router_id", "fd00::2"), "bgp.router_id", "IPv4Address"),
    (
        "neighbor-is-self",
        _set("bgp.neighbors.0.address", "192.0.2.2"),
        "bgp.neighbors.0.address",
        "differ",
    ),
    ("family-not-negotiated", _set("bgp.neighbors.0.families", ["ipv4"]), WEB6, "not negotiated"),
    (
        "family-listed-twice",
        _set("bgp.neighbors.0.families", ["ipv4", "ipv4"]),
        "bgp.neighbors.0.families",
        "twice",
    ),
    # Services
    (
        "service-without-family",
        _add_service("empty", {"healthcheck": {"scheme": "tcp", "port": 1}}),
        "services.empty",
        "neither ipv4 nor ipv6",
    ),
    ("no-service", _set("services", {}), "services", "at least 1 item"),
    ("vip-target-unset", _delete("defaults.vip_target"), WEB4, "vip_target is not set"),
    # Healthcheck timing
    (
        "probe-not-below-cycle",
        _set(f"{HC}.probe_timeout", 4),
        f"{WEB4}.healthcheck",
        "probe_timeout < cycle_timeout < interval",
    ),
    (
        "cycle-not-below-interval",
        _set(f"{HC}.interval", 4),
        f"{WEB4}.healthcheck",
        "probe_timeout < cycle_timeout < interval",
    ),
    ("fast-above-interval", _set(f"{HC}.fast_interval", 6), f"{WEB4}.healthcheck", "fast_interval"),
    ("rise-zero", _set(f"{HC}.rise", 0), f"{HC}.rise", "greater than or equal to 1"),
    ("interval-nan", _set(f"{HC}.interval", float("nan")), f"{HC}.interval", "finite number"),
    ("interval-infinite", _set(f"{HC}.interval", float("inf")), f"{HC}.interval", "finite"),
    # Healthcheck protocols
    ("scheme-unset", _delete(f"{HC}.scheme"), f"{WEB4}.healthcheck", "scheme is not set"),
    ("scheme-unknown", _set(f"{HC}.scheme", "icmp"), f"{HC}.scheme", "Input should be"),
    ("tcp-with-path", _set(f"{HC}.path", "/"), f"{WEB4}.healthcheck.path", "scheme 'tcp'"),
    ("http-without-host", _set(f"{HC}.scheme", "http"), f"{WEB4}.healthcheck.host", "required"),
    (
        "http-relative-path",
        _set(HC, {"scheme": "http", "port": 80, "host": "a", "path": "x"}),
        f"{WEB4}.healthcheck",
        "start with '/'",
    ),
    (
        "host-control-char",
        _set(HC, {"scheme": "http", "port": 80, "host": "a\r\nX: y"}),
        f"{HC}.host",
        "control characters",
    ),
    (
        "status-range-inverted",
        _set(
            HC,
            {
                "scheme": "http",
                "port": 80,
                "host": "a",
                "expected_status": {"min": 400, "max": 200},
            },
        ),
        f"{WEB4}.healthcheck.expected_status",
        "must not exceed",
    ),
    (
        "ca-file-without-verify",
        _set(
            HC,
            {
                "scheme": "https",
                "port": 443,
                "host": "a",
                "verify_tls": False,
                "ca_file": "/etc/ca.pem",
            },
        ),
        f"{WEB4}.healthcheck",
        "ca_file is meaningless",
    ),
    (
        "verify-tls-on-http",
        _set(HC, {"scheme": "http", "port": 80, "host": "a", "verify_tls": True}),
        f"{WEB4}.healthcheck.verify_tls",
        "scheme 'http'",
    ),
    ("dns-without-query", _set(HC, {"scheme": "dns"}), f"{WEB4}.healthcheck.dns", "required"),
    (
        "dns-invalid-name",
        _set(HC, {"scheme": "dns", "dns": {"name": "bad..name"}}),
        f"{WEB4}.healthcheck.dns.name",
        "not a valid domain name",
    ),
    (
        "dns-answer-not-an-address",
        _set(HC, {"scheme": "dns", "dns": {"name": "a.test.", "expected_answers": ["nope"]}}),
        f"{WEB4}.healthcheck.dns",
        "not a valid A value",
    ),
    (
        "http-non-ascii-path",
        _set(HC, {"scheme": "http", "port": 80, "host": "svc.test", "path": "/santé"}),
        f"{WEB4}.healthcheck",
        "ASCII",
    ),
    (
        "https-non-ascii-host",
        _set(HC, {"scheme": "https", "port": 443, "host": "café.test"}),
        f"{WEB4}.healthcheck",
        "ASCII",
    ),
    (
        "dns-answer-invalid-mx",
        _set(
            HC,
            {"scheme": "dns", "dns": {"name": "a.test.", "type": "MX", "expected_answers": ["x"]}},
        ),
        f"{WEB4}.healthcheck.dns",
        "not a valid MX value",
    ),
    (
        "dns-unknown-type",
        _set(HC, {"scheme": "dns", "dns": {"name": "a.test.", "type": "ANY"}}),
        f"{HC}.dns.type",
        "Input should be",
    ),
    # Runtime: values that reach the ExaBGP `run` line or the kernel
    (
        "generated-dir-injection",
        _set("runtime", {"generated_dir": "/run/x; rm -rf /"}),
        "runtime.generated_dir",
        "absolute path",
    ),
    (
        "generated-dir-relative",
        _set("runtime", {"generated_dir": "run/anycast"}),
        "runtime.generated_dir",
        "absolute path",
    ),
    (
        "generated-dir-traversal",
        _set("runtime", {"generated_dir": "/run/../etc"}),
        "runtime.generated_dir",
        "'..'",
    ),
    (
        "route-protocol-bgp",
        _set("runtime", {"route_protocol": 186}),
        "runtime.route_protocol",
        "reserved",
    ),
    (
        "route-protocol-kernel",
        _set("runtime", {"route_protocol": 2}),
        "runtime.route_protocol",
        "reserved",
    ),
    (
        "route-protocol-too-large",
        _set("runtime", {"route_protocol": 256}),
        "runtime.route_protocol",
        "less than or equal",
    ),
    (
        "drain-negative",
        _set("runtime", {"drain_timeout": -1}),
        "runtime.drain_timeout",
        "greater than or equal to 0",
    ),
]


@pytest.mark.parametrize(
    ("mutation", "path", "message"),
    [case[1:] for case in CASES],
    ids=[case[0] for case in CASES],
)
def test_invalid_configuration_is_refused(
    tmp_path: Path, mutation: Mutation, path: str, message: str
) -> None:
    config = base_config()
    mutation(config)

    with pytest.raises(ConfigError) as error:
        load_config(write_config(tmp_path, config))

    reported = {".".join(map(str, issue.path)): issue.message for issue in error.value.issues}
    assert path in reported, f"no issue at {path}: {reported}"
    assert message in reported[path]


def test_base_configuration_is_valid(tmp_path: Path) -> None:
    load_config(write_config(tmp_path, base_config()))


def test_shape_errors_are_reported_before_semantic_checks(tmp_path: Path) -> None:
    config = base_config()
    _set(f"{WEB4}.next_hop", "implicit")(config)  # shape: refused by the model
    _set(f"{WEB6}.vip", "ff02::1")(config)  # semantic: checked only once the shape is valid

    with pytest.raises(ConfigError) as error:
        load_config(write_config(tmp_path, config))

    paths = {".".join(map(str, issue.path)) for issue in error.value.issues}
    assert paths == {f"{WEB4}.next_hop"}


def test_semantic_problems_are_all_reported(tmp_path: Path) -> None:
    config = base_config()
    _set(f"{WEB4}.vip", "127.0.0.30")(config)
    _set(f"{WEB6}.next_hop", "self")(config)

    with pytest.raises(ConfigError) as error:
        load_config(write_config(tmp_path, config))

    paths = {".".join(map(str, issue.path)) for issue in error.value.issues}
    assert paths == {f"{WEB4}.vip", f"{WEB6}.next_hop"}


def test_errors_carry_the_line_of_the_field(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    text = (
        write_config(tmp_path, base_config()).read_text().replace("hold_time: 30", "hold_time: 2")
    )
    path.write_text(text)

    with pytest.raises(ConfigError) as error:
        load_config(path)

    (issue,) = error.value.issues
    assert issue.line == text.splitlines().index("  hold_time: 2") + 1


def test_disabled_service_may_reuse_a_vip(tmp_path: Path) -> None:
    config = base_config()
    _add_service("old", _v4_service("10.200.100.30", "10.200.59.99", enabled=False))(config)

    resolved = load_config(write_config(tmp_path, config))

    assert [entry.service for entry in resolved.active_families()] == ["web", "web"]


def test_backends_may_be_shared(tmp_path: Path) -> None:
    config = base_config()
    _add_service("dns", _v4_service("10.200.100.53", "10.200.59.10"))(config)

    load_config(write_config(tmp_path, config))


def test_loopback_backend_may_announce_self(tmp_path: Path) -> None:
    config = base_config()
    config["services"]["web"]["ipv4"] = {
        "vip": "10.200.100.30",
        "backend": "127.0.0.1",
        "next_hop": "self",
        "vip_target": "host",
    }

    load_config(write_config(tmp_path, config))


def test_ipv6_loopback_host_backend_may_use_explicit_next_hop(tmp_path: Path) -> None:
    config = base_config()
    config["services"]["web"]["ipv6"].update(
        backend="::1", next_hop="fd00:200:59::10", vip_target="host"
    )
    load_config(write_config(tmp_path, config))


@pytest.mark.parametrize(
    ("family", "backend", "next_hop"),
    [("ipv4", "127.0.0.1", "self"), ("ipv6", "::1", "fd00:200:59::10")],
)
def test_loopback_container_backend_is_rejected(
    tmp_path: Path, family: str, backend: str, next_hop: str
) -> None:
    config = base_config()
    config["services"]["web"][family].update(backend=backend, next_hop=next_hop)
    with pytest.raises(ConfigError, match="loopback"):
        load_config(write_config(tmp_path, config))


def test_unquoted_date_is_a_config_error_not_a_crash(tmp_path: Path) -> None:
    text = write_config(tmp_path, base_config()).read_text()
    path = tmp_path / "dated.yaml"
    path.write_text(text.replace("site: test", "site: 2026-13-01"))

    with pytest.raises(ConfigError) as error:
        load_config(path)

    (issue,) = error.value.issues
    assert issue.path == ("site",)
