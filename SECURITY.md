# Security policy

Report suspected vulnerabilities privately through GitHub's private vulnerability reporting feature when enabled. Do not include production credentials, addresses, configuration, or exploit details in public issues.

The controller needs host networking and powerful Linux capabilities (`NET_ADMIN` and `SYS_ADMIN`). Run only trusted, verified images and configuration; reserve the VIPs and route protocol for this controller. Use read-only configuration and namespace mounts, preserve the state directory and avoid granting extra privileges. See [operations and security](README.md#operations-and-security).

Only current maintained releases receive fixes. Pin a verified digest in production. Review [the configuration contract](docs/SPEC.md) and deployment requirements before enabling BGP advertisements.
