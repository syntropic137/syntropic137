"""Orchestration bounded context - workflow execution and workspace management.

Public API for cross-context consumers (ADR-062). Import from here, not from
internal subpackages (slices/, domain/aggregate_*/, etc.).

Usage:
    from syn_domain.contexts.orchestration import (
        WorkspaceAggregate,
        WorkflowExecutionAggregate,
        CreateWorkspaceCommand,
        ExecuteWorkflowCommand,
    )
"""

from syn_domain.contexts.orchestration._shared.antigravity_phase import (
    UnsupportedOnAntigravityError,
    require_antigravity_can_honour,
)
from syn_domain.contexts.orchestration._shared.claude_plugin_errors import (
    ClaudePluginError,
    ClaudePluginInvalidName,
    ClaudePluginInvalidPath,
    ClaudePluginLockedHashMismatch,
    ClaudePluginManifestInvalid,
    ClaudePluginManifestMissing,
    ClaudePluginNotRegistered,
    ClaudePluginVersionHashMismatch,
)
from syn_domain.contexts.orchestration._shared.claude_plugin_ref import (
    ClaudePluginRef,
)
from syn_domain.contexts.orchestration._shared.command_phase import (
    COMMAND_TAIL_BYTES,
    BoundedCommandResult,
    CommandStep,
    CommandTerminal,
    InconsistentPhaseKindError,
    PhaseKind,
)
from syn_domain.contexts.orchestration._shared.content_pin import content_pin_is_satisfied
from syn_domain.contexts.orchestration._shared.eval_admission import (
    EvalUnavailableError,
    launch_eval_for,
    open_eval,
)
from syn_domain.contexts.orchestration._shared.eval_choice import (
    EvalChoice,
    LaunchEval,
    RepositoryOutsideBaselineError,
)
from syn_domain.contexts.orchestration._shared.eval_membership_edit import (
    EvalMembershipResult,
)
from syn_domain.contexts.orchestration._shared.event_epoch import ORCHESTRATION_EVENT_EPOCH
from syn_domain.contexts.orchestration._shared.execution_list_reads import ExecutionListReads
from syn_domain.contexts.orchestration._shared.file_transfer import (
    FileRefusal,
    FilesRefusedError,
)
from syn_domain.contexts.orchestration._shared.offered_providers import (
    ProviderNotOfferedError,
    require_offered_provider,
    require_offered_providers,
    require_runnable_phases,
)
from syn_domain.contexts.orchestration._shared.repository_baseline import BaselineRequest
from syn_domain.contexts.orchestration._shared.required_recipes import (
    require_recipe,
    require_recipes,
)
from syn_domain.contexts.orchestration._shared.resolved_claude_plugin import (
    ResolvedClaudePlugin,
)
from syn_domain.contexts.orchestration._shared.resolved_skill import (
    ResolvedSkill,
)
from syn_domain.contexts.orchestration._shared.retired_phase_fields import (
    RETIRED_PHASE_FIELDS,
)
from syn_domain.contexts.orchestration._shared.skill_errors import (
    SkillError,
    SkillInvalidName,
    SkillLockedHashMismatch,
    SkillNotRegistered,
)
from syn_domain.contexts.orchestration._shared.skill_ref import (
    SkillRef,
)
from syn_domain.contexts.orchestration._shared.start_record import StartStatus, read_start_record
from syn_domain.contexts.orchestration._shared.start_todo import OWED_STATUSES
from syn_domain.contexts.orchestration._shared.tags import (
    InvalidTagsError,
    TagSet,
)
from syn_domain.contexts.orchestration._shared.template_launch import (
    TemplateLaunches,
)
from syn_domain.contexts.orchestration._shared.workflow_definition import (
    PHASE_ID_PATTERN,
    RESERVED_INPUT_NAMES,
    FallbackAgentYamlDefinition,
    WorkflowDefinition,
    is_phase_id,
    validate_workflow_yaml,
)
from syn_domain.contexts.orchestration._shared.WorkflowValueObjects import (
    PhaseDefinition,
    PhaseExecutionType,
    UnservableRecipeError,
    UnsupportedExecutionTypeError,
    WorkflowClassification,
    WorkflowType,
    require_supported_execution_type,
)
from syn_domain.contexts.orchestration._shared.workspace_credential_policy import (
    HOST_CREDENTIALS,
    NO_CREDENTIALS,
    CredentialFreePhaseRefusedError,
    HostCredentials,
    NoCredentials,
    WorkspaceCredentialPolicy,
)
from syn_domain.contexts.orchestration._shared.workspace_resources import (
    WorkspaceMemoryOverCapError,
    WorkspacePidsOverCapError,
    WorkspaceResourceRequest,
    deployment_memory_ceiling_mb,
    deployment_pids_ceiling,
    require_memory_within_cap,
    require_phases_within_cap,
    require_pids_within_cap,
    stored_resource_request,
)
from syn_domain.contexts.orchestration._shared.yaml_to_command import (
    build_command_from_definition,
)
from syn_domain.contexts.orchestration.domain import (
    HandlerResult,
    WorkflowExecutionAggregate,
    WorkflowTemplateAggregate,
    WorkspaceAggregate,
)
from syn_domain.contexts.orchestration.domain.aggregate_eval import (
    EvalId,
    EvalRunNotMemberError,
    Goal,
    Verdict,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution.commands import (
    FailExecutionCommand,
    InterruptExecutionCommand,
    ResumeExecutionCommand,
    WithdrawResumeCommand,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution.eval_membership import (
    AssociationKind,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution.ImageManifestValueObjects import (
    IMAGE_MANIFEST_FILE,
    IMAGE_MANIFEST_ROOT,
    ImageManifestContent,
    ImageManifestReading,
    ImageManifestState,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution.legacy_event_shapes import (
    replays_generic,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution.resume_start import (
    phases_the_resume_runs,
    refuse_resume_start,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
    DelegationAttempt,
    DelegationFailure,
    DelegationFailureReason,
    EvalBaselinePin,
    ExecutablePhase,
    ExecutionStatus,
    FailureClassification,
    PhaseUsage,
    QuarantinedRef,
    ReportedFailureReason,
    ReviewVerdict,
    SideEffectStatus,
    SourceCommit,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution.WorkflowExecutionAggregate import (
    AgentExecutionCompletedCommand,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution_request import (
    ExecutionAlreadyRequestedError,
    ExecutionRequestAggregate,
    execution_id_for_key,
    execution_request_id,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.errors import (
    WorkflowTemplateConflictError,
    WorkflowTemplateDigestMismatchError,
    WorkflowTemplateProvenanceStrippedError,
    WorkflowTemplateVersionAlreadyInstalledError,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.required_inputs import (
    TASK_PLACEHOLDER,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.value_objects import (
    InputDeclaration,
    require_consistent_phase_kind,
    require_servable_recipe,
)
from syn_domain.contexts.orchestration.domain.aggregate_workspace.value_objects import (
    ExecutionResult,
    ImageManifest,
    IsolationConfig,
    IsolationRuntime,
    SecurityPolicy,
    SidecarConfig,
    WorkspaceDeleteFallback,
    WorkspaceUsage,
)
from syn_domain.contexts.orchestration.domain.commands import (
    AddExecutionTagsCommand,
    AddWorkflowTagsCommand,
    ArchiveWorkflowTemplateCommand,
    AttachExecutionToEvalCommand,
    CreateWorkflowTemplateCommand,
    CreateWorkspaceCommand,
    DetachExecutionFromEvalCommand,
    ExecuteCommandCommand,
    ExecuteWorkflowCommand,
    InjectTokensCommand,
    RemoveExecutionTagsCommand,
    RemoveWorkflowTagsCommand,
    SetWorkflowDefaultEvalCommand,
    TerminateWorkspaceCommand,
    UpdatePhasePromptCommand,
    UpdateWorkflowTemplateCommand,
)
from syn_domain.contexts.orchestration.domain.commands.RecordEvalRunScoreCommand import (
    RecordEvalRunScoreCommand,
)
from syn_domain.contexts.orchestration.domain.commands.RequestExecutionCommand import (
    RequestExecutionCommand,
)
from syn_domain.contexts.orchestration.domain.commands.WithdrawExecutionRequestCommand import (
    WithdrawExecutionRequestCommand,
)
from syn_domain.contexts.orchestration.domain.events.ExecutionRequestedEvent import (
    ExecutionRequestedEvent,
)
from syn_domain.contexts.orchestration.domain.events.ExecutionRequestWithdrawnEvent import (
    ExecutionRequestWithdrawnEvent,
)
from syn_domain.contexts.orchestration.domain.events.ExecutionResumedEvent import (
    ExecutionResumedEvent,
)
from syn_domain.contexts.orchestration.domain.events.ExecutionResumeWithdrawnEvent import (
    ExecutionResumeWithdrawnEvent,
)
from syn_domain.contexts.orchestration.domain.events.WorkflowExecutionStartedEvent import (
    WorkflowExecutionStartedEvent,
)
from syn_domain.contexts.orchestration.domain.read_models.eval_set_comparison import (
    compare_pair,
)
from syn_domain.contexts.orchestration.domain.read_models.eval_sets import (
    TaggedEval,
    roster_of,
    summarize_case,
    summarize_eval_set,
)
from syn_domain.contexts.orchestration.domain.read_models.eval_trials import (
    DeclaredModel,
    EvalTag,
    TrialExclusion,
    TrialOutcome,
    classify_trial,
    declared_model_tags,
    declared_models_of,
    models_digest,
)
from syn_domain.contexts.orchestration.domain.read_models.phase_plan import PlannedPhase
from syn_domain.contexts.orchestration.domain.read_models.phase_progress import PhaseProgress
from syn_domain.contexts.orchestration.domain.read_models.workflow_definition_changes import (
    DefinitionChangeKind,
)
from syn_domain.contexts.orchestration.domain.read_models.workflow_execution_detail import (
    PhaseExecutionDetail,
)
from syn_domain.contexts.orchestration.slices.archive_eval.ArchiveEvalHandler import (
    ArchiveEvalHandler,
)
from syn_domain.contexts.orchestration.slices.archive_workflow_template.ArchiveWorkflowTemplateHandler import (
    ArchiveWorkflowTemplateHandler,
)
from syn_domain.contexts.orchestration.slices.attach_execution_to_eval import (
    AttachExecutionToEvalHandler,
)
from syn_domain.contexts.orchestration.slices.create_eval.CreateEvalHandler import (
    CreateEvalHandler,
)
from syn_domain.contexts.orchestration.slices.create_workflow_template.CreateWorkflowTemplateHandler import (
    CreateWorkflowTemplateHandler,
)
from syn_domain.contexts.orchestration.slices.detach_execution_from_eval import (
    DetachExecutionFromEvalHandler,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.agent_launch import AgentLaunch
from syn_domain.contexts.orchestration.slices.execute_workflow.agent_launch_observation import (
    AGENT_LAUNCH_MARKER,
    announce_as,
    mint_wrapper_name,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.busy_upstream import (
    AttemptClock,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.cancelled_work_record import (
    CancelledWorkLedger,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.errors import (
    CredentialRenewalFailedError,
    DuplicateExecutionError,
    ProvisionStep,
    ProvisionStepTimeoutError,
    UnsupportedToolPolicyForProviderError,
    WorkflowNotFoundError,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.EventStreamProcessor import (
    SKILL_TOOL_NAME,
    StreamResult,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.ExecuteWorkflowHandler import (
    ExecuteWorkflowHandler,
    validate_phase_declarations,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.execution_journal import (
    ExecutionJournal,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.handlers.AgentExecutionHandler import (
    AgentExecutionResult,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.orphaned_workspace import (
    TERMINAL_EXECUTION_STATUSES,
    HostWorkspaceGit,
    OrphanedWorkspace,
    OwnerExecution,
    ReclaimableDir,
    RemoteRefs,
    Retained,
    RetainedReason,
    StaleWorkspaceDir,
    WorkspaceDirRemover,
    guard_orphaned_workspace,
    guard_stale_workspace_dir,
    judge_owner,
    remove_reclaimed_dir,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.phase_verdict import (
    AgentVerdict,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.resume_handoff import (
    InheritanceUnavailableError,
    inherited_outputs,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.retained_workspace_record import (
    RetainedWorkspaceRecorder,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.stranded_salvage import (
    SalvagedPhase,
    salvage_stranded_phase,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.SubagentTracker import (
    SubagentTracker,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.TokenAccumulator import (
    TokenAccumulator,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.WorkflowExecutionProcessor import (
    WorkflowExecutionProcessor,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.workspace_prompt import (
    render_workspace_prompt,
)
from syn_domain.contexts.orchestration.slices.execution_cost.query_service import (
    ExecutionCostQueryService,
)
from syn_domain.contexts.orchestration.slices.failure_streak import TriggerDispatchStreakCheck
from syn_domain.contexts.orchestration.slices.manage_global_claude_plugins import (
    GlobalClaudePluginEntry,
    GlobalClaudePluginNotFoundError,
)
from syn_domain.contexts.orchestration.slices.notify_quarantine import (
    PullRequestCommenter,
    QuarantineNoticeProcessManager,
)
from syn_domain.contexts.orchestration.slices.phase_profiles import (
    Percentiles,
    PhaseProfileQueryService,
    PhaseProfiles,
)
from syn_domain.contexts.orchestration.slices.record_eval_run_score import (
    RecordEvalRunScoreHandler,
)
from syn_domain.contexts.orchestration.slices.set_workflow_default_eval import (
    SetWorkflowDefaultEvalHandler,
)
from syn_domain.contexts.orchestration.slices.shipped_metrics import (
    SHIPPED_WINDOW_DAYS,
    CommitShipped,
    CreatedPullRequest,
    ExecutionAttribution,
    PullRequestMerged,
    PullRequestOpened,
    ShippedCountTile,
    ShippedDayRow,
    ShippedLedger,
    ShippedMetrics,
    ShippedMetricsQueryService,
    ShippedRecorder,
    created_pull_requests,
    is_gh_pr_create,
    repository_key,
    utc_day,
)
from syn_domain.contexts.orchestration.slices.show_claude_plugin import (
    ClaudePluginNotFoundError,
)
from syn_domain.contexts.orchestration.slices.start_execution_request import (
    ExecutionRequestStarter,
    ExecutionRequestStartProcessManager,
    ExecutionRequestStartRecord,
)
from syn_domain.contexts.orchestration.slices.start_resume import (
    MAX_START_ATTEMPTS,
    ResumeStarter,
    ResumeStartProcessManager,
    ResumeStartRecord,
    ResumeStartStatus,
    StartResumeHandler,
    read_record,
)
from syn_domain.contexts.orchestration.slices.tag_execution import (
    AddExecutionTagsHandler,
    RemoveExecutionTagsHandler,
)
from syn_domain.contexts.orchestration.slices.tag_workflow import (
    AddWorkflowTagsHandler,
    RemoveWorkflowTagsHandler,
)
from syn_domain.contexts.orchestration.slices.update_eval.UpdateEvalHandler import (
    UpdateEvalHandler,
)
from syn_domain.contexts.orchestration.slices.update_workflow_phase.UpdateWorkflowPhaseHandler import (
    UpdateWorkflowPhaseHandler,
)

__all__ = [
    # Constants
    "AGENT_LAUNCH_MARKER",
    "COMMAND_TAIL_BYTES",
    "HOST_CREDENTIALS",
    "IMAGE_MANIFEST_FILE",
    "IMAGE_MANIFEST_ROOT",
    "MAX_START_ATTEMPTS",
    "NO_CREDENTIALS",
    "ORCHESTRATION_EVENT_EPOCH",
    "OWED_STATUSES",
    "PHASE_ID_PATTERN",
    "RESERVED_INPUT_NAMES",
    "RETIRED_PHASE_FIELDS",
    "SHIPPED_WINDOW_DAYS",
    "SKILL_TOOL_NAME",
    "TASK_PLACEHOLDER",
    "TERMINAL_EXECUTION_STATUSES",
    # Tag edits after creation (#967)
    "AddExecutionTagsCommand",
    "AddExecutionTagsHandler",
    "AddWorkflowTagsCommand",
    "AddWorkflowTagsHandler",
    # Test support types (used by syn_domain.testing)
    "AgentExecutionCompletedCommand",
    "AgentExecutionResult",
    "AgentLaunch",
    # A phase's own verdict on itself - the type of `StreamResult.verdict` (#1256)
    "AgentVerdict",
    "ArchiveEvalHandler",
    # Commands
    "ArchiveWorkflowTemplateCommand",
    # Handlers
    "ArchiveWorkflowTemplateHandler",
    "AssociationKind",
    "AttachExecutionToEvalCommand",
    "AttachExecutionToEvalHandler",
    # The clock a phase's retry budget is measured on (#1303)
    "AttemptClock",
    "BaselineRequest",
    "BoundedCommandResult",
    # Claude plugin types + errors (issue #726)
    "CancelledWorkLedger",
    "ClaudePluginError",
    "ClaudePluginInvalidName",
    "ClaudePluginInvalidPath",
    "ClaudePluginLockedHashMismatch",
    "ClaudePluginManifestInvalid",
    "ClaudePluginManifestMissing",
    "ClaudePluginNotFoundError",
    "ClaudePluginNotRegistered",
    "ClaudePluginRef",
    "ClaudePluginVersionHashMismatch",
    "CommandStep",
    "CommandTerminal",
    "CommitShipped",
    "CreateEvalHandler",
    "CreateWorkflowTemplateCommand",
    "CreateWorkflowTemplateHandler",
    "CreateWorkspaceCommand",
    "CreatedPullRequest",
    "CredentialFreePhaseRefusedError",
    "CredentialRenewalFailedError",
    "DeclaredModel",
    "DefinitionChangeKind",
    "DelegationAttempt",
    "DelegationFailure",
    "DelegationFailureReason",
    "DetachExecutionFromEvalCommand",
    "DetachExecutionFromEvalHandler",
    # Errors
    "DuplicateExecutionError",
    "EvalBaselinePin",
    "EvalChoice",
    "EvalId",
    "EvalMembershipResult",
    "EvalRunNotMemberError",
    "EvalTag",
    "EvalUnavailableError",
    # Value objects - execution
    "ExecutablePhase",
    "ExecuteCommandCommand",
    "ExecuteWorkflowCommand",
    "ExecuteWorkflowHandler",
    "ExecutionAlreadyRequestedError",
    "ExecutionAttribution",
    # Query services
    "ExecutionCostQueryService",
    "ExecutionJournal",
    "ExecutionListReads",
    "ExecutionRequestAggregate",
    "ExecutionRequestStartProcessManager",
    "ExecutionRequestStartRecord",
    "ExecutionRequestStarter",
    "ExecutionRequestWithdrawnEvent",
    "ExecutionRequestedEvent",
    # Value objects - workspace
    "ExecutionResult",
    "ExecutionResumeWithdrawnEvent",
    "ExecutionResumedEvent",
    "ExecutionStatus",
    "FailExecutionCommand",
    "FailureClassification",
    # Value objects - workflow
    "FallbackAgentYamlDefinition",
    "FileRefusal",
    "FilesRefusedError",
    "GlobalClaudePluginEntry",
    "GlobalClaudePluginNotFoundError",
    "Goal",
    # Aggregates
    "HandlerResult",
    "HostCredentials",
    "HostWorkspaceGit",
    "ImageManifest",
    "ImageManifestContent",
    "ImageManifestReading",
    "ImageManifestState",
    "InconsistentPhaseKindError",
    "InheritanceUnavailableError",
    "InjectTokensCommand",
    # Value objects - workflow template
    "InputDeclaration",
    "InterruptExecutionCommand",
    "InvalidTagsError",
    "IsolationConfig",
    "IsolationRuntime",
    "LaunchEval",
    "NoCredentials",
    "OrphanedWorkspace",
    "OwnerExecution",
    "Percentiles",
    "PhaseDefinition",
    "PhaseExecutionDetail",
    "PhaseExecutionType",
    "PhaseKind",
    "PhaseProfileQueryService",
    "PhaseProfiles",
    "PhaseProgress",
    # What a phase spent, as the failure path reports it (#1262)
    "PhaseUsage",
    "PlannedPhase",
    "ProviderNotOfferedError",
    "ProvisionStep",
    "ProvisionStepTimeoutError",
    "PullRequestCommenter",
    "PullRequestMerged",
    "PullRequestOpened",
    "QuarantineNoticeProcessManager",
    "QuarantinedRef",
    "ReclaimableDir",
    "RecordEvalRunScoreCommand",
    "RecordEvalRunScoreHandler",
    "RemoteRefs",
    "RemoveExecutionTagsCommand",
    "RemoveExecutionTagsHandler",
    "RemoveWorkflowTagsCommand",
    "RemoveWorkflowTagsHandler",
    "ReportedFailureReason",
    "RepositoryOutsideBaselineError",
    "RequestExecutionCommand",
    "ResolvedClaudePlugin",
    "ResolvedSkill",
    "ResumeExecutionCommand",
    "ResumeStartProcessManager",
    "ResumeStartRecord",
    "ResumeStartStatus",
    "ResumeStarter",
    "Retained",
    "RetainedReason",
    "RetainedWorkspaceRecorder",
    "ReviewVerdict",
    "SalvagedPhase",
    "SecurityPolicy",
    "SetWorkflowDefaultEvalCommand",
    "SetWorkflowDefaultEvalHandler",
    "ShippedCountTile",
    "ShippedDayRow",
    "ShippedLedger",
    "ShippedMetrics",
    "ShippedMetricsQueryService",
    "ShippedRecorder",
    "SideEffectStatus",
    "SidecarConfig",
    "SkillError",
    "SkillInvalidName",
    "SkillLockedHashMismatch",
    "SkillNotRegistered",
    "SkillRef",
    "SourceCommit",
    "StaleWorkspaceDir",
    "StartResumeHandler",
    "StartStatus",
    "StreamResult",
    "SubagentTracker",
    "TagSet",
    "TaggedEval",
    "TemplateLaunches",
    "TerminateWorkspaceCommand",
    "TokenAccumulator",
    "TrialExclusion",
    "TrialOutcome",
    "TriggerDispatchStreakCheck",
    "UnservableRecipeError",
    "UnsupportedExecutionTypeError",
    "UnsupportedOnAntigravityError",
    "UnsupportedToolPolicyForProviderError",
    "UpdateEvalHandler",
    "UpdatePhasePromptCommand",
    "UpdateWorkflowPhaseHandler",
    "UpdateWorkflowTemplateCommand",
    "Verdict",
    "WithdrawExecutionRequestCommand",
    "WithdrawResumeCommand",
    "WorkflowClassification",
    "WorkflowDefinition",
    "WorkflowExecutionAggregate",
    "WorkflowExecutionProcessor",
    "WorkflowExecutionStartedEvent",
    # Errors
    "WorkflowNotFoundError",
    "WorkflowTemplateAggregate",
    "WorkflowTemplateConflictError",
    "WorkflowTemplateDigestMismatchError",
    "WorkflowTemplateProvenanceStrippedError",
    "WorkflowTemplateVersionAlreadyInstalledError",
    "WorkflowType",
    "WorkspaceAggregate",
    "WorkspaceCredentialPolicy",
    "WorkspaceDeleteFallback",
    "WorkspaceDirRemover",
    "WorkspaceMemoryOverCapError",
    "WorkspacePidsOverCapError",
    "WorkspaceResourceRequest",
    "WorkspaceUsage",
    "announce_as",
    "build_command_from_definition",
    "classify_trial",
    "compare_pair",
    "content_pin_is_satisfied",
    "created_pull_requests",
    "declared_model_tags",
    "declared_models_of",
    "deployment_memory_ceiling_mb",
    "deployment_pids_ceiling",
    "execution_id_for_key",
    "execution_request_id",
    "guard_orphaned_workspace",
    "guard_stale_workspace_dir",
    "inherited_outputs",
    "is_gh_pr_create",
    "is_phase_id",
    "judge_owner",
    "launch_eval_for",
    "mint_wrapper_name",
    "models_digest",
    "open_eval",
    "phases_the_resume_runs",
    "read_record",
    "read_start_record",
    "refuse_resume_start",
    "remove_reclaimed_dir",
    "render_workspace_prompt",
    "replays_generic",
    "repository_key",
    "require_antigravity_can_honour",
    "require_consistent_phase_kind",
    "require_memory_within_cap",
    "require_offered_provider",
    "require_offered_providers",
    "require_phases_within_cap",
    "require_pids_within_cap",
    "require_recipe",
    "require_recipes",
    "require_runnable_phases",
    "require_servable_recipe",
    "require_supported_execution_type",
    "roster_of",
    "salvage_stranded_phase",
    "stored_resource_request",
    "summarize_case",
    "summarize_eval_set",
    "utc_day",
    "validate_phase_declarations",
    "validate_workflow_yaml",
]
