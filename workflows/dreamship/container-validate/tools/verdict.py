#!/usr/bin/env python3
# pyright: strict
"""Bundle the validate phase's evidence into one pass/fail record.

Reads every ``bs-result.json`` under ``<artifacts>/bs/`` and
``<artifacts>/walkthrough/walkthrough.json``, and writes
``<artifacts>/validation.json`` plus ``<artifacts>/validate.md`` (the phase's
readable deliverable). Exit 0 only when every `bs` job passed, the walkthrough
passed, and no `bs` process survived. A skipped walkthrough is not a pass.

Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

VALIDATION_FILE: Final = "validation.json"
SUMMARY_FILE: Final = "validate.md"


@dataclass(frozen=True)
class BsJob:
    label: str
    status: str
    outcome: str | None
    job_id: str | None
    snapshot_sha: str | None
    worker: str | None
    duration_s: float | None
    survivors: int | None
    remote_cancel: str


@dataclass(frozen=True)
class Walk:
    status: str
    shots: list[str]
    video: str | None
    errors: int
    failures: list[str]


@dataclass(frozen=True)
class Validation:
    schema: int
    passed: bool
    reasons: list[str]
    bs: list[BsJob]
    walkthrough: Walk | None


def _load(path: Path) -> Mapping[str, object]:
    loaded: object = json.loads(path.read_text())
    if not isinstance(loaded, dict):
        raise ValueError(f"{path}: not a JSON object")
    return cast("Mapping[str, object]", loaded)


def _s(rec: Mapping[str, object], key: str) -> str | None:
    value = rec.get(key)
    return value if isinstance(value, str) else None


def _obj(value: object) -> Mapping[str, object]:
    empty: Mapping[str, object] = {}
    return cast("Mapping[str, object]", value) if isinstance(value, dict) else empty


def _list(value: object) -> list[object]:
    return cast("list[object]", value) if isinstance(value, list) else []


def read_bs(path: Path) -> BsJob:
    rec = _load(path)
    cleanup = _obj(rec.get("cleanup"))
    survivors = cleanup.get("survivors")
    duration = rec.get("duration_s")
    return BsJob(
        label=_s(rec, "label") or path.parent.name,
        status=_s(rec, "status") or "unknown",
        outcome=_s(rec, "outcome"),
        job_id=_s(rec, "job_id"),
        snapshot_sha=_s(rec, "snapshot_sha"),
        worker=_s(rec, "worker"),
        duration_s=float(duration) if isinstance(duration, int | float) else None,
        survivors=(
            survivors
            if isinstance(survivors, int) and not isinstance(survivors, bool) and survivors >= 0
            else None
        ),
        remote_cancel=_s(cleanup, "remote_cancel") or "not_needed",
    )


def read_walk(path: Path) -> Walk:
    rec = _load(path)
    shots: list[str] = []
    for shot in _list(rec.get("shots")):
        if isinstance(shot, dict):
            name = cast("Mapping[str, object]", shot).get("file")
            if isinstance(name, str):
                shots.append(name)
    video_raw = rec.get("video")
    video = None
    if isinstance(video_raw, dict):
        video = _s(cast("Mapping[str, object]", video_raw), "file")
    errors = sum(
        len(_list(rec.get(k))) for k in ("console_errors", "page_errors", "failed_requests")
    )
    return Walk(
        status=_s(rec, "status") or "unknown",
        shots=shots,
        video=video,
        errors=errors,
        failures=[f for f in _list(rec.get("failures")) if isinstance(f, str)],
    )


def _read_all_bs(artifacts: Path) -> tuple[list[BsJob], list[str]]:
    jobs: list[BsJob] = []
    errors: list[str] = []
    for path in sorted((artifacts / "bs").glob("*/bs-result.json")):
        try:
            jobs.append(read_bs(path))
        except (OSError, ValueError, RecursionError, OverflowError) as exc:
            errors.append(f"bs {path.parent.name}: malformed bs-result.json ({exc})")
    return jobs, errors


def _read_walk_safe(walk_file: Path) -> tuple[Walk | None, list[str]]:
    if not walk_file.is_file():
        return None, []
    try:
        return read_walk(walk_file), []
    except (OSError, ValueError, RecursionError, OverflowError) as exc:
        return None, [f"walkthrough: malformed walkthrough.json ({exc})"]


def judge(artifacts: Path) -> Validation:
    jobs, bs_parse_errors = _read_all_bs(artifacts)
    unfinished = _unfinished(artifacts)
    walk_dir = artifacts / "walkthrough"
    walk, walk_parse_errors = _read_walk_safe(walk_dir / "walkthrough.json")
    bs_reasons = bs_parse_errors if (bs_parse_errors and not jobs) else _bs_reasons(jobs)
    if bs_parse_errors and jobs:
        bs_reasons = [*bs_reasons, *bs_parse_errors]
    walk_reasons = walk_parse_errors or _walk_reasons(walk, walk_dir)
    reasons = [*bs_reasons, *unfinished, *walk_reasons]
    return Validation(schema=1, passed=not reasons, reasons=reasons, bs=jobs, walkthrough=walk)


def _unfinished(artifacts: Path) -> list[str]:
    """A bs step dir with no bs-result.json never finished, whatever its exit code said."""
    root = artifacts / "bs"
    if not root.is_dir():
        return []
    return [
        f"bs {d.name}: no bs-result.json (the step never finished)"
        for d in sorted(root.iterdir())
        if d.is_dir() and not (d / "bs-result.json").is_file()
    ]


def _bs_reasons(jobs: list[BsJob]) -> list[str]:
    if not jobs:
        return ["no bs job ran"]
    reasons: list[str] = []
    for job in jobs:
        if job.status != "passed" or job.outcome != "PASS":
            reasons.append(f"bs {job.label}: {job.status} ({job.outcome})")
        if job.survivors is None:
            reasons.append(f"bs {job.label}: missing or invalid cleanup.survivors")
        elif job.survivors:
            reasons.append(f"bs {job.label}: {job.survivors} process group(s) survived")
    return reasons


def _nonempty_media(walk_dir: Path, rel: str) -> bool:
    if not rel or Path(rel).is_absolute():
        return False
    root = walk_dir.resolve()
    target = (walk_dir / rel).resolve()
    return target.is_relative_to(root) and target.is_file() and target.stat().st_size > 0


def _missing_media(walk_dir: Path, walk: Walk) -> list[str]:
    names = [*walk.shots, walk.video] if walk.video is not None else list(walk.shots)
    return [f for f in names if not _nonempty_media(walk_dir, f)]


def _walk_reasons(walk: Walk | None, walk_dir: Path) -> list[str]:
    if walk is None:
        return ["no walkthrough ran"]
    reasons: list[str] = []
    if walk.status != "passed":
        reasons.append(f"walkthrough: {walk.status}")
    if walk.errors:
        reasons.append(f"walkthrough: {walk.errors} browser/request error(s)")
    if walk.failures:
        reasons.append(f"walkthrough: {len(walk.failures)} recorded failure(s)")
    if not walk.shots or walk.video is None:
        reasons.append("walkthrough passed without screenshots or video")
    elif missing := _missing_media(walk_dir, walk):
        reasons.append(f"walkthrough: missing or empty media ({', '.join(missing)})")
    return reasons


def summary(v: Validation) -> str:
    lines = [f"# DreamShip container validation: {'PASS' if v.passed else 'FAIL'}", ""]
    lines += [f"- {r}" for r in v.reasons] or ["- every gate passed"]
    lines += ["", "## bs jobs (off-tower, caller syn:<execution>)", ""]
    lines += [
        "| label | status | outcome | job | worker | s | survivors |",
        "|---|---|---|---|---|---|---|",
    ]
    for j in v.bs:
        lines.append(
            f"| {j.label} | {j.status} | {j.outcome} | {j.job_id} | {j.worker} "
            f"| {j.duration_s} | {j.survivors} |"
        )
    if v.walkthrough:
        w = v.walkthrough
        lines += ["", f"## Walkthrough: {w.status}", "", f"- video: `walkthrough/{w.video}`"]
        lines += [f"- screenshot: `walkthrough/{s}`" for s in w.shots]
        lines += [f"- errors: {w.errors}"] + [f"- {f}" for f in w.failures]
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--artifacts", type=Path, required=True)
    ns = p.parse_args(argv)
    artifacts: Path = ns.artifacts
    v = judge(artifacts)
    (artifacts / VALIDATION_FILE).write_text(json.dumps(asdict(v), indent=2, sort_keys=True) + "\n")
    (artifacts / SUMMARY_FILE).write_text(summary(v))
    print(f"verdict: {'PASS' if v.passed else 'FAIL'} {'; '.join(v.reasons)}", file=sys.stderr)
    return 0 if v.passed else 1


if __name__ == "__main__":
    sys.exit(main())
