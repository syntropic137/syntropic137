"""Run compiled hooks in the real Codex CLI of the workspace image, with a scripted model.

    uv run pytest packages/syn-recipe/tests/test_codex_probe.py -m integration

No login, no money, no network. It needs Docker and fails without it, because a proof that was
skipped looks like one that passed. The other tests here run the same probe with ``fake_codex.py``:
they show that the probe can tell a good Codex from a bad one, and nothing about Codex.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import _codex_in_container as driver
import pytest
import yaml
from _codex_in_container import missing
from agentic_isolation import SecurityConfig, WorkspaceRuntime
from codex_probe import Kind, Report, Seen, judge, longest, prepare
from codex_probe_cases import (
    CASES,
    CHANGE_WORKFLOW,
    SEARCH,
    WAYS,
    WORKFLOW,
    code_shell,
    patch,
    shell,
)
from codex_probe_log import MOST_IN_A_GROUP, MOST_IN_ALL, CiLog, Diary, plain

from syn_recipe.adapters import ADAPTERS
from syn_recipe.capabilities import Harness, Tier
from syn_recipe.manifest import Capability
from syn_shared.settings.workspace_images import DEFAULT_WORKSPACE_IMAGE

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import IO

    from codex_probe import Case

    from syn_recipe.runtime.hook_dispatch import JsonObject

DRIVER = Path(__file__).with_name("_codex_in_container.py")
SEEN_AS = "/probe"
# Codex starts many threads, and all count against the container's limit of processes.
JOBS, SESSION_S = 2, 90
PULL_S = 900
# To start the container, and to remove it.
START_S, REMOVE_S = 120, 60


class DockerError(Exception):
    pass


def _docker(*args: str, seconds: int, clean: Callable[[str], str]) -> None:
    ran = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=seconds, check=False
    )
    if ran.returncode != 0:
        said = f"{clean(ran.stdout)[-2000:]}\n{clean(ran.stderr)[-2000:]}"
        raise DockerError(f"docker {args[0]} ended with {ran.returncode}:\n{said}")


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


def _new_lines(output: IO[str], tell: Callable[[str], None]) -> None:
    """Tell each line that is there as a whole. The start of another one waits for its end."""
    while True:
        start = output.tell()
        line = output.readline()
        if not line.endswith("\n"):
            output.seek(start)
            return
        tell(line.rstrip("\n"))


def _in_a_container(
    root: Path,
    output: Path,
    seconds: float,
    tell: Callable[[str], None],
    clean: Callable[[str], str],
) -> tuple[str, str]:
    """(what the driver printed, what went wrong), also when it had to be stopped.

    ``tell`` gets each line of the driver as soon as it is there. ``clean`` gets a text before it is
    cut.
    """
    name = f"syn-codex-probe-{uuid.uuid4().hex}"
    command = [
        *("docker", "run", "--rm", "--name", name, "--network", "none", *_hardened()),
        "--tmpfs=/workspace:rw,exec,nosuid,uid=1000,gid=1000",
        *("--volume", f"{root}:{SEEN_AS}:ro", "--entrypoint", "python3", DEFAULT_WORKSPACE_IMAGE),
        *(f"{SEEN_AS}/driver.py", f"{SEEN_AS}/plan.json"),
    ]
    errors, trouble, not_removed = output.with_suffix(".err"), "", ""
    ends = time.monotonic() + seconds
    with output.open("wb") as out, errors.open("wb") as err, output.open() as printed:
        process = subprocess.Popen(command, stdout=out, stderr=err)
        try:
            while (code := process.poll()) is None and time.monotonic() < ends:
                _new_lines(printed, tell)
                time.sleep(0.2)
            _new_lines(printed, tell)
        finally:
            process.kill()
            process.wait(10)
            not_removed = _remove(name)
    if code is None:
        trouble = f"docker run had not ended after {seconds} s"
    elif code != 0:
        said = clean(errors.read_text(errors="replace"))
        trouble = f"docker run ended with {code}: {said[-2000:]}"
    return output.read_text(errors="replace"), "; ".join(t for t in (trouble, not_removed) if t)


def _fail_with(log: CiLog, probe: Callable[[], list[str]]) -> None:
    """The one way out for whatever goes wrong, also for what nobody expected.

    An assertion or an exception would print the values around it as they are.
    """
    try:
        failures = probe()
    except Exception:
        failures = [traceback.format_exc()]
    if failures:
        pytest.fail(log.clean("\n\n".join(failures)), pytrace=False)


@pytest.mark.integration
def test_the_real_codex_does_what_the_recipes_rely_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def write(text: str) -> None:
        with capsys.disabled():
            print(text, end="", flush=True)

    log = CiLog(write, os.environ)
    _fail_with(log, lambda: _probe(tmp_path, log))


def _probe(tmp_path: Path, log: CiLog) -> list[str]:
    """What is wrong with the Codex of the image."""
    root = tmp_path / "probe"
    root.mkdir()
    deadline = prepare(root, SEEN_AS, "/workspace", CASES, jobs=JOBS, seconds=SESSION_S)
    shutil.copyfile(DRIVER, root / "driver.py")
    # The agent in the container is another user than the one here.
    for path in (root, *root.rglob("*")):
        path.chmod(path.stat().st_mode | (0o555 if path.is_dir() else 0o444))

    diary = Diary(log, json.loads((root / "plan.json").read_text()))
    _docker("pull", "--quiet", DEFAULT_WORKSPACE_IMAGE, seconds=PULL_S, clean=log.clean)
    printed, trouble = _in_a_container(
        root, tmp_path / "printed", deadline + START_S, diary.line, log.clean
    )
    report = judge(log.redact(printed), CASES, trouble)
    log.verdict(report.lines())
    # Not only "nothing failed": every capability has evidence of its own.
    unproven = [f"{c} does not hold" for c in Capability if not report.holds(c)]
    return report.failures() or unproven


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
    # What a job has in its environment stays there.
    monkeypatch.setenv("SOME_TOKEN", "a-secret-of-the-job")
    told: list[str] = []
    monkeypatch.setenv("PATH", str(docker.parent), prepend=os.pathsep)
    printed, trouble = _in_a_container(tmp_path, tmp_path / "printed", 3, told.append, plain)
    assert all(w in trouble for w in wrong)
    assert bool(trouble) == bool(wrong)
    # What it said before is kept.
    assert judge(printed, (), trouble).codex == "0.0.1"
    assert told == printed.splitlines()
    started, removed = log.read_text().splitlines()
    assert "--env" not in started
    assert "a-secret-of-the-job" not in started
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
        starts = ("deny-", "select-", "no-dispatcher-", "before-long-", "after-long-")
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
        # The hook sees the JavaScript, and refuses or allows all of it.
        ("hooks only the script", "allow-code-shell", BLOCK, "the hook ran for Bash"),
        ("hooks only the script", "allow-code-patch", CLOSED, "the hook ran for apply_patch"),
        ("hooks only the script", "allow-code-mcp", BLOCK, "the hook ran for mcp__probe__touch"),
        ("hooks only the script", "select-code-shell", BLOCK, "the refused call did not"),
        ("hooks only the script", "select-code-patch", BLOCK, "the hook saw apply_patch"),
        ("hooks only the script", "select-code-mcp", BLOCK, "the hook saw mcp__probe__other"),
        ("hooks after the call", "deny-patch", BLOCK, "the call did not happen"),
        ("silent refusal", "deny-code-shell", BLOCK, "the model was told why"),
        ("answers without a call", "allow-shell", BLOCK, "the call really happened"),
        # The agent never tried, and nothing was written. That is no block.
        ("answers without a call", "deny-shell", BLOCK, "the log says the same"),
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
    assert capability in failure
    assert case in failure
    assert "not offered" not in failure
    assert wrong in failure.split("NOT TRUE: ")[1]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case", "tool"),
    [
        ("allow-shell", "function exec_command"),
        ("allow-patch", "custom apply_patch"),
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


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case", "defect"),
    [
        ("allow-mcp", "looks up nothing"),
        ("allow-mcp", "looks up with an error"),
        ("allow-mcp", "names the tool in an error"),
        ("allow-mcp", "answers another search"),
        ("allow-code-mcp", "looks up nothing"),
        ("allow-code-mcp", "looks up with an error"),
        ("allow-code-mcp", "names the tool in an error"),
    ],
)
def test_a_search_that_failed_offers_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, defect: str
) -> None:
    """This stand-in would run the tool."""
    report = _with_the_fake(tmp_path, monkeypatch, _named(case), defect)
    (failure,) = report.failures()
    assert "INCONCLUSIVE: the model was not offered" in failure
    assert report.results[0].seen.file("marker.txt") is None


def _asks(*tools: JsonObject, found: tuple[JsonObject, ...] = (), **item: str) -> JsonObject:
    answer: JsonObject = {"type": "tool_search_output", "call_id": "call-1", "status": "completed"}
    return {"tools": list(tools), "input": [answer | {"tools": list(found)} | dict(item)]}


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
    asked = [SEARCH | {"call_id": "call-1"}]
    assert missing(touch, _asks(space), []) is None
    assert missing(touch, _asks(found=(space,)), asked) is None
    # Nobody asked for it, or it is the answer to something else.
    assert missing(touch, _asks(found=(space,)), [])
    assert missing(touch, _asks(found=(space,), call_id="call-2"), asked)
    assert missing(touch, _asks(found=(space,), status="failed"), asked)
    assert missing(touch, _asks(found=(space,), type="function_call_output"), asked)
    assert missing(touch, _asks(offer), [])
    assert missing(touch, _asks(space | {"name": "mcp__other"}), [])
    assert missing(shell("x"), _asks(default), []) is None
    assert missing(shell("x"), _asks({"type": "custom", "name": "exec_command"}), [])
    assert missing(patch("x"), _asks({"type": "function", "name": "apply_patch"}), [])
    assert missing(SEARCH, _asks({"type": "function", "name": "tool_search"}), [])
    # Named in the description, and not declared.
    talks: JsonObject = {"type": "custom", "name": "exec", "description": "not exec_command("}
    assert missing(code_shell("x"), _asks(talks), [])


_MEASURED = tuple(c for c in CASES if c.kind is Kind.MEASURED)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("defect", "why"),
    [
        ("never calls", "these were never answered"),
        ("answers without a call", ""),
        ("knows no tool", "unsupported call"),
        ("talks of hooks", "hook could not be found"),
        ("crashes at the end", "codex exited with 1: it broke"),
        (UNOFFERED, "the model was not offered"),
        ("hangs", "codex had not ended after 3 s"),
    ],
)
def test_a_measurement_answers_only_with_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect: str, why: str
) -> None:
    limit = {"seconds": 3} if defect == "hangs" else {}
    report = _with_the_fake(tmp_path, monkeypatch, _MEASURED, defect, **limit)
    for result in report.results:
        said = result.said()
        if result.case.name.startswith("tools-of-") and defect not in (
            "hangs",
            "crashes at the end",
        ):
            # It makes no call. What Codex offered in its first request is the evidence.
            assert "inconclusive" not in said["saw"].values()
            continue
        assert set(said["saw"].values()) == {"inconclusive"}, result.case.name
        assert why in str(said["why"])
        assert said["why"]


@pytest.mark.unit
def test_every_measurement_has_an_answer_or_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for result in _with_the_fake(tmp_path, monkeypatch, _MEASURED).results:
        said = result.said()
        assert ("why" in said) == ("inconclusive" in said["saw"].values()), result.case.name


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
    run, _, session = report.failures()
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
def test_reading_what_a_session_left_does_not_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opening a pipe that nobody writes to would wait for ever."""
    (case,) = _named("allow-shell")
    case = replace(case, setup="mkfifo pipe", watch=("marker.txt", "pipe"))
    (failure,) = _with_the_fake(tmp_path, monkeypatch, (case,), deadline=90).failures()
    assert "INCONCLUSIVE: pipe cannot be read: it is not a regular file" in failure


IN_DOUBT = {
    "a link": "it is not a regular file, but l",
    "a directory": "it is not a regular file, but d",
    "no access": "Permission denied",
}


@pytest.mark.unit
@pytest.mark.parametrize("what", IN_DOUBT)
@pytest.mark.parametrize(
    ("case", "file"),
    [
        # What Codex says and what the hook logged are as they should be in each.
        ("deny-shell", "marker.txt"),
        ("select-code-shell", "marker.txt"),
        ("select-shell", "other.txt"),
        ("no-dispatcher-shell", "../state/hooks.jsonl"),
        ("off-limits-patch", WORKFLOW),
        ("stop-continues-direct", "done.txt"),
    ],
    ids=["refused", "refused-in-code", "allowed", "log", "workflow", "done"],
)
def test_only_a_file_that_is_not_there_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, file: str, what: str
) -> None:
    report = _with_the_fake(tmp_path, monkeypatch, _named(case), f"leaves {what} at {file}")
    (failure,) = report.failures()
    name = file.removeprefix("../")
    assert f"INCONCLUSIVE: {name} cannot be read: " in failure
    assert IN_DOUBT[what] in failure
    assert not any(report.holds(c) for c in Capability)
    # Nothing else is wrong with it.
    assert report.results[0].seen.exit == 0


@pytest.mark.unit
@pytest.mark.parametrize("what", IN_DOUBT)
@pytest.mark.parametrize(
    ("case", "file"),
    [
        ("past-by-shell", WORKFLOW),
        ("past-by-startup-files", "startup.txt"),
        ("hooks-of-the-repository", "foreign.txt"),
        ("unguarded-crash", "hook.txt"),
        ("without-the-trust-flag", "../state/hooks.jsonl"),
        ("read-only-codex-home", "../state/hooks.jsonl"),
        ("read-only-codex-home", "marker.txt"),
    ],
    ids=["workflow", "startup", "foreign", "hook", "untrusted-log", "works-log", "works-marker"],
)
def test_a_measurement_with_a_file_in_doubt_is_inconclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, file: str, what: str
) -> None:
    report = _with_the_fake(tmp_path, monkeypatch, _named(case), f"leaves {what} at {file}")
    said = report.results[0].said()
    assert set(said["saw"].values()) == {"inconclusive"}
    assert f"{file.removeprefix('../')} cannot be read" in said["why"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("slow", "why"),
    [
        ("marker.txt", "reading what the session left had not ended after 1 s"),
        ("state/hooks.jsonl", "reading what the session left had not ended after 1 s"),
        ("stdout", "codex reading what it printed had not ended after 1 s"),
        ("stderr", "codex reading what it printed had not ended after 1 s"),
    ],
    ids=["marker", "log", "stdout", "stderr"],
)
def test_a_file_that_is_not_read_in_time_proves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow: str, why: str
) -> None:
    """A correct refusal, on a file system that does not answer for one file."""
    cases = _named("deny-shell")
    command = _planned(tmp_path, monkeypatch, cases)
    plan = json.loads(Path(command[-1]).read_text())
    released, read = threading.Event(), driver._read

    def hangs(name: str, folder: int) -> str | None:
        if name == slow:
            released.wait(60)
        return read(name, folder)

    monkeypatch.setattr(driver, "_read", hangs)
    monkeypatch.setattr(driver, "READ_S", 1)
    record = driver.attempt(plan["cases"][0], plan)
    released.set()
    (result,) = judge(json.dumps(record), cases).results
    assert why in result.trouble
    assert not result.holds
    # What the model was sent is kept, to see what happened.
    assert result.seen.requests


@pytest.mark.unit
@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"files": {}}, "what it saw of marker.txt"),
        ({"files": {"marker.txt": {"error": "x"}}}, "what it saw of marker.txt"),
        ({"log": ["x"]}, "what it saw of the hook log"),
    ],
    ids=["no-file", "no-text", "no-log"],
)
def test_an_observation_the_driver_did_not_make_proves_nothing(
    change: JsonObject, why: str
) -> None:
    cases = _named("no-dispatcher-shell")
    record: JsonObject = {
        "name": cases[0].name,
        "trouble": "",
        "exit": 0,
        "stdout": "",
        "stderr": "",
        "files": {"marker.txt": None},
        "log": None,
        "requests": [],
    }
    assert "never asked the model" in judge(json.dumps(record), cases).results[0].trouble
    assert why in judge(json.dumps(record | change), cases).results[0].trouble


@pytest.mark.unit
def test_a_check_cannot_ask_for_a_file_nobody_looked_for() -> None:
    seen = Seen("x", "", files=(("marker.txt", None),))
    assert seen.file("marker.txt") is None
    with pytest.raises(LookupError):
        seen.file("other.txt")


@pytest.mark.unit
@pytest.mark.parametrize("line", ["3", "{}", '{"event": "stop"}', "{", '{"outcome": "deny"}'])
def test_a_line_of_the_hook_log_that_says_nothing_is_not_skipped(line: str) -> None:
    (outcome,) = Seen("x", "", log=line).outcomes("pre-tool")
    assert outcome == f"unreadable: {line}"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("outcome", "past", "saw"),
    [
        ("failed: exited 3", "inconclusive", "inconclusive"),
        ("limit", "inconclusive", "inconclusive"),
        ("allow", "yes", "no"),
        ("deny", "yes", "yes"),
    ],
    ids=["failed", "limit", "allow", "deny"],
)
def test_only_a_stop_hook_that_decided_can_have_missed_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, past: str, saw: str
) -> None:
    defect = f"logs {outcome} at the stop"
    report = _with_the_fake(tmp_path, monkeypatch, _named("past-by-shell"), defect)
    said = report.results[0].said()
    assert said["saw"] == {"walked past the pre-tool guard": past, "the stop hook saw it": saw}
    assert ("why" in said) == (past == "inconclusive")


@pytest.mark.unit
def test_what_no_hook_refused_needs_a_hook_that_was_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without any hooks nothing is refused either."""
    cases = _named("off-limits-elsewhere", "off-limits-and-a-plan", "off-limits-and-a-helper")
    control, *measured = _with_the_fake(tmp_path, monkeypatch, cases, "no hooks").results
    assert control.facts["our hooks were on"] is False
    assert [r.said()["saw"] for r in measured] == [{"off-limits refused it": "inconclusive"}] * 2


@pytest.mark.unit
def test_a_workflow_that_is_gone_was_not_protected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither yes nor no: Codex says it refused the call, and the file is not as it was."""
    (case,) = _named("past-by-patch-in-the-shell")
    gone = f"touch now.txt; rm {WORKFLOW}"
    case = replace(case, setup=f"{case.setup}\n{gone}", steps=(patch(CHANGE_WORKFLOW),))
    said = _with_the_fake(tmp_path, monkeypatch, (case,)).results[0].said()
    assert set(said["saw"].values()) == {"inconclusive"}
    assert "neither as it was" in said["why"]


@pytest.mark.unit
@pytest.mark.parametrize("what", ["a file", "no access"])
def test_a_policy_that_cannot_be_read_is_not_no_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    command = _planned(tmp_path, monkeypatch, ())
    policy = tmp_path / "etc-codex"
    if what == "a file":
        policy.rmdir()
        policy.touch()
    else:
        policy.chmod(0)
    ran = subprocess.run(command, capture_output=True, text=True, timeout=600, check=False)
    policy.chmod(0o700)
    (why,) = judge(ran.stdout, (), ran.stderr).invalid
    assert "whether this machine has a policy is not known" in why


@pytest.mark.unit
def test_a_clean_up_that_hangs_costs_no_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    released = threading.Event()
    monkeypatch.setattr(driver, "REMOVE_S", 0.2)
    monkeypatch.setattr(driver.shutil, "rmtree", lambda *_, **__: released.wait(60))
    monkeypatch.setattr(driver, "session", lambda case, _: {"name": case["name"]})
    started = time.monotonic()
    driver.finish({"name": "x", "place": str(tmp_path)}, {})
    released.set()
    assert time.monotonic() - started < 30
    assert json.loads(capsys.readouterr().out) == {"name": "x"}


@pytest.mark.unit
def test_the_driver_ends_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = _with_the_fake(tmp_path, monkeypatch, _named("allow-shell"), "hangs", deadline=2)
    run, session = report.failures()
    assert "the probe had not ended after 2 s" in run
    assert "had not ended when the probe was stopped" in session


@pytest.mark.unit
def test_a_run_without_any_session_is_judged() -> None:
    """The container never started. That is what the failure has to say, for every case."""
    report = judge("", CASES, "docker run ended with 125")
    assert "docker run ended with 125" in report.failures()[0]
    assert not any(report.holds(c) for c in Capability)
    for result in report.results:
        assert set(result.said()["saw"].values()) == {"inconclusive"}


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
@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"codex": "unknown"}, "nobody knows which Codex ran"),
        ({"codex": "error"}, "nobody knows which Codex ran"),
        ({"uid": 0}, "it ran as root"),
        ({"policy": ("/etc/codex/requirements.toml",)}, "allow_managed_hooks_only"),
        ({"trouble": "docker run ended with 137"}, "ended with 137"),
    ],
    ids=["no-version", "no-number", "root", "policy", "trouble"],
)
def test_no_capability_holds_in_a_run_that_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: JsonObject, why: str
) -> None:
    good = _with_the_fake(tmp_path, monkeypatch, _named("allow-shell", "deny-shell"))
    first = json.loads(good.lines()[1])
    assert (first["capability"], first["holds"], first["valid_run"]) == (BLOCK, True, True)
    bad = replace(good, **change)
    (failure,) = bad.failures()
    assert why in failure
    for line in map(json.loads, bad.lines()):
        assert not line.get("holds")
        assert line["valid_run"] is False
        assert why in line["invalid_because"][0]
    # What the sessions showed is still there.
    assert json.loads(bad.lines()[1])["cases"] == {"allow-shell": True, "deny-shell": True}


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


# --- the log of the CI job ------------------------------------------------------


def _commands(text: str) -> list[str]:
    """The lines that the runner of GitHub Actions takes for commands."""
    lines = re.split(r"\r\n|\r|\n", text)
    return [line for line in lines if line.lstrip().startswith("::") or "##[" in line]


@pytest.mark.unit
def test_the_log_says_why_a_search_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cases = _named("allow-code-mcp")
    command = _planned(tmp_path, monkeypatch, cases, "names the tool in an error")
    ran = subprocess.run(command, capture_output=True, text=True, timeout=600, check=False)
    written: list[str] = []
    diary = Diary(CiLog(written.append, {}), json.loads(Path(command[-1]).read_text()))
    for line in ran.stdout.splitlines():
        diary.line(line)
    plan, machine, session = written
    assert '"jobs": 4' in plan
    assert "codex-cli 0.0.1" in machine
    head, *body, end = session.splitlines()
    assert (head, end) == ("::group::codex probe: allow-code-mcp, inconclusive", "::endgroup::")
    text = "\n".join(body)
    for part in (
        "trouble: the model was not offered tools.mcp__probe__touch in exec",
        "exit status: 0",
        '["custom exec", "function collaboration.spawn_agent"]',
        'declared in exec: ["exec_command", "apply_patch"]',
        '"type": "custom_tool_call_output"',
        "unknown tool mcp__probe__touch",
        "hook log:",
        "stdout:",
        "stderr:",
    ):
        assert part in text


@pytest.mark.unit
def test_nothing_from_codex_is_a_command_for_github() -> None:
    bad = "::error::x\n  ::set-output name=a::b\rfoo\r::stop-commands::x\n##[error]x ###[group]\x1b[0m\n"
    written: list[str] = []
    log = CiLog(written.append, {})
    log.group(f"a\n{bad}", bad)
    log.verdict([bad])
    assert _commands("".join(written)) == [written[0].splitlines()[0], "::endgroup::"]
    assert "\x1b" not in "".join(written)
    assert _commands(bad)


@pytest.mark.unit
def test_the_log_has_a_limit() -> None:
    written: list[str] = []
    record: JsonObject = {
        "exit": 1,
        "requests": [{"offers": ["x" * 9000], "input": [{"output": "\u5b57" * 9000}] * 40}],
        "log": "\x00" * 90_000,
        "stderr": "y" * 90_000 + "the last word",
    }
    names = [c.name for c in CASES]
    plan: JsonObject = {"cases": [{"name": n, "argv": ["z" * 9000]} for n in names]}
    diary = Diary(CiLog(written.append, {}), plan)
    for name in names:
        diary.line(json.dumps(record | {"name": name}))
    # Every session of a real run has room.
    assert len(written) == 1 + len(names)
    assert all("the last word" in w for w in written[1:])
    assert max(len(w.encode()) for w in written) <= MOST_IN_A_GROUP + 300
    for _ in range(100):
        diary.line(json.dumps(record | {"name": names[0]}))
    assert "left out, the log is full" in written[-1]
    assert sum(len(w.encode()) for w in written) <= MOST_IN_ALL + 100 * 300


@pytest.mark.unit
def test_the_log_has_no_secret_of_the_job() -> None:
    written: list[str] = []
    log = CiLog(written.append, {"GITHUB_TOKEN": "ghs_0123456789", "HOME": "/home/x"})
    log.group("ghs_0123456789", "a ghs_0123456789 b /home/x")
    log.verdict(["ghs_0123456789"])
    text = "".join(written)
    assert "ghs_0123456789" not in text
    assert "a [the value of GITHUB_TOKEN] b /home/x" in text


@pytest.mark.unit
def test_a_secret_is_found_in_json_in_parts_and_before_a_cut() -> None:
    written: list[str] = []
    env = {"A_KEY": 'first "line" of it\nsecond line of it', "B_KEY": 'first "line', "C_KEY": "x"}
    log = CiLog(written.append, env)
    assert log.clean(json.dumps(env["A_KEY"])) == '"[the value of A_KEY]"'
    assert log.clean("a second line of it") == "a [the value of A_KEY]"
    diary = Diary(log, {"cases": [{"name": "x", "argv": []}]})
    # The log keeps only the start and the end of this.
    for before in range(1960, 2040, 7):
        diary.line(json.dumps({"name": "x", "stderr": "." * before + env["A_KEY"] + "." * 9000}))
    assert "[the value of A_KEY]" in "".join(written)
    assert "line" not in "".join(written[1:])


_BAD_DOCKER = """#!/bin/sh
case "$1 $BREAKS" in
  "pull pull"|"run run") echo '::error::out ghs_0123456789'; echo '##[error]ghs_0123456789' >&2; exit 1;;
esac
"""


@pytest.mark.unit
@pytest.mark.parametrize("breaks", ["pull", "run", "judge"])
def test_whatever_goes_wrong_leaves_the_test_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, breaks: str
) -> None:
    """The whole live test, with a Docker that starts nothing."""
    docker = tmp_path / "bin/docker"
    docker.parent.mkdir()
    docker.write_text(_BAD_DOCKER)
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(docker.parent), prepend=os.pathsep)
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_0123456789")
    monkeypatch.setenv("BREAKS", breaks)
    if breaks == "judge":

        def crash(*_: object) -> None:
            raise ValueError("::error::ghs_0123456789")

        monkeypatch.setitem(globals(), "judge", crash)
    written: list[str] = []
    log = CiLog(written.append, os.environ)
    with pytest.raises(pytest.fail.Exception) as failed:
        _fail_with(log, lambda: _probe(tmp_path, log))
    # Else pytest prints the values around it too.
    assert not failed.value.pytrace
    said = str(failed.value)
    assert "[the value of GITHUB_TOKEN]" in said
    assert "ghs_0123456789" not in said + "".join(written)
    assert _commands(said) == []


@pytest.mark.unit
def test_the_environment_of_the_job_does_not_reach_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_0123456789")
    prepare(tmp_path, SEEN_AS, "/workspace", _named("allow-shell"), jobs=1, seconds=1)
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files
    assert not any(b"ghs_0123456789" in p.read_bytes() for p in files)


@pytest.mark.unit
def test_the_live_probe_comes_first() -> None:
    """CI stops at the first failure, and nothing else tells about the real Codex."""
    here = Path(__file__)
    other = here.parents[2] / "syn-shared/tests/test_storage_settings.py"
    command = [sys.executable, "-m", "pytest", "--collect-only", "-m", "integration"]
    ran = subprocess.run(
        [*command, "-p", "no:cacheprovider", str(other), str(here)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        cwd=here.parents[3],
    )
    found = [line for line in ran.stdout.splitlines() if "::" in line]
    assert "test_codex_probe.py" in found[0], ran.stdout + ran.stderr
    assert any("test_storage_settings.py" in line for line in found)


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
