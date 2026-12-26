<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue?style=flat&logo=opensourceinitiative&logoColor=white" alt="MIT License" /></a>
  <a href="https://syntropic137.canny.io"><img src="https://img.shields.io/badge/feedback-Canny-a855f7?style=flat&logo=canny&logoColor=white" alt="Feature Requests" /></a>
  <a href="https://github.com/syntropic137/syntropic137/discussions"><img src="https://img.shields.io/badge/community-Discussions-22c55e?style=flat&logo=github&logoColor=white" alt="Discussions" /></a>
  <a href="https://syntropic137.com"><img src="https://img.shields.io/badge/web-syntropic137.com-4D80FF?style=flat&logo=googlechrome&logoColor=white" alt="Website" /></a>
</p>

<p align="center">
  <img src="./design/brand/v2/readme-banners/syntropic137.svg" alt="Syntropic137: agent work that compounds" width="100%" />
</p>

# Syntropic137

Scale coding agents past what a terminal can hold. Syntropic137 is multi-harness orchestration: run Claude Code and Codex across workflows, with every tool call and conversation captured. Self-hosted, so your data stays yours.

**Self-hosted agentic engineering platform.** Run AI agents in isolated Docker workspaces with full observability. Every tool call, token, cost, conversation, and artifact is permanently captured in a queryable event store.

- **Never lose agent work**: events, conversation logs, and artifacts are permanent and queryable. Analyze what agents do across sessions, workflows, repos, systems, and organizations. Enables compounding learning loops.
- **Harness and model routing**: every phase picks its own harness and model, so cheap phases run cheap and hard phases get the strong model. Real cost savings across multi-phase pipelines without sacrificing quality where it matters.
- **Workflow marketplace**: publish and consume reusable workflows via the CLI. One command to install any published workflow. Build once, run anywhere.
- **Artifact pipeline**: each workflow phase produces output artifacts (stored in MinIO), passed as inputs to the next phase. Research, plan, code, review. Each phase builds on the last.
- **Claude Code and Codex**: phases run either harness inside secure ephemeral containers, selected per phase with `agent.provider`. Both share the same workspace image, isolation, and event capture.
- **Cross-model delegation**: a Claude phase can hand work to Codex and back. Have one model write and a different one review, so the reviewer is not marking its own homework.
- **Full observability**: both harnesses feed the same event store with conversation logs, tool traces, token counts and errors, and git hooks capture all git-related events. Depth differs: [Claude Code hooks](https://docs.anthropic.com/en/docs/claude-code/hooks) add task, subagent, todo and hook-level detail plus per-run cost on Claude phases. A Codex phase records its conversation, command executions, file changes and tokens, with no vendor cost.
- **GitHub-native triggers**: integrated event triggers enable self-healing CI, auto-responses to review comments, and PR-driven workflows. Zero-config, no tunnel required. Agents respond in minutes so developers stay out of the loop.
- **Security first**: isolated Docker workspaces, secret injection/clearing lifecycle, read-only containers, no-new-privileges.
- **Production-grade**: event-sourced state, crash recovery, idempotent handlers, Docker Compose single-machine deployment.
- **Workflow phases as commands**: each phase is a prompt template using the `$ARGUMENTS` command standard, composable into multi-phase pipelines (research, plan, implement, review).

## vs. Alternatives

| Feature | Syntropic137 | Claude Code CLI | Cursor | LangGraph |
|---|---|---|---|---|
| Full observability (tool calls + costs) | Yes | Manual | No | Partial |
| Self-hostable | Yes | Yes | No | Yes |
| Repeatable Workflows | Yes | Partial | Partial | From Scratch |
| Scale past 10 parallel agents | Not yet (target: 20, then 100) | Limited | Limited | Yes |
| Your data stays yours | Yes | Yes | No | Yes |
| Open source | Yes | No | No | Yes |
| One-command setup | Yes | Yes | No | No |
| Run Claude Code and Codex in one pipeline | Yes | No | No | Manual |

Claude Code and Codex are compared here as the bare CLIs you would drive by hand. Both are also supported harnesses: Syntropic137 runs them, it does not replace them.

## Self-Hosting (recommended)

Get your own instance running in minutes. Prerequisites: **Node.js 22+** (the setup CLI alone needs 20.12+; the `syn` CLI declares 22+) and **Docker**.

```bash
npx @syntropic137/setup init
```

The setup CLI interactively handles Docker validation, secret generation, GitHub App creation (via OAuth manifest flow), and starting the full stack.

Access: http://localhost:8137

> [!NOTE]
> **Optional features** (configurable during setup or anytime after):
> - **Cloudflare Tunnel**: remote access + webhook delivery (highly recommended, free; needed for instant webhook delivery and remote access; without it, GitHub triggers still work through polling and the dashboard is on localhost only; domain costs $10-15/year if buying new)
> - **1Password**: encrypted secrets management

> [!WARNING]
> **Security:** Set `SYN_API_PASSWORD` for basic auth. Or protect with Cloudflare Access / VPN.

### Management Commands

| Action | Command |
|--------|---------|
| Initialize | `npx @syntropic137/setup init` |
| Status | `npx @syntropic137/setup status` |
| Logs | `npx @syntropic137/setup logs` |
| Stop | `npx @syntropic137/setup stop` |
| Start | `npx @syntropic137/setup start` |
| Update | `npx @syntropic137/setup update` |
| Install CLI | `npx @syntropic137/setup cli` |
| Install agent skills | `npx @syntropic137/setup skills` |
| Factory reset | `npx @syntropic137/setup reset` |
| GitHub App settings | `npx @syntropic137/setup github-app` |
| Tunnel setup | `npx @syntropic137/setup tunnel` |

---

## For Contributors (Dev Mode)

For hacking on Syntropic137 itself. Runs services on your host with hot-reload.

**Prerequisites:** Python 3.12+, [uv](https://docs.astral.sh/uv/), [just](https://just.systems/), Docker, Git, [Node.js](https://nodejs.org/) + [pnpm](https://pnpm.io/)

```bash
git clone --recurse-submodules https://github.com/syntropic137/syntropic137.git
cd syntropic137
cp .env.example .env            # fill in ANTHROPIC_API_KEY + GitHub App keys
just dev                        # syncs deps, builds containers, seeds data, starts everything
```

| Service | URL |
|---------|-----|
| Dashboard | http://localhost:9137 |
| Vite dev server (no API proxy, do not open directly) | http://localhost:5173 |
| API | http://localhost:9137 |
| API Docs | http://localhost:9137/docs |
| MinIO Console | http://localhost:9001 |

Use `just dev-fresh` instead for a clean slate (wipes volumes and re-seeds).

## Architecture

The system is organized into 6 bounded contexts following Vertical Slice Architecture (VSA) and DDD principles:

![Syn137 Architecture](./docs/architecture/vsa-overview.svg)

<details>
<summary>Bounded Contexts</summary>

| Context | Aggregates | Purpose |
|---------|------------|---------|
| **`orchestration`** | ClaudePluginRegistration, Eval, ExecutionRequest, GlobalClaudePluginRegistry, SkillRegistration, WorkflowExecution, WorkflowTemplate, Workspace | Workflow execution and workspace management |
| **`organization`** | Organization, Repo, RepoClaim, System | Organization hierarchy, system and repo management |
| **`agent_sessions`** | AgentSession, InventoryClock, InventoryReconciliation | Agent sessions and observability metrics |
| **`github`** | Installation, TriggerRule | GitHub App integration, webhook trigger rules |
| **`artifacts`** | Artifact | Artifact storage and retrieval |
| **`feedback`** | Source, Ticket | Feedback tickets: membership, screening, fix tracking and resolution |

**Infrastructure:** PostgreSQL (event store + projections) · Redis · MinIO

Regenerate diagram: `just diagram`

</details>

## CLI (`syn`)

```bash
npx @syntropic137/cli <command>
```

### Workflows

```bash
syn workflow list
syn workflow list --include-archived          # include archived templates
syn workflow show <id>
syn workflow create my-feature --type implementation --repo https://github.com/owner/repo --description "Feature X"
syn workflow delete <id>                      # archive (soft-delete) a template
syn workflow delete <id> --force              # skip confirmation prompt
syn workflow run <id> -R owner/repo --task "Implement retry logic" --input key=value
syn workflow status <id>
syn workflow validate path/to/workflow.yaml

# Examples
syn workflow run research-workflow-v2 --task "$(gh issue view 211 --json body -q .body)"
syn workflow run github-pr -R owner/repo --task "Add error handling"
```

### Execution Control

```bash
syn control status <execution-id>
syn control cancel <execution-id>
```

### Choosing a harness

Harness selection is per phase, declared in the workflow YAML. There is no
CLI flag or environment variable for it.

```yaml
phases:
  - id: implement
    agent:
      provider: claude          # claude | codex
      model: sonnet
  - id: review
    agent:
      provider: codex           # a different model reviews the work
      model: gpt-sol            # platform alias for gpt-6.1-sol, see note below
```

Codex phases need `CODEX_AUTH_JSON` (a Codex `~/.codex/auth.json`) or
`OPENAI_API_KEY` set in your `.env`; `CODEX_AUTH_JSON` wins when both are set.
With neither, a phase with `agent.provider: codex` cannot authenticate.

A phase that names no model gets the platform default: `opus` on claude
phases, `gpt-sol` on codex phases. `gpt-sol` is a platform alias that runs
and prices as `gpt-6.1-sol`; codex has no aliases of its own, so the platform
translates it before calling codex. Override the defaults with
`SYN_DEFAULT_CLAUDE_MODEL` and `SYN_DEFAULT_CODEX_MODEL` in your `.env`. A
default is recorded in the workflow when you install it, so changing the
setting later only affects workflows installed afterwards.

### Artifacts

```bash
syn artifacts list --workflow <workflow-id>
syn artifacts show <artifact-id>
syn artifacts content <artifact-id>
syn artifacts create --workflow <id> --type document --title "Design Doc" --content "# Overview ..."
```

### Trigger Rules

```bash
syn triggers register --event check_run.completed --repo owner/repo --workflow <id>
syn triggers list --repo owner/repo
syn triggers enable self-healing --repo owner/repo
syn triggers pause <trigger-id>
```

### GitHub

```bash
syn github repos                              # list repositories accessible to the GitHub App
syn github repos --installation <id>          # filter by installation
```

### Config

```bash
syn config show
syn config validate
syn config env
syn version
```

## Development Commands

| Command | Description |
|---------|-------------|
| `just dev` | Start full dev stack (deps, containers, seeds, frontend) |
| `just dev-fresh` | Wipe volumes, rebuild, re-seed for a clean slate |
| `just dev-down` | Stop all services |
| `just dev-logs` | Tail service logs |
| `just dev-doctor` | Check environment health |
| | |
| `just qa` | Full QA: lint, format, typecheck, test, vsa-validate |
| `just test` | Run tests with coverage |
| `just test-unit` | Unit tests only |
| `just test-integration` | Integration tests (needs test-stack) |
| `just test-stack` | Spin up ephemeral test infrastructure |
| `just lint` | Ruff linter |
| `just format` | Ruff formatter |
| `just typecheck` | pyright (standard mode) |
| `just vsa-validate` | Validate Vertical Slice Architecture |
| | |
| `just submodules-init` | Initialize git submodules |
| `just submodules-update` | Pull latest submodule commits |
| `just diagram` | Regenerate architecture SVG |
| `just seed-workflows` | Seed workflow definitions |
| `just seed-triggers` | Seed trigger rules |

## Project Structure

```
syntropic137/
├── apps/
│   ├── syn-api/                 # FastAPI HTTP server
│   ├── syn-cli-node/             # CLI tool ("syn") - Node.js
│   ├── syn-dashboard-ui/        # Dashboard frontend (Vite + React)
│   ├── syn-docs/                # Public documentation site (Next.js + Fumadocs)
│   ├── syn-landing/             # syntropic137.com marketing site (Vite + React)
├── packages/
│   ├── syn-domain/              # Domain events, aggregates, ports
│   ├── syn-adapters/            # Orchestration + observability adapters
│   ├── syn-collector/           # Event ingestion API
│   ├── syn-shared/              # Settings, configuration
│   ├── syn-tokens/              # Token vending and spend tracking
│   ├── syn-recipe/              # Recipe hooks + tool contracts, one adapter per harness
│   ├── syn-perf/                # Performance benchmarking
│   └── openclaw-plugin/         # OpenClaw integration
├── lib/                         # Git submodules (our own projects)
│   ├── agentic-workspace/       # Workspace images, isolation providers, event recording
│   ├── event-sourcing-platform/ # Rust event store, Python SDK, VSA tool
│   ├── syntropic137-skills/     # Agent skills for Claude Code and Codex
│   ├── syntropic137-claude-plugin/ # Claude Code plugin (deprecated, being removed, #1831)
│   └── agent-paradise-standards-system/ # Architecture fitness functions
├── infra/                       # Setup wizard, secrets, deployment scripts
├── docker/                      # Compose files (base, dev, selfhost, test, cloudflare)
└── docs/                        # Internal documentation and ADRs
```

## Environment Configuration

Two `.env` files with strict separation (no variable appears in both):

- **Root `.env`**: Application config (API keys, GitHub App, app settings). Auto-generated template: `just gen-env` → `.env.example`
- **`infra/.env`**: Infrastructure config (Docker, resource limits, Cloudflare, secrets). Template: `infra/.env.example`

> [!TIP]
> Both `.env.example` files are extensively commented with descriptions, defaults, and security notes. Reference them directly for all available configuration options.

## Central Session Capture (optional)

Every agent session can be forwarded to a central SeshMagic session store, so transcripts from every workspace land in one queryable corpus no matter which machine ran them. This is what makes learning loops possible across sessions that did not run under Syntropic137.

**Disabled by default.** Leave `SYN_SESSION_STORE_URL` empty and nothing changes: no capture, no extra dependency, no behaviour difference. A self-hosted deployment with no session store runs exactly as it does today.

To enable, set two values:

```bash
SYN_SESSION_STORE_URL=http://your-store:18090
SYN_SESSION_STORE_AUTH_TOKEN=op://syntropic137/session-store/write-token   # or plaintext
```

Sessions are tagged with `execution_id`, `workspace_id`, `workflow_id`, `phase_id`, and `source:syntropic137`, so any row in the store can be joined back to the execution that produced it. Tag values are percent-encoded, which is a no-op for the slug- and uuid-shaped identifiers that occur in practice but keeps an identifier containing the `,` or `:` framing delimiters recoverable rather than mangled.

The seven `AGENTIC_SESSION_STORE_*` variables are reserved by the workspace adapter. They are set from `SYN_SESSION_STORE_*` alone: if a caller supplies one via a phase's environment block it is dropped (with a warning naming the key, never its value), so capture cannot be switched on, redirected, or re-partitioned from workflow input.

> [!NOTE]
> This is additive and independent of the two stores Syntropic137 already uses: conversation logs in MinIO and the event stream (tool calls, tokens, cost) in TimescaleDB. Both continue to work unchanged whether or not central capture is enabled.

> [!TIP]
> The spool inside a workspace container is not persisted. If a container is killed before its final sweep runs, that session is not uploaded. Everything else is captured on normal completion.

## Secrets (1Password)

1Password integration is optional. Set `APP_ENVIRONMENT` to auto-derive the vault name:

| `APP_ENVIRONMENT` | Vault |
|-------------------|-------|
| `development` | `syn137-dev` |
| `beta` | `syn137-beta` |
| `staging` | `syn137-staging` |
| `production` | `syn137-prod` |
| `selfhost` | `syntropic137` |

Provide the matching service account token (e.g. `OP_SERVICE_ACCOUNT_TOKEN_SYN137_DEV`) and all secrets resolve automatically. Anything not in 1Password falls through to `.env` plaintext.

**Precedence:** shell env > 1Password > `.env` file

Full setup guide: [docs/development/1password-secrets.md](docs/development/1password-secrets.md)

## Star History

[![Star History Chart](https://api.star-history.com/svg?repos=syntropic137/syntropic137&type=Date)](https://star-history.com/#syntropic137/syntropic137)

## License

MIT
