"""Route removal on Linux 4.4, whose IPv6 deletion may ignore the protocol."""

from anycast.dataplane.mutate import Mutator
from anycast.dataplane.plan import RemoveRoute
from anycast.netns.iproute import Iproute

from .kernel import FakeKernel

VIP = "fd00:200:100::10/128"
GATEWAY = "fd00:200:59::10"
OURS, STATIC = 200, 4


def test_ipv6_removal_names_the_metric_so_a_foreign_route_survives() -> None:
    """A static route with the same prefix, gateway and device, and a better metric, comes first:
    a kernel ignoring `proto` would delete it unless the metric singles ours out."""
    kernel = FakeKernel(ipv6_delete_ignores_protocol=True)
    kernel.route(VIP, GATEWAY, protocol=STATIC, metric=100)
    kernel.route(VIP, GATEWAY, protocol=OURS, metric=1024)
    (ours,) = [route for route in Iproute(kernel).routes("ipv6") if route.protocol == OURS]

    Mutator(kernel, OURS, lambda namespace: True).apply(RemoveRoute(None, ours))

    assert [(route.protocol, route.metric) for route in Iproute(kernel).routes("ipv6")] == [
        (STATIC, 100)
    ]
    (removal,) = kernel.mutations()
    assert removal[-6:] == ("metric", "1024", "proto", "200", "table", "main")


def test_route_without_a_metric_is_removed_as_before() -> None:
    kernel = FakeKernel()
    kernel.route("10.200.100.10/32", "10.200.59.10")
    (ours,) = Iproute(kernel).routes("ipv4")

    Mutator(kernel, OURS, lambda namespace: True).apply(RemoveRoute(None, ours))

    assert kernel.routes == []
    assert "metric" not in kernel.mutations()[0]
