"""Builds minimal valid configurations as plain data, for tests to mutate and write as YAML."""

import copy
from pathlib import Path
from typing import Any

import yaml

_BASE: dict[str, Any] = {
    "version": 1,
    "site": "test",
    "routing": {"mode": "external"},
    "bgp": {
        "router_id": "192.0.2.2",
        "local_address": "192.0.2.2",
        "local_as": 64512,
        "hold_time": 30,
        "neighbors": [{"address": "192.0.2.1", "peer_as": 64512, "families": ["ipv4", "ipv6"]}],
    },
    "defaults": {"vip_target": "container"},
    "services": {
        "web": {
            "healthcheck": {"scheme": "tcp", "port": 80},
            "ipv4": {"vip": "10.200.100.30", "backend": "10.200.59.10", "next_hop": "backend"},
            "ipv6": {
                "vip": "fd00:200:100::30",
                "backend": "fd00:200:59::10",
                "next_hop": "backend",
            },
        },
    },
}


def base_config() -> dict[str, Any]:
    return copy.deepcopy(_BASE)


def write_config(directory: Path, data: dict[str, Any], name: str = "config.yaml") -> Path:
    path = directory / name
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path
