"""The validate phase passes only on real evidence: every bs job green, 0 survivors, a walked tour."""

from __future__ import annotations

import importlib.util
import json
import sys
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path
    from types import ModuleType

pytestmark = pytest.mark.unit


def _load() -> ModuleType:
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "verdict.py"
    spec = importlib.util.spec_from_file_location("verdict", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["verdict"] = module
    spec.loader.exec_module(module)
    return module


verdict = _load()


def _bs(
    root: Path,
    label: str,
    status: str = "passed",
    survivors: int = 0,
    outcome: str | None = "PASS",
) -> None:
    out = root / "bs" / label
    out.mkdir(parents=True)
    record = {
        "label": label,
        "status": status,
        "outcome": outcome if status == "passed" else "BUILD_FAIL",
        "job_id": "0" * 32,
        "cleanup": {"survivors": survivors, "remote_cancel": "not_needed"},
    }
    (out / "bs-result.json").write_text(json.dumps(record))


def _walk(
    root: Path,
    status: str = "passed",
    video: bool = True,
    media: bool = True,
    page_errors: list[str] | None = None,
    failures: list[str] | None = None,
) -> None:
    out = root / "walkthrough"
    out.mkdir(parents=True)
    if media:
        (out / "01-home.png").write_bytes(b"\x89PNG\r\n")
        if video:
            (out / "walkthrough.webm").write_bytes(b"\x1a\x45\xdf\xa3")
    record = {
        "status": status,
        "shots": [{"file": "01-home.png"}],
        "video": {"file": "walkthrough.webm"} if video else None,
        "console_errors": [],
        "page_errors": page_errors or [],
        "failed_requests": [],
        "failures": failures or [],
    }
    (out / "walkthrough.json").write_text(json.dumps(record))


def test_all_green_evidence_passes(tmp_path: Path) -> None:
    _bs(tmp_path, "test")
    _walk(tmp_path)
    assert verdict.main(["--artifacts", str(tmp_path)]) == 0
    record = json.loads((tmp_path / "validation.json").read_text())
    assert record["passed"] is True
    assert "PASS" in (tmp_path / "validate.md").read_text()


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        (lambda p: (_bs(p, "t", status="failed"), _walk(p)), "bs t: failed"),
        (lambda p: (_bs(p, "t", outcome=None), _walk(p)), "bs t: passed (None)"),
        (lambda p: (_bs(p, "t", outcome="BUILD_FAIL"), _walk(p)), "bs t: passed (BUILD_FAIL)"),
        (lambda p: (_bs(p, "t", survivors=1), _walk(p)), "survived"),
        (
            lambda p: (
                _bs(p, "t"),
                (p / "bs" / "t" / "bs-result.json").write_text(
                    json.dumps({"label": "t", "status": "passed", "outcome": "PASS"})
                ),
                _walk(p),
            ),
            "missing or invalid cleanup.survivors",
        ),
        (
            lambda p: (
                _bs(p, "t"),
                _walk(p),
                (p / "walkthrough" / "walkthrough.json").write_text("{"),
            ),
            "malformed walkthrough.json",
        ),
        (lambda p: (_bs(p, "t"), _walk(p, status="skipped")), "walkthrough: skipped"),
        (lambda p: (_bs(p, "t"), _walk(p, video=False)), "without screenshots or video"),
        (lambda p: (_bs(p, "t"), _walk(p, media=False)), "missing or empty media"),
        (lambda p: (_bs(p, "t"), _walk(p, page_errors=["err"])), "browser/request error"),
        (lambda p: (_bs(p, "t"), _walk(p, failures=["bad"])), "recorded failure"),
        (lambda p: _walk(p), "no bs job ran"),
        (lambda p: _bs(p, "t"), "no walkthrough ran"),
        # The exec stream was cut and docker exec said 0: the step dir has a log, no result.
        (
            lambda p: (
                _bs(p, "t"),
                (p / "bs" / "cut").mkdir(),
                (p / "bs" / "cut" / "bs.log").write_text("queued\n"),
                _walk(p),
            ),
            "bs cut: no bs-result.json",
        ),
    ],
)
def test_missing_or_red_evidence_fails(tmp_path: Path, setup: object, reason: str) -> None:
    assert callable(setup)
    setup(tmp_path)
    assert verdict.main(["--artifacts", str(tmp_path)]) == 1
    record = json.loads((tmp_path / "validation.json").read_text())
    assert record["passed"] is False
    assert any(reason in r for r in record["reasons"])


def test_malformed_evidence_overwrites_prior_pass_deliverables(tmp_path: Path) -> None:
    _bs(tmp_path, "t")
    _walk(tmp_path)
    assert verdict.main(["--artifacts", str(tmp_path)]) == 0
    assert json.loads((tmp_path / "validation.json").read_text())["passed"] is True

    (tmp_path / "walkthrough" / "walkthrough.json").write_text("[" * 2000)
    assert verdict.main(["--artifacts", str(tmp_path)]) == 1
    assert json.loads((tmp_path / "validation.json").read_text())["passed"] is False
    assert "FAIL" in (tmp_path / "validate.md").read_text()
