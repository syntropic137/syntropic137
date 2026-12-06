# Syn137 Envoy Proxy
# Pure Envoy + startup config renderer (ADR-022, ADR-072, ADR-080)
# Credential injection is handled by the token-injector service (ext_authz).
#
# Build (context is docker/):
#   docker build -f docker/sidecar-proxy/Dockerfile -t sidecar-proxy:latest docker

# Pinned to a specific patch version. Older envoy tags ship with stale baked
# Debian apt sources, breaking `apt-get install`:
#   - v1.31-latest (last pushed 2025-07-18) - original break (#736)
#   - v1.34.14 - libcurl4 deps (libbrotli1, libpsl5, librtmp1) unsatisfiable
# When the next bump is needed, build locally first to confirm
# `apt-get install -y --no-install-recommends ca-certificates curl python3` resolves cleanly.
FROM envoyproxy/envoy:v1.35.10

# Install CA certificates for TLS verification, curl for health checks, and
# Python 3 stdlib (python3-minimal omits json/urllib/ipaddress) for render_envoy.py.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      python3 \
    && rm -rf /var/lib/apt/lists/*

# Copy base Envoy JSON bootstrap and shared schema + renderer (ADR-080).
COPY sidecar-proxy/envoy.base.json /etc/envoy/envoy.base.json
COPY syn_tools_schema.py /usr/local/lib/syn-proxy/syn_tools_schema.py
COPY sidecar-proxy/render_envoy.py /usr/local/lib/syn-proxy/render_envoy.py

# Expose proxy port
EXPOSE 8081

# Health check
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD curl -f http://localhost:9901/ready || exit 1

# Run Envoy, after entrypoint.sh sets the platform-access route switch (ADR-072),
# renders /var/lib/syn-envoy-runtime/envoy.json, and validates it (ADR-080).
COPY --chmod=0755 sidecar-proxy/entrypoint.sh /usr/local/bin/syn-envoy-entrypoint.sh
ENTRYPOINT ["/usr/local/bin/syn-envoy-entrypoint.sh"]
# concurrency=2 instead of host-CPU default. Single-tenant selfhost does not
# need 16 worker threads; 2 keeps one free while another is parked on the
# ext_authz roundtrip. Saves 25-35MB RSS under load on a 16-core host.
CMD ["-c", "/var/lib/syn-envoy-runtime/envoy.json", "--log-level", "info", "--concurrency", "2"]
