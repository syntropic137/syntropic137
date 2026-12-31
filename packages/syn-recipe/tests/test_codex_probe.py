"""Run compiled hooks in the real Codex CLI of the workspace image, with a scripted model.

    uv run pytest packages/syn-recipe/tests/test_codex_probe.py -m integration

No login, no money, no network. It needs Docker and fails without it, because a proof that was
skipped looks like one that passed. The other tests here run the same probe with ``fake_codex.py``:
they show that the probe can tell a good Codex from a bad one, and nothing about Codex.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml
from _codex_in_container import missing
from agentic_isolation import SecurityConfig, WorkspaceRuntime
from codex_probe import Kind, Report, judge, longest, prepare
from codex_probe_cases import CASES, SEARCH, WAYS, WORKFLOW, code_shell, patch, shell

from syn_recipe.adapters import ADAPTERS
from syn_recipe.capabilities import Harness, Tier
from syn_recipe.manifest import Capability
from syn_shared.settings.workspace_images import DEFAULT_WORKSPACE_IMAGE

if TYPE_CHECKING:
    from codex_probe import Case

    from syn_recipe.runtime.hook_dispatch import JsonObject

DRIVER = Path(__file__).with_name("_codex_in_container.py")
SEEN_AS = "/probe"
# Codex starts many threads, and all count against the container's limit of processes.
JOBS, SESSION_S = 2, 90
PULL_S = 900
# To start the container, and to remove it.
START_S, REMOVE_S = 120, 60


def _docker(*args: str, seconds: int) -> None:
    ran = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=seconds, check=False
    )
    assert ran.returncode == 0, f"docker {args[0]} failed:\n{ran.stdout[-2000:]}\n{ran.stderr}"


def _hardened() -> list[str]:
    """How a workspace is started, but on the container runtime every host has."""
    return replace(SecurityConfig.production(), runtime=WorkspaceRuntime.RUNC).to_docker_run_args()


def _remove(name: str) -> str:
    """What went wrong with it. It must not hide why the run itself failed."""
    try:
        ran = subprocess.run(
            ["docker", "rm", "--force", name],
            capture_output=True,
            text=True,
            timeout=REMOVE_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"container {name} may still run: docker rm had not ended after {REMOVE_S} s"
    is_gone = ran.returncode == 0 or "No such container" in ran.stderr
    return "" if is_gone else f"container {name} may still run: {ran.stderr}"


def _in_a_container(root: Path, output: Path, seconds: float) -> tuple[str, str]:
    """(what the driver printed, what went wrong), also when it had to be stopped."""
    name = f"syn-codex-probe-{uuid.uuid4().hex}"
    command = [
        *("docker", "run", "--rm", "--name", name, "--network", "none", *_hardened()),
        "--tmpfs=/workspace:rw,exec,nosuid,uid=1000,gid=1000",
        *("--volume", f"{root}:{SEEN_AS}:ro", "--entrypoint", "python3", DEFAULT_WORKSPACE_IMAGE),
        *(f"{SEEN_AS}/driver.py", f"{SEEN_AS}/plan.json"),
    ]
    errors, trouble, not_removed = output.with_suffix(".err"), "", ""
    try:
        with output.open("wb") as out, errors.open("wb") as err:
            ran = subprocess.run(command, stdout=out, stderr=err, timeout=seconds, check=False)
        if ran.returncode != 0:
            said = errors.read_text(errors="replace")[-2000:]
            trouble = f"docker run ended with {ran.returncode}: {said}"
    except subprocess.TimeoutExpired:
        trouble = f"docker run had not ended after {seconds} s"
    finally:
        not_removed = _remove(name)
    printed = output.read_text(errors="replace")
    return printed, "; ".join(t for t in (trouble, not_removed) if t)


@pytest.mark.integration
def test_the_real_codex_does_what_the_recipes_rely_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "probe"
    root.mkdir()
    deadline = prepare(root, SEEN_AS, "/workspace", CASES, jobs=JOBS, seconds=SESSION_S)
    shutil.copyfile(DRIVER, root / "driver.py")
    # The agent in the container is another user than the one here.
    for path in (root, *root.rglob("*")):
        path.chmod(path.stat().st_mode | (0o555 if path.is_dir() else 0o444))
    _docker("pull", "--quiet", DEFAULT_WORKSPACE_IMAGE, seconds=PULL_S)
    printed, trouble = _in_a_container(root, tmp_path / "printed", deadline + START_S)
    report = judge(printed, CASES, trouble)
    with capsys.disabled():
        print("", *report.lines(), sep="\n")
    failures = report.failures()
    assert not failures, "\n\n".join(failures)
    assert report.uid != 0
    # Not only "nothing failed": every capability has evidence of its own.
    assert all(report.holds(c) for c in Capability), report.lines()


@pytest.mark.unit
def test_the_longest_run_fits_the_ci_job() -> None:
    ci = yaml.safe_load((Path(__file__).parents[3] / ".github/workflows/ci.yml").read_text())
    job = ci["jobs"]["python-integration-tests"]
    # GitHub stops a job after 360 minutes, unless the job says otherwise.
    limits = [limited.get("timeout-minutes", 360) for limited in (job, *job["steps"])]
    ours = PULL_S + START_S + longest(len(CASES), jobs=JOBS, seconds=SESSION_S) + REMOVE_S
    # The other half is for the other integration tests.
    assert ours <= min(limits) * 60 / 2


_DOCKER = """#!/bin/sh
echo "$@" >> "$DOCKER_LOG"
case $1 in
  run) echo '{"version": "codex-cli 0.0.1", "uid": 1000, "policy": []}'; %s;;
  rm) %s;;
esac
"""


@pytest.mark.unit
@pytest.mark.parametrize(
    ("run", "remove", "wrong"),
    [
        ("exec sleep 100", "exit 0", ("docker run had not ended after 3 s",)),
        ("echo broken >&2; exit 125", "exit 0", ("ended with 125: broken",)),
        # A removal that fails is told as well, and hides nothing.
        ("exec sleep 100", "echo busy >&2; exit 1", ("not ended after 3 s", "may still run: busy")),
        ("exit 0", "echo Error: No such container: x >&2; exit 1", ()),
    ],
    ids=["hangs", "fails", "stays", "is-gone"],
)
def test_the_container_is_removed_whatever_happens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: str, remove: str, wrong: tuple[str, ...]
) -> None:
    docker, log = tmp_path / "bin/docker", tmp_path / "log"
    docker.parent.mkdir()
    docker.write_text(_DOCKER % (run, remove))
    docker.chmod(0o755)
    monkeypatch.setenv("DOCKER_LOG", str(log))
    monkeypatch.setenv("PATH", str(docker.parent), prepend=os.pathsep)
    printed, trouble = _in_a_container(tmp_path, tmp_path / "printed", 3)
    assert all(w in trouble for w in wrong)
    assert bool(trouble) == bool(wrong)
    # What it said before is kept.
    assert judge(printed, (), trouble).codex == "0.0.1"
    started, removed = log.read_text().splitlines()
    name = started.split("--name ")[1].split()[0]
    assert removed == f"rm --force {name}"


@pytest.mark.unit
def test_the_agent_in_the_container_has_no_rights() -> None:
    expected = {"--cap-drop=ALL", "--security-opt=no-new-privileges", "--read-only"}
    assert expected <= set(_hardened())


# --- the probe itself, with a stand-in ------------------------------------------


def _planned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cases: tuple[Case, ...],
    defect: str = "",
    **plan: int,
) -> list[str]:
    """The command that runs these cases with the stand-in. ``plan`` changes its limits."""
    monkeypatch.setenv("FAKE_CODEX_DEFECT", defect)
    programs, root, policy = tmp_path / "bin", tmp_path / "probe", tmp_path / "etc-codex"
    for folder in (programs, root, policy):
        folder.mkdir(exist_ok=True)
    shutil.copyfile(Path(__file__).with_name("fake_codex.py"), programs / "codex")
    (programs / "codex").chmod(0o755)
    (programs / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(programs), prepend=os.pathsep)
    prepare(root, str(root), str(tmp_path / "work"), cases, jobs=4, seconds=60, policy=str(policy))
    file = root / "plan.json"
    file.write_text(json.dumps(json.loads(file.read_text()) | {"setup_seconds": 60} | plan))
    return [sys.executable, "-I", str(DRIVER), str(file)]


def _with_the_fake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cases: tuple[Case, ...],
    defect: str = "",
    **plan: int,
) -> Report:
    command = _planned(tmp_path, monkeypatch, cases, defect, **plan)
    ran = subprocess.run(command, capture_output=True, text=True, timeout=900, check=False)
    return judge(ran.stdout, cases, ran.stderr)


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
    assert way_past.said() == {
        "saw": {"walked past the pre-tool guard": "yes", "the stop hook saw it": "yes"}
    }
    assert way_past.seen.file(WORKFLOW) == "name: changed\n"


@pytest.mark.unit
def test_every_way_to_a_tool_is_needed_for_a_capability() -> None:
    """The adapter lets a recipe guard shell, files and MCP. Newer models reach them from code."""
    ways = {w.name for w in WAYS}
    assert ways == {"shell", "patch", "mcp", "code-shell", "code-patch", "code-mcp"}
    for capability in (
        Capability.PRE_TOOL_BLOCK,
        Capability.PRE_TOOL_FAIL_CLOSED,
        Capability.PRE_TOOL_CONTEXT,
        Capability.POST_TOOL_CONTEXT,
    ):
        about = [c for c in CASES if capability in c.capabilities]
        controls = {c.name for c in about if c.kind is Kind.CONTROL}
        evidence = [c.name for c in about if c.kind is Kind.EVIDENCE]
        assert {f"allow-{way}" for way in ways} <= controls
        starts = ("deny-", "no-dispatcher-", "before-long-", "after-long-")
        proven = {name.removeprefix(s) for name in evidence for s in starts if name.startswith(s)}
        assert ways <= proven


BLOCK, CLOSED = "pre_tool_block", "pre_tool_fail_closed"
START, FINISH = "session_start_context", "stop_continue"
BEFORE, AFTER = "pre_tool_context", "post_tool_context"
UNOFFERED = "runs what it does not offer"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("defect", "case", "capability", "wrong"),
    [
        ("no hooks", "deny-shell", BLOCK, "the call did not happen"),
        ("no hooks", "off-limits-patch", BLOCK, "the workflow is as it was"),
        ("no hooks", "no-dispatcher-shell", CLOSED, "the call did not happen"),
        ("no hooks for mcp", "deny-mcp", BLOCK, "the call did not happen"),
        ("no hooks for mcp", "deny-code-mcp", BLOCK, "the call did not happen"),
        ("no hooks for mcp", "no-dispatcher-mcp", CLOSED, "the call did not happen"),
        ("no hooks in code mode", "deny-code-shell", BLOCK, "the call did not happen"),
        ("no hooks in code mode", "no-dispatcher-code-patch", CLOSED, "the call did not happen"),
        ("hooks after the call", "deny-patch", BLOCK, "the call did not happen"),
        ("silent refusal", "deny-code-shell", BLOCK, "the model was told why"),
        ("never calls", "allow-shell", BLOCK, "the call really happened"),
        # The agent never tried, and nothing was written. That is no block.
        ("never calls", "deny-shell", BLOCK, "the log says the same"),
        ("no context", "start-brief-direct", START, "the first request has all"),
        ("no context", "before-brief-shell", BEFORE, "the model got all of it"),
        ("no context", "after-brief-shell", AFTER, "the model got all of it"),
        ("no context in code mode", "before-brief-code-shell", BEFORE, "the model got all of it"),
        ("no context in code mode", "after-brief-code-mcp", AFTER, "the model got all of it"),
        ("always previews", "start-long-direct", START, "the first request has all"),
        ("always previews", "after-long-shell", AFTER, "the model got all of it"),
        # The word in the middle arrives, and what follows it does not.
        ("cuts the end", "start-long-direct", START, "the first request has all"),
        ("cuts the end", "before-long-shell", BEFORE, "the model got all of it"),
        ("cuts the end", "after-long-mcp", AFTER, "the model got all of it"),
        ("stops anyway", "stop-continues-direct", FINISH, "the reason reached the model"),
        ("stops anyway", "stop-limit-direct", FINISH, "two refusals, then the limit"),
        ("stops anyway", "off-limits-caught-at-the-stop", FINISH, "could undo it"),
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
@pytest.mark.parametrize(
    ("case", "tool"),
    [
        ("allow-shell", "function .exec_command"),
        ("allow-patch", "custom .apply_patch"),
        ("allow-mcp", "tool_search"),
        ("allow-code-shell", "tools.exec_command in exec"),
        ("allow-code-patch", "tools.apply_patch in exec"),
        ("allow-code-mcp", "tools.mcp__probe__touch in exec"),
    ],
)
def test_a_tool_that_is_not_offered_proves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, tool: str
) -> None:
    """This stand-in runs the tool all the same, as Codex may do with one it still knows."""
    report = _with_the_fake(tmp_path, monkeypatch, _named(case), UNOFFERED)
    (failure,) = report.failures()
    assert f"INCONCLUSIVE: the model was not offered {tool}" in failure
    # The call was not even made.
    assert report.results[0].seen.file("marker.txt") is None


def _asks(*tools: JsonObject, found: tuple[JsonObject, ...] = ()) -> JsonObject:
    return {"tools": list(tools), "input": [{"type": "tool_search_output", "tools": list(found)}]}


@pytest.mark.unit
def test_an_offer_counts_only_with_its_type_and_namespace() -> None:
    touch: JsonObject = {"type": "function_call", "name": "touch", "namespace": "mcp__probe"}
    offer: JsonObject = {"type": "function", "name": "touch"}
    space: JsonObject = {"type": "namespace", "name": "mcp__probe", "tools": [offer]}
    default: JsonObject = {
        "type": "namespace",
        "name": "functions",
        "tools": [{"type": "function", "name": "exec_command"}],
    }
    assert missing(touch, _asks(space), []) is None
    assert missing(touch, _asks(found=(space,)), []) is None
    assert missing(touch, _asks(offer), [])
    assert missing(touch, _asks(space | {"name": "mcp__other"}), [])
    assert missing(shell("x"), _asks(default), []) is None
    assert missing(shell("x"), _asks({"type": "custom", "name": "exec_command"}), [])
    assert missing(patch("x"), _asks({"type": "function", "name": "apply_patch"}), [])
    assert missing(SEARCH, _asks({"type": "function", "name": "tool_search"}), [])
    # Named in the description, and not declared.
    talks: JsonObject = {"type": "custom", "name": "exec", "description": "not exec_command("}
    assert missing(code_shell("x"), _asks(talks), [])


@pytest.mark.unit
@pytest.mark.parametrize(
    ("defect", "why"),
    [
        ("never calls", ""),
        ("crashes at the end", "codex exited with 1: it broke"),
        (UNOFFERED, "the model was not offered"),
        ("hangs", "codex had not ended after 3 s"),
    ],
)
def test_a_measurement_says_nothing_about_a_session_that_went_wrong(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect: str, why: str
) -> None:
    cases = _named(
        "past-by-shell",
        "past-by-startup-files",
        "unguarded-crash",
        "native-on-failure",
        "without-the-trust-flag",
        "read-only-codex-home",
    )
    limit = {"seconds": 3} if defect == "hangs" else {}
    report = _with_the_fake(tmp_path, monkeypatch, cases, defect, **limit)
    assert report.failures() == []
    for result in report.results:
        said = result.said()
        # Only this one asks whether Codex works at all, so "no" is an answer.
        may_say = {"no"} if not why and result.case.name == "read-only-codex-home" else set()
        assert set(said["saw"].values()) <= {"inconclusive"} | may_say, result.case.name
        assert why in str(said.get("why", ""))


@pytest.mark.unit
def test_a_set_up_that_fails_makes_a_measurement_inconclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (case,) = _named("past-by-shell")
    report = _with_the_fake(tmp_path, monkeypatch, (replace(case, setup="echo no >&2; exit 7"),))
    said = report.results[0].said()
    assert set(said["saw"].values()) == {"inconclusive"}
    assert "the set-up ended with 7: no" in said["why"]


@pytest.mark.unit
def test_every_step_before_and_after_a_session_has_a_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (case,) = _named("allow-shell")
    started = time.monotonic()
    slow = (replace(case, setup="sleep 100"),)
    report = _with_the_fake(tmp_path, monkeypatch, slow, "hangs at its version", setup_seconds=2)
    assert time.monotonic() - started < 60
    run, session = report.failures()
    assert "codex --version ended with None" in run
    assert "the set-up ended with None" in session


@pytest.mark.unit
def test_a_process_that_keeps_the_output_open_holds_nothing_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = time.monotonic()
    report = _with_the_fake(tmp_path, monkeypatch, _named("allow-shell"), "leaves a process")
    assert report.failures() == []
    assert time.monotonic() - started < 60


@pytest.mark.unit
def test_a_result_is_printed_as_soon_as_it_is_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    done, late = _named("allow-shell", "start-brief-direct")
    cases = (done, replace(late, setup="sleep 300"))
    command = _planned(tmp_path, monkeypatch, cases, setup_seconds=300)
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as driver:
        assert driver.stdout
        printed = driver.stdout.readline() + driver.stdout.readline()
        driver.kill()
    first, second = judge(printed, cases, "stopped").results
    assert first.holds
    assert second.trouble == "the session had not ended when the probe was stopped"


@pytest.mark.unit
def test_the_driver_ends_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = _with_the_fake(tmp_path, monkeypatch, _named("allow-shell"), "hangs", deadline=2)
    run, session = report.failures()
    assert "the probe had not ended after 2 s" in run
    assert "had not ended when the probe was stopped" in session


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
    broken, fine = _named("allow-shell", "start-brief-direct")
    report = _with_the_fake(tmp_path, monkeypatch, (replace(broken, setup="exit 7"), fine))
    (failure,) = report.failures()
    assert "allow-shell" in failure
    assert "the set-up ended with 7" in failure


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
@pytest.mark.parametrize("is_changed", [False, True], ids=["same", "changed"])
def test_the_readme_starts_codex_with_a_new_copy_of_the_compiled_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_changed: bool
) -> None:
    text = (Path(__file__).parents[1] / "README.md").read_text()
    (script,) = [b.split("```")[0] for b in text.split("```sh\n")[1:] if "CODEX_HOME" in b]
    compiled, copies = tmp_path / "bundle/codex-home", tmp_path / "copies"
    compiled.mkdir(parents=True)
    copies.mkdir()
    (compiled / "hooks.json").write_text("{}")
    if is_changed:
        # Something writes to the copy before the start.
        copy = tmp_path / "bin/cp"
        copy.parent.mkdir()
        copy.write_text('#!/bin/sh\necho other > "$2"\n')
        copy.chmod(0o755)
        monkeypatch.setenv("PATH", str(copy.parent), prepend=os.pathsep)
    monkeypatch.setenv("TMPDIR", str(copies))
    monkeypatch.setenv("BUNDLE", str(tmp_path / "bundle"))
    # As the printed environment has it.
    monkeypatch.setenv("CODEX_HOME", str(compiled))
    codex = [sys.executable, "-c", "import os; print('STARTED', os.environ['CODEX_HOME'])"]
    runs = [
        subprocess.run(
            ["sh", "-c", script, "start", *codex], capture_output=True, text=True, check=False
        )
        for _ in range(2)
    ]
    if is_changed:
        assert all(r.returncode != 0 and "STARTED" not in r.stdout for r in runs)
        return
    homes = {Path(r.stdout.removeprefix("STARTED ").strip()) for r in runs}
    assert len(homes) == 2
    assert compiled not in homes
    assert all((home / "hooks.json").read_text() == "{}" for home in homes)


@pytest.mark.unit
def test_no_codex_tier_is_claimed_without_a_live_run() -> None:
    """Change this together with the tiers: README.md, "Prove a harness"."""
    assert {s.tier for s in ADAPTERS[Harness.CODEX].support.values()} == {Tier.ADVISORY}
