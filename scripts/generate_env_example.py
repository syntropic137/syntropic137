#!/usr/bin/env python3
"""Generate .env.example from Settings class definitions.

This script introspects the Settings class and generates a well-documented
.env.example file with all environment variables, their defaults, and descriptions.
See ADR-004: Environment Configuration with Pydantic Settings.

Usage:
    python scripts/generate_env_example.py
    # or
    just gen-env

The generated file will be placed at the project root as .env.example
"""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args, get_origin

from pydantic import SecretStr

if TYPE_CHECKING:
    from pydantic.fields import FieldInfo

# Add packages to path for import
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "packages" / "syn-shared" / "src"))

from syn_shared.settings.config import Settings  # noqa: E402
from syn_shared.settings.dependency_seed import DependencySeedSettings  # noqa: E402
from syn_shared.settings.dev_tooling import DevToolingSettings  # noqa: E402
from syn_shared.settings.disk import DiskSettings  # noqa: E402
from syn_shared.settings.e2b import E2BSettings  # noqa: E402
from syn_shared.settings.execution import ExecutionSettings, ExecutorPoolSettings  # noqa: E402
from syn_shared.settings.git_identity import OperatorSettings  # noqa: E402
from syn_shared.settings.github import GitHubAppSettings  # noqa: E402
from syn_shared.settings.image_verification import (  # noqa: E402
    ImageVerificationSettings,
)
from syn_shared.settings.infra import InfraSettings  # noqa: E402
from syn_shared.settings.platform_access import PlatformAccessSettings  # noqa: E402
from syn_shared.settings.recipes import RecipeSettings  # noqa: E402
from syn_shared.settings.session_inventory import SessionInventorySettings  # noqa: E402
from syn_shared.settings.session_store import SessionStoreSettings  # noqa: E402
from syn_shared.settings.storage import StorageSettings  # noqa: E402
from syn_shared.settings.workspace import (  # noqa: E402
    ContainerLoggingSettings,
    GitIdentitySettings,
    WorkspaceSettings,
)

sys.path.insert(0, str(Path(__file__).parent))

from settings_forwarding import NOT_FORWARDED  # noqa: E402

# THE ONLY QUOTING LAYER IN THIS FILE.
#
# `just` loads .env through dotenvy. A value dotenvy rejects breaks EVERY just
# recipe - including the pre-push hook, which then stops gating silently. That
# has happened twice: once from a bare regex default (cosign certificate
# identity, which contains `(`, `|` and `$`), and once from a fix that quoted
# only three of six emit sites.
#
# "Quote only when the value looks dangerous" is what produced both failures,
# because the danger set is never complete: apostrophes, double quotes, a
# leading quote character and embedded newlines all escaped it. So there is no
# danger set any more. Every non-empty value is single-quoted, unconditionally.
#
# Single quotes and not double quotes: dotenvy performs variable SUBSTITUTION
# inside double quotes, so a literal `$HOME` would silently change on load.
# Only single quotes suppress it. Empirically, dotenvy also rejects a
# backslash-escaped backtick inside double quotes outright, so the
# double-quoted form is not even universally parseable.
#
# `'"'"'` is the standard way to put an apostrophe inside a single-quoted
# string: close, emit a double-quoted apostrophe, reopen. Both POSIX shell and
# dotenvy concatenate the adjacent parts. (python-dotenv does not implement
# that concatenation; no current default contains an apostrophe, and dotenvy
# is the parser whose failure takes the whole build down.)
_APOSTROPHE_ESCAPE = "'\"'\"'"


def serialize_dotenv_value(value: str) -> str:
    """Serialize a RAW SEMANTIC value into the right-hand side of a .env line.

    The input is the value itself, never a pre-quoted lexical string. The
    output round-trips back to exactly that value under dotenvy and POSIX
    shell. Callers must not add quotes of their own.
    """
    if value == "":
        return ""
    return "'" + value.replace("'", _APOSTROPHE_ESCAPE) + "'"


def get_env_var_name(field_name: str, prefix: str = "") -> str:
    """Convert field name to environment variable name."""
    if prefix:
        return f"{prefix}{field_name.upper()}"
    return field_name.upper()


def get_default_value(field_info: FieldInfo) -> str:
    """Get the default value as a string for .env file."""
    from pydantic_core import PydanticUndefined

    default = field_info.default

    if default is None or default is PydanticUndefined:
        return ""

    # Handle SecretStr (extract plain value for .env.example defaults)
    if isinstance(default, SecretStr):
        return default.get_secret_value()

    # Handle enums
    if hasattr(default, "value"):
        return str(default.value)

    # Handle booleans
    if isinstance(default, bool):
        return str(default).lower()

    # Handle lists/tuples (e.g., regex patterns)
    if isinstance(default, list | tuple):
        return ""  # Empty for complex defaults

    # Returns the RAW value. Quoting is serialize_dotenv_value's job and only
    # its job - a second quoting layer here is what let `"$HOME"` reach the
    # file as a substitutable double-quoted string.
    return str(default)


def is_secret_type(field_type: type[Any]) -> bool:
    """Check if field type is a secret (should not show default)."""
    # Check direct type
    if field_type is SecretStr:
        return True

    # Check Optional[SecretStr]
    origin = get_origin(field_type)
    if origin is not None:
        args = get_args(field_type)
        if SecretStr in args:
            return True

    return False


def is_required(field_info: FieldInfo) -> bool:
    """Check if field is required (no default)."""
    return field_info.default is ... or (field_info.default is None and field_info.is_required())


def format_description(description: str | None, max_width: int = 78) -> list[str]:
    """Format description as comment lines."""
    if not description:
        return []

    # Wrap text to max width (accounting for "# " prefix)
    wrapped = textwrap.wrap(description, width=max_width - 2)
    return [f"# {line}" for line in wrapped]


def format_refusal(env_name: str) -> list[str]:
    """Comment lines warning that this variable is ignored, or none if it isn't.

    A setting the deployment discards must SAY so where the operator reads it.
    Silence is what #1101 was: SYN_IMAGE_VERIFY_ALLOW_LOCAL_IMAGES was set, the
    API restarted, and the old behaviour continued without a word. The reasons
    live in scripts/settings_forwarding.py, which is the same table that
    generates the compose passthrough, so this line cannot describe a
    refusal the stack no longer makes.
    """
    reason = NOT_FORWARDED.get(env_name)
    if reason is None:
        return []
    return format_description(f"IGNORED IN .env - {reason}")


def get_section_from_field_name(field_name: str) -> str:
    """Infer section from field name prefix."""
    prefixes = {
        "app_": "APPLICATION",
        "database_": "DATABASE",
        "event_store_": "EVENT STORE",
        "log_": "LOGGING",
        "anthropic_": "AGENT CONFIGURATION",
        "default_agent_": "AGENT CONFIGURATION",
        "default_max_": "AGENT CONFIGURATION",
        "artifact_": "STORAGE",
        "s3_": "STORAGE",
    }

    for prefix, section in prefixes.items():
        if field_name.startswith(prefix):
            return section

    return "OTHER"


def generate_settings_section(
    settings_class: type,
    section_name: str,
    prefix: str = "",
    description: str | None = None,
    exclude: set[str] | None = None,
) -> list[str]:
    """Generate env vars for a settings class."""
    lines: list[str] = []

    # Section header
    lines.extend(
        [
            "# " + "=" * 76,
            f"# {section_name}",
            "# " + "=" * 76,
        ]
    )

    if description:
        lines.append(f"# {description}")

    lines.append("")

    for field_name, field_info in settings_class.model_fields.items():
        if exclude and field_name in exclude:
            continue
        # Get field type from annotations
        field_type = settings_class.__annotations__.get(field_name, str)

        env_name = get_env_var_name(field_name, prefix)
        default = get_default_value(field_info)
        field_description = field_info.description

        # Add required marker to description
        required_marker = ""
        if is_required(field_info):
            required_marker = "[REQUIRED] "
        elif is_secret_type(field_type) and default == "":
            required_marker = "[REQUIRED when using this feature] "

        # Format description
        if field_description:
            full_description = required_marker + field_description
            desc_lines = format_description(full_description)
            lines.extend(desc_lines)

        lines.extend(format_refusal(env_name))

        # Add the variable
        if is_secret_type(field_type):
            lines.append(f"{env_name}=")
        else:
            lines.append(f"{env_name}={serialize_dotenv_value(default)}")

        lines.append("")

    return lines


def generate_env_example() -> str:
    """Generate .env.example content from all Settings classes."""
    lines: list[str] = []

    # Header
    lines.extend(
        [
            "# " + "=" * 76,
            "# SYNTROPIC137 - ENVIRONMENT CONFIGURATION",
            "# " + "=" * 76,
            "#",
            "# This file is AUTO-GENERATED from the Settings classes.",
            "# Do not edit manually - run: just gen-env",
            "#",
            "# Copy this file to .env and fill in your values.",
            "# Required variables are marked with [REQUIRED].",
            "# " + "=" * 76,
            "",
            "# " + "=" * 76,
            "# SECURITY WARNING",
            "# " + "=" * 76,
            "#",
            "# The Syn137 dashboard and API have no built-in authentication. Access control",
            "# relies entirely on network isolation (Docker internal network). If you expose",
            "# the dashboard via Cloudflare Tunnel or any public URL, you MUST add",
            "# authentication at the reverse proxy layer (e.g., Cloudflare Access, nginx",
            "# basic auth, or VPN). Never expose the dashboard to untrusted networks without",
            "# external authentication in place.",
            "#",
            "",
        ]
    )

    # 1Password secrets management — consumed by op_resolver.py before Settings() runs,
    # so these are NOT pydantic fields and must be emitted manually here.
    lines.extend(
        [
            "# " + "=" * 76,
            "# SECRETS MANAGEMENT (1PASSWORD)",
            "# " + "=" * 76,
            "# The vault name is derived automatically from APP_ENVIRONMENT:",
            "#   development → syn137-dev",
            "#   beta        → syn137-beta",
            "#   staging     → syn137-staging",
            "#   production  → syn137-prod",
            "#",
            "# No separate OP_VAULT variable is needed — set APP_ENVIRONMENT and the",
            "# resolver figures out which vault to use. If APP_ENVIRONMENT is 'test',",
            "# 'offline', or unset, 1Password resolution is skipped entirely.",
            "#",
            "# The resolver fetches every field from the 'syntropic137-config' item",
            "# in the derived vault and injects them into the environment.",
            "# Existing env vars are never overwritten.",
            "#",
            "# Precedence (highest → lowest): shell → 1Password → this file.",
            "#",
            "# Full setup guide: docs/development/1password-secrets.md",
            "",
            "# Per-vault service account tokens (one per vault, scoped to that vault only).",
            "# The resolver injects the matching token as OP_SERVICE_ACCOUNT_TOKEN before",
            "# calling the op CLI. Shell env always wins: if OP_SERVICE_ACCOUNT_TOKEN is",
            "# already set in your shell it takes priority.",
            "# Leave all blank to set OP_SERVICE_ACCOUNT_TOKEN directly in your shell.",
            "",
            "OP_SERVICE_ACCOUNT_TOKEN_SYN137_DEV=",
            "OP_SERVICE_ACCOUNT_TOKEN_SYN137_BETA=",
            "OP_SERVICE_ACCOUNT_TOKEN_SYN137_STAGING=",
            "OP_SERVICE_ACCOUNT_TOKEN_SYN137_PROD=",
            "",
        ]
    )

    # Group main Settings fields by section
    sections: dict[str, list[tuple[str, FieldInfo, type[Any]]]] = {}

    for field_name, field_info in Settings.model_fields.items():
        field_type = Settings.__annotations__.get(field_name, str)
        section = get_section_from_field_name(field_name)
        if section not in sections:
            sections[section] = []
        sections[section].append((field_name, field_info, field_type))

    # Define section order for main Settings
    section_order = [
        "APPLICATION",
        "DATABASE",
        "EVENT STORE",
        "LOGGING",
        "AGENT CONFIGURATION",
        "STORAGE",
        "OTHER",
    ]

    # Generate main Settings sections
    for section in section_order:
        if section not in sections:
            continue

        fields = sections[section]

        lines.extend(
            [
                "# " + "=" * 76,
                f"# {section}",
                "# " + "=" * 76,
                "",
            ]
        )

        for field_name, field_info, field_type in fields:
            env_name = get_env_var_name(field_name)
            default = get_default_value(field_info)
            description = field_info.description

            required_marker = ""
            if is_required(field_info):
                required_marker = "[REQUIRED] "
            elif is_secret_type(field_type) and default == "":
                required_marker = "[REQUIRED when using this feature] "

            if description:
                full_description = required_marker + description
                desc_lines = format_description(full_description)
                lines.extend(desc_lines)

            lines.extend(format_refusal(env_name))

            if is_secret_type(field_type):
                lines.append(f"{env_name}=")
            else:
                lines.append(f"{env_name}={serialize_dotenv_value(default)}")

            lines.append("")

    # Add GitHub App Settings (SYN_GITHUB_* prefix)
    # installation_id is excluded: it's discovered dynamically from webhook payloads.
    # Set it in .env only as an optional fallback for single-installation setups.
    lines.extend(
        generate_settings_section(
            GitHubAppSettings,
            "GITHUB APP (Secure Authentication)",
            prefix="SYN_GITHUB_",
            description="GitHub App for secure API access. See docs/deployment/github-app-setup.md",
            exclude={"installation_id"},
        )
    )

    # Add Development Tooling Settings (DEV__* prefix)
    lines.extend(
        generate_settings_section(
            DevToolingSettings,
            "DEVELOPMENT TOOLING",
            prefix="DEV__",
            description="Dev-only tools (webhook proxies, debug servers). Not needed in production.",
        )
    )

    # Add Workspace Settings (SYN_WORKSPACE_* prefix)
    lines.extend(
        generate_settings_section(
            WorkspaceSettings,
            "WORKSPACE ISOLATION (ADR-021)",
            prefix="SYN_WORKSPACE_",
            description="All workspaces are isolated by default. These settings control HOW.",
        )
    )

    # Execution concurrency budget (SYN_EXECUTION_* prefix, #1557). One limit
    # for every start path - direct, trigger and resume - sized against the
    # API's memory limit, so an operator raising API_MEMORY_LIMIT finds it.
    lines.extend(
        generate_settings_section(
            ExecutionSettings,
            "EXECUTION CONCURRENCY (#1557)",
            prefix="SYN_EXECUTION_",
            description="How many workflow executions run at once; the rest queue, visibly.",
        )
    )

    # The Executor Pool this process's ExecutionHost joins (SYN_EXECUTOR_POOL_*,
    # ADR-072 D13). Read only with SYN_EXECUTION_RUN_QUEUE_ENABLED on.
    lines.extend(
        generate_settings_section(
            ExecutorPoolSettings,
            "EXECUTOR POOL (ADR-072 D13)",
            prefix="SYN_EXECUTOR_POOL_",
            description="Which Executor Pool this executor joins. Read only with the run queue on.",
        )
    )

    # Workspace image signature verification (SYN_IMAGE_VERIFY_* prefix).
    # ON by default and fails closed: a remote workspace image must carry a
    # valid cosign keyless signature from the agentic-workspace publishing
    # workflow before a container is created.
    lines.extend(
        generate_settings_section(
            ImageVerificationSettings,
            "WORKSPACE IMAGE SIGNATURE VERIFICATION (cosign keyless)",
            prefix="SYN_IMAGE_VERIFY_",
            description="Verification is ON by default and fails closed. Requires cosign v2 on PATH.",
        )
    )

    # Add Git Identity Settings (SYN_GIT_* prefix)
    lines.extend(
        generate_settings_section(
            GitIdentitySettings,
            "GIT IDENTITY FOR WORKSPACE COMMITS",
            prefix="SYN_GIT_",
            description="Git identity for agent commits. Prefer GitHub App for authentication.",
        )
    )

    # Operator co-authorship (SYN_OPERATOR_* prefix). Forwarded into every
    # workspace, where the image's prepare-commit-msg hook turns them into a
    # Co-authored-by trailer. Undiscoverable here means undiscovered: the hook
    # has shipped for months and never fired because nobody knew to set these.
    lines.extend(
        generate_settings_section(
            OperatorSettings,
            "OPERATOR ATTRIBUTION ON AGENT COMMITS",
            prefix="SYN_OPERATOR_",
            description=(
                "Credits a human as co-author on every agent commit. Both are required; "
                "the email must belong to the GitHub account that should get the credit."
            ),
        )
    )

    # WHY: StorageSettings holds the new claude_plugins MinIO bucket name
    # (issue #726). The composed Settings.storage property reads from
    # SYN_STORAGE_* env vars, so they need to be discoverable in .env.example.
    lines.extend(
        generate_settings_section(
            StorageSettings,
            "OBJECT STORAGE (MinIO / artifacts / claude plugins)",
            prefix="SYN_STORAGE_",
            description="MinIO buckets and credentials. See ADR-012 (artifacts) and issue #726 (claude plugins).",
        )
    )

    lines.extend(
        generate_settings_section(
            DiskSettings,
            "DISK SPACE (workspace volume)",
            prefix="SYN_DISK_",
            description="Free-space thresholds: /health degrades below the first, admission refuses below the second (#1560).",
        )
    )

    lines.extend(
        generate_settings_section(
            DependencySeedSettings,
            "DEPENDENCY SEEDS (warm uv/pnpm caches)",
            prefix="SYN_DEPENDENCY_SEED_",
            description="Platform-warmed, read-only seeds copied into each workspace's cache at provision (#1714).",
        )
    )

    lines.extend(
        generate_settings_section(
            RecipeSettings,
            "AGENT RECIPES (ADR-082)",
            prefix="SYN_RECIPES_",
            description=(
                "Recipes that a workflow phase may name, and the tools that they may use. All "
                "three are paths in the API container, so mount them there. The registered "
                "programs run in that container too, beside the platform's secrets. Register only "
                "clients that send the work elsewhere, never a program that runs a project's code."
            ),
        )
    )

    lines.extend(
        generate_settings_section(
            SessionInventorySettings,
            "LOCAL SESSION INVENTORY",
            prefix="SYN_SESSION_INVENTORY_",
            description="Local discovery and transcript archive work without SeshMagic. Empty archive path uses ~/.syntropic137/session-inventory; Docker uses its persistent inventory volume.",
        )
    )

    lines.extend(
        generate_settings_section(
            E2BSettings,
            "E2B REMOTE WORKSPACES - EXPERIMENTAL, DEFAULT OFF",
            prefix="SYN_E2B_",
            description=(
                "Run workspaces as E2B cloud sandboxes (#1915). Off: Docker, unchanged. "
                "On without a key or template: startup fails. See docs/deployment/e2b.md."
            ),
        )
    )

    lines.extend(
        generate_settings_section(
            PlatformAccessSettings,
            "WORKSPACE ACCESS TO THE API - OPT-IN, DEFAULT OFF",
            prefix="SYN_PLATFORM_ACCESS_",
            description=(
                "Give each workspace phase a read-only, expiring, revocable API "
                "token (ADR-072). Off: no token is issued and the API refuses all "
                "workspace traffic."
            ),
        )
    )

    # Central session store (SYN_SESSION_STORE_* prefix).
    # OPT-IN, DEFAULT OFF: leaving SYN_SESSION_STORE_URL empty means no
    # session-store variable is injected into workspace containers at all, so
    # self-hosters with no SeshMagic instance are unaffected.
    lines.extend(
        generate_settings_section(
            SessionStoreSettings,
            "CENTRAL SESSION STORE (SeshMagic) - OPT-IN, DEFAULT OFF",
            prefix="SYN_SESSION_STORE_",
            description=(
                "Forward agent sessions to a central SeshMagic store. "
                "Leave SYN_SESSION_STORE_URL empty to disable entirely (the default)."
            ),
        )
    )

    # Add Container Logging Settings (SYN_LOGGING_* prefix)
    lines.extend(
        generate_settings_section(
            ContainerLoggingSettings,
            "CONTAINER LOGGING (ADR-021)",
            prefix="SYN_LOGGING_",
            description="Controls logging inside isolated containers for observability.",
        )
    )

    return "\n".join(lines)


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse an existing .env file into a dict of key=value pairs.

    Preserves values exactly as written (including quoted multi-line values).
    """
    if not path.exists():
        return {}

    env_vars: dict[str, str] = {}
    content = path.read_text()

    current_key: str | None = None
    current_value_lines: list[str] = []
    in_multiline = False

    for line in content.split("\n"):
        # Skip comments and empty lines (unless in multiline)
        if not in_multiline:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue

        if in_multiline:
            current_value_lines.append(line)
            # Check if this line ends the multiline value
            if line.rstrip().endswith('"') and not line.rstrip().endswith('\\"'):
                # End of multiline value
                full_value = "\n".join(current_value_lines)
                if current_key:
                    env_vars[current_key] = full_value
                current_key = None
                current_value_lines = []
                in_multiline = False
            continue

        # Parse KEY=VALUE
        if "=" in line:
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()

            # Check if this starts a multiline value (starts with " but doesn't end with ")
            if value.startswith('"') and not value.endswith('"'):
                in_multiline = True
                current_key = key
                current_value_lines = [value]
            else:
                env_vars[key] = value

    return env_vars


def sync_env_file(example_path: Path, env_path: Path) -> tuple[int, int, int, list[str]]:
    """Sync .env with .env.example idempotently.

    - Preserves existing values in .env
    - Adds new variables from .env.example with default values
    - Preserves extra variables not in .env.example (with warning)
    - Never overwrites user-configured values
    - Returns (existing_count, new_count, total_count, extra_vars)
    """
    # Parse existing .env
    existing_vars = parse_env_file(env_path)

    # Parse .env.example to get structure and defaults
    example_content = example_path.read_text()

    # Track what we're adding and what's in the template
    new_vars: list[str] = []
    template_keys: set[str] = set()

    output_lines: list[str] = []

    for line in example_content.split("\n"):
        stripped = line.strip()

        # Keep comments and section headers as-is
        if not stripped or stripped.startswith("#"):
            output_lines.append(line)
            continue

        # Parse KEY=VALUE
        if "=" in line:
            key, _, default_value = line.partition("=")
            key = key.strip()
            default_value = default_value.strip()
            template_keys.add(key)

            if key in existing_vars:
                # Preserve the existing assignment VERBATIM. parse_env_file
                # returns the lexical text as written, quotes included, so
                # re-serializing it would quote the quotes. Never mix lexical
                # strings with raw values.
                output_lines.append(f"{key}={existing_vars[key]}")
            else:
                # .env.example was written by serialize_dotenv_value, so this
                # right-hand side is already correctly serialized. Copy it.
                output_lines.append(f"{key}={default_value}")
                new_vars.append(key)
        else:
            output_lines.append(line)

    # Find extra variables in .env that aren't in the template
    extra_vars = [key for key in existing_vars if key not in template_keys]

    # Append extra variables in a separate section
    if extra_vars:
        output_lines.extend(
            [
                "",
                "# " + "=" * 76,
                "# EXTERNAL / UNKNOWN VARIABLES",
                "# " + "=" * 76,
                "# These variables are not defined in the Syn137 settings classes.",
                "# They may come from external tools, plugins, or manual additions.",
                "# Review periodically - remove if no longer needed.",
                "",
            ]
        )
        for key in sorted(extra_vars):
            # Verbatim, for the same reason as above: these came off disk.
            output_lines.append(f"{key}={existing_vars[key]}")
        output_lines.append("")

    # Write the synced .env
    env_path.write_text("\n".join(output_lines))

    existing_count = len([k for k in existing_vars if k in template_keys])
    new_count = len(new_vars)
    total_count = len(template_keys)

    return existing_count, new_count, total_count, extra_vars


def generate_infra_env_example() -> str:
    """Generate infra/.env.example from InfraSettings fields."""
    lines: list[str] = []

    # Header
    lines.extend(
        [
            "# " + "=" * 76,
            "# SYN137 INFRASTRUCTURE / DEPLOYMENT CONFIGURATION",
            "# " + "=" * 76,
            "#",
            "# This file is AUTO-GENERATED from InfraSettings.",
            "# Do not edit manually - run: just gen-env",
            "#",
            "# Infrastructure config ONLY.",
            "# Application config (API keys, GitHub creds, logging) lives in root .env.",
            "# See root .env.example (auto-generated from Settings classes).",
            "#",
            "# Copy this file to infra/.env and fill in your values.",
            "# " + "=" * 76,
            "",
        ]
    )

    # Group fields by their section (parsed from the class source comments)
    # We use generate_settings_section with the InfraSettings class directly,
    # but we need to split by section. InfraSettings uses no prefix.
    section_map: dict[str, list[str]] = {
        "DEPLOYMENT": ["container_registry", "image_tag"],
        "DATABASE (PostgreSQL)": ["postgres_password", "postgres_db", "postgres_user"],
        "CLOUDFLARE TUNNEL (Self-Host Only)": [
            "cloudflare_account_id",
            "cloudflare_api_token",
            "cloudflare_zone_id",
            "syn_public_hostname",
            "cloudflare_tunnel_name",
            "cloudflare_tunnel_token",
        ],
        "1PASSWORD - Docker Build Arg": ["include_op_cli"],
        "MINIO (Object Storage)": ["minio_root_user", "minio_root_password"],
        "REDIS": ["redis_password"],
        "RESOURCE LIMITS": [
            "api_memory_limit",
            "api_cpu_limit",
            "executor_memory_limit",
            "executor_cpu_limit",
            "ui_memory_limit",
            "ui_cpu_limit",
            "postgres_memory_limit",
            "postgres_cpu_limit",
            "event_store_memory_limit",
            "control_plane_cpu_shares",
            "collector_memory_limit",
            "collector_cpu_limit",
            "minio_memory_limit",
            "minio_cpu_limit",
            "redis_memory_limit",
            "redis_cpu_limit",
        ],
        "SELF-HOST-SPECIFIC (Optional)": [
            "syn_gateway_port",
            "syn_gateway_bind",
            "syn_gateway_ui",
            "syn_api_password",
            "syn_api_user",
            "restart_policy",
            "pg_shared_buffers",
            "pg_work_mem",
            "es_batch_size",
            "backup_schedule",
            "backup_retention_days",
            "backup_dir",
        ],
    }

    # A field missing from section_map used to vanish from the file without a
    # word, so a new infra setting shipped undocumented (#1600 nearly did).
    unplaced = set(InfraSettings.model_fields) - {f for fs in section_map.values() for f in fs}
    if unplaced:
        raise SystemExit(
            f"InfraSettings fields with no section in generate_infra_env_example: {sorted(unplaced)}"
        )

    for section_name, field_names in section_map.items():
        lines.extend(
            [
                "# " + "=" * 76,
                f"# {section_name}",
                "# " + "=" * 76,
                "",
            ]
        )

        for field_name in field_names:
            if field_name not in InfraSettings.model_fields:
                continue
            field_info = InfraSettings.model_fields[field_name]

            env_name = field_name.upper()
            default = get_default_value(field_info)
            description = field_info.description

            if description:
                desc_lines = format_description(description)
                lines.extend(desc_lines)

            lines.append(f"{env_name}={serialize_dotenv_value(default)}")
            lines.append("")

    return "\n".join(lines)


def _generate_and_sync(
    label: str,
    content: str,
    example_path: Path,
    env_path: Path,
) -> None:
    """Generate an .env.example and sync the corresponding .env."""
    example_path.write_text(content)
    print(f"  Generated {example_path.relative_to(PROJECT_ROOT)}")

    total_vars = sum(
        1 for line in content.split("\n") if "=" in line and not line.strip().startswith("#")
    )
    print(f"   {total_vars} environment variables documented")

    if env_path.exists():
        existing, new, _total, extra = sync_env_file(example_path, env_path)
        if new > 0:
            print(f"  Synced {env_path.relative_to(PROJECT_ROOT)}")
            print(f"   {existing} existing values preserved")
            print(f"   {new} new variables added")
        else:
            print(f"  {env_path.relative_to(PROJECT_ROOT)} is up to date ({existing} variables)")

        if extra:
            print(f"  {len(extra)} external variables in {label}:")
            for var in sorted(extra):
                print(f"   - {var}")
    else:
        print(
            f"  {env_path.relative_to(PROJECT_ROOT)} does not exist yet (create with setup wizard)"
        )


def main() -> None:
    """Generate .env.example files and sync .env idempotently."""
    # --- Root .env ---
    print("Root .env (application config):")
    _generate_and_sync(
        label="root .env",
        content=generate_env_example(),
        example_path=PROJECT_ROOT / ".env.example",
        env_path=PROJECT_ROOT / ".env",
    )

    print()

    # --- infra/.env ---
    print("infra/.env (infrastructure config):")
    _generate_and_sync(
        label="infra/.env",
        content=generate_infra_env_example(),
        example_path=PROJECT_ROOT / "infra" / ".env.example",
        env_path=PROJECT_ROOT / "infra" / ".env",
    )


if __name__ == "__main__":
    main()
