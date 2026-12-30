"""ExaBGP configuration: one neighbor, one API process, no static route.

Routes are announced at runtime through the API process (ADR-0001), so the configuration only
describes the session. The `run` line holds two operator-controlled paths, both restricted to a
shell-inert alphabet by the config model; no other user value reaches it.
"""

from ..config import ResolvedConfig
from ..config.types import check_safe_path

API_PROCESS = "controller"

_TEMPLATE = """\
process {process} {{
  run {bridge} {socket};
  encoder text;
}}

neighbor {peer} {{
  router-id {router_id};
  local-address {local_address};
  local-as {local_as};
  peer-as {peer_as};
  hold-time {hold_time};
  adj-rib-out true;
  family {{
{families}
  }}
  api {{
    processes [ {process} ];
  }}
}}
"""


def render_exabgp_conf(config: ResolvedConfig, bridge_path: str) -> str:
    check_safe_path(bridge_path)  # defensive: the default is a constant, tests inject their own
    session = config.bgp
    neighbor = session.neighbor
    return _TEMPLATE.format(
        process=API_PROCESS,
        bridge=bridge_path,
        socket=config.runtime.bgp_socket,
        peer=neighbor.address,
        router_id=session.router_id,
        local_address=session.local_address,
        local_as=session.local_as,
        peer_as=neighbor.peer_as,
        hold_time=session.hold_time,
        families="\n".join(f"    {family} unicast;" for family in neighbor.families),
    )
