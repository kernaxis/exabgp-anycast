# Architecture

The controller owns health decisions and delegates BGP transport to ExaBGP.

```
tini (PID 1)
 └─ anycast run (root; NET_ADMIN, SYS_ADMIN; host networking)
     ├─ serialized control loop (signals, inventory, reconciliation,
     │    lifecycle, BGP commands, state file, heartbeat)
     ├─ bounded probe pool
     ├─ watchdog
     ├─ restricted UNIX socket (peer credentials checked)
     └─ exabgp (dedicated unprivileged user)
          └─ anycast-bgp-bridge (stdin/stdout ↔ UNIX socket)
```

A cycle checks direct backend paths, reconciles the desired dataplane, probes each local VIP and advances the lifecycle per service and address family. Announcements/withdrawals follow the resulting state. A destructive plan for an advertised family withdraws that family before applying mutations, then replans against the same pinned observation. After probing, speculative local paths are removed for families that remain down.

| Module | Responsibility |
| --- | --- |
| `config/` | Strict YAML parsing, validation, inheritance, JSON Schema |
| `render/` | Deterministic ExaBGP configuration and resolved runtime JSON |
| `netns/`, `system/` | Namespace identity, pinned descriptors, bounded subprocesses and observations |
| `dataplane/` | Pure reconciliation plan, exact mutations, state file, instance lock |
| `probe/` | TCP, HTTP, HTTPS, DNS and monotonic deadlines |
| `lifecycle.py`, `cycle.py` | Per-family state, thresholds, desired resources and decisions |
| `bgp.py`, `bridge.py` | Normalized API commands, ACK handling and transport |
| `supervisor.py` | Launch, signal handling, watchdog and shutdown |
| `doctor/`, `cli.py` | Validation, diagnostics, render and run |
| `logs.py` | Structured transition and error logs |

The command runner, network observations, clock and BGP channel can be substituted in tests. No shell is used for generated network commands.

The key invariants are described in the [contract](SPEC.md) and [design decisions](decisions.md). A successful API acknowledgement does not prove that a peer has installed a route. ExaBGP remains responsible for the BGP session.
