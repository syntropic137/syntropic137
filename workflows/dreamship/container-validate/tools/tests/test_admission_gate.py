"""The 0-token admission gate admits only on full evidence, and holds on anything it cannot read."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path
    from types import ModuleType

pytestmark = pytest.mark.unit


def _load() -> ModuleType:
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "admission_gate.py"
    spec = importlib.util.spec_from_file_location("admission_gate", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["admission_gate"] = module
    spec.loader.exec_module(module)
    return module


gate = _load()


def _git(*args: str, cwd: Path) -> None:
    env = {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    }
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=env)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    origin, clone = tmp_path / "origin.git", tmp_path / "clone"
    origin.mkdir()
    _git("init", "-q", "--bare", cwd=origin)
    clone.mkdir()
    _git("init", "-q", cwd=clone)
    _git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t.invalid",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
        cwd=clone,
    )
    _git("remote", "add", "origin", str(origin), cwd=clone)
    _git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=clone)
    return clone


def _evidence(
    root: Path, *, passed: bool = True, bs: object = None, veto: bool = False, reviews: object = 1
) -> Path:
    ev = root / "evidence"
    ev.mkdir()
    jobs = [{"label": "t", "survivors": 0}] if bs is None else bs
    (ev / "validation.json").write_text(json.dumps({"passed": passed, "bs": jobs}))
    (ev / "clarity.json").write_text(json.dumps({"veto": veto}))
    (ev / "review.json").write_text(json.dumps({"reviews": reviews, "verdict": "approve"}))
    return ev


def _run(ev: Path, repo: Path, minute: int, *extra: str) -> tuple[int, dict[str, object]]:
    code = gate.main(
        ["--evidence", str(ev), "--repo", str(repo), "--now-minute", str(minute), *extra]
    )
    return code, json.loads((ev / "admission.json").read_text())


def test_full_evidence_no_lock_in_window_admits(tmp_path: Path, repo: Path) -> None:
    code, result = _run(_evidence(tmp_path), repo, minute=31)
    assert (code, result["admit"], result["reasons"], result["p0_in_flight"]) == (
        0,
        True,
        [],
        False,
    )


def test_a_p0_merge_in_flight_holds(tmp_path: Path, repo: Path) -> None:
    _git("push", "-q", "origin", f"HEAD:{gate.P0_REF}", cwd=repo)
    code, result = _run(_evidence(tmp_path), repo, minute=0)
    assert code == 1 and result["p0_in_flight"] is True
    assert any("P0 merge is in flight" in r for r in result["reasons"])  # type: ignore[union-attr]


def test_an_unreadable_origin_holds_fail_closed(tmp_path: Path, repo: Path) -> None:
    _git("remote", "set-url", "origin", str(tmp_path / "gone.git"), cwd=repo)
    code, result = _run(_evidence(tmp_path), repo, minute=0)
    assert code == 1 and result["p0_in_flight"] is None
    assert any("fail-closed" in r for r in result["reasons"])  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("minute", "admit"), [(0, True), (9, True), (10, False), (29, False), (30, True), (45, False)]
)
def test_the_batch_window_is_ten_minutes_after_00_and_30(
    tmp_path: Path, repo: Path, minute: int, admit: bool
) -> None:
    code, _ = _run(_evidence(tmp_path), repo, minute=minute)
    assert (code == 0) is admit


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"passed": False}, "validate phase did not pass"),
        ({"bs": []}, "zero surviving"),
        ({"bs": [{"label": "t", "survivors": 1}]}, "zero surviving"),
        ({"bs": [{"label": "t", "survivors": False}]}, "zero surviving"),
        ({"bs": [{"label": "t"}]}, "zero surviving"),
        ({"veto": True}, "clarity veto"),
        ({"reviews": 2}, "exactly one"),
        ({"reviews": 0}, "exactly one"),
        ({"reviews": True}, "exactly one"),
        ({"reviews": 1.0}, "exactly one"),
        ({"reviews": "1"}, "exactly one"),
        ({"reviews": None}, "exactly one"),
    ],
)
def test_red_or_malformed_evidence_holds(
    tmp_path: Path, repo: Path, kwargs: dict[str, object], reason: str
) -> None:
    code, result = _run(_evidence(tmp_path, **kwargs), repo, minute=0)  # type: ignore[arg-type]
    assert code == 1 and any(reason in r for r in result["reasons"])  # type: ignore[union-attr]


def test_no_evidence_at_all_holds_on_every_count(tmp_path: Path, repo: Path) -> None:
    ev = tmp_path / "empty"
    ev.mkdir()
    code, result = _run(ev, repo, minute=0)
    assert code == 1 and len(result["reasons"]) == 3  # type: ignore[arg-type]


def test_symlink_and_nonregular_evidence_are_rejected(tmp_path: Path, repo: Path) -> None:
    ev = _evidence(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"veto": False}))
    (ev / "clarity.json").unlink()
    (ev / "clarity.json").symlink_to(outside)
    (ev / "review.json").unlink()
    (ev / "review.json").symlink_to(tmp_path / "dangling.json")
    (ev / "validation.json").unlink()
    (ev / "validation.json").mkdir()
    code, result = _run(ev, repo, minute=0)
    assert code == 1 and len(result["reasons"]) == 3  # type: ignore[arg-type]


def test_deep_json_and_oversized_input_replace_stale_admit(tmp_path: Path, repo: Path) -> None:
    ev = _evidence(tmp_path)
    assert _run(ev, repo, minute=0)[0] == 0
    (ev / "review.json").write_text("[" * 5000 + "]" * 5000)
    (ev / "clarity.json").write_text(" " * (gate.MAX_EVIDENCE_BYTES + 16))
    code, result = _run(ev, repo, minute=0)
    assert code == 1 and result["admit"] is False


def test_output_symlink_is_replaced_without_modifying_target(tmp_path: Path, repo: Path) -> None:
    ev = _evidence(tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched")
    (ev / "admission.json").symlink_to(victim)
    code, result = _run(ev, repo, minute=0)
    assert code == 0 and result["admit"] is True
    assert not (ev / "admission.json").is_symlink() and victim.read_text() == "untouched"


def test_interrupted_write_leaves_no_stale_admit_or_temp(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev = _evidence(tmp_path)
    assert _run(ev, repo, minute=0)[0] == 0

    def fail_write(_fd: int, _data: memoryview) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(os, "write", fail_write)
    with pytest.raises(OSError, match="disk full"):
        gate.main(["--evidence", str(ev), "--repo", str(repo), "--now-minute", "0"])
    assert not (ev / "admission.json").exists() and not list(ev.glob(".admission.json.*.tmp"))


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--now-minute", "60"],
        ["--now-minute", "-1"],
        ["--window-minutes", "0"],
        ["--window-minutes", "31"],
    ],
)
def test_out_of_bounds_schedule_args_exit_nonzero(
    tmp_path: Path, repo: Path, bad_args: list[str]
) -> None:
    ev = _evidence(tmp_path)
    with pytest.raises(SystemExit) as exc:
        gate.main(["--evidence", str(ev), "--repo", str(repo), *bad_args])
    assert exc.value.code == 2
