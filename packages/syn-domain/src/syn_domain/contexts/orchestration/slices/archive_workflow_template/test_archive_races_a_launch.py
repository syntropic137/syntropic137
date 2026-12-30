"""An archive cannot win against an execution the read model has not seen (#1588).

The archive guard used to ask the execution projection, which lags the store:
an execution that had started but was not yet projected was invisible, and
prune archived its template under it. These tests drive the handler with an
execution projection that is ALWAYS empty, so every refusal below comes from
the template's stream and the execution aggregates, never from a read model.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from event_sourcing import ConcurrencyConflictError

from syn_domain.contexts.orchestration._shared.template_launch import (
    LAUNCH_BACKSTOP,
    TemplateArchivedError,
    TemplateLaunches,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.value_objects import (
    PhaseDefinition,
    WorkflowClassification,
    WorkflowType,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.WorkflowTemplateAggregate import (
    WorkflowTemplateAggregate,
)
from syn_domain.contexts.orchestration.domain.commands.ArchiveWorkflowTemplateCommand import (
    ArchiveWorkflowTemplateCommand,
)
from syn_domain.contexts.orchestration.domain.commands.CreateWorkflowTemplateCommand import (
    CreateWorkflowTemplateCommand,
)
from syn_domain.contexts.orchestration.slices.archive_workflow_template.ArchiveWorkflowTemplateHandler import (
    ArchiveWorkflowTemplateHandler,
)

WF = "wf-race"


class VersionedRepository:
    """A template store that refuses a save made against a stale version, as the event store does."""

    def __init__(self, template: WorkflowTemplateAggregate) -> None:
        self._committed = template
        self._loaded_at: dict[int, int] = {}

    async def get_by_id(self, aggregate_id: str) -> WorkflowTemplateAggregate | None:
        loaded = copy.deepcopy(self._committed)
        self._loaded_at[id(loaded)] = loaded.version
        return loaded

    async def save(self, aggregate: WorkflowTemplateAggregate) -> None:
        expected = self._loaded_at[id(aggregate)]
        if expected != self._committed.version:
            raise ConcurrencyConflictError(expected, self._committed.version)
        aggregate.mark_events_as_committed()
        self._committed = copy.deepcopy(aggregate)
        self._loaded_at[id(aggregate)] = aggregate.version

    def current(self) -> WorkflowTemplateAggregate:
        return self._committed


@dataclass(frozen=True)
class _Execution:
    status: str
    workflow_execution_id: str = ""


class Executions:
    """Execution streams by id. ``on_read`` runs while the archive is mid-decision."""

    def __init__(self, streams: dict[str, str] | None = None) -> None:
        self.streams = streams or {}
        self.on_read: list[object] = []

    async def get_by_id(self, aggregate_id: str) -> _Execution | None:
        for hook in self.on_read:
            await hook()  # type: ignore[operator]
        self.on_read.clear()
        status = self.streams.get(aggregate_id)
        return None if status is None else _Execution(status=status)


class NeverProjected:
    """The execution projection before the subscription has caught up: empty."""

    async def get_by_workflow_id(self, workflow_id: str) -> list[_Execution]:
        return []


def _template() -> WorkflowTemplateAggregate:
    aggregate = WorkflowTemplateAggregate()
    aggregate._handle_command(
        CreateWorkflowTemplateCommand(
            aggregate_id=WF,
            name="Race",
            workflow_type=WorkflowType.RESEARCH,
            classification=WorkflowClassification.SIMPLE,
            repository_url="https://github.com/test/repo",
            repository_ref="main",
            phases=[
                PhaseDefinition(phase_id="p1", name="P1", order=1, prompt_template="Do the work.")
            ],
        )
    )
    aggregate.mark_events_as_committed()
    return aggregate


def _archive(repo: VersionedRepository, executions: Executions) -> ArchiveWorkflowTemplateHandler:
    return ArchiveWorkflowTemplateHandler(
        repository=repo,  # type: ignore[arg-type]
        execution_projection=NeverProjected(),
        executions=executions,
    )


async def _launched(*execution_ids: str) -> VersionedRepository:
    repo = VersionedRepository(_template())
    for execution_id in execution_ids:
        await TemplateLaunches(repo).record(WF, execution_id)  # type: ignore[arg-type]
    return repo


@pytest.mark.unit
class TestArchiveAgainstUnprojectedExecutions:
    async def test_a_running_execution_not_yet_projected_blocks_the_archive(self) -> None:
        repo = await _launched("exec-1")
        result = await _archive(repo, Executions({"exec-1": "running"})).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and not result.success
        assert "1 active execution" in (result.error or "")
        assert not repo.current().is_archived

    async def test_a_launch_whose_execution_stream_is_not_written_yet_blocks_the_archive(
        self,
    ) -> None:
        repo = await _launched("exec-1")
        result = await _archive(repo, Executions()).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and not result.success
        assert not repo.current().is_archived

    async def test_finished_executions_do_not_block(self) -> None:
        repo = await _launched("exec-1", "exec-2")
        executions = Executions({"exec-1": "completed", "exec-2": "failed"})
        result = await _archive(repo, executions).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and result.success
        assert repo.current().is_archived

    async def test_a_launch_that_never_started_stops_blocking_after_the_backstop(self) -> None:
        repo = await _launched("exec-1")
        repo.current()._launches["exec-1"] = datetime.now(UTC) - LAUNCH_BACKSTOP * 2
        result = await _archive(repo, Executions()).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and result.success


@pytest.mark.unit
class TestLaunchAndArchiveShareOneStream:
    async def test_a_launch_recorded_mid_archive_makes_the_archive_conflict(self) -> None:
        repo = await _launched("exec-done")
        executions = Executions({"exec-done": "completed"})

        async def a_launch_lands() -> None:
            await TemplateLaunches(repo).record(WF, "exec-new")  # type: ignore[arg-type]

        executions.on_read.append(a_launch_lands)
        result = await _archive(repo, executions).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )

        assert result is not None and not result.success
        assert "launched while archiving" in (result.error or "")
        assert not repo.current().is_archived
        assert "exec-new" in repo.current().launches

    async def test_a_launch_after_the_archive_is_refused(self) -> None:
        repo = await _launched()
        result = await _archive(repo, Executions()).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and result.success
        with pytest.raises(TemplateArchivedError, match="archived"):
            await TemplateLaunches(repo).record(WF, "exec-late")  # type: ignore[arg-type]

    async def test_a_retry_after_the_backstop_renews_the_claim_and_blocks_the_archive(
        self,
    ) -> None:
        # The first dispatch recorded the launch and died before the execution
        # stream was written; the backstop has passed, so it no longer counts.
        repo = await _launched("exec-1")
        repo.current()._launches["exec-1"] = datetime.now(UTC) - LAUNCH_BACKSTOP * 2
        version = repo.current().version
        # A retry of the same id is about to start it: it must write again.
        await TemplateLaunches(repo).record(WF, "exec-1")  # type: ignore[arg-type]
        assert repo.current().version == version + 1
        result = await _archive(repo, Executions()).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and not result.success
        assert not repo.current().is_archived

    async def test_an_archive_racing_a_retry_conflicts(self) -> None:
        repo = await _launched("exec-1")
        repo.current()._launches["exec-1"] = datetime.now(UTC) - LAUNCH_BACKSTOP * 2
        executions = Executions()

        async def the_retry_lands() -> None:
            await TemplateLaunches(repo).record(WF, "exec-1")  # type: ignore[arg-type]

        executions.on_read.append(the_retry_lands)
        result = await _archive(repo, executions).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and not result.success
        assert "launched while archiving" in (result.error or "")
        assert not repo.current().is_archived


class _Projected:
    """A projection that lists one running execution once it has caught up."""

    def __init__(self) -> None:
        self.caught_up = False

    async def get_by_workflow_id(self, workflow_id: str) -> list[_Execution]:
        if not self.caught_up:
            return []
        return [_Execution(status="running", workflow_execution_id="exec-legacy")]


class _Barrier:
    def __init__(self, projection: _Projected, *, catches_up: bool) -> None:
        self._projection = projection
        self._catches_up = catches_up

    async def projected_through_head(self) -> bool:
        self._projection.caught_up = self._catches_up
        return self._catches_up


@pytest.mark.unit
class TestAnExecutionStartedBeforeLaunchesWereRecorded:
    """Rollout: a pre-#1588 start has no launch record, only a (lagging) projection row."""

    @staticmethod
    def _handler(repo: VersionedRepository, *, catches_up: bool) -> ArchiveWorkflowTemplateHandler:
        projection = _Projected()
        return ArchiveWorkflowTemplateHandler(
            repository=repo,  # type: ignore[arg-type]
            execution_projection=projection,
            executions=Executions({"exec-legacy": "running"}),
            projection_barrier=_Barrier(projection, catches_up=catches_up),
        )

    async def test_an_unprojected_legacy_execution_refuses_the_archive(self) -> None:
        repo = await _launched()
        result = await self._handler(repo, catches_up=False).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and not result.success
        assert "still being projected" in (result.error or "")
        assert not repo.current().is_archived

    async def test_once_projected_the_legacy_execution_blocks_the_archive(self) -> None:
        repo = await _launched()
        result = await self._handler(repo, catches_up=True).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and not result.success
        assert "1 active execution" in (result.error or "")
        assert not repo.current().is_archived


@pytest.mark.unit
class TestTheExecuteHandlerRecordsTheLaunch:
    """The consumer of ``TemplateLaunches``: a launch reaches the template's stream."""

    @staticmethod
    def _handler(repo: VersionedRepository) -> tuple[object, AsyncMock]:
        from syn_domain.contexts.orchestration.slices.execute_workflow.ExecuteWorkflowHandler import (
            ExecuteWorkflowHandler,
        )

        processor = AsyncMock()
        handler = ExecuteWorkflowHandler(
            processor=processor,
            workflow_repository=repo,  # type: ignore[arg-type]
            launches=TemplateLaunches(repo),  # type: ignore[arg-type]
        )
        return handler, processor.run

    @staticmethod
    def _command() -> object:
        from syn_domain.contexts.orchestration.domain.commands.ExecuteWorkflowCommand import (
            ExecuteWorkflowCommand,
        )

        return ExecuteWorkflowCommand(aggregate_id=WF, execution_id="exec-abc123")

    async def test_the_launch_is_on_the_template_stream_before_the_run(self) -> None:
        repo = await _launched()
        handler, run = self._handler(repo)

        async def run_sees_the_launch(**_: object) -> None:
            assert "exec-abc123" in repo.current().launches

        run.side_effect = run_sees_the_launch
        await handler.handle(self._command())  # type: ignore[attr-defined]
        run.assert_awaited_once()

    async def test_an_archived_template_never_reaches_the_processor(self) -> None:
        repo = await _launched()
        await _archive(repo, Executions()).handle(ArchiveWorkflowTemplateCommand(workflow_id=WF))
        handler, run = self._handler(repo)
        with pytest.raises(TemplateArchivedError):
            await handler.handle(self._command())  # type: ignore[attr-defined]
        run.assert_not_awaited()


@dataclass(frozen=True)
class _NothingInherited:
    inherited_phases: tuple[()] = ()


@dataclass
class _ResumeStart:
    """The fields of a StartResumeCommand the handler reads before the run."""

    aggregate_id: str = "exec-child"
    workflow_id: str = WF
    source_commits: tuple[()] = ()
    pinned_phases: tuple[()] = ()
    resumed_from: _NothingInherited = field(default_factory=_NothingInherited)
    continuation_candidates: tuple[()] = ()
    remote_branches: list[object] | None = None


@pytest.mark.unit
class TestAResumedChildIsALaunch:
    """A terminal parent's resume starts a child; archive must see it unprojected."""

    @staticmethod
    def _handler(repo: VersionedRepository) -> tuple[object, AsyncMock]:
        from syn_domain.contexts.orchestration.slices.start_resume import StartResumeHandler

        processor = AsyncMock()
        no_child_yet = AsyncMock()
        no_child_yet.get_by_id.return_value = None
        handler = StartResumeHandler(
            processor,
            no_child_yet,
            launches=TemplateLaunches(repo),  # type: ignore[arg-type]
        )
        handler._command_for = AsyncMock(return_value=_ResumeStart())  # type: ignore[method-assign]
        return handler, processor.run_resume

    async def test_an_unprojected_running_child_blocks_the_archive(self) -> None:
        repo = await _launched("exec-parent")
        handler, run_resume = self._handler(repo)
        outcomes: list[object] = []

        async def archive_while_the_child_runs(*_: object, **__: object) -> None:
            # Parent finished; the child's stream is written and running, and
            # the projection (NeverProjected) has seen neither.
            executions = Executions({"exec-parent": "failed", "exec-child": "running"})
            outcomes.append(
                await _archive(repo, executions).handle(
                    ArchiveWorkflowTemplateCommand(workflow_id=WF)
                )
            )

        run_resume.side_effect = archive_while_the_child_runs
        await handler.handle("exec-parent")  # type: ignore[attr-defined]

        run_resume.assert_awaited_once()
        assert "exec-child" in repo.current().launches
        result = outcomes[0]
        assert result is not None and not result.success  # type: ignore[attr-defined]
        assert not repo.current().is_archived

    async def test_an_archived_template_never_starts_the_child(self) -> None:
        repo = await _launched()
        await _archive(repo, Executions()).handle(ArchiveWorkflowTemplateCommand(workflow_id=WF))
        handler, run_resume = self._handler(repo)
        with pytest.raises(TemplateArchivedError):
            await handler.handle("exec-parent")  # type: ignore[attr-defined]
        run_resume.assert_not_awaited()


@pytest.mark.unit
class TestALaunchIsHeldUntilItsStartHasAnOutcome:
    """#1635: a launch's active window ends with the start's outcome, not a clock."""

    @staticmethod
    def _handler(repo: VersionedRepository) -> tuple[object, AsyncMock]:
        return TestTheExecuteHandlerRecordsTheLaunch._handler(repo)

    @staticmethod
    def _command() -> object:
        return TestTheExecuteHandlerRecordsTheLaunch._command()

    async def test_a_start_slower_than_the_old_grace_still_blocks_the_archive(self) -> None:
        repo = await _launched()
        handler, run = self._handler(repo)
        outcomes: list[object] = []

        async def archive_while_the_start_resolves_commits(**_: object) -> None:
            # Eleven minutes into the start, and its stream is still not open.
            repo.current()._launches["exec-abc123"] = datetime.now(UTC) - timedelta(minutes=11)
            outcomes.append(
                await _archive(repo, Executions()).handle(
                    ArchiveWorkflowTemplateCommand(workflow_id=WF)
                )
            )

        run.side_effect = archive_while_the_start_resolves_commits
        await handler.handle(self._command())  # type: ignore[attr-defined]

        result = outcomes[0]
        assert result is not None and not result.success  # type: ignore[attr-defined]
        assert "1 active execution" in (result.error or "")  # type: ignore[attr-defined]
        assert not repo.current().is_archived

    async def test_a_start_that_fails_before_its_stream_opens_releases_the_archive(
        self,
    ) -> None:
        repo = await _launched()
        handler, run = self._handler(repo)
        run.side_effect = RuntimeError("GitHub unavailable while resolving commits")

        with pytest.raises(RuntimeError, match="GitHub unavailable"):
            await handler.handle(self._command())  # type: ignore[attr-defined]

        assert "exec-abc123" in repo.current().abandoned_launches
        result = await _archive(repo, Executions()).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and result.success
        assert repo.current().is_archived

    async def test_an_abandoned_launch_whose_stream_did_open_is_judged_by_its_status(
        self,
    ) -> None:
        repo = await _launched()
        handler, run = self._handler(repo)
        run.side_effect = RuntimeError("failed after the start was durable")
        with pytest.raises(RuntimeError):
            await handler.handle(self._command())  # type: ignore[attr-defined]

        result = await _archive(repo, Executions({"exec-abc123": "running"})).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and not result.success
        assert not repo.current().is_archived

    async def test_a_retry_after_an_abandoned_start_blocks_the_archive_again(self) -> None:
        repo = await _launched("exec-1")
        template = await repo.get_by_id(WF)
        assert template is not None
        template.record_launch_abandoned("exec-1", template.launches["exec-1"], datetime.now(UTC))
        await repo.save(template)

        await TemplateLaunches(repo).record(WF, "exec-1")  # type: ignore[arg-type]

        assert "exec-1" not in repo.current().abandoned_launches
        result = await _archive(repo, Executions()).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and not result.success

    async def test_a_lost_abandon_write_never_masks_the_start_error(self) -> None:
        repo = await _launched()
        handler, run = self._handler(repo)

        async def fail_and_lose_the_store(**_: object) -> None:
            async def store_down(_aggregate: object) -> None:
                raise ConnectionError("event store unreachable")

            repo.save = store_down  # type: ignore[method-assign]
            raise RuntimeError("the start's own failure")

        run.side_effect = fail_and_lose_the_store
        with pytest.raises(RuntimeError, match="the start's own failure"):
            await handler.handle(self._command())  # type: ignore[attr-defined]
        # Nothing was recorded, so only the backstop releases it.
        assert "exec-abc123" not in repo.current().abandoned_launches

    async def test_a_process_that_died_mid_start_is_released_by_the_backstop(self) -> None:
        # Launch recorded, then nothing: no stream, no abandoned outcome.
        repo = await _launched("exec-1")
        repo.current()._launches["exec-1"] = (
            datetime.now(UTC) - LAUNCH_BACKSTOP - timedelta(minutes=1)
        )
        result = await _archive(repo, Executions()).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and result.success

    async def test_a_resumed_child_whose_start_fails_releases_the_archive(self) -> None:
        repo = await _launched()
        handler, run_resume = TestAResumedChildIsALaunch._handler(repo)
        run_resume.side_effect = RuntimeError("inheritance unreadable")

        with pytest.raises(RuntimeError, match="inheritance unreadable"):
            await handler.handle("exec-parent")  # type: ignore[attr-defined]

        assert "exec-child" in repo.current().abandoned_launches
        result = await _archive(repo, Executions()).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and result.success

    async def test_one_failed_start_never_releases_a_concurrent_start_of_the_same_id(
        self,
    ) -> None:
        repo = await _launched()
        handler, run = self._handler(repo)

        async def a_second_dispatch_renews_then_this_one_fails(**_: object) -> None:
            await TemplateLaunches(repo).record(WF, "exec-abc123")  # type: ignore[arg-type]
            raise RuntimeError("this start failed; the other is still opening")

        run.side_effect = a_second_dispatch_renews_then_this_one_fails
        with pytest.raises(RuntimeError):
            await handler.handle(self._command())  # type: ignore[attr-defined]

        assert "exec-abc123" not in repo.current().abandoned_launches
        result = await _archive(repo, Executions()).handle(
            ArchiveWorkflowTemplateCommand(workflow_id=WF)
        )
        assert result is not None and not result.success

    async def test_a_retry_that_fails_never_releases_an_earlier_start_still_opening(
        self,
    ) -> None:
        repo = await _launched()
        first, first_run = self._handler(repo)
        retry, retry_run = self._handler(repo)
        retry_run.side_effect = RuntimeError("the retry failed; the first is still opening")
        outcomes: list[object] = []

        async def a_retry_fails_while_this_start_resolves_commits(**_: object) -> None:
            with pytest.raises(RuntimeError, match="the retry failed"):
                await retry.handle(self._command())  # type: ignore[attr-defined]
            outcomes.append(
                await _archive(repo, Executions()).handle(
                    ArchiveWorkflowTemplateCommand(workflow_id=WF)
                )
            )

        first_run.side_effect = a_retry_fails_while_this_start_resolves_commits
        await first.handle(self._command())  # type: ignore[attr-defined]

        assert "exec-abc123" not in repo.current().abandoned_launches
        result = outcomes[0]
        assert result is not None and not result.success  # type: ignore[attr-defined]
        assert not repo.current().is_archived
