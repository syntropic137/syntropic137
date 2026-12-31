"""Calling a contracted tool, with the example build service and a fake `bs`."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from syn_recipe.evals.sandbox import Bubblewrap, Host
from syn_recipe.evals.trees import git
from syn_recipe.loader import RecipeError, Tool, load_recipe
from syn_recipe.manifest import ExitClass, Retry
from syn_recipe.tools import InvalidCallError, build_argv, call

pytestmark = pytest.mark.unit

EXAMPLE = Path(__file__).parents[1] / "examples/verified-builder"
SHA = "a" * 40
GOOD = {"repo": "octo/repo", "sha": SHA, "package": "core"}

# Stands in for the real client: same arguments, same files, chosen exit code. The field
# names and the test event lines are from real results of version 0.4.3.
FAKE_BS = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
if sys.argv[1:] == ["remote", "--help"]:
    print("usage: bs remote test|build [--store <dir>] " + os.environ["FAKE_PLACES"], file=sys.stderr)
    print("  --place: which workers may run it, as in --place far", file=sys.stderr)
    sys.exit(2)
with open(os.environ["FAKE_ASKED"], "a") as asked:
    print(*sys.argv[1:], file=asked)
_, remote, operation, _, place, _, store, target, package = sys.argv
print("test two ... FAILED")
code = int(os.environ["FAKE_EXIT"])
repo, _, commit = target.rpartition("@")
if code in (0, 1, 3):
    job = Path(store, "1798007927-remote-1")
    job.mkdir()
    events = [("started", "core::one"), ("ok", "core::one"), ("failed" if code else "ok", "core::two")]
    (job / "tests.jsonl").write_text("".join(
        json.dumps({"type": "test", "event": event, "name": name}) + chr(10) for event, name in events
    ))
    result = {
        "outcome": {0: "PASS", 1: "TEST_FAIL", 3: "INFRA_PRE"}[code],
        "repo": repo,
        "packages": [package],
        "source": {"commit": commit},
        "counts": {
            key: sum(event == how for event, _ in events)
            for how, key in (("ok", "passed"), ("failed", "failed"), ("ignored", "ignored"))
        },
        "job_id": "job-1",
    }
    if operation != "test":
        # The real client counts nothing here, and names the operation but not the package.
        result = {k: v for k, v in result.items() if k not in ("packages", "counts")}
        result |= {"op": operation}
    (job / "result.json").write_text(
        json.dumps(result | json.loads(os.environ.get("FAKE_RESULT", "{}")))[: int(os.environ.get("FAKE_CUT", "9999"))]
    )
sys.exit(code)
"""


@pytest.fixture
def build_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tool:
    fake = tmp_path / "bin/bs"
    fake.parent.mkdir()
    fake.write_text(FAKE_BS)
    fake.chmod(0o755)
    # Nothing else of this machine: if the fake cannot be started, a real client must not be found.
    (tmp_path / "python").mkdir()
    (tmp_path / "python/python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", f"{fake.parent}:{tmp_path / 'python'}:/usr/bin:/bin")
    assert shutil.which("bs", path="/usr/bin:/bin") is None
    monkeypatch.setenv("FAKE_PLACES", "[--place any|near|not-near] [--base <sha>]")
    monkeypatch.setenv("FAKE_ASKED", str(tmp_path / "asked"))
    monkeypatch.setenv("BS_PLACE", "not-near")
    return load_recipe(EXAMPLE).tool("build-service")


@pytest.mark.parametrize(
    ("exit_code", "outcome", "retry"),
    [
        (0, ExitClass.PASS, Retry.NEVER),
        (1, ExitClass.FAIL, Retry.AFTER_CHANGE),
        (2, ExitClass.REFUSED, Retry.AFTER_FIX_OF_REQUEST),
        (3, ExitClass.NO_VERDICT, Retry.INSPECT_FIRST),
        (4, ExitClass.UNKNOWN, Retry.INSPECT_FIRST),
        (77, ExitClass.UNKNOWN, Retry.INSPECT_FIRST),
    ],
)
def test_the_exit_code_says_what_happened(
    build_service: Tool,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
    outcome: ExitClass,
    retry: Retry,
) -> None:
    monkeypatch.setenv("FAKE_EXIT", str(exit_code))
    result = call(build_service, "test", GOOD)
    assert (result.outcome, result.retry, result.exit_code) == (outcome, retry, exit_code)
    assert result.contract == "example.build-service@1.0.0"


@pytest.mark.parametrize("operation", ["test", "test-report", "build", "check", "clippy", "doc"])
def test_every_build_asks_for_the_place_of_the_operator(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    monkeypatch.setenv("FAKE_EXIT", "0")
    result = call(build_service, operation, GOOD)
    assert (result.outcome, result.data["place"]) == (ExitClass.PASS, "not-near")
    (asked,) = (tmp_path / "asked").read_text().splitlines()
    assert asked.split()[2:4] == ["--place", "not-near"]


@pytest.mark.parametrize(
    ("place", "places", "todo"),
    [
        (None, "[--place any|near]", ("--env BS_PLACE", "set BS_PLACE", "bs remote --help")),
        ("", "[--place any|near]", ("--env BS_PLACE", "set BS_PLACE", "bs remote --help")),
        ("far", "[--place any|near]", ("no place", "set BS_PLACE", "bs remote --help")),
        ("any|near", "[--place any|near]", ("no place", "set BS_PLACE")),
        ("--follow", "[--place any|near]", ("no place", "set BS_PLACE")),
        # Only the beginning of a name, or its end.
        ("near", "[--place any|near_pool]", ("no place", "set BS_PLACE")),
        ("near", "[--place any|near-pool]", ("no place", "set BS_PLACE")),
        ("near", "[--place any|not-near]", ("no place", "set BS_PLACE")),
        # An older client.
        ("any", "[--base <sha>]", ("no --place", "update bs", "register the tool again")),
        # Lists that are not understood to their end, so none of their names counts.
        ("any", "[--place any|near.pool]", ("no --place", "update bs")),
        ("any", "[--place any|near,far]", ("no --place", "update bs")),
        ("any", "[--place any|near|...]", ("no --place", "update bs")),
        ("any", "[--place any|<host>]", ("no --place", "update bs")),
        ("any", "[--place any|]", ("no --place", "update bs")),
        ("any", "[--place any|Near]", ("no --place", "update bs")),
        ("any", "[--place any|near] [--place any|far]", ("no --place", "update bs")),
        ("any", "[--placement any|near]", ("no --place", "update bs")),
        ("any", "[--cache--place any|near]", ("no --place", "update bs")),
        ("any", "[--no-place any|near] [--x_--place any|near]", ("no --place", "update bs")),
    ],
)
def test_without_a_place_that_bs_knows_nothing_is_built(
    build_service: Tool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    place: str | None,
    places: str,
    todo: tuple[str, ...],
) -> None:
    monkeypatch.setenv("FAKE_EXIT", "0")
    monkeypatch.setenv("FAKE_PLACES", places)
    if place is None:
        monkeypatch.delenv("BS_PLACE")
    else:
        monkeypatch.setenv("BS_PLACE", place)
    result = call(build_service, "test", GOOD)
    assert (result.outcome, result.exit_code) == (ExitClass.REFUSED, 2)
    assert [part for part in todo if part not in str(result.data["reason"])] == []
    # The operator sees the possible places. They can name machines, so the agent does not.
    assert "refused: " in capfd.readouterr().err
    assert "near" not in str(result.data)
    assert not (tmp_path / "asked").exists()


@pytest.mark.parametrize(
    ("bs", "todo"),
    [
        ("#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n", "did not end in 1 s"),
        ("#!/bin/sh\necho '[--place any|not-near]'\nexit 1\n", "failed with exit code 1"),
        ("#!/no/such/interpreter\n", ""),
        ("", "cannot be started"),
    ],
    ids=["slow", "fails", "no interpreter", "not a program"],
)
def test_a_help_that_cannot_be_read_is_a_refusal(
    build_service: Tool, tmp_path: Path, bs: str, todo: str
) -> None:
    folder = tmp_path / "patient/tools"
    shutil.copytree(EXAMPLE / "tools/build-service", folder / "build-service")
    script = folder / "build-service/build_service.py"
    limit = "HELP_LIMIT_S = 60\n"
    assert limit in script.read_text()
    script.write_text(script.read_text().replace(limit, "HELP_LIMIT_S = 1\n"))
    (tmp_path / "patient/recipe.yaml").write_text("name: patient\n")
    (tmp_path / "bin/bs").write_text(bs)
    result = call(load_recipe(tmp_path / "patient").tool("build-service"), "test", GOOD)
    assert (result.outcome, result.exit_code) == (ExitClass.REFUSED, 2)
    reason = str(result.data["reason"])
    assert todo in reason
    assert "install or repair bs" in reason
    assert "near" not in reason


def test_an_eval_builds_only_if_its_operator_names_the_place(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_EXIT", "0")
    names = ("FAKE_PLACES", "FAKE_ASKED", "FAKE_EXIT")
    # Set for the runner, and not named for its builds.
    without = Host(Bubblewrap(), build_env=names).tool_env()
    assert call(build_service, "test", GOOD, env=without).outcome is ExitClass.REFUSED
    assert not (tmp_path / "asked").exists()
    named = Host(Bubblewrap(), build_env=(*names, "BS_PLACE")).tool_env()
    result = call(build_service, "test", GOOD, env=named)
    assert (result.outcome, result.data["place"]) == (ExitClass.PASS, "not-near")


@pytest.mark.parametrize(
    ("place", "code", "outcome"),
    [("not-near", 0, "pass"), ("any", 1, "fail"), ("any", 3, "no-verdict"), (None, 0, "refused")],
)
def test_a_registered_tool_builds_and_records_where_its_operator_says(
    build_service: Tool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    place: str | None,
    code: int,
    outcome: str,
) -> None:
    """From the operator's registration to the arguments of `bs`, and back into the record."""
    # The job's commit is only here, so `bs` answers with its tree.
    tree = "__import__('subprocess').check_output(['git', 'rev-parse', 'HEAD^{tree}'], text=True)"
    source = '"source": {"commit": commit}'
    assert source in FAKE_BS
    fake = FAKE_BS.replace(source, f'"source": {{"commit": commit, "tree": {tree}.strip()}}')
    (tmp_path / "bin/bs").write_text(fake)
    monkeypatch.setenv("FAKE_EXIT", str(code))
    monkeypatch.delenv("BS_PLACE")
    if place:
        monkeypatch.setenv("BS_PLACE", place)
    installed, recipe = tmp_path / "operator/build-service", tmp_path / "recipe"
    shutil.copytree(build_service.directory, installed)
    shutil.copytree(EXAMPLE, recipe)
    (recipe / "agents/main.yaml").write_text("name: main\ntools: [build-service]\n")
    clone = tmp_path / "clone"
    clone.mkdir()
    git("init", "-q", cwd=clone)
    git("commit", "-q", "--allow-empty", "-m", "base", cwd=clone)

    def jobs(*args: str | Path) -> str:
        command = [sys.executable, "-m", "syn_recipe.jobs", *args]
        return subprocess.run(command, capture_output=True, text=True, check=False).stdout

    names = ("BS_PLACE", "FAKE_PLACES", "FAKE_ASKED", "FAKE_EXIT")
    env = [part for name in names for part in ("--env", name)]
    registry = tmp_path / "registry.yaml"
    registry.write_text(jobs("register", installed, "--program", "bs", *env))
    # The agent's own variable is not the operator's.
    agent = f"BS_PLACE=near tool build-service test package=core > {tmp_path}/said"
    order = ("--registry", registry, "--repo", "octo/repo", "--clone", clone, "--base", "HEAD")
    jobs("run", recipe, *order, "--out", tmp_path / "out", "--", "/bin/sh", "-c", agent)

    (line,) = (tmp_path / "out/calls.jsonl").read_text().splitlines()
    record, said = json.loads(line), json.loads((tmp_path / "said").read_text())
    assert (record["outcome"], record["place"]) == (outcome, place)
    assert "place" not in said["data"]
    if place is None:
        assert "register this tool with --env BS_PLACE" in said["data"]["reason"]
        assert not (tmp_path / "asked").exists()
        return
    (asked,) = (tmp_path / "asked").read_text().splitlines()
    words = asked.split()
    assert (words.count("--place"), words[words.index("--place") + 1]) == (1, place)
    assert "near" not in words


@pytest.mark.parametrize("end", ["] [--base <sha>]", " [--base <sha>]", "\n  --base <sha>", ""])
def test_the_list_of_places_is_read_to_its_end(
    build_service: Tool, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    monkeypatch.setenv("FAKE_EXIT", "0")
    monkeypatch.setenv("FAKE_PLACES", f"--place any|near_pool{end}")
    monkeypatch.setenv("BS_PLACE", "near_pool")
    result = call(build_service, "test", GOOD)
    assert (result.outcome, result.data["place"]) == (ExitClass.PASS, "near_pool")


@pytest.mark.parametrize(
    "places",
    [
        "[--place any|near|far] [--place far|near|any]",
        "[--cache--place any|cold] [--place any|near]",
    ],
)
def test_the_list_of_places_is_found_among_others(
    build_service: Tool, monkeypatch: pytest.MonkeyPatch, places: str
) -> None:
    monkeypatch.setenv("FAKE_EXIT", "0")
    monkeypatch.setenv("FAKE_PLACES", places)
    monkeypatch.setenv("BS_PLACE", "near")
    result = call(build_service, "test", GOOD)
    assert (result.outcome, result.data["place"]) == (ExitClass.PASS, "near")


def test_a_failure_carries_what_the_agent_needs_to_fix_it(
    build_service: Tool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_EXIT", "1")
    data = call(build_service, "test", GOOD).data
    assert data["commit"] == SHA
    assert data["counts"] == {"passed": 1, "failed": 1, "ignored": 0}
    assert data["log_tail"] == "test two ... FAILED\n"
    assert "tests" not in data


def test_a_report_names_every_test(build_service: Tool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_EXIT", "1")
    data = call(build_service, "test-report", GOOD).data
    assert data["tests"] == {"core::one": "ok", "core::two": "failed"}


@pytest.mark.parametrize("exit_code", ["0", "1"])
@pytest.mark.parametrize(
    "result",
    [
        '{"source": {"commit": "' + "b" * 40 + '"}}',
        '{"packages": ["other"]}',
        '{"repo": "someone/else"}',
        '{"outcome": "INFRA"}',
        '{"source": null}',
        '{"outcome": []}',
    ],
)
def test_a_result_about_something_else_is_no_verdict(
    build_service: Tool, monkeypatch: pytest.MonkeyPatch, exit_code: str, result: str
) -> None:
    monkeypatch.setenv("FAKE_EXIT", exit_code)
    monkeypatch.setenv("FAKE_RESULT", result)
    assert call(build_service, "test", GOOD).outcome is ExitClass.NO_VERDICT


def test_a_build_result_does_not_answer_for_the_tests(
    build_service: Tool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_EXIT", "0")
    for counts in ("null", "{}", '{"passed": 0, "failed": 0}', '{"passed": 1, "failed": 1}'):
        monkeypatch.setenv("FAKE_RESULT", f'{{"counts": {counts}}}')
        assert call(build_service, "test", GOOD).outcome is ExitClass.NO_VERDICT
        assert call(build_service, "build", GOOD).outcome is ExitClass.PASS
    for code in "01":
        monkeypatch.setenv("FAKE_EXIT", code)
        monkeypatch.setenv("FAKE_RESULT", '{"op": "build"}')
        assert call(build_service, "test", GOOD).outcome is ExitClass.NO_VERDICT


def test_a_report_that_proves_nothing_still_says_what_it_cost(
    build_service: Tool, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = '"counts": {"passed": 1, "failed": 0, "ignored": 0}'
    monkeypatch.setenv("FAKE_EXIT", "0")
    monkeypatch.setenv("FAKE_RESULT", f'{{{counts}, "build_secs": 1.5, "crates_compiled": 7}}')
    result = call(build_service, "test-report", GOOD)
    assert result.outcome is ExitClass.NO_VERDICT
    spent = {key: result.data[key] for key in ("job_id", "build_secs", "crates_compiled")}
    assert spent == {"job_id": "job-1", "build_secs": 1.5, "crates_compiled": 7}


def test_a_report_that_is_too_long_still_says_what_it_cost(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    long = FAKE_BS.replace('"core::one"', '"core::" + "o" * 4_300_000')
    (tmp_path / "bin/bs").write_text(long)
    monkeypatch.setenv("FAKE_EXIT", "0")
    monkeypatch.setenv("FAKE_RESULT", '{"build_secs": 1.5}')
    result = call(build_service, "test-report", GOOD)
    assert (result.outcome, "bytes" in result.data["reason"]) == (ExitClass.NO_VERDICT, True)
    assert (result.data["job_id"], result.data["build_secs"]) == ("job-1", 1.5)


def test_a_long_reason_does_not_hide_that_a_job_may_still_run(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FAKE_BS.replace("in (0, 1, 3)", "in (0, 1, 3, 4)").replace("3: ", '4: "INFRA", 3: ')
    (tmp_path / "bin/bs").write_text(
        fake.replace('"job_id"', '"reason": "x" * 4_300_000, "job_id"')
    )
    monkeypatch.setenv("FAKE_EXIT", "4")
    monkeypatch.setenv("FAKE_CUT", "9999999")
    result = call(build_service, "test", GOOD)
    assert (result.outcome, result.data["job_id"]) == (ExitClass.UNKNOWN, "job-1")


def test_a_damaged_result_does_not_hide_that_a_job_may_still_run(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FAKE_BS.replace("in (0, 1, 3)", "in (0, 1, 3, 4)").replace("3: ", '4: "INFRA", 3: ')
    (tmp_path / "bin/bs").write_text(fake)
    monkeypatch.setenv("FAKE_CUT", "20")
    monkeypatch.setenv("FAKE_EXIT", "4")
    assert call(build_service, "test", GOOD).outcome is ExitClass.UNKNOWN
    monkeypatch.setenv("FAKE_EXIT", "0")
    assert call(build_service, "test", GOOD).outcome is ExitClass.NO_VERDICT


def test_a_test_report_does_not_answer_for_anything_else(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "bin/bs"
    fake.write_text(FAKE_BS.replace('operation != "test"', "False"))
    monkeypatch.setenv("FAKE_EXIT", "0")
    assert call(build_service, "test", GOOD).outcome is ExitClass.PASS
    for operation in ("build", "check", "clippy", "doc"):
        assert call(build_service, operation, GOOD).outcome is ExitClass.NO_VERDICT
    monkeypatch.setenv("FAKE_RESULT", '{"operation": "build"}')
    assert call(build_service, "test", GOOD).outcome is ExitClass.NO_VERDICT


@pytest.mark.parametrize("operation", ["build", "check", "clippy", "doc"])
def test_an_operation_without_tests_gets_its_verdict(
    build_service: Tool, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    monkeypatch.setenv("FAKE_EXIT", "0")
    result = call(build_service, operation, GOOD)
    assert (result.outcome, result.data["packages"]) == (ExitClass.PASS, ["core"])
    monkeypatch.setenv("FAKE_EXIT", "1")
    monkeypatch.setenv("FAKE_RESULT", '{"outcome": "BUILD_FAIL"}')
    assert call(build_service, operation, GOOD).outcome is ExitClass.FAIL
    # About another operation, another package, or without a word on either.
    others = ('{"op": "test"}', '{"packages": ["other"]}', '{"op": null}', '{"operation": "test"}')
    for other in others:
        monkeypatch.setenv("FAKE_EXIT", "0")
        monkeypatch.setenv("FAKE_RESULT", other)
        assert call(build_service, operation, GOOD).outcome is ExitClass.NO_VERDICT


def test_only_the_report_needs_the_list_of_tests(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "bin/bs"
    fake.write_text(FAKE_BS.replace("sys.exit(code)", '(job / "tests.jsonl").write_text("{")'))
    monkeypatch.setenv("FAKE_EXIT", "0")
    assert call(build_service, "test", GOOD).outcome is ExitClass.PASS
    assert call(build_service, "test-report", GOOD).outcome is ExitClass.NO_VERDICT


def test_a_line_break_in_the_name_of_a_test_is_part_of_the_name(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = FAKE_BS.replace('"core::two")]', '"core::two\\u2028")]').replace(
        '"name": name}', '"name": name}, ensure_ascii=False'
    )
    (tmp_path / "bin/bs").write_text(raw)
    monkeypatch.setenv("FAKE_EXIT", "0")
    result = call(build_service, "test-report", GOOD)
    assert result.outcome is ExitClass.PASS
    assert result.data["tests"] == {"core::one": "ok", "core::two\u2028": "ok"}


@pytest.mark.parametrize(
    ("counts", "outcome"),
    [
        ('{"passed": 1, "failed": 1, "ignored": 0}', ExitClass.FAIL),
        ('{"passed": 1, "failed": 0, "ignored": 0}', ExitClass.NO_VERDICT),
        ("null", ExitClass.NO_VERDICT),
        ("[]", ExitClass.NO_VERDICT),
    ],
)
def test_a_crash_lists_every_counted_test_too(
    build_service: Tool, monkeypatch: pytest.MonkeyPatch, counts: str, outcome: ExitClass
) -> None:
    monkeypatch.setenv("FAKE_EXIT", "1")
    monkeypatch.setenv("FAKE_RESULT", f'{{"outcome": "CRASH", "counts": {counts}}}')
    assert call(build_service, "test-report", GOOD).outcome is outcome


@pytest.mark.parametrize(
    ("code", "outcome", "missing", "expected"),
    [
        (0, "PASS", "core::lost", ExitClass.NO_VERDICT),
        (1, "TEST_FAIL", "core::lost", ExitClass.NO_VERDICT),
        (1, "BUILD_FAIL", "core::lost", ExitClass.NO_VERDICT),
        (1, "VOID", "core::lost", ExitClass.NO_VERDICT),
        # The test that was running when it crashed.
        (1, "CRASH", "core::lost", ExitClass.FAIL),
        (1, "CRASH", 'core::lost"), ("started", "core::lost', ExitClass.FAIL),
        # Started twice and ended twice: two tests with one name.
        (0, "PASS", "core::one", ExitClass.PASS),
    ],
)
def test_every_test_that_started_has_to_end(
    build_service: Tool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    outcome: str,
    missing: str,
    expected: ExitClass,
) -> None:
    events = f'("started", "{missing}"), ("ok", "core::one"), ("ok", "core::one"), '
    (tmp_path / "bin/bs").write_text(FAKE_BS.replace('("ok", "core::one"), ', events))
    monkeypatch.setenv("FAKE_EXIT", str(code))
    monkeypatch.setenv("FAKE_RESULT", f'{{"outcome": "{outcome}"}}')
    result = call(build_service, "test-report", GOOD)
    assert result.outcome is expected
    if expected is not ExitClass.NO_VERDICT:
        lost = ["core::lost"] * missing.count("lost")
        assert result.data["unfinished_tests"] == lost
        assert result.data["tests"]["core::one"] == "ok"


@pytest.mark.parametrize(
    "events",
    [
        # An ending too many, and then a start without one.
        '("ok", "core::one"), ("ok", "core::one"), ("started", "core::one"), ',
        '("ok", "core::one"), ("timeout", "core::slow"), ',
    ],
)
def test_a_list_that_does_not_add_up_is_no_verdict(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: str
) -> None:
    (tmp_path / "bin/bs").write_text(FAKE_BS.replace('("ok", "core::one"), ', events))
    monkeypatch.setenv("FAKE_EXIT", "0")
    assert call(build_service, "test", GOOD).outcome is ExitClass.PASS
    assert call(build_service, "test-report", GOOD).outcome is ExitClass.NO_VERDICT


def test_a_test_without_a_proper_name_is_no_verdict(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    odd = FAKE_BS.replace('"core::two")]', "2)]")
    (tmp_path / "bin/bs").write_text(odd)
    monkeypatch.setenv("FAKE_EXIT", "0")
    assert call(build_service, "test", GOOD).outcome is ExitClass.PASS
    assert call(build_service, "test-report", GOOD).outcome is ExitClass.NO_VERDICT


@pytest.mark.parametrize(("code", "outcome"), [(3, ExitClass.NO_VERDICT), (4, ExitClass.UNKNOWN)])
def test_an_odd_list_does_not_change_how_a_lost_build_ended(
    build_service: Tool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    outcome: ExitClass,
) -> None:
    odd = FAKE_BS.replace("in (0, 1, 3)", "in (0, 1, 3, 4)").replace("3: ", '4: "INFRA", 3: ')
    (tmp_path / "bin/bs").write_text(odd.replace('("ok", "core::one")', '("interrupted", "x")'))
    monkeypatch.setenv("FAKE_EXIT", str(code))
    result = call(build_service, "test-report", GOOD)
    assert (result.outcome, result.exit_code) == (outcome, code)
    assert result.data["job_id"] == "job-1"


def test_a_build_that_fails_before_the_tests_needs_no_list(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = '(job / "tests.jsonl")'
    (tmp_path / "bin/bs").write_text(FAKE_BS.replace(written, 'Path("/dev/null")'))
    monkeypatch.setenv("FAKE_EXIT", "1")
    monkeypatch.setenv("FAKE_RESULT", '{"outcome": "BUILD_FAIL", "counts": null}')
    result = call(build_service, "test-report", GOOD)
    assert (result.outcome, result.data["tests"]) == (ExitClass.FAIL, {})


@pytest.mark.parametrize("operation", ["test", "test-report"])
@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ('{"outcome": "BUILD_FAIL"}', ExitClass.FAIL),
        ('{"outcome": "BUILD_FAIL", "packages": ["other"]}', ExitClass.NO_VERDICT),
        ('{"outcome": "BUILD_FAIL", "packages": null}', ExitClass.NO_VERDICT),
        ('{"outcome": "BUILD_FAIL", "repo": "someone/else"}', ExitClass.NO_VERDICT),
        ('{"outcome": "TEST_FAIL", "counts": {"passed": 0, "failed": 1}}', ExitClass.NO_VERDICT),
    ],
)
def test_tests_that_do_not_compile_are_a_failure(
    build_service: Tool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    said: str,
    expected: ExitClass,
) -> None:
    """The real client then writes an empty list, and names neither the package nor any counts."""
    write = '    (job / "result.json").write_text('
    fake = FAKE_BS.replace('if operation != "test":', "if True:")
    fake = fake.replace('        result |= {"op": operation}\n', "")
    fake = fake.replace(write, f'    (job / "tests.jsonl").write_text("")\n{write}')
    (tmp_path / "bin/bs").write_text(fake)
    monkeypatch.setenv("FAKE_EXIT", "1")
    monkeypatch.setenv("FAKE_RESULT", said)
    result = call(build_service, operation, GOOD)
    assert result.outcome is expected
    if expected is ExitClass.FAIL:
        assert (result.data["packages"], result.data["counts"]) == (["core"], None)


@pytest.mark.parametrize("ending", ["ok", "failed"])
def test_a_slow_test_is_listed_the_way_it_ended(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    slow = f'("timeout", "core::one"), ("{ending}", "core::one"), '
    (tmp_path / "bin/bs").write_text(FAKE_BS.replace('("ok", "core::one"), ', slow))
    monkeypatch.setenv("FAKE_EXIT", "0" if ending == "ok" else "1")
    result = call(build_service, "test-report", GOOD)
    assert result.outcome is (ExitClass.PASS if ending == "ok" else ExitClass.FAIL)
    assert result.data["tests"]["core::one"] == ending


@pytest.mark.parametrize(
    "counts",
    [
        '{"passed": 3, "failed": 0, "ignored": 0}',
        '{"passed": 1, "failed": 0, "ignored": 0}',
        '{"passed": 2, "failed": 0, "ignored": 1}',
        '{"passed": 2, "failed": 0, "ignored": false}',
    ],
)
def test_a_list_without_every_counted_test_is_no_verdict(
    build_service: Tool, monkeypatch: pytest.MonkeyPatch, counts: str
) -> None:
    monkeypatch.setenv("FAKE_EXIT", "0")
    monkeypatch.setenv("FAKE_RESULT", f'{{"counts": {counts}}}')
    assert call(build_service, "test", GOOD).outcome is ExitClass.PASS
    assert call(build_service, "test-report", GOOD).outcome is ExitClass.NO_VERDICT


@pytest.mark.parametrize("damage", ["'   ' + chr(10)", "chr(10)", "'{' + chr(10)"])
@pytest.mark.parametrize("is_alone", [True, False])
def test_a_damaged_list_of_tests_is_no_verdict(
    build_service: Tool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
    is_alone: bool,
) -> None:
    written = '(job / "tests.jsonl").write_text('
    raw = FAKE_BS.replace(written, f"{written}{damage}{' or ' if is_alone else ' + '}")
    assert raw != FAKE_BS
    (tmp_path / "bin/bs").write_text(raw)
    monkeypatch.setenv("FAKE_EXIT", "0")
    if is_alone:
        # An empty list would do here, so only the damage can be the reason.
        monkeypatch.setenv("FAKE_EXIT", "1")
        monkeypatch.setenv("FAKE_RESULT", '{"outcome": "BUILD_FAIL", "counts": null}')
    assert call(build_service, "test-report", GOOD).outcome is ExitClass.NO_VERDICT


@pytest.mark.parametrize("order", [("failed", "ok"), ("ignored", "failed"), ("ok", "failed")])
def test_nothing_hides_a_failure_of_the_same_name(
    build_service: Tool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: tuple[str, str],
) -> None:
    fake = tmp_path / "bin/bs"
    both = "".join(f'("{ended}", "core::one"), ' for ended in order)
    fake.write_text(FAKE_BS.replace('("ok", "core::one"), ', both))
    monkeypatch.setenv("FAKE_EXIT", "1")
    tests = call(build_service, "test-report", GOOD).data["tests"]
    assert tests == {"core::one": "failed", "core::two": "failed"}


def test_failed_tests_do_not_answer_for_the_build(
    build_service: Tool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_EXIT", "1")
    assert call(build_service, "build", GOOD).outcome is ExitClass.NO_VERDICT
    monkeypatch.setenv("FAKE_RESULT", '{"outcome": "BUILD_FAIL", "counts": null}')
    assert call(build_service, "build", GOOD).outcome is ExitClass.FAIL
    assert call(build_service, "test", GOOD).outcome is ExitClass.FAIL


def test_a_checkout_git_cannot_vouch_for_is_not_sent(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "bin/git"
    fake.write_text(f'#!/bin/sh\n[ "$1" = status ] && exit 128\necho {SHA}\n')
    fake.chmod(0o755)
    monkeypatch.setenv("FAKE_EXIT", "0")
    # Matches only if the client was asked for the commit itself, not for HEAD.
    result = call(build_service, "test", GOOD)
    assert result.outcome is ExitClass.PASS, result


def test_a_commit_that_only_exists_here_is_matched_by_its_tree(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(*args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        command = ["git", *identity, *args]
        return subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()

    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "local")
    inputs = GOOD | {"sha": git("rev-parse", "HEAD")}
    monkeypatch.setenv("FAKE_EXIT", "0")
    monkeypatch.setenv("FAKE_RESULT", '{"source": {"commit": "wrapped", "tree": "other"}}')
    assert call(build_service, "test", inputs).outcome is ExitClass.NO_VERDICT
    tree = git("rev-parse", "HEAD^{tree}")
    source = '{"source": {"commit": "wrapped", "tree": "' + tree + '"}}'
    monkeypatch.setenv("FAKE_RESULT", source)
    assert call(build_service, "test", inputs).outcome is ExitClass.PASS


def test_a_truncated_result_is_no_verdict(
    build_service: Tool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_EXIT", "1")
    monkeypatch.setenv("FAKE_CUT", "20")
    assert call(build_service, "test", GOOD).outcome is ExitClass.NO_VERDICT


def test_a_missing_client_is_not_a_failed_test(
    build_service: Tool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "only-python").mkdir()
    (tmp_path / "only-python/python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(tmp_path / "only-python"))
    result = call(build_service, "test", GOOD)
    # Nothing was sent, so it may be asked again once that is repaired.
    assert result.outcome is ExitClass.REFUSED
    assert "no bs on PATH can be started: install or repair bs" in str(result.data["reason"])


@pytest.mark.parametrize(
    "inputs",
    [
        GOOD | {"sha": "main"},
        GOOD | {"sha": SHA + "\n"},
        GOOD | {"repo": "--config=evil/x"},
        GOOD | {"package": "core; rm -rf ."},
        GOOD | {"extra": "x"},
        # What `bs` could take for an option, or for more than one argument.
        GOOD | {"repo": "-x/repo"},
        GOOD | {"repo": "octo/--place=near"},
        GOOD | {"repo": "octo/re po"},
        GOOD | {"repo": "octo/re=po"},
        GOOD | {"sha": "-" + SHA[1:]},
        GOOD | {"sha": "--place=near"},
        GOOD | {"sha": SHA[:20] + " " + SHA[21:]},
        GOOD | {"sha": SHA[:20] + "=" + SHA[21:]},
        GOOD | {"package": "-p"},
        GOOD | {"package": "--place"},
        GOOD | {"package": "--place=near"},
        GOOD | {"package": "core --place near"},
        GOOD | {"package": "core=near"},
        {"repo": "octo/repo", "sha": SHA},
    ],
)
def test_a_call_outside_the_contract_runs_nothing(
    build_service: Tool, tmp_path: Path, inputs: dict[str, str]
) -> None:
    # FAKE_EXIT is unset, so running the fake would give an unknown result, not this error.
    for operation in ("test", "test-report", "build", "check", "clippy", "doc"):
        with pytest.raises(InvalidCallError):
            call(build_service, operation, inputs)
    assert not (tmp_path / "asked").exists()


def test_an_unknown_operation_names_the_known_ones(build_service: Tool) -> None:
    with pytest.raises(InvalidCallError, match="test, test-report, build, check, clippy, doc"):
        call(build_service, "deploy", GOOD)


def _tool(tmp_path: Path, body: str, contract: str) -> Tool:
    directory = tmp_path / "recipe/tools/t"
    directory.mkdir(parents=True)
    (tmp_path / "recipe/recipe.yaml").write_text("name: t\n")
    (directory / "run.py").write_text(f"#!{sys.executable}\n{body}\n")
    (directory / "run.py").chmod(0o755)
    (directory / "tool.yaml").write_text(
        "name: t\ncommand: ./run.py\nprotocol: subprocess\ncontract:\n" + contract
    )
    return load_recipe(tmp_path / "recipe").tool("t")


CONTRACT = """
  id: example.t
  version: 1.0.0
  implementation: { version: 1.0.0 }
  timeout_s: 1
  operations:
    - name: go
      argv: ["{a}", "{b}"]
      effects: read-only
      input:
        type: object
        additionalProperties: false
        required: [a, b]
        properties:
          a: { type: string, pattern: ".*" }
          b: { type: string, enum: [x, y] }
  exit_codes:
    - { code: 0, class: pass, retry: never }
    - { code: 1, class: fail, retry: after-change }
"""


def test_a_tool_that_hangs_can_still_name_its_job_but_gives_no_verdict(tmp_path: Path) -> None:
    said = '{"job_id": "j1", "outcome": "PASS"}'
    body = f"import time\nprint({said!r}, flush=True)\ntime.sleep(600)"
    # Enough for a busy machine to start Python.
    tool = _tool(tmp_path, body, CONTRACT.replace("timeout_s: 1", "timeout_s: 10"))
    result = call(tool, "go", {"a": "a", "b": "x"})
    assert (result.outcome, result.data.get("job_id")) == (ExitClass.UNKNOWN, "j1")


def test_a_value_that_looks_like_a_field_stays_a_value(tmp_path: Path) -> None:
    tool = _tool(tmp_path, "", CONTRACT)
    assert build_argv(tool, "go", {"a": "{b}", "b": "x"})[1:] == ("{b}", "x")


@pytest.mark.parametrize("value", ["", "-rf", "a\nb", "a\0b"])
def test_no_pattern_can_let_a_flag_or_control_character_in(tmp_path: Path, value: str) -> None:
    with pytest.raises(InvalidCallError):
        build_argv(_tool(tmp_path, "", CONTRACT), "go", {"a": value, "b": "x"})


@pytest.mark.parametrize(
    ("body", "why"),
    [
        pytest.param("print('all good')", "not one valid JSON", id="pass without proof"),
        pytest.param("print('{\"a\": NaN}')", "not one valid JSON", id="NaN"),
        pytest.param('print(\'{"a": 1, "a": 2}\')', "not one valid JSON", id="two answers"),
        pytest.param("raise ValueError", "not one valid JSON", id="crash with exit 1"),
        pytest.param("import time; time.sleep(60)", "no answer within 1 s", id="hang"),
    ],
)
def test_silence_is_unknown_never_a_pass(tmp_path: Path, body: str, why: str) -> None:
    result = call(_tool(tmp_path, body, CONTRACT), "go", {"a": "1", "b": "x"})
    assert (result.outcome, result.retry) == (ExitClass.UNKNOWN, Retry.INSPECT_FIRST)
    assert why in result.detail


@pytest.mark.parametrize(
    ("old", "new", "why"),
    [
        ("required: [a, b]", "required: [a]", "same set"),
        ('argv: ["{a}", "{b}"]', 'argv: ["{a}"]', "same set"),
        ('argv: ["{a}", "{b}"]', 'argv: ["--{a}", "{b}"]', "choose the option"),
        ('argv: ["{a}", "{b}"]', 'argv: ["--x{a}={b}"]', "choose the option"),
        ('argv: ["{a}", "{b}"]', 'argv: ["-{a}", "{b}"]', "choose the option"),
        ('pattern: ".*"', "description: anything", "pattern or enum"),
        ("enum: [x, y]", "enum: [x, --force]", "may not start"),
        (
            "retry: never }",
            "retry: never }\n    - { code: 0, class: fail, retry: never }",
            "exit code",
        ),
        ("version: 1.0.0\n  impl", "version: latest\n  impl", "pattern"),
    ],
)
def test_a_loose_contract_is_refused(tmp_path: Path, old: str, new: str, why: str) -> None:
    assert old in CONTRACT
    with pytest.raises(RecipeError, match=why):
        _tool(tmp_path, "", CONTRACT.replace(old, new))


def test_the_command_line(build_service: Tool, monkeypatch: pytest.MonkeyPatch) -> None:
    program = shutil.which("syn-recipe", path=str(Path(sys.executable).parent))
    if program is None:
        pytest.skip("the workspace is not installed")
    monkeypatch.setenv("FAKE_EXIT", "1")
    inputs = [f"{k}={v}" for k, v in GOOD.items()]
    done = subprocess.run(
        [program, "call", str(EXAMPLE), "build-service", "test", *inputs],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1
    assert '"outcome": "fail"' in done.stdout
