# ADR-080: Generic Secure External Tool Connectors

- **Status**: Proposed
- **Date**: 2026-12-05
- **Related**:
  - [ADR-021-isolated-workspace-architecture.md](ADR-021-isolated-workspace-architecture.md) (isolated workspace containers)
  - [ADR-022-secure-token-architecture.md](ADR-022-secure-token-architecture.md) (shared Envoy credential-injection proxy)
  - [ADR-024-setup-phase-secrets.md](ADR-024-setup-phase-secrets.md) (setup-phase provider and GitHub secrets)
  - [ADR-045-secrets-management-standard.md](ADR-045-secrets-management-standard.md) (secrets management standard)
  - [ADR-059-nginx-gateway-two-port-auth-model.md](ADR-059-nginx-gateway-two-port-auth-model.md) (internal network trust boundary)
  - [ADR-062-architectural-fitness-function-standard.md](ADR-062-architectural-fitness-function-standard.md) (architectural fitness functions)
  - [ADR-070-credential-rotation.md](ADR-070-credential-rotation.md) (credential rotation without restart)
  - [ADR-072-workspace-platform-access.md](ADR-072-workspace-platform-access.md) (workspace access to the Syntropic137 API; distinct from [ADR-072-execution-hosting-and-upgrade-without-drain.md](ADR-072-execution-hosting-and-upgrade-without-drain.md))
  - [ADR-078-command-phase.md](ADR-078-command-phase.md) (non-LLM command phases sharing the same workspace)

All file and line references below are to `origin/main` at `45d09d83a`.

## Context

Workspaces running agent or command phases frequently need to invoke external HTTP/REST tools owned by the operator's deployment: remote build/test runners, internal search or artifact services, ticketing APIs, or third-party SaaS endpoints. Today, a deployment has only two bad options:

1. **Inject raw tool tokens into workspace containers.** This directly violates the zero-trust credential principle of `ADR-022-secure-token-architecture.md`: any prompt injection, compromised dependency, or shell log inside the sandbox can exfiltrate the secret.
2. **Fork `envoy.yaml` and `token_injector.py` per deployment.** Today's shared proxy (`docker/sidecar-proxy/envoy.yaml`) and `ext_authz` service (`docker/token-injector/token_injector.py`) hardcode only Anthropic, GitHub passthrough, and the `SYN_PLATFORM_ACCESS_ENABLED` platform API route (`ADR-072-workspace-platform-access.md`). Hardcoding any specific deployment tool into Syntropic137 core would couple the platform to private infrastructure.

Inspecting `origin/main` (`45d09d83a`) also reveals six concrete security and architectural gaps in the existing proxy stack that must be closed before exposing arbitrary external tools through `envoy-proxy`:

1. **Cross-route credential spoofing (G1).** `docker/sidecar-proxy/envoy.yaml:258-262` forwards both `host` and `x-forwarded-host` to `ext_authz` without stripping client-supplied `x-forwarded-host`, and `docker/token-injector/token_injector.py:153` prefers `x-forwarded-host` over `host` (`self.headers.get("x-forwarded-host") or self.headers.get("host", "")`). A workspace can route a request to one Envoy virtual host (via `Host`) while supplying a different `X-Forwarded-Host` so `token-injector` returns the wrong service's credential.
2. **Filter ordering exposes `token-injector` to DoS.** In `docker/sidecar-proxy/envoy.yaml:245-294`, `envoy.filters.http.ext_authz` (`:250`) runs *before* `envoy.filters.http.local_ratelimit` (`:272`), and `docker/token-injector/token_injector.py:33,201` runs a single-threaded `http.server.HTTPServer` with no socket read timeout. A single stalled or flooding workspace can starve credential injection for all concurrent executions (directly conflicting with `docs/north-star.md`: 20 to 1,000 concurrent executions).
3. **Missing TLS hostname SAN verification on upstream clusters.** `docker/sidecar-proxy/envoy.yaml:322-400` sets `sni` and `trusted_ca` on `anthropic_api`, `github_api`, `github_raw`, and `github_https`, but omits `match_typed_subject_alt_names`. Envoy validates the CA chain without enforcing that the presented leaf certificate's DNS SAN matches the target hostname.
4. **Path-normalization and HTTP/1.1 framing gaps.** The `http_proxy` `HttpConnectionManager` (`docker/sidecar-proxy/envoy.yaml:81-86`) does not set `normalize_path: true`, `merge_slashes: true`, `path_with_escaped_slashes_action: REJECT_REQUEST`, or `http_protocol_options.allow_chunked_length: false`. Adding path-scoped tool routes without these controls would invite path-traversal (`/v1/../admin`, `%2f`) and request-smuggling bypasses.
5. **Env-var-only secrets and short-form compose mount constraint.** `token-injector` reads secrets only from fixed environment variables (`docker/token-injector/token_injector.py:73-80`, `docker/docker-compose.yaml:323-325`), which leaks secrets into container environment metadata (`docker inspect`) and prevents operators from registering arbitrary tools without editing `docker-compose.yaml`. Meanwhile, `scripts/generate_published_compose.py:148-159` (`_merge_volume_mounts`) currently raises `ValueError` on long-form compose volume mounts, blocking declarative `read_only` directory bind mounts with `create_host_path: false`.
6. **Stale documentation and brittle YAML config.** `docker/sidecar-proxy/README.md` inaccurately describes `agent-net` as internal with no external egress (`:8,28`) and documents an unimplemented `SYN_PROXY_EXTRA_SERVICES` env var (`:140-152`), whereas `docker/docker-compose.yaml:334-339` and `ADR-072-workspace-platform-access.md:75-76` document that `agent-net` is intentionally non-internal today. Furthermore, `docker/sidecar-proxy/Dockerfile:12-18` ships `envoyproxy/envoy:v1.35.10` with only `ca-certificates` and `curl`, so rendering dynamic Envoy routes should avoid third-party YAML parsers or fragile text templating.

## Decision

Introduce **External Tool Connectors** as a **tool-agnostic platform primitive** on Syntropic137's shared `envoy-proxy` + `token-injector` boundary. Syntropic137 core NEVER hardcodes any deployment-specific tool, private hostname, internal IP address, or third-party service schema; operators declare tools purely via deployment configuration and host-mounted secret files.

### D1. Honest Phase 1 Threat Model and Explicit Scope Boundary

Phase 1 delivers immediate credential isolation for external tools without overstating the broader workspace network boundary:

**What Phase 1 guarantees:**

1. **External tool credentials never enter workspace sandboxes.** Tool secrets exist only in `0600` regular files mounted read-only into `token-injector`, never in workspace environments, setup scripts, filesystem mounts, or `envoy-proxy`.
2. **No cross-route credential spoofing (fixes G1 globally).** Client-supplied `x-forwarded-host` is stripped before `ext_authz`, and `token-injector` authorizes strictly on `Host` across Anthropic, GitHub passthrough, and all registered tools.
3. **Strict per-tool request confinement.** Proxied tool traffic is restricted to declared `<name>.tool.syn` virtual hosts, normalized path boundaries, allowlisted HTTP methods, bounded request timeouts, and validated upstream destination classes.
4. **No client credential leakage to external tools.** Pre-injection header stripping removes client-supplied `authorization`, `x-api-key`, `cookie`, and the tool's configured auth header on tool routes before `ext_authz` injects the tool's own credential.
5. **Proxy-enforced private-network access (when paired with host egress fencing).** Because `agent-net` is not `internal: true`, deployments that expose private-network (`tailscale_http`) tools enforce host firewall rules (`INPUT` and `FORWARD`/`DOCKER-USER`, IPv4 and IPv6) dropping direct workspace traffic to `100.64.0.0/10`, `169.254.0.0/16`, IPv6 ULA/link-local, and non-proxy host ports while allowing `envoy-proxy` egress to declared tool endpoints.

**What Phase 1 explicitly does NOT claim (out of scope / governed elsewhere):**

1. **Existing provider and GitHub setup-phase credentials** remain governed by `ADR-024-setup-phase-secrets.md` (and `#725` for a future per-workspace GitHub credential sidecar).
2. **General `agent-net` public internet egress** remains open (`docker/docker-compose.yaml:334-339`, `ADR-072-workspace-platform-access.md:75-76`); locking `agent-net` to `internal: true` is separate work.
3. **Deployment-wide tool scope (single-tenant).** In Phase 1, any workspace in a deployment can invoke any tool registered in that deployment's `tools.json`. Per-workflow/per-phase RBAC is Phase 2 (D8).
4. **Bounded request/response HTTP/REST tools only.** Timeouts are capped at `1..120` seconds. Long-lived streaming protocols (SSE, WebSocket, streaming MCP) are deferred to Phase 2 (D8).
5. **Restart-based config reload.** Updating `tools.json` or rotating a tool secret requires restarting `envoy-proxy` and `token-injector` in Phase 1; hot reload without restart is Phase 2 (D8).

### D2. Shared Typed Schema, Directory Mounts, and `secret_file`-Only Secrets

A single stdlib-only, strictly typed Python validator module (`docker/syn_tools_schema.py`) is copied into **both** `docker/sidecar-proxy` and `docker/token-injector` images so both containers parse, validate, and enforce the exact same contract without drift.

#### Mount Topology

| Host path (default / override) | Container path | Mounted in | Mode |
|---|---|---|---|
| `${SYN_TOOLS_DIR:-./tools-config}` (empty tracked dir in repo) | `/etc/syn-tools` | `envoy-proxy`, `token-injector` | `ro`, long-form bind (`create_host_path: false`) |
| `${SYN_TOOLS_SECRETS_DIR:-./tools-secrets}` (empty tracked dir in repo) | `/run/syn-tool-secrets` | **`token-injector` ONLY** | `ro`, long-form bind (`create_host_path: false`) |

Directory mounts are chosen over single-file mounts for two operational reasons:

1. **Clean zero-tool default.** If `/etc/syn-tools/tools.json` is absent, both services start normally with zero external tools registered, without Docker creating a stray host directory where a missing file was expected.
2. **Atomic updates without stale inode traps.** Replacing `tools.json` or a secret file via atomic `mv` inside the mounted directory is immediately visible on container restart without breaking a file-level bind inode.

To publish these mounts cleanly in `docker/docker-compose.syntropic137.yaml`, `scripts/generate_published_compose.py` extends `_merge_volume_mounts()` (`:148-159`), `_drop_repo_only_handoffs()` (`:221-234`), and `_rewrite_paths()` (`:247-262`) to support Compose long-form volume dicts (`type: bind`, `source`, `target`, `read_only: true`, `bind: { create_host_path: false }`) alongside existing short-form strings, merging by container `target`.

#### `tools.json` Schema and Validation Rules

`/etc/syn-tools/tools.json` must be UTF-8 JSON (max 64 KiB) matching:

```json
{
  "version": 1,
  "tools": [
    {
      "name": "example-tool",
      "upstream": {
        "class": "public_https",
        "url": "https://api.example.com"
      },
      "allowed_paths": ["/v1/items", "/v1/health"],
      "allowed_methods": ["GET", "POST"],
      "timeout_seconds": 30,
      "auth": {
        "type": "bearer",
        "secret_file": "example-tool"
      }
    }
  ]
}
```

`syn_tools_schema.py` enforces every invariant below and fails startup on any violation:

- **Strict JSON parsing:** Reject duplicate JSON keys at every object nesting level via `object_pairs_hook`, reject unknown fields, reject booleans-as-integers (`isinstance(v, bool)`), reject non-finite numbers (`NaN`, `Infinity`), and reject ASCII control characters (`< 0x20` or `0x7f`) in every string.
- **Version and cardinality:** `version` must be integer `1`. `tools` must be a list of `0..32` unique entries (keeping Envoy's cluster/route memory comfortably inside its `80m` selfhost limit in `docker/docker-compose.selfhost.yaml:166`).
- **Tool name and synthetic host:** `name` must match `^[a-z0-9][a-z0-9-]{0,31}$`, be unique across `tools`, and must NOT be a reserved name (`envoy-proxy`, `anthropic`, `github`, `syn-platform`). Each tool maps strictly to the synthetic Envoy virtual host domains `["<name>.tool.syn", "<name>.tool.syn:80"]`.
- **Upstream URL hygiene:** `upstream.url` must contain no userinfo (`user:pass@`), no query string (`?`), no fragment (`#`), and no base path (empty or `/` only; path scoping belongs exclusively in `allowed_paths`).
- **`allowed_paths`:** Non-empty list (max 32 entries) of canonical path prefixes starting with `/`, with no `..` or `.` segments, no `//`, no percent-encoding (`%`), no query/fragment, and no trailing `/` (except literal `/` if explicitly configured). Each non-root prefix `/a/b` uses path-boundary matching: it matches `/a/b` and `/a/b/...`, never `/a/bfoo`.
- **`allowed_methods`:** Non-empty deduplicated list of uppercase HTTP methods from the closed safe set `{"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}` (`CONNECT` and `TRACE` are unconditionally forbidden).
- **`timeout_seconds`:** Integer in `1..120`.
- **`auth`:** Discriminated union on `auth.type`:
  - `"bearer"`: requires `secret_file`; injects `Authorization: Bearer <secret>`.
  - `"header"`: requires `header_name` and `secret_file`, with optional `scheme` (ASCII token, no whitespace/control chars; if set, injects `<scheme> <secret>`, otherwise `<secret>`). `header_name` must be `authorization`, `x-api-key`, or match `^x-[a-z0-9-]+$` (case-normalized lowercase, max 64 chars) and MUST NOT be a reserved/hop-by-hop/internal header (`host`, `cookie`, `connection`, `content-length`, `transfer-encoding`, `x-forwarded-*`, `x-real-ip`, `x-envoy-*`, `x-syn-*`).
  - `"none"`: explicitly unauthenticated tool (no `secret_file`); no credential header is injected.

#### `secret_file`-Only Secret Handling

Phase 1 loads external tool secrets **exclusively from mounted regular files**, never from environment variables:

1. `secret_file` must be a strict basename matching `^[A-Za-z0-9._-]+$` (never `.` or `..`, no path separators) resolved under `/run/syn-tool-secrets/`.
2. `token-injector` opens the file with `O_RDONLY | O_NOFOLLOW` (rejecting symlinks), verifies `S_ISREG(st.st_mode)` (rejecting FIFOs, sockets, devices, directories), verifies size `<= 4096` bytes, strips at most one trailing `\n`, and rejects empty values or any remaining `\r`, `\n`, `\x00`, or ASCII control characters (`< 0x20`, `0x7f`) in either `scheme` or secret value (preventing HTTP header/CRLF injection).
3. Operators store host files as mode `0600` (readable only by the container's runtime UID). `token-injector` logs a warning if group/other permission bits are set, and never logs secret contents.
4. **Fail-closed on missing or invalid secrets:** `envoy-proxy` does not mount `/run/syn-tool-secrets` and never reads secrets. If a tool requiring auth has a missing, empty, or invalid secret file, `token-injector` marks that tool unavailable, logs a structured error (naming only the tool and failure class, never the value), and refuses every request to that tool with `403`.
5. **Generation parity logging:** Both `envoy-proxy` (via `render_envoy.py`) and `token-injector` log the SHA-256 hex digest of `/etc/syn-tools/tools.json` at startup (or `none` when absent) so operators and automated probes can verify both containers loaded the same tool generation.

Why `secret_file` instead of environment variables? First, adding a new tool never requires adding tool-specific environment variable names to `docker-compose.yaml` or `docker-compose.syntropic137.yaml`. Second, secrets stay out of `docker inspect` container metadata and process environments.

### D3. Destination Classes and Connection-Time SSRF Defense

Every tool declares an explicit `upstream.class` that determines both validation rules and Envoy cluster topology:

| Class | Allowed `upstream.url` | Envoy cluster & transport | SSRF / rebinding protection |
|---|---|---|---|
| `tailscale_http` | `http://<ipv4>:<port>` where `<ipv4>` is a canonical dotted-decimal `ipaddress.IPv4Address` (`str(ip) == host`, rejecting octal/hex/short forms) inside `100.64.0.0/10` (RFC 6598 / Tailscale CGNAT) and `<port>` is explicit `1..65535` | `STATIC` cluster (zero DNS), plaintext HTTP over host WireGuard Tailscale tunnel | No DNS resolution at all (immune to DNS rebinding). Host firewall (D1) blocks direct workspace access to `100.64.0.0/10` while permitting `envoy-proxy` to reach declared tool endpoints. |
| `public_https` | `https://<hostname>[:<port>]` where `<hostname>` is a valid multi-label RFC 1123 public DNS name (never an IPv4/IPv6 literal, never `localhost`, never single-label Docker service names such as `api`/`redis`/`minio`/`gateway`, never `.local`, `.internal`, `.localhost`, `.arpa`, `.syn`, `.tool.syn`), port `1..65535` (default `443`) | `LOGICAL_DNS` cluster (`dns_lookup_family: V4_ONLY`) with `UpstreamTlsContext`: `trusted_ca: /etc/ssl/certs/ca-certificates.crt`, `sni: <hostname>`, and explicit `match_typed_subject_alt_names` (`san_type: DNS`, exact `<hostname>`) | Startup DNS check in `render_envoy.py` rejects/flags private, loopback, link-local/IMDS, CGNAT, or IPv6 ULA/link-local resolutions; **connection-time** host egress policy on `envoy-proxy` drops egress to RFC 1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), loopback (`127.0.0.0/8`), link-local/IMDS (`169.254.0.0/16`), IPv6 ULA/link-local (`fc00::/7`, `fe80::/10`), and non-declared internal targets (preserving `token-injector`, `syn-platform`, and declared `tailscale_http` endpoints). |

As part of implementing D3, `match_typed_subject_alt_names` (exact DNS SAN match) is also backported to the four existing HTTPS clusters (`anthropic_api`, `github_api`, `github_raw`, `github_https`) so all upstream TLS clusters enforce full hostname verification.

### D4. Structured JSON Envoy Bootstrap and Filter-Chain Hardening

#### Bootstrap Generation and Validation

1. Replace `docker/sidecar-proxy/envoy.yaml` with structured JSON `docker/sidecar-proxy/envoy.base.json`. Envoy v3 accepts JSON bootstrap natively, avoiding both a YAML parser dependency in the proxy image and fragile string/text splicing.
2. Update `docker/sidecar-proxy/Dockerfile` (staying pinned to `envoyproxy/envoy:v1.35.10`) to install `python3-minimal` alongside `ca-certificates` and `curl`, copy `syn_tools_schema.py` and `render_envoy.py`, and point `CMD` at `/var/lib/syn-envoy-runtime/envoy.json` (retaining `--log-level info --concurrency 2`).
3. Update `docker/sidecar-proxy/entrypoint.sh` to:
   - Keep the existing `SYN_PLATFORM_ACCESS_ENABLED` runtime switch (`ADR-072-workspace-platform-access.md`) intact on `/var/lib/syn-envoy-runtime/envoy/syn_platform/access_enabled` with no `admin_layer` and loopback-only admin (`127.0.0.1:9900`, `9901` serving only `GET /ready`).
   - Run `render_envoy.py` to merge `envoy.base.json` with `/etc/syn-tools/tools.json` (if present) into `/var/lib/syn-envoy-runtime/envoy.json`.
   - Validate the rendered config with **`/usr/local/bin/envoy --mode validate -c /var/lib/syn-envoy-runtime/envoy.json`** before `exec /usr/local/bin/envoy "$@"`. Any schema or Envoy config error fails container startup immediately rather than running a broken proxy.

#### HTTP Connection Manager and Filter Order

On the `http_proxy` listener (`0.0.0.0:8081`):

- **HCM normalization and framing:**
  - `normalize_path: true`
  - `merge_slashes: true`
  - `path_with_escaped_slashes_action: REJECT_REQUEST`
  - `http_protocol_options: { allow_chunked_length: false }`
- **Filter chain order (strictly enforced):**
  1. **`envoy.filters.http.local_ratelimit`** (moved *before* `ext_authz` so rate limits shield `token-injector` from burst/DoS floods).
  2. **`envoy.filters.http.header_mutation`** (runs *before* `ext_authz`):
     - Globally removes client-supplied `x-forwarded-host` on every request (closes G1 at the proxy boundary).
     - On external tool routes, applies per-route `HeaderMutationPerRoute` removing client-supplied `authorization`, `x-api-key`, `cookie`, and (if distinct) the tool's configured `auth.header_name` **before** `ext_authz` runs.
     - *Why `header_mutation` before `ext_authz` instead of route `request_headers_to_remove`?* Envoy evaluates `Route.request_headers_to_remove` inside the `router` filter *after* `ext_authz` has appended injected headers; putting `authorization` or `x-api-key` in `Route.request_headers_to_remove` would strip the credential `token-injector` just injected. Using per-route `HeaderMutationPerRoute` *before* `ext_authz` guarantees client credentials are stripped before injection, `ext_authz`'s injected credential reaches upstream intact, and existing `syn-platform` / `github` routes keep passing their own workspace credentials untouched.
  3. **`envoy.filters.http.ext_authz`** (`failure_mode_allow: false`):
     - `authorization_request.allowed_headers`: **ONLY `host`** (`x-forwarded-host` is removed).
     - `authorization_response.allowed_upstream_headers`: baseline `x-api-key`, `authorization`, `x-syn-execution-id`, plus the deduplicated set of validated custom `auth.header_name` values declared across `tools.json`.
  4. **`envoy.filters.http.router`**.

#### Per-Tool Virtual Host Routes and Clean 404/405 Fallbacks

For each tool `<name>`, `render_envoy.py` generates one virtual host `tool_<name>` matching domains `["<name>.tool.syn", "<name>.tool.syn:80"]` with routes in strict precedence order:

1. **Allowed path + allowed method:** For each `path` in `allowed_paths`, match using `path_separated_prefix: "<path>"` (or `prefix: "/"` only when `/` is explicitly listed) AND `:method` header `safe_regex_match` matching `^(M1|M2|...)$`. Forward to cluster `tool_<name>` with `timeout: "<timeout_seconds>s"`, `host_rewrite_literal: "<upstream_host>"` (or `"<upstream_host>:<port>"` when non-default port for the scheme), and pre-`ext_authz` `HeaderMutationPerRoute` stripping client auth headers (`authorization`, `x-api-key`, `cookie`, and the tool's auth header). For `auth.type == "none"`, set `ExtAuthzPerRoute { disabled: true }` as well (or let `token-injector` approve with empty headers — disabling `ext_authz` avoids an unnecessary hop while still enforcing Envoy's path/method/header-strip policy).
2. **Disallowed method on an allowed path -> `405 Method Not Allowed`:** For each `path` in `allowed_paths`, a fallback route matching the same path with no `:method` restriction returns `direct_response: { status: 405 }` with `ExtAuthzPerRoute { disabled: true }` (never invokes `token-injector`, zero credentials ever fetched or leaked).
3. **Disallowed path -> `404 Not Found`:** Catch-all `prefix: "/"` returns `direct_response: { status: 404 }` with `ExtAuthzPerRoute { disabled: true }`.

The global catch-all `blocked` virtual host (`domains: ["*"]`, status `403`) also sets `ExtAuthzPerRoute { disabled: true }` so unknown hosts are rejected locally at Envoy without calling `token-injector`.

### D5. Hardened `token-injector`

`docker/token-injector/token_injector.py` is hardened as follows:

1. **Concurrent, bounded server:** Replace `HTTPServer` with `ThreadingHTTPServer` (`daemon_threads = True`, `allow_reuse_address = True`) and set an explicit per-connection socket read deadline (`timeout = 5.0` on `TokenInjectorHandler`), preventing slowloris or concurrent workspace checks from blocking the proxy.
2. **Host-only authorization (G1 defense in depth):** Read ONLY the `Host` header (never `X-Forwarded-Host`). Reject missing, duplicate, whitespace/control-char, or malformed `Host` headers with `403`. Preserve exact `envoy-proxy:8081` normalization (stripping port only when the port matches the expected port for that authority: `:8081` for `envoy-proxy`, `:443` for HTTPS hosts, `:80` for `<name>.tool.syn`).
3. **Shared schema & defense-in-depth enforcement:** Load `/etc/syn-tools/tools.json` via `syn_tools_schema.py` and load `/run/syn-tool-secrets/<secret_file>` under the D2 rules. For `<name>.tool.syn`, verify both HTTP method (`self.command`) and normalized request path against the tool's `allowed_methods` and `allowed_paths` in addition to Envoy's route matching, failing closed (`403`) if the method/path is disallowed or the secret is missing/invalid.
4. **Protocol hygiene:** Preserve bodyless `HEAD` denial responses (`token_injector.py:185-191`), sanitize log fields, and never include secret values in logs or error bodies.

### D6. Explicit Agent Invocation Contract

Workspace containers do not set global `HTTP_PROXY` (`docker/sidecar-proxy/envoy.yaml:227-231`, `ADR-072-workspace-platform-access.md:54`), and `*.tool.syn` is a synthetic authority that does not exist in DNS.

Agents and command phases (`ADR-078-command-phase.md`) invoke registered external tools explicitly through the Envoy proxy listener:

```sh
curl --noproxy '' --proxy http://envoy-proxy:8081 http://<tool>.tool.syn/<path>
```

- `--proxy http://envoy-proxy:8081` directs the HTTP client to connect to `envoy-proxy:8081` over `agent-net` and send a proxy-form HTTP/1.1 request carrying `Host: <tool>.tool.syn`, avoiding any DNS lookup of `<tool>.tool.syn` inside the workspace.
- `--noproxy ''` ensures any ambient `NO_PROXY` environment variable cannot bypass the proxy for `.syn` hosts.
- Programmatic HTTP clients (Python, Rust, Node) use the identical pattern: configure HTTP proxy `http://envoy-proxy:8081` (with no-proxy disabled for `.tool.syn`) and request `http://<tool>.tool.syn/<path>`.

### D7. Fitness Functions and Trust-Boundary Verification

The Phase 1 implementation must update existing architectural fitness tests (`ADR-062-architectural-fitness-function-standard.md`) and add trust-boundary verification against the pinned Envoy binary (`envoyproxy/envoy:v1.35.10`):

1. **Updated fitness tests:**
   - `ci/fitness/infrastructure/test_proxy_method_agreement.py`: read `envoy.base.json`, verify static routes remain method-agnostic while rendered external-tool routes and `token_injector.py` derive their method rules from the single shared `syn_tools_schema.py` contract.
   - `ci/fitness/infrastructure/test_platform_route_is_switched.py` and `test_proxy_hostname_agreement.py`: read `envoy.base.json` and keep all ADR-072 and proxy-hostname invariants green.
   - `docker/sidecar-proxy/README.md`: update to accurately reflect `agent-net` egress, `envoy.base.json` + `tools.json`, and remove stale `SYN_PROXY_EXTRA_SERVICES` claims.
2. **Unit tests:** Exhaustive coverage of `syn_tools_schema.py`, `render_envoy.py`, `token_injector.py`, and `generate_published_compose.py` long-form volume merging (all invalid JSON/URL/IP/SAN/control-char/symlink/missing-secret/path-traversal/reserved-name edge cases).
3. **Pinned Envoy `v1.35.10` raw-wire integration tests:**
   - Agent invocation via `curl --noproxy '' --proxy http://envoy-proxy:8081 http://<tool>.tool.syn/...`.
   - Bidirectional `X-Forwarded-Host` spoofing (tool -> Anthropic/GitHub and Anthropic -> tool).
   - Raw-wire smuggling and normalization: duplicate/conflicting `Host`, absolute-URI vs `Host` mismatch, `Content-Length` + `Transfer-Encoding`, conflicting `Content-Length`, `/v1/../admin` and `%2f` escaped slashes, disallowed method (`405`), disallowed path (`404`), client `Authorization`/`X-Api-Key`/`Cookie` stripped before injection, and wrong-hostname TLS certificate rejected by `match_typed_subject_alt_names`.
   - Regression tests with both `SYN_PLATFORM_ACCESS_ENABLED=true` and `false` verifying zero interference with `ADR-072-workspace-platform-access.md`.

### D8. Phase 2 Roadmap (Explicitly Deferred)

Phase 1 establishes the minimal, audited foundation. The following capabilities are deferred to Phase 2 without breaking Phase 1 `tools.json` deployments:

1. **Control-plane API and Dashboard UI (`/api/v1/tools`):** CRUD registration, validation, status inspection, and secret-health reporting through `syn-api` and the dashboard UI instead of editing host files by hand.
2. **Per-workflow / per-phase tool RBAC:** Workflows declare `tools: [...]` per phase (mirroring `platform_access` in `ADR-072-workspace-platform-access.md` §5). Envoy or the workspace runtime attaches a platform-signed workspace identity header (or short-lived workspace token) that `token-injector` verifies before authorizing tool credentials, preventing unrelated workflows from calling privileged tools.
3. **Hot reload without container restart:** Dynamic Envoy configuration reload (xDS or validated reload) and atomic secret/config reload in `token-injector`, aligned with `ADR-070-credential-rotation.md`.
4. **1Password secret references:** Resolve tool secrets via `op://` references in `token-injector` / control plane, aligned with `ADR-045-secrets-management-standard.md`, replacing host-managed flat files.
5. **Per-tool audit logs and telemetry:** Structured audit records correlating tool name, normalized path, status, latency, `execution_id`, and `session_id` into Syntropic137 observability.
6. **Bounded streaming and MCP support:** Support for SSE and streaming MCP tool connectors with explicit stream idle timeouts, max stream durations, and frame/body limits.

## Consequences

### Positive

- **Zero coupling to private tools:** Syntropic137 remains completely tool-agnostic while supporting any operator's HTTP/REST services (both public HTTPS APIs and private Tailscale services).
- **Eliminates existing proxy security gaps:** Fixes G1 (`X-Forwarded-Host` spoofing), adds DNS SAN verification to all existing HTTPS upstream clusters, moves rate limiting ahead of `ext_authz`, removes single-threaded head-of-line blocking in `token-injector`, and enables Envoy path normalization and strict HTTP/1.1 framing.
- **No secret leakage via container env or compose sprawl:** `secret_file` mounts keep tool credentials out of `docker inspect` and eliminate per-tool env-var plumbing in compose files.
- **Single source of truth across containers:** Sharing `syn_tools_schema.py` between `sidecar-proxy` and `token-injector`, plus startup SHA-256 hash logging and `envoy --mode validate`, prevents Envoy/injector configuration drift.

### Negative / Trade-offs

- **Slightly larger `sidecar-proxy` image:** Adding `python3-minimal` to `docker/sidecar-proxy/Dockerfile` increases image size modestly (~15-25 MB) in exchange for zero-dependency structured JSON rendering and shared schema validation at startup.
- **Restart required on tool config or secret updates in Phase 1:** Operators must restart `envoy-proxy` and `token-injector` after editing `tools.json` or rotating secret files until Phase 2 hot reload lands.
- **Deployment-wide trust scope in Phase 1:** Every workspace in a deployment shares access to all tools registered in `tools.json`; operators running multi-tenant or mixed-trust workflows must wait for Phase 2 per-phase RBAC (or isolate deployments).
- **Host firewall responsibility for `tailscale_http` and `public_https` SSRF:** Because `agent-net` is not `internal: true` and Envoy's `LOGICAL_DNS` does not itself block rebinding to private IPs after startup, production operators must maintain the documented host firewall rules on `agent-net` and `envoy-proxy` egress.

## Appendix: Non-Normative Deployment Example

The following **non-normative** example illustrates how a deployment operator configures both a `tailscale_http` tool (a remote build service using RFC 6598 placeholder address `100.64.0.10:7878`) and a `public_https` tool. Neither tool exists in Syntropic137 core.

`/etc/syn-tools/tools.json` (mounted from `${SYN_TOOLS_DIR}` into both `envoy-proxy` and `token-injector`):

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
    },
    {
      "name": "docs-search",
      "upstream": {
        "class": "public_https",
        "url": "https://api.example.com"
      },
      "allowed_paths": ["/v1/search"],
      "allowed_methods": ["POST"],
      "timeout_seconds": 15,
      "auth": {
        "type": "header",
        "header_name": "x-api-key",
        "secret_file": "docs-search"
      }
    }
  ]
}
```

Host secret files (mode `0600`, inside `${SYN_TOOLS_SECRETS_DIR}`, mounted read-only **only** into `token-injector` at `/run/syn-tool-secrets`):

```text
/run/syn-tool-secrets/build-service   # single-line raw bearer token (0600)
/run/syn-tool-secrets/docs-search     # single-line raw API key (0600)
```

Workspace invocation:

```sh
# Health check against the private Tailscale tool (Bearer token injected by token-injector)
curl --noproxy '' --proxy http://envoy-proxy:8081 http://build-service.tool.syn/v1/health

# Submit a job
curl --noproxy '' --proxy http://envoy-proxy:8081 \
  -X POST -H 'Content-Type: application/json' \
  -d '{"repo":"example/repo","op":"test"}' \
  http://build-service.tool.syn/v1/jobs

# Disallowed method -> 405 from Envoy (token-injector not called)
curl --noproxy '' --proxy http://envoy-proxy:8081 -X DELETE http://build-service.tool.syn/v1/jobs

# Disallowed path -> 404 from Envoy (token-injector not called)
curl --noproxy '' --proxy http://envoy-proxy:8081 http://build-service.tool.syn/admin
```
