"""Unit tests for bs_result: result.json parsing, stale-dir rejection, and atomic IO."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

pytestmark = pytest.mark.unit

_TOOLS = Path(__file__).resolve().parents[1]


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, _TOOLS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sup = _load("bs_supervise")
res = _load("bs_result")


def test_read_bs_record_parses_fields_and_ignores_corrupt_json(tmp_path: Path) -> None:
    d = tmp_path / "run1"
    d.mkdir()
    (d / "result.json").write_text(
        json.dumps(
            {
                "outcome": "PASS",
                "job_id": "job-1",
                "repo": "AweHelm/x",
                "source": {"commit": "abc123"},
                "worker": "w1",
                "remote_wall_secs": 9.5,
                "cache": {"slot": "s1", "why": "hit"},
                "counts": {"passed": 10, "failed": 0, "ignored": 2},
            }
        )
    )
    rec = res.read_bs_record(d)
    assert (rec.outcome, rec.job_id, rec.snapshot_sha, rec.cache_slot) == (
        "PASS",
        "job-1",
        "abc123",
        "s1",
    )
    assert rec.counts == res.Counts(passed=10, failed=0, ignored=2)

    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "result.json").write_text("{not-json")
    assert res.read_bs_record(bad) == res.BsRecord()
    assert res.read_bs_record(None) == res.BsRecord()


def test_resolve_result_dir_ignores_stale_dirs_and_mismatched_job_id(tmp_path: Path) -> None:
    prior = tmp_path / "prior"
    prior.mkdir()
    (prior / "result.json").write_text(json.dumps({"job_id": "job-old", "outcome": "PASS"}))
    before = res.existing_result_dirs(tmp_path)
    assert res.resolve_result_dir(sup.Seen(), tmp_path, before) is None

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (fresh / "result.json").write_text(json.dumps({"job_id": "job-new", "outcome": "FAIL"}))
    assert res.resolve_result_dir(sup.Seen(job_id="job-new"), tmp_path, before) == fresh
    assert res.resolve_result_dir(sup.Seen(job_id="job-other"), tmp_path, before) is None

    newer = tmp_path / "job-b"
    newer.mkdir()
    (newer / "result.json").write_text(json.dumps({"job_id": "job-b", "outcome": "PASS"}))
    assert res.resolve_result_dir(sup.Seen(job_id="job-new"), tmp_path, before) == fresh
    assert res.resolve_result_dir(sup.Seen(job_id="job-b"), tmp_path, before) == newer


def test_keep_evidence_copies_only_non_empty_files(tmp_path: Path) -> None:
    rdir, out = tmp_path / "r", tmp_path / "out"
    rdir.mkdir()
    out.mkdir()
    (rdir / "result.json").write_text('{"outcome":"PASS"}')
    (rdir / "tests.jsonl").write_text("")
    res.keep_evidence(rdir, out)
    assert (out / "job-result.json").read_text() == '{"outcome":"PASS"}'
    assert not (out / "job-tests.jsonl").exists()


def test_write_result_write_refusal_and_step_exit_code(tmp_path: Path) -> None:
    out = tmp_path / "out"
    sample = res.StepResult(
        schema=1,
        label="bs",
        run_tag="syn:e1",
        argv=["bs"],
        status=res.StepStatus.TIMED_OUT,
        exit_code=None,
        outcome=None,
        job_id=None,
        repo=None,
        snapshot_sha=None,
        worker=None,
        duration_s=1.0,
        remote_wall_secs=None,
        cache_hits=0,
        cache_why=None,
        counts=res.Counts(),
        log_uri=None,
        result_dir=None,
        slot=0,
    )
    res.write_result(out, sample)
    assert json.loads((out / "bs-result.json").read_text())["status"] == "timed_out"
    assert res.step_exit_code(sample) == res.TIMED_OUT_EXIT

    ref = tmp_path / "ref"
    res.write_refusal(ref, ["bad"], "nope")
    assert json.loads((ref / "bs-result.json").read_text())["status"] == "refused"
