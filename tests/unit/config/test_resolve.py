"""Inheritance (defaults < service < family), normalization and determinism of the resolved form."""

from ipaddress import ip_address
from pathlib import Path
from typing import Any

from anycast.config import FamilyService, ResolvedConfig, load_config
from anycast.config.checks import DnsCheck, HttpCheck

from ..factory import base_config, write_config


def _load(tmp_path: Path, config: dict[str, Any]) -> ResolvedConfig:
    return load_config(write_config(tmp_path, config))


def _family(config: ResolvedConfig, service: str, family: str) -> FamilyService:
    return next(
        entry
        for entry in config.active_families()
        if entry.service == service and entry.family == family
    )


def test_healthcheck_merges_field_by_field(tmp_path: Path) -> None:
    config = base_config()
    config["defaults"]["healthcheck"] = {"interval": 10, "rise": 3}
    config["services"]["web"]["healthcheck"] = {
        "scheme": "http",
        "port": 80,
        "host": "localhost",
        "expected_status": {"min": 200},
    }
    config["services"]["web"]["ipv6"]["healthcheck"] = {
        "path": "/v6",
        "rise": 5,
        "expected_status": {"max": 299},
    }

    resolved = _load(tmp_path, config)

    v4 = _family(resolved, "web", "ipv4").healthcheck
    v6 = _family(resolved, "web", "ipv6").healthcheck
    assert isinstance(v4, HttpCheck)
    assert isinstance(v6, HttpCheck)
    assert (v4.interval, v4.rise, v4.path, v4.expected_status.max) == (10, 3, "/", 399)
    assert (v6.interval, v6.rise, v6.path, v6.host) == (10, 5, "/v6", "localhost")
    assert (v6.expected_status.min, v6.expected_status.max) == (200, 299)
    assert (v4.fast_interval, v4.cycle_timeout, v4.probe_timeout, v4.fall) == (1, 4, 3, 2)


def test_lists_are_replaced_not_merged(tmp_path: Path) -> None:
    config = base_config()
    config["services"]["web"]["healthcheck"] = {
        "scheme": "dns",
        "dns": {"name": "Health.Example.Test", "expected_answers": ["192.0.2.1", "192.0.2.2"]},
    }
    config["services"]["web"]["ipv6"]["healthcheck"] = {
        "dns": {"type": "AAAA", "expected_answers": ["fd00:0:0:0::1"]}
    }

    resolved = _load(tmp_path, config)

    v4 = _family(resolved, "web", "ipv4").healthcheck
    v6 = _family(resolved, "web", "ipv6").healthcheck
    assert isinstance(v4, DnsCheck)
    assert isinstance(v6, DnsCheck)
    assert v4.dns.expected_answers == ("192.0.2.1", "192.0.2.2")
    assert v6.dns.expected_answers == ("fd00::1",)
    assert v6.dns.name == "health.example.test."
    assert v4.port == 53


def test_med_null_is_distinct_from_inherited(tmp_path: Path) -> None:
    config = base_config()
    config["services"]["web"]["med"] = None
    config["services"]["web"]["ipv6"]["med"] = 50

    resolved = _load(tmp_path, config)

    assert _family(resolved, "web", "ipv4").med is None
    assert _family(resolved, "web", "ipv6").med == 50


def test_med_defaults_to_100(tmp_path: Path) -> None:
    resolved = _load(tmp_path, base_config())

    assert _family(resolved, "web", "ipv4").med == 100


def test_scalar_overrides_follow_precedence(tmp_path: Path) -> None:
    config = base_config()
    config["services"]["web"]["vip_target"] = "host"
    config["services"]["web"]["routing"] = {"mode": "managed"}
    config["services"]["web"]["ipv6"]["vip_target"] = "container"

    resolved = _load(tmp_path, config)

    v4 = _family(resolved, "web", "ipv4")
    v6 = _family(resolved, "web", "ipv6")
    assert (v4.vip_target, v4.routing_mode) == ("host", "managed")
    assert (v6.vip_target, v6.routing_mode) == ("container", "managed")


def test_next_hop_backend_resolves_to_the_backend_address(tmp_path: Path) -> None:
    config = base_config()
    config["services"]["web"]["ipv4"]["next_hop"] = "self"
    config["services"]["web"]["ipv6"]["next_hop"] = "fd00:200:59:0::1"

    resolved = _load(tmp_path, config)

    assert _family(resolved, "web", "ipv4").next_hop == "self"
    assert _family(resolved, "web", "ipv6").next_hop == ip_address("fd00:200:59::1")


def test_addresses_are_normalized(tmp_path: Path) -> None:
    config = base_config()
    config["services"]["web"]["ipv6"]["vip"] = "FD00:0200:0100:0000:0000:0000:0000:0030"

    resolved = _load(tmp_path, config)

    assert str(_family(resolved, "web", "ipv6").vip) == "fd00:200:100::30"


def test_services_are_sorted_whatever_the_file_order(tmp_path: Path) -> None:
    config = base_config()
    web = config["services"].pop("web")
    config["services"]["zeta"] = {
        "healthcheck": {"scheme": "tcp", "port": 53},
        "ipv4": {"vip": "10.200.100.53", "backend": "10.200.59.53", "next_hop": "backend"},
    }
    config["services"]["web"] = web
    reordered = _load(tmp_path, config)

    config["services"] = dict(reversed(list(config["services"].items())))
    original = load_config(write_config(tmp_path, config, name="other.yaml"))

    assert [service.name for service in reordered.services] == ["web", "zeta"]
    assert reordered == original


def test_runtime_defaults(tmp_path: Path) -> None:
    runtime = _load(tmp_path, base_config()).runtime

    assert runtime.namespace_dir == "/host-netns"
    assert runtime.state_dir == "/var/lib/anycast"
    assert runtime.generated_dir == "/run/anycast"
    assert runtime.bgp_socket == "/run/anycast/bgp/bgp.sock"
    assert (runtime.route_protocol, runtime.probe_concurrency) == (200, 8)
    assert runtime.drain_timeout == 5


def test_trailing_slash_is_dropped_from_paths(tmp_path: Path) -> None:
    config = base_config()
    config["runtime"] = {"generated_dir": "/run/anycast/"}

    assert _load(tmp_path, config).runtime.bgp_socket == "/run/anycast/bgp/bgp.sock"


def test_https_verifies_tls_by_default(tmp_path: Path) -> None:
    config = base_config()
    config["services"]["web"]["healthcheck"] = {"scheme": "https", "port": 443, "host": "a.test"}

    check = _family(_load(tmp_path, config), "web", "ipv4").healthcheck

    assert getattr(check, "verify_tls", None) is True


def test_dns_answers_of_any_type_are_stored_in_canonical_form(tmp_path: Path) -> None:
    config = base_config()
    del config["services"]["web"]["ipv6"]
    config["services"]["web"]["healthcheck"] = {
        "scheme": "dns",
        "dns": {"name": "a.test", "type": "MX", "expected_answers": ["10   Mail.Example.Test."]},
    }

    check = _family(_load(tmp_path, config), "web", "ipv4").healthcheck

    assert isinstance(check, DnsCheck)
    assert check.dns.expected_answers == ("10 Mail.Example.Test.",)
