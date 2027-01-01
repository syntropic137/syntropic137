"""The longest line that the broker writes, and the reader of the record that has to take it."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from typing import TYPE_CHECKING, cast

import pytest
from test_build_proof import bad_fields, checker, tested
from test_build_proof import call as build
from test_build_proof import service as builds
from test_http_contract import described, one
from test_http_tools import HttpSetup, answer, desk_of
from test_http_tools import service as api
from test_job_tools import Setup, tool_yaml

from syn_recipe.evals import broker as evals_broker
from syn_recipe.evals.sockets import LONGEST_REQUEST
from syn_recipe.http_inputs import LONGEST_TEXT
from syn_recipe.jobs import broker as jobs_broker
from syn_recipe.jobs import proof, record_line
from syn_recipe.jobs.files import Kept, Limits, Returned
from syn_recipe.jobs.record_line import (
    LONGEST_DETAIL,
    MOST_LINE_BYTES,
    MOST_TOLD_BYTES,
    OTHER_BYTES,
    encoded,
    shortened,
)
from syn_recipe.jobs.registry import NotSettledError
from syn_recipe.jobs.run import run
from syn_recipe.loader import load_recipe
from syn_recipe.manifest import LONGEST_CONTRACT_NAME

if TYPE_CHECKING:
    from pathlib import Path

    from test_build_proof import Checker
    from test_build_proof import Service as Builds
    from test_http_tools import Service as Api

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

pytestmark = pytest.mark.unit

__all__ = ["api", "builds", "checker"]  # the fixtures

# Twelve bytes in JSON, and four as they are.
WIDE = "\N{WOMAN}"
TEXTS = [f"t{n}" for n in range(8)]
NAMED = ("--tool", "example.build-service")


def _wide(texts: list[str], *, last: int = LONGEST_TEXT) -> JsonObject:
    """An operation with free texts and one input of any length, and a long word about a status."""
    names = [*texts, "other"]
    manifest = one("POST", "/v1", "mutating", *names, json={name: f"{{{name}}}" for name in names})
    contract = manifest["contract"]
    assert isinstance(contract, dict)
    operations = contract["operations"]
    assert isinstance(operations, list)
    assert isinstance(operations[0], dict)
    asked = operations[0]["input"]
    assert isinstance(asked, dict)
    lengths = dict.fromkeys(texts, LONGEST_TEXT) | {texts[-1]: last}
    takes: JsonObject = {name: {"type": "string", "max_length": n} for name, n in lengths.items()}
    asked["properties"] = takes | {"other": {"type": "string", "pattern": f"{WIDE}+"}}
    said: JsonObject = {"status": 200, "class": "pass", "retry": "never"}
    said["meaning"] = WIDE * (LONGEST_DETAIL + 1)
    return described(operations=operations, statuses=[said])


@pytest.fixture
def http(tmp_path: Path) -> HttpSetup:
    (tmp_path / "http").mkdir()
    return HttpSetup(tmp_path / "http")


def test_the_longest_line_of_the_broker_does_not_hinder_the_proof_of_a_build(
    http: HttpSetup, api: Api, builds: Builds, checker: Checker
) -> None:
    http.describe(_wide(TEXTS))
    http.sign(allows=["mutating"])
    desk = desk_of(http, api)
    inputs: JsonObject = dict.fromkeys(TEXTS, WIDE * LONGEST_TEXT)
    # As JSON, all but the free text has to fit in a request without any.
    bare = len(json.dumps(dict.fromkeys([*TEXTS, "other"], "")))
    most = (LONGEST_REQUEST - bare) // len(json.dumps(WIDE)[1:-1])
    asked: JsonObject = {"tool": "issues", "operation": "do"}
    _, said = desk.answer(asked | {"inputs": inputs | {"other": WIDE * most}})
    assert isinstance(said, dict)
    assert said["outcome"] == "pass"
    line = desk.record.read_bytes().removesuffix(b"\n")
    record = json.loads(line)
    assert record["inputs"] == inputs | {"other": WIDE * most}
    assert (len(record["detail"]), "left_out" in record) == (LONGEST_DETAIL, False)
    assert MOST_LINE_BYTES - OTHER_BYTES < len(line) <= MOST_LINE_BYTES < proof.MOST_RECORD_BYTES
    builds.knows(tested())
    code, out = checker.on(build(), line, options=NAMED)
    assert (code, json.loads(out)["lines_without_a_claim"]) == (0, 1)
    # With one more it is not sent, and the record has none of it. Free text that is not used makes
    # no room for it.
    inputs = dict.fromkeys(TEXTS, "a")
    _, said = desk.answer(asked | {"inputs": inputs | {"other": WIDE * (most + 1)}})
    assert isinstance(said, dict)
    assert (said["outcome"], said["detail"]) == ("refused", "do does not accept that much")
    assert len(api.seen) == 1
    assert len(desk.record.read_bytes().splitlines()[1]) < 1000


@pytest.mark.parametrize(("more", "code"), [(0, 0), (1, 3)])
def test_a_line_over_the_limit_is_not_read(
    builds: Builds, checker: Checker, more: int, code: int
) -> None:
    builds.knows(tested())
    other: JsonObject = {"contract": "example.issues@1.0.0", "tool": "issues", "operation": "do"}
    other |= dict.fromkeys(("commit", "build_job", "build_secs", "crates_compiled"))
    short = len(json.dumps(build(**other, detail="")))
    line = json.dumps(build(**other, detail="x" * (MOST_LINE_BYTES - short + more))).encode()
    assert len(line) == MOST_LINE_BYTES + more
    assert checker.on(build(), line, options=NAMED)[0] == code


def test_an_operation_with_more_text_than_a_record_holds_is_refused_before_the_job(
    http: HttpSetup,
) -> None:
    http.describe(_wide(TEXTS))
    http.sign(allows=["mutating"])
    assert http.settled()
    http.describe(_wide([*TEXTS, "t8"], last=1))
    http.sign(allows=["mutating"])
    with pytest.raises(NotSettledError, match="more free text than a record holds"):
        http.settled()


# --- what a build tool says about its result ------------------------------------

# Prints a good report, but for one field that the test wrote as JSON.
TALKER = """#!{python}
import json, os, sys
from pathlib import Path
_, target, package = sys.argv[1:]
repo, _, sha = target.partition("@")
told = Path(os.environ["CONTROL"], package).read_text()
name = told.partition(":")[0].strip('"')
code = int(Path(os.environ["CONTROL"], "code").read_text())
report = {{"outcome": ["PASS", "BUILD_FAIL"][code == 1], "repo": repo, "commit": sha}}
report |= {{"packages": [package], "job_id": package, "build_secs": 1.5, "crates_compiled": 7}}
report.pop(name, None)
print(json.dumps(report)[:-1] + ", " + told + "}}")
sys.exit(code)
"""
OUTCOMES = ["pass", "fail", "refused", "no-verdict", "unknown"]
# As JSON, for it is the real parser that reads them.
TOO_MUCH = {
    "wide": f'"place": "{WIDE * 850_000}"',
    "long": f'"place": "{"n" * MOST_TOLD_BYTES}"',
    "deep": '"place": ' + "[" * 500 + "]" * 500,
    "endless": '"build_secs": 1e400',
    "digits": '"crates_compiled": ' + "9" * 4000,
    "job": f'"job_id": "{"1" * MOST_TOLD_BYTES}"',
    "later": f'"invented_later": "{"x" * MOST_TOLD_BYTES}"',
}


@pytest.fixture
def talker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    """A build tool that says what the test wants. The broker records one more field than today."""
    (tmp_path / "job/control").mkdir(parents=True)
    monkeypatch.setenv("CONTROL", str(tmp_path / "job/control"))
    monkeypatch.setattr(evals_broker, "_SPENT", (*evals_broker._SPENT, "invented_later"))
    later = {"invented_later": "invented_later"}
    monkeypatch.setattr(jobs_broker, "_TOLD", jobs_broker._TOLD | later)
    setup = Setup(tmp_path / "job")
    exits = [{"code": n, "class": name, "retry": "never"} for n, name in enumerate(OUTCOMES)]
    (setup.installed / "tool.yaml").write_text(tool_yaml("./build.py", exit_codes=exits))
    (setup.installed / "build.py").write_text(TALKER.format(python=sys.executable))
    setup.ask(exit_codes=exits)
    setup.register()
    return setup


@pytest.mark.parametrize("outcome", OUTCOMES)
def test_nothing_that_a_tool_says_hinders_the_record(
    talker: Setup, builds: Builds, checker: Checker, outcome: str
) -> None:
    control = talker.root / "control"
    (control / "code").write_text(str(OUTCOMES.index(outcome)))
    for name, told in (TOO_MUCH | {"good": '"place": "near"'}).items():
        (control / name).write_text(told)
    calls = [f"tool builder test package={name} > {talker.root}/{name}" for name in TOO_MUCH]
    done = run(talker.order(f"{'; '.join(calls)}; true"))
    assert done["passed"] == []
    lines = dict(zip(TOO_MUCH, talker.calls(), strict=True))
    for name, line in lines.items():
        # A verdict that nobody can check is none. What was no verdict stays what it was. Without a
        # plain job id it never was one.
        as_it_was = {"pass": "no-verdict", "fail": "no-verdict"} if name == "job" else {}
        now = {"pass": "unknown", "fail": "unknown"} | as_it_was
        assert line["outcome"] == now.get(outcome, outcome), name
        assert talker.said(name)["outcome"] == line["outcome"]
        assert "PASS" not in json.dumps(talker.said(name)) or outcome not in ("pass", "fail")
        told = ["build_job", "build_secs", "crates_compiled", "invented_later", "place"]
        assert line["left_out"] == told
        assert [line[field] for field in told] == [None] * len(told)
        # What the broker knows by itself is there.
        assert (len(str(line["commit"])), line["inputs"]) == (40, {"package": name})
    assert checker.run(talker.root / "out/calls.jsonl")[0] == 3
    _, out = checker.run(talker.root / "out/calls.jsonl")
    said = json.loads(out)
    assert (len(said["calls"]), bad_fields(out)) == (len(TOO_MUCH), {"left_out": "UNPROVEN"})
    assert checker.text.count("left out something of this call") == len(TOO_MUCH)
    assert builds.asked == []


@pytest.mark.parametrize("outcome", OUTCOMES)
def test_what_fits_is_recorded_as_the_tool_said_it(talker: Setup, outcome: str) -> None:
    control = talker.root / "control"
    (control / "code").write_text(str(OUTCOMES.index(outcome)))
    (control / "good").write_text('"invented_later": "x"')
    run(talker.order(f"tool builder test package=good > {talker.root}/said; true"))
    (line,) = talker.calls()
    assert (line["outcome"], "left_out" in line) == (outcome, False)
    spent = (line["build_job"], line["build_secs"], line["crates_compiled"], line["place"])
    assert (spent, line["invented_later"]) == (("good", 1.5, 7, None), "x")


@pytest.mark.parametrize("outcome", ["pass", "unknown"])
def test_a_build_with_fields_left_out_is_not_hidden_by_another_one(
    builds: Builds, checker: Checker, outcome: str
) -> None:
    builds.knows(tested())
    for value in (["place"], [], None):
        line = build(build_job=None, outcome=outcome, left_out=value)
        code, out = checker.on(build(), line, options=NAMED)
        assert (code, bad_fields(out)) == (3, {"left_out": "UNPROVEN"})


def test_all_that_is_no_input_has_room_at_its_longest() -> None:
    """Each field at its own limit. Nothing has to be left out."""
    limits = Limits()
    file = Kept("a" * 64, "image/jpeg", limits.file_bytes, "f" * 64)
    line: JsonObject = {
        **dict.fromkeys(("schema", "at", "outcome", "seconds", "commit", "status"), "x" * 64),
        "job": "j" * 200,
        "contract": "c" * LONGEST_CONTRACT_NAME,
        "operation": "o" * 63,
        # The name of a directory.
        "tool": WIDE * 255,
        "detail": shortened(WIDE * 9999),
        "returned_files": Returned((file,) * limits.files).as_json(),
        "place": "p" * MOST_TOLD_BYTES,
    }
    assert len(encoded(line, [])) < OTHER_BYTES * 2 / 3


def test_the_last_guard_names_what_it_leaves_out() -> None:
    inputs: JsonObject = {"text": "x" * (MOST_LINE_BYTES - OTHER_BYTES)}
    line: JsonObject = {"schema": "s", "outcome": "pass", "inputs": inputs, "tool": "t"}
    assert json.loads(encoded(line, [])) == line
    more: JsonObject = {"a": "x" * OTHER_BYTES, "b": "y" * OTHER_BYTES}
    raw = encoded(line | more, ["place"])
    assert len(raw) <= MOST_LINE_BYTES
    # It adds to what was left out before, and takes nothing away.
    assert json.loads(raw) == line | {"left_out": ["a", "b", "place"]}
    raw = encoded(line | {"inputs": "x" * MOST_LINE_BYTES}, [])
    assert json.loads(raw)["left_out"] == ["inputs", "tool"]


# --- a line that is too long for another reason ---------------------------------


def test_what_was_left_out_is_not_forgotten(
    talker: Setup, builds: Builds, checker: Checker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The word about that is shorter than the detail it replaces. Then all the rest would fit."""
    exits = [{"code": 0, "class": "pass", "retry": "never", "meaning": "m" * LONGEST_DETAIL}]
    (talker.installed / "tool.yaml").write_text(tool_yaml("./build.py", exit_codes=exits))
    talker.ask(exit_codes=exits)
    talker.register()
    control = talker.root / "control"
    (control / "code").write_text("0")
    (control / "good").write_text('"place": "near"')
    (control / "long").write_text(TOO_MUCH["long"])
    monkeypatch.setattr(record_line, "MOST_LINE_BYTES", 1000)
    call = "tool builder test package"
    root = talker.root
    run(talker.order(f"{call}=good > {root}/good; {call}=long > {root}/long; true"))
    good, long = talker.calls()
    # Only a field of ours had to go, so the build is what it was, and the proof still sees it.
    assert (good["outcome"], good["left_out"], good["place"]) == ("pass", ["detail"], "near")
    assert talker.said("good")["outcome"] == "pass"
    assert (long["outcome"], long["place"]) == ("unknown", None)
    assert "place" in cast("list[str]", long["left_out"])
    builds.knows(tested())
    for line in (root / "out/calls.jsonl").read_bytes().splitlines():
        code, out = checker.on(build(), line)
        assert (code, bad_fields(out)) == (3, {"left_out": "UNPROVEN"})


@pytest.mark.parametrize(("status", "outcome"), [(200, "pass"), (404, "fail")])
def test_a_known_answer_stays_known_if_a_field_had_to_go(
    http: HttpSetup, api: Api, monkeypatch: pytest.MonkeyPatch, status: int, outcome: str
) -> None:
    long = "m" * LONGEST_DETAIL
    statuses: list[JsonValue] = [
        {"status": 200, "class": "pass", "retry": "never", "meaning": long},
        {"status": 404, "class": "fail", "retry": "never", "meaning": long},
    ]
    http.describe(described(statuses=statuses))
    http.sign(allows=["mutating"])
    api.say = lambda to: answer(to, status, b'{"id": 7}')
    monkeypatch.setattr(record_line, "MOST_LINE_BYTES", 1000)
    desk = desk_of(http, api)
    inputs: JsonObject = {"id": "7", "text": "a"}
    _, said = desk.answer({"tool": "issues", "operation": "comment", "inputs": inputs})
    assert isinstance(said, dict)
    assert (said["outcome"], said["retry"], said["status"]) == (outcome, "never", status)
    assert (said["detail"], said["data"]) == (long, {"body": {"id": 7}})
    record = json.loads(desk.record.read_text())
    assert (record["outcome"], record["status"], record["inputs"]) == (outcome, status, inputs)
    assert (record["left_out"], "detail" in record) == (["detail"], False)
    # No evidence for a build, unless somebody says which tool builds, and that it is another one.
    line = desk.record.read_bytes()
    assert not proof.read_record(line).claims
    assert len(proof.read_record(line).unreadable) == 1
    assert proof.read_record(line, "example.build-service").others == 1


# --- the name of a contract -----------------------------------------------------


def _version_for(contract: str, length: int) -> str:
    return "1.0." + "1" * (length - len(f"{contract}@1.0."))


def test_an_http_contract_that_the_proof_would_not_take_is_refused_before_the_job(
    http: HttpSetup, api: Api
) -> None:
    for more in (0, 1):
        version = _version_for("example.issues", LONGEST_CONTRACT_NAME + more)
        http.describe(described(version=version))
        order = replace(http.order("tool issues search text=a limit=5"), connectors=api.place)
        if more:
            order = replace(order, out=http.root / "again")
            with pytest.raises(NotSettledError, match="more than 200 characters together"):
                run(order)
        else:
            run(order)
        # Only the first one asked for anything.
        assert len(api.seen) == 1


def test_a_program_that_the_proof_would_not_take_is_refused_before_the_job(
    talker: Setup, builds: Builds, checker: Checker
) -> None:
    (talker.root / "control/code").write_text("0")
    (talker.root / "control/core").write_text('"place": "near"')
    order = talker.order("tool builder test package=core; true")
    for more in (0, 1):
        about = {"version": _version_for("example.build", LONGEST_CONTRACT_NAME + more)}
        (talker.installed / "tool.yaml").write_text(tool_yaml("./build.py", **about))
        talker.ask(**about)
        talker.register()
        order = replace(order, recipe=load_recipe(talker.recipe))
        if more:
            with pytest.raises(NotSettledError, match="more than 200 characters together"):
                run(replace(order, out=talker.root / "again"))
            assert not (talker.root / "again").exists()
        else:
            run(order)
    # What a job takes, the proof takes, and nothing longer.
    (line,) = talker.calls()
    builds.knows(tested())
    assert checker.on(build(contract=line["contract"]))[0] == 0
    code, out = checker.on(build(contract=f"{line['contract']}1"))
    assert (code, bad_fields(out)) == (3, {"contract": "UNPROVEN"})


# --- why there is no verdict ----------------------------------------------------


def _is_cut_before(reason: str, detail: str) -> bool:
    return len(detail) == LONGEST_DETAIL and "[cut: it had " in detail and detail.endswith(reason)


def test_a_detail_is_as_it_was_up_to_the_limit() -> None:
    assert shortened("x" * LONGEST_DETAIL) == "x" * LONGEST_DETAIL
    assert _is_cut_before("the end", shortened("x" * LONGEST_DETAIL + "the end"))


def test_a_long_meaning_does_not_hide_why_an_answer_did_not_count(
    http: HttpSetup, api: Api
) -> None:
    http.describe(_wide(["text"]))
    http.sign(allows=["mutating"])
    api.say = lambda to: answer(to, 200, b"no json")
    desk = desk_of(http, api)
    inputs: JsonObject = {"text": "a", "other": WIDE}
    _, said = desk.answer({"tool": "issues", "operation": "do", "inputs": inputs})
    assert isinstance(said, dict)
    reason = "; the answer was not one valid JSON value"
    assert str(said["detail"]) == WIDE * (LONGEST_DETAIL + 1) + reason
    assert _is_cut_before(reason, json.loads(desk.record.read_text())["detail"])


def test_a_long_meaning_does_not_hide_why_a_program_did_not_count(talker: Setup) -> None:
    exits = [{"code": 0, "class": "pass", "retry": "never", "meaning": "m" * LONGEST_DETAIL}]
    (talker.installed / "tool.yaml").write_text(tool_yaml("./build.py", exit_codes=exits))
    (talker.installed / "build.py").write_text(f"#!{sys.executable}\nprint('no json')\n")
    talker.ask(exit_codes=exits)
    talker.register()
    run(talker.order("tool builder test package=core; true"))
    (line,) = talker.calls()
    assert _is_cut_before("; stdout was not one valid JSON object", str(line["detail"]))
