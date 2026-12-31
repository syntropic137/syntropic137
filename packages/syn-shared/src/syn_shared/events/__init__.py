"""Shared event type definitions.

This is the SINGLE SOURCE OF TRUTH for event type names.
All producers and consumers MUST use these constants.

If you add a new event type:
1. Add the constant here
2. Add to VALID_EVENT_TYPES set
3. The type checker will catch any mismatches
"""

from typing import Literal, get_args

# Tool execution events
# MUST match agentic_isolation.EventType (the producer)
# Values are canonical Claude Code hook names (ADR-042)
TOOL_EXECUTION_STARTED = "tool_execution_started"
TOOL_EXECUTION_COMPLETED = "tool_execution_completed"
TOOL_BLOCKED = "tool_blocked"

# Session lifecycle events
SESSION_STARTED = "session_started"
SESSION_COMPLETED = "session_completed"
SESSION_ERROR = "session_error"
SESSION_SUMMARY = "session_summary"  # Aggregated summary with cumulative totals

# Subagent lifecycle events (Task tool spawns nested agents)
# See agentic_isolation.providers.claude_cli.EventParser for detection logic
SUBAGENT_STARTED = "subagent_started"
SUBAGENT_STOPPED = "subagent_stopped"

# Token/cost events
TOKEN_USAGE = "token_usage"
COST_RECORDED = "cost_recorded"

# Phase events
PHASE_STARTED = "phase_started"
PHASE_COMPLETED = "phase_completed"

# Error events
ERROR = "error"

# Git observability events (from agentic-workspace observability plugin)
# Emitted by post-commit, pre-push, post-merge, post-rewrite hooks and
# PreToolUse/PostToolUse git command detection (agentic-primitives PR #82)
GIT_COMMIT = "git_commit"
GIT_PUSH = "git_push"
GIT_BRANCH_CHANGED = "git_branch_changed"
GIT_OPERATION = "git_operation"
GIT_MERGE = "git_merge"
GIT_REWRITE = "git_rewrite"
GIT_CHECKOUT = "git_checkout"

# Claude Code hook events (from observability plugin, all 14 lifecycle hooks)
TOOL_EXECUTION_FAILED = "tool_execution_failed"
TEAMMATE_IDLE = "teammate_idle"
TASK_COMPLETED = "task_completed"

# Security / permission events (from agentic_events.EventType)
SECURITY_DECISION = "security_decision"
PERMISSION_REQUESTED = "permission_requested"

# Agent control events (from agentic_events.EventType)
AGENT_STOPPED = "agent_stopped"

# Context management events (from agentic_events.EventType)
CONTEXT_COMPACTED = "context_compacted"

# System / notification events (from agentic_events.EventType)
SYSTEM_NOTIFICATION = "system_notification"

# User interaction events (from agentic_events.EventType)
USER_PROMPT_SUBMITTED = "user_prompt_submitted"

# OTLP observability events (from workspace OTel push — ADR-056)
OTLP_LOG = "otlp_log"

# Credential lifecycle (#725). Produced by Syn137 itself when the agent's git
# credential expired and no renewal succeeded before it did.
GIT_CREDENTIAL_LAPSED = "git_credential_lapsed"

# Capacity telemetry (#1310), produced by Syn137 itself: what a phase
# workspace consumed, measured at teardown.
WORKSPACE_RESOURCE_USAGE = "workspace_resource_usage"
#: The OCI runtime agentic-workspace resolved for one phase workspace (SYN-1),
#: produced by Syn137 itself from the provider's answer, recorded at launch.
WORKSPACE_RUNTIME = "workspace_runtime"
#: The hooks of a phase's recipe that its agent runs under, and the exit gates
#: that nobody runs yet (ADR-081 D7), recorded at launch.
RECIPE_HOOKS = "recipe_hooks"
#: One in-phase retry of a busy upstream (#1882): which provider and model, and
#: which transient kind earned it. Lane 2: counted for quota pressure, never
#: replayed for state.
UPSTREAM_RETRY = "upstream_retry"

# Type-safe literal union (like TypeScript)
# MUST match the constants above and agentic_isolation.EventType
EventType = Literal[
    "tool_execution_started",
    "tool_execution_completed",
    "tool_execution_failed",
    "tool_blocked",
    "session_started",
    "session_completed",
    "session_error",
    "session_summary",
    "subagent_started",
    "subagent_stopped",
    "token_usage",
    "cost_recorded",
    "phase_started",
    "phase_completed",
    "error",
    "git_commit",
    "git_push",
    "git_branch_changed",
    "git_operation",
    "git_merge",
    "git_rewrite",
    "git_checkout",
    "teammate_idle",
    "task_completed",
    # Added to match agentic_events.types.EventType (producer)
    "security_decision",
    "permission_requested",
    "agent_stopped",
    "context_compacted",
    "system_notification",
    "user_prompt_submitted",
    "otlp_log",
    # Session capture (Lane 2 telemetry). Produced by Syn137 itself rather than
    # by an agent hook, from the workspace finalizer's report. It lives here for
    # the same reason as everything above: VALID_EVENT_TYPES gates the write
    # path, so a type the domain knows about and this Literal does not is a
    # write that fails validation at the point of recording.
    "session_capture",
    # The session-store capability's start-up verdict (#1516), produced by
    # Syn137 at agent launch for the same gating reason.
    "capability_status",
    # Credential lifecycle (#725), produced by Syn137 for the same gating reason.
    "git_credential_lapsed",
    # Capacity telemetry (#1310), produced by Syn137 for the same gating reason.
    "workspace_resource_usage",
    # Workspace runtime telemetry (SYN-1), produced by Syn137 for the same gating reason.
    "workspace_runtime",
    "recipe_hooks",
    # Upstream retry telemetry (#1882), produced by Syn137 for the same gating reason.
    "upstream_retry",
]

# Runtime validation set (auto-generated from Literal)
VALID_EVENT_TYPES: set[str] = set(get_args(EventType))

#: What the git hooks inside a workspace print to tool output (ADR-043), and
#: so the only types EmbeddedEventScanner accepts from it. Narrower than
#: VALID_EVENT_TYPES on purpose: a cost observation in tool output is not
#: the leader's spend, and a delegate is priced from its transcript (#935).
GIT_HOOK_EVENT_TYPES: tuple[str, ...] = (
    GIT_COMMIT,
    GIT_PUSH,
    GIT_BRANCH_CHANGED,
    GIT_OPERATION,
    GIT_MERGE,
    GIT_REWRITE,
    GIT_CHECKOUT,
)


def is_valid_event_type(event_type: str) -> bool:
    """Check if event type is valid."""
    return event_type in VALID_EVENT_TYPES


__all__ = [
    "AGENT_STOPPED",
    "CONTEXT_COMPACTED",
    "COST_RECORDED",
    "ERROR",
    "GIT_BRANCH_CHANGED",
    "GIT_CHECKOUT",
    "GIT_COMMIT",
    "GIT_CREDENTIAL_LAPSED",
    "GIT_HOOK_EVENT_TYPES",
    "GIT_MERGE",
    "GIT_OPERATION",
    "GIT_PUSH",
    "GIT_REWRITE",
    "OTLP_LOG",
    "PERMISSION_REQUESTED",
    "PHASE_COMPLETED",
    "PHASE_STARTED",
    "RECIPE_HOOKS",
    "SECURITY_DECISION",
    "SESSION_COMPLETED",
    "SESSION_ERROR",
    "SESSION_STARTED",
    "SESSION_SUMMARY",
    "SUBAGENT_STARTED",
    "SUBAGENT_STOPPED",
    "SYSTEM_NOTIFICATION",
    "TASK_COMPLETED",
    "TEAMMATE_IDLE",
    "TOKEN_USAGE",
    "TOOL_BLOCKED",
    "TOOL_EXECUTION_COMPLETED",
    "TOOL_EXECUTION_FAILED",
    "TOOL_EXECUTION_STARTED",
    "UPSTREAM_RETRY",
    "USER_PROMPT_SUBMITTED",
    "VALID_EVENT_TYPES",
    "WORKSPACE_RESOURCE_USAGE",
    "WORKSPACE_RUNTIME",
    "EventType",
    "is_valid_event_type",
]
