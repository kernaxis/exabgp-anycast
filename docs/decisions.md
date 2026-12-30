# Architecture decisions

## Dedicated controller and ExaBGP API bridge

**Decision:** Use ExaBGP as transport, with health decisions and lifecycle in Python.
**Context:** Correct VIP placement and structural failure handling are distinct from a boolean healthcheck.
**Rationale:** An explicit API bridge lets the controller own threshold, withdrawal and cleanup ordering; the bridge itself only relays data.
**Consequences:** ExaBGP and the bridge use a dedicated unprivileged identity. The controller needs host networking and namespace capabilities. Socket peer credentials are checked; a failed critical process or stalled control loop leads to bounded shutdown, not optimistic health.

## Exact placement and signature-based ownership

**Decision:** Match complete normalized backend addresses and namespace identities; reconcile only exact ownership signatures.
**Context:** Multiple namespaces can contain similar addresses or be replaced while the controller runs.
**Rationale:** Substring matching and unverified cached namespace names can place a VIP on the wrong backend.
**Consequences:** Pin namespace descriptors and revalidate observations. Reserve VIPs and managed route protocol exclusively. `applied.json` tracks previously applied configuration for cleanup, not a proof of historical ownership. Ambiguous foreign resources require operator intervention; no automatic adoption or broad flush.

## Independent family lifecycle

**Decision:** Separate IPv4 and IPv6 state and use direct backend and local VIP probes.
**Context:** A remote anycast replica might answer even when the local VIP is broken.
**Rationale:** A local proof prevents a misleading announcement. Structural failure is not debounced as an ordinary application error.
**Consequences:** Withdraw before removing owned routes; drain on administrative shutdown only. BGP convergence depends on peers and timers. An API ACK is not a remote forwarding guarantee.

## Strict input and explicit next hop

**Decision:** Load a single strict versioned YAML configuration; support `backend`, `self`, or a same-family explicit next hop.
**Context:** Ambiguous values and implicit next hop behavior are unsafe for deterministic dual-stack routing.
**Rationale:** Semantic validation before mutation, deterministic read-only rendering and typed addresses remove ambiguity.
**Consequences:** No shell interpolation, no live reload, one IPv4 session in version 1. TLS verification is on by default. Configuration and state remain separate.

## Serialized reconciliation and bounded supervision

**Decision:** Single instance lock, one mutation loop, bounded concurrent probes and independent watchdog.
**Context:** Concurrent dataplane mutations or a stalled controller can preserve incorrect advertisements.
**Rationale:** Single ownership of transitions and mutations, finite command/probe budgets, and supervision keep failures observable.
**Consequences:** Keep the persistent state mount and use the bundled init. Namespace discovery supports the older Linux kernel path using `setns` when namespace-type ioctl is unavailable. Test on a disposable lab, not a live router.

## Build and publication

**Decision:** Pin the base image and dependency lockfile, test exact candidates before tagging.
**Context:** Runtime packages and network behavior may differ by architecture.
**Rationale:** Native tests and per-platform scans gate the image that actually ships.
**Consequences:** No automatic deployment. Existing immutable tags cannot move. Enable publication explicitly after configuring package permissions.
