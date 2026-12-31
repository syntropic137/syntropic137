"""Projection for workflow TEMPLATE detail view.

This projection maintains workflow TEMPLATE (definition) details.
For execution details, see WorkflowExecutionDetailProjection.

Uses CheckpointedProjection (ADR-014) for reliable position tracking.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

    from event_sourcing import ProjectionStore

from syn_domain.contexts.orchestration._shared.command_phase import (
    stored_command_steps,
    stored_phase_kind,
)
from syn_domain.contexts.orchestration._shared.recorded_time import RecordedTimeProjection
from syn_domain.contexts.orchestration._shared.tags import TagSet, replay_tag_edit
from syn_domain.contexts.orchestration._shared.workspace_resources import (
    stored_resource_request,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.value_objects import (
    stored_fallback_agent,
    stored_platform_access,
)
from syn_domain.contexts.orchestration.domain.constants import (
    PhaseDefaults,
    PhaseFields,
)
from syn_domain.contexts.orchestration.domain.events.WorkflowDefaultEvalSetEvent import (
    WorkflowDefaultEvalSetEvent,
)
from syn_domain.contexts.orchestration.domain.events.WorkflowTagsAddedEvent import (
    WorkflowTagsAddedEvent,
)
from syn_domain.contexts.orchestration.domain.events.WorkflowTagsRemovedEvent import (
    WorkflowTagsRemovedEvent,
)
from syn_domain.contexts.orchestration.domain.read_models.workflow_definition_changes import (
    DefinitionChangeKind,
    WorkflowDefinitionChange,
    WorkflowDefinitionHistory,
)
from syn_domain.contexts.orchestration.domain.read_models.workflow_detail import (
    InputDeclarationDetail,
    PhaseDefinitionDetail,
    PhaseRefDetail,
    WorkflowDetail,
)
from syn_shared.agents import DEFAULT_PHASE_SANDBOX


def _find_phase(phases: list[dict[str, Any]], phase_id: str) -> dict[str, Any] | None:
    """Find a phase dict by ID, checking both 'id' and 'phase_id' keys."""
    for phase in phases:
        pid = phase.get(PhaseFields.ID, phase.get(PhaseFields.PHASE_ID, ""))
        if pid == phase_id:
            return phase
    return None


def _refs(refs: Iterable[object] | None) -> tuple[PhaseRefDetail, ...]:
    """Carry refs structurally. Do NOT flatten them to a string.

    The first version rendered `source/name@version`. That is not a
    canonical form: source `https://github.com/foo/bar` with name `bar`
    became `.../bar/bar@v1`, which reparses to a different repository, and
    two refs differing only in `name_overridden` rendered identically. A
    renderer that can confidently produce the wrong identity is worse than
    the omission it replaced -- callers would copy and export the corruption.
    """
    if not refs:
        return ()
    read = (PhaseRefDetail.from_stored(ref) for ref in refs)
    return tuple(ref for ref in read if ref is not None)


def _apply_phase_fields(phase: dict[str, Any], event_data: dict[str, Any]) -> None:
    """Apply updated fields from a phase update event onto a phase dict."""
    phase[PhaseFields.PROMPT_TEMPLATE] = event_data.get("prompt_template")
    for event_key, phase_key in (
        ("model", "model"),
        ("provider", "provider"),
        ("timeout_seconds", PhaseFields.TIMEOUT_SECONDS),
        ("allowed_tools", PhaseFields.ALLOWED_TOOLS),
    ):
        if event_data.get(event_key) is not None:
            phase[phase_key] = event_data[event_key]


class WorkflowDetailProjection(RecordedTimeProjection):
    """Builds workflow TEMPLATE detail read model from events.

    Templates don't have execution status. They only track:
    - Definition info (name, type, phases)
    - runs_count (how many times executed)

    For execution status, see WorkflowExecutionDetailProjection.

    Uses AutoDispatchProjection (via RecordedTimeProjection): define on_<snake_case_event> methods to
    subscribe and handle events — no separate subscription set needed.
    """

    PROJECTION_NAME = "workflow_details"
    # Deliberately NOT bumped for the agent_id removal (PR #875 review): the
    # reader addresses stored phase dicts by key, so a version-7 row that still
    # carries "agent_id" stays readable and the field simply stops surfacing. A
    # bump would buy nothing and cost a full replay through the coordinator's
    # non-atomic clear-then-delete-checkpoint sequence, which loses the whole
    # read model if the process dies between the two steps.
    # v9 IS bumped, and the distinction above is why. That paragraph declines a
    # bump for a field REMOVAL, where a stale row stays readable and the field
    # simply stops surfacing. This is the other case, and the same one #1013
    # bumped v8 for: rows written before this change carry none of the four new
    # keys, so `from_dict` supplies defaults - reporting `can_open_pr=False` for
    # a phase that may publish, and `sandbox=full-access` for a phase stored as
    # read-only. A stale row here does not omit the field, it ASSERTS a wrong
    # value, which is the failure #1429 is about.
    #
    # The replay cost named above is real and unchanged: the coordinator's
    # clear-then-delete-checkpoint sequence is not atomic, so a process death
    # between the two steps loses this read model and it rebuilds from the
    # stream. That is the price of the rebuild, not a reason to serve wrong
    # values.
    #
    # NOT bumped again when `can_open_pr` was retired (#1477): that is the first
    # case, a removal. A v9 row that still carries the key stays readable,
    # because `from_dict` no longer looks for it, and the key stops surfacing.
    #
    # v10 is the v9 case again (#967): a row written before tags existed has no
    # `tags` key, and `from_dict` would report "no tags" for a workflow that
    # has them -- and the export would then drop them on the way out.
    #
    # v11 is the same case for `default_eval_id` (#967): a v10 row would report
    # no default for a workflow that has one, and the export would drop it.
    #
    # v12 (#959): `created_at` was read from a payload that never carried it,
    # so every row has None. It now comes from the envelope's recorded time,
    # and only a replay can supply that for existing rows.
    #
    # v13 (#1788): definition changes in ``CHANGES``, dated by recorded time,
    # which only a replay can supply for existing workflows.
    #
    # v14 (#2391): a command phase's steps arrive as a tuple and were stored
    # as ``[]``. The event always carried them, so a replay repairs every row.
    VERSION = 14  # v14: command phase steps (#2391)
    CHANGES = "workflow_definition_changes"

    def __init__(self, store: ProjectionStore):
        """Initialize with a projection store."""
        self._store = store

    def get_name(self) -> str:
        """Unique projection name for checkpoint tracking."""
        return self.PROJECTION_NAME

    def get_version(self) -> int:
        """Schema version - increment to trigger rebuild."""
        return self.VERSION

    async def clear_all_data(self) -> None:
        """Clear projection data for rebuild."""
        if hasattr(self._store, "delete_all"):
            await self._store.delete_all(self.PROJECTION_NAME)
            await self._store.delete_all(self.CHANGES)

    async def _record_change(
        self, workflow_id: str, version: str | None, kind: DefinitionChangeKind
    ) -> None:
        """Append a definition change, dated by the envelope (#1788).

        A phase edit carries no version, so it keeps the one current in the
        stream before it. A create is recorded only as a workflow's FIRST change:
        a reinstall rebuilds the detail through the create handler and records
        itself as an update. Without an envelope (a handler called directly)
        there is no date, so nothing is recorded.
        """
        recorded_at, sequence = self.recorded_at, self.recorded_sequence
        if not workflow_id or recorded_at is None or sequence is None:
            return
        history = await self.definition_history(workflow_id)
        if kind is DefinitionChangeKind.CREATED and history.changes:
            return
        if kind is DefinitionChangeKind.PHASE_UPDATED:
            version = history.current_version
        change = WorkflowDefinitionChange(
            sequence=sequence,
            definition_version=version,
            changed_at=recorded_at.isoformat(),
            kind=kind,
        )
        updated = history.with_change(change)
        if updated is not history:
            await self._store.save(self.CHANGES, workflow_id, updated.model_dump(mode="json"))

    async def definition_history(self, workflow_id: str) -> WorkflowDefinitionHistory:
        """Every definition change of the workflow, in stream order; empty if none recorded."""
        document = await self._store.get(self.CHANGES, workflow_id)
        if document is None:
            return WorkflowDefinitionHistory(workflow_id=workflow_id)
        return WorkflowDefinitionHistory.model_validate(document)

    async def on_workflow_template_created(self, event_data: dict) -> None:
        """Handle WorkflowTemplateCreated event - create template detail."""
        workflow_id = event_data.get("workflow_id", "")

        # Convert phase data to PhaseDefinitionDetail format
        # Note: older events may use "prompt_template_id" instead of "prompt_template"
        phases_data = event_data.get("phases", [])
        phases = [
            PhaseDefinitionDetail(
                id=p.get(PhaseFields.ID, p.get(PhaseFields.PHASE_ID, f"phase-{i}")),
                name=p.get(PhaseFields.NAME, ""),
                description=p.get(PhaseFields.DESCRIPTION),
                agent_type=p.get(PhaseFields.AGENT_TYPE, PhaseDefaults.AGENT_TYPE),
                order=p.get(PhaseFields.ORDER, i),
                # Check both new and old field names for backwards compatibility
                prompt_template=p.get(PhaseFields.PROMPT_TEMPLATE) or p.get("prompt_template_id"),
                timeout_seconds=p.get(PhaseFields.TIMEOUT_SECONDS, PhaseDefaults.TIMEOUT_SECONDS),
                # #1376. Same sibling-site rule as #1429 below: `from_dict` in
                # read_models/workflow_detail.py reads it, and omitting it here
                # made `GET /workflows/{id}` report no limit for a phase that
                # runs under one. No VERSION bump: no event written before
                # #1376 can carry the key, so no stored row is wrong.
                max_cost_usd=p.get("max_cost_usd"),
                allowed_tools=tuple(p.get(PhaseFields.ALLOWED_TOOLS, [])),
                argument_hint=p.get("argument_hint"),
                model=p.get("model"),
                provider=p.get("provider"),
                # Stored by create since #1012 and invisible until #1013: a
                # caller could not ask the API what it had installed.
                allow_delegation=bool(p.get("allow_delegation", False)),
                require_delegation=bool(p.get("require_delegation", False)),
                # PC-83. The sibling site in read_models/workflow_detail.py
                # reads it too, through the same function.
                fallback_agent=stored_fallback_agent(p.get("fallback_agent")),
                # #1429. The sibling site in read_models/workflow_detail.py
                # reads these too; a reader reaches the API through either,
                # so patching one is patching half.
                clone_repos=bool(p.get("clone_repos", True)),
                delivers_repo_changes=bool(p.get("delivers_repo_changes", True)),
                platform_access=stored_platform_access(p.get("platform_access")),
                requires_verdict=bool(p.get("requires_verdict", False)),
                # ADR-082. Read in read_models/workflow_detail.py too.
                recipe=p.get("recipe"),
                kind=stored_phase_kind(p.get("kind")),
                commands=stored_command_steps(p.get("commands")),
                # okrs-51p.30. The sibling site in read_models/workflow_detail.py
                # reads it too, through the same function.
                resources=stored_resource_request(p.get("resources")),
                sandbox=str(p.get("sandbox", DEFAULT_PHASE_SANDBOX)),
                claude_plugins=_refs(p.get("claude_plugins")),
                skills=_refs(p.get("skills")),
                execution_type=p.get("execution_type", "sequential"),
                max_tokens=p.get(PhaseFields.MAX_TOKENS),
                input_artifact_types=tuple(p.get("input_artifact_types", [])),
                output_artifact_types=tuple(p.get("output_artifact_types", [])),
            )
            for i, p in enumerate(phases_data)
        ]

        # Extract input declarations (ISS-211)
        input_decls_data = event_data.get("input_declarations", [])
        input_decls = [
            InputDeclarationDetail(
                name=d.get("name", ""),
                description=d.get("description"),
                required=d.get("required", True),
                default=d.get("default"),
            )
            for d in input_decls_data
        ]

        detail = WorkflowDetail(
            id=workflow_id,
            name=event_data.get("name", ""),
            workflow_type=event_data.get("workflow_type", ""),
            classification=event_data.get("classification", ""),
            description=event_data.get("description"),
            phases=phases,
            input_declarations=input_decls,
            created_at=self.recorded_at,
            runs_count=0,
            repository_url=event_data.get("repository_url"),
            repos=tuple(event_data.get("repos", [])),
            requires_repos=event_data.get("requires_repos", True),
            tags=TagSet.recorded(event_data.get("tags") or []).values,
            default_eval_id=event_data.get("default_eval_id"),
            package_name=event_data.get("package_name"),
        )
        await self._store.save(self.PROJECTION_NAME, workflow_id, detail.to_dict())
        await self._record_change(
            workflow_id,
            event_data.get("version") or event_data.get("source_digest"),
            DefinitionChangeKind.CREATED,
        )

    # Events stored before the rename (WorkflowTemplateAggregate still applies
    # them), so they reach the read model in production and tests alike (#2265).
    on_workflow_created = on_workflow_template_created

    async def on_workflow_template_updated(self, event_data: dict) -> None:
        """Handle WorkflowTemplateUpdated - rebuild the detail in place (issue #822).

        A reinstall replaces the definition wholesale, so the detail is rebuilt
        from the event exactly as create does. Run history is a property of the
        template, not of the definition, so runs_count and created_at survive.
        """
        workflow_id = event_data.get("workflow_id", "")
        if not workflow_id:
            return

        existing = await self._store.get(self.PROJECTION_NAME, workflow_id)
        await self.on_workflow_template_created(event_data)
        await self._record_change(
            workflow_id,
            event_data.get("version") or event_data.get("source_digest"),
            DefinitionChangeKind.UPDATED,
        )

        if not existing:
            return

        rebuilt = await self._store.get(self.PROJECTION_NAME, workflow_id)
        if not rebuilt:
            return
        rebuilt["runs_count"] = existing.get("runs_count", 0)
        if existing.get("created_at"):
            rebuilt["created_at"] = existing["created_at"]
        await self._store.save(self.PROJECTION_NAME, workflow_id, rebuilt)

    async def on_workflow_execution_started(self, event_data: dict) -> None:
        """Handle WorkflowExecutionStarted - increment runs_count."""
        workflow_id = event_data.get("workflow_id")
        if not workflow_id:
            return

        existing = await self._store.get(self.PROJECTION_NAME, workflow_id)
        if existing:
            existing["runs_count"] = existing.get("runs_count", 0) + 1
            await self._store.save(self.PROJECTION_NAME, workflow_id, existing)

    async def on_workflow_default_eval_set(self, event_data: WorkflowDefaultEvalSetEvent) -> None:
        """Handle WorkflowDefaultEvalSet (#967)."""
        event = WorkflowDefaultEvalSetEvent.model_validate(event_data)
        existing = await self._store.get(self.PROJECTION_NAME, event.workflow_id)
        if existing:
            existing["default_eval_id"] = event.eval_id
            await self._store.save(self.PROJECTION_NAME, event.workflow_id, existing)

    async def on_workflow_tags_added(self, event_data: WorkflowTagsAddedEvent) -> None:
        """Handle WorkflowTagsAdded (#967)."""
        event = WorkflowTagsAddedEvent.model_validate(event_data)
        await self._edit_tags(event.workflow_id, event.tags, added=True)

    async def on_workflow_tags_removed(self, event_data: WorkflowTagsRemovedEvent) -> None:
        """Handle WorkflowTagsRemoved (#967)."""
        event = WorkflowTagsRemovedEvent.model_validate(event_data)
        await self._edit_tags(event.workflow_id, event.tags, added=False)

    async def _edit_tags(self, workflow_id: str, tags: list[str], *, added: bool) -> None:
        if not workflow_id:
            return

        existing = await self._store.get(self.PROJECTION_NAME, workflow_id)
        if existing:
            existing["tags"] = replay_tag_edit(existing.get("tags") or [], tags, added=added)
            await self._store.save(self.PROJECTION_NAME, workflow_id, existing)

    async def on_workflow_phase_updated(self, event_data: dict) -> None:
        """Handle WorkflowPhaseUpdated event - update phase prompt and config."""
        workflow_id = event_data.get("workflow_id", "")
        phase_id = event_data.get("phase_id", "")
        if not workflow_id or not phase_id:
            return

        existing = await self._store.get(self.PROJECTION_NAME, workflow_id)
        if not existing:
            return

        # Update the matching phase in the phases list
        phase = _find_phase(existing.get("phases", []), phase_id)
        if phase is not None:
            _apply_phase_fields(phase, event_data)

        await self._store.save(self.PROJECTION_NAME, workflow_id, existing)
        await self._record_change(workflow_id, None, DefinitionChangeKind.PHASE_UPDATED)

    async def get_by_id(self, workflow_id: str) -> WorkflowDetail | None:
        """Get a workflow template by ID."""
        data = await self._store.get(self.PROJECTION_NAME, workflow_id)
        if data:
            return WorkflowDetail.from_dict(data)
        return None
