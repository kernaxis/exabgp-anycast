# exabgp-anycast

**Declarative BGP anycast for containerized and host-based services.**

[![CI](https://github.com/kernaxis/exabgp-anycast/actions/workflows/ci.yml/badge.svg)](https://github.com/kernaxis/exabgp-anycast/actions/workflows/ci.yml)
[![Release](https://github.com/kernaxis/exabgp-anycast/actions/workflows/release.yml/badge.svg)](https://github.com/kernaxis/exabgp-anycast/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Run the same service behind a shared virtual IP across multiple sites. Each instance
automatically manages its local virtual IP addresses (VIPs), checks service health and
advertises or withdraws routes using [ExaBGP](https://github.com/Exa-Networks/exabgp).
Your BGP network selects the path to an available site according to its routing policy.

One Docker image. One YAML file per instance. No per-service scripts or manually
maintained ExaBGP configuration.

## Features

- **Declarative configuration:** strict YAML validation, inherited defaults and deterministic ExaBGP configuration generation.
- **Dual stack:** independent IPv4 and IPv6 VIPs, health checks and BGP announcements.
- **Host and container services:** exact backend address matching and network namespace-aware VIP reconciliation.
- **Flexible routing:** manage local routes directly, or leave them to an existing routing daemon such as BIRD.
- **Health checks:** TCP, HTTP, HTTPS (including TLS verification) and DNS, with configurable rise/fall thresholds and timeouts.
- **Failure handling:** immediate withdrawal on detected structural failures, debounced application failures, graceful shutdown and a watchdog for stalled control loops.
- **Diagnostics:** validate configuration, inspect generated files and check live network state from the CLI.

## How it works

```mermaid
flowchart TD
    Client["Clients"] --> Router["BGP network"]
    Router -->|"Advertised VIP"| A["Site A · healthy"]
    Router -->|"Advertised VIP"| B["Site B · healthy"]
    C["Site C · unhealthy"] -.->|"Withdrawal"| Router

    subgraph Local["Inside each site"]
        Config["config.yaml"] --> Controller["Anycast controller"]
        Controller -->|"Reconcile VIP and routes"| Backend["Host / container service"]
        Backend -->|"Backend and VIP probes"| Controller
        Controller -->|"Announce / withdraw"| ExaBGP["ExaBGP"]
        ExaBGP --> Peer["Local BGP peer"]
    end
```

The controller validates the configuration, reconciles the desired network state
and checks both the real backend and its VIP before advertising a route.
A VIP in the wrong network namespace is not considered healthy, even if the
backend responds. On failure it withdraws only the affected address family.
ExaBGP handles the BGP session; the controller owns health decisions.

Anycast provides routing-based service availability, not session replication or
application-level load balancing. Existing connections may be interrupted when
the network selects another site.

## Quick start

### Prerequisites

- Linux amd64 host, or arm64 with a release verified for that architecture (kernel 4.4 or newer), with Docker Engine and Docker Compose.
  Older kernels, including Synology DSM's 4.4 kernel, use automatic namespace discovery fallback.
- A configured, reachable BGP peer accepting the announced prefixes and address families.
- Services with known backend IP addresses. For containers, their network namespaces must be visible to the controller.
- Dedicated VIP prefixes and, in managed mode, an exclusive route protocol number (default `200`).

Run one controller per host, alongside the services it manages. The examples below
use fictitious addresses; adapt the backend, VIP, ASN and peer to your network
before starting the controller.

### 1. Create a configuration

```bash
mkdir -p config state
```

Save as `config/config.yaml`. This example uses a local BIRD peer and an HTTP
service in a container, with independent IPv4 and IPv6 announcements.

```yaml
version: 1
site: site-a

routing:
  mode: external

bgp:
  router_id: 127.0.0.2
  local_address: 127.0.0.2
  local_as: 64512
  hold_time: 30
  neighbors:
    - address: 127.0.0.1
      peer_as: 64512
      families: [ipv4, ipv6]

defaults:
  vip_target: container
  med: 100
  healthcheck:
    interval: 5
    fast_interval: 1
    cycle_timeout: 4
    probe_timeout: 3
    rise: 2
    fall: 2

services:
  web:
    healthcheck:
      scheme: http
      port: 80
      host: localhost
      path: /health
    ipv4:
      vip: 10.200.100.30
      backend: 10.200.60.10
      next_hop: backend
    ipv6:
      vip: fd00:200:100::30
      backend: fd00:200:60::10
      next_hop: backend
```

BIRD must already be configured to accept these announcements and install the
routes locally. The controller does not configure BIRD or any other router.
For an IPv4-only service, remove the `ipv6` block and use the appropriate peer families.

### 2. Create a Compose file

Save as `compose.yaml`:

```yaml
services:
  anycast:
    image: ghcr.io/kernaxis/exabgp-anycast:0.2.0
    network_mode: host
    cap_add: [NET_ADMIN, SYS_ADMIN]
    restart: unless-stopped
    read_only: true
    tmpfs:
      - /run/anycast
      - /tmp
    volumes:
      - ./config:/config:ro
      - /var/run/docker/netns:/host-netns:ro,rslave
      - ./state:/var/lib/anycast
    stop_grace_period: 60s
```

Select an existing version from the [published releases](https://github.com/kernaxis/exabgp-anycast/releases);
`0.2.0` is the intended first multi-platform release, not a claim that it has already been published. On arm64, use a tag only after its manifest lists that architecture. Older releases are amd64-only. Pin the verified image digest for production.

The image includes its own init process (`tini`), so do not add `init: true` or
`pid: host`. Adjust the namespace mount source if Docker uses a different path.
Mount the configuration directory rather than the file itself, and preserve the
state directory across container replacements.

The host namespace directory must be mounted with shared or slave propagation so
that newly created container namespaces reach the controller. See
[older kernels and Synology DSM](#older-kernels-and-synology-dsm) if Docker refuses
this mount.

### 3. Validate and start

```bash
docker compose pull
docker compose run --rm --no-deps anycast validate --config /config/config.yaml
docker compose up -d
docker compose logs -f anycast
```

Check the live controller environment and local service health:

```bash
docker compose exec anycast anycast doctor --config /config/config.yaml
```

Verify the expected prefixes and next hops on the BGP peer, and test the service
through its VIP from another host. A healthy Docker container indicates that the
control loop is alive, not that every service or BGP session is healthy.

## Older kernels and Synology DSM

The same image and YAML configuration work on older kernels. If
`NS_GET_NSTYPE` is unavailable, the controller falls back to `setns` to identify
network namespaces; ExaBGP is supervised through SIGCHLD on all kernels.
The selected discovery method is reported at startup and by `doctor`.
No compatibility flag or additional container privileges are needed.

On hosts where Docker rejects the `rslave` bind mount, inspect the source
mount on the host:

```bash
findmnt -T /var/run/docker/netns -o TARGET,SOURCE,FSTYPE,PROPAGATION
```

For example, on Synology DSM with a private `/run` tmpfs, the following
host-side change has been validated:

```bash
sudo mount --make-shared /run
```

This changes propagation for the whole `/run` mount, not just Docker.
Assess the impact on your host before applying it. Do not use a recursive
propagation change or remove `rslave` from Compose as a workaround.

Mount propagation settings are not persistent across reboot. On DSM, use a
root boot-up task to restore the setting before starting the controller.
If Container Manager starts first, start the controller after the mount is
ready. After reboot, verify the mount with `findmnt` and the controller
with `doctor`, then confirm the advertised routes on the BGP peer.

## Deployment scenarios

The routing mode and VIP placement can be configured independently, including
per service and address family.

| Setting | Behavior |
| --- | --- |
| `routing.mode: managed` | Installs and removes controller-owned routes to container backends in the host routing table. |
| `routing.mode: external` | Never changes local routes; the existing routing daemon owns them. |
| `vip_target: host` | Places the VIP on the host loopback interface. |
| `vip_target: container` | Places the VIP on the loopback interface of the namespace containing the exact backend IP. |

Use `next_hop: backend` to advertise the backend, `next_hop: self` to advertise
the BGP session's local address (matching address family only), or specify an
explicit next-hop address.

Complete examples:

- [Managed routes with host and container services](examples/managed-host.yaml)
- [External routing with a local BIRD peer](examples/external-container.yaml)
- [All example configurations](examples/)
- [Reference Compose deployment](deploy/compose.yaml)

## Configuration and CLI

Service declarations can inherit settings from `defaults` and override them at
service or address-family level. Unknown fields, duplicate YAML keys, invalid
addresses and incompatible settings are rejected. The configuration is read
at startup; changes require a controlled restart.

See the [configuration specification](docs/SPEC.md) and its amendments for
details, and the [versioned JSON Schema](schema/config-v1.schema.json) for editor
integration and structural validation.

| Command | Purpose |
| --- | --- |
| `anycast validate --config PATH` | Validate YAML without network access or mutation. |
| `anycast render --config PATH --output DIR` | Generate ExaBGP configuration and resolved runtime JSON. |
| `anycast render ... --check-native` | Also validate the generated configuration with ExaBGP; requires the installed bridge. |
| `anycast doctor --config PATH [--json]` | Inspect live placement, routes, privileges and service health without changing network state. |
| `anycast schema` | Export the configuration JSON Schema. |
| `anycast --version` | Print controller version, ExaBGP version, revision and commit date. |
| `anycast run --config PATH` | Run the controller under the container init. |

Use `validate` and ordinary `render` outside the runtime environment if desired.
For `doctor`, use the deployed container with its namespace and network
permissions. The command does not check the BGP session itself.

Exit codes: `0` success, `1` detected anomaly or runtime failure, `2` invalid
configuration, `3` environment or observation error.

## Operations and security

- **Configuration changes:** validate the updated file, then run
  `docker compose restart anycast`. Hot reload is not supported.
- **Shutdown:** the controller withdraws announced routes, waits for the configured
  drain timeout, stops ExaBGP, then removes its owned VIPs and routes. Allow enough
  time for cleanup in `stop_grace_period`.
- **Health and logs:** structured JSON logs report transitions. The Docker health
  check monitors the control-loop heartbeat; failures of individual services do
  not make the entire container unhealthy.
- **State:** `/var/lib/anycast` stores the instance lock and `applied.json`, which
  helps clean up resources from removed services. Losing this file can leave
  resources from previously removed configurations untracked.
- **Ownership:** reserve the configured VIP addresses and managed route protocol
  exclusively for the controller. It identifies resources by signature, not by
  a historical ownership journal. Conflicting foreign resources are reported;
  matching signatures may be reconciled or removed.
- **Privileges:** the controller requires root, host networking, `NET_ADMIN`
  and `SYS_ADMIN`. These are powerful host permissions even without
  `privileged: true`. ExaBGP and its API bridge run under a dedicated
  unprivileged user. No Docker socket mount is required.
- **Scope:** the controller does not manage firewall rules, NAT, BGP peer
  configuration or application state replication.

## Container images and releases

Images target Linux amd64 and arm64 on a digest-pinned Debian slim Python 3.13
base, with locked Python dependencies and a dated Debian package snapshot. Both architectures must pass the native network integration tests and vulnerability scan before a multi-platform image is published.
ExaBGP is currently pinned to 5.0.15. Development tools and pip are not shipped
in the runtime image.

The [release workflow](.github/workflows/release.yml) tests the candidate image
against BIRD and scans it with Grype; fixable High and Critical vulnerabilities
block publication. It promotes the verified digest without rebuilding.
Versioned GitHub releases include a CycloneDX report for each platform. Publication is disabled until the repository variable `PUBLISH_ENABLED` is set to `true` after registry access is configured. Existing immutable version tags are never overwritten. Optional pruning requires `PRUNE_EDGE_ENABLED=true`. Keep it disabled until the existing package and retained edge builds have been reviewed.

| Tag | Channel |
| --- | --- |
| `X.Y.Z` | Immutable versioned release |
| `X.Y`, `X`, `latest` | Moving release aliases |
| `edge` | Latest successfully published main build |
| `sha-<commit>` | Immutable commit build, subject to edge retention |

Production deployments should use `ghcr.io/kernaxis/exabgp-anycast:X.Y.Z@sha256:<digest>`
with the actual published version and digest. Docker Hub mirroring is optional.

Maintainers can publish a version through the **Release** workflow on main. For a fresh repository, grant Actions access to the existing GHCR package before setting `PUBLISH_ENABLED=true`. Leave pruning disabled until retained versions have been reviewed. Do not reuse a previously published version number.
The release tag is created after successful image publication. To refresh the
Debian snapshot for security updates or a new base digest, run
`python3 .github/scripts/debian_snapshot.py` (optionally with a date in
`YYYYMMDD` format) and submit the change for CI verification.

## Documentation

| Guide | Contents |
| --- | --- |
| [Specification](docs/SPEC.md) | Current configuration contract and operating guarantees |
| [Architecture](docs/architecture.md) | Components, reconciliation and lifecycle |
| [Architecture decisions](docs/decisions.md) | Enduring design and security choices |
| [Testing strategy](docs/testing-strategy.md) | Test coverage and network integration lab |

## Development

Requires [uv](https://docs.astral.sh/uv/) and Python 3.13.

```bash
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest -m "not integration"
```

Integration tests require root, BIRD 2, iproute2 and nsenter. Run them **only on
a disposable Linux machine**, as the lab creates network namespaces and
interfaces and starts BGP processes. CI requires integration prerequisites
rather than silently skipping the tests.

```bash
sudo .venv/bin/pytest -m integration --ignore tests/integration/image
docker build -t exabgp-anycast:dev --build-arg REVISION=$(git rev-parse HEAD) .
sudo ANYCAST_IMAGE=exabgp-anycast:dev .venv/bin/pytest tests/integration/image -v
python3 -m unittest discover -s .github/scripts -p 'test_*.py'
```

## License

[MIT](LICENSE). ExaBGP is distributed under the BSD 3-Clause license.
