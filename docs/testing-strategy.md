# Testing strategy

Run `uv sync --locked` with Python 3.13; see the [README](../README.md) for commands. Skipped tests are not successful tests.

| Layer | Coverage |
| --- | --- |
| Unit | Strict configuration, schema/exemplars, deterministic rendering, address matching, lifecycle thresholds, ownership conflicts, command budgets, probe behavior and injected failures |
| Network integration | Disposable Linux namespaces, veth pairs, BIRD 2 and ExaBGP; announcements and withdrawals, route attributes, namespace recreation, IPv4/IPv6, local probes and shutdown |
| Image | Container contract, running image against BIRD and a lab, then vulnerability scan of each actual platform |
| Publication | Identity, immutable tags, alias selection and retention script tests |

The CI integration environment must be disposable, with root and network namespace support. No production namespace, router, configuration or secret is needed. Tests use synthetic addresses and test services. Run the image tests on a native runner for each target architecture; fail rather than skip if prerequisites are missing.

A successful lab does not establish compatibility with every host kernel or external router. Validate actual mount propagation, BGP attributes, external reachability, failover and rollback during deployment. Do not equate an image liveness check with service health.
