"""Typed string constants for environment variable names used across Syntropic137.

Centralizes all env var name literals so that:
- Typos are caught at import time (NameError) rather than at runtime
- Renaming an env var is a one-line change
- IDEs can trace every usage via the constant name

Pattern mirrors workspace_paths.py — plain module-level constants, no classes.

Usage:
    from syn_shared.env_constants import (
        ENV_CLAUDE_CODE_OAUTH_TOKEN,
        ENV_ANTHROPIC_API_KEY,
        ENV_CLAUDE_SESSION_ID,
    )

Model aliases are NOT here - they are not env var names. They live in
``syn_shared.agents.ModelAlias`` (issue #793).
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

# ---------------------------------------------------------------------------
# Deployment identity
# APP_ENVIRONMENT is read in more places than any other name here, and it does
# not select one thing but three: the 1Password vault, the deployment identity
# stamped on every captured session, and the compose project and network names.
# A typo in any one of those literals fails silently as "development".
# ---------------------------------------------------------------------------

ENV_APP_ENVIRONMENT = "APP_ENVIRONMENT"

# Stamped into the API image by its build (`pit_stop.sh` passes the tag), never
# chosen per deployment, so deliberately not a Settings field (see
# syn_api.build_info). Empty in compose and dry-run builds.
ENV_BUILD_IMAGE_TAG = "SYN_BUILD_IMAGE_TAG"

# Per-dispatch identity, supplied only after durable invocation registration.
ENV_AGENTIC_INVOCATION_ID = "AGENTIC_INVOCATION_ID"
ENV_AGENTIC_ATTEMPT_ID = "AGENTIC_ATTEMPT_ID"

# ---------------------------------------------------------------------------
# Agent credential env vars
# Read from Settings (pydantic-settings); these are the raw env var name strings.
# ---------------------------------------------------------------------------

ENV_ANTHROPIC_API_KEY = "ANTHROPIC_API_KEY"
ENV_CLAUDE_CODE_OAUTH_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
ENV_CODEX_AUTH_JSON = "CODEX_AUTH_JSON"
ENV_OPENAI_API_KEY = "OPENAI_API_KEY"
ENV_GITHUB_APP_TOKEN = "GITHUB_APP_TOKEN"
ENV_GITHUB_TOKEN = "GITHUB_TOKEN"

# ---------------------------------------------------------------------------
# Git identity env vars
# Set during workspace setup phase; git requires author and committer separately,
# even though in this codebase they're always the same (GitHub App bot identity).
# ---------------------------------------------------------------------------

ENV_GIT_AUTHOR_EMAIL = "GIT_AUTHOR_EMAIL"
ENV_GIT_AUTHOR_NAME = "GIT_AUTHOR_NAME"
ENV_GIT_COMMITTER_EMAIL = "GIT_COMMITTER_EMAIL"
ENV_GIT_COMMITTER_NAME = "GIT_COMMITTER_NAME"

# ---------------------------------------------------------------------------
# Agent execution env vars
# Injected into the workspace container environment at provision time.
# ---------------------------------------------------------------------------

ENV_CLAUDE_SESSION_ID = "CLAUDE_SESSION_ID"
ENV_ANTHROPIC_BASE_URL = "ANTHROPIC_BASE_URL"
ENV_CLAUDE_CODE_ENABLE_TELEMETRY = "CLAUDE_CODE_ENABLE_TELEMETRY"
ENV_OTEL_EXPORTER_OTLP_ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"

#: Claude Code's model selection, pinned by ``syn_shared.agents.claude_model_pin_env``
#: so subagents and delegate sessions never fall back to the CLI's own catalog.
ENV_ANTHROPIC_MODEL = "ANTHROPIC_MODEL"
ENV_ANTHROPIC_DEFAULT_OPUS_MODEL = "ANTHROPIC_DEFAULT_OPUS_MODEL"
ENV_ANTHROPIC_DEFAULT_SONNET_MODEL = "ANTHROPIC_DEFAULT_SONNET_MODEL"
ENV_ANTHROPIC_DEFAULT_HAIKU_MODEL = "ANTHROPIC_DEFAULT_HAIKU_MODEL"
ENV_ANTHROPIC_DEFAULT_FABLE_MODEL = "ANTHROPIC_DEFAULT_FABLE_MODEL"

#: WHICH repository `gh` acts on, in `owner/repo` form (#1187).
#:
#: Read by the `gh` CLI inside the workspace, not by anything here. `gh`
#: otherwise resolves the repository from the git remotes of the working tree
#: and fails BEFORE any API call when there is no tree, so a phase that
#: declares `clone_repos: false` has no way to answer the question. This
#: variable is that answer.
ENV_GH_REPO = "GH_REPO"

#: When this phase is killed, as ISO 8601 UTC, and the whole budget it was
#: given in seconds (#1546). Read by the agent, not by anything here: it cannot
#: see a clock, and phases died at exit 124 holding finished, unpushed work.
#: Fixed once per phase, so every retry attempt is told the same deadline.
ENV_SYN_PHASE_DEADLINE = "SYN_PHASE_DEADLINE"
ENV_SYN_PHASE_TIMEOUT_SECONDS = "SYN_PHASE_TIMEOUT_SECONDS"

#: Which Execution and Phase a command Phase's step runs for (ADR-078 D1). A
#: step that calls an external service tags its work with them, e.g. the
#: build-service run tag ``syn:<execution-id>``, so the service can attribute
#: and clean up after a cancelled Execution.
ENV_SYN_EXECUTION_ID = "SYN_EXECUTION_ID"
ENV_SYN_PHASE_ID = "SYN_PHASE_ID"


def phase_deadline_of(environment: Mapping[str, str] | None) -> datetime | None:
    """The phase deadline a launch environment carries, or None if it carries none.

    The inverse of how the domain writes it (``isoformat``), kept beside the
    variable's name so the two cannot drift. Read by the workspace adapter to
    bound the phase's platform token (ADR-072).
    """
    raw = (environment or {}).get(ENV_SYN_PHASE_DEADLINE)
    return None if raw is None else datetime.fromisoformat(raw)


# ---------------------------------------------------------------------------
# Workspace infrastructure env vars
# Read by the workspace adapter at initialisation; not in pydantic Settings.
# ---------------------------------------------------------------------------

ENV_SYN_WORKSPACE_CONTAINER_DIR = "SYN_WORKSPACE_CONTAINER_DIR"
#: The port uvicorn binds inside the API container (Dockerfile CMD).
ENV_SYN_API_PORT = "SYN_API_PORT"
ENV_SYN_WORKSPACE_HOST_DIR = "SYN_WORKSPACE_HOST_DIR"
ENV_SYN_AGENT_NETWORK = "SYN_AGENT_NETWORK"

# ---------------------------------------------------------------------------
# Workspace image signature verification env vars
#
# Backed by ImageVerificationSettings (env_prefix SYN_IMAGE_VERIFY_). Named
# here because the verification code quotes them in operator-facing error
# messages, and those strings must not drift from the settings fields.
# ---------------------------------------------------------------------------

ENV_SYN_IMAGE_VERIFY_ENABLED = "SYN_IMAGE_VERIFY_ENABLED"
ENV_SYN_IMAGE_VERIFY_ALLOW_LOCAL_IMAGES = "SYN_IMAGE_VERIFY_ALLOW_LOCAL_IMAGES"
ENV_SYN_IMAGE_VERIFY_COSIGN_PATH = "SYN_IMAGE_VERIFY_COSIGN_PATH"
ENV_SYN_IMAGE_VERIFY_CERTIFICATE_IDENTITY_REGEXP = "SYN_IMAGE_VERIFY_CERTIFICATE_IDENTITY_REGEXP"

#: Backed by WorkspaceSettings.docker_image; quoted in stale-default messages.
ENV_SYN_WORKSPACE_DOCKER_IMAGE = "SYN_WORKSPACE_DOCKER_IMAGE"

# ---------------------------------------------------------------------------
# Session store capability env vars (agentic-workspace workspace image)
#
# These are read INSIDE the workspace container by the session-store capability
# that ships in the agentic-workspace workspace image. Syn137 does not read
# them; it only writes them into the container environment at provision time.
#
# The capability is a complete no-op when AGENTIC_SESSION_STORE_PROVIDER is
# unset: no init, no doctor, no finalize. That is the self-hostability
# guarantee — an operator with no SeshMagic instance gets byte-identical
# behaviour because Syn137 omits the whole block rather than setting "none".
# ---------------------------------------------------------------------------

ENV_AGENTIC_SESSION_STORE_PROVIDER = "AGENTIC_SESSION_STORE_PROVIDER"
ENV_AGENTIC_SESSION_STORE_URL = "AGENTIC_SESSION_STORE_URL"
ENV_AGENTIC_SESSION_STORE_AUTH = "AGENTIC_SESSION_STORE_AUTH"
ENV_AGENTIC_SESSION_STORE_SPOOL = "AGENTIC_SESSION_STORE_SPOOL"

#: How many workflow executions one API process runs at once, across every start
#: path (direct, trigger, resume; #1557). Bound to the settings field by
#: `validation_alias`, so this name is what pydantic actually reads rather than
#: a second spelling kept in step by hand.
ENV_SYN_EXECUTION_MAX_CONCURRENT = "SYN_EXECUTION_MAX_CONCURRENT"

#: RETIRED by #1557. It bounded the trigger dispatcher (and, unnamed, resumes)
#: but never direct API starts. Read only to warn an operator who still sets it
#: that it no longer does anything.
ENV_SYN_POLLING_MAX_CONCURRENT_DISPATCHES = "SYN_POLLING_MAX_CONCURRENT_DISPATCHES"
ENV_AGENTIC_SESSION_STORE_PARTITION = "AGENTIC_SESSION_STORE_PARTITION"
ENV_AGENTIC_SESSION_STORE_TAGS = "AGENTIC_SESSION_STORE_TAGS"

#: WHICH deployment produced a session (APS-V1-0004 ``origin.deployment``).
#:
#: Its own variable, and NOT a tag. The capability adapter maps this one onto
#: the exporter's SESSION_STORE_ORIGIN_DEPLOYMENT, which is what stamps
#: ``origin.deployment`` on the envelope. Tags are free-form metadata the
#: exporter does not read for origin, so a deployment sent as a tag arrives at
#: the store as ``origin.deployment: null`` while everything else looks healthy.
ENV_AGENTIC_SESSION_STORE_DEPLOYMENT = "AGENTIC_SESSION_STORE_DEPLOYMENT"

#: Restores the session store's hard fail: with it set, an unreachable store
#: fails the workspace instead of degrading it (agentic-workspace #27). Never
#: emitted by syn137 - capture is fail-open by policy - and reserved so a
#: caller's ``extra_environment`` cannot force a hard fail on its own
#: workspace (#1516).
ENV_AGENTIC_SESSION_STORE_REQUIRED = "AGENTIC_SESSION_STORE_REQUIRED"

#: Every variable in the session-store contract. Used by the workspace adapter
#: to emit the block and by tests to assert the "not configured" path leaks none
#: of them. Keep in sync with the constants above.
SESSION_STORE_CONTRACT_ENV_VARS: frozenset[str] = frozenset(
    {
        ENV_AGENTIC_SESSION_STORE_PROVIDER,
        ENV_AGENTIC_SESSION_STORE_URL,
        ENV_AGENTIC_SESSION_STORE_AUTH,
        ENV_AGENTIC_SESSION_STORE_SPOOL,
        ENV_AGENTIC_SESSION_STORE_PARTITION,
        ENV_AGENTIC_SESSION_STORE_TAGS,
        ENV_AGENTIC_SESSION_STORE_DEPLOYMENT,
    }
)

#: Every name a CALLER may not set: the contract syn137 emits, plus the names
#: it deliberately never emits but that would change the capability's policy.
SESSION_STORE_RESERVED_ENV_VARS: frozenset[str] = SESSION_STORE_CONTRACT_ENV_VARS | {
    ENV_AGENTIC_SESSION_STORE_REQUIRED
}

__all__ = [
    "ENV_AGENTIC_ATTEMPT_ID",
    "ENV_AGENTIC_INVOCATION_ID",
    "ENV_AGENTIC_SESSION_STORE_AUTH",
    "ENV_AGENTIC_SESSION_STORE_DEPLOYMENT",
    "ENV_AGENTIC_SESSION_STORE_PARTITION",
    "ENV_AGENTIC_SESSION_STORE_PROVIDER",
    "ENV_AGENTIC_SESSION_STORE_REQUIRED",
    "ENV_AGENTIC_SESSION_STORE_SPOOL",
    "ENV_AGENTIC_SESSION_STORE_TAGS",
    "ENV_AGENTIC_SESSION_STORE_URL",
    "ENV_ANTHROPIC_API_KEY",
    "ENV_ANTHROPIC_BASE_URL",
    "ENV_ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ENV_ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ENV_ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ENV_ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ENV_ANTHROPIC_MODEL",
    "ENV_APP_ENVIRONMENT",
    "ENV_CLAUDE_CODE_ENABLE_TELEMETRY",
    "ENV_CLAUDE_CODE_OAUTH_TOKEN",
    "ENV_CLAUDE_SESSION_ID",
    "ENV_CODEX_AUTH_JSON",
    "ENV_GH_REPO",
    "ENV_GITHUB_APP_TOKEN",
    "ENV_GITHUB_TOKEN",
    "ENV_GIT_AUTHOR_EMAIL",
    "ENV_GIT_AUTHOR_NAME",
    "ENV_GIT_COMMITTER_EMAIL",
    "ENV_GIT_COMMITTER_NAME",
    "ENV_OPENAI_API_KEY",
    "ENV_OTEL_EXPORTER_OTLP_ENDPOINT",
    "ENV_SYN_AGENT_NETWORK",
    "ENV_SYN_API_PORT",
    "ENV_SYN_EXECUTION_MAX_CONCURRENT",
    "ENV_SYN_IMAGE_VERIFY_ALLOW_LOCAL_IMAGES",
    "ENV_SYN_IMAGE_VERIFY_CERTIFICATE_IDENTITY_REGEXP",
    "ENV_SYN_IMAGE_VERIFY_COSIGN_PATH",
    "ENV_SYN_IMAGE_VERIFY_ENABLED",
    "ENV_SYN_POLLING_MAX_CONCURRENT_DISPATCHES",
    "ENV_SYN_WORKSPACE_CONTAINER_DIR",
    "ENV_SYN_WORKSPACE_DOCKER_IMAGE",
    "ENV_SYN_WORKSPACE_HOST_DIR",
    "SESSION_STORE_CONTRACT_ENV_VARS",
    "SESSION_STORE_RESERVED_ENV_VARS",
]
