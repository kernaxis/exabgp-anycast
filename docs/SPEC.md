# Configuration and operating contract

The controller maintains VIP placement and BGP advertisements for explicitly configured services. It does not configure routers, firewalls or NAT, replicate application data, or provide automatic service discovery. Configuration version 1 supports one IPv4 BGP session carrying IPv4 and/or IPv6 routes. Hot reload and concurrent instances on a single host are not supported.

## Configuration

See the [JSON Schema](../schema/config-v1.schema.json) and [examples](../examples/) for the machine-readable contract. The [README](../README.md) contains a complete deployment example. A valid configuration is not proof that the peer, namespaces or services are reachable.

| Section | Required fields and behavior |
| --- | --- |
| Root | `version: 1`, `site`, `routing`, `bgp`, `services`; optional `defaults` and `runtime`. |
| Routing | `mode: managed\|external`; service and family can override it. |
| BGP | IPv4 `router_id`, IPv4 `local_address`, `local_as`, `hold_time`, exactly one neighbor with `address`, `peer_as`, distinct `families`. |
| Services | Named entries, `enabled: true` by default, at least one of `ipv4`, `ipv6`. |
| Family | `vip`, `backend`, `next_hop` are mandatory; each address must match the family. |

The loader rejects duplicate keys, aliases, tags, unknown keys and invalid types. Names use lower-case letters, digits, underscores and hyphens, beginning with a letter. VIPs are unique among active services, cannot equal a backend or be unsuitable for unicast routing. The schema and semantic validator enforce the full range and cross-field checks.

Effective settings are resolved from defaults, then service, then family (root routing is the routing default). Healthcheck objects merge by field, including nested objects; lists are replaced. Explicit null is rejected for inheritable objects. MED defaults to 100; explicit `med: null` omits the attribute.

`vip_target` is `host` or `container` and must resolve for every family. `next_hop` is `backend`, `self`, or an explicit address of the advertised family. A loopback backend is allowed only for a host-target service and cannot be advertised as the next hop; `self` is valid only for the BGP session's own address family. The local route gateway and the BGP next hop are distinct.

## Healthchecks

| Setting | Default |
| --- | --- |
| interval | 5 s |
| fast_interval | 1 s |
| cycle_timeout | 4 s |
| probe_timeout | 3 s |
| rise, fall | 2 successes, 2 failures |

Timeouts must satisfy `probe_timeout < cycle_timeout < interval`; fast interval cannot exceed interval. The scheme must resolve for every family.

- TCP: explicit port, successful connection.
- HTTP: explicit port and Host, path defaults to `/`; expected status defaults to 200–399.
- HTTPS: same as HTTP, with TLS verification enabled by default and optional absolute CA file; connect to the chosen IP with the configured host name.
- DNS: port 53 by default, query name and optional record type (default A), UDP by default with TCP fallback, expected response code NOERROR. With no explicit expected answers, a NOERROR answer must contain a relevant nonempty RRset.

The same scheme checks the backend and the VIP in its expected namespace. A local probe is not a guarantee of external reachability. Probes do not follow redirects to a different backend.

## Runtime and ownership

| Runtime option | Default |
| --- | --- |
| namespace_dir | /host-netns |
| state_dir | /var/lib/anycast |
| generated_dir | /run/anycast |
| route_protocol | 200 |
| probe_concurrency | 8 |
| drain_timeout | 5 s |

Use an exclusive route protocol identifier and dedicated VIPs. A managed container VIP has a host route towards the backend; a host VIP uses its local kernel route. External routing changes no routes, including cleanup. Discovery compares normalized addresses, deduplicates namespace identities and refuses ambiguous placement. Namespace FDs are pinned during operations and observations are revalidated. Reconciliation only touches resources matching the controller's ownership signature; reserve those signatures exclusively. See [decisions](decisions.md).

No route is announced without evidence of correct placement and both probes. IPv4 and IPv6 decisions are independent. Structural failure causes immediate withdrawal; application failures use the configured fall threshold. On DOWN, managed routes and host VIPs are removed; a container VIP can remain while the backend is uniquely placed. A recovering backend can temporarily acquire its local path for the VIP probe, but a failed verdict while down removes that path again. A destructive plan affecting an announced family requests BGP withdrawal before applying removals; if withdrawal is rejected, the controller stops rather than proceeding with the plan. There is no guarantee of instant peer convergence. Administrative shutdown drains for the configured interval; a failure does not delay withdrawal. Keep BGP peer timers and graceful restart policy consistent with these requirements.

## Validation and deployment

Commands and exit codes are in the [README](../README.md). `validate` and ordinary `render` do not modify the network; `doctor` observes local network state and checks probes. It is not a BGP peer status check. Generated paths are controlled, subprocesses use argument vectors rather than shell interpolation. Use the supplied init process, host networking, required capabilities and propagation-aware namespace mount. The healthcheck measures control-loop liveness, not individual service availability.

Before migrating a service, save the old image/configuration and record route/VIP placement and external probe baselines. Stop the old controller before starting the new one; check withdrawal, local and remote reachability and effective BGP attributes. Keep alternate sites available. Roll back by stopping the new instance and restoring the previous image/configuration; remove only known controller-owned resources. Never flush unrelated routes or VIPs.

See [testing strategy](testing-strategy.md) for executable checks and the distinction between lab and real deployment validation.
