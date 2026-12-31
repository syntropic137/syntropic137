"""Canonical workspace paths for isolated agent execution.

These constants define the standard directory structure inside
isolated workspaces (Docker containers, VMs, etc.).

All paths are relative to /workspace (the container mount point).

ADR-036: Workspace Structure Convention
/workspace/
├── artifacts/
│   ├── input/   ← Previous phase outputs (read-only)
│   └── output/  ← Current phase deliverables (agent writes here)
└── repos/       ← Clone repositories here

Usage:
    from syn_shared.workspace_paths import (
        WORKSPACE_ROOT,
        WORKSPACE_OUTPUT_DIR,
        WORKSPACE_INPUT_DIR,
        WORKSPACE_REPOS_DIR,
    )

Note:
    These are PurePosixPath objects for platform-independent path handling.
    When used inside containers (always Linux), they work directly.
    On the host, convert to Path if needed: Path(str(WORKSPACE_OUTPUT_DIR))
"""

from pathlib import PurePosixPath

# Base workspace root (where host directory is mounted)
WORKSPACE_ROOT = PurePosixPath("/workspace")

# ADR-036: Artifacts directory structure
WORKSPACE_ARTIFACTS_DIR = WORKSPACE_ROOT / "artifacts"

# Agent output artifacts - collected after execution
# This is where the agent should write any output files
WORKSPACE_OUTPUT_DIR = WORKSPACE_ARTIFACTS_DIR / "output"

# Input artifacts from previous phases (read-only for agent)
WORKSPACE_INPUT_DIR = WORKSPACE_ARTIFACTS_DIR / "input"

# Repository directory for git operations
WORKSPACE_REPOS_DIR = WORKSPACE_ROOT / "repos"

# Injected context directory (task.json, input artifacts)
# This is where the orchestrator writes files for the agent
WORKSPACE_CONTEXT_DIR = WORKSPACE_ROOT / ".context"

# Task file location - contains phase configuration for the agent
WORKSPACE_TASK_FILE = WORKSPACE_CONTEXT_DIR / "task.json"

# Analytics events from hooks (written by agentic-workspace hooks)
WORKSPACE_ANALYTICS_DIR = WORKSPACE_ROOT / ".agentic" / "analytics"

# Analytics events file
WORKSPACE_ANALYTICS_FILE = WORKSPACE_ANALYTICS_DIR / "events.jsonl"

# Claude hooks and settings
WORKSPACE_CLAUDE_DIR = WORKSPACE_ROOT / ".claude"
WORKSPACE_HOOKS_DIR = WORKSPACE_CLAUDE_DIR / "hooks"
WORKSPACE_SETTINGS_FILE = WORKSPACE_CLAUDE_DIR / "settings.json"

# Container logs directory
WORKSPACE_LOGS_DIR = WORKSPACE_ROOT / ".logs"

# TMPDIR of every workspace. /tmp is mounted noexec, and this is not.
WORKSPACE_TMPDIR = WORKSPACE_ROOT / ".tmp"

# Outside of /workspace: the hooks of a phase's recipe, which the agent only reads (ADR-081 D7).
RECIPE_HOOKS_MOUNT = PurePosixPath("/opt/syn-recipe")
# Their counters and their log. In memory, and gone with the container.
RECIPE_HOOKS_STATE_DIR = PurePosixPath("/var/agentic/recipe-hooks")

# All exported constants
__all__ = [
    "RECIPE_HOOKS_MOUNT",
    "RECIPE_HOOKS_STATE_DIR",
    "WORKSPACE_ANALYTICS_DIR",
    "WORKSPACE_ANALYTICS_FILE",
    "WORKSPACE_ARTIFACTS_DIR",
    "WORKSPACE_CLAUDE_DIR",
    "WORKSPACE_CONTEXT_DIR",
    "WORKSPACE_HOOKS_DIR",
    "WORKSPACE_INPUT_DIR",
    "WORKSPACE_LOGS_DIR",
    "WORKSPACE_OUTPUT_DIR",
    "WORKSPACE_REPOS_DIR",
    "WORKSPACE_ROOT",
    "WORKSPACE_SETTINGS_FILE",
    "WORKSPACE_TASK_FILE",
    "WORKSPACE_TMPDIR",
]
