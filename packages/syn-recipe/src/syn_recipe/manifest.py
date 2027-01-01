"""The two recipe files this package adds: ``hooks/hooks.yaml`` and ``tools/<ref>/tool.yaml``.

``recipe.yaml`` and ``agents/*.yaml`` belong to the upstream standard and its own
loader. They are deliberately not modelled here, so the two cannot drift.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
_CONTRACT_ID, _VERSION = r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", r"[0-9]+\.[0-9]+\.[0-9]+"
SemVer = Annotated[str, StringConstraints(pattern=f"^{_VERSION}$")]
ContractId = Annotated[str, StringConstraints(pattern=f"^{_CONTRACT_ID}$")]
# As ``id@version``, which is how every result and every record names a contract.
LONGEST_CONTRACT_NAME = 200
FieldName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,62}$")]

_FIELD = re.compile(r"\{([a-z][a-z0-9_]*)\}")
# An option may take a field as its value, never as part of its name.
_FIXED_OPTION = re.compile(r"-[^{=]*=.*", re.S)

# The regular expressions the standard allows (APS-V1-0005, section 5.3): what common
# engines read the same way. The reference validator has the same grammar in contract.rs.
_ESCAPE = r"\\[$(-+./?\[-^{|}]"
_IN_CLASS = rf"{_ESCAPE}|\\-"
_PATTERN_GRAMMAR = re.compile(
    rf"""(?:
        \( (?:\?:)?                                     # ( or (?:
      | [|^$]                                          # never repeated
      | (?: {_ESCAPE}
          | \[ \^? (?:{_IN_CLASS}|[^\[\]\\^])         # a class, never empty
                   (?:{_IN_CLASS}|[^\[\]\\])* \]
          | \)
          | [^\\\[\](){{}}*+?|^$]                        # any other character
        ) (?: (?:[*+?]|\{{[0-9]+(?:,[0-9]*)?\}}) \?? )?  # repeated
    )*""",
    re.X,
)
# Inside a class, some engines read these as set operations.
_SET_OPERATIONS = ("&&", "--", "~~", "||")


def is_allowed_pattern(pattern: str) -> bool:
    return _PATTERN_GRAMMAR.fullmatch(pattern) is not None and not any(
        op in pattern for op in _SET_OPERATIONS
    )


def is_contract_name(text: str) -> bool:
    """The one rule for it: a job takes only such contracts, and the proof of its builds too."""
    is_short = len(text) <= LONGEST_CONTRACT_NAME
    return is_short and re.fullmatch(f"{_CONTRACT_ID}@{_VERSION}", text) is not None


def is_inside(pattern: str) -> bool:
    """Paths are compared relative to the workspace and normalized: "/src/**", "./a" and "a/../b"
    would never match, and a rule about them would watch nothing."""
    return not any(part in ("", ".", "..") for part in pattern.split("/"))


class Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Capability(StrEnum):
    """Something a harness must be able to do for a hook to mean what it says."""

    SESSION_START_CONTEXT = "session_start_context"
    PRE_TOOL_BLOCK = "pre_tool_block"
    PRE_TOOL_CONTEXT = "pre_tool_context"
    PRE_TOOL_FAIL_CLOSED = "pre_tool_fail_closed"
    POST_TOOL_CONTEXT = "post_tool_context"
    STOP_CONTINUE = "stop_continue"


class HookEvent(StrEnum):
    SESSION_START = "session-start"
    PRE_TOOL = "pre-tool"
    POST_TOOL = "post-tool"
    STOP = "stop"


class ToolKind(StrEnum):
    READ = "read"
    WRITE = "write"
    EDIT = "edit"
    SHELL = "shell"
    MCP = "mcp"


class Effect(StrEnum):
    """What a refusal does."""

    BLOCK = "block"
    CONTINUE = "continue"
    CONTEXT = "context"


class OnFailure(StrEnum):
    """What a crash, a timeout, a missing tool or a malformed verdict does."""

    DENY = "deny"
    WARN = "warn"


class HookMatch(Strict):
    tools: Annotated[tuple[ToolKind, ...], Field(min_length=1)]
    paths: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _paths_need_a_file_tool(self) -> Self:
        if not all(map(is_inside, self.paths)):
            msg = "paths must be relative to the workspace, without empty, . or .. parts"
            raise ValueError(msg)
        if self.paths and ToolKind.SHELL in self.tools:
            msg = "paths cannot scope a shell hook: a shell command can write any path"
            raise ValueError(msg)
        return self


class HookRun(Strict):
    tool: Slug
    args: tuple[str, ...] = ()


# event -> the effects it can deliver, and the capability each one needs
EVENT_EFFECTS: dict[HookEvent, dict[Effect, Capability]] = {
    HookEvent.SESSION_START: {Effect.CONTEXT: Capability.SESSION_START_CONTEXT},
    HookEvent.PRE_TOOL: {
        Effect.BLOCK: Capability.PRE_TOOL_BLOCK,
        Effect.CONTEXT: Capability.PRE_TOOL_CONTEXT,
    },
    HookEvent.POST_TOOL: {Effect.CONTEXT: Capability.POST_TOOL_CONTEXT},
    HookEvent.STOP: {Effect.CONTINUE: Capability.STOP_CONTINUE},
}


class Hook(Strict):
    id: Slug
    description: str = ""
    event: HookEvent
    match: HookMatch | None = None
    run: HookRun
    effect: Effect
    on_failure: OnFailure
    timeout_ms: Annotated[int, Field(ge=50, le=600_000)]
    max_continuations: Annotated[int, Field(ge=1, le=10)] | None = None
    verify_after_exit: Literal[True] | None = None

    @property
    def needs(self) -> frozenset[Capability]:
        found = {EVENT_EFFECTS[self.event][self.effect]}
        if self.on_failure is OnFailure.DENY:
            found.add(Capability.PRE_TOOL_FAIL_CLOSED)
        return frozenset(found)

    @model_validator(mode="after")
    def _event_rules(self) -> Self:
        is_tool_event = self.event in (HookEvent.PRE_TOOL, HookEvent.POST_TOOL)
        is_stop = self.event is HookEvent.STOP
        problems = [
            (self.effect not in EVENT_EFFECTS[self.event], f"cannot {self.effect} at {self.event}"),
            (is_tool_event != (self.match is not None), "match belongs to tool events, always"),
            (
                self.on_failure is OnFailure.DENY and self.effect is not Effect.BLOCK,
                "only a pre-tool block can deny on failure",
            ),
            (
                is_stop != (self.max_continuations is not None),
                "max_continuations belongs to stop hooks, always",
            ),
            (
                is_stop != (self.verify_after_exit is True),
                "verify_after_exit belongs to stop hooks, always: no harness lets a broken "
                "stop hook hold the agent, so the runner's own check is the gate",
            ),
        ]
        for bad, why in problems:
            if bad:
                msg = f"hook {self.id}: {why}"
                raise ValueError(msg)
        return self


class HookManifest(Strict):
    schema_: Literal["apss.recipe-hooks/v1"] = Field(alias="schema")
    required_capabilities: tuple[Capability, ...]
    hooks: Annotated[tuple[Hook, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _whole_file_rules(self) -> Self:
        ids = [h.id for h in self.hooks]
        if len(ids) != len(set(ids)):
            msg = "hook ids must be unique"
            raise ValueError(msg)
        for hook in self.hooks:
            missing = sorted(hook.needs - set(self.required_capabilities))
            if missing:
                msg = f"hook {hook.id}: required_capabilities omits {', '.join(missing)}"
                raise ValueError(msg)
        return self


# --- tools --------------------------------------------------------------------


class ToolInput(Strict):
    """One string argument. A bare ``type: string`` is refused: it would accept a flag."""

    type: Literal["string"]
    pattern: str | None = None
    enum: tuple[str, ...] | None = None
    description: str = ""

    @model_validator(mode="after")
    def _is_bounded(self) -> Self:
        if (self.pattern is None) == (self.enum is None):
            msg = "an input needs exactly one of pattern or enum"
            raise ValueError(msg)
        if self.pattern is not None:
            try:
                re.compile(self.pattern)
            except (re.error, OverflowError) as err:
                msg = f"pattern {self.pattern!r} is not a regular expression: {err}"
                raise ValueError(msg) from err
            if not is_allowed_pattern(self.pattern):
                msg = (
                    f"pattern {self.pattern!r} uses syntax that not every implementation reads "
                    "the same way; keep to characters, classes, (?:...), | and repetition"
                )
                raise ValueError(msg)
        if self.enum is not None and (not self.enum or any(v.startswith("-") for v in self.enum)):
            msg = "enum values must exist and may not start with '-'"
            raise ValueError(msg)
        return self

    def accepts(self, value: str) -> bool:
        # Checked on the value, not on the pattern's text: no pattern can opt out of it.
        # Empty is refused too: "{a}--force" would then become a flag.
        if (
            not value
            or value.startswith("-")
            or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value)
        ):
            return False
        if self.enum is not None:
            return value in self.enum
        return self.pattern is not None and re.fullmatch(self.pattern, value) is not None


class OperationInput(Strict):
    type: Literal["object"]
    additionalProperties: Literal[False]  # JSON Schema's own spelling
    required: Annotated[tuple[FieldName, ...], Field(min_length=1)]
    properties: Annotated[dict[FieldName, ToolInput], Field(min_length=1)]


class Effects(StrEnum):
    READ_ONLY = "read-only"
    REMOTE_COMPUTE = "remote-compute"
    MUTATING = "mutating"


class Operation(Strict):
    name: Slug
    description: str = ""
    argv: Annotated[tuple[str, ...], Field(min_length=1)]
    input: OperationInput
    effects: Effects
    # It may leave pictures and videos in the directory that APSS_TOOL_FILES names (ADR-082, D9).
    returns_files: StrictBool = False

    @model_validator(mode="after")
    def _inputs_line_up(self) -> Self:
        used = {name for part in self.argv for name in _FIELD.findall(part)}
        for part in self.argv:
            if part.startswith("-") and _FIELD.search(part) and not _FIXED_OPTION.fullmatch(part):
                msg = f"operation {self.name}: {part} lets an input choose the option"
                raise ValueError(msg)
        if not used == set(self.input.required) == set(self.input.properties):
            msg = (
                f"operation {self.name}: argv fields, required and properties must be the same set"
            )
            raise ValueError(msg)
        return self


class ExitClass(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    REFUSED = "refused"
    NO_VERDICT = "no-verdict"
    UNKNOWN = "unknown"


class Retry(StrEnum):
    NEVER = "never"
    AFTER_CHANGE = "after-change"
    AFTER_FIX_OF_REQUEST = "after-fix-of-request"
    INSPECT_FIRST = "inspect-first"


class ExitCode(Strict):
    code: Annotated[int, Field(ge=0, le=255)]
    class_: ExitClass = Field(alias="class")
    retry: Retry
    meaning: str = ""


class Implementation(Strict):
    version: SemVer
    source_url: Annotated[str, StringConstraints(pattern=r"^https://")] | None = None
    commit: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")] | None = None


class Credential(Strict):
    """A name the platform resolves. Never a value, a path, or the variable holding one."""

    ref: Slug
    delivery: Literal["proxy-injected", "none"]


class ToolContract(Strict):
    id: ContractId
    version: SemVer
    implementation: Implementation
    credential: Credential | None = None
    timeout_s: Annotated[int, Field(ge=1, le=14_400)]
    operations: Annotated[tuple[Operation, ...], Field(min_length=1)]
    exit_codes: Annotated[tuple[ExitCode, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _names_are_unique(self) -> Self:
        for what, values in (
            ("operation name", [o.name for o in self.operations]),
            ("exit code", [c.code for c in self.exit_codes]),
        ):
            if len(values) != len(set(values)):
                msg = f"duplicate {what}"
                raise ValueError(msg)
        return self


class ToolManifest(Strict):
    """The upstream 0.3.0 tool manifest plus an optional versioned contract."""

    name: Annotated[str, StringConstraints(pattern=r"\S")]
    description: str = ""
    command: Annotated[str, StringConstraints(pattern=r"\S")]
    args: tuple[str, ...] = ()
    protocol: Literal["mcp-stdio", "subprocess"] = "mcp-stdio"
    contract: ToolContract | None = None

    @model_validator(mode="after")
    def _contract_is_subprocess(self) -> Self:
        if self.contract is not None and self.protocol != "subprocess":
            msg = "a contract describes a subprocess tool"
            raise ValueError(msg)
        return self
