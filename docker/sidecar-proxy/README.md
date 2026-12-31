# Shared Envoy Proxy for Secure Credential Injection (ISS-43, ADR-072, ADR-080)

This directory contains the shared Envoy proxy configuration and startup renderer that inject credentials into outbound HTTP requests from workspace containers. Workspaces never hold external tool credentials or provider API keys in their environment or filesystem.

## Architecture

```text
Workspace Container (agent-net)
  ANTHROPIC_BASE_URL=http://envoy-proxy:8081
  External tools: curl --noproxy '' --proxy http://envoy-proxy:8081 http://<tool>.tool.syn/<path>
  NO external tool secrets in env or mounts
    │
    ▼
Shared Envoy Proxy (envoy-proxy:8081 — bridges agent-net + default/syn-internal)
  ├─ HCM hardening: normalize_path, merge_slashes, REJECT_REQUEST on escaped slashes,
  │                 request_headers_timeout=10s, allow_chunked_length=false
  ├─ local_ratelimit (before ext_authz)
  ├─ header_mutation (strips client x-forwarded-host & x-syn-tools-generation globally;
  │                   on *.tool.syn strips client auth headers and stamps generation SHA-256)
  ├─ ext_authz → token-injector:9002 (Host-only auth, bounded concurrency, 5s header deadline)
  │   ├─ api.anthropic.com / envoy-proxy → injects x-api-key or Authorization: Bearer
  │   ├─ api.github.com / github.com / raw.githubusercontent.com → passthrough (ADR-024)
  │   ├─ <name>.tool.syn → checks x-syn-tools-generation, method, path; injects secret_file credential
  │   └─ * → 403 Forbidden (local direct_response; ext_authz disabled)
  └─ Upstream (TLS with trusted_ca + exact DNS SAN verification, or Tailscale STATIC HTTP)
```

### Network Boundary (Honest Phase 1 Posture — ADR-080 D1)

`agent-net` is intentionally **not** `internal: true` today (`docker/docker-compose.yaml`, `ADR-072-workspace-platform-access.md`): workspaces have general public internet egress (e.g. `git`, `pip`, `npm`). Security guarantees on this proxy boundary are:

1. **External tool secrets never enter workspaces.** Secret files live in mode `0600` regular files mounted read-only at `/run/syn-tool-secrets` inside **`token-injector` ONLY** (never `envoy-proxy`, never workspaces).
2. **No cross-route credential spoofing (G1).** Envoy strips client-supplied `x-forwarded-host` before `ext_authz`, and `token-injector` authorizes strictly on `Host`.
3. **Generation parity across restarts.** Envoy stamps `x-syn-tools-generation: <sha256(tools.json)>` before `ext_authz` (and removes it before forwarding upstream), and `token-injector` enforces a constant-time match (`403` on mismatch).
4. **Private-network egress fencing.** Deployments exposing `tailscale_http` (`100.64.0.0/10`) or `public_https` tools must enforce host firewall rules (`INPUT` + `FORWARD`/`DOCKER-USER`, IPv4 + IPv6) blocking direct workspace traffic to `100.64.0.0/10`, `169.254.0.0/16`, RFC 1918, and IPv6 ULA/link-local while allowing `envoy-proxy` egress only to explicitly declared tool endpoints (see `docs/adrs/ADR-080-external-tool-connectors.md` D1 & D3).

## Files

| File | Purpose |
|------|---------|
| `envoy.base.json` | Structured Envoy v3 JSON bootstrap (listeners, static virtual hosts, hardened HCM, TLS SAN clusters) |
| `render_envoy.py` | Merges `envoy.base.json` with `/etc/syn-tools/tools.json` using `docker/syn_tools_schema.py` |
| `entrypoint.sh` | Sets `SYN_PLATFORM_ACCESS_ENABLED` switch (ADR-072), runs `render_envoy.py`, validates with `envoy --mode validate`, and execs Envoy |
| `Dockerfile` | Builds `sidecar-proxy` from `docker/` build context (pinned `envoyproxy/envoy:v1.35.10`) |

The shared validator lives at `docker/syn_tools_schema.py` and the `ext_authz` service lives at `docker/token-injector/`.

## Building Locally

Both `sidecar-proxy` and `token-injector` share the `docker/` build context so both package the single `docker/syn_tools_schema.py`:

```bash
docker build -f docker/sidecar-proxy/Dockerfile -t sidecar-proxy:latest docker
docker build -f docker/token-injector/Dockerfile -t token-injector:latest docker
```

## External Tool Connectors (`tools.json`)

Operators declare external tools in `${SYN_TOOLS_DIR:-./tools-config}/tools.json` (mounted read-only at `/etc/syn-tools` in both `envoy-proxy` and `token-injector`) and place single-line secret files (mode `0600`) in `${SYN_TOOLS_SECRETS_DIR:-./tools-secrets}` (mounted read-only at `/run/syn-tool-secrets` in `token-injector` **only**). When `tools.json` is absent, both services start cleanly with zero external tools registered.

Example `tools.json`:

```json
{
  "version": 1,
  "tools": [
    {
      "name": "build-service",
      "upstream": {
        "class": "tailscale_http",
        "url": "http://100.64.0.10:7878"
      },
      "allowed_paths": ["/v1/jobs", "/v1/health"],
      "allowed_methods": ["GET", "POST"],
      "timeout_seconds": 60,
      "auth": {
        "type": "bearer",
        "secret_file": "build-service"
      }
    }
  ]
}
```

### Invoking a Tool from a Workspace

Workspaces do not set a global `HTTP_PROXY`, and `*.tool.syn` is a synthetic authority that does not exist in DNS. Invoke tools explicitly through `envoy-proxy:8081`:

```bash
curl --noproxy '' --proxy http://envoy-proxy:8081 http://build-service.tool.syn/v1/health
```

- Allowed path + allowed method → forwarded upstream with injected credential.
- Allowed path + disallowed method → `405 Method Not Allowed` (local Envoy response; `token-injector` is not called).
- Disallowed path → `404 Not Found` (local Envoy response; `token-injector` is not called).
- Unregistered host → `403 Forbidden` (local Envoy response; `token-injector` is not called).

### A Tool for the Broker Only

With `"access": "broker"` a tool is not on port 8081 at all. It is on a second listener, on the Unix socket `/run/syn-tool-broker/broker.sock`, in the volume `tool_broker_socket` that only `envoy-proxy` and `api` mount (ADR-080 D9). Do not mount this volume anywhere else. The default is `"access": "workspace"`.

Updating `tools.json` or rotating a tool secret requires restarting both `envoy-proxy` and `token-injector` in Phase 1 (staggered restarts fail closed via `x-syn-tools-generation`).

## Static Allowed Hosts

| Host | Behavior |
|------|----------|
| `api.anthropic.com`, `envoy-proxy:8081` | Injects `x-api-key` or `Authorization: Bearer` via `token-injector` (`ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN`) |
| `envoy-proxy:8081/syn-platform/*` | Workspace platform API route gated by `SYN_PLATFORM_ACCESS_ENABLED` (ADR-072; `ext_authz` disabled) |
| `api.github.com`, `github.com`, `raw.githubusercontent.com` | Passthrough (agents use setup-phase repo-scoped installation tokens; ADR-024 / #725) |
| `<name>.tool.syn` | External Tool Connectors declared in `/etc/syn-tools/tools.json` (ADR-080), without those that have `"access": "broker"` |
| `*` | `403 Forbidden` |

## Readiness & Admin

The Envoy admin API is bound to loopback only (`127.0.0.1:9900`, ADR-072). Port `9901` exposes only `GET /ready` and returns `404` on all other paths:

```bash
curl -sf http://localhost:9901/ready
```

## See Also

- `docs/adrs/ADR-080-external-tool-connectors.md`
- `docs/adrs/ADR-072-workspace-platform-access.md`
- `docs/adrs/ADR-022-secure-token-architecture.md`
- `docs/adrs/ADR-024-setup-phase-secrets.md`
