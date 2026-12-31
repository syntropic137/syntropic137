"""Pure formatter functions for human-readable values.

These produce the strings exposed as ``*_display`` fields on API responses so
all clients (dashboard, CLI, future UIs) share the same rendering.

See: docs/adrs/ADR-064-observability-monitor-ui.md
"""

from __future__ import annotations

import logging
import re
import signal
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from syn_shared.agents import PhaseModelResolution, resolve_model_alias
from syn_shared.repo_names import owner_repo

logger = logging.getLogger(__name__)

EM_DASH = "\u2014"

_NO_EXIT_STATUS = -1
"""Sentinel every isolation provider uses for "no status was ever collected"."""


def format_tokens(n: int | None) -> str:
    """Format a token count with k/M suffixes.

    Examples: ``0 -> "0"``, ``742 -> "742"``, ``1237 -> "1.2k"``,
    ``1_500_000 -> "1.5M"``. ``None`` renders as an em dash.
    """
    if n is None:
        return EM_DASH
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


UNPRICED = "unpriced"
"""Rendered when nothing in the total could be priced."""


def _format_known_cost(value: Decimal) -> str:
    """Render a cost that is known to be complete."""
    if value < 0:
        return "-" + _format_known_cost(-value)
    if value == 0:
        return "$0.00"
    if value < Decimal("0.01"):
        return "<$0.01"
    if value >= Decimal("1000"):
        return f"${value / 1000:.1f}k"
    return f"${value:.2f}"


def format_cost(usd: float | Decimal | int | None, unpriced_count: int = 0) -> str:
    """Format a USD cost, saying so when the figure is incomplete.

    Sub-cent values render as ``"<$0.01"`` (we don't pretend cents below the
    smallest payable unit are meaningful). Values at or above ``$1000`` use the
    ``$1.2k`` style. Negative values render with a leading minus.

    ``unpriced_count`` is how many observations carried no usable rate and so
    contributed nothing to ``usd``. It is not decoration: without it a total of
    zero reads as "this was free" when it actually means "we could not price
    this", which is exactly how unpriced codex runs rendered as ``$0.00`` all
    the way to the dashboard (issue #890, ADR-067 D5). A non-zero count with a
    non-zero total means the figure is a real lower bound, not the total.

    Mirrors ``formatCostWithCoverage`` in ``apps/syn-cli-node/src/output/format.ts``
    so the API and the CLI render the same three states.

    USD-only for now. Revisit when multi-currency arrives.
    """
    if usd is None:
        return EM_DASH
    value = Decimal(str(usd)) if not isinstance(usd, Decimal) else usd
    if unpriced_count <= 0:
        return _format_known_cost(value)
    if value <= 0:
        return UNPRICED
    return f">={_format_known_cost(value)} (partial)"


def format_duration_seconds(seconds: float | int | None) -> str:
    """Format a duration in seconds.

    Examples: ``None -> em dash``, ``0.4 -> "<1s"``, ``5 -> "5s"``,
    ``134.2 -> "2m 14s"``, ``3725 -> "1h 2m"``.
    """
    if seconds is None:
        return EM_DASH
    if seconds < 1:
        return "<1s"
    total = int(seconds)
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h {mins}m" if mins else f"{hours}h"


def format_utc_timestamp(moment: datetime) -> str:
    """An instant as an absolute UTC label: ``"2026-10-04 06:47 UTC"``.

    Absolute and in UTC on purpose. A relative phrase ("2h ago") is wrong the
    moment it is cached, and the reader's local zone is known only to the
    client, so both of those stay client-side (see the package docstring). This
    is the label for a client that renders the string as-is. A naive datetime
    is taken to already be UTC, which is how this codebase records instants.
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _parse_timestamp(value: datetime | str | None) -> datetime | None:
    """Parse an ISO 8601 string or pass through an existing datetime.

    Handles the trailing ``Z`` suffix (RFC 3339) that ``fromisoformat`` rejects
    on Python <3.11. Returns ``None`` for anything unparseable rather than
    raising: to the caller a malformed timestamp is exactly as unknown as a
    missing one, and both must render as unknown rather than as a measurement.

    They are not equally *normal*, though. A missing timestamp is an ordinary
    state (nothing has started yet); a malformed one is a data defect that
    nobody would otherwise see, because its only symptom is a duration quietly
    going missing. So the malformed case is logged and the missing one is not.
    """
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        logger.warning("Unparseable timestamp %r; reporting duration as unknown", value)
        return None


def compute_duration_seconds(
    started_at: datetime | str | None,
    *,
    now: datetime | str | None = None,
) -> float | None:
    """Elapsed time for something that is still running: ``now - started_at``.

    The single definition of "how long has this been running" shared by the
    execution and session read paths (``executions/queries.py`` and
    ``sessions.py``), so the two surfaces can no longer disagree about a phase
    or session that is live at the moment of the read.

    Terminal phases/sessions are NOT this function's job -- they keep whatever
    duration was recorded at completion. This only covers the gap where no
    completion has happened yet, so there is nothing stored to read: without
    it, a running phase reports a duration frozen at whatever it was when it
    started (or ``None``), indistinguishable from a hang. That ambiguity got
    six healthy workflow runs cancelled on 2026-09-01 after a frozen duration
    reading was misread as one.

    Returns ``None`` when ``started_at`` is missing, unparseable, or later than
    the reference instant -- a genuinely unknown duration must never collapse to
    ``0.0``, which looks exactly like a real measurement.
    """
    started = _parse_timestamp(started_at)
    if started is None:
        return None
    # `now` is parsed the same way as `started_at` so a caller closing out a
    # cancelled phase can pass the event's timestamp directly. Without this the
    # elapsed time of a cancelled phase would be measured against the wall
    # clock and keep growing forever after the run ended.
    reference = _parse_timestamp(now) if now is not None else datetime.now(UTC)
    if reference is None:
        return None
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=UTC)
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    elapsed = (reference - started).total_seconds()
    if elapsed < 0:
        # A start in the future means the clock that wrote it and the clock
        # reading it disagree, so the elapsed time is not measurable. Clamping
        # to 0.0 here (as this did) manufactured the exact value the rest of
        # this module exists to stop emitting: a confident "just started" for
        # something that may have been running for an hour.
        logger.warning(
            "started_at %r is after the reference instant %r; reporting duration as unknown",
            started_at,
            reference,
        )
        return None
    return elapsed


_IN_FLIGHT_STATUSES = frozenset({"running"})
"""Statuses that mean "still accruing wall-clock time, no completion recorded"."""


def resolve_deadline(
    started_at: datetime | str | None, timeout_seconds: int | None
) -> datetime | None:
    """When a run that started at ``started_at`` is out of ``timeout_seconds``.

    ``None`` when either half is unknown: a deadline built from a missing start
    or a missing budget is not an early or late deadline, it is not one at all.
    """
    start = _parse_timestamp(started_at)
    if start is None or timeout_seconds is None:
        return None
    return start + timedelta(seconds=timeout_seconds)


def resolve_duration_seconds(
    status: str | None,
    *,
    started_at: datetime | str | None,
    completed_at: datetime | str | None = None,
    recorded_seconds: float | None = None,
    now: datetime | str | None = None,
) -> float | None:
    """How long has this run, as every read surface must answer it.

    One call answers the whole question for an execution, a phase or a session,
    so no caller has to know (or re-derive) the rule. Before this existed each
    surface open-coded its own version and they disagreed: the detail view
    computed a live duration for a running phase while the list view of the
    same phase reported ``None``, and a pending phase reported ``0.0`` -- a
    number that reads as "finished instantly" and is really "never started".

    The answer, in order:

    1. **Still in flight** (``running``/``paused``): elapsed since
       ``started_at``, computed at read time. There is no recorded duration yet
       and there will not be one until it completes.
    2. **Finished, with a duration recorded at completion**: that value. It was
       measured by whoever observed the completion and beats anything derived
       here. ``0.0`` is a legitimate answer -- a phase really can take under a
       millisecond -- which is why "no record" must be ``None`` and not ``0.0``.
    3. **Finished, no recorded duration, but start and end are both known**:
       ``completed_at - started_at``.
    4. **Anything else**: ``None``. Unknown. Never ``0.0``.

    Case 4 covers a pending phase (nothing started), a run that ended without
    anyone recording how long it took, and both timestamp defects
    (unparseable, or a start after the end). Every one of them used to arrive
    at some surface as ``0.0``.
    """
    if status in _IN_FLIGHT_STATUSES:
        return compute_duration_seconds(started_at, now=now)
    if recorded_seconds is not None:
        return recorded_seconds
    if completed_at is None:
        return None
    return compute_duration_seconds(started_at, now=completed_at)


_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def format_phase(phase_id: str | None) -> str | None:
    """Render a phase id as a human-readable label.

    Slug ids title-case: ``"research_phase" -> "Research Phase"``,
    ``"fix-bug" -> "Fix Bug"``, ``"detect" -> "Detect"``.

    UUID ids (workflow phase runtime identifiers) render as the first hex
    segment with a ``Phase`` prefix: ``"39574120-df6e-..." -> "Phase 39574120"``,
    since title-casing a UUID produces garbage and no slug is available at this
    layer. Callers with workflow context should prefer the real phase name.

    Returns ``None`` when input is ``None`` so callers can pass-through.
    """
    if phase_id is None:
        return None
    raw = phase_id.strip()
    if not raw:
        return raw
    if _UUID_RE.fullmatch(raw):
        return f"Phase {raw.split('-', 1)[0]}"
    words = raw.replace("_", " ").replace("-", " ").split()
    return " ".join(word.capitalize() for word in words) if words else raw


def format_model_compact(model: str | None) -> str | None:
    """Render a Claude model id as a compact display name.

    ``"claude-sonnet-4-6" -> "Sonnet 4.6"``,
    ``"claude-opus-4-20250514" -> "Opus 4 (20250514)"`` is intentionally not
    done; we only collapse the well-known ``claude-{family}-{version...}`` shape
    so unknown ids round-trip unchanged.

    Returns ``None`` when input is ``None`` so callers can pass-through.
    """
    if model is None:
        return None
    raw = model.strip()
    if not raw:
        return raw
    if not raw.startswith("claude-"):
        return raw
    parts = raw[len("claude-") :].split("-")
    if len(parts) < 2:
        return raw
    family = parts[0]
    version_parts = parts[1:]
    # Only collapse short numeric segments (single major plus optional minor).
    # Dated suffixes like "20250514" or any non-numeric segment leave the id
    # unchanged so we never mangle published model identifiers.
    if not all(p.isdigit() and len(p) <= 2 for p in version_parts):
        return raw
    version = ".".join(version_parts)
    return f"{family.title()} {version}"


def format_repos(repos: list[str] | tuple[str, ...] | None) -> str | None:
    """Render stored repositories as a compact ``owner/repo`` label.

    Entries may be in any shape ``owner_repo`` accepts (full URL, ``.git``,
    ``git@`` remote, ``owner/repo`` shorthand). The label keeps the owner, so
    two orgs' ``api`` repos stay distinguishable.

    One repo: ``"https://github.com/acme/foo" -> "acme/foo"``.
    Multiple: first repo + ``+N`` (``["acme/foo", "acme/bar"] -> "acme/foo +1"``).
    An entry that names no repo is shown as written, without its slashes.
    Empty or ``None`` returns ``None``.
    """
    if not repos:
        return None
    items = [r.strip() for r in repos if r and r.strip()]
    if not items:
        return None
    first = owner_repo(items[0]) or items[0].strip("/")
    if len(items) == 1:
        return first
    return f"{first} +{len(items) - 1}"


#: How long a one-line task summary may be before it is ellipsised (#1075).
TASK_SUMMARY_MAX_CHARS = 80


def format_task_summary(task: str | None, max_chars: int = TASK_SUMMARY_MAX_CHARS) -> str | None:
    """Render a run's task as one line a list row can show (#1075).

    Every run of space (newlines and tabs included) collapses to one space,
    and text longer than ``max_chars`` is cut to exactly ``max_chars`` with a
    trailing ``…``. Short text is returned as written, apart from the
    collapsing. ``None`` and blank text
    return ``None``: a run asked nothing has no summary.
    """
    if task is None:
        return None
    line = " ".join(task.split())
    if not line:
        return None
    if len(line) <= max_chars:
        return line
    return f"{line[: max_chars - 1].rstrip()}…"


def format_exit_code(exit_code: int | None) -> str:
    """Render a process exit status so nobody has to decode it by hand.

    Callers hold an ``exit_code`` from the workspace isolation port and want to
    put it in a message. That integer carries three different meanings and the
    reader is expected to know which is which - so this decides, once, here:

    ==========  =====================  =====================================
    Value       Renders as             Means
    ==========  =====================  =====================================
    ``0``/``3`` ``"0"`` / ``"3"``      the process exited with that status
    ``-11``     ``"-11 (SIGSEGV)"``    the process was killed by that signal
    ``-1``      ``"-1 (no exit        no status was ever collected
                status)"``
    ==========  =====================  =====================================

    A negative value is CPython's documented ``Popen.returncode`` convention:
    ``-N`` means the child was terminated by signal ``N``. Issue #1295 is the
    cost of not saying so - repeated ``exit -11`` reports that an operator had
    to recognise as SIGSEGV unaided, on a failure class that was already
    expensive.

    ``None`` is the same fact arriving by the other route: CPython types a
    ``returncode`` as ``int | None`` and leaves it ``None`` until the process
    is reaped, so a caller holding one has no status either. Taking it here
    rather than making every caller pick a stand-in keeps that decision in
    one place.

    ``-1`` is the exception, and it is not a signal. Every isolation provider
    writes ``exit_code=-1`` as a sentinel for "we never got a status at all"
    (a missing container, a timeout, a raised exception), so decoding it as
    SIGHUP - which is what the arithmetic alone would say - would invent a
    cause that never happened. Fabricating a plausible one on a diagnostic
    path is worse than the bare number this replaces, so it is named for what
    it is instead.

    The signal is named and NOT described. ``signal.strsignal`` is the
    obvious way to add "Segmentation fault" after the name and it is the
    wrong one: its text comes from the host C library, so glibc says
    ``"Segmentation fault"`` where macOS says ``"Segmentation fault: 11"``,
    and both are localised. Asserting on that renders a test green on CI's
    Linux and red on a macOS checkout of the same commit - which is where
    this landed (#1331), and it teaches people that a local failure means
    nothing. ``Signals(n).name`` is Python's own number-to-name mapping and
    is stable everywhere, so it is the whole rendering. Do not reintroduce a
    description, from ``strsignal`` or from a hand-kept table beside it.

    Positive codes render exactly as before, so existing messages that carry
    one are unchanged.

    WHOSE status this is is a separate question and deliberately not answered
    here: for a ``docker exec`` the negative code belongs to the local
    ``docker`` client process, not to the command inside the container (a
    contained process killed by a signal comes back as a POSITIVE ``128+N``).
    That distinction is what #1295 turns on, but it depends on the caller's
    transport, which a formatter cannot see.
    """
    if exit_code is None or exit_code == _NO_EXIT_STATUS:
        return "no exit status" if exit_code is None else f"{exit_code} (no exit status)"
    if exit_code >= 0:
        return str(exit_code)
    signal_number = -exit_code
    try:
        named = signal.Signals(signal_number)
    except ValueError:
        return f"{exit_code} (unknown signal {signal_number})"
    return f"{exit_code} ({named.name})"


ALIAS_ARROW = "\u2192"
"""Separates a definition's alias from its resolved id (a right arrow, never
an em dash)."""


def format_model_definition(model: str | None) -> str | None:
    """Render a DEFINED model with what its alias resolves to.

    ``"gpt-sol" -> "gpt-sol \u2192 gpt-6.1-sol"``, ``"opus" -> "opus \u2192
    claude-opus-5-5"``. A concrete or unknown id round-trips unchanged and
    ``None`` stays ``None``. Definition surfaces only: a run-time surface shows
    the OBSERVED model, never an alias target (ADR-067 D9).
    """
    resolution = resolve_model_alias(model)
    if resolution is None:
        return model
    return f"{resolution.alias} {ALIAS_ARROW} {resolution.target}"


#: Shown in place of a stored model that is unset.
DEFAULT_MODEL_LABEL = "default"

#: Shown for a phase whose provider has no default model and that names none.
NO_MODEL_LABEL = "no model"


def format_phase_model_definition(resolution: PhaseModelResolution) -> str:
    """Render a phase definition's model as the chain execution follows.

    ``opus`` -> ``opus \u2192 claude-opus-5-5``; a stale ``opus`` on a codex
    phase -> ``opus \u2192 gpt-sol \u2192 gpt-6.1-sol``; unset on codex ->
    ``default \u2192 gpt-sol \u2192 gpt-6.1-sol``; a concrete id -> itself;
    no usable model and no default to give it -> ``no model``.
    """
    if resolution.effective is None:
        return NO_MODEL_LABEL
    parts: list[str] = []
    if resolution.substituted:
        stored = (resolution.stored or "").strip()
        parts.append(stored or DEFAULT_MODEL_LABEL)
    parts.append(resolution.effective)
    if resolution.alias is not None:
        parts.append(resolution.alias.target)
    return f" {ALIAS_ARROW} ".join(parts)
