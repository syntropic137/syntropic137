"""dreamship-gauntlet-closed-loop: the shape the KMS handoff (20261209 s4B, s7) asks for.

Parsed through the platform's own WorkflowDefinition (the registration path),
so a workflow that would be refused at install fails here first. Every rule
below is one of the handoff's hard-won constraints, stated as a test.
"""

from __future__ import annotations

import importlib.util
import re
import shlex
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
ORDER = ["freeze", "implement", "validate", "clarity", "integrate", "review", "admit"]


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
    assert "Do not change the repository" in (phases["clarity"].prompt_template or "")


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
