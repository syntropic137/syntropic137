"""Shared, type-safe identifiers for workflow phase agents.

These replace bare string literals ("claude" / "codex") that were
previously compared in many places across the domain, adapter, and API
layers. `StrEnum` members compare equal to their string value, so a loose
``provider: str`` field can still be compared against a member
(``provider == AgentProvider.CODEX``) without changing the field type.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from syn_shared.env_constants import (
    ENV_ANTHROPIC_DEFAULT_FABLE_MODEL,
    ENV_ANTHROPIC_DEFAULT_HAIKU_MODEL,
    ENV_ANTHROPIC_DEFAULT_OPUS_MODEL,
    ENV_ANTHROPIC_DEFAULT_SONNET_MODEL,
    ENV_ANTHROPIC_MODEL,
)


class AgentProvider(StrEnum):
    """A workflow phase's ``agent_config.provider`` value.

    The domain ``provider`` field stays a plain ``str`` (it also accepts
    test-only values like ``"mock"``); these members are the KNOWN production
    providers to compare against, never a bare literal.
    """

    CLAUDE = "claude"
    """Default headless ``claude -p`` docker-exec path."""

    CODEX = "codex"
    """Headless ``codex exec`` docker-exec path (the codex bridge)."""

    ANTIGRAVITY = "antigravity"
    """Headless ``agy`` (Antigravity CLI). A workflow may name it; no execution
    starts on it yet (``NOT_OFFERED_YET`` in the orchestration context)."""

    @property
    def expands_at_imports(self) -> bool:
        """Whether this provider's CLI expands ``@path`` lines in its instruction file.

        Claude Code inlines each ``@/abs/path`` it finds in CLAUDE.md. Codex
        does not: measured on codex-cli 0.160.1 (the version pinned in the
        workspace image), the literal ``@path`` line reaches the model and
        the file it names never does (#1835). A provider that does not expand
        them must be handed the content itself.
        """
        return _EXPANDS_AT_IMPORTS[self]


_EXPANDS_AT_IMPORTS: dict[AgentProvider, bool] = {
    AgentProvider.CLAUDE: True,
    AgentProvider.CODEX: False,
    # NOT MEASURED for agy. False is the safe side: content that is inlined is
    # read either way, a bare ``@path`` only by a CLI that expands it.
    AgentProvider.ANTIGRAVITY: False,
}
"""One entry per ``AgentProvider``: a new provider must say which it is."""


PROVIDERS_WITHOUT_TOOL_LIST: frozenset[AgentProvider] = frozenset(
    {AgentProvider.CODEX, AgentProvider.ANTIGRAVITY}
)
"""Providers whose CLI has no flag that limits which tools exist, so a phase's
``allowed_tools`` would be accepted and never applied (ADR-069 section 3)."""


class PhaseSandbox(StrEnum):
    """How much authority a phase's agent process is granted.

    Codex enforces these with bubblewrap, which runs inside a workspace only
    because agentic-workspace starts codex-capable images with its Codex
    sandbox policy (a seccomp profile plus the ``agentic-codex-sandbox``
    AppArmor profile). Without that policy every level below ``FULL_ACCESS``
    fails on its first command. See ``RUNNABLE_PHASE_SANDBOXES``.

    Named provider-neutrally, but it steers ``codex exec --sandbox`` only.
    Claude phases scope authority through ``allowed_tools`` and ignore this
    field.
    """

    READ_ONLY = "read-only"
    """Read and search only, enforced. REFUSED for a phase all the same: a
    phase delivers by writing under ``artifacts/output/``, and this level
    denies that write, so the phase cannot report (#1167). Becomes usable
    once a phase can publish without a filesystem write."""

    WORKSPACE_WRITE = "workspace-write"
    """Read, write and run commands inside ``/workspace``, including
    ``artifacts/output/`` and git commits; writes outside it are denied. The
    least authority a phase can finish with, so prefer it for any phase that
    does not need to reach outside the workspace. Network egress is available
    at every level."""

    FULL_ACCESS = "full-access"
    """No codex sandbox: unrestricted filesystem access inside the workspace
    container. The default."""


#: Provider-neutral level -> the value `codex exec --sandbox` expects.
CODEX_SANDBOX_FLAGS: dict[PhaseSandbox, str] = {
    PhaseSandbox.READ_ONLY: "read-only",
    PhaseSandbox.WORKSPACE_WRITE: "workspace-write",
    PhaseSandbox.FULL_ACCESS: "danger-full-access",
}


DEFAULT_PHASE_SANDBOX: PhaseSandbox = PhaseSandbox.FULL_ACCESS
"""What a phase gets when it declares nothing: today's behaviour, unchanged.

This is deliberately the MOST permissive level, and that is a stopgap rather
than a judgement that it is correct.

``WORKSPACE_WRITE`` was tried as the default in v0.28.0-beta.5 and broke every
codex phase in production: the write under ``artifacts/output/`` was denied
and the phase still reported ``completed`` (#1167). That was a workspace
without the Codex sandbox policy, where no lower level runs at all. With the
policy (measured 2026-10-02, codex-cli 0.156.1, production-shaped container)
``workspace-write`` writes ``artifacts/output/`` and commits, and denies
writes outside ``/workspace``. Making it the default is a separate decision,
to take once every deployment carries the policy.
"""


REMOVED_INTERACTIVE_PROVIDER: str = "claude-interactive"
"""The provider value of the REMOVED interactive-tmux path.

Deliberately NOT an ``AgentProvider`` member: nothing may route on it. It
exists so workflow parsing can recognise a stale workflow and fail with a
message that names the removal, instead of a generic "unknown provider".
The tmux path was a failed experiment - a send race, a pane-scrape
completion heuristic, and empty observability timelines - and was excised in
favour of the headless docker-exec substrate (``claude -p`` / ``codex exec``).
Do not reintroduce it as a provider.
"""


class UnsupportedPhaseSandboxError(ValueError):
    """A phase names a sandbox level that is not a known ``PhaseSandbox``.

    Rejected rather than defaulted. Defaulting an unrecognised level would
    hand the phase whatever the fallback happens to be, which is how a typo
    in a workflow definition becomes a silent authority change - the same
    class of failure as remapping an unknown provider.
    """

    def __init__(self, sandbox: object, *, phase_id: str | None = None) -> None:
        self.sandbox = sandbox
        self.phase_id = phase_id
        where = f"Phase {phase_id!r}" if phase_id else "This phase"
        known = ", ".join(repr(str(m)) for m in PhaseSandbox)
        super().__init__(
            f"{where} declares agent.sandbox={sandbox!r}, which is not a known "
            f"sandbox level. Known levels, least to most authority: {known}. "
            "Use 'workspace-write' for least privilege, or omit agent.sandbox for "
            "'full-access'."
        )


#: The levels a phase may declare.
#:
#: Measured 2026-10-02, codex-cli 0.156.1, in a container shaped like a
#: production workspace (read-only root, ``cap_drop=ALL``, ``no-new-privileges``,
#: ``/workspace`` bind mount) WITH agentic-workspace's Codex sandbox policy:
#: ``workspace-write`` writes ``/workspace`` and ``artifacts/output/``, commits,
#: and is denied outside ``/workspace``; ``read-only`` reads and is denied every
#: write. Without the policy both fail on bubblewrap (#1434); Syntropic137 pins
#: the agentic-workspace version that applies it.
#:
#: ``read-only`` is still refused because it is self-defeating, not because it
#: cannot run: it denies the ``artifacts/output/`` write that is how a phase
#: reports. Claude ignores the field, so on a claude phase a level is a
#: declaration, not a restriction.
RUNNABLE_PHASE_SANDBOXES: frozenset[PhaseSandbox] = frozenset(
    {PhaseSandbox.WORKSPACE_WRITE, PhaseSandbox.FULL_ACCESS}
)


class UnrunnablePhaseSandboxError(ValueError):
    """A phase declares a sandbox level it cannot finish under."""

    def __init__(self, sandbox: object, *, phase_id: str | None = None) -> None:
        self.sandbox = sandbox
        self.phase_id = phase_id
        where = f"Phase {phase_id!r}" if phase_id else "This phase"
        super().__init__(
            f"{where} declares agent.sandbox={str(sandbox)!r}, which denies the write "
            "under artifacts/output/ that a phase reports through, so the phase could "
            "not publish its result. Use 'workspace-write': it is enforced, permits "
            "writes inside /workspace only, and keeps a review phase from touching "
            "anything outside it (#1434)."
        )


def require_runnable_sandbox(sandbox: object, *, phase_id: str | None = None) -> None:
    """Raise unless ``sandbox`` is absent or a level a phase can finish under.

    Called at authoring (the YAML validator) AND at the execution boundary
    (``validate_phase_declarations``), because a template stored before this
    rule is rehydrated from its event and never sees the YAML validator - the
    same two-caller shape as ``require_supported_execution_type``.
    """
    if sandbox is None:
        return
    for runnable in RUNNABLE_PHASE_SANDBOXES:
        if sandbox == runnable:
            return
    raise UnrunnablePhaseSandboxError(sandbox, phase_id=phase_id)


class UnenforceableCostLimitError(ValueError):
    """A phase declares ``max_cost_usd`` on a provider that cannot be stopped by it."""

    def __init__(self, provider: object, *, phase_id: str | None = None) -> None:
        self.provider = provider
        self.phase_id = phase_id
        where = f"Phase {phase_id!r}" if phase_id else "This phase"
        super().__init__(
            f"{where} declares max_cost_usd on provider {str(provider)!r}, which reports "
            "token usage only once, when the whole run has ended, so there is no point "
            "mid-run at which the limit could stop the agent: it would be accepted and "
            f"never bound anything (#1376). Remove max_cost_usd, or run this phase on "
            f"'{AgentProvider.CLAUDE}'."
        )


def require_enforceable_cost_limit(
    provider: object, max_cost_usd: float | None, *, phase_id: str | None = None
) -> None:
    """Raise if ``max_cost_usd`` is declared on a provider that cannot honour it (#1376).

    A cost limit stops the agent on the turn its priced usage crosses the
    limit, which needs usage reported WHILE the run is going. ``claude -p``
    reports it per model call, and so does ``agy``. ``codex exec`` reports it on a single
    ``turn.completed`` at the end of the run, so on codex the "stop" would
    land after all the money was spent and only turn a finished phase into a
    failed one. Refused at authoring, the same shape as ``allowed_tools`` on
    codex (#1009), rather than accepted and silently inert.
    """
    if max_cost_usd is None or provider != AgentProvider.CODEX:
        return
    raise UnenforceableCostLimitError(provider, phase_id=phase_id)


class UnsupportedAgentProviderError(ValueError):
    """A phase names a provider that cannot be executed.

    Raised at the EXECUTION boundary, never during aggregate replay. YAML
    parsing already rejects ``claude-interactive``
    (``PhaseYamlDefinition._reject_removed_provider``), but YAML is not the
    only entry point: templates stored BEFORE the removal are rehydrated
    straight from their historical ``WorkflowTemplateCreated`` events, and
    trigger-, API- and CLI-initiated executions all run from those stored
    templates. Rehydration stays permissive on purpose - an operator must
    still be able to read and fix an old template - so the refusal has to
    happen where execution begins.

    Without it, a stored interactive phase fell through to ``claude -p`` and
    reported an ordinary headless SUCCESS: exactly the silent remap that
    rejecting (rather than remapping) exists to prevent.
    """

    def __init__(self, provider: object, *, phase_id: str | None = None) -> None:
        self.provider = provider
        self.phase_id = phase_id
        super().__init__(_unsupported_provider_message(provider, phase_id))


def _unsupported_provider_message(provider: object, phase_id: str | None) -> str:
    """Build the actionable message carried by ``UnsupportedAgentProviderError``."""
    where = f"Phase {phase_id!r}" if phase_id else "This phase"
    if provider == REMOVED_INTERACTIVE_PROVIDER:
        return (
            f"{where} declares agent.provider={REMOVED_INTERACTIVE_PROVIDER!r}, which has been "
            "removed (ADR-068). The interactive-tmux workspace path no longer exists. This "
            "workflow is REJECTED rather than rerun headless, because it was authored against "
            "an interactive REPL and running it under "
            f"'{AgentProvider.CLAUDE}' would change what the phase does while still reporting "
            "success. Migrate the stored template: set the phase provider to "
            f"'{AgentProvider.CLAUDE}' (claude -p) or '{AgentProvider.CODEX}' (codex exec) and "
            "re-upload the workflow YAML, then execute again."
        )
    known = ", ".join(f"'{member}'" for member in AgentProvider)
    return (
        f"{where} declares agent.provider={provider!r}, which is not an executable provider. "
        f"Known providers: {known}. One that cannot be started yet says so when it is started."
    )


def require_executable_provider(
    provider: object,
    *,
    phase_id: str | None = None,
) -> AgentProvider:
    """Return the ``AgentProvider`` named by ``provider``, or raise.

    The single gate every execution-side provider decision goes through. Call
    it BEFORE provisioning a workspace or building an agent command, so an
    unrunnable provider can never reach a container. Deliberately exhaustive:
    a fall-through default (``return claude_command``) is how a removed
    provider silently became a headless Claude run.
    """
    for known in AgentProvider:
        if provider == known:
            return known
    raise UnsupportedAgentProviderError(provider, phase_id=phase_id)


class AgentRunner(StrEnum):
    """Which stream processor drives a headless phase."""

    CLAUDE = "claude"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"


_RUNNER_BY_PROVIDER: dict[AgentProvider, AgentRunner] = {
    AgentProvider.CLAUDE: AgentRunner.CLAUDE,
    AgentProvider.CODEX: AgentRunner.CODEX,
    AgentProvider.ANTIGRAVITY: AgentRunner.ANTIGRAVITY,
}
"""Which stream processor drives each provider. One entry per AgentProvider."""


def runner_for_provider(provider: object, *, phase_id: str | None = None) -> AgentRunner:
    """Return the stream processor for ``provider``, or raise.

    Exhaustive by construction: the lookup is a total mapping over
    ``AgentProvider``, and anything that is not a member never gets that far.
    The previous ``CODEX if is_codex else CLAUDE`` sent every unknown or
    removed provider to the claude parser.
    """
    return _RUNNER_BY_PROVIDER[require_executable_provider(provider, phase_id=phase_id)]


class ModelAlias(StrEnum):
    """CLI-compatible Claude model aliases.

    The platform stores the alias, and translates it to the explicit id in
    ``CLAUDE_MODEL_ALIAS_TARGETS`` right before launch (``resolve_claude_model``),
    so a generation swap is one line there.
    Never write these as bare literals - issue #793.
    """

    HAIKU = "haiku"
    SONNET = "sonnet"
    OPUS = "opus"
    FABLE = "fable"


class ModelId(StrEnum):
    """Canonical model identifiers - the keys of the pricing table.

    An alias (``ModelAlias``) is what a workflow author writes; a ModelId is
    what a price is attached to. Keeping them in separate enums stops the
    two from being used interchangeably, which is how ``"codex"`` - a
    PROVIDER name - once ended up resolving to GPT-5.6 pricing (issue #788).

    Adding a model means adding a member here AND an entry in
    ``syn_shared.pricing.MODEL_PRICING_TABLE``; the table is keyed by this
    enum so a member without a price is a visible gap rather than a silent
    fallback.
    """

    # --- Current generation (verified 2026-12-28) ---
    # No alias targets these yet: see CLAUDE_MODEL_ALIAS_TARGETS.
    CLAUDE_FABLE_5_2 = "claude-fable-5-2"
    CLAUDE_OPUS_5_6 = "claude-opus-5-6"
    CLAUDE_SONNET_5_6 = "claude-sonnet-5-6"
    GPT_6_3_ASTRA = "gpt-6.3-astra"
    GPT_6_2_SOL = "gpt-6.2-sol"
    GEMINI_4_NEON = "gemini-4-neon"
    # --- Alias targets (verified 2026-09-24; gpt-6.1-sol 2026-10-06) ---
    CLAUDE_OPUS_5_5 = "claude-opus-5-5"
    CLAUDE_SONNET_5_5 = "claude-sonnet-5-5"  # verified 2026-10-07
    CLAUDE_HAIKU_5_5 = "claude-haiku-5-5"  # in claude-code 2.1.293, 2026-10-10
    GPT_6_1_SOL = "gpt-6.1-sol"
    GPT_6_SOL = "gpt-6-sol"
    GPT_6_LUNA = "gpt-6-luna"  # verified 2026-10-07
    # --- ADR-067 phase 0 generation (verified 2026-08-16) ---
    CLAUDE_OPUS_5 = "claude-opus-5"
    CLAUDE_SONNET_5 = "claude-sonnet-5"
    CLAUDE_FABLE_5 = "claude-fable-5"
    CLAUDE_HAIKU_4_5 = "claude-haiku-4-5-20251001"
    GPT_5_6_SOL = "gpt-5.6-sol"
    GPT_5_6_TERRA = "gpt-5.6-terra"
    GPT_5_6_LUNA = "gpt-5.6-luna"
    # --- Previous generation ---
    CLAUDE_OPUS_4_5 = "claude-opus-4-5-20251101"
    CLAUDE_SONNET_4_5 = "claude-sonnet-4-5-20250929"
    # --- Legacy ---
    GPT_5_6 = "gpt-5.6"
    CLAUDE_OPUS_4 = "claude-opus-4-20250514"
    CLAUDE_SONNET_4 = "claude-sonnet-4-20250514"
    CLAUDE_SONNET_3_5 = "claude-3-5-sonnet-20241022"
    CLAUDE_HAIKU_3_5 = "claude-3-5-haiku-20241022"
    CLAUDE_OPUS_3 = "claude-3-opus-20240229"
    CLAUDE_HAIKU_3 = "claude-3-haiku-20240307"


class CodexModelAlias(StrEnum):
    """Short model names a workflow author may write on a CODEX phase.

    Codex has no alias feature of its own: ``codex exec --model`` takes a
    concrete slug. These are the platform's aliases, translated to a
    ``ModelId`` by ``resolve_codex_model_alias`` right before ``--model``
    (``syn_api._codex_command``) and by ``MODEL_ALIASES`` for pricing. The
    stored/declared value stays the alias, mirroring how ``opus`` is stored
    for a Claude phase, so a generation swap is one line here.

    Deliberately NOT members of ``ModelAlias``: that enum is Claude-only, and a
    codex phase drops every member of it (issue #788).
    """

    GPT_SOL = "gpt-sol"


CODEX_MODEL_ALIAS_TARGETS: dict[CodexModelAlias, ModelId] = {
    CodexModelAlias.GPT_SOL: ModelId.GPT_6_1_SOL,
}
"""What each codex alias runs as today. One entry per ``CodexModelAlias``."""


CLAUDE_MODEL_ALIAS_TARGETS: dict[ModelAlias, ModelId] = {
    # `opus` and `sonnet` wait for a newer CLI in the workspace image. Probed
    # 2026-12-28: the pinned claude-code 2.1.293 runs claude-opus-5-6 and
    # claude-sonnet-5-6, but does not recognize them and gives claude-opus-5-6
    # a 200K context window, where claude-opus-5-5 gets 1M.
    # claude-code 2.1.280 moved `opus` to Opus 5.5; probed on 2.1.281, the CLI
    # reports it as exactly `claude-opus-5-5` (no `[1m]` suffix).
    ModelAlias.OPUS: ModelId.CLAUDE_OPUS_5_5,
    # `sonnet` means the newest Sonnet. claude-code 2.1.281, the pinned CLI on
    # 2026-10-07, predates Sonnet 5.5 and still resolves it to Sonnet 5; the
    # first CLI carrying `claude-sonnet-5-5` seen was 2.1.293. Until that pin
    # lands this is ahead of the CLI, and the observed model wins (see below).
    ModelAlias.SONNET: ModelId.CLAUDE_SONNET_5_5,
    ModelAlias.HAIKU: ModelId.CLAUDE_HAIKU_5_5,
    ModelAlias.FABLE: ModelId.CLAUDE_FABLE_5,
}
"""What each claude alias runs as. One entry per ``ModelAlias``.

Like ``CODEX_MODEL_ALIAS_TARGETS`` the platform TRANSLATES these: the alias
never reaches ``claude --model`` (``resolve_claude_model``), and the same map
pins what the CLI's own alias lookups resolve to for subagents and delegate
sessions (``claude_model_pin_env``). Leaving the choice to the CLI is how
Sonnet 4.5 could run: claude-code 2.1.293's baked alias catalog sends
``sonnet`` to ``claude-sonnet-4-5`` on Bedrock, Vertex, Foundry and Mantle.
A run's observed model still wins wherever it is displayed. Pricing's
``MODEL_ALIASES`` is built from this map, never a second copy of it.

Every target must be allowed (``is_retired_claude_model``); a fitness test
pins it."""


class AliasResolutionBasis(StrEnum):
    """How confident an alias -> model id resolution is."""

    TRANSLATED = "translated"
    """The platform itself rewrites the alias before the CLI sees it (codex
    ``--model gpt-6.1-sol``, claude ``--model claude-opus-5-5``): the target
    IS what runs."""

    EXPECTED = "expected"
    """The alias reaches the CLI verbatim and the CLI resolves it: the target
    is what the CLI is expected to pick. No provider uses this any more; kept
    because it is part of the API response vocabulary."""


@dataclass(frozen=True)
class ModelAliasResolution:
    """A platform model alias and the concrete model id it stands for."""

    alias: str
    target: ModelId
    basis: AliasResolutionBasis


def resolve_model_alias(model: str | None) -> ModelAliasResolution | None:
    """Resolve a platform alias (``opus``, ``gpt-sol``) to its concrete id.

    ``None`` for anything that is not an alias: a concrete id, an unknown
    string, or no model. The single source of truth for alias targets on
    DEFINITION surfaces, the codex command builder and pricing alike. Never
    use it to label what a run DID: that is the observed model (ADR-067 D9).
    """
    if model is None:
        return None
    for claude_alias, claude_target in CLAUDE_MODEL_ALIAS_TARGETS.items():
        if model == claude_alias:
            return ModelAliasResolution(model, claude_target, AliasResolutionBasis.TRANSLATED)
    for codex_alias, codex_target in CODEX_MODEL_ALIAS_TARGETS.items():
        if model == codex_alias:
            return ModelAliasResolution(model, codex_target, AliasResolutionBasis.TRANSLATED)
    return None


def resolve_codex_model_alias(model: str) -> str:
    """Return the concrete codex slug for ``model``; non-aliases pass through."""
    for alias, target in CODEX_MODEL_ALIAS_TARGETS.items():
        if model == alias:
            return target
    return model


class RetiredModelError(ValueError):
    """A phase would run a Claude model the owner has retired.

    A ``ValueError`` so the template install and phase-edit routes report it
    as a rejected request, like every other invalid phase definition.
    """

    def __init__(self, model: str) -> None:
        self.model = model
        super().__init__(
            f"Claude model '{model}' is retired and will not be run. "
            f"Declare an alias ({', '.join(ModelAlias)}) or a current model id "
            f"such as '{ModelId.CLAUDE_SONNET_5_5}' instead."
        )


_RETIRED_CLAUDE_MODEL = re.compile(
    r"(?:^|[./])claude-(?:v?[0-3]|instant|(?:opus|sonnet|haiku)-[0-4])(?:[-.:@\[]|$)",
    re.IGNORECASE,
)
"""Every Claude model below the 5 family, in any spelling the CLI accepts:
dated or undated, ``[1m]``-suffixed, provider-prefixed
(``us.anthropic.claude-sonnet-4-5-...``), the pre-3 names (``claude-2``,
``anthropic.claude-v2``, ``claude-instant-1.2``), and in any letter case,
because claude-code 2.1.293 lowercases an explicit ``--model`` before sending
it (``Claude-Sonnet-4-5`` runs as ``claude-sonnet-4-5``)."""


def is_retired_claude_model(model: str) -> bool:
    """Whether ``model`` names a Claude model the platform refuses to run.

    Judges the resolved id, so pass an alias through ``resolve_claude_model``
    first (aliases themselves are never retired). Retired models keep their
    pricing rows: a past run's cost is still displayed at its own rate.
    """
    return bool(_RETIRED_CLAUDE_MODEL.search(model))


def resolve_claude_model(model: str) -> str:
    """The explicit model id ``claude --model`` receives for ``model``.

    An alias becomes its ``CLAUDE_MODEL_ALIAS_TARGETS`` id; anything else
    passes through. Raises ``RetiredModelError`` when the result is retired,
    so this is also the last refusal before a phase launches.
    """
    # Case-blind like the CLI, so `Sonnet` is translated rather than handed to
    # the CLI's own catalog.
    for alias, target in CLAUDE_MODEL_ALIAS_TARGETS.items():
        if model.lower() == alias:
            model = str(target)
            break
    if is_retired_claude_model(model):
        raise RetiredModelError(model)
    return model


def claude_model_pin_env() -> dict[str, str]:
    """Env that stops every claude process in a workspace choosing its own model.

    ``--model`` pins only the phase's own session. Subagents that declare an
    alias or ``inherit``, and ``syn-delegate claude`` sessions started without
    ``--model``, otherwise fall back to the CLI's catalog. These variables are
    read by claude-code 2.1.293 (the pinned CLI; each name appears in its
    binary): ``ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU,FABLE}_MODEL`` decide what
    each alias means, and ``ANTHROPIC_MODEL`` is the model a session runs when
    it is given none. Values come from the same map ``--model`` uses.
    """
    return {
        ENV_ANTHROPIC_MODEL: resolve_claude_model(DEFAULT_CLAUDE_MODEL),
        ENV_ANTHROPIC_DEFAULT_OPUS_MODEL: str(CLAUDE_MODEL_ALIAS_TARGETS[ModelAlias.OPUS]),
        ENV_ANTHROPIC_DEFAULT_SONNET_MODEL: str(CLAUDE_MODEL_ALIAS_TARGETS[ModelAlias.SONNET]),
        ENV_ANTHROPIC_DEFAULT_HAIKU_MODEL: str(CLAUDE_MODEL_ALIAS_TARGETS[ModelAlias.HAIKU]),
        ENV_ANTHROPIC_DEFAULT_FABLE_MODEL: str(CLAUDE_MODEL_ALIAS_TARGETS[ModelAlias.FABLE]),
    }


_CLAUDE_ALIASES: frozenset[str] = frozenset(ModelAlias)
_CODEX_ALIASES: frozenset[str] = frozenset(CodexModelAlias)


DEFAULT_CLAUDE_MODEL: str = ModelAlias.OPUS
"""Static fallback model for a Claude phase that names none.

Used in two places. At install, only when the caller passes no settings
(tests): production installs use ``SYN_DEFAULT_CLAUDE_MODEL`` and PERSIST the
result in the template event, so changing that setting never rewrites an
existing template on replay. The domain never reads the environment.

And at EXECUTION, for templates stored before defaults were persisted, whose
phases carry ``model=None``. THIS CHANGES WHAT THOSE TEMPLATES RUN, on
purpose: a legacy claude phase that used to fall back to ``haiku`` now runs
``opus``, and a legacy codex phase that used to leave the choice to codex now
runs ``gpt-sol`` (``--model gpt-6.1-sol``). The owner approved this on
2026-09-24; there is deliberately no migration pinning legacy phases to the
old behaviour. Reinstalling such a template does not rewrite its stored
``None`` either (see ``CreateWorkflowTemplateHandler``); a phase EDIT does.

Was ``haiku`` (cheap for unattended runs) until 2026-09-24; the owner moved
the default to ``opus`` so an unqualified phase gets the flagship model.
"""


DEFAULT_CODEX_MODEL: str = CodexModelAlias.GPT_SOL
"""Static fallback model for a codex phase that names none.

Same persistence and legacy rules as ``DEFAULT_CLAUDE_MODEL``, including the
intended behaviour change for stored ``model=None`` codex phases; the setting
is ``SYN_DEFAULT_CODEX_MODEL``.

This used to be ``None`` (issue #788), and the reasoning there still holds for
what it rejected: codex does not report its own model on the wire, so the
platform must never SYNTHESIZE a guess at what codex picked. Two guesses were
tried and both were wrong - inheriting the Claude default priced every codex
run as Haiku, and synthesizing the provider name ``"codex"`` produced
``codex exec --model codex`` and GPT-5.6 rates for a model never run.

``gpt-sol`` is not a guess. It is a concrete, priced model that the platform
now FORCES with ``--model gpt-6.1-sol``, so the requested model is the model that
runs, and the price attached to it is the price of that model. The observed
model (read from the codex rollout, #1284) still wins wherever it exists.
"""


@dataclass(frozen=True)
class PhaseModelDefaults:
    """The per-provider model a phase gets when it declares none.

    Built from settings by the application layer
    (``Settings.phase_model_defaults``) and handed to the template
    create/update and phase-edit handlers, which persist the result in the
    template events. Constructing it bare gives the static fallbacks.

    Antigravity has none: no default model has been decided for it.
    """

    claude: str = DEFAULT_CLAUDE_MODEL
    codex: str = DEFAULT_CODEX_MODEL

    def for_provider(self, provider: str | None) -> str | None:
        """Default model for ``provider``, or None when it has none.

        ``provider=None`` means the claude default path.
        """
        if provider == AgentProvider.ANTIGRAVITY:
            return None
        return self.codex if provider == AgentProvider.CODEX else self.claude


CLAUDE_MODEL_IDS: frozenset[ModelId] = frozenset(
    {
        ModelId.CLAUDE_FABLE_5_2,
        ModelId.CLAUDE_OPUS_5_6,
        ModelId.CLAUDE_SONNET_5_6,
        ModelId.CLAUDE_OPUS_5_5,
        ModelId.CLAUDE_SONNET_5_5,
        ModelId.CLAUDE_HAIKU_5_5,
        ModelId.CLAUDE_OPUS_5,
        ModelId.CLAUDE_SONNET_5,
        ModelId.CLAUDE_FABLE_5,
        ModelId.CLAUDE_HAIKU_4_5,
        ModelId.CLAUDE_OPUS_4_5,
        ModelId.CLAUDE_SONNET_4_5,
        ModelId.CLAUDE_OPUS_4,
        ModelId.CLAUDE_SONNET_4,
        ModelId.CLAUDE_SONNET_3_5,
        ModelId.CLAUDE_HAIKU_3_5,
        ModelId.CLAUDE_OPUS_3,
        ModelId.CLAUDE_HAIKU_3,
    }
)
"""Every ``ModelId`` only the Claude CLI can run."""

CODEX_MODEL_IDS: frozenset[ModelId] = frozenset(
    {
        ModelId.GPT_6_3_ASTRA,
        ModelId.GPT_6_2_SOL,
        ModelId.GPT_6_1_SOL,
        ModelId.GPT_6_SOL,
        ModelId.GPT_6_LUNA,
        ModelId.GPT_5_6_SOL,
        ModelId.GPT_5_6_TERRA,
        ModelId.GPT_5_6_LUNA,
        ModelId.GPT_5_6,
    }
)
"""Every ``ModelId`` only codex can run."""

ANTIGRAVITY_MODEL_IDS: frozenset[ModelId] = frozenset({ModelId.GEMINI_4_NEON})
"""Every ``ModelId`` only the Antigravity CLI (``agy``) can run. With the two
sets above this partitions ``ModelId`` (pinned by a test), so a new member must
pick a side."""

ANTIGRAVITY_MODEL_SLUGS: dict[str, ModelId] = {
    f"{ModelId.GEMINI_4_NEON}-{effort}": ModelId.GEMINI_4_NEON
    for effort in ("low", "medium", "high", "xhigh")
}
"""What ``agy --model`` takes, and reports back in ``init``: the model plus how
hard it thinks. The price depends on the model alone."""


class PhaseModelRequiredError(ValueError):
    """A phase names no usable model, and its provider has no default to give it."""

    def __init__(
        self, provider: str | None, model: str | None, *, phase_id: str | None = None
    ) -> None:
        self.provider = provider
        self.model = model
        self.phase_id = phase_id
        where = f"Phase {phase_id!r}" if phase_id else "A phase"
        named = f"names the model '{model}', which it cannot run" if model else "names no model"
        super().__init__(
            f"{where} on provider '{provider}' {named}. This provider has no default "
            f"model, so declare one: {', '.join(ANTIGRAVITY_MODEL_SLUGS)}."
        )


def _is_codex_provider(provider: str | None) -> bool:
    return provider == AgentProvider.CODEX


def model_is_for_provider(model: str, provider: str | None) -> bool | None:
    """Whether ``provider``'s harness can run ``model``; ``None`` if unknown.

    Only the platform's own vocabulary is judged: the aliases and ``ModelId``
    members. Any other string (an operator's setting, a slug newer than this
    table) is ``None`` - it cannot be proven wrong, so it is kept rather than
    replaced on a guess.
    """
    if model in _CLAUDE_ALIASES or model in CLAUDE_MODEL_IDS:
        return provider not in (AgentProvider.CODEX, AgentProvider.ANTIGRAVITY)
    if model in _CODEX_ALIASES or model in CODEX_MODEL_IDS:
        return _is_codex_provider(provider)
    if model in ANTIGRAVITY_MODEL_SLUGS:
        return provider == AgentProvider.ANTIGRAVITY
    if model in ANTIGRAVITY_MODEL_IDS:
        # The bare id leaves out how hard it thinks, which ``agy --model`` takes
        # with it, and which one was meant is not ours to guess.
        return False
    return None


def normalize_phase_model(
    provider: str | None, model: str | None, defaults: PhaseModelDefaults
) -> tuple[str, bool]:
    """The model a phase stores for ``provider``, and whether it was defaulted.

    The one rule both write boundaries (template install and phase edit) and
    execution (``resolve_phase_model``) apply:

    1. Blank or whitespace-only means "unset" - it must never reach a CLI as
       ``--model ""``.
    2. A model this provider's harness cannot run (a Claude alias or id on a
       codex phase, a codex alias or id on a claude phase) is replaced. Keeping
       one is what priced codex runs as Haiku (#788), and it also has to run on
       ALREADY-RESOLVED input: a provider switch carries the old provider's
       model across, which no longer looks like a default to anything.
    3. An unset or replaced model gets ``defaults.for_provider(provider)``,
       and the second element says so (``True``). That flag is the stored
       provenance a reinstall uses to tell "the package never declared a
       model" from "the package declared one and then removed it".

    Unknown strings are kept (see ``model_is_for_provider``). ``provider=None``
    is the claude default path.

    4. At the write boundaries only, a retired Claude model
       (``is_retired_claude_model``), declared or defaulted, raises
       ``RetiredModelError``: a template cannot be installed or edited into
       running one. Execution does not refuse here (see
       ``resolve_phase_model``).

    5. Likewise ``PhaseModelRequiredError`` where rule 3 has no default to give.
    """
    usable, was_defaulted = _normalise(provider, model, defaults)
    if usable is None:
        raise PhaseModelRequiredError(provider, model)
    if not _is_codex_provider(provider):
        resolve_claude_model(usable)
    return usable, was_defaulted


def _normalise(
    provider: str | None, model: str | None, defaults: PhaseModelDefaults
) -> tuple[str | None, bool]:
    normalised = model.strip() if model is not None else None
    if not normalised or model_is_for_provider(normalised, provider) is False:
        return defaults.for_provider(provider), True
    return normalised, False


_STATIC_DEFAULTS = PhaseModelDefaults()


def resolve_phase_model(provider: str | None, model: str | None) -> str | None:
    """Normalise a phase's model at EXECUTION, with the static fallbacks.

    Both ``AgentConfiguration`` copies call this from ``__post_init__``. It is
    ``normalize_phase_model`` with ``PhaseModelDefaults()``: the environment is
    never read here, so the only phases that reach a fallback are ones stored
    without a usable model (legacy ``None``, or a wrong-provider model from
    before the write boundaries normalised). ``dataclasses.replace`` re-enters
    the constructor, so a provider switch on a config is corrected too.

    It does NOT refuse a retired model: configs are rebuilt from history, and
    a past run that used one must still load. The refusal at execution is
    ``resolve_claude_model`` in the claude command builder, right before launch.

    ``None`` when the provider has no default to fall back to. For the same
    reason that does not raise here either; ``require_phase_model`` does.
    """
    return _normalise(provider, model, _STATIC_DEFAULTS)[0]


def require_phase_model(
    provider: str | None, model: str | None, *, phase_id: str | None = None
) -> None:
    """Raise if execution would have no model to run ``provider`` with."""
    if resolve_phase_model(provider, model) is None:
        raise PhaseModelRequiredError(provider, model, phase_id=phase_id)


@dataclass(frozen=True)
class PhaseModelResolution:
    """What a phase DEFINITION will run as, for definition surfaces.

    ``effective`` is what execution uses (``resolve_phase_model``): the stored
    model, or the provider default when it is unset or belongs to another
    provider, or None when that provider has no default. ``alias`` resolves
    ``effective`` when it is an alias.
    """

    stored: str | None
    effective: str | None
    alias: ModelAliasResolution | None

    @property
    def substituted(self) -> bool:
        """True when execution will NOT run the stored value as written."""
        return (self.stored or "").strip() != (self.effective or "")

    @property
    def concrete(self) -> str | None:
        """The concrete id, or ``None`` when the stored value already is one."""
        if self.alias is not None:
            return self.alias.target
        return self.effective if self.substituted else None


def resolve_definition_model(provider: str | None, model: str | None) -> PhaseModelResolution:
    """Resolve a phase definition's model the way execution will (single rule)."""
    effective = resolve_phase_model(provider, model)
    return PhaseModelResolution(model, effective, resolve_model_alias(effective))
