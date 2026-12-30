# syntax=docker/dockerfile:1
#
# exabgp-anycast: the controller, ExaBGP 5.0.15 and the bridge, with no development or build tool.
# Debian slim, digest-pinned: privileged Linux network work wants a predictable glibc runtime more
# than a smaller image. Dependabot (docker ecosystem) updates both FROM lines together.

FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_PROJECT_ENVIRONMENT=/opt/anycast \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
COPY docker/build-requirements.txt /tmp/
RUN pip install --no-cache-dir --require-hashes -r /tmp/build-requirements.txt

WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
# Dependencies first, checked against the lockfile; the project last, so source changes reuse them.
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
# A release sets its version here, in the build context only: the repository is never changed.
ARG VERSION=
RUN if [ -n "$VERSION" ]; then uv version --frozen "$VERSION"; fi && \
    uv sync --frozen --no-dev --no-editable

FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# Debian packages come from snapshot.debian.org at this date: the image's Debian content depends
# on the base digest, this date and this file, never on the day of the build. `upgrade` then
# brings the base's packages to the same date (the base lags behind and Grype blocks on its
# fixable High/Critical findings). Bump with .github/scripts/debian_snapshot.py.
ARG DEBIAN_SNAPSHOT=20261216T000000Z

# iproute2 for the dataplane, tini as PID 1 (`run` must die with its container, ADR-0009),
# CA certificates for HTTPS probes. pip goes: nothing installs packages at runtime.
# - The date may not precede the base's own snapshot (named in its sources): packages older
#   than the base would be mixed with it.
# - Check-Valid-Until: no, as the updates and security Release files expire after a week;
#   their signature is still verified.
# - The optional `proxy_ca` secret only serves builds behind a TLS-inspecting proxy; it is
#   never part of the image.
RUN --mount=type=secret,id=proxy_ca,mode=0444 \
    set -eu; \
    sources=/etc/apt/sources.list.d/debian.sources; \
    base=$(sed -n 's|^# http://snapshot.debian.org/archive/debian/\([0-9]\{8\}T[0-9]\{6\}Z\)$|\1|p' "$sources"); \
    if [ -z "$base" ]; then echo "cannot read the base image's snapshot from $sources" >&2; exit 1; fi; \
    if [ "$(printf '%s\n' "$DEBIAN_SNAPSHOT" "$base" | sort | head -n 1)" != "$base" ]; then \
        echo "DEBIAN_SNAPSHOT $DEBIAN_SNAPSHOT precedes the base image's snapshot $base" >&2; exit 1; \
    fi; \
    for archive in debian debian-security; do \
        if [ "$archive" = debian ]; then suites="trixie trixie-updates"; else suites=trixie-security; fi; \
        printf 'Types: deb\nURIs: https://snapshot.debian.org/archive/%s/%s\nSuites: %s\nComponents: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.pgp\nCheck-Valid-Until: no\n\n' \
            "$archive" "$DEBIAN_SNAPSHOT" "$suites"; \
    done > "$sources"; \
    set -- -o Acquire::Retries=3; \
    if [ -f /run/secrets/proxy_ca ]; then set -- "$@" -o Acquire::https::CaInfo=/run/secrets/proxy_ca; fi; \
    apt-get "$@" update; \
    apt-get "$@" upgrade -y --no-install-recommends; \
    apt-get "$@" install -y --no-install-recommends ca-certificates iproute2 tini; \
    rm -rf /var/lib/apt/lists/*; \
    python -m pip uninstall --yes pip; \
    useradd --system --user-group --uid 10179 --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin exabgp

COPY --from=build /opt/anycast /opt/anycast
COPY LICENSE /usr/share/licenses/exabgp-anycast/LICENSE

ARG VERSION=
ARG REVISION=unknown
ARG BUILD_DATE=unknown
ARG EXABGP_VERSION=
# build.json is what `--version` and the start-up log read; the labels below carry the same values.
RUN ln -s /opt/anycast/bin/anycast /usr/local/bin/anycast && \
    ln -s /opt/anycast/bin/anycast-bgp-bridge /usr/local/bin/anycast-bgp-bridge && \
    mkdir -p /usr/share/exabgp-anycast /config /var/lib/anycast /run/anycast && \
    printf '{"revision": "%s", "date": "%s"}\n' "$REVISION" "$BUILD_DATE" \
        > /usr/share/exabgp-anycast/build.json

LABEL org.opencontainers.image.title="exabgp-anycast" \
      org.opencontainers.image.description="Declarative anycast controller using ExaBGP as BGP transport" \
      org.opencontainers.image.source="https://github.com/kernaxis/exabgp-anycast" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.vendor="kernaxis" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      io.github.kernaxis.exabgp.version="${EXABGP_VERSION}" \
      io.github.kernaxis.debian.snapshot="${DEBIAN_SNAPSHOT}"

# Bytecode is compiled at build time: nothing to write on a read-only root filesystem.
ENV PYTHONDONTWRITEBYTECODE=1

# Liveness only: the loop touches the heartbeat every cycle (SPEC §7). Docker does not restart an
# unhealthy container by itself; the controller's watchdog is what stops a stalled loop.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
    CMD test -n "$(find /run/anycast/heartbeat -mmin -1 2>/dev/null)"

ENTRYPOINT ["tini", "--", "anycast"]
CMD ["run", "--config", "/config/config.yaml"]
