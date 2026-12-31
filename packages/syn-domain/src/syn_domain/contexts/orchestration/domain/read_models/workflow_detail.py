"""Read model for workflow TEMPLATE detail views.

NOTE: This is for workflow TEMPLATES (definitions), not executions.
Templates don't have status, started_at, completed_at, etc.
For execution details, see WorkflowExecutionDetail.
"""

from dataclasses import dataclass, field
from datetime import datetime

from syn_domain.contexts.orchestration._shared.command_phase import (
    CommandStep,
    PhaseKind,
    stored_command_steps,
    stored_phase_kind,
)
from syn_domain.contexts.orchestration._shared.workspace_resources import (
    WorkspaceResourceRequest,
    stored_resource_request,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.value_objects import (
    FallbackAgent,
    stored_fallback_agent,
    stored_platform_access,
)
from syn_domain.contexts.orchestration.domain.constants import (
    PhaseDefaults,
    PhaseFields,
    WorkflowFields,
)
from syn_shared.agents import DEFAULT_PHASE_SANDBOX
from syn_shared.platform_access import PlatformScope


def _text(value: object) -> str | None:
    """A stored ref part: a non-empty string, or None."""
    return value if isinstance(value, str) and value else None


@dataclass(frozen=True)
class PhaseRefDetail:
    """A plugin or skill reference as a reader sees it.

    Every field optional, because a projected row may hold the shorthand
    string form (source only) or the verbose mapping. Keeping the parts
    separate is the point: joining them is not reversible.
    """

    source_url: str | None = None
    name: str | None = None
    version: str | None = None
    name_overridden: bool = False

    raw: str | None = None
    """The shorthand spelling, when the row held a bare string.

    Kept verbatim instead of guessed apart, because splitting it correctly
    requires knowing plugin-vs-skill context this view does not have."""

    @classmethod
    def from_stored(cls, ref: object) -> "PhaseRefDetail | None":
        """Read one stored ref, or None when it names nothing.

        Returning an EMPTY ref for an entry we cannot read is the wrong
        answer twice over: over HTTP it serializes as
        `{"source_url": null, "name": null, ...}`, which reads as a
        declared-but-blank reference rather than as bad data, and it erases
        the abnormality instead of surfacing it. A `None` entry used to be
        filtered; turning it into an apparently-valid empty object was worse
        than the omission this PR set out to fix.

        The shorthand string is kept whole in `raw` rather than being split
        into `source_url`, because parsing `owner/repo/skill@v1` needs to
        know whether it is a plugin or a skill -- and calling it a source URL
        when it is not is exactly the mislabelling that made `_render_ref`
        dangerous.
        """
        if isinstance(ref, str):
            return cls(raw=ref)
        if not isinstance(ref, dict):
            return None
        source = _text(ref.get("source_url")) or _text(ref.get("source"))
        # SkillRef spells it `skill_name`; ClaudePluginRef spells it `name`.
        name = _text(ref.get("skill_name")) or _text(ref.get("name"))
        # `to_dict` writes a shorthand ref as a mapping holding only `raw`, so
        # a row this class wrote must read back as the same ref, not as nothing.
        raw = _text(ref.get("raw"))
        if source is None and name is None and raw is None:
            return None
        return cls(
            source_url=source,
            name=name,
            version=_text(ref.get("version")),
            name_overridden=ref.get("name_overridden") is True,
            raw=raw,
        )

    def to_dict(self) -> dict[str, str | bool | None]:
        """Concretely typed: every field of a ref is a string or a bool, and
        `object` here would count against the untyped-dict ratchet while
        telling a reader less."""
        return {
            "source_url": self.source_url,
            "name": self.name,
            "version": self.version,
            "name_overridden": self.name_overridden,
            "raw": self.raw,
        }


def _stored_refs(refs: object) -> tuple[PhaseRefDetail, ...]:
    """Every readable ref in a stored list; unreadable entries dropped.

    Also tolerates the whole value being absent or None, which a row written
    before these fields existed genuinely is.
    """
    if not isinstance(refs, list):
        return ()
    read = (PhaseRefDetail.from_stored(ref) for ref in refs)
    return tuple(ref for ref in read if ref is not None)


@dataclass(frozen=True)
class PhaseDefinitionDetail:
    """Read model for phase DEFINITION within a workflow template.

    This represents the phase as defined in the template,
    NOT the execution state of a phase.
    """

    id: str
    """Phase identifier."""

    name: str
    """Display name of the phase."""

    description: str | None = None
    """Optional description of what this phase does."""

    agent_type: str = PhaseDefaults.AGENT_TYPE
    """Type of agent to use for this phase."""

    order: int = PhaseDefaults.ORDER
    """Order in which this phase executes."""

    prompt_template: str | None = None
    """The prompt template for this phase (required for agent execution)."""

    timeout_seconds: int = PhaseDefaults.TIMEOUT_SECONDS
    """Timeout for phase execution in seconds."""

    max_cost_usd: float | None = None
    """The most this phase may spend, in USD, before it is stopped (#1376)."""

    allowed_tools: tuple[str, ...] = ()
    """Tools allowed during this phase execution."""

    argument_hint: str | None = None
    """Hint for what $ARGUMENTS expects (e.g., '[task-description]')."""

    model: str | None = None
    """Per-phase model override (e.g., 'sonnet', 'opus')."""

    provider: str | None = None
    """Per-phase agent provider ('claude', 'codex' or 'antigravity')."""

    allow_delegation: bool = False
    """Whether the phase may delegate one-shot to the other CLI (#1013).

    Security-relevant: it stages BOTH agent auths in the workspace, so a
    reader has to be able to see it. It was stored and unreadable."""

    require_delegation: bool = False
    """Whether the phase completes only once its delegate succeeded (#894).
    Distinct from ``allow_delegation``, the permission."""

    fallback_agent: FallbackAgent | None = None
    """The agent the phase is re-run on when its provider cannot serve it (PC-83)."""

    clone_repos: bool = True
    """Whether the workflow's repos are checked out for this phase (#1187)."""

    delivers_repo_changes: bool = True
    """Whether repository changes are part of this phase's deliverable (#1308)."""

    platform_access: PlatformScope = PlatformScope.READ
    """The scope of this phase's platform token (ADR-072, #1744). Security-relevant,
    so readable: ``eval`` lets the phase start executions."""
    requires_verdict: bool = False
    """Whether this phase fails when it reports no ``review_verdict`` (PC-116)."""

    recipe: str | None = None
    """The agent recipe this phase runs with (ADR-082). Readable because it gives the agent tools."""

    kind: PhaseKind = PhaseKind.AGENT
    """What runs this phase (ADR-078). ``command`` runs ``commands``, no agent."""

    commands: tuple[CommandStep, ...] = ()
    """A command phase's ordered steps; empty on an agent phase."""

    resources: WorkspaceResourceRequest = field(default_factory=WorkspaceResourceRequest)
    """What this phase's workspace asks for: ``memory_mb``, ``pids_limit`` (okrs-51p.30).
    Readable because it decides how much of the host one run of it holds."""

    sandbox: str = DEFAULT_PHASE_SANDBOX
    """The agent sandbox level this phase declares (``agent.sandbox``).

    Defaults to ``DEFAULT_PHASE_SANDBOX`` (full-access), NOT workspace-write.
    Guessing workspace-write here would have reported a phase as more
    restricted than it runs, which is the worst direction for a security
    field to be wrong in."""

    claude_plugins: tuple[PhaseRefDetail, ...] = ()
    """Plugin refs the phase declares, carried STRUCTURALLY.

    Not flattened to a canonical string. The first attempt rendered
    `source/name@version`, which corrupts a valid ref: source
    `https://github.com/foo/bar` with name `bar` rendered as
    `.../bar/bar@v1` and reparsed to a DIFFERENT repository. It also
    collided distinct refs that differ only in `name_overridden`. A
    rendering that can confidently return the wrong identity is worse than
    the omission it replaced."""

    skills: tuple[PhaseRefDetail, ...] = ()
    """Skill refs the phase declares, carried structurally. See above."""

    execution_type: str = "sequential"
    """How this phase executes: sequential, parallel, or human_in_loop."""

    max_tokens: int | None = None
    """Maximum tokens for this phase's agent execution."""

    input_artifact_types: tuple[str, ...] = ()
    """Expected input artifact types for this phase."""

    output_artifact_types: tuple[str, ...] = ()
    """Expected output artifact types from this phase."""


@dataclass(frozen=True)
class InputDeclarationDetail:
    """Read model for an input declaration within a workflow template."""

    name: str
    description: str | None = None
    required: bool = True
    default: str | None = None


@dataclass(frozen=True)
class WorkflowDetail:
    """Read model for workflow TEMPLATE detail view.

    This represents a workflow definition/template.
    Templates are reusable definitions that can be executed multiple times.
    Each execution creates a WorkflowExecution with its own status and metrics.
    """

    id: str
    """Unique identifier for the workflow template."""

    name: str
    """Display name of the workflow."""

    workflow_type: str
    """Type of workflow (e.g., 'research', 'implementation')."""

    classification: str
    """Classification category of the workflow."""

    description: str | None
    """Optional description of the workflow."""

    phases: list[PhaseDefinitionDetail] = field(default_factory=list)
    """List of phase definitions in the workflow."""

    input_declarations: list[InputDeclarationDetail] = field(default_factory=list)
    """Declared inputs for this workflow (ISS-211)."""

    created_at: datetime | None = None
    """When the workflow template was created."""

    runs_count: int = 0
    """Number of times this workflow has been executed."""

    repository_url: str | None = None
    """Template-level repository URL (single-repo workflows)."""

    repos: tuple[str, ...] = field(default_factory=tuple)
    """Default GitHub URLs for multi-repo workspace hydration (ADR-058)."""

    requires_repos: bool = True
    """Whether this workflow requires repository access at execution time (ADR-058 #666)."""

    tags: tuple[str, ...] = ()
    """The template's tags, normalised and sorted (#967). Exported as ``tags:``."""

    default_eval_id: str | None = None
    """The eval a launch naming none joins (#967). Exported as ``default_eval_id:``."""

    package_name: str | None = None
    """Package that installed this definition (#1588); None if not installed
    from a package, or recorded before provenance existed."""

    @classmethod
    def from_dict(cls, data: dict) -> "WorkflowDetail":
        """Create from dictionary data."""
        phases_data = data.get(WorkflowFields.PHASES, [])
        phases = [
            PhaseDefinitionDetail(
                id=p.get(PhaseFields.ID, p.get(PhaseFields.PHASE_ID, "")),
                name=p.get(PhaseFields.NAME, ""),
                description=p.get(PhaseFields.DESCRIPTION),
                agent_type=p.get(PhaseFields.AGENT_TYPE, PhaseDefaults.AGENT_TYPE),
                order=p.get(PhaseFields.ORDER, i),
                prompt_template=p.get(PhaseFields.PROMPT_TEMPLATE),
                timeout_seconds=p.get(PhaseFields.TIMEOUT_SECONDS, PhaseDefaults.TIMEOUT_SECONDS),
                max_cost_usd=p.get("max_cost_usd"),
                allowed_tools=tuple(p.get(PhaseFields.ALLOWED_TOOLS, [])),
                argument_hint=p.get("argument_hint"),
                model=p.get("model"),
                provider=p.get("provider"),
                # THE seam. `to_dict` wrote these and `from_dict` dropped
                # them, so the value reached the store and was discarded on
                # the way back out. Every reader -- the API, the export, the
                # CLI -- goes through here, so the previous version fixed
                # exactly half the path while five tests passed.
                allow_delegation=bool(p.get("allow_delegation", False)),
                require_delegation=bool(p.get("require_delegation", False)),
                # PC-83, and the same seam: written below, so read here.
                fallback_agent=stored_fallback_agent(p.get("fallback_agent")),
                # #1429. Read at BOTH construction sites on purpose: the
                # comment above this one records that fixing only one left
                # half the path broken while the tests passed.
                clone_repos=bool(p.get("clone_repos", True)),
                delivers_repo_changes=bool(p.get("delivers_repo_changes", True)),
                platform_access=stored_platform_access(p.get("platform_access")),
                requires_verdict=bool(p.get("requires_verdict", False)),
                recipe=p.get("recipe"),
                kind=stored_phase_kind(p.get("kind")),
                commands=stored_command_steps(p.get("commands")),
                resources=stored_resource_request(p.get("resources")),
                sandbox=str(p.get("sandbox", DEFAULT_PHASE_SANDBOX)),
                claude_plugins=_stored_refs(p.get("claude_plugins")),
                skills=_stored_refs(p.get("skills")),
                execution_type=p.get("execution_type", "sequential"),
                max_tokens=p.get(PhaseFields.MAX_TOKENS),
                input_artifact_types=tuple(p.get("input_artifact_types", [])),
                output_artifact_types=tuple(p.get("output_artifact_types", [])),
            )
            for i, p in enumerate(phases_data)
        ]

        input_decls_data = data.get("input_declarations", [])
        input_decls = [
            InputDeclarationDetail(
                name=d.get("name", ""),
                description=d.get("description"),
                required=d.get("required", True),
                default=d.get("default"),
            )
            for d in input_decls_data
        ]

        return cls(
            id=data[WorkflowFields.ID],
            name=data[WorkflowFields.NAME],
            workflow_type=data.get(WorkflowFields.WORKFLOW_TYPE, ""),
            classification=data.get(WorkflowFields.CLASSIFICATION, ""),
            description=data.get(WorkflowFields.DESCRIPTION),
            phases=phases,
            input_declarations=input_decls,
            created_at=data.get(WorkflowFields.CREATED_AT),
            runs_count=data.get(WorkflowFields.RUNS_COUNT, 0),
            repository_url=data.get("repository_url"),
            repos=tuple(data.get("repos", [])),
            requires_repos=data.get("requires_repos", True),
            tags=tuple(data.get("tags") or ()),
            default_eval_id=data.get("default_eval_id"),
            package_name=data.get("package_name"),
        )

    @staticmethod
    def _to_iso_string(value: datetime | str | None) -> str | None:
        """Convert datetime or string to ISO string."""
        if value is None:
            return None
        if isinstance(value, str):
            return value
        return value.isoformat()

    def to_dict(self) -> dict:
        """Convert to dictionary for storage."""

        def phase_to_dict(p: PhaseDefinitionDetail | dict) -> dict:
            """Convert a phase to dict."""
            if isinstance(p, dict):
                return p
            return {
                PhaseFields.ID: p.id,
                PhaseFields.NAME: p.name,
                PhaseFields.DESCRIPTION: p.description,
                PhaseFields.AGENT_TYPE: p.agent_type,
                PhaseFields.ORDER: p.order,
                PhaseFields.PROMPT_TEMPLATE: p.prompt_template,
                PhaseFields.TIMEOUT_SECONDS: p.timeout_seconds,
                "max_cost_usd": p.max_cost_usd,
                PhaseFields.ALLOWED_TOOLS: list(p.allowed_tools),
                "argument_hint": p.argument_hint,
                "model": p.model,
                "provider": p.provider,
                # The seam that made #1013 non-obvious: the read model can
                # carry a field while `to_dict` -- the shape actually stored
                # and served -- drops it. Adding the field above without this
                # line changes nothing a caller can see.
                "allow_delegation": p.allow_delegation,
                "require_delegation": p.require_delegation,
                "fallback_agent": (
                    p.fallback_agent.model_dump() if p.fallback_agent is not None else None
                ),
                # #1429, and the SAME seam this comment describes. The first
                # attempt added these to the dataclass and to both constructor
                # sites and stopped there, so the projection built a phase
                # carrying them, stored `to_dict()` without them, and
                # `get_by_id` reloaded the defaults. The API then reported a
                # read-only phase as `full-access` - a security field reading
                # LESS restricted than the phase actually runs.
                "clone_repos": p.clone_repos,
                "delivers_repo_changes": p.delivers_repo_changes,
                "platform_access": p.platform_access.value,
                "requires_verdict": p.requires_verdict,
                "recipe": p.recipe,
                # ADR-078, written because `from_dict` reads it (#1429 seam).
                "kind": p.kind.value,
                "commands": [c.model_dump() for c in p.commands],
                # okrs-51p.30. Written here because `from_dict` reads it: the
                # #1429 seam, where a field read but never stored reloads as
                # its default.
                "resources": p.resources.model_dump(),
                "sandbox": p.sandbox,
                "claude_plugins": [r.to_dict() for r in p.claude_plugins],
                "skills": [r.to_dict() for r in p.skills],
                "execution_type": p.execution_type,
                PhaseFields.MAX_TOKENS: p.max_tokens,
                "input_artifact_types": list(p.input_artifact_types),
                "output_artifact_types": list(p.output_artifact_types),
            }

        def input_decl_to_dict(d: InputDeclarationDetail | dict) -> dict:
            if isinstance(d, dict):
                return d
            return {
                "name": d.name,
                "description": d.description,
                "required": d.required,
                "default": d.default,
            }

        return {
            WorkflowFields.ID: self.id,
            WorkflowFields.NAME: self.name,
            WorkflowFields.WORKFLOW_TYPE: self.workflow_type,
            WorkflowFields.CLASSIFICATION: self.classification,
            WorkflowFields.DESCRIPTION: self.description,
            WorkflowFields.PHASES: [phase_to_dict(p) for p in self.phases],
            "input_declarations": [input_decl_to_dict(d) for d in self.input_declarations],
            WorkflowFields.CREATED_AT: self._to_iso_string(self.created_at),
            WorkflowFields.RUNS_COUNT: self.runs_count,
            "repository_url": self.repository_url,
            "repos": list(self.repos),
            "requires_repos": self.requires_repos,
            "tags": list(self.tags),
            "default_eval_id": self.default_eval_id,
            "package_name": self.package_name,
        }
