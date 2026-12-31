"""Pydantic models for parsing workflow YAML definitions.

These models define the schema for workflow YAML files and provide
validation when loading workflow definitions from disk. Phases may
specify a ``prompt_file`` referencing an external ``.md`` file instead
of an inline ``prompt_template``. The ``.md`` file is loaded via
:func:`~syn_domain.contexts.orchestration._shared.md_prompt_loader.load_md_prompt`
and its frontmatter is merged into the phase definition at load time.

Phases can also reference shared prompts from a phase library using
the ``shared://`` prefix (e.g. ``prompt_file: shared://create-pr``),
which resolves to ``phase-library/create-pr.md`` relative to the
package root.  Content is resolved at load/install time (copy-on-create
semantics) — no runtime coupling to the library.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from syn_domain.contexts.orchestration._shared.antigravity_phase import (
    require_unmixed_antigravity,
)
from syn_domain.contexts.orchestration._shared.claude_plugin_ref import (
    ClaudePluginRef,  # noqa: TC001 - needed at runtime for Pydantic field validation
)
from syn_domain.contexts.orchestration._shared.command_phase import (
    CommandStep,
    InconsistentPhaseKindError,
    PhaseKind,
)
from syn_domain.contexts.orchestration._shared.md_prompt_loader import (
    load_md_prompt,
    normalize_frontmatter,
)
from syn_domain.contexts.orchestration._shared.retired_phase_fields import (
    reject_retired_fields,
)
from syn_domain.contexts.orchestration._shared.skill_ref import (
    SkillRef,
    expand_skill_entry,
)
from syn_domain.contexts.orchestration._shared.tags import TagSet
from syn_domain.contexts.orchestration._shared.workspace_resources import WorkspaceResourceRequest
from syn_domain.contexts.orchestration.domain.aggregate_eval.value_objects import (  # noqa: TC001 - pydantic field type
    EvalId,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.value_objects import (
    RECIPE_NAME,
    FallbackAgent,
    InputDeclaration,
    PhaseDefinition,
    PhaseExecutionType,
    WorkflowClassification,
    WorkflowType,
    require_consistent_phase_kind,
    require_servable_recipe,
    require_supported_execution_type,
)
from syn_shared.agents import (
    DEFAULT_PHASE_SANDBOX,
    PROVIDERS_WITHOUT_TOOL_LIST,
    REMOVED_INTERACTIVE_PROVIDER,
    AgentProvider,
    require_enforceable_cost_limit,
    require_phase_model,
    require_runnable_sandbox,
)
from syn_shared.delegation import require_delegation_support
from syn_shared.platform_access import PlatformScope
from syn_shared.tools import require_supported_tools

_SHARED_PREFIX = "shared://"

#: The one grammar for a phase id, in the spelling Pydantic's `pattern=` takes.
#:
#: A phase id is INTERPOLATED INTO A FILESYSTEM PATH: outputs from a phase are
#: injected into the next phase's workspace at `artifacts/input/<phase-id>/`.
#: `min_length=1` alone accepted `../../../tmp/owned`, which escapes the
#: workspace on injection - and with the Docker backend the write lands on the
#: host beside the mount, not merely elsewhere inside the container.
#:
#: Workflows are installable from a marketplace, so the author of a phase id is
#: not necessarily the operator running it. That makes this reachable by an
#: untrusted party, which is what decides the grammar: an allowlist, not a `..`
#: denylist. Denylists lose to encoding tricks; a closed character set does not.
#:
#: EVERY consumer must come through here. Three hand-written copies of this
#: pattern existed before #1298, and the fourth one drifted - a workflow-gate
#: regex left the `.` out, so it read `premise.old.md` as a reference to
#: `premise` and reported a phase that does not exist as one that does. Two
#: independently written patterns for one grammar is how that happens, and it
#: is silent, so there is exactly one pattern now.
PHASE_ID_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$"

_PHASE_ID = re.compile(PHASE_ID_PATTERN)


def is_phase_id(value: str) -> bool:
    """True when `value` is a phase id IN ITS ENTIRETY.

    Callers get a decision, not a pattern, because the pattern has a trap in
    it that every caller would otherwise have to remember: Python's `$` also
    matches before a trailing newline, so `_PHASE_ID.match("premise\n")`
    succeeds. That is the same bug as the gate regex above - a matcher
    answering "is this whole thing an id?" that can succeed on less than the
    whole thing - and `fullmatch` is the only spelling without it.
    """
    return _PHASE_ID.fullmatch(value) is not None


def _resolve_shared_prompt_path(
    phase_id: str,
    prompt_file: str,
    phase_library_dir: Path | None,
) -> Path:
    """Resolve a ``shared://`` prompt reference to a filesystem path.

    Raises:
        ValueError: If no library dir is provided, reference is empty,
            or the resolved path escapes the library directory.
    """
    if phase_library_dir is None:
        msg = (
            f"Phase '{phase_id}': shared:// reference "
            f"'{prompt_file}' requires a phase-library directory"
        )
        raise ValueError(msg)

    ref_name = prompt_file.removeprefix(_SHARED_PREFIX)
    if not ref_name:
        msg = f"Phase '{phase_id}': shared:// reference is empty"
        raise ValueError(msg)

    prompt_path = phase_library_dir / f"{ref_name}.md"
    resolved = prompt_path.resolve()
    lib_resolved = phase_library_dir.resolve()
    if lib_resolved not in resolved.parents and resolved != lib_resolved:
        msg = f"Phase '{phase_id}': shared:// path '{ref_name}' escapes phase-library directory"
        raise ValueError(msg)

    return resolved


def _resolve_local_prompt_path(prompt_file: str, base_dir: Path) -> Path:
    """Resolve a relative prompt_file path with traversal security.

    Raises:
        ValueError: If the path is absolute or escapes the base directory.
    """
    prompt_path = Path(prompt_file)
    if prompt_path.is_absolute():
        msg = f"prompt_file must be a relative path, got: {prompt_file!r}"
        raise ValueError(msg)

    resolved = (base_dir / prompt_path).resolve()
    base_resolved = base_dir.resolve()
    if base_resolved not in resolved.parents and resolved != base_resolved:
        msg = f"prompt_file path {prompt_file!r} escapes base directory {str(base_resolved)!r}"
        raise ValueError(msg)

    return resolved


def _resolve_phase_prompt_file(
    phase: dict[str, Any],
    base_dir: Path,
    *,
    phase_library_dir: Path | None = None,
) -> None:
    """Resolve a single phase's prompt_file reference in-place.

    Loads the .md file, sets prompt_template to its body,
    merges normalized frontmatter (YAML values take precedence),
    and removes the prompt_file key.

    Supports ``shared://`` prefix for phase-library references.
    """
    if "prompt_template" in phase and phase["prompt_template"] is not None:
        msg = (
            f"Phase '{phase.get('id', '?')}': specify either "
            "'prompt_template' or 'prompt_file', not both"
        )
        raise ValueError(msg)

    prompt_file: str = phase["prompt_file"]
    phase_id = str(phase.get("id", "?"))

    if prompt_file.startswith(_SHARED_PREFIX):
        resolved = _resolve_shared_prompt_path(phase_id, prompt_file, phase_library_dir)
    else:
        resolved = _resolve_local_prompt_path(prompt_file, base_dir)

    md_prompt = load_md_prompt(resolved)

    # Merge frontmatter — YAML phase values take precedence.
    normalized = normalize_frontmatter(md_prompt.metadata)
    for key, value in normalized.items():
        if key not in phase or phase[key] is None:
            phase[key] = value

    phase["prompt_template"] = md_prompt.content
    del phase["prompt_file"]


class RepositoryConfig(BaseModel):
    """Repository configuration for a workflow."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str = Field(..., min_length=1)
    ref: str = Field(default="main")


#: Input names a workflow may NOT declare, because the execute API refuses them.
#:
#: ADR-063 made repository identity typed on ``repos[]`` rather than smuggled
#: through ``inputs``. The API rejects these at its boundary - but nothing
#: stopped a workflow DECLARING one, and the dashboard renders declared inputs.
#: The result was a form field that could never be submitted by any value
#: (#942). Defined here and imported by the API so the two cannot drift.
#:
#: ``tags`` joined for the same reason (#967): tags travel on the typed
#: ``tags`` field of the execute request, so a ``tags`` input would be a second,
#: untyped spelling of the same thing that no filter ever sees.
RESERVED_REPO_INPUT_NAMES: frozenset[str] = frozenset({"repos", "repository"})
RESERVED_INPUT_NAMES: frozenset[str] = RESERVED_REPO_INPUT_NAMES | {"tags"}

#: Where each reserved name is passed instead, for the error a caller sees.
RESERVED_INPUT_HOMES: dict[str, str] = {
    "repos": "the typed 'repos' array (CLI: -R <owner/repo>)",
    "repository": "the typed 'repos' array (CLI: -R <owner/repo>)",
    "tags": "the typed 'tags' array (CLI: --tag <tag>)",
}


class InputYamlDefinition(BaseModel):
    """Input declaration as parsed from YAML.

    Maps to domain InputDeclaration.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(..., min_length=1)
    description: str | None = None
    required: bool = True
    default: str | None = None

    def to_domain(self) -> InputDeclaration:
        """Convert to domain InputDeclaration."""
        return InputDeclaration(
            name=self.name,
            description=self.description,
            required=self.required,
            default=self.default,
        )


class AgentYamlDefinition(BaseModel):
    """Per-phase ``agent`` block as parsed from YAML.

    Selects which headless agent provider drives the phase (``claude`` for
    the default ``claude -p`` docker-exec path, ``codex`` for the
    programmatic ``codex exec`` harness on the same path) and optionally
    the model. ``antigravity`` can be stored, but not started yet.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: Literal["claude", "codex", "antigravity"] | None = None
    """One of: ``claude`` (default; ``claude -p`` path), ``codex``
    (programmatic ``codex exec`` harness on the same docker path),
    ``antigravity`` (``agy``; needs a ``model``, and cannot be started yet).

    A ``Literal`` so the exported JSON schema keeps the enum. The REMOVED
    ``claude-interactive`` value is intercepted BEFORE this type check by
    ``_reject_removed_provider`` so a stale workflow gets a message naming
    the removal rather than a bare "Input should be 'claude' or 'codex'"."""

    model: str | None = None
    """Per-phase model override (e.g. ``sonnet``, ``opus``)."""

    sandbox: Literal["read-only", "workspace-write", "full-access"] | None = None
    """How much authority this phase's agent gets.

    ``workspace-write`` is the least privilege a phase can finish with: codex
    may write inside ``/workspace`` (including ``artifacts/output/``) and
    nothing outside it. Prefer it for review and verify phases. Omitted means
    ``full-access``. ``read-only`` is REFUSED here and at execution
    (``require_runnable_sandbox``): it denies the ``artifacts/output/`` write a
    phase reports through. Claude ignores the field."""

    allow_delegation: bool = False
    """When true, stage BOTH agent auths in this phase's workspace so the
    primary agent can shell out one-shot to the other CLI (codex -> ``claude
    -p`` or claude -> ``codex exec``). Headless providers only. Default false
    preserves single-provider isolation. See
    docs/superpowers/plans/2026-07-23-codex-claude-delegation.md."""

    require_delegation: bool = False
    """When true, the phase MUST delegate to the other harness: it completes
    only once a delegate to that harness reported success, however the agent
    itself exited (#894). ``allow_delegation`` alone is a permission and is
    never gated. Requires ``allow_delegation: true``, which stages the auth the
    delegate needs."""

    @model_validator(mode="after")
    def _require_delegation_needs_permission(self) -> AgentYamlDefinition:
        if self.require_delegation and not self.allow_delegation:
            msg = (
                "agent.require_delegation needs agent.allow_delegation: true - a phase "
                "cannot be required to delegate without the other harness's auth staged."
            )
            raise ValueError(msg)
        return self

    @field_validator("provider", mode="before")
    @classmethod
    def _reject_removed_provider(cls, value: object) -> object:
        """Fail a workflow that still declares the removed interactive provider.

        ``claude-interactive`` was the interactive-tmux pane path. It was a
        failed experiment (send race, pane-scrape completion heuristic, empty
        observability timelines) and has been removed. Rejecting here - rather
        than silently remapping to ``claude`` - is deliberate: the workflow was
        authored against an interactive REPL, so quietly running it headless
        would change what the phase does without telling the author.

        ``mode="before"`` so this fires ahead of the ``Literal`` check and the
        author sees the removal, not a generic enum error.
        """
        if value == REMOVED_INTERACTIVE_PROVIDER:
            msg = (
                f"agent.provider={REMOVED_INTERACTIVE_PROVIDER!r} has been removed. "
                "The interactive-tmux workspace path no longer exists; every phase "
                f"now runs headless. Use '{AgentProvider.CLAUDE}' (claude -p) or "
                f"'{AgentProvider.CODEX}' (codex exec) instead."
            )
            raise ValueError(msg)
        return value


class FallbackAgentYamlDefinition(BaseModel):
    """Per-phase ``fallback_agent`` block as parsed from YAML (PC-83).

    The agent the phase is re-run on, once, when its primary provider had no
    capacity after every retry or its quota is spent. Provider and model only:
    the phase's sandbox, tools and budget apply to the fallback unchanged, so
    the provider rules that bind ``agent`` bind this too.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: Literal["claude", "codex", "antigravity"]
    """Required: a fallback that names no provider has nothing to fall back to."""

    model: str | None = None
    """Model for the fallback run; omitted resolves to the provider's default."""

    def to_domain(self) -> FallbackAgent:
        return FallbackAgent(provider=self.provider, model=self.model)


class PhaseYamlDefinition(BaseModel):
    """Phase definition as parsed from YAML.

    Converts YAML snake_case to domain PhaseDefinition.
    """

    model_config = ConfigDict(
        frozen=True,
        # WHY (#961): a misspelled key used to be accepted and dropped, so a phase
        # whose `prompt:` should have been `prompt_template:` installed cleanly,
        # executed, billed, and gave the agent NO instructions -- with every layer
        # reporting success. Four shipped trigger workflows were also declaring
        # `tools:` (not `allowed_tools:`), silently discarding their intended tool
        # allowlist. Rejecting an unknown key is the only signal an author gets.
        extra="forbid",
    )

    # See PHASE_ID_PATTERN for why the grammar is what it is, and why it is
    # written down once.
    id: str = Field(..., alias="id", min_length=1, max_length=100, pattern=PHASE_ID_PATTERN)
    name: str = Field(..., min_length=1, max_length=255)
    order: int = Field(..., ge=1)
    execution_type: PhaseExecutionType = PhaseExecutionType.SEQUENTIAL
    kind: PhaseKind = PhaseKind.AGENT
    """``command`` runs ``commands`` instead of an agent, at 0 tokens (ADR-078)."""
    commands: list[CommandStep] = Field(default_factory=list)
    """A command phase's ordered steps. Refused on an agent phase."""
    description: str | None = None

    # YAML uses different names than domain model
    input_artifacts: list[str] = Field(default_factory=list)
    output_artifacts: list[str] = Field(default_factory=list)

    # Agent configuration
    prompt_template: str | None = None
    prompt_file: str | None = None
    max_tokens: int | None = None
    timeout_seconds: StrictInt | None = None
    """Strict, as a command step's is (ADR-078 D4): ``1.0``, ``"60"`` and ``true``
    are refused rather than coerced. Positivity is the domain rule's."""
    max_cost_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    """Stop the phase once its agent has spent more than this, in USD (#1376).

    `timeout_seconds` bounds time, and a phase fanning out to parallel
    subagents turns a time bound into an unbounded cost. Checked against the
    priced per-turn usage while the phase runs; crossing it fails the phase,
    which stays resumable like a timed-out one. Refused at install unless
    positive and finite, so `0`, a negative or `.inf` cannot read as a limit."""
    allowed_tools: list[str] = Field(default_factory=list)

    clone_repos: bool = True
    """Whether this phase gets the workflow's repos checked out (#1187).

    Provisioning has been phase-blind: every phase paid the same clone plus
    recursive submodule init, because the only opt-out was the WORKFLOW-level
    `requires_repos: false`, which turns cloning off for all of them unless
    repos are passed explicitly at dispatch (#955). A workflow whose implement phase needs a working tree and whose open_pr
    phase does not could not express that, so the phase doing the least work
    paid the same 600s bootstrap - under the shortest budget in the workflow.

    False does NOT mean "no GitHub". The repo is still resolved to its
    installation, still gets a token, still gets a ~/.git-credentials entry
    and a gh hosts.yml, and still substitutes into `{{repo_url}}`. Only the
    checkout is skipped. Keeping the repo list intact is what preserves the
    #1129 token routing: dropping it would fall back to the first
    installation, which in a multi-org deployment is the wrong one."""

    platform_access: PlatformScope = PlatformScope.READ
    """What this phase's workspace may do against the platform API (ADR-072, #1744).

    `read` (the default, and what a phase that says nothing gets) reads
    executions, sessions, artifacts, evals and insights. `eval` adds exactly
    two writes: launching a workflow INTO an eval the request names, and
    scoring a run of an eval. Declared per phase because the token is minted
    per phase and dies with it; a workflow that wants one phase to score runs
    does not hand that power to its other phases."""

    delivers_repo_changes: bool = True
    """Whether a change to the repositories is part of what this phase delivers (#1308).

    Read by the unpushed-work gate, and the ONLY thing that tells an authored
    edit apart from a build tool's side effect. `git status` reports both
    identically - a rewritten `Cargo.lock` and a half-finished feature look the
    same - so the gate cannot derive this, and any rule it invented from
    filenames would be a guess that mis-fires in both directions.

    DEFAULTS TO TRUE BECAUSE THE STRICT ANSWER IS THE SAFE ONE. A phase that
    forgets to declare keeps today's behaviour: everything it holds is treated
    as a deliverable and an unpushed one fails it (#1184). Defaulting the other
    way would silently switch the gate off for every phase anyone ever writes -
    including the implement phase, which is the one the gate exists for.

    FALSE IS A STATEMENT ABOUT THE PHASE, NOT ABOUT THE FILES. It says nothing
    there was ever going to be delivered, so nothing there can be lost; it does
    not exempt any path, and it does not exempt COMMITS. A phase that declares
    False and commits anyway still fails, because committing is an authoring
    act that no build tool performs. Declare it on a bootstrap, premise, review
    or verify phase - one whose deliverable is a report - and leave it alone
    anywhere a branch is the point."""

    requires_verdict: bool = False
    """Whether this phase MUST report a ``review_verdict`` in its TASK_RESULT (PC-116).

    The verdict steers the review rounds: ``certified`` ends them, and
    anything else advances by order. "No verdict" advances by order on
    purpose, which is right for every phase that is not a review - and wrong
    for one that is, because a verify phase that forgot to say what it found
    then reads exactly like one that found something. True turns that silence
    into a failed, resumable phase instead.

    DEFAULTS TO FALSE because the verdict is meaningless outside a review: a
    phase that never judges anything cannot be asked to report a judgement.
    Declare it on every verify and reverify phase."""

    recipe: str | None = Field(default=None, pattern=RECIPE_NAME)
    """The agent recipe this phase runs with, by its name in the operator's recipes (ADR-082).

    The agent of the recipe whose harness is this phase's provider gives the phase its
    instructions, put before the prompt, and its tools: the program ``tool`` in the workspace,
    which the platform answers. A workflow only names the recipe. What a tool runs is the
    operator's, and a deployment without recipes refuses the workflow. It needs exactly one
    repository, checked out."""

    resources: WorkspaceResourceRequest = Field(default_factory=WorkspaceResourceRequest)
    """What this phase's workspace needs beyond the deployment default (okrs-51p.30).

    ``resources: {memory_mb: 12288}`` gives this phase's workspace 12 GB. Per
    phase because a workspace is per phase: a build that needs it does not
    hold it through the review phases after it. Omitted means the deployment
    default (``SYN_WORKSPACE_MEMORY_LIMIT_MB``). A request above the
    deployment ceiling (``SYN_WORKSPACE_MEMORY_MAX_MB``) is refused at
    install and at start, never clamped.

    ``resources: {pids_limit: 2048}`` raises the workspace's process and
    thread limit the same way: default ``SYN_WORKSPACE_PIDS_LIMIT``, ceiling
    ``SYN_WORKSPACE_PIDS_MAX``, refused above it."""

    # Claude Code command extensions (ISS-211)
    argument_hint: str | None = None
    model: str | None = None

    # Per-phase agent provider selection.
    # ``agent.model`` is a fallback for the top-level ``model`` field.
    agent: AgentYamlDefinition | None = None
    # Re-run once on this agent when the primary's upstream cannot serve the
    # phase - capacity after retries, or a spent quota (PC-83).
    fallback_agent: FallbackAgentYamlDefinition | None = None

    # Phase-scope claude plugin refs (issue #726). Workflow-scope refs live on
    # WorkflowDefinition. PR1 carries them through; PR2 resolves them.
    claude_plugins: list[ClaudePluginRef] = Field(default_factory=list)
    # Phase-scope skill refs (issue #772). Additive alongside claude_plugins.
    # Workflow-scope refs live on WorkflowDefinition; phase scope wins on
    # identity collision when the two lists are merged at resolution time.
    skills: list[SkillRef] = Field(default_factory=list)

    @field_validator("allowed_tools", mode="before")
    @classmethod
    def _validate_tool_names(cls, value: object) -> object:
        """Resolve authored tool names against the closed vocabulary (#964).

        Rejecting here rather than only at execution: while the declaration was
        inert a typo cost nothing, but it now restricts availability, so
        `bash` instead of `Bash` becomes an agent that cannot run a command -
        discovered at runtime, on an unattended CI trigger.

        The RULE lives in `require_supported_tools`, not here. Execution has to
        apply the same one to stored templates that never saw this validator,
        and two copies of a vocabulary check are two things to drift apart.
        """
        if value is None:
            return []
        raw = value.split(",") if isinstance(value, str) else value
        if not isinstance(raw, list):
            return value
        return [str(t) for t in require_supported_tools(raw)]

    @field_validator("max_tokens", mode="before")
    @classmethod
    def _reject_max_tokens(cls, value: object) -> object:
        """`max_tokens` caps nothing, on any harness (#964).

        It is declared, carried into AgentConfiguration, and rendered by the
        workflow-detail projection - so it reads as configuration that works -
        and reaches no command builder. It cannot: neither CLI has a token-cap
        flag. Verified against claude 2.1.251, whose nearest control is
        `--max-budget-usd` (dollars, not tokens), and codex 0.147.0, which has
        neither.

        Failing loudly rather than accepting-and-dropping is the whole point
        of the issue this closes. An author bounding an expensive fan-out
        should learn that this is not the lever, at authoring time.
        """
        if value is None:
            return None
        msg = (
            "max_tokens is not supported: no agent CLI exposes a token cap, so this "
            "value has never bounded anything. Remove it. To bound a phase use "
            "timeout_seconds, or scope the work with allowed_tools."
        )
        raise ValueError(msg)

    @field_validator("execution_type", mode="before")
    @classmethod
    def _reject_unimplemented_execution_types(cls, value: object) -> object:
        """Only `sequential` is implemented; the rest are refused (#1039).

        NOTHING in this repository branches on this field. A search for
        `PhaseExecutionType.PARALLEL` or `.HUMAN_IN_LOOP` outside the enum
        definition returns no processor, no dispatcher and no handler. Every
        phase runs sequentially regardless of what is written here.

        Both non-default members are refused in the same change, deliberately.
        `parallel` is the one the issue names, but `human_in_loop` is the more
        dangerous half: an author who writes it believes a human approves the
        phase before it runs, and no human does. Refusing one and leaving the
        other would certify an open half of the class as closed.

        Refusing rather than implementing: wiring `parallel` to a processor
        that does not exist converts a silent lie into a crash. Refusal is
        honest, cheap, and reversible the day a parallel processor lands.

        This is the EARLY half of the check. The rule itself lives in
        `require_supported_execution_type` because a stored template bypasses
        this validator entirely, so execution re-checks it.
        """
        if value is None:
            return value
        require_supported_execution_type(str(getattr(value, "value", value)))
        return value

    @model_validator(mode="before")
    @classmethod
    def _reject_retired_fields(cls, data: object) -> object:
        """Refuse a retired key by name, before `extra="forbid"` runs (#1502).

        By name so the author is told which key, since when and why, in the
        style of `_reject_removed_provider`, rather than the generic "Extra
        inputs are not permitted". Only the keys in `RETIRED_PHASE_FIELDS` get
        this message; any other unknown key is still refused by
        `extra="forbid"` (#961).

        Stored events are NOT checked here: `REMOVED_EXECUTABLE_PHASE_KEYS`
        keeps replay of pre-retirement history working forever.
        """
        return reject_retired_fields(data)

    @model_validator(mode="before")
    @classmethod
    def _command_phase_delivers_nothing_by_default(cls, data: object) -> object:
        """An undeclared ``delivers_repo_changes`` is False on a command phase (ADR-078 D2).

        A command phase gates a revision; nothing it does is a deliverable, so
        the agent default (True, the strict answer) would arm the unpushed-work
        gate against a build tool's side effects. Declaring True is refused by
        ``require_consistent_phase_kind``.
        """
        if (
            isinstance(data, dict)
            and data.get("kind") == PhaseKind.COMMAND
            and "delivers_repo_changes" not in data
        ):
            return {**data, "delivers_repo_changes": False}
        return data

    @field_validator("skills", mode="before")
    @classmethod
    def _expand_skills(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        expanded: list[SkillRef] = []
        for entry in value:
            expanded.extend(expand_skill_entry(entry))
        return expanded

    @model_validator(mode="after")
    def validate_sandbox_is_runnable(self) -> PhaseYamlDefinition:
        """Refuse a sandbox level a phase cannot finish under, at authoring (#1434).

        The level is well-formed and the host cannot honour it, so without
        this it installed cleanly and killed the phase mid-run, after earlier
        phases were paid for.
        """
        require_runnable_sandbox(self.agent.sandbox if self.agent else None, phase_id=self.id)
        return self

    @model_validator(mode="after")
    def validate_recipe_is_servable(self) -> PhaseYamlDefinition:
        """Refuse a recipe beside something its tools cannot work with (ADR-082)."""
        if self.recipe is not None and (self.prompt_file is None or self.prompt_template):
            require_servable_recipe(self.to_domain())
        return self

    @model_validator(mode="after")
    def validate_cost_limit_is_enforceable(self) -> PhaseYamlDefinition:
        """Refuse ``max_cost_usd`` on a provider that cannot be stopped by it (#1376)."""
        for provider in self._declared_providers():
            require_enforceable_cost_limit(provider, self.max_cost_usd, phase_id=self.id)
        return self

    @model_validator(mode="after")
    def validate_antigravity_is_not_mixed(self) -> PhaseYamlDefinition:
        """Refuse a phase whose two agents would show antigravity another's credential."""
        own, *fallback = self._declared_providers()
        require_unmixed_antigravity(own, fallback[0] if fallback else None, phase_id=self.id)
        return self

    @model_validator(mode="after")
    def validate_delegation_is_supported_by_provider(self) -> PhaseYamlDefinition:
        """Refuse delegation where the provider has nobody to delegate to.

        Asked of the fallback too: it runs with the phase's own delegation.
        """
        if self.agent is not None and self.agent.allow_delegation:
            for provider in self._declared_providers():
                require_delegation_support(provider, phase_id=self.id)
        return self

    @model_validator(mode="after")
    def validate_model_is_named_where_there_is_no_default(self) -> PhaseYamlDefinition:
        """Refuse a phase that would have no model to run with.

        An unresolved ``prompt_file`` can still bring the model in its frontmatter.
        """
        resolved = self.prompt_file is None or self.prompt_template is not None
        if self.agent is not None and resolved:
            model = self.model or self.agent.model
            require_phase_model(self.agent.provider, model, phase_id=self.id)
        if self.fallback_agent is not None:
            fallback = self.fallback_agent
            require_phase_model(fallback.provider, fallback.model, phase_id=self.id)
        return self

    def _declared_providers(self) -> tuple[str | None, ...]:
        """Every provider this phase may run on: its own, and its fallback's (PC-83).

        The phase's tools and budget bind whichever agent ends up running it,
        so a rule about what a provider cannot honour is asked of both.
        """
        primary = self.agent.provider if self.agent else None
        if self.fallback_agent is None:
            return (primary,)
        return (primary, self.fallback_agent.provider)

    @model_validator(mode="after")
    def validate_tool_policy_is_supported_by_provider(self) -> PhaseYamlDefinition:
        """Refuse a tool list on a provider that cannot apply one (#1009).

        `UnsupportedToolPolicyError` already existed and was already correct,
        but it was raised from the command builder behind
        `if phase.agent_config.allowed_tools:` - the tuple that was always
        empty, so it was unreachable. Wiring `allowed_tools` makes it
        reachable, but dispatch is the wrong place for it: by then the
        workspace is provisioned and the author is paying for it.

        The answer cannot change between authoring and dispatch. Codex
        enforces WHERE a process may write, at the kernel level, and has no
        concept of which tools exist (ADR-069 section 3). So the refusal moves
        to creation, beside the tool-vocabulary check.
        """
        if not self.allowed_tools:
            return self
        unable = [p for p in self._declared_providers() if p in PROVIDERS_WITHOUT_TOOL_LIST]
        if not unable:
            return self
        declared = ", ".join(str(t) for t in self.allowed_tools)
        msg = (
            f"Phase '{self.id}': provider '{unable[0]}' cannot honour allowed_tools "
            f"({declared}). Its CLI takes no tool list, so one would be accepted "
            "and never applied. "
            "Remove allowed_tools, or run this phase and any fallback_agent on 'claude'."
        )
        raise ValueError(msg)

    @model_validator(mode="after")
    def validate_prompt_source(self) -> PhaseYamlDefinition:
        """Ensure at most one of prompt_template or prompt_file is set.

        That an agent phase has at least one is a kind rule, so it lives in
        ``require_consistent_phase_kind`` (#963), reached via ``validate_phase_kind``.
        """
        if self.prompt_template is not None and self.prompt_file is not None:
            msg = f"Phase '{self.id}': specify either 'prompt_template' or 'prompt_file', not both"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_phase_kind(self) -> PhaseYamlDefinition:
        """Refuse a field this phase's kind does not apply, naming it (ADR-078 D2).

        The rule is ``require_consistent_phase_kind``, which execution applies
        again to stored templates. ``prompt_file`` is checked here because it
        never reaches the domain: the loader resolves it into the template.

        Every phase is judged, agent phases included, so one without a prompt
        is refused here (#963). The exception is a ``prompt_file`` that
        ``from_yaml`` left unresolved: it is a prompt the domain cannot see
        yet, and ``to_domain`` refuses it on its own terms when it is used.
        """
        if self.kind is PhaseKind.COMMAND and self.prompt_file is not None:
            raise InconsistentPhaseKindError(
                self.id, self.kind, "prompt_file applies only to an agent phase"
            )
        if self.prompt_file is None or self.commands:
            require_consistent_phase_kind(self.to_domain())
        return self

    def _fallback_agent_domain(self) -> FallbackAgent | None:
        """The declared fallback_agent as a domain value, or None when absent."""
        return self.fallback_agent.to_domain() if self.fallback_agent else None

    def to_domain(self) -> PhaseDefinition:
        """Convert to domain PhaseDefinition.

        Raises:
            ValueError: If prompt_file was set but not resolved via from_file().
        """
        if self.prompt_file is not None and self.prompt_template is None:
            msg = (
                f"Phase '{self.id}': prompt_file '{self.prompt_file}' was not resolved. "
                "Use WorkflowDefinition.from_file() instead of from_yaml() "
                "for workflows with prompt_file references."
            )
            raise ValueError(msg)

        # Per-phase agent block. When absent, leave provider as None so the
        # domain default ("claude") applies. Top-level model wins;
        # agent.model is the fallback.
        provider = self.agent.provider if self.agent else None
        agent_model = self.agent.model if self.agent else None
        allow_delegation = self.agent.allow_delegation if self.agent else False
        require_delegation = self.agent.require_delegation if self.agent else False
        sandbox = (self.agent.sandbox if self.agent else None) or DEFAULT_PHASE_SANDBOX
        model = self.model or agent_model

        return PhaseDefinition(
            phase_id=self.id,
            name=self.name,
            order=self.order,
            execution_type=self.execution_type,
            kind=self.kind,
            commands=tuple(self.commands),
            description=self.description,
            input_artifact_types=self.input_artifacts,
            output_artifact_types=self.output_artifacts,
            prompt_template=self.prompt_template,
            max_tokens=self.max_tokens,
            timeout_seconds=self.timeout_seconds,
            max_cost_usd=self.max_cost_usd,
            allowed_tools=self.allowed_tools,
            clone_repos=self.clone_repos,
            delivers_repo_changes=self.delivers_repo_changes,
            platform_access=self.platform_access,
            requires_verdict=self.requires_verdict,
            recipe=self.recipe,
            resources=self.resources,
            argument_hint=self.argument_hint,
            model=model,
            provider=provider,
            allow_delegation=allow_delegation,
            require_delegation=require_delegation,
            fallback_agent=self._fallback_agent_domain(),
            sandbox=sandbox,
            claude_plugins=tuple(self.claude_plugins),
            skills=tuple(self.skills),
        )


class PhaseFrontmatterSchema(BaseModel):
    """Schema for the YAML frontmatter in phase .md prompt files.

    This models only the optional metadata fields that appear in phase markdown
    frontmatter — NOT the full phase definition (which includes required fields
    like id/name/order that come from workflow.yaml, not frontmatter).

    Source of truth for schemas/plugin/phase-frontmatter.schema.json.
    See ADR-053 for the schema generation strategy.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str | None = Field(
        default=None,
        description="Model to use for this phase (e.g., 'opus', 'sonnet'; 'gpt-sol' on codex).",
    )
    allowed_tools: str | list[str] = Field(
        default_factory=list,
        description="Tools AVAILABLE during this phase, restricting what the agent "
        "can reach for. Accepts a YAML list or a comma-separated string "
        "(e.g., 'Bash, Read'). Names are Claude built-ins and are validated; "
        "case is forgiven. Omit to leave the phase unrestricted. Not supported "
        "on the codex provider, which has no tool-name concept.",
        alias="allowed-tools",
    )
    max_tokens: int | None = Field(
        default=None,
        description="UNSUPPORTED - declaring it is an error. No harness CLI has a "
        "token-cap flag, so this never bounded anything. Use timeout_seconds.",
        alias="max-tokens",
    )
    timeout_seconds: int | None = Field(
        default=None, description="Phase timeout in seconds.", alias="timeout-seconds"
    )
    execution_type: PhaseExecutionType | None = Field(
        default=None,
        description="Phase execution type ('sequential', 'parallel', or 'human_in_loop').",
        alias="execution-type",
    )
    description: str | None = Field(default=None, description="What this phase does.")
    argument_hint: str | None = Field(
        default=None, description="Hint for Claude Code command argument.", alias="argument-hint"
    )


class WorkflowDefinition(BaseModel):
    """Complete workflow definition as parsed from YAML.

    This is the root model for workflow YAML files.
    """

    model_config = ConfigDict(
        frozen=True,
        # Same reasoning as PhaseYamlDefinition (#961): silently dropping an
        # unknown workflow-level key hides an authoring mistake behind a green run.
        extra="forbid",
    )

    # Identity
    id: str = Field(..., min_length=1, max_length=100)
    name: str = Field(..., min_length=1, max_length=255)
    description: str | None = None

    # Classification
    # An enum like classification, so an unknown type fails validation here
    # instead of being stored as CUSTOM by whoever builds the command (#2290).
    type: WorkflowType = WorkflowType.CUSTOM
    classification: WorkflowClassification = WorkflowClassification.STANDARD

    # Repository context
    repository: RepositoryConfig | None = None

    # Multi-repo templates. `CreateWorkflowTemplateCommand.repos` and the
    # aggregate have carried this since ADR-058, and the docs advertise it
    # (guide/core-concepts, workspaces/hydration), but the YAML model never
    # gained the field -- so a documented `repos:` block was silently dropped.
    # With extra="forbid" that silence becomes a hard error, so the field is
    # added here rather than deleting the documented capability.
    repos: list[str] = Field(default_factory=list)

    # Execution gate (ADR-058 #666): None = True (opt-out, v0.25.2 update);
    # resolved by infer_requires_repos in yaml_to_command.py
    requires_repos: bool | None = None

    # Project association
    project_name: str | None = None

    # Input declarations (ISS-211)
    inputs: list[InputYamlDefinition] = Field(default_factory=list)

    # Phases
    phases: list[PhaseYamlDefinition] = Field(..., min_length=1)

    # Workflow-scope claude plugin refs (issue #726). The Phase 5 resolution
    # service walks both this list and per-phase refs to populate the lock.
    claude_plugins: list[ClaudePluginRef] = Field(default_factory=list)
    # Workflow-scope skill refs (issue #772). Additive alongside
    # claude_plugins. The resolution service walks both this list and
    # per-phase refs to populate the lock, with phase scope winning on
    # identity collision.
    skills: list[SkillRef] = Field(default_factory=list)

    # Ordinary labels (#967), copied onto every execution launched from this
    # workflow. Validated by the shared TagSet so YAML, API and CLI agree.
    tags: TagSet = Field(default_factory=TagSet)

    # The eval a run of this workflow joins when its launch names none (evals
    # plan, #967). Resolved at dispatch, so changing it never reclassifies a
    # run that already started. Checked against the event store, not here.
    default_eval_id: EvalId | None = None

    @field_validator("skills", mode="before")
    @classmethod
    def _expand_skills(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        expanded: list[SkillRef] = []
        for entry in value:
            expanded.extend(expand_skill_entry(entry))
        return expanded

    @field_validator("inputs")
    @classmethod
    def reject_reserved_input_names(
        cls, inputs: list[InputYamlDefinition]
    ) -> list[InputYamlDefinition]:
        """A workflow must not declare an input the execute API will refuse.

        Caught here rather than at run time because the dashboard renders
        declared inputs: a reserved name becomes a field a user can fill and
        can never submit. Failing at definition time also covers workflows
        installed from the marketplace, which nobody reviews by hand.
        """
        offending = sorted({i.name for i in inputs} & RESERVED_INPUT_NAMES)
        if offending:
            homes = "; ".join(f"{n!r} goes in {RESERVED_INPUT_HOMES[n]}" for n in offending)
            msg = (
                f"input name(s) are reserved: {homes}, never as an input. A "
                "workflow declaring one renders a form field the API always "
                "rejects."
            )
            raise ValueError(msg)
        return inputs

    @field_validator("phases")
    @classmethod
    def validate_phase_order(cls, phases: list[PhaseYamlDefinition]) -> list[PhaseYamlDefinition]:
        """Ensure phases have unique IDs and sequential order."""
        phase_ids = [p.id for p in phases]
        if len(phase_ids) != len(set(phase_ids)):
            msg = "Phase IDs must be unique within a workflow"
            raise ValueError(msg)

        orders = [p.order for p in phases]
        if len(orders) != len(set(orders)):
            msg = "Phase orders must be unique within a workflow"
            raise ValueError(msg)

        return phases

    @model_validator(mode="after")
    def validate_input_artifacts_resolve(self) -> WorkflowDefinition:
        """Every declared input artifact must have a producer (#1039, ADR-069 D5).

        WHY THIS IS A CHECK AND NOT A FILTER. The obvious reading of #1039 is
        that `input_artifacts` should narrow what a phase receives. It cannot,
        because the declaration and the injection are keyed on different
        vocabularies:

          - injection is keyed on PHASE IDs. `_wiring_agent_command.py` substitutes
            `{{<phase-id>}}` and builds the context appendix per phase id.
          - declaration is keyed on ARTIFACT TYPES (`input_artifacts` ->
            `input_artifact_types`).

        Measured over all 22 authored multi-phase workflows before this was
        written: 0 declared inputs equal a phase id, and the intersection of
        the two vocabularies across the whole corpus is the empty set. So
        filtering phase outputs by this field would match nothing and every
        phase would receive nothing. That is not a compatibility risk to be
        sized, it is guaranteed breakage.

        What authors actually wrote is coherent - 31 of 33 declarations name a
        prior phase's output type - so the field keeps its meaning as a
        type-level dependency graph and becomes an assertion the platform
        checks. Runtime injection is deliberately untouched.

        THE SOURCE SET IS PRIOR OUTPUTS UNION WORKFLOW INPUTS. Prior outputs
        alone would make a first phase's dependency unexpressible, since it has
        no prior phases and no other spelling available. Authors would then
        delete the field rather than fix it, losing the graph. Including
        workflow inputs turns the one real orphan in the shipped corpus
        (`feature_request` in examples/implementation.yaml, whose workflow
        input is named `task`) into a rename rather than a deletion.

        THIS IS A HARD REJECT, NOT A WARNING, and that is a decision rather
        than an oversight. It is retroactive: reinstalling an already-installed
        workflow carrying an orphan will now fail. That is the point. A
        permissive default nobody sees is indistinguishable from no rule, which
        is precisely how these four fields went inert.
        """
        available: set[str] = {decl.name for decl in self.inputs}
        for phase in sorted(self.phases, key=lambda p: p.order):
            unresolved = [t for t in phase.input_artifacts if t not in available]
            if unresolved:
                producers = ", ".join(sorted(available)) or "nothing"
                msg = (
                    f"Phase '{phase.id}' declares input_artifacts "
                    f"{unresolved} that no earlier phase produces and no "
                    f"workflow input provides. Available at this point: "
                    f"{producers}. Declare the type in an earlier phase's "
                    "output_artifacts, add a matching workflow input, or "
                    "remove it."
                )
                raise ValueError(msg)
            available.update(phase.output_artifacts)
        return self

    @classmethod
    def from_yaml(cls, content: str) -> WorkflowDefinition:
        """Parse workflow definition from YAML string.

        Note: prompt_file references are NOT resolved here (no base_dir).
        Use from_file() for workflows that reference external .md files.
        """
        data = yaml.safe_load(content)
        return cls.model_validate(data)

    @classmethod
    def from_file(
        cls,
        path: Path,
        *,
        base_dir: Path | None = None,
        phase_library_dir: Path | None = None,
    ) -> WorkflowDefinition:
        """Load workflow definition from a YAML file.

        Resolves prompt_file references relative to base_dir (defaults to
        the YAML file's parent directory).  ``shared://`` references are
        resolved against *phase_library_dir* when provided.

        Args:
            path: Path to the YAML workflow file.
            base_dir: Base directory for resolving prompt_file paths.
                Defaults to path.parent.
            phase_library_dir: Directory containing shared ``.md`` files
                for ``shared://`` references.
        """
        resolved_base = base_dir or path.parent
        content = path.read_text(encoding="utf-8")
        data = yaml.safe_load(content)
        if not isinstance(data, dict):
            msg = "Workflow YAML must be a mapping at the root level"
            raise ValueError(msg)
        cls._resolve_prompt_files(data, resolved_base, phase_library_dir=phase_library_dir)
        return cls.model_validate(data)

    @classmethod
    def _resolve_prompt_files(
        cls,
        data: dict[str, Any],
        base_dir: Path,
        *,
        phase_library_dir: Path | None = None,
    ) -> None:
        """Resolve prompt_file references in-place on the raw YAML dict.

        Args:
            data: Raw parsed YAML dict (mutated in place).
            base_dir: Base directory for resolving relative paths.
            phase_library_dir: Directory for ``shared://`` references.
        """
        phases = data.get("phases")
        if not phases or not isinstance(phases, list):
            return

        for phase in phases:
            if isinstance(phase, dict) and "prompt_file" in phase:
                _resolve_phase_prompt_file(phase, base_dir, phase_library_dir=phase_library_dir)

    def get_domain_phases(self) -> list[PhaseDefinition]:
        """Convert all phases to domain PhaseDefinition objects."""
        return [p.to_domain() for p in self.phases]

    def get_domain_input_declarations(self) -> list[InputDeclaration]:
        """Convert all input declarations to domain InputDeclaration objects."""
        return [i.to_domain() for i in self.inputs]


def load_workflow_definitions(directory: Path) -> list[WorkflowDefinition]:
    """Load all workflow definitions from a directory.

    Args:
        directory: Path to directory containing YAML files.

    Returns:
        List of parsed WorkflowDefinition objects.

    Raises:
        FileNotFoundError: If directory doesn't exist.
        ValueError: If any YAML file is invalid.
    """
    if not directory.exists():
        msg = f"Workflow directory does not exist: {directory}"
        raise FileNotFoundError(msg)

    definitions: list[WorkflowDefinition] = []
    yaml_files = list(directory.glob("*.yaml")) + list(directory.glob("*.yml"))

    for yaml_file in yaml_files:
        definition = WorkflowDefinition.from_file(yaml_file)
        definitions.append(definition)

    return definitions


def validate_workflow_yaml(
    content: str,
    *,
    base_dir: Path | None = None,
    phase_library_dir: Path | None = None,
) -> tuple[bool, str | None]:
    """Validate workflow YAML content.

    Args:
        content: YAML content to validate.
        base_dir: If provided, resolve prompt_file references relative
            to this directory. Otherwise, only schema validation is performed.
        phase_library_dir: Directory for ``shared://`` references.

    Returns:
        Tuple of (is_valid, error_message).
    """
    try:
        if base_dir is not None:
            data = yaml.safe_load(content)
            if not isinstance(data, dict):
                msg = "Workflow YAML must be a mapping at the root level"
                raise ValueError(msg)
            WorkflowDefinition._resolve_prompt_files(
                data, base_dir, phase_library_dir=phase_library_dir
            )
            WorkflowDefinition.model_validate(data)
        else:
            WorkflowDefinition.from_yaml(content)
        return (True, None)
    except Exception as e:
        return (False, str(e))
