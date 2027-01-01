# ADR-024: Setup Phase Secrets Pattern

## Status

Accepted (with limitations - see 2026-01-29 update below)

## Date

2025-12-15 (Updated: 2026-01-29, 2026-04-09, 2026-05-01, 2026-09-26)

## Context

The Syntropic137 executes agent code in isolated containers that need access to:

- **Claude API** - For LLM inference
- **GitHub API** - For repository operations (clone, commit, push, PR)

### Previous Approach (ADR-022)

ADR-022 proposed a **sidecar proxy pattern** (Envoy-based) where:
- Agent containers never hold raw API keys
- Sidecar proxy intercepts requests and injects tokens
- Token Vending Service issues short-lived, scoped tokens

While this provides excellent security, it introduces significant complexity:
- Additional Envoy container per workspace (~50MB RAM)
- Complex Envoy configuration (ext_authz filter, clusters, listeners)
- Token injection HTTP service
- Docker network orchestration
- New Docker image to build/maintain

**Estimated implementation: 2-3 days**

### Industry Research

We researched how production AI agent platforms handle this:

| Platform | Approach |
|----------|----------|
| **OpenAI Codex** | Secrets available during setup phase, **removed before agent runs** |
| **E2B** | Environment variables passed to sandbox (simpler, less secure) |
| **Devin** | GitHub App integration, platform manages tokens |

OpenAI Codex's approach is particularly elegant:
> "Secrets are stored with an additional layer of encryption and are only decrypted for task execution. **They are only available to setup scripts. For security reasons, secrets are removed from the environment when the agent is running.**"
> — [Codex Cloud Environments Docs](https://developers.openai.com/codex/cloud/environments/)

## Decision

Implement a **Setup Phase Secrets** pattern inspired by OpenAI Codex:

### 1. Two-Phase Execution Model

```
┌─────────────────────────────────────────────────────────────────┐
│                      WORKSPACE LIFECYCLE                        │
│                                                                 │
│  ┌──────────────────────────┐    ┌────────────────────────────┐ │
│  │     SETUP PHASE          │    │      AGENT PHASE           │ │
│  │                          │    │                            │ │
│  │  Secrets: AVAILABLE      │───▶│  Secrets: CLEARED          │ │
│  │                          │    │                            │ │
│  │  • Clone private repos   │    │  • Agent executes task     │ │
│  │  • Configure git creds   │    │  • Uses cached credentials │ │
│  │  • gh auth login         │    │  • No raw tokens in env    │ │
│  │  • pip install private   │    │  • Can push via git helper │ │
│  │                          │    │                            │ │
│  │  Duration: ~30 seconds   │    │  Duration: task-dependent  │ │
│  └──────────────────────────┘    └────────────────────────────┘ │
└─────────────────────────────────────────────────────────────────┘
```

### 2. GitHub App-Only Authentication

**GitHub authentication is EXCLUSIVELY via GitHub App installation tokens.**

No personal access tokens (`GH_TOKEN`, `GITHUB_TOKEN`) are supported. This:
- Reduces cognitive load (one clear auth path)
- Ensures consistent, auditable authentication (all commits from bot identity)
- Provides short-lived, scoped tokens (1 hour TTL)
- Enables per-repository permission scoping

### 3. Setup Script Configures Persistent Credentials

During setup phase, the GitHub App token is used to configure credential helpers that persist after the token is cleared:

```bash
#!/bin/bash
# setup.sh - Runs with secrets available

# Configure Git credential helper with GitHub App token
git config --global credential.helper store
echo "https://x-access-token:${GITHUB_APP_TOKEN}@github.com" > ~/.git-credentials
chmod 600 ~/.git-credentials

# Configure Git identity (from GitHub App bot)
git config --global user.name "${GIT_AUTHOR_NAME}"
git config --global user.email "${GIT_AUTHOR_EMAIL}"

# Configure gh CLI (for PR creation)
mkdir -p ~/.config/gh
cat > ~/.config/gh/hosts.yml << EOF
github.com:
    oauth_token: ${GITHUB_APP_TOKEN}
    user: ${GIT_AUTHOR_NAME}
    git_protocol: https
EOF
chmod 600 ~/.config/gh/hosts.yml

# Clone private repositories
git clone https://github.com/org/repo /workspace/repo

# Secrets will be CLEARED after this script completes
```

### 4. Token Lifecycle

```python
@dataclass
class SetupPhaseSecrets:
    """Secrets available only during setup phase."""

    # Short-lived GitHub App installation token (1 hour max)
    github_app_token: str

    # Claude API key (or short-lived token if using token vending)
    anthropic_api_key: str

    # Git identity (from GitHub App bot, non-sensitive)
    git_author_name: str
    git_author_email: str

    @classmethod
    async def create(cls, *, require_github: bool = True) -> SetupPhaseSecrets:
        """Create secrets using GitHub App.

        Args:
            require_github: If True, raises if GitHub App not configured

        Raises:
            GitHubAppNotConfiguredError: If require_github=True and App not configured
        """
        # Uses GitHub App to generate installation token
        # Bot identity is used for git commits
        ...


class WorkspaceService:
    async def create_workspace(
        self,
        execution_id: str,
    ) -> ManagedWorkspace:
        # 1. Create container WITHOUT secrets in environment
        container = await self._create_container(execution_id)

        # 2. Generate secrets using GitHub App
        secrets = await SetupPhaseSecrets.create()

        # 3. Run setup script WITH secrets
        await workspace.run_setup_phase(secrets)

        # 4. Secrets are CLEARED after setup phase
        # 5. Return workspace ready for agent
        return ManagedWorkspace(container)
```

### 5. Secret Clearing

After setup completes, secrets are aggressively cleared:

```python
async def _clear_secrets(self, container: Container) -> None:
    """Remove all traces of secrets from container."""

    # Clear shell history
    await container.exec(["rm", "-f", "/root/.bash_history", "/root/.zsh_history"])

    # Clear any temp files
    await container.exec(["rm", "-rf", "/tmp/secrets"])

    # Note: GITHUB_APP_TOKEN env var is NOT persisted across docker exec calls
    # Docker exec -e vars are ephemeral to that specific exec call

    # Note: Git credentials remain in ~/.git-credentials (by design)
    # This allows git push without exposing raw token to agent
```

### 6. GitHub App Token Generation

For GitHub operations, we use short-lived **installation access tokens**:

```python
class GitHubAppTokenProvider:
    """Generates short-lived tokens from GitHub App."""

    async def get_installation_token(
        self,
        installation_id: str,
        repository: str,
        permissions: dict[str, str],
    ) -> str:
        """Generate installation access token.

        - TTL: 1 hour (GitHub's limit)
        - Scoped to specific repository
        - Limited permissions (e.g., contents: write, pull_requests: write)
        """
        jwt = self._generate_app_jwt()

        response = await self._http.post(
            f"https://api.github.com/app/installations/{installation_id}/access_tokens",
            headers={"Authorization": f"Bearer {jwt}"},
            json={
                "repositories": [repository],
                "permissions": permissions,
            },
        )

        return response.json()["token"]
```

## Consequences

### Positive

✅ **Simple Implementation**
- No sidecar containers
- No Envoy configuration
- Standard Docker operations

✅ **Fast to Deploy**
- Can be implemented in hours, not days
- Unblocks E2E testing immediately

✅ **Battle-Tested Pattern**
- Used by OpenAI Codex at scale
- Proven in production AI agent platforms

✅ **Good Security Posture**
- Secrets only exist during brief setup phase (~30 seconds)
- Agent never has access to raw tokens in environment
- GitHub operations use credential helper (not raw token)

### Negative

⚠️ **Brief Exposure Window**
- Secrets exist in container for ~30 seconds during setup
- Malicious setup scripts could exfiltrate (mitigated by controlled scripts)

⚠️ **Git Credentials Persist**
- `~/.git-credentials` contains token for duration of execution
- Agent could theoretically read this file
- Mitigated by: short TTL tokens, repo-scoped permissions

⚠️ **Not Zero-Trust**
- Unlike sidecar pattern, there is a window where secrets are present
- Acceptable for single-tenant, controlled deployments
- May need sidecar (ADR-022) for multi-tenant production

### Security Comparison

| Aspect | Raw Env Vars | Setup Phase (This) | Sidecar (ADR-022) |
|--------|-------------|-------------------|-------------------|
| Token in agent env | ❌ Yes | ✅ No (after setup) | ✅ No |
| Implementation complexity | Low | Low | High |
| Prompt injection risk | High | Medium | Low |
| Suitable for untrusted agents | ❌ No | ⚠️ Limited | ✅ Yes |
| Time to implement | Immediate | Hours | Days |

## Implementation

### Phase 1: Basic Setup Phase (MVP)

1. Add `run_setup_script()` to `WorkspaceService`
2. Clear environment variables after setup
3. Configure git credential helper during setup
4. Test with GitHub push/PR operations

### Phase 2: GitHub App Integration

1. Generate installation access tokens (1-hour TTL)
2. Scope tokens to specific repositories
3. Limit permissions to required operations

### Phase 3: Additional Encryption (Optional)

Following Codex's pattern:
> "Secrets are stored with an additional layer of encryption"

1. Encrypt secrets at rest in Redis/database
2. Decrypt only at setup time
3. Use execution-specific encryption keys

## Related ADRs

- **ADR-021**: Isolated Workspace Architecture (container security)
- **ADR-022**: Secure Token Architecture (sidecar pattern, on hold)
- **ADR-023**: Workspace-First Execution Model

## References

- [OpenAI Codex Cloud Environments](https://developers.openai.com/codex/cloud/environments/)
- [GitHub App Installation Tokens](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app)
- [Git Credential Storage](https://git-scm.com/docs/git-credential-store)

---

## 2026-01-29 Update: Scope Limitation

### This ADR Works for GitHub, NOT Anthropic

**Important clarification**: The Setup Phase Secrets pattern works well for **GitHub authentication** but does NOT solve the **Anthropic API key** problem.

| Secret | Setup Phase Works? | Why |
|--------|-------------------|-----|
| **GITHUB_APP_TOKEN** | ✅ Yes | Git credential helper persists auth without raw token |
| **ANTHROPIC_API_KEY** | ❌ No | Claude CLI/SDK needs key at runtime for HTTP requests |

### Current Implementation Gap

In `WorkflowExecutionEngine.py`, the Anthropic API key is still passed directly:

```python
# GitHub: ✅ Uses credential helper (ADR-024 pattern)
# Anthropic: ❌ Raw key exposed to agent
if secrets.anthropic_api_key:
    agent_env["ANTHROPIC_API_KEY"] = secrets.anthropic_api_key
```

### Why No "Credential Helper" for HTTP APIs

Git has a credential helper mechanism - configure once, subsequent `git push` commands work without seeing the token.

HTTP APIs (like Anthropic's) have no equivalent:
- Each request needs the `x-api-key` header
- Claude CLI reads `ANTHROPIC_API_KEY` from environment
- No way to "cache" auth like git does

### Path Forward

For Anthropic API key security, implement **ADR-022 (Shared Envoy Cluster)**:

```
Agent Container                    Envoy Proxy
ANTHROPIC_BASE_URL=proxy:8080  →  Injects x-api-key  →  api.anthropic.com
(no API key!)                     (holds the key)
```

See:
- ADR-022: Secure Token Architecture (updated 2026-01-29)
- Issue #43: Implementation tracking

### Acceptable Risk for Single-Tenant

The current implementation (Anthropic key exposed) is acceptable ONLY for:
- ✅ Single-tenant experimentation
- ✅ Controlled deployments with trusted prompts
- ❌ NOT acceptable for multi-tenant production
- ❌ NOT acceptable for untrusted agent code

---

## 2026-04-09 Update: Multi-Repository Support (ADR-058)

This update documents changes to `SetupPhaseSecrets` introduced by workspace hydration ([ADR-058](ADR-058-workspace-hydration.md)).

### New `repositories` Field

`SetupPhaseSecrets` now carries the list of repositories to clone during setup:

```python
@dataclass(frozen=True)
class SetupPhaseSecrets:
    # NEW: GitHub URLs of repositories to clone during setup
    repositories: list[str]

    # SUPERSEDED: single github_app_token replaced by repo_tokens (see below)
    # github_app_token: str | None  ← no longer present

    # NEW: per-repo token — maps full repo URL → installation access token
    repo_tokens: dict[str, str]

    # Unchanged
    anthropic_api_key: str
    git_author_name: str
    git_author_email: str
```

### `create()` Factory Changes

The `create()` classmethod now accepts a `repositories` parameter and resolves tokens per GitHub App installation rather than per-workflow:

```python
@classmethod
async def create(
    cls,
    *,
    repositories: list[str] | None = None,
    require_github: bool = True,
) -> SetupPhaseSecrets:
    ...
```

**Token resolution algorithm** (see ADR-058 for full detail):

1. For each repo URL, call `GET /repos/{owner}/{repo}/installation` to get `installation_id`.
2. If any repo returns **404** → re-raise immediately before cloning begins. The lookup error propagates as-is (fail fast with the offending URL in the error message).
3. Group repos by `installation_id` (one installation covers all repos in an org/account).
4. For each unique `installation_id`, call `POST /app/installations/{id}/access_tokens` once.
5. Build `repo_tokens: dict[str, str]` — full repo URL → token.

The backward-compatible single-repo path (`_repository_url` fallback) still works: one repo → one installation lookup → same token written as before, just under the new `repo_tokens` structure.

### `build_setup_script()` Replaces `DEFAULT_SETUP_SCRIPT`

Direct use of the `DEFAULT_SETUP_SCRIPT` constant is replaced by a `build_setup_script()` method on `SetupPhaseSecrets`. This method:

1. Writes the standard credential and git identity setup (unchanged from before).
2. Writes **per-repo** credential entries to `~/.git-credentials` instead of one blanket `github.com` entry:

```
https://x-access-token:TOKEN_A@github.com/org/repo-a
https://x-access-token:TOKEN_A@github.com/org/repo-b
https://x-access-token:TOKEN_B@github.com/personal/repo-c
```

3. Appends `git clone` commands for each repo with idempotency guards:

```bash
mkdir -p /workspace/repos

[ -d "/workspace/repos/repo-a" ] || git clone "https://github.com/org/repo-a" "/workspace/repos/repo-a"
[ -d "/workspace/repos/repo-b" ] || git clone "https://github.com/org/repo-b" "/workspace/repos/repo-b"
```

### Summary of Changes

| Aspect | Before (ADR-024) | After (ADR-058) |
|--------|-----------------|-----------------|
| GitHub token field | `github_app_token: str \| None` | `repo_tokens: dict[str, str]` |
| Token resolution | One token for the execution | One token per unique installation ID |
| `~/.git-credentials` | One blanket `github.com` entry | Per-repo URL entries |
| Setup script source | `DEFAULT_SETUP_SCRIPT` constant | `build_setup_script()` method |
| Repo cloning | Not in setup phase | Appended by `build_setup_script()` |
| Auth failure mode | Silent / runtime git error | Fail fast before any cloning |
| Multi-org support | Not supported | Supported via per-installation tokens |

---

## 2026-05-01 Update: Claude Credential Injection (Agent Phase)

### The proxy-managed pattern no longer works for Claude credentials

The 2026-01-29 update identified that Claude CLI authentication could not follow the setup-phase pattern used for GitHub and pointed at ADR-022 (shared Envoy proxy with sidecar token substitution) as the path forward. Specifically, ADR-022 proposed setting `CLAUDE_CODE_OAUTH_TOKEN="proxy-managed"` in the agent env, and having the token-injector sidecar swap the real credential value on outgoing HTTPS requests before they reached `api.anthropic.com`.

**This substitution path does not work with Claude Code CLI v2.1.76+.** The CLI performs a client-side credential format check before making any API call:

| Credential source | Expected format | `"proxy-managed"` result |
|---|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | `sk-ant-oat01-…` | ❌ fails format check |
| `ANTHROPIC_API_KEY` | `sk-ant-…` | ❌ fails format check |
| On-disk credentials file | valid JSON at `~/.claude/credentials.json` | ❌ file absent |

If all three checks fail, the CLI exits immediately with `Not logged in · Please run /login` — no HTTP request is issued, the sidecar never sees anything to substitute.

### Decision: direct injection into agent env

**This is forced, not chosen.** Claude Code CLI v2.1.76+ will not authenticate against any value that does not pass its local format check. Every alternative has been verified to fail:

- **`"proxy-managed"` placeholder** (the original ADR-022 design) → fails the format regex → CLI exits before any HTTP call → sidecar never invoked.
- **Empty env var** → CLI exits with `Not logged in`.
- **`--bare` flag** to bypass auth check → does not exist in v2.1.76+ (`error: unknown option '--bare'`, verified empirically in cycle 001).
- **`--skip-auth-check` or equivalent** → does not exist.
- **On-disk credentials file pre-populated by setup phase** → the `~/.claude/credentials.json` format is not publicly documented and is opaque to write reliably.

The CLI is what consumers run; we cannot change it. There is no way to keep the credential out of the agent's environment AND have Claude Code authenticate. Pick one. We pick "Claude Code authenticates" because the alternative is "the platform does nothing."

The real credential is injected directly into the agent phase environment in `_build_agent_env` (`WorkspaceProvisionHandler.py`). OAuth token is preferred; API key is the fallback:

```python
if settings.claude_code_oauth_token:
    env[ENV_CLAUDE_CODE_OAUTH_TOKEN] = settings.claude_code_oauth_token.get_secret_value()
elif settings.anthropic_api_key:
    env[ENV_ANTHROPIC_API_KEY] = settings.anthropic_api_key.get_secret_value()
```

`ANTHROPIC_BASE_URL` still routes SDK traffic through the Envoy sidecar so request volume and timing remain observable. The sidecar's current Envoy access-log format (`docker/sidecar-proxy/envoy.yaml`) does not include the `Authorization` or `x-api-key` headers, so the credential is not written to any log; the sidecar simply proxies without inspecting or substituting auth headers. Any future change to that access-log format must continue to exclude credential headers.

### Yes, this means a compromised agent can exfiltrate the credential

A prompt-injected workspace agent that escapes its tool sandbox could read `CLAUDE_CODE_OAUTH_TOKEN` from `/proc/self/environ` and exfiltrate it. We acknowledge this. The mitigation is not "hide the token" (impossible, see above) but:

1. **Operator awareness:** anyone running a Claude Code agent on their own credential is implicitly trusting that agent with it. This applies equally to running Claude Code on your laptop, in a Syn137 workspace, or via any other harness. Users running Syn137 selfhost are running their own agents on their own credential.
2. **Workflow code review:** prompt-injection-resistant workflow design (limited tool grants, explicit allowlists, no fetch-then-execute patterns) reduces the practical exfiltration risk.
3. **Credential rotation discipline:** OAuth tokens can be revoked at the Anthropic console; rotate any credential after a workflow run that handled untrusted input.

For multi-tenant or untrusted-workflow scenarios, this trade-off becomes unacceptable. At that point Syn137 needs a fundamentally different agent runtime (e.g., per-tenant short-lived API keys minted by a privileged minter, with the minter behind the sidecar). That is out of scope for the single-tenant selfhost design.

### Security posture change

This deviates from the original "agent phase never sees raw secrets" invariant. The revised posture:

| Property | Previous goal | Current reality |
|---|---|---|
| Agent env holds real credential | ❌ no | ✅ yes (via env var) |
| Subagents inherit credential | ❌ no | ✅ yes (env is inherited) |
| Credential visible in `/proc/self/environ` | ❌ no | ✅ yes (agent process) |
| Credential visible to sidecar | ✅ yes (substitution) | ✅ yes (on outgoing requests) |
| Credential cleared after phase | ✅ yes | ❌ no (env stays for phase duration) |

Acceptable risk framing (from 2026-01-29 update, still applies):
- ✅ Single-tenant deployments with trusted agent code
- ✅ Self-hosted instances with controlled workloads
- ❌ Multi-tenant production (agent code cannot be fully trusted)
- ❌ Untrusted marketplace workflows without additional sandboxing

### What would restore the original invariant

If a future Claude Code CLI version supports any of the following, the original ADR-022 pattern can be reinstated:

1. A `--skip-auth-check` or `--bare` flag that defers auth to the server response (does not exist as of v2.1.76).
2. A credential-helper interface for HTTP APIs analogous to `git credential-helper`.
3. On-disk credential pre-population during setup phase (the `~/.claude/credentials.json` file format is not publicly documented; this may be viable if the format is discovered or stabilizes).

### Per-credential injection matrix

Different secret types have very different risk profiles. The platform handles each according to its lifetime, scope, and ToS posture:

| Credential | Lifetime | Scope | Current strategy | Risk class | Follow-up |
|---|---|---|---|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | months/years | account-wide, full spend | direct env injection | **HIGH** — accepted; ToS gray area precludes header proxying | none — direct injection is the long-term posture |
| `ANTHROPIC_API_KEY` | indefinite | account-wide, full spend | direct env injection (fallback when OAuth absent) | **HIGH** — accepted short-term | TODO #724 — spike sidecar substitution with valid-format placeholder |
| GitHub App installation token | 1 hour, renewed every 40 min while the agent runs | per-installation, minted for the workspace's repositories only | setup phase writes `~/.git-credentials` and `~/.config/gh/hosts.yml`; renewal rewrites both; **never** an env var (see 2026-09-26 update) | **LOW** — short-lived, repo-scoped, revoked at teardown | TODO #725 (Tier 1) — per-workspace credential sidecar so the agent holds no raw token |
| `GH_TOKEN` (user PAT, dev fallback) | user-set | user-defined | direct env injection (operator-controlled) | **MEDIUM** — operator owns it | none — user controls scope |

### Long-running task ceiling

GitHub App installation tokens are hard-capped at **1 hour** by GitHub. Workflow executions exceeding 60 minutes used to hit 401s on any `gh` or `git push` call past that point.

**Resolved for the common case on 2026-09-26 (Tier 0, #1439 / #725)** — see the 2026-09-26 update at the end of this ADR. The credential lives in files the platform rewrites on a schedule while the agent runs, rather than in an environment variable fixed at launch. The remaining step, a per-workspace sidecar that mints on demand so the agent never holds a raw GitHub token (Tier 1), stays tracked by #725.

### TODOs in implementation

Code paths that violate ADR-024's original "agent never sees raw secrets" invariant carry inline TODO comments referencing the relevant follow-up issue:

- `_build_agent_env` in `WorkspaceProvisionHandler.py` — TODO #724 (Claude API key sidecar spike)
- `_build_agent_env` in `WorkspaceProvisionHandler.py` — TODO #725 (Tier 1 GitHub credential sidecar). It deliberately injects NO GitHub credential; the note there explains why.

These TODOs are an explicit reminder that direct injection is a deliberate compromise documented in this ADR, not an oversight.

---

## 2026-05-01 Update: Docker socket proxy `IMAGES=1` (Issue #720)

### Context

Every first-time selfhost user (`npx syntropic137 init` then any workflow run) hit `403 Forbidden` because `syn137-docker-socket-proxy` did not allow `POST /images/create`. The Docker daemon attempted to pull the missing workspace image when `docker run` was invoked, the proxy rejected the call, and the workspace failed to provision. The only workaround was SSH'ing to the host and running `docker pull` manually — unacceptable for OSS launch.

### Decision

`IMAGES=1` is added to the `tecnativa/docker-socket-proxy` environment in `docker/docker-compose.yaml`. This permits the platform process (syn-api) to invoke any endpoint under `/images/*` on the Docker daemon, including the `POST /images/create` that `docker run` triggers implicitly when an image is missing locally.

### What this changes about the trust posture

`tecnativa/docker-socket-proxy`'s ACL is grouped at the resource-prefix level, not per-endpoint. Enabling `IMAGES=1` opens **all `/images/*` endpoints** to the platform process:

| Endpoint | Used by platform? | Risk if exploited |
|---|---|---|
| `POST /images/create` | YES (auto-pull on `docker run`) | the desired capability |
| `GET /images/json` | NO | low (image inventory disclosure) |
| `POST /images/{name}/push` | NO | HIGH (image exfiltration to attacker registry) |
| `POST /images/{name}/tag` | NO | medium (image confusion / supply-chain misdirection) |
| `POST /images/load` | NO | HIGH (load arbitrary image from tarball) |
| `DELETE /images/{name}` | NO | medium (DoS via deletion of in-use images) |

`POST /build` and `POST /commit` are **not** under the `/images/*` prefix and therefore are **not** made reachable by `IMAGES=1`. They remain blocked unless their own proxy flags (`BUILD=1`, `COMMIT=1`) are enabled separately, which this change does not do.

The platform code only invokes `POST /images/create` (transitively, via `docker run`). The unused `/images/*` endpoints are reachable only if syn-api itself is compromised (e.g., a FastAPI dependency vuln yielding RCE). For single-tenant selfhost deployments where the operator owns the host and trusts the syn137 release, this trade-off is acceptable: the operational benefit (the system self-heals when new workspace images appear, no `npx init` re-run needed for workspace upgrades) clearly outweighs the marginal RCE blast-radius increase.

For multi-tenant or untrusted-prompt deployments, this trade-off should be revisited:

- A finer-grained proxy (URL-pattern + image-allowlist filter, e.g., a small Caddy or custom Go proxy) could grant only `POST /images/create` for images on a deployment-time allowlist, denying all other `/images/*` endpoints.
- Alternatively, a dedicated "pull manager" sidecar with the same allowlist semantics, exposed to syn-api over a tiny REST API, would compose with the existing token-injector sidecar pattern.

Neither is in scope for this change. They become required if/when the platform supports multi-tenant.

### Where the responsibility lives

The proxy ACL change is a deployment-config change (`docker/docker-compose.yaml`). It does not introduce any new platform code path. The existing `WorkspaceDockerProvider.create()` in `agentic-workspace` (moved from agentic-primitives, 2026-09) already issues `docker run`; that call's implicit pull was being rejected at the proxy layer. Once the proxy permits the call, the existing code path works without modification.

The Syn137 HTTP API surface (`syn-api`) is unchanged. There is no new endpoint and no new external-facing capability — this change only unblocks an internal call from the platform process to the Docker daemon.

### Versioning consideration

This change does NOT pin the workspace image to a specific digest. The default `WORKSPACE_IMAGE_PROVIDER=claude-cli` and `DEFAULT_TAG="latest"` continue to apply, so deployments float with whatever `:latest` is at GHCR. Operators who want reproducibility can pin via the existing `SYN_WORKSPACE_DOCKER_IMAGE` env var to a specific tag or digest.

This intentionally defers the "workspace image versioning + compatibility strategy" question to a follow-up issue. The right policy (recommended pin tag, compatibility matrix, what does it mean for platform vN to support workspace image vM) needs an ADR of its own.

> **Superseded 2026-08-17.** The two paragraphs above describe the state before digest pinning and are kept as the historical record. Workspace images are now pinned by immutable digest and their cosign signatures are verified before a container is created. `DEFAULT_TAG` no longer exists. See `packages/syn-shared/src/syn_shared/settings/workspace_images.py` for the current pins and the bump procedure, and `packages/syn-adapters/src/syn_adapters/workspace_backends/image_verification.py` for the verification policy.

---

## 2026-09-26 Update: GitHub credentials outlive the hour (#1439, #725 Tier 0)

### Context

The setup phase wrote an installation token into `~/.git-credentials` and `~/.config/gh/hosts.yml`, and `_build_agent_env` ALSO handed `gh` a token as `$GITHUB_TOKEN`. That caused three problems:

1. **Nothing renewed the credential while the agent ran.** Renewal happened only at the quarantine rehearsal (phase start) and the quarantine push (teardown, #1393). An agent that pushed at minute 70 pushed with a dead token.
2. **`gh` prefers `$GITHUB_TOKEN` over hosts.yml, and a process's environment cannot be changed from outside.** So even a renewal that rewrote both files left `gh` holding the dead token.
3. **Tokens were minted without `repositories`, so they reached every repository the installation covers.** Nothing revoked them, and each lived its full hour.

### Decision

**Repository-scoped minting.** Every agent token request names the workspace's repositories (by name, per installation). The installation-token cache keys on (installation, repository set, permissions), so a token minted for one repository set is never handed out for another. Each workspace still holds one token per installation. A repo-less workflow gets an installation-wide token from the first installation, because it has no repository to be scoped to.

**`gh` reads hosts.yml, never the environment.** `GITHUB_TOKEN` is no longer injected into the agent's environment. The token in hosts.yml is chosen by the same routing the env path used (#1129): the installation of the first configured repository, which is the repository under work. Renewal rewrites hosts.yml through the same script as `~/.git-credentials`, so `gh` sees the new token on its next call. **Cross-installation `gh` is out of scope.** `gh` holds one credential for all of github.com, so a phase driving repositories in two installations through `gh` reaches only the primary repository's installation, as before. `git` is unaffected: it gets a per-repository token through `~/.git-credentials`.

**Issuance ledger.** Each `ManagedWorkspace` records every token it mints as `IssuedToken(token, installation_id, repositories, expires_at)`. There are three mint sites: the setup phase, renewal (the scheduled renewal and both quarantine paths go through `renew_git_credential`), and quarantine. A token is recorded *before* it is installed, so a token whose install fails can still be revoked. `renew_git_credential` returns what it issued. **The ledger is in-process only and best effort across a crash.** If the API process dies mid-phase, the ledger is lost with it, and the tokens it named expire on their own within the hour. It is deliberately not an event: tokens are infrastructure state tied to a live container, not domain truth (see "What Goes in the Event Store" in AGENTS.md).

**Mint retries may leave an orphan token (owner decision, 2026-10-07).** The ledger records only tokens we received. Until 2026-10-07 the mint (`POST /app/installations/{id}/access_tokens`) was resent only when the request provably never reached GitHub (#1593), so no token could exist outside the ledger. That cost whole phases: GitHub's mint endpoint returned 500 in short bursts (6 phase failures on 2026-10-07; 111 of 116 mints succeeded), and resumes landed inside the same bursts. The mint is now resent after a 5xx, a 429 or a dropped response (5 attempts, ~5/10/20/40 s backoff with up to 10% jitter, Retry-After honoured; `client_retry.TokenMintRetryPolicy`). The whole mint, request time included, runs against one monotonic deadline of 3/4 of the configured `SETUP_PHASE_TIMEOUT_SECONDS` (90 s of the 120 s default): each attempt is capped to the time left, and no attempt or wait starts that could not finish before it. The accepted cost: GitHub may have minted a token we never received. It is scoped to the requested repositories and permissions, expires within an hour, and the ledger cannot revoke it. Each resend is logged at WARNING saying so. 401/403/404/422 still fail at once, and every other non-idempotent request keeps the no-resend rule. A mint that stays unavailable is recorded as `UNAVAILABLE` (resumable), never `AUTH`.

**Phase-scoped renewal.** `AgentExecutionHandler` keeps the credential fresh for exactly as long as the agent's stream runs (`ManagedWorkspace.keep_git_credential_fresh`, implemented in `credential_keeper.py`). It is an asyncio task owned by the live handler, not a durable ProcessManager: after a crash, the container it would be renewing is gone too.

- The first renewal is at T+40 min, and later renewals follow every 40 min after the last success.
- A failed renewal is retried every 3 min until one succeeds or the installed token expires.
- If the token expires unrenewed, a `git_credential_lapsed` observability event is written and a `[PHASE …]` warning is logged. **A lapse is never silent.** The schedule then continues, so a later success still rescues the phase.
- The task is cancelled when the phase ends, however it ends.

**Revocation at teardown, never at renewal.** A push in flight when a renewal lands authenticated with the old token, and revoking that token would fail the push for no gain. `WorkspaceService.create_workspace` revokes every unexpired ledger token (`DELETE /installation/token`) in its `finally`. That runs after the caller's block, and so after the unpushed-work guard's quarantine push, and before the container is destroyed. A failed revocation is logged and does not stop the others.

### Consequences

- Runs longer than 60 minutes can push and use `gh` throughout.
- A leaked agent token reaches only the workspace's repositories, and usually dies at teardown rather than at its hour.
- The agent still holds a raw, renewable GitHub token. Removing that is Tier 1, a per-workspace credential sidecar, and remains tracked by #725.

---

## 2026-12-28 Update: a plan login passes the proxy unchanged

### Context

Since 2026-05-01 Claude Code has its plan login in its own environment. The shared proxy still
overwrote it on the way out. That had two problems:

- The providers want a plan login to be used by their own CLI. A proxy that puts it into requests
  is the pattern their terms warn about, even if it puts in the same login.
- With both `CLAUDE_CODE_OAUTH_TOKEN` and `ANTHROPIC_API_KEY` set, the agent used the plan and the
  proxy added the API key. Such a run could be billed to the key.

### Decision

No part of the platform puts a plan login into a request.

- With `CLAUDE_CODE_OAUTH_TOKEN` set, `token-injector` adds nothing. It lets a request with exactly
  this login pass, and refuses every other one. It compares digests, but the login is in its
  environment, so this service still has to be protected like before.
- The plan login comes before the API key everywhere. If it cannot be used, that is an error, and
  the key does not take its place.
- An API key alone is still injected as before. Terms for API keys do not restrict that. A request
  that has a login is refused then, because the key would be added to it.

### Consequences

- After a login was changed, or replaced by an API key, a run that started with the old one is
  refused by the proxy. Let runs finish first.
- Codex is not affected. It holds its login in `~/.codex/auth.json` and does not use this proxy.
  OpenAI asks for one such file per serialized stream of runs, so a deployment with a ChatGPT login
  should set `SYN_EXECUTION_MAX_CONCURRENT=1`. The platform does not enforce that yet.
