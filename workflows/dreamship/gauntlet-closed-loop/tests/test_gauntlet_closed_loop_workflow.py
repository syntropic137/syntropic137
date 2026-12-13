"""dreamship-gauntlet-closed-loop: the shape the KMS handoff (20261209 s4B, s7) asks for.

Parsed through the platform's own WorkflowDefinition (the registration path),
so a workflow that would be refused at install fails here first. Every rule
below is one of the handoff's hard-won constraints, stated as a test.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from syn_domain.contexts.orchestration._shared.command_phase import PhaseKind
from syn_domain.contexts.orchestration._shared.workflow_definition import WorkflowDefinition

if TYPE_CHECKING:
    from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.value_objects import (
        PhaseDefinition,
    )

pytestmark = pytest.mark.unit

HERE = Path(__file__).resolve().parents[1]
DREAMSHIP = HERE.parent
WORKFLOWS = {
    "gauntlet-closed-loop": HERE / "workflow.yaml",
    "container-validate": DREAMSHIP / "container-validate" / "workflow.yaml",
    "container-validate-probe": DREAMSHIP / "container-validate-probe" / "workflow.yaml",
}
#: Every workflow that fetches the shared tools by pinned commit + sha256.
PINNED = {**WORKFLOWS, "walkthrough-probe": DREAMSHIP / "walkthrough-probe" / "workflow.yaml"}
ORDER = ["freeze", "implement", "integrate", "validate", "clarity", "review", "admit"]


def _phases(name: str = "gauntlet-closed-loop") -> list[PhaseDefinition]:
    return WorkflowDefinition.from_file(WORKFLOWS[name]).get_domain_phases()


def _by_id() -> dict[str, PhaseDefinition]:
    return {p.phase_id: p for p in _phases()}


def test_the_five_gauntlet_phases_run_as_seven_phases_in_order() -> None:
    phases = _phases()
    assert [p.phase_id for p in sorted(phases, key=lambda p: p.order)] == ORDER


def test_validation_and_admission_spend_zero_tokens() -> None:
    """No LLM waits on a build, a capture or a lock (handoff s7: 0-token waiters)."""
    phases = _by_id()
    for pid in ("validate", "admit"):
        assert phases[pid].kind is PhaseKind.COMMAND
        assert phases[pid].model is None
        assert phases[pid].prompt_template is None


def test_opus_does_the_work_and_exactly_one_other_family_reviews() -> None:
    phases = _by_id()
    agents = {pid: p for pid, p in phases.items() if p.kind is PhaseKind.AGENT}
    providers = {pid: str(p.provider) for pid, p in agents.items()}
    assert {pid for pid, prov in providers.items() if prov != "claude"} == {"review"}
    assert {phases[pid].model for pid in agents if pid != "review"} == {"opus"}
    assert "fable" not in {str(p.model).lower() for p in agents.values()}


def test_every_claude_phase_has_a_spend_ceiling() -> None:
    phases = _by_id()
    for pid in ("freeze", "implement", "clarity", "integrate"):
        assert phases[pid].max_cost_usd is not None, pid
        assert phases[pid].max_cost_usd <= 15


def test_the_review_and_the_veto_cannot_change_the_code_they_judge() -> None:
    phases = _by_id()
    assert phases["review"].delivers_repo_changes is False
    assert phases["clarity"].delivers_repo_changes is False
    assert "Do not change the repository" in (phases["clarity"].prompt_template or "")


def test_code_producing_phases_push_to_feature_branch() -> None:
    """Platform completion quarantines unpushed commits; code phases push to feature branch."""
    for name in ("freeze", "implement", "integrate"):
        prompt = (HERE / "phases" / f"{name}.md").read_text()
        assert "Do not push" not in prompt, name
        assert "git push" in prompt, name
        assert "origin main" in prompt and "never `origin main`" in prompt, name


def test_validate_runs_after_integrate_with_deterministic_integration_gates() -> None:
    """Validation, clarity, and review judge the final integrated tree with command gates."""
    assert ORDER.index("integrate") < ORDER.index("validate")
    assert ORDER.index("validate") < ORDER.index("clarity") < ORDER.index("review")
    validate = _by_id()["validate"]
    steps = {s.name: s.run for s in validate.commands}
    assert "pnpm install --frozen-lockfile" in steps["frozen-lockfile"]
    assert "bun scripts/wasm-size-gate.ts --force" in steps["wasm-size-gate"]
    assert '"head_sha"' in steps["verdict"]
    assert '"integration_verified"' in steps["verdict"]


def test_gauntlet_command_phase_timeouts_cover_all_steps() -> None:
    """Phase deadline must be >= sum of sequential step timeouts so late bs jobs keep margin."""
    phases = _by_id()
    for pid in ("validate", "admit"):
        phase = phases[pid]
        assert phase.timeout_seconds is not None
        step_sum = sum(s.timeout_seconds or 0 for s in phase.commands)
        assert step_sum <= phase.timeout_seconds, (
            f"{pid}: step timeouts sum to {step_sum}s > phase timeout {phase.timeout_seconds}s"
        )


def _extract_admit_binding_script() -> str:
    admit = _by_id()["admit"]
    run = next(s.run for s in admit.commands if s.name == "admission")
    match = re.search(r"python3 - \"\$HEAD_SHA\" \"\$E\" <<'PY'\n(.*?)\nPY", run, re.S)
    assert match is not None, "admit step missing SHA-binding check"
    return match.group(1)


def test_admit_rejects_head_drift_and_unverified_integration(tmp_path: Path) -> None:
    """Admission fails closed if HEAD moved after validate/clarity/review or integration lacks proof."""
    script = _extract_admit_binding_script()
    head_a = "a" * 40
    head_b = "b" * 40

    def _run_binding(head: str, evidence_dir: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", script, head, str(evidence_dir)],
            capture_output=True,
            text=True,
            check=False,
        )

    # Matching HEAD + integration_verified=True passes binding check.
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    (ok_dir / "validation.json").write_text(
        json.dumps({"head_sha": head_a, "integration_verified": True, "passed": True})
    )
    (ok_dir / "clarity.json").write_text(json.dumps({"head_sha": head_a, "veto": False}))
    (ok_dir / "review.json").write_text(json.dumps({"head_sha": head_a, "verdict": "approve"}))
    assert _run_binding(head_a, ok_dir).returncode == 0

    # HEAD changed after validation -> HOLD with admission.json written.
    drift_res = _run_binding(head_b, ok_dir)
    assert drift_res.returncode == 1
    drift_rec = json.loads((ok_dir / "admission.json").read_text())
    assert drift_rec["admit"] is False
    assert any("head_sha" in r for r in drift_rec["reasons"])

    # Missing integration_verified=true -> HOLD.
    unverified_dir = tmp_path / "unverified"
    unverified_dir.mkdir()
    (unverified_dir / "validation.json").write_text(
        json.dumps({"head_sha": head_a, "passed": True})
    )
    (unverified_dir / "clarity.json").write_text(json.dumps({"head_sha": head_a, "veto": False}))
    (unverified_dir / "review.json").write_text(
        json.dumps({"head_sha": head_a, "verdict": "approve"})
    )
    unv_res = _run_binding(head_a, unverified_dir)
    assert unv_res.returncode == 1
    unv_rec = json.loads((unverified_dir / "admission.json").read_text())
    assert unv_rec["admit"] is False
    assert any("integration_verified" in r for r in unv_rec["reasons"])


def test_admission_never_merges() -> None:
    """The verdict feeds the merge train; no phase merges, pushes main or enables auto-merge."""
    text = WORKFLOWS["gauntlet-closed-loop"].read_text()
    prompts = "".join(p.read_text() for p in (HERE / "phases").glob("*.md"))
    for forbidden in ("gh pr merge", "--auto", "push origin main", "push --force", "rebase"):
        assert forbidden not in text, forbidden
    assert "never rebase" in prompts and "gh pr merge" not in prompts


def test_the_freeze_refuses_unwired_or_untargeted_work() -> None:
    freeze = (HERE / "phases" / "freeze.md").read_text()
    for must in ("REFUSED:", "bead id", "runtime caller", "$ARGUMENTS"):
        assert must in freeze, must


def _bs_steps(name: str) -> list[tuple[str, str, int | None]]:
    out = []
    for phase in _phases(name):
        for step in phase.commands:
            if "/workspace/.tools/bs_step.py --label" in step.run:
                out.append((step.name, step.run, step.timeout_seconds))
    return out


@pytest.mark.parametrize("name", sorted(WORKFLOWS))
def test_every_bs_step_is_exec_off_the_tower_and_outlives_its_own_timeout(name: str) -> None:
    steps = _bs_steps(name)
    assert steps, f"{name} runs no bs step"
    labels = []
    for step_name, run, step_timeout in steps:
        assert "exec python3 /workspace/.tools/bs_step.py" in run, step_name
        argv = shlex.split(run.split("exec ", 1)[1])
        assert argv[argv.index("--") + 1] == "remote", step_name
        assert "--where" not in argv and "tower" not in argv and "any" not in argv, step_name
        own = float(argv[argv.index("--timeout") + 1])
        assert step_timeout is not None and own < step_timeout, (
            f"{step_name}: bs_step must time out (and clean up) before the platform kills the step"
        )
        labels.append(argv[argv.index("--label") + 1])
    assert len(labels) == len(set(labels)), "each bs step writes its own evidence dir"


@pytest.mark.parametrize("name", sorted(PINNED))
def test_the_tool_fetch_is_pinned_to_a_commit_and_to_these_bytes(name: str) -> None:
    text = PINNED[name].read_text()
    assert "__TOOLS_" not in text
    commits = set(re.findall(r"syntropic137/syntropic137/([0-9a-f]{40})/", text))
    assert len(commits) == 1, commits
    spec = importlib.util.spec_from_file_location(
        "pin_tools", DREAMSHIP / "container-validate" / "pin_tools.py"
    )
    assert spec is not None and spec.loader is not None
    pin = importlib.util.module_from_spec(spec)
    sys.modules["pin_tools"] = pin
    spec.loader.exec_module(pin)
    assert pin.pinned(text, None, PINNED[name]) == text, (
        "tool sha256s are stale: run pin_tools.py <commit>"
    )


def test_admission_reads_the_evidence_the_earlier_phases_write() -> None:
    admit = _by_id()["admit"]
    run = "\n".join(s.run for s in admit.commands)
    for evidence, writer in (
        ("validate/validation.json", "validate"),
        ("clarity/clarity.json", "clarity"),
        ("review/review.json", "review"),
    ):
        assert evidence in run
        assert writer in ORDER[: ORDER.index("admit")]
    assert "clarity.json" in (HERE / "phases" / "clarity.md").read_text()
    assert "review.json" in (HERE / "phases" / "review.md").read_text()
    assert "admission_gate.py" in run


def test_the_walkthrough_probe_is_repo_free_zero_token_and_keeps_the_video() -> None:
    definition = WorkflowDefinition.from_file(PINNED["walkthrough-probe"])
    (phase,) = definition.get_domain_phases()
    assert phase.kind is PhaseKind.COMMAND and phase.clone_repos is False
    walk = next(s for s in phase.commands if s.name == "walkthrough")
    assert "--out /workspace/artifacts/output/walkthrough" in " ".join(walk.run.split())
    assert "bs_step.py --label" not in "\n".join(s.run for s in phase.commands)


def test_pin_tools_rejects_bad_sha_and_stale_hashes_even_in_shallow_clone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = importlib.util.spec_from_file_location(
        "pin_tools", DREAMSHIP / "container-validate" / "pin_tools.py"
    )
    assert spec is not None and spec.loader is not None
    pin = importlib.util.module_from_spec(spec)
    sys.modules["pin_tools"] = pin
    spec.loader.exec_module(pin)

    # Non-shallow unknown commit still fails closed.
    monkeypatch.setattr(pin, "_commit_absent_in_shallow_clone", lambda _c: False)
    with pytest.raises(SystemExit):
        pin.verify_commit_matches_tree("0" * 40, allow_shallow_absent=True)

    # Shallow clone missing historical commit still fails closed on explicit commit pin,
    # and still rejects invalid SHA format and stale hashes in --check mode.
    monkeypatch.setattr(pin, "_commit_absent_in_shallow_clone", lambda _c: True)
    with pytest.raises(SystemExit):
        pin.verify_commit_matches_tree("0" * 40, allow_shallow_absent=False)
    with pytest.raises(SystemExit):
        pin.verify_commit_matches_tree("not-a-sha", allow_shallow_absent=True)
    text = PINNED["gauntlet-closed-loop"].read_text()
    tampered = re.sub(r"[0-9a-f]{64}  bs_step\.py", f"{'0' * 64}  bs_step.py", text, count=1)
    assert tampered != text
    assert pin.pinned(tampered, None, PINNED["gauntlet-closed-loop"]) != tampered
