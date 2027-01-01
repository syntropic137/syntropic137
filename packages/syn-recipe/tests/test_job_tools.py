"""The tools of a job: a real git repository and socket, a fake builder, a script as the agent."""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import tracemalloc
from dataclasses import replace
from functools import partial
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
import yaml

from syn_recipe.bundle import tree_digest
from syn_recipe.evals import broker as evals_broker
from syn_recipe.evals import trees
from syn_recipe.evals.broker import Door, RequestRefusedError, Submission, clean, without
from syn_recipe.evals.sockets import holding, listen
from syn_recipe.evals.trees import GitError, git, restore_git
from syn_recipe.jobs import run as jobs_run
from syn_recipe.jobs.broker import Ask, Desk, _Cleaning
from syn_recipe.jobs.registry import Grant, NotSettledError, file_digest, settle
from syn_recipe.jobs.run import Order, run
from syn_recipe.loader import RecipeError, load_recipe
from syn_recipe.tools import call

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

    from syn_recipe.evals.broker import Builder
    from syn_recipe.jobs.http_call import Attempt
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue
    from syn_recipe.tools import ToolResult

pytestmark = pytest.mark.unit

# Passes if value.txt holds "good". It counts its runs in a file that the test owns.
BUILDER = """#!{python}
import json, os, sys, time
from pathlib import Path
operation, target, package = sys.argv[1:]
repo, _, sha = target.partition("@")
turn = Path(os.environ["CONTROL"], "turn")
turn.write_text(turn.read_text() + "x" if turn.exists() else "x")
while Path(os.environ["CONTROL"], "wait").exists():
    time.sleep(0.05)
passed = "good" in Path("value.txt").read_text()
print(json.dumps({{
    "outcome": "PASS" if passed else "BUILD_FAIL", "repo": repo, "commit": sha,
    "packages": [package], "job_id": f"job-{{len(turn.read_text())}}",
    "build_secs": 1.5, "crates_compiled": 7, "place": "near", "log_tail": " ".join(sorted(os.environ)),
}}))
sys.exit(0 if passed else 1)
"""
INPUT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["repo", "sha", "package"],
    "properties": {
        "repo": {"type": "string", "pattern": "[a-z]+/[a-z]+"},
        "sha": {"type": "string", "pattern": "[0-9a-f]{40}"},
        "package": {"type": "string", "pattern": "[a-z]+"},
    },
}
CONTRACT: dict[str, object] = {
    "id": "example.build",
    "version": "1.0.0",
    "implementation": {"version": "1.0.0"},
    "timeout_s": 60,
    "operations": [
        {
            "name": "test",
            "argv": ["test", "{repo}@{sha}", "{package}"],
            "effects": "remote-compute",
            "input": INPUT,
        }
    ],
    "exit_codes": [
        {"code": 0, "class": "pass", "retry": "never"},
        {"code": 1, "class": "fail", "retry": "after-change"},
    ],
}


def tool_yaml(command: str, **contract: object) -> str:
    about = {"name": "build", "command": command, "protocol": "subprocess"}
    return yaml.safe_dump(about | {"contract": CONTRACT | contract})


class Setup:
    """A repository, a recipe that asks for a tool, and an operator who registered it."""

    def __init__(self, root: Path) -> None:
        self.root, self.clone, self.recipe = root, root / "clone", root / "recipe"
        self.installed, self.registry = root / "operator/build", root / "operator/registry.yaml"
        self.clone.mkdir()
        git("init", "-q", cwd=self.clone)
        (self.clone / "value.txt").write_text("bad\n")
        git("add", "-A", cwd=self.clone)
        git("commit", "-q", "-m", "base", cwd=self.clone)
        (self.recipe / "agents").mkdir(parents=True)
        (self.recipe / "recipe.yaml").write_text("name: r\nversion: 1.0.0\n")
        self.agent("tools: [Bash, builder]")
        self.ask()
        self.installed.mkdir(parents=True)
        (self.installed / "tool.yaml").write_text(tool_yaml("./build.py"))
        script = self.installed / "build.py"
        script.write_text(BUILDER.format(python=sys.executable))
        script.chmod(0o755)
        self.register()

    def agent(self, line: str) -> None:
        (self.recipe / "agents/main.yaml").write_text(f"name: main\n{line}\n")

    def ask(self, **contract: object) -> None:
        (self.recipe / "tools/builder").mkdir(parents=True, exist_ok=True)
        # The recipe's own command must never run, so there is none by this name.
        text = tool_yaml("no-such-program", **contract)
        (self.recipe / "tools/builder/tool.yaml").write_text(text)

    def register(self, name: str = "example.build", **change: object) -> None:
        entry: dict[str, object] = {
            "directory": "build",
            "digest": tree_digest(self.installed),
            "binds": "workspace-commit",
            "env": ["CONTROL"],
        }
        registry = {"schema": "syn137.tool-registry/v1", "tools": {name: entry | change}}
        self.registry.write_text(yaml.safe_dump(registry))

    def order(self, script: str, wall_limit_s: float = 60) -> Order:
        return Order(
            recipe=load_recipe(self.recipe),
            agent="main",
            registry=self.registry,
            repo="octo/repo",
            clone=self.clone,
            base="HEAD",
            out=self.root / "out",
            command=("/bin/sh", "-c", script),
            wall_limit_s=wall_limit_s,
        )

    def calls(self) -> list[dict[str, object]]:
        return [json.loads(x) for x in (self.root / "out/calls.jsonl").read_text().splitlines()]

    def said(self, name: str = "said") -> dict[str, object]:
        """What the client printed, kept by the agent outside of its workspace."""
        return json.loads((self.root / name).read_text())


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    monkeypatch.setenv("PRIVATE_THING", "the operator's")
    return Setup(tmp_path)


def test_a_job_builds_its_uncommitted_files_and_says_what_passed(setup: Setup) -> None:
    before = git("status", "--porcelain", "--branch", cwd=setup.clone)
    script = f"""
        tool builder test package=core > {setup.root}/first; test $? = 1 || exit 9
        echo good > value.txt
        tool builder test package=core > {setup.root}/second
    """
    done = run(setup.order(script))
    assert (done["exit_code"], done["passed"]) == (0, ["builder test core"])
    assert git("show", f"{done['commit']}:value.txt", cwd=setup.clone) == "good"
    assert git("rev-parse", f"{done['commit']}^", cwd=setup.clone) == done["base"]
    assert git("status", "--porcelain", "--branch", cwd=setup.clone) == before
    first, second = setup.said("first"), setup.said("second")
    assert (first["outcome"], second["outcome"]) == ("fail", "pass")
    assert second["schema"] == "apss.tool-result/v1"
    assert json.loads((setup.root / "out/job.json").read_text()) == done


def test_every_call_is_one_record_with_its_cost(setup: Setup) -> None:
    script = f"tool builder test package=core > {setup.root}/said; tool builder push x=1; true"
    run(setup.order(script))
    real, refused = setup.calls()
    assert (real["operation"], real["inputs"]) == ("test", {"package": "core"})
    assert (real["build_secs"], real["crates_compiled"], real["place"]) == (1.5, 7, "near")
    assert (real["outcome"], real["build_job"]) == ("fail", "job-1")
    # What it cost is not for the agent, and what the agent made up is not for the record.
    assert "crates_compiled" not in json.dumps(setup.said())
    assert refused["outcome"] == "refused"
    assert not {"operation", "place"} & {*refused}


def test_an_edit_after_the_last_build_is_not_proven(setup: Setup) -> None:
    done = run(setup.order("echo good > value.txt; tool builder test package=core; echo x > a"))
    assert (done["exit_code"], done["passed"]) == (0, [])


@pytest.mark.parametrize(
    ("asks", "says"),
    [
        ("other test package=core", "this job has these tools: builder"),
        ("builder push package=core", "builder can: test"),
        ("builder test", "takes exactly: package"),
        ("builder test package=core repo=octo/other", "takes exactly: package"),
        ("builder test package=core sha=" + "a" * 40, "takes exactly: package"),
        ("builder test package=--force", "does not accept that package"),
    ],
)
def test_the_agent_gets_nothing_beyond_the_contract(setup: Setup, asks: str, says: str) -> None:
    done = run(setup.order(f"tool {asks} > {setup.root}/said; exit $?"))
    assert done["exit_code"] == 2
    assert says in str(setup.said()["detail"])
    assert not (setup.root / "control/turn").exists()


def _answer_with(setup: Setup, code: int, **data: object) -> dict[str, object]:
    """What the agent is told if the tool ends like this."""
    exits = [
        {"code": 0, "class": "pass", "retry": "never"},
        {"code": 1, "class": "fail", "retry": "after-change"},
        {"code": 3, "class": "no-verdict", "retry": "inspect-first"},
    ]
    (setup.installed / "tool.yaml").write_text(tool_yaml("./build.py", exit_codes=exits))
    setup.ask(exit_codes=exits)
    script = (setup.installed / "build.py").read_text()
    script = script.replace('    "packages": [package],', f'    **{data!r}, "packages": [package],')
    script = script.replace("sys.exit(0 if passed else 1)", f"sys.exit({code})")
    (setup.installed / "build.py").write_text(script)
    setup.register()
    run(
        setup.order(
            f"echo good > value.txt; tool builder test package=core > {setup.root}/said; true"
        )
    )
    said = setup.said()
    assert isinstance(said["data"], dict)
    return said["data"]


def test_the_agent_can_read_why_there_is_no_verdict(setup: Setup) -> None:
    data = _answer_with(setup, 3, reason="no worker is free")
    assert (data["outcome"], data["reason"]) == ("PASS", "no worker is free")
    (record,) = setup.calls()
    assert record["outcome"] == "no-verdict"
    # Which files the build got, also if they change later.
    sent = str(record["commit"])
    assert git("show", f"{sent}:value.txt", cwd=setup.clone) == "good"
    # It proves nothing, but it was paid for.
    spent = (record["build_job"], record["build_secs"], record["crates_compiled"])
    assert spent == ("job-1", 1.5, 7)
    assert "crates_compiled" not in data


def test_the_agent_gets_the_tests_that_the_tool_lists(setup: Setup) -> None:
    counts = {"passed": 1, "failed": 0, "ignored": 0}
    crash = {"outcome": "CRASH", "unfinished_tests": ["a::c"], "counts": counts}
    data = _answer_with(setup, 1, tests={"a::b": "ok"}, **crash)
    assert (data["tests"], data["unfinished_tests"]) == ({"a::b": "ok"}, ["a::c"])


def test_a_pass_with_an_unfinished_test_is_no_verdict(setup: Setup) -> None:
    counts = {"passed": 1, "failed": 0, "ignored": 0}
    _answer_with(setup, 0, tests={"a::b": "ok"}, unfinished_tests=["a::c"], counts=counts)
    assert setup.calls()[0]["outcome"] == "no-verdict"
    assert json.loads((setup.root / "out/job.json").read_text())["passed"] == []


@pytest.mark.parametrize("key", ["op", "operation"])
def test_a_report_about_another_operation_is_no_verdict(setup: Setup, key: str) -> None:
    data = _answer_with(setup, 0, **{key: "check"})
    (record,) = setup.calls()
    assert (record["outcome"], record["build_job"]) == ("no-verdict", "job-1")
    assert record["commit"] == json.loads((setup.root / "out/job.json").read_text())["commit"]
    # Its PASS is about something else.
    assert data["outcome"] == ""


def test_a_cleaned_name_hides_no_failure_and_an_empty_list_is_shown(setup: Setup) -> None:
    counts = {"passed": 1, "failed": 1, "ignored": 0}
    tests = {"x?token=a": "failed", "x?token=b": "ok"}
    lists = {"tests": tests, "unfinished_tests": [], "counts": counts, "outcome": "TEST_FAIL"}
    data = _answer_with(setup, 1, **lists)
    assert (data["tests"], data["unfinished_tests"]) == ({"x?[removed]": "failed"}, [])


def test_without_arguments_the_client_lists_what_there_is(setup: Setup) -> None:
    run(setup.order(f"tool > {setup.root}/said"))
    about = {"takes": ["package"], "about": ""}
    assert setup.said() == {"tools": {"builder": {"test": about}}}


def test_the_client_starts_with_the_python_of_the_sandbox(setup: Setup) -> None:
    theirs = setup.root / "python-in-there"
    theirs.symlink_to(sys.executable)
    script = f"head -1 $(command -v tool) > {setup.root}/first; tool > {setup.root}/said"
    done = run(replace(setup.order(script), client_python=str(theirs)))
    assert (done["exit_code"], (setup.root / "first").read_text()) == (0, f"#!{theirs}\n")
    assert "builder" in json.dumps(setup.said())


@pytest.mark.parametrize("python", ["python3", "/a b/python3", "/usr/bin/python3\nx", ""])
def test_a_python_that_the_first_line_cannot_hold_is_refused(setup: Setup, python: str) -> None:
    with pytest.raises(RecipeError, match="no absolute path"):
        replace(setup.order("true"), client_python=python)


def test_the_tool_gets_only_the_registered_variables(setup: Setup) -> None:
    run(setup.order(f"tool builder test package=core > {setup.root}/said"))
    data = setup.said()["data"]
    assert isinstance(data, dict)
    names = set(str(data["log_tail"]).split())
    assert {"PATH", "CONTROL"} <= names
    assert "PRIVATE_THING" not in names


@pytest.mark.parametrize(
    ("break_it", "says"),
    [
        (lambda s: s.register("example.other"), "example.build is not registered here"),
        (lambda s: s.ask(version="2.0.0"), "wants example.build 2.0.0, and 1.0.0 is registered"),
        (lambda s: s.ask(timeout_s=9), "disagree on what example.build"),
        (lambda s: (s.installed / "more").write_text("x"), "is not what was registered"),
        (lambda s: s.register(programs={"git": "0" * 64}), "the program git is not"),
        (lambda s: s.register(programs={"no-such": "0" * 64}), "the program no-such is not"),
        (lambda s: s.agent("model: {}"), "has no list of tools"),
        (lambda s: s.agent("tools: [Bash]"), "lists no tool with a contract"),
    ],
)
def test_a_job_that_does_not_fit_the_registry_never_starts(
    setup: Setup, break_it: Callable[[Setup], object], says: str
) -> None:
    break_it(setup)
    with pytest.raises(NotSettledError, match=says):
        run(setup.order("true"))
    assert not (setup.root / "out").exists()


def _takes(argv: list[str], *names: str) -> dict[str, object]:
    word = {"type": "string", "pattern": "[A-Za-z0-9/=-]+"}
    inputs = INPUT | {"required": [*names], "properties": dict.fromkeys(names, word)}
    return CONTRACT["operations"][0] | {"argv": argv, "input": inputs}  # type: ignore[index]


def _install(setup: Setup, operation: dict[str, object], binds: str, script: str = "") -> None:
    """Both the recipe and the operator have a tool with this operation."""
    (setup.installed / "tool.yaml").write_text(tool_yaml("./build.py", operations=[operation]))
    setup.ask(operations=[operation])
    if script:
        (setup.installed / "build.py").write_text(f"#!{sys.executable}\n{script}")
    setup.register(binds=binds)


# A tool that has nothing to do with the workspace. It says what it was given and where it ran.
LOOKUP = """
import json, os, sys
print(json.dumps({
    "asked": sys.argv[1:], "files": os.listdir(), "env": sorted(os.environ),
    "commit": "c" * 40, "job_id": "job-7", "build_secs": 9, "place": "x",
    "found": [{"link": "https://me:hunter2@example.org/x", "n": 3, "ok": None}],
}))
"""


def _watch_commits(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Which module committed the workspace, each time that one does."""
    made: list[str] = []
    for module in (evals_broker, jobs_run):

        def commit(*args: object, _module: ModuleType = module, **kwargs: object) -> str:
            made.append(_module.__name__)
            return trees.commit_tree(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(module, "commit_tree", commit)
    return made


def test_a_tool_without_a_binding_answers_and_proves_nothing(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    desks, real = [], Desk._write

    def write(desk: Desk, asked: JsonObject, result: ToolResult, seconds: float) -> ToolResult:
        desks.append(desk)
        return real(desk, asked, result, seconds)

    monkeypatch.setattr(Desk, "_write", write)
    commits = _watch_commits(monkeypatch)
    operation = _takes(["find", "{query}", "{limit}"], "query", "limit")
    _install(setup, operation, "none", LOOKUP)
    done = run(setup.order(f"tool builder test query=a/b limit=5 > {setup.root}/said"))
    said = setup.said()
    data = said["data"]
    assert isinstance(data, dict)
    assert (said["outcome"], data["asked"]) == ("pass", ["find", "a/b", "5"])
    # It runs in a place of its own, which does not stay.
    assert data["files"] == []
    assert not [path.name for path in (setup.root / "out").iterdir() if "call-" in path.name]
    assert "PRIVATE_THING" not in data["env"]
    # The whole answer is shown, but for what looks like a secret.
    assert data["found"] == [{"link": "https://[removed]@example.org/x", "n": 3, "ok": None}]
    # Its pass is about no files, whatever commit it names.
    assert (done["exit_code"], done["passed"], desks[0].passed) == (0, [], {})
    # None was made for the call, only the one that every job ends with.
    assert commits == ["syn_recipe.jobs.run"]
    (record,) = setup.calls()
    assert (record["outcome"], record["inputs"]) == ("pass", {"query": "a/b", "limit": "5"})
    assert (record["commit"], record["build_job"], record["build_secs"]) == (None, None, None)
    # Only a build has a place, whatever another tool calls one.
    assert "place" not in record


def test_a_tool_without_a_binding_that_changes_ends_the_job(setup: Setup) -> None:
    ran = setup.root / "control/ran"
    tool = f"open({str(ran)!r}, 'a').write('x')\n{LOOKUP}"
    _install(setup, _takes(["{query}"], "query"), "none", tool)
    script = f"echo x > {setup.installed}/more; tool builder test query=a > {setup.root}/said"
    with pytest.raises(NotSettledError, match="is not what was registered"):
        run(setup.order(script))
    assert setup.said()["detail"] == "the broker failed"
    assert not ran.exists()


def test_after_a_tool_changed_while_it_ran_nothing_runs_any_more(setup: Setup) -> None:
    ran, more = setup.root / "control/ran", setup.installed / "more"
    tool = f"open({str(ran)!r}, 'a').write('x')\nopen({str(more)!r}, 'w')\n{LOOKUP}"
    _install(setup, _takes(["{query}"], "query"), "none", tool)
    # The change is undone before the second call, so only the first one can tell.
    ask = f"tool builder test query=a > {setup.root}"
    with pytest.raises(NotSettledError, match="is not what was registered"):
        run(setup.order(f"{ask}/first; rm {more}; {ask}/second"))
    for name in ("first", "second"):
        assert (setup.said(name)["outcome"], setup.said(name)["data"]) == ("unknown", {})
    assert ran.read_text() == "x"


def test_what_is_cleaned_away_hides_nothing_else(setup: Setup) -> None:
    exits = [{"code": 0, "class": "pass", "retry": "never", "meaning": "see https://me:pw1@x.org"}]
    operation = _takes(["{query}"], "query")
    (setup.installed / "tool.yaml").write_text(
        tool_yaml("./build.py", operations=[operation], exit_codes=exits)
    )
    setup.ask(operations=[operation], exit_codes=exits)
    script = """
import json, sys
twice = {"x?token=a": "failed", "x?token=b": "ok"}
print(json.dumps(twice if sys.argv[1] == "twice" else {}))
"""
    (setup.installed / "build.py").write_text(f"#!{sys.executable}\n{script}")
    setup.register(binds="none")
    ask = "tool builder test query="
    run(setup.order(f"{ask}twice > {setup.root}/first; {ask}none > {setup.root}/second"))
    first, second = setup.said("first"), setup.said("second")
    assert first["data"] == {"x?[removed]": "failed", "x?[removed] (2)": "ok"}
    assert first["detail"] == second["detail"] == "see https://[removed]@x.org"
    assert second["data"] == {}


def test_a_call_that_was_let_in_does_not_run_once_another_one_failed(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = setup.root / "control/ran"
    tool = f"open({str(ran)!r}, 'a').write('x')\n{LOOKUP}"
    _install(setup, _takes(["{query}"], "query"), "none", tool)
    order = setup.order("tool builder test query=a & tool builder test query=b & wait")
    turns, is_broken, real = itertools.count(), threading.Event(), Desk._failed

    def check(_: Grant) -> None:
        if threading.current_thread() is threading.main_thread():
            return
        if next(turns) == 0:
            # Its files were fine, and before it can start the other call finds a change.
            assert is_broken.wait(30)
        else:
            raise NotSettledError("changed")

    def failed(desk: Desk, ask: Ask) -> ToolResult:
        is_broken.set()
        return real(desk, ask)

    monkeypatch.setattr(Grant, "check", check)
    monkeypatch.setattr(Desk, "_failed", failed)
    with pytest.raises(NotSettledError, match="changed"):
        run(order)
    assert not ran.exists()
    assert [call["outcome"] for call in setup.calls()] == ["unknown", "unknown"]


def test_a_door_that_closes_waits_for_who_is_in_it_and_lets_nobody_else_in(setup: Setup) -> None:
    """The process starts inside. So it runs before the end, which waits for it, or never."""
    grants = settle(load_recipe(setup.recipe), "main", setup.registry)
    order, door = [], Door()

    def close() -> None:
        door.close(RequestRefusedError("too late"))
        order.append("closed")

    closing = threading.Thread(target=close)
    with door.held():
        closing.start()
        deadline = time.monotonic() + 30
        while door._why is None:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        closing.join(0.2)
        assert closing.is_alive(), "it does not wait"
        order.append("started")
    closing.join()
    assert order == ["started", "closed"]
    with pytest.raises(RequestRefusedError, match="too late"), door.held():
        pass
    inputs = {"repo": "octo/repo", "sha": "a" * 40, "package": "core"}
    with pytest.raises(RequestRefusedError, match="too late"):
        call(grants["builder"].tool, "test", inputs, setup.clone, starting=door.held())
    assert not (setup.root / "control/turn").exists()


def test_who_waits_at_the_door_does_not_start_once_it_closes() -> None:
    door, came = Door(), []

    def start() -> None:
        with contextlib.suppress(RequestRefusedError), door.held():
            came.append("started")

    with door.held():
        # Both now wait for the lock, and either of them can get it first.
        threads = [
            threading.Thread(target=start),
            threading.Thread(target=door.close, args=(RequestRefusedError("too late"),)),
        ]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 30
        while door._why is None:
            assert time.monotonic() < deadline, "it says so only once it has the lock"
            time.sleep(0.01)
    for thread in threads:
        thread.join()
    assert came == []


@pytest.mark.parametrize(
    ("said", "shown"),
    [("abcd" * 20_000, "[removed]"), ("0000x" * 16_000, "[removed]x" * 16_000)],
    ids=["several that overlap", "one again and again"],
)
def test_many_places_need_little_memory(
    monkeypatch: pytest.MonkeyPatch, said: str, shown: str
) -> None:
    for number, value in enumerate(("abcd", "bcda", "cdab", "dabc", "0000")):
        monkeypatch.setenv(f"SOME_TOKEN_{number}", value)
    tracemalloc.start()
    try:
        assert clean(said, ()) == shown
        assert tracemalloc.get_traced_memory()[1] < 2_000_000
    finally:
        tracemalloc.stop()


def test_a_short_secret_in_a_long_run_is_one_place(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_TOKEN", "0000")
    text = "a" + "0" * 200_000 + "b0000c000d00000"
    tracemalloc.start()
    try:
        assert clean(text, ()) == "a[removed]b[removed]c000d[removed]"
        assert tracemalloc.get_traced_memory()[1] < 5_000_000
    finally:
        tracemalloc.stop()


def test_a_failed_check_counts_before_its_call_has_cleaned_up(tmp_path: Path) -> None:
    desk = Desk("job", {}, {}, Submission(tmp_path, "base", (), (), ()), tmp_path / "calls.jsonl")

    def changed() -> None:
        raise NotSettledError("changed")

    with pytest.raises(NotSettledError, match="changed"):
        desk._still_good(changed)
    # Nobody has called ``_failed`` yet.
    with pytest.raises(NotSettledError, match="changed"):
        desk._still_good(lambda: None)


@pytest.mark.parametrize("binds", ["none", "workspace-commit"])
def test_nothing_starts_if_the_job_ends_during_the_check(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, binds: str
) -> None:
    ran = setup.root / "control/ran"
    names = ("repo", "sha", "query") if binds == "workspace-commit" else ("query",)
    tool = f"open({str(ran)!r}, 'a').write('x')\n{LOOKUP}"
    _install(setup, _takes([f"{{{name}}}" for name in names], *names), binds, tool)
    order, real = setup.order(f"tool builder test query=a > {setup.root}/said"), Desk._carry_out

    def carry_out(desk: Desk, ask: Ask, attempt: Attempt) -> ToolResult:
        monkeypatch.setattr(Grant, "check", lambda _: desk.submission.end())
        return real(desk, ask, attempt)

    monkeypatch.setattr(Desk, "_carry_out", carry_out)
    run(order)
    assert not ran.exists()
    assert (setup.said()["outcome"], "is over" in str(setup.said()["detail"])) == ("refused", True)


@pytest.mark.parametrize(
    ("said", "shown"),
    [
        ("https://h/p?private-id?token=abc", "https://h/p?[removed]"),
        ("https://h/p?a=1&my?key=abc&b=2", "https://h/p?a=1&[removed]&b=2"),
        ("https://me:pw@h/p?token=abc", "https://[removed]@h/p?[removed]"),
        ("p?a=1&b=2 token=c", "p?a=1&b=2 token=c"),
        ("password: password: pw1 rest", "[removed] rest"),
        ("Authorization: x  Authorization:Token pw1 rest", "[removed] rest"),
        ("Authorization: x\tAuthorization:Negotiate\tpw1 rest", "[removed] rest"),
        ("password:  password =pw1 rest", "[removed] rest"),
        ("password =\tpassword :pw1 rest", "[removed] rest"),
        ("-key:  -token:pw1 -token: rest", "[removed] [removed]"),
        ("password: ", "password: "),
        ("Authorization: Bearer  pw1 rest", "[removed] rest"),
        ("Authorization:\t  Basic \t pw1 rest", "[removed] rest"),
        ("bearer \t pw1 rest", "bearer \t [removed] rest"),
        ("password  :  pw1 rest", "[removed] rest"),
        ("x-api-key:   pw1 rest", "x-api[removed] rest"),
        ("Authorization: x Authorization: Bearer pw1 rest", "[removed] rest"),
        (
            '["https://a/p?token=first","https://b/p?signature=second"]',
            '["https://a/p?[removed]","https://b/p?[removed]"]',
        ),
        ("'?key=a','?my?key=b'&sig=c", "'?[removed]','?[removed]'&[removed]"),
        # What one rule removes still tells another one where a secret starts.
        ("?token=abasic pw rest", "?[removed] [removed] rest"),
    ],
)
def test_a_secret_in_a_query_is_removed_with_its_name(said: str, shown: str) -> None:
    assert clean(said, ()) == shown


def test_a_build_does_not_start_once_another_call_failed(tmp_path: Path) -> None:
    builder = cast("Builder", SimpleNamespace(unchanged=lambda: None))
    submission = Submission(tmp_path, "base", (), (), ())
    desk = Desk("job", {}, {"builder": builder}, submission, tmp_path / "calls.jsonl")
    builder.unchanged()
    desk.broken = NotSettledError("changed")
    with pytest.raises(NotSettledError, match="changed"):
        builder.unchanged()


def test_an_odd_or_huge_answer_is_cut_and_still_json(setup: Setup) -> None:
    script = """
import sys
odd = '{"big": 1e400, "many": ["last one"' + ', ""' * 900000 + ', "too late"]}'
print(odd if sys.argv[1] == "wide" else '{"a": "' + "?" * 3000000 + '"}')
"""
    _install(setup, _takes(["{query}"], "query"), "none", script)
    ask = "tool builder test query="
    started = time.monotonic()
    run(setup.order(f"{ask}wide > {setup.root}/wide; {ask}long > {setup.root}/long"))
    assert time.monotonic() - started < 60

    def no_such_number(name: str) -> None:
        raise AssertionError(name)

    text = (setup.root / "wide").read_text()
    data = json.loads(text, parse_constant=no_such_number)["data"]
    assert (data["big"], data["many"][0]) == ("inf", "last one")
    assert (data["many"][-1], len(data["many"]) < 51_000) == ("[cut: too many values]", True)
    long = setup.said("long")["data"]
    assert long == {"a": "?" * 3000000}


@pytest.mark.parametrize("secret", [False, True, None, 827391, 0.25])
def test_a_secret_that_is_no_text_in_json_is_removed_too(secret: JsonValue) -> None:
    cleaning = _Cleaning(partial(without, {json.dumps(secret)}))
    assert cleaning.of([secret, json.dumps(secret), 5]) == ["[removed]", "[removed]", 5]


def test_what_is_no_secret_stays_what_it_is() -> None:
    answer: JsonObject = {"a": [5, 0.5, True, False, None, "x"]}
    shown = _Cleaning(partial(without, {"827391"})).of(answer)
    assert json.dumps(shown) == json.dumps(answer)


def test_the_mark_of_a_cut_replaces_nothing() -> None:
    mark = "[cut: too many values]"
    cleaning = _Cleaning(partial(without, set()), left=2)
    assert cleaning.of({mark: "theirs", "b": 1}) == {mark: "theirs", f"{mark} (2)": None}


def test_what_passed_is_named_without_doubt() -> None:
    one = Ask("t", "test", (("a", "x b=y"), ("b", "z")))
    other = Ask("t", "test", (("a", "x"), ("b", "y b=z")))
    assert one.in_words() == "t test 'a=x b=y' b=z"
    assert other.in_words() == "t test a=x 'b=y b=z'"


def test_an_answer_that_is_nested_too_deep_is_cut(setup: Setup) -> None:
    script = "print('{\"a\": ' + '[' * 200 + '\"bottom\"' + ']' * 200 + '}')"
    _install(setup, _takes(["{query}"], "query"), "none", script)
    run(setup.order(f"tool builder test query=a > {setup.root}/said"))
    said = json.dumps(setup.said())
    assert "nested too deep" in said
    assert "bottom" not in said


def test_a_build_takes_the_inputs_of_its_contract(setup: Setup) -> None:
    names = ("repo", "sha", "package", "filter")
    operation = _takes(["test", "{repo}@{sha}", "{package}", "{filter}"], *names)
    script = BUILDER.format(python=sys.executable).partition("\n")[2]
    given = "operation, target, package = sys.argv[1:]\n"
    assert given in script
    # Any other filter ends without a report, and so without a pass.
    checked = "operation, target, package, chosen = sys.argv[1:]\n"
    checked += "if chosen != 'a': sys.exit(f'the filter is {chosen}')\n"
    script = script.replace(given, checked)
    _install(setup, operation, "workspace-commit", script)
    listed = f"tool > {setup.root}/menu; tool builder test package=core; "
    build = f"echo good > value.txt; tool builder test package=core filter=a > {setup.root}/said"
    done = run(setup.order(listed + build))
    assert '"takes": ["filter", "package"]' in json.dumps(setup.said("menu"))
    assert setup.calls()[0]["outcome"] == "refused"
    # A build of only some tests proves less, so the list says what was asked for.
    assert done["passed"] == ["builder test filter=a package=core"]


def test_a_build_without_a_package_still_has_to_name_its_commit(setup: Setup) -> None:
    operation = _takes(["test", "{repo}@{sha}", "{suite}"], "repo", "sha", "suite")
    _install(setup, operation, "workspace-commit")
    build = f"echo good > value.txt; tool builder test suite=all > {setup.root}/said; true"
    assert run(setup.order(build))["passed"] == ["builder test suite=all"]
    shutil.rmtree(setup.root / "out")
    script = (setup.installed / "build.py").read_text().replace('"commit": sha', '"commit": "x"')
    (setup.installed / "build.py").write_text(script)
    setup.register()
    assert run(setup.order(build))["passed"] == []
    assert "does not name the commit" in str(setup.said()["detail"])


@pytest.mark.parametrize(
    ("binds", "names", "says"),
    [
        ("workspace-commit", ("package",), "has to take repo and sha"),
        ("workspace-commit", ("sha", "package"), "has to take repo and sha"),
        ("none", ("repo", "query"), "takes repo, which only the broker may fill in"),
        ("none", ("sha",), "takes sha, which only the broker may fill in"),
    ],
)
def test_a_binding_that_does_not_fit_the_inputs_is_refused(
    setup: Setup, binds: str, names: tuple[str, ...], says: str
) -> None:
    _install(setup, _takes([f"{{{name}}}" for name in names], *names), binds)
    with pytest.raises(NotSettledError, match=says):
        run(setup.order("true"))


def test_the_program_behind_a_contract_may_be_a_newer_one(setup: Setup) -> None:
    setup.ask(implementation={"version": "0.9.0"})
    setup.register(programs={"git": file_digest(Path(str(shutil.which("git"))))})
    grants = settle(load_recipe(setup.recipe), "main", setup.registry)
    # The operator's program, whatever the recipe's own tool.yaml would run.
    assert grants["builder"].tool.directory == setup.installed.resolve()


def test_a_registered_tool_gets_no_credential(setup: Setup) -> None:
    setup.register(env=["GH_TOKEN"])
    with pytest.raises(RecipeError, match="GH_TOKEN is named like a credential"):
        run(setup.order("true"))


def test_a_tool_that_changes_during_the_job_ends_it(setup: Setup) -> None:
    script = f"echo x > {setup.installed}/more; tool builder test package=core > {setup.root}/said"
    with pytest.raises(NotSettledError, match="is not what was registered"):
        run(setup.order(script))
    assert setup.said()["detail"] == "the broker failed"
    # Seen before it ran, not after.
    assert not (setup.root / "control/turn").exists()


def test_a_tool_that_changes_while_a_build_waits_its_turn_does_not_run(setup: Setup) -> None:
    script = f"""
        touch {setup.root}/control/wait
        tool builder test package=core &
        until test -e {setup.root}/control/turn; do sleep 0.1; done
        tool builder test package=core &
        sleep 2
        echo x > {setup.installed}/more
        rm {setup.root}/control/wait
        wait
    """
    with pytest.raises(NotSettledError, match="is not what was registered"):
        run(setup.order(script))
    assert (setup.root / "control/turn").read_text() == "x"


def test_a_process_that_goes_on_sending_does_not_hold_the_job(setup: Setup) -> None:
    drip = setup.root / "drip.py"
    drip.write_text(
        "import os, socket, sys, time\nfrom pathlib import Path\nos.setsid()\n"
        "s = socket.socket(socket.AF_UNIX)\ns.connect('tool.sock')\n"
        "s.sendall(b'POST / HTTP/1.0\\r\\nContent-Length: 999\\r\\n\\r\\n')\n"
        "Path(sys.argv[1]).touch()\n"
        "for _ in range(60):\n    s.sendall(b' ')\n    time.sleep(1)\n"
    )
    ready = setup.root / "ready"
    script = (
        f"cd ../bin; {sys.executable} {drip} {ready} & until test -e {ready}; do sleep 0.1; done"
    )
    started = time.monotonic()
    assert run(setup.order(script))["exit_code"] == 0
    assert time.monotonic() - started < 40


def test_a_command_that_takes_too_long_is_stopped_with_its_children(setup: Setup) -> None:
    done = run(setup.order("(sleep 1; echo late > late) & sleep 30", wall_limit_s=0.3))
    assert (done["exit_code"], done["detail"]) == (None, "stopped after 0.3 s")
    assert git("ls-tree", "--name-only", str(done["commit"]), cwd=setup.clone) == "value.txt"
    # Not only too late for the commit.
    time.sleep(1.5)
    assert not (setup.root / "out/workspace/late").exists()


def test_a_new_link_is_not_submitted(setup: Setup) -> None:
    done = run(setup.order("ln -s /etc/passwd link"))
    assert done["commit"] is None
    assert "symlink" in str(done["detail"])


def test_a_repository_inside_the_workspace_is_not_submitted(setup: Setup) -> None:
    who = "git -c user.name=a -c user.email=a@example.invalid"
    script = f"""
        echo good > value.txt; mkdir inner; cd inner; echo 1 > file
        git init -q; git add -A; {who} commit -q -m inner; cd ..
        tool builder test package=core > {setup.root}/said; echo 2 > inner/file
    """
    done = run(setup.order(script))
    assert (setup.said()["outcome"], done["commit"], done["passed"]) == ("refused", None, [])
    assert "inner is a repository of its own" in str(done["detail"])


def test_an_empty_submodule_of_the_project_is_no_obstacle(setup: Setup) -> None:
    link = f"160000,{'a' * 40},module"
    git("update-index", "--add", "--cacheinfo", link, cwd=setup.clone)
    git("commit", "-q", "-m", "module", cwd=setup.clone)
    done = run(setup.order("echo good > value.txt; tool builder test package=core"))
    assert done["passed"] == ["builder test core"]


def test_the_record_repeats_nothing_from_a_refused_request(setup: Setup) -> None:
    run(setup.order(f"ln -s x made-up; tool builder test package=core > {setup.root}/said; true"))
    assert "made-up" in str(setup.said()["detail"])
    assert "made-up" not in json.dumps(setup.calls())


def test_a_request_that_the_server_fails_on_is_recorded(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object, **__: object) -> None:
        raise RecursionError

    monkeypatch.setattr("http.client.parse_headers", fail)
    client = "import socket; s = socket.socket(socket.AF_UNIX); s.connect('tool.sock'); "
    client += "s.sendall(b'POST / HTTP/1.0'); s.shutdown(socket.SHUT_WR); s.recv(99)"
    assert run(setup.order(f'cd ../bin && {sys.executable} -c "{client}"'))["exit_code"] == 0
    assert [call["outcome"] for call in setup.calls()] == ["refused"]


@pytest.mark.parametrize(
    "request_",
    [
        r"b'POST / HTTP/1.0\r\nContent-Length: 1\r\n\r\n{'",
        r"b'POST / HTTP/1.0\r\nContent-Length: ' + b'9' * 5000 + b'\r\n\r\n'",
        r"b'GET / HTTP/1.0\r\n\r\n'",
        r"b'\r\nPOST / HTTP/1.0\r\n\r\n'",
        r"b'POST / HTTP/1.0\r\nContent-Length: 2\r\nContent-Length: 9\r\n\r\n{}'",
        r"b'POST / HTTP/1.0\r\nTransfer-Encoding: chunked\r\nContent-Length: 2\r\n\r\n{}'",
        r"b'POST / HTTP/1.0\r\nContent-Length: 2\r\nno header\r\nTransfer-Encoding: chunked\r\n\r\n{}'",
        # Silent, also in the middle of a header.
        "b''",
        r"b'POST / HTTP/1.0\r\nContent-'",
    ],
)
def test_a_request_that_cannot_be_read_is_recorded_too(
    setup: Setup,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    request_: str,
) -> None:
    monkeypatch.setattr("syn_recipe.evals.sockets._SILENCE_S", 2)
    client = "import socket; s = socket.socket(socket.AF_UNIX); s.connect('tool.sock'); "
    client += f"s.sendall({request_}); s.recv(99)"
    script = f'cd ../bin && {sys.executable} -c "{client}"'
    assert run(setup.order(script))["exit_code"] == 0
    assert [call["outcome"] for call in setup.calls()] == ["refused"]
    assert "Traceback" not in capfd.readouterr().err


def test_a_verdict_that_is_not_on_record_does_not_count(setup: Setup) -> None:
    calls = setup.root / "out/calls.jsonl"
    script = f"""
        echo good > value.txt; rm {calls}; mkdir {calls}
        tool builder test package=core > {setup.root}/said; true
    """
    with pytest.raises(IsADirectoryError):
        run(setup.order(script))
    assert setup.said()["outcome"] == "unknown"


def test_requests_that_still_wait_at_the_end_are_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[object] = []

    def answer(request: dict[str, object]) -> tuple[int, dict[str, object]]:
        seen.append(request)
        return 200, {}

    # The full path would be too long for a socket.
    monkeypatch.chdir(tmp_path)
    with holding(tmp_path) as here:
        server = listen(here, "s", BaseHTTPRequestHandler, mode=0o600)
    with server, socket.socket(socket.AF_UNIX) as client:
        server.turned_away = lambda: answer({"unreadable": "late"})
        client.connect("s")
        server.turn_away_who_waits()
    assert seen == [{"unreadable": "late"}]


def test_a_client_that_finds_no_room_is_recorded_too(setup: Setup) -> None:
    client = setup.root / "client.py"
    client.write_text(
        "import socket\nheld = []\n"
        "for _ in range(33):\n    s = socket.socket(socket.AF_UNIX)\n    s.connect('tool.sock')\n"
        "    held.append(s)\n"
        "assert held[32].recv(9) == b''\n"
        "import pathlib, sys\npathlib.Path(sys.argv[1]).write_text("
        "pathlib.Path('../calls.jsonl').read_text())\n"
    )
    early = setup.root / "early"
    done = run(setup.order(f"cd ../bin && {sys.executable} {client} {early}"))
    assert done["exit_code"] == 0
    # Of the others nothing was read yet.
    assert [json.loads(x)["outcome"] for x in early.read_text().splitlines()] == ["refused"]


def test_a_request_that_ends_early_is_not_carried_out(setup: Setup) -> None:
    body = '{"tool": "builder", "operation": "test", "inputs": {"package": "core"}}'
    client = setup.root / "client.py"
    client.write_text(
        "import socket\ns = socket.socket(socket.AF_UNIX)\ns.connect('tool.sock')\n"
        f"s.sendall(b'POST / HTTP/1.0\\r\\nContent-Length: 99\\r\\n\\r\\n' + {body.encode()!r})\n"
        "s.shutdown(socket.SHUT_WR)\ns.recv(99)\n"
    )
    assert run(setup.order(f"cd ../bin && {sys.executable} {client}"))["exit_code"] == 0
    assert [call["outcome"] for call in setup.calls()] == ["refused"]
    assert not (setup.root / "control/turn").exists()


def test_a_wrong_command_line_is_refused_and_no_failed_build(setup: Setup) -> None:
    done = run(setup.order(f"tool builder > {setup.root}/said"))
    assert (done["exit_code"], setup.said()["outcome"]) == (2, "refused")


def test_files_that_git_cannot_commit_are_how_the_job_ended(setup: Setup) -> None:
    script = "echo '*.txt working-tree-encoding=UTF-16' > .gitattributes; echo x > value.txt"
    done = run(setup.order(script))
    assert (done["exit_code"], done["commit"]) == (0, None)
    assert "cannot be committed" in str(done["detail"])
    assert (setup.root / "out/job.json").exists()


def test_a_commit_that_git_cannot_name_is_how_the_job_ended(setup: Setup) -> None:
    git("update-ref", "refs/syn/jobs", "HEAD", cwd=setup.clone)
    done = run(setup.order("echo good > value.txt; tool builder test package=core"))
    assert (done["exit_code"], done["passed"]) == (0, [])
    # It is still known which one it was, and that git can delete it.
    assert git("show", f"{done['commit']}:value.txt", cwd=setup.clone) == "good"
    assert "no ref keeps its commit" in str(done["detail"])
    assert (setup.root / "out/job.json").exists()


def test_a_pipe_that_git_waits_for_does_not_hold_the_job(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("syn_recipe.evals.trees._ADD_LIMIT_S", 2)
    done = run(setup.order("mkfifo .gitattributes"))
    assert "could not read these files within 2 s" in str(done["detail"])


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
def test_a_closed_directory_is_refused_and_does_not_end_the_job(setup: Setup) -> None:
    # What the client needs is outside of the directory that is closed.
    script = f"""
        echo good > value.txt; chmod 0 .
        tool builder test package=core > {setup.root}/closed; code=$?
        chmod 755 {setup.root}/out/workspace; test $code = 2 || exit 9
        tool builder test package=core
    """
    done = run(setup.order(script))
    assert (done["exit_code"], done["passed"]) == (0, ["builder test core"])
    assert "gone or closed" in str(setup.said("closed")["detail"])


def test_a_directory_that_opens_again_is_still_the_agents_doing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(name: object) -> Callable[..., str]:
        def git_(*_: object, **__: object) -> str:
            raise PermissionError(13, "closed", str(name))

        return git_

    monkeypatch.setattr(trees, "_git", fails(tmp_path))
    with pytest.raises(trees.BadFilesError, match="gone or closed"):
        trees._read_files("add", source=tmp_path, env={})
    monkeypatch.setattr(trees, "_git", fails("git"))
    with pytest.raises(PermissionError):
        trees._read_files("add", source=tmp_path, env={})


def test_half_a_character_is_refused_whatever_the_pattern_says(setup: Setup) -> None:
    operation = {**CONTRACT["operations"][0]}  # type: ignore[index]
    package = {"type": "string", "pattern": "[^/]+"}
    operation["input"] = INPUT | {"properties": INPUT["properties"] | {"package": package}}  # type: ignore[operator]
    (setup.installed / "tool.yaml").write_text(tool_yaml("./build.py", operations=[operation]))
    setup.ask(operations=[operation])
    setup.register()
    client = setup.root / "client.py"
    body = r'{"tool": "builder", "operation": "test", "inputs": {"package": "\ud800"}}'
    client.write_text(
        "import socket\ns = socket.socket(socket.AF_UNIX)\ns.connect('tool.sock')\n"
        f"b = {body.encode()!r}\n"
        "s.sendall(b'POST / HTTP/1.0\\r\\nContent-Length: %d\\r\\n\\r\\n' % len(b) + b)\ns.recv(99)\n"
    )
    assert run(setup.order(f"cd ../bin && {sys.executable} {client}"))["exit_code"] == 0
    assert [call["outcome"] for call in setup.calls()] == ["refused"]


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
def test_a_file_in_a_closed_directory_keeps_no_pass(setup: Setup) -> None:
    script = "echo good > value.txt; tool builder test package=core; mkdir shut; echo x > shut/new"
    done = run(setup.order(f"{script}; chmod 0 shut"))
    (setup.root / "out/workspace/shut").chmod(0o755)
    assert (done["exit_code"], done["commit"], done["passed"]) == (0, None, [])
    assert "cannot look into every directory" in str(done["detail"])


def test_something_in_the_place_of_the_socket_costs_no_result(setup: Setup) -> None:
    script = "echo good > value.txt; tool builder test package=core; cd ../bin; rm tool.sock"
    done = run(setup.order(f"{script}; mkdir tool.sock"))
    assert (done["exit_code"], done["passed"]) == (0, ["builder test core"])


def test_a_directory_that_is_gone_is_how_the_job_ended(setup: Setup) -> None:
    done = run(setup.order(f"rm -r {setup.root}/out/workspace"))
    assert (done["exit_code"], done["commit"], done["passed"]) == (0, None, [])
    assert (setup.root / "out/job.json").exists()


def test_a_change_to_the_new_repository_does_not_hold_the_job(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    def restore(clone: Path, base: str, workspace: Path) -> None:
        restore_git(clone, base, workspace)
        # As a process could that outlived the command.
        (workspace / ".git/config").unlink()
        os.mkfifo(workspace / ".git/config")

    monkeypatch.setattr("syn_recipe.jobs.run.restore_git", restore)
    monkeypatch.setattr("syn_recipe.evals.trees._ADD_LIMIT_S", 20)
    done = run(setup.order("printf 'extra\\n' > .gitignore; echo x > extra"))
    assert (done["left_out"], done["detail"]) == (["extra"], "")


def test_what_the_commit_leaves_out_is_named(setup: Setup) -> None:
    done = run(setup.order("printf 'extra\\n' > .gitignore; echo x > extra"))
    assert done["left_out"] == ["extra"]


def test_a_directory_in_use_is_left_alone(setup: Setup) -> None:
    (setup.root / "out").mkdir()
    with pytest.raises(FileExistsError):
        run(setup.order("true"))


def test_a_base_that_is_no_commit_is_refused(setup: Setup) -> None:
    with pytest.raises(GitError):
        run(replace(setup.order("true"), base="nowhere"))


@pytest.mark.parametrize(
    ("script", "code"),
    [("echo good > value.txt; tool builder test package=core", 0), ("false", 1), ("true", 3)],
)
def test_the_command_line_says_how_it_ended(setup: Setup, script: str, code: int) -> None:
    order = setup.order(script)
    ran = subprocess.run(
        [
            *(sys.executable, "-m", "syn_recipe.jobs", "run", setup.recipe),
            *("--registry", setup.registry, "--repo", "octo/repo", "--clone", setup.clone),
            *("--base", "HEAD", "--out", order.out, "--", *order.command),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran.returncode == code, ran.stderr


def test_register_prints_a_registry_that_works(setup: Setup) -> None:
    command = (sys.executable, "-m", "syn_recipe.jobs", "register", setup.installed)
    ran = subprocess.run([*command, "--program", "git"], capture_output=True, text=True, check=True)
    setup.registry.write_text(ran.stdout)
    grants = settle(load_recipe(setup.recipe), "main", setup.registry)
    assert [*grants] == ["builder"]
    assert grants["builder"].builds
    ran = subprocess.run([*command, "--binds", "none"], capture_output=True, text=True, check=True)
    assert '"binds": "none"' in ran.stdout


def test_the_platform_names_no_tool() -> None:
    """ADR-082, D6: tools come from recipes and registries."""
    sources = Path(__file__).parents[1] / "src/syn_recipe/jobs"
    text = "".join(path.read_text() for path in sources.rglob("*.py")).lower()
    assert not [name for name in ("build-service", "awehelm", "dream", '"bs"') if name in text]
