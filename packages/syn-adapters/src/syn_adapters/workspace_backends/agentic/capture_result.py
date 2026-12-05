"""Parse the exporter's own machine-readable result.

WHY THE HOST ASKS. The finalizer inside the workspace also prints a verdict on
stderr, but the agent and the finalizer run as the same Unix user, so anything
the finalizer prints the agent can print too. A success line read from there is
evidence, never proof, and recording it as proof would be worse than recording
nothing - a confident wrong answer about whether a session survived. Nothing
here reads that stream.

This module reads `apss-session-exporter --json`, invoked BY THE HOST over a
channel the agent has no handle on. That is what makes the verdict
authoritative.

The exporter's contract (agentic-session-exporter >= 0.3.0):

    exit 0  every session found reached the store, was already there, or was
            unchanged
    exit 3  the sweep RAN but did not capture everything it found
    exit 1  the sweep could not run at all
    exit 2  usage error

and `--json` prints exactly one object on stdout, versioned, with the counters
plus the store URL and resolved origin. The origin matters as much as the
counters: an exporter pointed at the WRONG store reports identical numbers to
one pointed at the right one.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, model_validator

from syn_adapters.workspace_backends.agentic.capture_status import CaptureState
from syn_domain.contexts.agent_sessions.ports.QualifiedSessionStorePort import (
    QualifiedSessionIdentity,  # noqa: TC001 - Pydantic field resolved at runtime
)
from syn_shared.display import format_exit_code

__all__ = [
    "LOSS_COUNTERS",
    "SUPPORTED_SCHEMA_VERSIONS",
    "AuthoritativeCapture",
    "CaptureExpectations",
    "parse_capture_result",
]

#: The `schema_version` values this parser understands. The exporter bumps it
#: on any incompatible change precisely so a consumer can refuse a shape it does
#: not know instead of misreading it, which is what this constant is for.
#:
#: A SET rather than a single number, because the two ends of this contract are
#: deployed independently. The exporter ships inside the workspace image and
#: syn137 ships on the host, so during any rollout one side is newer than the
#: other. A parser that accepts exactly one version turns that ordinary skew
#: into a total capture outage: every probe fails to parse, and a failure to
#: parse reads as a failure to capture.
#:
#: Version 2 adds a `sessions` array naming the session ids the store confirmed.
#: It is additive - every field version 1 defined still means what it meant - so
#: reading a version 2 document with the version 1 rules is correct, just less
#: informative. Anything that is NOT purely additive must get a new version and
#: must NOT be added here without the code to handle it.
SUPPORTED_SCHEMA_VERSIONS: Final = frozenset({1, 2})

#: The result schema that introduced the `sessions` array. Below this the field
#: did not exist, so its presence is not something this build should interpret.
_SESSIONS_SINCE: Final = 2

#: Exit codes the exporter defines. Named rather than inlined so the mapping
#: below reads as the contract it implements.
_EXIT_CAPTURED: Final = 0
_EXIT_COULD_NOT_RUN: Final = 1
_EXIT_USAGE: Final = 2
_EXIT_INCOMPLETE: Final = 3
# POSIX shells report "command not found" as 127. The exporter cannot emit
# this itself, because it is what happens when the exporter is not there.
_EXIT_NO_BINARY: Final = 127


class CaptureExpectations(BaseModel):
    """Where the caller meant this execution's sessions to go.

    Exists because "success" is not a property of the counters alone. An
    exporter that swept cleanly against the WRONG store reports numbers
    identical to one that swept cleanly against the right one, and neither the
    exit code nor the document can tell them apart. Only the caller knows the
    intended destination, so it has to say.

    Both fields are REQUIRED, and neither has an "unchecked" mode. An earlier
    version made them optional and let None mean "skip validation", which
    quietly conflated two different statements: `deployment=None` could not
    distinguish "I expect no deployment tag" from "do not look". An API whose
    purpose is an authoritative verdict should not have a way to be asked for
    one and silently answer a weaker question.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    store_url: str
    """The store this execution was configured to write to."""

    deployment: str | None
    """The deployment tag expected on the envelope, or None to expect NONE.

    None is a positive assertion, not an opt-out: it means the caller expects
    the exporter to have produced no deployment tag, and a tag appearing is a
    mismatch worth surfacing.
    """

    expect_sessions: bool
    """Whether this execution should have produced at least one session.

    Closes a hole that destination checks cannot: the workspace spool is
    writable by the agent, so an agent can DELETE its own transcripts before
    the host probe runs. The exporter then truthfully reports a clean sweep
    that discovered nothing, and without this flag that reads as CAPTURED with
    no backfill. Destroying the evidence beats forging it, and no amount of
    checking WHERE the sessions went helps when the answer is honestly "there
    were none".

    So the caller states whether it expected any. An agent phase that ran sets
    this True, and a sweep discovering zero then reads UNKNOWN rather than
    success.
    """

    expected_agent_session_id: str | None
    """The agent-native session id the host SAW this phase's harness announce.

    Closes the decoy (#859). `expect_sessions` distinguishes "some" from
    "none", so an agent could delete its real transcript, leave one valid
    decoy, and the exporter would honestly upload it and report a clean sweep.
    Naming the session binds the verdict to the transcript the host wanted
    rather than to whatever the sweep happened to find: CAPTURED then requires
    this id among the ids the STORE confirmed (result schema 2 `sessions`).

    Read from the harness's own stdout stream, which the host captures and the
    agent cannot rewrite, NOT from the agent-writable spool. syn137's own
    `session_id` is a host uuid4 in a disjoint namespace, so it cannot be used.

    None means no id reached the host. With `expect_sessions` True that FAILS
    CLOSED: a clean sweep reads UNKNOWN, because a cancel racing the id's
    handoff would otherwise reopen the decoy. Required, with no default, so a
    caller cannot get the weaker check by forgetting to pass one.

    LIMIT: membership proves the id reached the store, not that the bytes are
    the ones the agent produced. An agent that knows its own id can write a
    decoy carrying it; closing that needs a host-side content identity.
    """

    @model_validator(mode="after")
    def _an_expected_id_implies_sessions(self) -> CaptureExpectations:
        if self.expected_agent_session_id is not None and not self.expect_sessions:
            msg = "expected_agent_session_id is set but expect_sessions is False"
            raise ValueError(msg)
        if self.expected_agent_session_id == "":
            # A blank id would match nothing and read as a permanent loss.
            msg = "expected_agent_session_id must be None or non-empty"
            raise ValueError(msg)
        return self


class AuthoritativeCapture(BaseModel):
    """A capture verdict obtained over a channel the agent cannot write to."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: CaptureState
    reason: str | None = None
    #: Where the sessions went. Recorded because identical counters from the
    #: wrong store look exactly like the right ones.
    store_url: str | None = None
    origin_environment: str | None = None
    origin_deployment: str | None = None
    counters: dict[str, int] = Field(default_factory=dict)
    #: The AGENT-NATIVE session ids the store confirmed, or None when the
    #: exporter did not report any (schema 1, or a document that never got far
    #: enough to have them).
    #:
    #: None and () mean different things and must stay distinguishable: None is
    #: "this exporter cannot tell us", () is "it looked and confirmed nothing".
    #: Collapsing them is how a silent gap reads as a clean answer.
    #:
    #: A PHASE HAS MANY OF THESE. syn137's own `session_id` is a uuid4 the host
    #: assigns per phase run; these are the ids the agents chose for themselves,
    #: and one phase produces several whenever it delegates (a codex phase
    #: handing work to claude, a subagent, a resumed thread). The two are
    #: disjoint namespaces - the host id is never given to the agent - so this
    #: is a recorded mapping, not a comparison.
    agent_session_ids: tuple[str, ...] | None = None
    qualified_session_identities: tuple[QualifiedSessionIdentity, ...] | None = None

    @property
    def needs_backfill(self) -> bool:
        """True when a later pass should try this execution's sessions again.

        Biased toward re-sending. The store deduplicates on content hash, so a
        redundant re-send costs a request; a missed one costs a transcript that
        nothing downstream can notice is absent.
        """
        return self.state in (
            CaptureState.INCOMPLETE,
            CaptureState.FAILED,
            CaptureState.DEGRADED,
            CaptureState.UNKNOWN,
        )


def _unknown(reason: str, counters: dict[str, int] | None = None) -> AuthoritativeCapture:
    return AuthoritativeCapture(state=CaptureState.UNKNOWN, reason=reason, counters=counters or {})


def parse_capture_result(
    stdout: str,
    exit_code: int,
    *,
    expectations: CaptureExpectations | None,
) -> AuthoritativeCapture:
    """Interpret one host-invoked exporter run.

    Args:
        stdout: The process's stdout. Under `--json` this is exactly one JSON
            object; the exporter routes its logs to stderr precisely so this
            stream stays parseable.
        exit_code: The process's exit status.
        store_enabled: Whether a store is configured at all.

    Split into a guard pass and a verdict pass. The guards answer "can this
    result be read at all", and every one of them returns a verdict that is NOT
    a success, so nothing below them has to re-check whether it is looking at
    something trustworthy.

    `expectations` is None exactly when no store is configured. Tying the two
    together removes a state that should never have been representable: a store
    enabled with nobody knowing where it points. There is no default, so a
    caller cannot get the permissive behaviour by forgetting, and no "unchecked"
    mode, so it cannot get it by asking for one either.
    """
    # Handled here rather than inside the guard pass so the narrowing is
    # visible to a reader AND to the type checker. An earlier version left it
    # to _refuse_unreadable and carried a comment asserting the value could not
    # be None afterwards, which is the kind of claim that survives the change
    # that makes it false. pyright refused it, correctly.
    if expectations is None:
        return AuthoritativeCapture(
            state=CaptureState.DISABLED, reason="no session store configured"
        )

    document = _load_document(stdout)
    refusal = _refuse_unreadable(document, exit_code)
    if refusal is not None:
        return refusal

    # _refuse_unreadable returns non-None for every document it rejects,
    # including None itself, so anything reaching here is a readable mapping.
    return _verdict(document or {}, exit_code, expectations=expectations)


def _refuse_unreadable(
    document: Mapping[str, object] | None,
    exit_code: int,
) -> AuthoritativeCapture | None:
    """Everything that makes a result unreadable, or trivially not a capture.

    Returns None when the document is worth interpreting. Never returns
    CAPTURED: a guard that could report success would defeat its own purpose.
    """
    if exit_code == _EXIT_USAGE:
        # The host built the command line, so this is our bug, not the store's.
        return _unknown(f"exporter rejected its arguments (exit {exit_code})")

    if exit_code == _EXIT_NO_BINARY and document is None:
        # This image has no exporter baked in, so capture was never possible
        # here. That is a fact about the workspace, not a failure of one: the
        # non-agentic backends run images that never carried the binary.
        # UNKNOWN would ask for a backfill of transcripts that cannot exist.
        return AuthoritativeCapture(
            state=CaptureState.DISABLED,
            reason="no session exporter in this workspace image",
        )

    if document is None:
        # The exit code alone is not enough: exit 0 without a document means the
        # binary is older than --json, which is a configuration problem rather
        # than a capture success.
        return _unknown(
            f"exporter produced no parseable JSON result "
            f"(exit {format_exit_code(exit_code)}); "
            "the binary may predate --json"
        )

    version = document.get("schema_version")
    # `type(...) is int` rather than isinstance or bare membership, because
    # Python equality makes lookalikes pass: True == 1 and 2.0 == 2, so a
    # document declaring `"schema_version": true` would clear a plain `in`
    # check. bool is also a subclass of int, so isinstance would let it
    # through. A version that is not literally an integer is a shape this
    # build has no reason to trust.
    if type(version) is not int or version not in SUPPORTED_SCHEMA_VERSIONS:
        known = ", ".join(str(v) for v in sorted(SUPPORTED_SCHEMA_VERSIONS))
        return _unknown(
            f"exporter result schema_version {version!r} is not one of "
            f"{{{known}}}; refusing to guess at its meaning"
        )

    if not isinstance(document.get("captured_everything"), bool):
        return _unknown(
            "exporter result has no boolean captured_everything",
            counters=_counters(document),
        )

    return None


def _verdict(
    document: Mapping[str, object],
    exit_code: int,
    *,
    expectations: CaptureExpectations,
) -> AuthoritativeCapture:
    """Turn a readable document plus its exit code into a verdict."""
    counters = _counters(document)
    raw_origin = document.get("origin")
    origin: Mapping[str, object] = raw_origin if isinstance(raw_origin, Mapping) else {}
    captured_everything = bool(document.get("captured_everything"))

    store_url = _text(document.get("store_url"))
    origin_deployment = _text(origin.get("deployment"))
    fields = {
        "store_url": store_url,
        "origin_environment": _text(origin.get("environment")),
        "origin_deployment": origin_deployment,
        "counters": counters,
        "agent_session_ids": _agent_session_ids(document),
    }

    if exit_code == _EXIT_COULD_NOT_RUN:
        return AuthoritativeCapture(
            state=CaptureState.FAILED,
            reason=_text(document.get("error")) or "the sweep could not run",
            **fields,  # type: ignore[arg-type]
        )

    # Cross-check. Both come from the same process, so a disagreement means the
    # exporter or the invocation is broken, and neither answer can be trusted
    # afterwards. Preferring whichever says what we want is exactly how a false
    # verdict gets recorded.
    expected_exit = _EXIT_CAPTURED if captured_everything else _EXIT_INCOMPLETE
    if exit_code != expected_exit:
        return AuthoritativeCapture(
            state=CaptureState.UNKNOWN,
            reason=(
                f"exporter exit {format_exit_code(exit_code)} contradicts "
                f"captured_everything={captured_everything}"
            ),
            **fields,  # type: ignore[arg-type]
        )

    if captured_everything:
        state, reason = _judge_claimed_success(
            counters,
            store_url=store_url,
            origin_deployment=origin_deployment,
            confirmed_ids=_agent_session_ids(document),
            expectations=expectations,
        )
        return AuthoritativeCapture(state=state, reason=reason, **fields)  # type: ignore[arg-type]

    lost = {k: v for k, v in counters.items() if k in LOSS_COUNTERS and v}
    detail = ", ".join(f"{k}={v}" for k, v in sorted(lost.items()))
    return AuthoritativeCapture(
        state=CaptureState.INCOMPLETE,
        reason=f"sweep incomplete ({detail})" if detail else "sweep incomplete",
        **fields,  # type: ignore[arg-type]
    )


def _judge_claimed_success(
    counters: Mapping[str, int],
    *,
    store_url: str | None,
    origin_deployment: str | None,
    confirmed_ids: tuple[str, ...] | None,
    expectations: CaptureExpectations,
) -> tuple[CaptureState, str | None]:
    """Decide whether a claimed success may be recorded as one."""
    doubt = _doubt_about_success(
        counters,
        store_url=store_url,
        origin_deployment=origin_deployment,
        expectations=expectations,
    )
    if doubt is not None:
        return CaptureState.UNKNOWN, doubt
    discovered = counters.get("discovered")
    if discovered is None:
        # Without it the document cannot say what the sweep even saw, so
        # "everything reached the store" is a claim about an unknown set.
        return CaptureState.UNKNOWN, "exporter result has no discovered count"
    if discovered == 0:
        if expectations.expect_sessions:
            # The caller expected a session and the sweep found none. Either
            # the transcript roots are wrong or something removed them; the
            # spool is agent-writable, so the second is reachable on purpose.
            # Either way this is not a capture.
            return (
                CaptureState.UNKNOWN,
                "expected at least one session, but the sweep discovered none",
            )
        # Nothing was expected and nothing was found, which is a clean no-op.
        # Still recorded rather than flattened, so it stays distinguishable
        # from a sweep that actually stored something.
        return CaptureState.CAPTURED, "nothing to capture (discovered=0)"
    return _judge_expected_session(confirmed_ids, expectations)


def _judge_expected_session(
    confirmed_ids: tuple[str, ...] | None,
    expectations: CaptureExpectations,
) -> tuple[CaptureState, str | None]:
    """A clean sweep is CAPTURED only if it confirmed the session the host wanted (#859).

    A clean sweep proves the exporter lost nothing it SAW. The spool is
    agent-writable, so what it saw may be a decoy left in place of the real
    transcript; only the host-announced id ties the verdict to the right one.
    """
    expected = expectations.expected_agent_session_id
    if expected is None:
        if not expectations.expect_sessions:
            return CaptureState.CAPTURED, None
        # FAIL CLOSED. A session was expected but no id reached the host: the
        # harness never announced one, or a cancel raced the handoff that
        # carries it. Either way nothing binds this sweep to the real session,
        # so a clean sweep may be a decoy. Each such race is a hole; this makes
        # all of them ask for a backfill instead of reading CAPTURED.
        return (
            CaptureState.UNKNOWN,
            "no announced session id reached the host, so the sweep cannot be "
            "bound to this phase's session",
        )
    if confirmed_ids is None:
        # Schema 1 cannot name sessions. Every pinned image emits schema 2, so
        # this is skew or a broken document, and a verdict we cannot bind to the
        # expected session is not one to stop worrying about.
        return (
            CaptureState.UNKNOWN,
            f"exporter result names no confirmed sessions, so expected session "
            f"{expected!r} cannot be confirmed",
        )
    if expected not in confirmed_ids:
        # Not UNKNOWN: the store answered, and the session we wanted is not
        # among what it confirmed. Something else was swept in its place.
        return (
            CaptureState.INCOMPLETE,
            f"expected session {expected!r} was not among the "
            f"{len(confirmed_ids)} session(s) the store confirmed",
        )
    return CaptureState.CAPTURED, None


def _doubt_about_success(
    counters: Mapping[str, int],
    *,
    store_url: str | None,
    origin_deployment: str | None,
    expectations: CaptureExpectations,
) -> str | None:
    """Reasons a claimed success should not be recorded as one.

    CAPTURED is the only state that does NOT set needs_backfill, so it is the
    verdict that decides a session is safe to stop worrying about. Everything
    here exists to make that decision harder to reach by accident.
    """
    # A sweep that succeeded against the WRONG store reports numbers identical
    # to one that succeeded against the right one. The counters cannot tell
    # them apart, and neither can the exit code; only the caller knows where it
    # meant the sessions to go.
    if store_url != expectations.store_url:
        return (
            f"exporter reported success against {store_url!r}, "
            f"not the configured {expectations.store_url!r}"
        )
    if origin_deployment != expectations.deployment:
        return (
            f"exporter reported success tagged {origin_deployment!r}, "
            f"not the expected {expectations.deployment!r}"
        )

    # A document claiming success while counting a loss contradicts itself. The
    # v0.3.0 producer cannot emit this, because it derives both the exit code
    # and the boolean FROM these counters. That is exactly why the check is
    # cheap: it costs nothing today and fails closed if the producer ever gains
    # a bug or this parser drifts from it.
    contradicting = {k: v for k, v in counters.items() if k in LOSS_COUNTERS and v}
    if contradicting:
        named = ", ".join(f"{k}={v}" for k, v in sorted(contradicting.items()))
        return f"exporter claimed success while counting {named}"

    return None


#: Counters whose nonzero value means a session the sweep SAW is not in the
#: store. Mirrors the exporter's own definition of captured_everything.
LOSS_COUNTERS: Final = ("rejected", "skipped_oversize", "failed", "unconfirmed")


def _load_document(stdout: str) -> Mapping[str, object] | None:
    """The last JSON object on stdout, or None.

    Takes the LAST line rather than the whole stream: a wrapper that prepends
    output is a realistic accident, and being strict about leading noise would
    turn a cosmetic problem into an unreadable verdict.
    """
    for line in reversed([ln.strip() for ln in stdout.splitlines() if ln.strip()]):
        try:
            loaded = json.loads(line)
        except ValueError:
            continue
        if isinstance(loaded, dict):
            return loaded
    return None


def _counters(document: Mapping[str, object]) -> dict[str, int]:
    """Integer counters only. A non-integer is dropped rather than coerced."""
    raw = document.get("counters")
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(v, int) and not isinstance(v, bool)}


def _agent_session_ids(document: Mapping[str, object]) -> tuple[str, ...] | None:
    """The `sessions` array, or None when the document does not carry one.

    Absent and empty are kept apart on purpose. An exporter older than result
    schema 2 has no `sessions` key at all, and reading that as "confirmed
    nothing" would turn a version skew into a reported loss.

    DE-DUPLICATED, unlike the exporter's own multiset. There, one entry per
    confirmed ENVELOPE is what makes the count meaningful, since two envelopes
    can share a session id while differing in content. Here the question is
    which agent SESSIONS this phase produced, and the same id twice is one
    session, so order is preserved and repeats are dropped.

    Non-strings are discarded rather than coerced: this came off the wire, and
    a session id that is not a string is a shape we do not understand.
    """
    # VERSION-GATED, like the reader on the other side of this contract.
    # `sessions` arrived at result schema 2, so a schema 1 document carrying the
    # key did not get it from an exporter of ours, and interpreting it under
    # schema 2 semantics would mean trusting a shape nobody declared. Fixing
    # this only in the route reader would have left the same hole upstream.
    version = document.get("schema_version")
    if type(version) is not int or version < _SESSIONS_SINCE:
        return None
    raw = document.get("sessions")
    if not isinstance(raw, list):
        return None
    seen: dict[str, None] = {}
    for item in raw:
        if isinstance(item, str) and item:
            seen.setdefault(item, None)
    return tuple(seen)


def _text(value: object) -> str | None:
    """A non-empty string, or None.

    `object` rather than `Any`: the input genuinely is unknown (it came off the
    wire), and `object` forces the isinstance narrowing below instead of
    letting the value flow anywhere unchecked.
    """
    return value if isinstance(value, str) and value else None
