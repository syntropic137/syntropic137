"""ExecuteWorkflow command handler — VSA compliance wrapper.

Delegates to WorkflowExecutionProcessor (ISS-196 Processor To-Do List pattern).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import replace
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from event_sourcing import StreamAlreadyExistsError

from syn_domain.contexts._shared.maintenance import refuse_if_paused
from syn_domain.contexts._shared.repository_ref import RepositoryRef
from syn_domain.contexts.orchestration._shared.eval_choice import EvalSelection, LaunchEval
from syn_domain.contexts.orchestration._shared.offered_providers import (
    require_offered_providers,
)
from syn_domain.contexts.orchestration._shared.required_recipes import require_recipes
from syn_domain.contexts.orchestration._shared.workspace_resources import (
    WorkspaceResourceRequest,
    deployment_memory_ceiling_mb,
    deployment_pids_ceiling,
    require_within_caps,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
    AgentConfiguration,
    ExecutablePhase,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.value_objects import (
    PhaseDefinition,
    PhaseExecutionType,
    PhaseKind,
    require_consistent_phase_kind,
    require_servable_recipe,
    require_supported_execution_type,
)
from syn_domain.contexts.orchestration.domain.events.WorkflowExecutionStartedEvent import (
    TASK_INPUT_KEY,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.errors import (
    DuplicateExecutionError,
    UnsupportedToolPolicyForProviderError,
    WorkflowNotFoundError,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.source_commits import (
    source_commits_for,
)
from syn_shared.agents import (
    PROVIDERS_WITHOUT_TOOL_LIST,
    AgentProvider,
    require_enforceable_cost_limit,
    require_executable_provider,
    require_phase_model,
    require_runnable_sandbox,
)
from syn_shared.delegation import require_delegation_support
from syn_shared.tools import ToolName, require_supported_tools

if TYPE_CHECKING:
    from syn_domain.contexts._shared.maintenance import AdmissionTicket, MaintenancePort
    from syn_domain.contexts.orchestration._shared.claude_plugin_ref import (
        ClaudePluginRef,
    )
    from syn_domain.contexts.orchestration._shared.resolved_claude_plugin import (
        ResolvedClaudePlugin,
    )
    from syn_domain.contexts.orchestration._shared.resolved_skill import (
        ResolvedSkill,
    )
    from syn_domain.contexts.orchestration._shared.skill_ref import (
        SkillRef,
    )
    from syn_domain.contexts.orchestration._shared.template_launch import TemplateLaunches
    from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.WorkflowTemplateAggregate import (
        WorkflowTemplateAggregate,
    )
    from syn_domain.contexts.orchestration.domain.commands.ExecuteWorkflowCommand import (
        ExecuteWorkflowCommand,
    )
    from syn_domain.contexts.orchestration.ports.RecipeToolsPort import RecipeToolsPort
    from syn_domain.contexts.orchestration.ports.SourceCommitResolverPort import (
        SourceCommitResolverPort,
    )
    from syn_domain.contexts.orchestration.slices.execute_workflow.WorkflowExecutionProcessor import (
        WorkflowExecutionProcessor,
        WorkflowExecutionResult,
    )

# WHY (issue #726, PR2): the resolver is injected as a callable so the
# domain handler does not import the application service. The wiring layer
# binds this to ``ClaudePluginResolutionService.resolve_for_phase``.
PhasePluginResolver = Callable[
    ["Sequence[ClaudePluginRef]", "Sequence[ClaudePluginRef]"],
    Awaitable["tuple[ResolvedClaudePlugin, ...]"],
]

# WHY (issue #772): mirrors PhasePluginResolver. The wiring layer binds this
# to ``SkillResolutionService.resolve_for_phase``.
PhaseSkillResolver = Callable[
    ["Sequence[SkillRef]", "Sequence[SkillRef]"],
    Awaitable["tuple[ResolvedSkill, ...]"],
]

logger = logging.getLogger(__name__)


def _resolve_repo_url(
    workflow: WorkflowTemplateAggregate,
    merged_inputs: dict[str, str],
) -> str | None:
    """Resolve placeholders in workflow._repository_url and guard against unresolved ones."""
    repo_url: str | None = getattr(workflow, "_repository_url", None)
    if not repo_url:
        return repo_url
    for key, value in merged_inputs.items():
        repo_url = repo_url.replace(f"{{{{{key}}}}}", str(value))
    if "{{" in repo_url:
        unresolved = re.findall(r"\{\{(\w+)\}\}", repo_url)
        if unresolved:
            msg = (
                f"Repository URL contains unresolved placeholders: {unresolved}. "
                f"Provide them via inputs (e.g., {unresolved[0]}=<value>)."
            )
        else:
            msg = (
                "Repository URL contains malformed placeholders. "
                "Use the format {{name}} with alphanumeric/underscore characters."
            )
        raise ValueError(msg)
    return repo_url


def _substitute_repo_vars(repo_url: str, merged_inputs: dict[str, str]) -> str:
    """Apply {{key}} substitution to a repo URL; raise ValueError if placeholders remain."""
    for key, value in merged_inputs.items():
        repo_url = repo_url.replace(f"{{{{{key}}}}}", str(value))
    if "{{" in repo_url:
        unresolved = re.findall(r"\{\{(\w+)\}\}", repo_url)
        if not unresolved:
            raise ValueError(
                "Malformed placeholders in repos field. "
                "Expected placeholders in the form {{name}} with alphanumeric/underscore characters."
            )
        raise ValueError(
            f"Unresolved placeholders in repos field: {unresolved}. "
            f"Provide them via inputs: {', '.join(f'{k}=<value>' for k in unresolved)}."
        )
    return repo_url


def _normalise_repo_url(url: str) -> str:
    """Expand 'owner/repo' slugs (left over in template fields) to full HTTPS URLs.

    Workflow YAML templates often declare ``repos: [owner/repo]`` rather than full
    URLs. Cross-context callers (API route, trigger dispatcher) translate to typed
    ``RepositoryRef`` at the boundary - those callers don't go through this helper.
    """
    if url.startswith(("https://", "http://", "git@")):
        return url
    parts = url.split("/")
    if len(parts) == 2:  # owner/repo slug
        return f"https://github.com/{url}"
    return url


# ADR-063 §3: keys reserved for repository identity at cross-context boundaries.
# If these appear in ``command.inputs`` it means a producer skipped the typed
# translation step (API route or BackgroundWorkflowDispatcher) and tried to smuggle
# repo identity through the generic inputs dict. We fail loudly instead of silently
# resolving them - the loud error makes the missed translation obvious in tests
# rather than letting "zero repos" propagate silently into a workflow execution.
_RESERVED_REPO_INPUT_KEYS: frozenset[str] = frozenset({"repos", "repository"})


def _resolve_repos_from_template(
    merged_inputs: dict[str, str],
    workflow: WorkflowTemplateAggregate,
) -> list[RepositoryRef]:
    """Resolve repos from workflow template fields (NOT from inputs dict).

    Two template-level sources are checked, in order:
    1. ``workflow.repos`` - list with optional ``{{var}}`` substitution
    2. ``workflow.repository_url`` - single-repo template fallback

    Returns typed ``RepositoryRef`` per ADR-063: template strings are
    parsed at this last string boundary so downstream consumers can rely
    on a single canonical representation.
    """
    if workflow.repos:
        return [
            RepositoryRef.parse(_normalise_repo_url(_substitute_repo_vars(r, merged_inputs)))
            for r in workflow.repos
        ]

    repo_url = _resolve_repo_url(workflow, merged_inputs)
    if repo_url:
        return [RepositoryRef.parse(repo_url)]
    return []


def _phase_resources(phase: object) -> WorkspaceResourceRequest:
    """A stored phase's resource request; the default for one that predates it."""
    resources = getattr(phase, "resources", None)
    return (
        resources if isinstance(resources, WorkspaceResourceRequest) else WorkspaceResourceRequest()
    )


def _require_consistent_kind(phase: object) -> None:
    """The kind rule, for a stored phase. Tests drive this boundary with
    stand-ins that predate kinds, and every one of them is an agent phase."""
    if isinstance(phase, PhaseDefinition):
        require_consistent_phase_kind(phase)
        require_servable_recipe(phase)


def _command_phase(phase: PhaseDefinition) -> ExecutablePhase:
    """The runnable form of a command phase: its steps, and no agent (ADR-078 D3).

    No agent config, prompt, plugins, skills or fallback, and the workflow's
    own plugins and skills are not merged in: nothing here would read them.
    The inert default ``agent_config`` is kept only because the field is not
    optional; its timeout is the fallback ``effective_timeout_seconds`` uses
    when the phase declares none, exactly as for an agent phase.
    """
    return ExecutablePhase(
        phase_id=phase.phase_id,
        name=phase.name,
        order=phase.order,
        description=phase.description,
        kind=PhaseKind.COMMAND,
        commands=phase.commands,
        output_artifact_types=tuple(phase.output_artifact_types),
        timeout_seconds=phase.timeout_seconds,
        clone_repos=phase.clone_repos,
        delivers_repo_changes=phase.delivers_repo_changes,
        platform_access=phase.platform_access,
        resources=_phase_resources(phase),
    )


def validate_phase_declarations(
    workflow: WorkflowTemplateAggregate,
    *,
    memory_ceiling_mb: int | None = None,
    pids_ceiling: int | None = None,
) -> None:
    """Raise if any stored phase declares something the platform cannot honour.

    ``memory_ceiling_mb`` is this deployment's workspace memory ceiling; None
    reads it from settings (``SYN_WORKSPACE_MEMORY_MAX_MB``). A phase whose
    ``resources.memory_mb`` exceeds it is refused here, before any phase of
    the run is paid for, rather than at its own workspace (okrs-51p.30).
    ``pids_ceiling`` does the same for ``resources.pids_limit``
    (``SYN_WORKSPACE_PIDS_MAX``).

    THE single definition of that check (#1039). Three entry points need it and
    each one previously would have grown its own copy:

    - the HTTP route, so a caller gets a 422 instead of a 200 carrying an
      execution id that will never resolve;
    - the trigger dispatcher, so the dispatch record can be marked `failed`
      rather than `dispatched` for a run that cannot happen;
    - `_get_executable_phases` below, which is the boundary that actually
      protects the CLI and any future caller.

    All three matter because a stored template is rehydrated from its
    historical ``WorkflowTemplateCreated`` event and never sees the YAML
    validator, so authoring-time refusal reaches none of them.
    """
    ceiling = deployment_memory_ceiling_mb() if memory_ceiling_mb is None else memory_ceiling_mb
    pids_cap = deployment_pids_ceiling() if pids_ceiling is None else pids_ceiling
    for phase in workflow.phases:
        phase_id = getattr(phase, "phase_id", None)
        # A stored template never passes the YAML's kind check (ADR-078 D2).
        _require_consistent_kind(phase)
        require_within_caps(
            _phase_resources(phase), memory_cap_mb=ceiling, pids_cap=pids_cap, phase_id=phase_id
        )
        require_supported_execution_type(
            getattr(phase, "execution_type", PhaseExecutionType.SEQUENTIAL),
            phase_id=phase_id,
        )
        # Before provisioning, so a stored template declaring a level the
        # phase cannot finish under is refused with a 422, not mid-run (#1434).
        require_runnable_sandbox(getattr(phase, "sandbox", None), phase_id=phase_id)
        tools = require_supported_tools(
            tuple(getattr(phase, "allowed_tools", ()) or ()),
            phase_id=phase_id,
        )
        delegates = _delegates(phase)
        for agent in (phase, getattr(phase, "fallback_agent", None)):
            if agent is not None:
                _require_provider_honours(
                    getattr(agent, "provider", None) or AgentProvider.CLAUDE,
                    getattr(agent, "model", None),
                    tools=tools,
                    delegates=delegates,
                    phase_id=phase_id,
                )


def _delegates(phase: object) -> bool:
    """Whether the phase may delegate. A requirement implies the permission: a
    stored template never saw the YAML validator that insists on both, and a
    required delegate whose auth was not staged could only ever fail.
    """
    return bool(
        getattr(phase, "require_delegation", False) or getattr(phase, "allow_delegation", False)
    )


def _require_provider_honours(
    provider: str,
    model: str | None,
    *,
    tools: tuple[str, ...],
    delegates: bool,
    phase_id: str | None,
) -> None:
    """Raise if ``provider`` cannot do what the phase that it would run declares.

    The YAML validator refuses the same at authoring time, but a stored template
    bypasses that, and the only other guard is in the command builder - which
    runs AFTER the workspace is provisioned and paid for.
    """
    if tools and provider in PROVIDERS_WITHOUT_TOOL_LIST:
        raise UnsupportedToolPolicyForProviderError(
            provider=str(provider), phase_id=phase_id, declared=list(tools)
        )
    if delegates:
        require_delegation_support(provider, phase_id=phase_id)
    require_phase_model(provider, model, phase_id=phase_id)


def _phase_declares_anything(
    *,
    model: str | None,
    provider: str | None,
    allow_delegation: bool,
    require_delegation: bool,
    allowed_tools: tuple[str, ...],
    sandbox: str | None,
) -> bool:
    """True when the phase set any agent field at all.

    EVERY field a phase can declare must be named here, not only in the
    constructor (#1039). A phase declaring exactly one of them takes the
    early-return branch, so a field missing from this predicate is silently
    dropped for precisely the author who asked for it - that cost
    `allowed_tools` a release. For `sandbox` the same bug would run a phase
    with authority it explicitly declined.
    """
    return bool(
        model
        or provider
        or allow_delegation
        or require_delegation
        or allowed_tools
        or sandbox is not None
    )


def _grant_skill_invocation(
    config: AgentConfiguration, skills: Sequence[ResolvedSkill]
) -> AgentConfiguration:
    """Grant the tool that invokes skills to every phase that declares skills.

    `--tools` restricts AVAILABILITY (#964), so a phase that declared skills
    and scoped its tools without naming `Skill` would have its skills
    installed and the only way to invoke them withheld. The repo's
    `sdlc-implement-v3` YAML is in that shape (#1269). Declaring a skill IS
    asking for it to be usable, so the grant follows the declaration here, at
    the execution boundary, rather than relying on each author to remember a
    second line - and a stored template, which never sees the YAML validator,
    is covered too. (This is not why production runs recorded zero `Skill`
    calls: the deployed definition already granted it, and native transcripts
    show agents invoke skills only when the task names them.)

    An empty tool list is left alone: it means unrestricted, which already
    includes `Skill`. Codex never reaches the append, because a codex phase
    declaring tools is refused before this runs (ADR-069 section 3).
    """
    if not skills or not config.allowed_tools or ToolName.SKILL in config.allowed_tools:
        return config
    return replace(config, allowed_tools=(*config.allowed_tools, ToolName.SKILL))


def _fallback_agent_config(phase: object, primary: AgentConfiguration) -> AgentConfiguration | None:
    """The phase's declared `fallback_agent`, resolved like its primary (PC-83).

    The primary's configuration with only WHO runs it changed: the same tools,
    sandbox and delegation, so a fallback run cannot do anything the phase was
    not already allowed to do. A None model resolves to the fallback
    provider's own default in `AgentConfiguration`, never to the primary's.

    The same execution-boundary refusals as the primary, for the same reason:
    a stored template never saw the YAML validator that also refuses these.
    """
    declared = getattr(phase, "fallback_agent", None)
    if declared is None:
        return None
    phase_id: str | None = getattr(phase, "phase_id", None)
    provider = require_executable_provider(declared.provider, phase_id=phase_id)
    _require_provider_honours(
        provider,
        declared.model,
        tools=primary.allowed_tools,
        delegates=primary.allow_delegation,
        phase_id=phase_id,
    )
    # The phase's cost limit binds whichever agent runs it, and codex cannot
    # stop at one (#1376). Refused here, before any workspace is paid for,
    # rather than discovered when the primary fails over.
    require_enforceable_cost_limit(
        provider, getattr(phase, "max_cost_usd", None), phase_id=phase_id
    )
    return replace(primary, provider=declared.provider, model=declared.model)


def _build_agent_config_from_phase(phase: object) -> AgentConfiguration:
    """Build an AgentConfiguration from a workflow-template phase.

    The YAML `agent:` block contributes `provider` and `allow_delegation`;
    the top-level `model` field feeds the model. All are optional;
    AgentConfiguration's defaults apply when none are set.

    This is the EXECUTION boundary for provider validity. It runs for every
    phase of every execution - API, GitHub trigger and CLI alike - before any
    workspace is provisioned or any execution stream is created. YAML parsing
    rejects the removed ``claude-interactive`` provider, but a template stored
    before the removal is rehydrated straight from its historical
    ``WorkflowTemplateCreated`` event and never sees the YAML validator; the
    aggregate stays permissive on purpose so operators can still read and fix
    those templates. Validating here is what stops such a phase from falling
    through to ``claude -p`` and reporting a headless SUCCESS.
    """
    phase_model: str | None = getattr(phase, "model", None)
    phase_provider: str | None = getattr(phase, "provider", None)
    require_delegation: bool = bool(getattr(phase, "require_delegation", False))
    allow_delegation = _delegates(phase)
    sandbox: str | None = getattr(phase, "sandbox", None)
    phase_id: str | None = getattr(phase, "phase_id", None)
    # Canonicalise here, not just in the YAML validator: a stored template
    # never saw that validator. Unknown names are refused rather than
    # dropped - dropping would restrict a phase to whatever happened to be
    # spelled correctly and silently remove the rest.
    allowed_tools: tuple[str, ...] = require_supported_tools(
        tuple(getattr(phase, "allowed_tools", ()) or ()), phase_id=phase_id
    )
    defaults = AgentConfiguration()
    resolved_provider = phase_provider or defaults.provider
    provider = require_executable_provider(resolved_provider, phase_id=phase_id)
    _require_provider_honours(
        provider, phase_model, tools=allowed_tools, delegates=allow_delegation, phase_id=phase_id
    )
    # `allowed_tools` MUST be part of this condition, not only of the
    # constructor below (#1039). A phase that scopes its tools and accepts the
    # default model and provider is the commonest tool-scoping shape there is,
    # and it takes this branch - so a constructor-only fix drops the grant for
    # exactly the author who asked for it, while passing any test that also
    # sets a model. Pinned by
    # test_tools_survive_when_they_are_the_only_thing_declared.
    if not _phase_declares_anything(
        model=phase_model,
        provider=phase_provider,
        allow_delegation=allow_delegation,
        require_delegation=require_delegation,
        allowed_tools=allowed_tools,
        sandbox=sandbox,
    ):
        return defaults
    return AgentConfiguration(
        provider=resolved_provider,
        model=phase_model,
        allow_delegation=allow_delegation,
        require_delegation=require_delegation,
        allowed_tools=allowed_tools,
        # `is not None`, NOT `or`: a stored phase carrying sandbox="" is
        # invalid input, and `or` would quietly widen it to the write-capable
        # default before _resolve_sandbox could reject it. Preserve every
        # non-None value so the execution boundary sees what was actually
        # persisted and refuses it.
        sandbox=sandbox if sandbox is not None else defaults.sandbox,
    )


class WorkflowRepository(Protocol):
    """Repository protocol for Workflow aggregates."""

    async def get_by_id(self, aggregate_id: str) -> WorkflowTemplateAggregate | None: ...


class ExecuteWorkflowHandler:
    """Handler for ExecuteWorkflow command (VSA compliance).

    Loads the workflow template, extracts phases, and delegates
    to WorkflowExecutionProcessor for event-driven execution.
    """

    def __init__(
        self,
        processor: WorkflowExecutionProcessor,
        workflow_repository: WorkflowRepository,
        phase_plugin_resolver: PhasePluginResolver | None = None,
        phase_skill_resolver: PhaseSkillResolver | None = None,
        maintenance: MaintenancePort | None = None,
        commit_resolver: SourceCommitResolverPort | None = None,
        launches: TemplateLaunches | None = None,
        recipe_tools: RecipeToolsPort | None = None,
    ) -> None:
        self._processor = processor
        self._workflow_repo = workflow_repository
        # WHY optional (issue #726, PR2): pre-PR2 callers and the in-process
        # smoke tests construct the handler without a resolver. When None,
        # ``_get_executable_phases`` leaves ``ExecutablePhase.claude_plugins``
        # at its empty default and PR1 behaviour is preserved.
        self._phase_plugin_resolver = phase_plugin_resolver
        # WHY optional (issue #772): mirrors phase_plugin_resolver. When None,
        # ``ExecutablePhase.skills`` stays at its empty default.
        self._phase_skill_resolver = phase_skill_resolver
        # WHY optional (#1387): the fixtures that build a handler directly are
        # not admitting anything, so requiring the port there would only add
        # ceremony. Production MUST pass it, and the composition root is
        # checked for exactly that by
        # ci/fitness/code_quality/test_execution_admission_names_the_gate.py - an
        # optional dependency nobody verifies is how a gate loses an entrance.
        self._maintenance = maintenance
        # WHY optional (#1457): without one every commit is recorded as
        # unknown, which is honest and resumes exactly as before. Production
        # passes the GitHub resolver.
        self._commit_resolver = commit_resolver
        # WHY optional (#1588): as with maintenance, the fixtures that build a
        # handler directly launch against no archive. Production passes it,
        # and test_execute_handler_records_launches checks the wiring.
        self._launches = launches
        # ADR-082. None refuses a workflow that names a recipe, and no other.
        self._recipe_tools = recipe_tools

    async def handle(
        self,
        command: ExecuteWorkflowCommand,
        *,
        admitted: AdmissionTicket | None = None,
    ) -> WorkflowExecutionResult:
        """Handle ExecuteWorkflow command.

        Args:
            command: ExecuteWorkflowCommand with workflow ID and inputs
            admitted: The ticket the gate issued for this execution (#1387).
                Present means admission was already decided, under the lock,
                before the caller was told the work had started. Absent means
                nobody asked the gate, and the backstop below does.

        Returns:
            WorkflowExecutionResult with execution details and metrics

        Raises:
            WorkflowNotFoundError: If workflow doesn't exist
            MaintenancePausedError: If admission is paused and no ticket was
                presented (#1387)
        """
        # #1387, FIRST, before anything is loaded or created: this is the one
        # place every admission path converges, so a path that forgets its own
        # refusal is still refused here rather than quietly admitted.
        #
        # Skipped for a ticketed execution, and that is the point rather than a
        # concession. This runs inside a fire-and-forget task, after the caller
        # has already been told `dispatched` or 200, and an exception here
        # cannot reach them - it is logged and swallowed. Re-deciding an
        # admission the gate already granted therefore does not refuse the
        # work, it loses it, leaving a trigger record claiming a run that no
        # longer exists. The ticket was issued under the transition lock, so
        # "the flag changed since" means the operator paused AFTER this was
        # admitted, and admitted work runs to completion (#1387: this gates
        # admission, not execution).
        if admitted is None and self._maintenance is not None:
            await refuse_if_paused(self._maintenance)

        workflow = await self._workflow_repo.get_by_id(command.aggregate_id)
        if workflow is None:
            raise WorkflowNotFoundError(command.aggregate_id)

        phases = await self._get_executable_phases(workflow)
        merged_inputs = self._merge_inputs(command, workflow)
        repos = self._resolve_repos(command, merged_inputs, workflow)
        # ADR-082: of exactly the phases that start now. The callers asked sooner, and the workflow
        # can have changed while its start waited.
        await require_recipes(self._recipe_tools, phases, len(repos))

        # #967: the launch snapshot, read from the template NOW, so a later tag
        # edit changes future runs only. Raises (ValueError) over the tag limit.
        tags = workflow.tags.union(command.tags)

        # #967: also a launch snapshot, taken by the dispatcher and carried on
        # the command, so a retry joins the eval it was dispatched into.
        launch_eval = self._launch_eval(command, workflow)
        # A run in an eval checks out only what the eval froze; a repository
        # outside that snapshot has no frozen commit, so the run is refused.
        launch_eval.refuse_unpinned(repos)

        execution_id = (
            command.execution_id
            if command.execution_id and command.execution_id.startswith("exec-")
            else f"exec-{uuid4().hex[:12]}"
        )

        # #1588: on the template's stream, before this execution's own stream
        # exists, so an archive racing this launch either sees it or conflicts.
        # Raises TemplateArchivedError if the archive won. #1635: held until
        # the start has an outcome, however long it takes to open the stream.
        launching: AbstractAsyncContextManager[None] = (
            self._launches.launching(command.aggregate_id, execution_id)
            if self._launches is not None
            else nullcontext()
        )
        async with launching:
            try:
                # #1387: the ticket travels all the way to the write. The lease it
                # represents ends when this execution's start event is durable -
                # the processor is the only place that knows when that is - and
                # until then `set_mode(active=True)` waits, so a deploy cannot
                # drain past work that is admitted but not yet visible.
                return await self._processor.run(
                    workflow_id=command.aggregate_id,
                    workflow_name=workflow.name or "",
                    phases=phases,
                    inputs=merged_inputs,
                    execution_id=execution_id,
                    repos=repos,
                    admitted=admitted,
                    source_commits=await source_commits_for(
                        self._commit_resolver, repos, launch_eval.baseline
                    ),
                    tags=tags,
                    launch_eval=launch_eval,
                    workflow_version=self._installed_version(workflow),
                )
            except StreamAlreadyExistsError:
                logger.warning(
                    "Duplicate dispatch detected for execution %s, skipping",
                    execution_id,
                )
                raise DuplicateExecutionError(execution_id) from None

    @staticmethod
    def _installed_version(workflow: WorkflowTemplateAggregate) -> str | None:
        """What the run records as its workflow version (Evals v2): the package
        version, or the source digest when the template has none."""
        return workflow.package_version or workflow.source_digest

    @staticmethod
    def _launch_eval(
        command: ExecuteWorkflowCommand, workflow: WorkflowTemplateAggregate
    ) -> LaunchEval:
        """The eval the dispatcher resolved and admitted; never re-resolved here.

        A command that carries none was built by a dispatcher that made no eval
        decision. That is an ordinary run only if the workflow has no default
        eval; otherwise it is refused, rather than silently run outside it.
        """
        if command.launch_eval is not None:
            return command.launch_eval
        if workflow.default_eval_id:
            msg = (
                f"Workflow {command.aggregate_id} defaults to eval "
                f"{workflow.default_eval_id}, but this launch was dispatched without "
                "a resolved eval (eval_admission.launch_eval_for)"
            )
            raise ValueError(msg)
        return LaunchEval(None, EvalSelection.NONE)

    @staticmethod
    def _merge_inputs(
        command: ExecuteWorkflowCommand,
        workflow: WorkflowTemplateAggregate,
    ) -> dict[str, str]:
        """Merge input_declarations defaults and task field into command inputs."""
        merged: dict[str, str] = dict(command.inputs)
        for decl in workflow.input_declarations:
            if decl.default is not None and decl.name not in merged:
                merged[decl.name] = str(decl.default)
        if command.task is not None:
            merged[TASK_INPUT_KEY] = command.task
        return merged

    @staticmethod
    def _resolve_repos(
        command: ExecuteWorkflowCommand,
        merged_inputs: dict[str, str],
        workflow: WorkflowTemplateAggregate,
    ) -> list[RepositoryRef]:
        """Resolve repos: typed ``command.repos`` first, else workflow template fields.

        Explicit repos are honoured whatever the template says (#955): a caller
        who names a repository with ``-R`` gets it. ``requires_repos`` decides
        only whether the template's own DEFAULTS apply, so a workflow that does
        not need a repository resolves to none when the caller gives none.

        Per ADR-063, repository identity must be passed across context boundaries
        as typed ``RepositoryRef`` on the command. This handler does NOT inspect
        ``inputs`` for repo keys - that path was removed when boundaries were typed.
        Producers (API route, ``BackgroundWorkflowDispatcher``) own the translation.
        Returns typed refs end-to-end; the processor and downstream handlers
        consume the canonical form via ``r.https_url`` at their respective seams.
        """
        if command.repos:
            return list(command.repos)
        if not workflow.requires_repos:
            return []

        # Guard: if a producer left repo identity in inputs without populating
        # command.repos, that's a missed boundary translation - fail loud (ADR-063).
        leaked = _RESERVED_REPO_INPUT_KEYS & merged_inputs.keys()
        if leaked:
            keys = ", ".join(sorted(leaked))
            raise ValueError(
                f"inputs[{keys}] is set but command.repos is empty. "
                f"Repository identity must be passed as RepositoryRef on the command "
                f"(ADR-063); the producing context skipped the boundary translation."
            )

        return _resolve_repos_from_template(merged_inputs, workflow)

    async def validate_stored_declarations(self, workflow_id: str) -> None:
        """Apply `validate_phase_declarations` to a stored template, by id.

        Exists so a caller that has not loaded the aggregate - the trigger
        dispatcher - can refuse a bad template BEFORE acknowledging the
        dispatch, without reaching into this handler's repository.

        A missing workflow is NOT this check's business: `handle()` raises
        `WorkflowNotFoundError` for that, and duplicating the decision here
        would give two entry points different answers for the same id.
        """
        workflow = await self._workflow_repo.get_by_id(workflow_id)
        if workflow is not None:
            validate_phase_declarations(workflow)

    async def _get_executable_phases(
        self,
        workflow: WorkflowTemplateAggregate,
    ) -> list[ExecutablePhase]:
        """Convert workflow template phases to executable phases.

        WHY async (issue #726, PR2): the per-phase claude-plugin resolution
        reads the lock projection, which is async. ``ExecutablePhase`` is
        otherwise a pure value object construction.
        """
        # WHY single resolver call per phase: keeps each phase's
        # ``ExecutablePhase.claude_plugins`` populated exactly once, even
        # though the workflow-scope refs are the same across all phases.
        # Resolution unions global + workflow + phase scopes per phase.
        workflow_refs = workflow.claude_plugins
        workflow_skill_refs = workflow.skills
        memory_ceiling = deployment_memory_ceiling_mb()
        pids_ceiling = deployment_pids_ceiling()
        # Asked before a run was accepted too, but a direct handler caller, or a
        # start that waited in a queue, reaches only this one.
        require_offered_providers(workflow.phases)
        executable_phases: list[ExecutablePhase] = []
        for phase in workflow.phases:
            # EXECUTION-BOUNDARY re-check, not a duplicate of the YAML rule.
            # A template stored before that rule existed is rehydrated from its
            # historical `WorkflowTemplateCreated` event and never sees the
            # loader, exactly as the provider guard below documents. Checking
            # only at authoring would let every already-stored `parallel` phase
            # through - the population most likely to have one.
            require_supported_execution_type(
                getattr(phase, "execution_type", PhaseExecutionType.SEQUENTIAL),
                phase_id=getattr(phase, "phase_id", None),
            )
            # Same reasoning, for a direct handler caller that skipped
            # validate_phase_declarations: never hand codex a level the
            # phase cannot finish under (#1434).
            require_runnable_sandbox(
                getattr(phase, "sandbox", None), phase_id=getattr(phase, "phase_id", None)
            )
            # And the memory and pids ceilings (okrs-51p.30): refused before
            # phase 1 is paid for, not when the phase that asked reaches its
            # workspace.
            require_within_caps(
                _phase_resources(phase),
                memory_cap_mb=memory_ceiling,
                pids_cap=pids_ceiling,
                phase_id=getattr(phase, "phase_id", None),
            )
            # And the kind (ADR-078 D2): a command phase reaching here with an
            # agent field, from a stored template or a phase edit, is refused.
            _require_consistent_kind(phase)
            if isinstance(phase, PhaseDefinition) and phase.kind is PhaseKind.COMMAND:
                executable_phases.append(_command_phase(phase))
                continue
            agent_config = _build_agent_config_from_phase(phase)
            resolved = await self._resolve_phase_plugins(
                workflow_refs=workflow_refs,
                phase_refs=list(phase.claude_plugins),
            )
            resolved_skills = await self._resolve_phase_skills(
                workflow_refs=workflow_skill_refs,
                phase_refs=list(phase.skills),
            )
            agent_config = _grant_skill_invocation(agent_config, resolved_skills)
            executable_phases.append(
                ExecutablePhase(
                    phase_id=phase.phase_id,
                    name=phase.name,
                    order=phase.order,
                    description=phase.description,
                    agent_config=agent_config,
                    # Resolved from the FINAL primary config, after the skill
                    # grant, so the fallback runs under exactly its tools.
                    fallback_agent=_fallback_agent_config(phase, agent_config),
                    prompt_template=phase.prompt_template or "",
                    # Passed through whole. Collapsing to `[0] or "text"` here
                    # is what erased the difference between a phase that
                    # declared nothing and one that declared "text", four hops
                    # before anything could act on it (#1167).
                    output_artifact_types=tuple(phase.output_artifact_types),
                    timeout_seconds=phase.timeout_seconds,
                    max_cost_usd=phase.max_cost_usd,
                    clone_repos=phase.clone_repos,
                    # Dropping this would put the unpushed-work gate back to
                    # guessing what an uncommitted change means, which is
                    # #1308 (a read-only phase failed for a Cargo.lock its own
                    # `cargo check` rewrote). The default it would fall back to
                    # is True, so the failure mode of forgetting is a phase
                    # that is judged strictly rather than one that is not
                    # judged at all.
                    delivers_repo_changes=phase.delivers_repo_changes,
                    platform_access=phase.platform_access,
                    requires_verdict=phase.requires_verdict,
                    recipe=getattr(phase, "recipe", None),
                    # Dropped, a build phase that declared 12 GB would run in
                    # the default and be OOM-killed mid-build (okrs-51p.30).
                    resources=_phase_resources(phase),
                    claude_plugins=resolved,
                    skills=resolved_skills,
                )
            )
        return executable_phases

    async def _resolve_phase_plugins(
        self,
        workflow_refs: Sequence[ClaudePluginRef],
        phase_refs: Sequence[ClaudePluginRef],
    ) -> tuple[ResolvedClaudePlugin, ...]:
        """Delegate to the injected resolver, falling back to empty for legacy paths."""
        if self._phase_plugin_resolver is None:
            return ()
        if not workflow_refs and not phase_refs:
            # WHY short-circuit: avoids touching the lock projection when
            # neither scope declares plugins. The global scope still applies
            # via the resolver, but skipping the call when both local scopes
            # are empty matches PR1 behavior for workflows that pre-date #726.
            empty_global = await self._phase_plugin_resolver([], [])
            return empty_global
        return await self._phase_plugin_resolver(workflow_refs, phase_refs)

    async def _resolve_phase_skills(
        self,
        workflow_refs: Sequence[SkillRef],
        phase_refs: Sequence[SkillRef],
    ) -> tuple[ResolvedSkill, ...]:
        """Delegate to the injected skill resolver (issue #772).

        Mirrors ``_resolve_phase_plugins``. Unlike claude plugins, skills have
        no global scope in this plan, so (unlike the plugin path) there is no
        need to call the resolver when both scopes are empty -- an empty
        result is correct without touching the lock projection.
        """
        if self._phase_skill_resolver is None or (not workflow_refs and not phase_refs):
            return ()
        return await self._phase_skill_resolver(workflow_refs, phase_refs)
