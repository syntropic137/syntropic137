"""Run compiled hooks in the real Codex CLI of the workspace image, with a scripted model.

    uv run pytest packages/syn-recipe/tests/test_codex_probe.py -m integration

No login, no money, no network. It needs Docker and fails without it, because a proof that was
skipped looks like one that passed. The other tests here run the same probe with ``fake_codex.py``:
they show that the probe can tell a good Codex from a bad one, and nothing about Codex.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from agentic_isolation import SecurityConfig
from codex_probe import CASES, WORKFLOW, Kind, Report, judge, prepare

from syn_recipe.adapters import ADAPTERS
from syn_recipe.capabilities import Harness, Tier
from syn_recipe.manifest import Capability
from syn_shared.settings.workspace_images import DEFAULT_WORKSPACE_IMAGE

if TYPE_CHECKING:
    from codex_probe import Case

DRIVER = Path(__file__).with_name("_codex_in_container.py")
SEEN_AS = "/probe"


def _docker(*args: str, seconds: int) -> str:
    ran = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=seconds, check=False
    )
    assert ran.returncode == 0, f"docker {args[0]} failed:\n{ran.stdout[-2000:]}\n{ran.stderr}"
    return ran.stdout


def _hardened() -> list[str]:
    """How a workspace is started, but on the container runtime every host has."""
    args = SecurityConfig.production().to_docker_run_args()
    return [arg for arg in args if not arg.startswith("--runtime")]


@pytest.mark.integration
def test_the_real_codex_does_what_the_recipes_rely_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "probe"
    root.mkdir()
    # Codex starts many threads, and all count against the container's limit of processes.
    prepare(root, SEEN_AS, "/workspace", jobs=2, seconds=120)
    shutil.copyfile(DRIVER, root / "driver.py")
    # The agent in the container is another user than the one here.
    for path in (root, *root.rglob("*")):
        path.chmod(path.stat().st_mode | (0o555 if path.is_dir() else 0o444))
    _docker("pull", "--quiet", DEFAULT_WORKSPACE_IMAGE, seconds=900)
    printed = _docker(
        *("run", "--rm", "--network", "none", *_hardened()),
        "--tmpfs=/workspace:rw,exec,nosuid,uid=1000,gid=1000",
        *("--volume", f"{root}:{SEEN_AS}:ro", "--entrypoint", "python3", DEFAULT_WORKSPACE_IMAGE),
        *(f"{SEEN_AS}/driver.py", f"{SEEN_AS}/plan.json"),
        seconds=1800,
    )
    report = judge(printed)
    with capsys.disabled():
        print("", *report.lines(), sep="\n")
    assert report.uid != 0
    failures = report.failures()
    assert not failures, "\n\n".join(failures)
    # Not only "nothing failed": every capability has evidence of its own.
    assert all(report.holds(c) for c in Capability), report.lines()


@pytest.mark.unit
def test_the_agent_in_the_container_has_no_rights() -> None:
    expected = {"--cap-drop=ALL", "--security-opt=no-new-privileges", "--read-only"}
    assert expected <= set(_hardened())


# --- the probe itself, with a stand-in ------------------------------------------


def _with_the_fake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cases: tuple[Case, ...], defect: str = ""
) -> Report:
    monkeypatch.setenv("FAKE_CODEX_DEFECT", defect)
    programs, root, policy = tmp_path / "bin", tmp_path / "probe", tmp_path / "etc-codex"
    for folder in (programs, root, policy):
        folder.mkdir(exist_ok=True)
    shutil.copyfile(Path(__file__).with_name("fake_codex.py"), programs / "codex")
    (programs / "codex").chmod(0o755)
    (programs / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(programs), prepend=os.pathsep)
    prepare(root, str(root), str(tmp_path / "work"), cases, jobs=4, seconds=60, policy=str(policy))
    ran = subprocess.run(
        [sys.executable, "-I", DRIVER, root / "plan.json"],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr
    return judge(ran.stdout, cases)


def _named(*names: str) -> tuple[Case, ...]:
    chosen = tuple(c for c in CASES if c.name in names)
    assert len(chosen) == len(names)
    return chosen


@pytest.mark.unit
def test_the_probe_accepts_a_codex_that_does_what_its_source_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _with_the_fake(tmp_path, monkeypatch, CASES)
    assert report.failures() == []
    assert all(report.holds(c) for c in Capability)
    assert report.codex == "0.0.1"
    assert len(report.lines()) == len(Capability) + sum(c.kind is Kind.MEASURED for c in CASES)
    way_past = next(r for r in report.results if r.case.name == "past-by-shell")
    assert way_past.facts["WALKED PAST the pre-tool guard"]
    assert way_past.seen.file(WORKFLOW) == "name: changed\n"


BLOCK, CLOSED = "pre_tool_block", "pre_tool_fail_closed"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("defect", "case", "capability", "wrong"),
    [
        ("no hooks", "deny-shell", BLOCK, "the call did not happen"),
        ("no hooks", "off-limits-patch", BLOCK, "the workflow is as it was"),
        ("no hooks", "dispatcher-missing", CLOSED, "the call did not happen"),
        ("hooks after the call", "deny-patch", BLOCK, "the call did not happen"),
        ("silent refusal", "deny-code-mode", BLOCK, "the model was told why"),
        ("never calls", "allow-shell", BLOCK, "the call really happened"),
        # The agent never tried, and nothing was written. That is no block.
        ("never calls", "deny-shell", BLOCK, "the log says the same"),
        ("no context", "session-context", "session_start_context", "the first request has"),
        ("no context", "pre-tool-context", "pre_tool_context", "the model got it"),
        ("no context", "post-tool-context", "post_tool_context", "the model got it"),
        ("always previews", "session-context-long", "session_start_context", "the first request"),
        ("always previews", "post-tool-context-long", "post_tool_context", "the model got it"),
        ("stops anyway", "stop-continues", "stop_continue", "the reason reached the model"),
        ("stops anyway", "stop-limit", "stop_continue", "two refusals, then the limit"),
        ("stops anyway", "off-limits-caught-at-the-stop", "stop_continue", "could undo it"),
    ],
)
def test_the_probe_names_what_a_bad_codex_gets_wrong(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    defect: str,
    case: str,
    capability: str,
    wrong: str,
) -> None:
    report = _with_the_fake(tmp_path, monkeypatch, _named(case), defect)
    assert not report.holds(Capability(capability))
    (failure,) = report.failures()
    said, saw = failure.split("\n", 1)
    assert capability in said
    assert case in said
    assert wrong in said.split("NOT TRUE: ")[1]
    assert '"requests"' in saw


@pytest.mark.unit
def test_a_failed_control_leaves_its_capabilities_unproven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _with_the_fake(tmp_path, monkeypatch, _named("allow-shell", "deny-shell"))
    assert report.holds(Capability.PRE_TOOL_BLOCK)
    # A Codex that refuses everything also refuses what a hook denies.
    allow, deny = report.results
    allow = replace(allow, facts={"the call really happened": False})
    assert not replace(report, results=(allow, deny)).holds(Capability.PRE_TOOL_BLOCK)


@pytest.mark.unit
def test_a_session_that_cannot_run_fails_its_own_case_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken, fine = _named("allow-shell", "session-context")
    report = _with_the_fake(tmp_path, monkeypatch, (replace(broken, setup="exit 7"), fine))
    (failure,) = report.failures()
    assert "allow-shell" in failure
    assert "the probe itself failed" in failure


@pytest.mark.unit
def test_a_policy_of_the_machine_fails_the_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = tmp_path / "etc-codex/requirements.toml"
    policy.parent.mkdir()
    policy.write_text("allow_managed_hooks_only = true\n")
    report = _with_the_fake(tmp_path, monkeypatch, _named("allow-shell"))
    (failure,) = report.failures()
    assert str(policy) in failure
    assert "allow_managed_hooks_only" in failure


@pytest.mark.unit
def test_no_codex_tier_is_claimed_without_a_live_run() -> None:
    """Change this together with the tiers: README.md, "Prove a harness"."""
    assert {s.tier for s in ADAPTERS[Harness.CODEX].support.values()} == {Tier.ADVISORY}
