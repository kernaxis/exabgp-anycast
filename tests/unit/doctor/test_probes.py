"""Doctor's probes: backend from the host, VIP where it must be; none for an unplaced backend."""

from ipaddress import ip_address

from anycast.config.checks import TcpCheck
from anycast.config.resolved import FamilyService
from anycast.doctor.probes import check_probes
from anycast.doctor.report import Status
from anycast.netns.inventory import Inventory

from ..fakes import interface
from ..probe.servers import TcpServer


def _entry(port: int) -> FamilyService:
    return FamilyService(
        service="web",
        family="ipv4",
        vip=ip_address("127.0.0.2"),  # nothing listens there
        backend=ip_address("127.0.0.1"),
        vip_target="host",
        routing_mode="external",
        next_hop="self",
        med=None,
        healthcheck=TcpCheck(scheme="tcp", port=port),
    )


def test_backend_and_vip_are_probed() -> None:
    server = TcpServer()
    try:
        host = (interface("eth0", "127.0.0.1/8"), interface("lo", "127.0.0.2/32"))
        inventory = Inventory(host=host)

        findings = list(check_probes(_entry(server.port), inventory))
    finally:
        server.close()

    assert [(f.check, f.status) for f in findings] == [
        ("probe", Status.OK),
        ("probe", Status.ANOMALY),
    ]
    assert findings[0].message.startswith("backend 127.0.0.1 from host")
    assert findings[1].message.startswith("VIP 127.0.0.2 from host")


def test_unplaced_backend_is_not_probed() -> None:
    (finding,) = check_probes(_entry(1), Inventory(host=()))

    assert finding.status is Status.NOT_CHECKED


def test_vip_not_installed_where_expected_is_never_probed() -> None:
    """T20: without the VIP in place, a connection would follow routing and could reach another
    site. Doctor reports it unprobed instead of trying."""
    server = TcpServer()
    try:
        inventory = Inventory(host=(interface("eth0", "127.0.0.1/8"),))  # no VIP on lo
        entry = _entry(server.port)

        findings = list(check_probes(entry, inventory))
    finally:
        server.close()

    assert [f.status for f in findings] == [Status.OK, Status.NOT_CHECKED]
    assert "not installed" in findings[1].message
