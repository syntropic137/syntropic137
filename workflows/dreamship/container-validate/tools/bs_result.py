# pyright: strict
"""Structured result models, bs store lookup, and atomic result IO.

Reads ``result.json`` from ``bs``'s per-run store directory (ignoring stale
directories from earlier runs or mismatched job ids), copies non-empty
``result.json`` / ``tests.jsonl`` evidence beside ``bs-result.json``, and
writes ``bs-result.json`` atomically. Stdlib only.
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from bs_coordinator import RemoteCancel  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Mapping

    from bs_supervise import Seen

RESULT_FILE: Final = "bs-result.json"
LOG_FILE: Final = "bs.log"
TIMED_OUT_EXIT: Final = 124
CANCELLED_EXIT: Final = 130
REFUSED_EXIT: Final = 2


class StepStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    REFUSED = "refused"
    INFRA = "infra"
    UNKNOWN = "unknown"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


EXIT_STATUS: Final = {
    0: StepStatus.PASSED,
    1: StepStatus.FAILED,
    2: StepStatus.REFUSED,
    3: StepStatus.INFRA,
    4: StepStatus.UNKNOWN,
}


@dataclass(frozen=True)
class Cleanup:
    process_group_killed: bool = False
    survivors: int = 0
    remote_cancel: RemoteCancel = RemoteCancel.NOT_NEEDED
    remote_cancel_detail: str = ""


@dataclass(frozen=True)
class Counts:
    passed: int = 0
    failed: int = 0
    ignored: int = 0


@dataclass(frozen=True)
class StepResult:
    schema: int
    label: str
    run_tag: str
    argv: list[str]
    status: StepStatus
    exit_code: int | None
    outcome: str | None
    job_id: str | None
    repo: str | None
    snapshot_sha: str | None
    worker: str | None
    duration_s: float
    remote_wall_secs: float | None
    cache_hits: int
    cache_why: str | None
    counts: Counts
    log_uri: str | None
    result_dir: str | None
    slot: int | None
    cleanup: Cleanup = field(default_factory=Cleanup)


@dataclass(frozen=True)
class BsRecord:
    outcome: str | None = None
    job_id: str | None = None
    repo: str | None = None
    snapshot_sha: str | None = None
    worker: str | None = None
    remote_wall_secs: float | None = None
    cache_slot: str | None = None
    cache_why: str | None = None
    counts: Counts = field(default_factory=Counts)


def read_bs_record(result_dir: Path | None) -> BsRecord:
    if result_dir is None:
        return BsRecord()
    try:
        loaded: object = json.loads((result_dir / "result.json").read_text())
    except (OSError, ValueError):
        return BsRecord()
    if not isinstance(loaded, dict):
        return BsRecord()
    rec = cast("Mapping[str, object]", loaded)
    cache = _obj(rec.get("cache"))
    counts = _obj(rec.get("counts"))
    source = _obj(rec.get("source"))
    return BsRecord(
        outcome=_str(rec.get("outcome")),
        job_id=_str(rec.get("job_id")),
        repo=_str(rec.get("repo")),
        snapshot_sha=_str(rec.get("snapshot_sha")) or _str(source.get("commit")),
        worker=_str(rec.get("worker")),
        remote_wall_secs=_num(rec.get("remote_wall_secs")),
        cache_slot=_str(cache.get("slot")),
        cache_why=_str(cache.get("why")),
        counts=Counts(
            passed=int(_num(counts.get("passed")) or 0),
            failed=int(_num(counts.get("failed")) or 0),
            ignored=int(_num(counts.get("ignored")) or 0),
        ),
    )


def _obj(value: object) -> Mapping[str, object]:
    return cast("Mapping[str, object]", value) if isinstance(value, dict) else {}


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def existing_result_dirs(store: Path) -> frozenset[Path]:
    if not store.is_dir():
        return frozenset()
    return frozenset(p for p in store.glob("*") if (p / "result.json").is_file())


def _matches_job(result_dir: Path, job_id: str | None) -> bool:
    if job_id is None:
        return True
    rec_id = read_bs_record(result_dir).job_id
    return rec_id is None or rec_id == job_id


def newest_result_dir(
    store: Path, ignore: frozenset[Path] = frozenset(), job_id: str | None = None
) -> Path | None:
    dirs = [
        p
        for p in store.glob("*")
        if p not in ignore and (p / "result.json").is_file() and _matches_job(p, job_id)
    ]
    if job_id is not None:
        exact = [p for p in dirs if read_bs_record(p).job_id == job_id]
        if exact:
            dirs = exact
    return max(dirs, key=lambda p: p.stat().st_mtime) if dirs else None


def resolve_result_dir(
    seen: Seen, store: Path | None, before_dirs: frozenset[Path] = frozenset()
) -> Path | None:
    if seen.result_dir:
        candidate = Path(seen.result_dir)
        return candidate if _matches_job(candidate, seen.job_id) else None
    if store is None:
        return None
    return newest_result_dir(store, ignore=before_dirs, job_id=seen.job_id)


def keep_evidence(result_dir: Path | None, out: Path) -> None:
    """Copy bs's non-empty result files next to bs-result.json, as ``job-*``."""
    if result_dir is None:
        return
    for name in ("result.json", "tests.jsonl"):
        src = result_dir / name
        if src.is_file() and src.stat().st_size > 0:
            (out / f"job-{name}").write_bytes(src.read_bytes())


def step_exit_code(result: StepResult) -> int:
    if result.status is StepStatus.TIMED_OUT:
        return TIMED_OUT_EXIT
    if result.status is StepStatus.CANCELLED:
        return CANCELLED_EXIT
    return result.exit_code if result.exit_code is not None else 1


def write_result(out: Path, result: StepResult) -> None:
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / f".{RESULT_FILE}.tmp"
    tmp.write_text(json.dumps(asdict(result), indent=2, sort_keys=True) + "\n")
    tmp.replace(out / RESULT_FILE)


def write_refusal(out: Path, bs_args: list[str], reason: str) -> None:
    """A refused step still leaves its record: nothing ran, and why."""
    out.mkdir(parents=True, exist_ok=True)
    record = {"schema": 1, "status": StepStatus.REFUSED.value, "argv": bs_args, "reason": reason}
    (out / RESULT_FILE).write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
