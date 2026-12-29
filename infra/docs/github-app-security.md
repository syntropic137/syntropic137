# GitHub App Security Model

This document describes how Syn137 securely integrates with GitHub using GitHub Apps instead of Personal Access Tokens (PATs).

## Why GitHub Apps?

| Feature | Personal Access Token | GitHub App |
|---------|----------------------|------------|
| **Token Lifetime** | 90 days - 1 year | 1 hour (installation token) |
| **Scope** | User's full access | Only installed repos |
| **Revocation** | Manual per-token | Instant per-installation |
| **Audit Trail** | Shows as user | Shows as `app[bot]` |
| **Rate Limits** | 5k/hour shared | 5k/hour per installation |
| **Rotation** | Manual | Automatic |

## Architecture Overview

```
┌─────────────────────────────────────────────────────────────────────┐
│                     Syn137 Control Plane (API container)            │
│                                                                     │
│   PEM key: /run/secrets/github_app_private_key (tmpfs, RAM-only)   │
│                                                                     │
│   ┌─────────────────────────────────────────────────────────────┐   │
│   │                    GitHubAppClient                           │   │
│   │                                                             │   │
│   │   1. Read PEM from Docker secret (file path)                │   │
│   │   2. Generate JWT (10 min TTL, signed with PEM)             │   │
│   │   3. Exchange JWT for installation token (1 hour TTL)       │   │
│   │   4. Cache token, refresh at 50 min                         │   │
│   │                                                             │   │
│   └─────────────────────────────────────────────────────────────┘   │
│                                   │                                  │
│                           Setup Phase                                │
│                    (installation token only)                          │
│                                   │                                  │
└───────────────────────────────────┼──────────────────────────────────┘
                                    │
                                    ▼
┌─────────────────────────────────────────────────────────────────────┐
│                         Agent Container                              │
│                                                                     │
│   Setup phase injects:                                              │
│     ~/.git-credentials        (repo-scoped installation token)      │
│     ~/.config/gh/hosts.yml    (gh CLI auth - NOT $GITHUB_TOKEN)     │
│   Both rewritten every 40 min while the agent runs (#725).          │
│                                                                     │
│   Then secrets are CLEARED from environment.                        │
│                                                                     │
│   NO PEM. NO raw signing key. Only the derived token.              │
│                                                                     │
│   All traffic routed through shared Envoy proxy:                   │
│     ANTHROPIC_BASE_URL=http://envoy-proxy:8081                 │
│                                                                     │
└─────────────────────────────────────────────────────────────────────┘
```

## Token Types

### 1. PEM Key (Master Secret)

- **What**: RSA key in PEM format, downloaded from GitHub App settings
- **Where**: Docker secret at `/run/secrets/github_app_private_key` (tmpfs, RAM-only)
- **Lifetime**: Until rotated (recommend: 90 days)
- **Access**: API container only, never in agent containers

```bash
# Download .pem from GitHub App settings, then:
# Selfhost: place at ~/.syntropic137/secrets/github-app-private-key.pem
cp syn-app.pem ~/.syntropic137/secrets/github-app-private-key.pem
chmod 600 ~/.syntropic137/secrets/github-app-private-key.pem

# Docker Compose mounts it as a secret (tmpfs — never hits disk inside the container).
# The app reads it via SYN_GITHUB_APP_PRIVATE_KEY_FILE=/run/secrets/github_app_private_key
```

**Fallback (dev/CI):** Set `SYN_GITHUB_PRIVATE_KEY` as an env var with a `file:` path, raw PEM, or base64-encoded PEM. The Docker secret path takes priority when both are set.

### 2. JWT Token (Ephemeral)

- **What**: JSON Web Token signed with the PEM
- **Lifetime**: 10 minutes maximum
- **Use**: Exchange for installation token
- **Access**: API container only, never leaves the control plane

```python
payload = {
    'iat': now - 60,      # Issued 60 seconds ago (clock skew)
    'exp': now + 600,     # Expires in 10 minutes
    'iss': app_id,        # GitHub App ID
}
jwt_token = jwt.encode(payload, pem_key, algorithm='RS256')
```

### 3. Installation Token (Short-Lived)

- **What**: OAuth-style token for GitHub API access
- **Lifetime**: 1 hour (GitHub enforced maximum)
- **Scope**: Only the repositories the workspace was provisioned for (named in the
  token request), within one installation
- **Access**: Written to `~/.git-credentials` and `~/.config/gh/hosts.yml` during
  the setup phase, then the environment is cleared. Never an environment variable.

```python
response = httpx.post(
    f'https://api.github.com/app/installations/{installation_id}/access_tokens',
    headers={'Authorization': f'Bearer {jwt_token}'},
    json={'permissions': {...}, 'repositories': ['repo-a']},  # names, no owner
)
installation_token = response.json()['token']
# Token format: ghs_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

> **Renewal (#725, #1439).** Installation tokens expire after 1 hour, so while
> the agent runs the platform renews the credential on a schedule: first at
> T+40 min, then every 40 min, retrying every 3 min on failure. Renewal
> rewrites `~/.git-credentials` and hosts.yml, so both `git` and `gh` pick up
> the new token on their next call. If a token expires unrenewed, a
> `git_credential_lapsed` observability event and a phase warning are emitted.
> Old tokens are not revoked at renewal (a push in flight may be using one);
> every unexpired token the workspace was issued is revoked at teardown. See
> ADR-024's 2026-09-26 update.

## Security Controls

### 1. PEM Protection (Docker Secrets)

The PEM is mounted as a Docker secret — stored on tmpfs (RAM-only) inside the container:

- **Not visible** in `docker inspect` output
- **Not visible** in `/proc/1/environ` (not an env var)
- **Not visible** in `docker compose config` output
- **Not written** to the container filesystem (tmpfs only)
- **Host file** permissions: `0600` (owner read/write only)

```yaml
# docker-compose.syntropic137.yaml
secrets:
  github_app_private_key:
    file: ./secrets/github-app-private-key.pem

services:
  api:
    secrets:
      - github_app_private_key
    environment:
      SYN_GITHUB_APP_PRIVATE_KEY_FILE: /run/secrets/github_app_private_key
```

Only the API container has access to the PEM. Agent containers never see it.

### 2. Token Scoping

Installation tokens are scoped to:
- Only the repositories the workspace was provisioned for. The token request
  names them (#725); without that, a token reaches every repository the
  installation covers
- Only permissions granted to the app (contents, issues, PRs, etc.). Every
  phase holds the installation's own grant (#1477), with one ceiling:
  `actions` is capped at `read`

The cap exists because the platform, not the agent, dispatches evidence
workflows (docs/plans/20261015_platform-dispatched-evidence.md, A.10). An agent
holding `actions: write` could dispatch or re-run the workflow that judges its
own change. `mint_agent_token` reads the installation's live grant on every
mint (`GET /app/installations/{id}`) and lowers only `actions`; it never adds
it. If that lookup fails, no token is minted. The cap must be deployed before
the App is granted `Actions: Read and write`.

Apart from `actions`, phases get no narrower permission set. #1197 used to mint
`pull_requests: read` for any phase without `can_open_pr: true`, to stop an
early phase opening a PR. GitHub has no permission that allows commenting on a
pull request without also allowing opening one: a `pull_requests: read` token
is refused `gh pr comment` through GraphQL `addComment` and the REST issues
endpoint alike (measured 2026-10-01). Phases are ephemeral and open their own
PRs, so the downgrade was removed, and `can_open_pr` was then retired: it is
no longer a phase field. Workflow YAML that still carries it loads with a
warning and the value is ignored (#1502 tracks rejecting it). (`gh` reads only
`~/.config/gh/hosts.yml`; `$GITHUB_TOKEN` is not set in agent containers, #725.)

```python
# Example: a token for a workspace provisioned for these two repos
{
    "permissions": {
        "contents": "write",
        "pull_requests": "write",
        "issues": "read"
    },
    "repositories": [
        "syntropic137/sandbox_aef-engineer-beta",
        "syntropic137/syntropic137"
    ]
}
```

### 3. Token Revocation

```python
# 1. Automatic: every unexpired token a workspace was issued is revoked at
#    teardown, after the quarantine push (#725). Best effort: the record of
#    what was issued is in-process, so after an API crash the tokens simply
#    expire.

# 2. Automatic: Token expires after 1 hour (GitHub enforced)

# 3. Emergency: Revoke a specific installation token (the token authenticates
#    its own revocation; 204 on success)
httpx.delete(
    'https://api.github.com/installation/token',
    headers={'Authorization': f'token {installation_token}'},
)

# 4. Nuclear: Suspend entire GitHub App via GitHub.com UI
```

### 4. Network Isolation

Agent containers run on their own Docker network (`agent-net`). It is not internal: they can reach the internet directly, without the proxy. For requests through the proxy:

- **Anthropic API**: Routed through shared Envoy proxy (`envoy-proxy:8081`). Agents hold the credential they run with (ADR-024). The token injector (`ext_authz`) lets a plan login pass unchanged, or injects the API key. The network does not block direct calls to `api.anthropic.com`.
- **GitHub API**: Passthrough — agents use the repo-scoped installation token in `~/.git-credentials` and `~/.config/gh/hosts.yml`, written during setup and rewritten by each renewal. The token injector does not handle GitHub auth; a per-workspace credential sidecar that would is tracked by #725 (Tier 1).
- **External tools**: `<name>.tool.syn`, if the operator set them up (ADR-080)
- **All other hosts**, package registries too: refused by Envoy (403). Agents reach those directly.

### 5. Audit Trail

All GitHub operations are auditable:

```json
// GitHub audit log entry
{
  "@timestamp": "2025-12-12T01:30:00Z",
  "action": "git.push",
  "actor": "your-app-name[bot]",
  "repository": "org/repo",
  "ref": "refs/heads/feature/agent-changes",
  "commit_sha": "abc1234"
}
```

## Commit Attribution

Commits made by the agent show clear bot attribution:

```
commit abc1234567890
Author: your-app-name[bot] <APP_ID+your-app-name[bot]@users.noreply.github.com>
Date:   Thu Dec 12 01:30:00 2025 -0800

    feat: implement code review suggestions
```

The `[bot]` suffix is added by GitHub automatically for GitHub App installations.

## Configuration

### Selfhost (Docker Compose)

```bash
# In ~/.syntropic137/.env:
SYN_GITHUB_APP_ID=123456
SYN_GITHUB_APP_NAME=your-app-name
SYN_GITHUB_WEBHOOK_SECRET=<hmac-secret>

# PEM file (not an env var — mounted as Docker secret):
# Place at ~/.syntropic137/secrets/github-app-private-key.pem
```

The compose file sets `SYN_GITHUB_APP_PRIVATE_KEY_FILE=/run/secrets/github_app_private_key` automatically. Do not override it.

### Dev/CI (env var fallback)

```bash
# Option 1: file reference
SYN_GITHUB_PRIVATE_KEY=file:/path/to/app.pem

# Option 2: raw PEM (must start with -----BEGIN)
SYN_GITHUB_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----\n..."

# Option 3: base64-encoded PEM
SYN_GITHUB_PRIVATE_KEY=LS0tLS1CRUdJTi...
```

### Pydantic Settings

```python
from syn_shared.settings import get_settings

settings = get_settings()
github = settings.github

# Check if configured (requires app_id + either key file or env var)
if github.is_configured:
    print(f"Bot: {github.bot_username}")      # your-app-name[bot]
    print(f"Email: {github.bot_email}")        # APP_ID+your-app-name[bot]@...
```

## Token Injector Architecture

The token injector is an HTTP service implementing Envoy's `ext_authz` protocol. It runs alongside the Envoy proxy and handles credential injection for agent containers.

**What it handles:**
- **Anthropic API** — checks a plan login and lets it pass unchanged. Without one, injects the API key as `x-api-key`

**What it does NOT handle:**
- **GitHub API** — passthrough. Agents use repo-scoped installation tokens written by the setup phase and renewed while they run (#725).
- **Package registries** — agents reach them directly, not through the proxy

```
Agent Container                 Envoy Proxy              Token Injector (ext_authz)
      │                              │                              │
      │  ANTHROPIC_BASE_URL          │                              │
      │  = http://proxy:8081         │                              │
      │──── its own login ──────────►│                              │
      │                              │──── ext_authz check ────────►│
      │                              │                              │
      │                              │◄─── 200, or 403 if other ───│
      │                              │                              │
      │                              │──── request to anthropic ───►│
```

See `docker/token-injector/` and `docker/sidecar-proxy/` for implementation.

## Troubleshooting

### PEM Not Found

```bash
# Verify the secret is mounted
docker exec syn137-api ls -la /run/secrets/github_app_private_key

# Verify the env var points to the right path
docker exec syn137-api printenv SYN_GITHUB_APP_PRIVATE_KEY_FILE
```

### Permission Denied

```bash
# Check app is installed on repo
gh api /repos/OWNER/REPO/installation

# Check app has required permissions
gh api /app | jq '.permissions'
```

### Rate Limiting

```bash
# Check rate limit status (use an installation token)
curl -H "Authorization: Bearer $TOKEN" \
  https://api.github.com/rate_limit
```

## Related Documentation

- [GitHub App Setup Guide](../../docs/deployment/github-app-setup.md)
- [ADR-022: Secure Token Architecture](../../docs/adrs/ADR-022-secure-token-architecture.md)
