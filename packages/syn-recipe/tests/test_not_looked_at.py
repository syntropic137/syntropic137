"""``--not-looked-at``: whoever runs the proof does not want the calls of a tool to be checked."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from test_build_proof import OTHER_JOB, TOKEN, bad_fields, checker, tested
from test_build_proof import call as build
from test_build_proof import service as builds
from test_visual_and_tools import platform, site
from test_visual_check import _a_system_that_can_say_it, _page

if TYPE_CHECKING:
    from test_build_proof import Checker
    from test_build_proof import Service as Builds
    from test_visual_check import Site

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

pytestmark = pytest.mark.unit

__all__ = ["_a_system_that_can_say_it", "builds", "checker", "platform", "site"]  # the fixtures

TOOL = ("--tool", "example.build-service")
SHOTS = "example.shots"
WORD = (*TOOL, "--not-looked-at", SHOTS)


def shown(**changes: JsonValue) -> JsonObject:
    """A call that took pictures. The first test compares it with a line of the broker."""
    line = build(contract=f"{SHOTS}@1.0.0", tool="shots", operation="capture", build_job="shot-1")
    line |= dict.fromkeys(("build_secs", "crates_compiled", "place"))
    line |= {"inputs": {"surface": "site"}, "returned_files": {"files": []}}
    return line | changes


def _verdict(out: str) -> tuple[object, object]:
    said = json.loads(out)
    return said["verdict"], said["not_looked_at"]


def test_the_builds_beside_real_pictures_can_be_proven(
    site: Site, builds: Builds, checker: Checker
) -> None:
    site.done(_page("good"))
    lines = map(json.loads, (site.root / "out/calls.jsonl").read_text().splitlines())
    (line,) = [line for line in lines if line["tool"] == "visual-evidence"]
    assert (line["outcome"], {*line}) == ("pass", {*shown()})
    contract = line["contract"].partition("@")[0]
    builds.knows(tested())
    # Also with a word about another tool.
    for options in ((), TOOL, WORD):
        code, out = checker.on(build(), line, options=options)
        assert (code, _verdict(out)) == (3, ("UNPROVEN", []))
        assert [one["verdict"] for one in json.loads(out)["calls"]] == ["PROVEN", "UNPROVEN"]
    builds.asked.clear()
    code, out = checker.on(build(), line, options=(*TOOL, "--not-looked-at", contract))
    named = {"line": 2, "contract": contract, "operation": "capture"}
    assert (code, _verdict(out)) == (0, ("PROVEN", [named]))
    assert (len(json.loads(out)["calls"]), json.loads(out)["lines_without_a_claim"]) == (1, 0)
    # Nobody who reads only the summary can overlook it either.
    *_, heading, last = checker.text.splitlines()
    assert heading.startswith("NOT LOOKED AT, because of --not-looked-at: 1.")
    assert "If their tool built something, that is not proven" in heading
    assert last == f"  line 2: {contract} capture"
    assert len(builds.asked) == 1


@pytest.mark.parametrize(
    "of_a_build",
    [
        {"contract": "example.shots-2@1.0.0"},
        {"contract": "example.shot@1.0.0"},
        {"contract": SHOTS},
        {"tool": "build-service"},
        {"operation": "test"},
        {"operation": "doc"},
        {"build_secs": 0.0},
        {"crates_compiled": 0},
        {"place": ""},
        {"left_out": []},
        {"left_out": None},
        # What the broker never writes of a call with a verdict.
        {"tool": None},
        {"operation": None},
        {"operation": "capture\n  line 1: PROVEN"},
    ],
    ids=str,
)
def test_the_word_is_not_about_a_line_that_says_more(
    builds: Builds, checker: Checker, of_a_build: JsonObject
) -> None:
    builds.knows(tested())
    assert checker.on(build(), shown(), options=WORD)[0] == 0
    more = shown(**of_a_build)
    # Whichever comes first.
    for lines in ((build(), more), (more, build())):
        code, out = checker.on(*lines, options=WORD)
        assert (code, _verdict(out)) == (3, ("UNPROVEN", []))
        assert len(json.loads(out)["calls"]) == 2


@pytest.mark.parametrize(
    "refused",
    [
        {"left_out": ["commit", "build_job"]},
        {"operation": "not an operation"},
        {"operation": "Capture"},
    ],
    ids=str,
)
def test_a_line_that_may_not_be_skipped_does_not_pass_as_another_tool(
    builds: Builds, checker: Checker, refused: JsonObject
) -> None:
    """With nothing of a build in it, the rule for other tools would let it go without a word."""
    builds.knows(tested())
    line = shown(commit=None, build_job=None, **refused)
    code, out = checker.on(build(), line, options=TOOL)
    assert (code, json.loads(out)["lines_without_a_claim"]) == (0, 1)
    code, out = checker.on(build(), line, options=WORD)
    said = json.loads(out)
    assert (code, said["lines_without_a_claim"], said["not_looked_at"]) == (3, 0, [])
    assert [one["verdict"] for one in said["calls"]] == ["PROVEN", "UNPROVEN"]


def test_a_build_under_another_contract_is_not_dismissed(builds: Builds, checker: Checker) -> None:
    builds.knows(tested(), tested(job_id=OTHER_JOB))
    renamed = build(contract=f"{SHOTS}@1.0.0", build_job=OTHER_JOB, place="near")
    hidden: JsonObject = {"tool": "shots", "operation": "capture", "place": None}
    hidden |= dict.fromkeys(("build_secs", "crates_compiled"))
    assert checker.on(build(), renamed, options=WORD)[0] == 3
    for kept in hidden:
        less = {name: value for name, value in hidden.items() if name != kept}
        code, out = checker.on(build(), renamed | less, options=WORD)
        assert (code, _verdict(out)) == (3, ("UNPROVEN", [])), kept


def test_the_word_does_not_help_a_build_that_is_contradicted(
    builds: Builds, checker: Checker
) -> None:
    builds.knows(tested())
    code, out = checker.on(build(build_secs=9.5), shown(), options=WORD)
    assert (code, _verdict(out)[0], bad_fields(out)) == (
        4,
        "CONTRADICTED",
        {"cost": "CONTRADICTED"},
    )
    assert len(json.loads(out)["not_looked_at"]) == 1


def test_lines_that_were_not_looked_at_prove_nothing(builds: Builds, checker: Checker) -> None:
    code, out = checker.on(shown(), options=WORD)
    assert (code, _verdict(out)[0], builds.asked) == (3, "UNPROVEN", [])


def test_the_word_can_be_given_for_more_than_one_tool(builds: Builds, checker: Checker) -> None:
    builds.knows(tested())
    other = shown(contract="example.film@1.0.0", tool="film", outcome="fail")
    assert checker.on(build(), shown(), other, options=WORD)[0] == 3
    both = (*WORD, "--not-looked-at", "example.film")
    code, out = checker.on(build(), shown(), other, options=both)
    assert (code, [one["line"] for one in json.loads(out)["not_looked_at"]]) == (0, [2, 3])


def test_a_call_without_a_verdict_is_no_claim_as_before(builds: Builds, checker: Checker) -> None:
    builds.knows(tested())
    code, out = checker.on(build(), shown(outcome="unknown"), options=WORD)
    said = json.loads(out)
    assert (code, said["not_looked_at"], said["lines_without_a_claim"]) == (0, [], 1)


def test_an_operation_that_is_the_credential_is_not_printed(
    builds: Builds, checker: Checker
) -> None:
    builds.knows(tested())
    code, out = checker.on(build(), shown(operation=TOKEN), options=WORD)
    assert (code, TOKEN in out + checker.text) == (0, False)


@pytest.mark.parametrize(
    ("options", "says"),
    [
        (("--not-looked-at", SHOTS), "needs --tool"),
        ((*TOOL, "--not-looked-at", TOOL[1]), "name the same contract"),
        ((*WORD, "--not-looked-at", TOOL[1]), "name the same contract"),
        ((*TOOL, "--not-looked-at", f"{SHOTS}@1.0.0"), "without its version"),
        ((*TOOL, "--not-looked-at", ""), "without its version"),
        ((*WORD, "--not-looked-at", "my shots"), "without its version"),
    ],
)
def test_a_word_that_is_not_clear_is_refused(
    builds: Builds, checker: Checker, options: tuple[str, ...], says: str
) -> None:
    builds.knows(tested())
    assert checker.on(build(), shown(), options=options) == (2, "")
    assert says in checker.text
    assert builds.asked == []
