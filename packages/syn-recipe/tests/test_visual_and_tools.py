"""The visual check together with the other kinds of tools, and with the limits of the record."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
import yaml
from test_build_proof import bad_fields, checker, tested
from test_build_proof import call as build
from test_build_proof import service as builds
from test_http_contract import described
from test_http_tools import HttpSetup, answer
from test_http_tools import service as api
from test_job_live import Platform
from test_visual_check import (
    CAPTURE,
    SAMPLES,
    Site,
    _a_system_that_can_say_it,
    _page,
    _visual,
)

from syn_recipe.jobs import __main__ as command
from syn_recipe.jobs import live
from syn_recipe.jobs.live import opened
from syn_recipe.jobs.record_line import MOST_TOLD_BYTES
from syn_recipe.jobs.run import run
from syn_recipe.loader import RecipeError, load_recipe

if TYPE_CHECKING:
    from http.server import BaseHTTPRequestHandler
    from pathlib import Path

    from test_build_proof import Checker
    from test_build_proof import Service as Builds
    from test_http_tools import Service as Api

    from syn_recipe.jobs.broker import Desk
    from syn_recipe.jobs.live import Live
    from syn_recipe.jobs.snapshot import Start
    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

__all__ = ["_a_system_that_can_say_it", "api", "builds", "checker"]  # the fixtures

SEARCH = "tool issues search text=a limit=5"
NAMED = ("--tool", "example.build-service")


@pytest.fixture
def platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Platform:
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    monkeypatch.setenv("SAMPLES", str(SAMPLES))
    return Platform(tmp_path)


@pytest.fixture
def site(platform: Platform) -> Site:
    """A job with a build tool, a tool that takes pictures, and one with ``protocol: http``."""
    made = Site(platform.operator)
    setup = made.setup
    (setup.root / "http").mkdir()
    web = HttpSetup(setup.root / "http")
    setup.agent("tools: [builder, issues]")
    shutil.copytree(web.recipe / "tools/issues", setup.recipe / "tools/issues")
    known = yaml.safe_load(setup.registry.read_text())
    theirs = yaml.safe_load(web.registry.read_text())["tools"]["example.issues"]
    known["tools"]["example.issues"] = theirs | {"directory": str(web.installed)}
    setup.registry.write_text(yaml.safe_dump(known))
    return made


def _lines(record: Path) -> dict[str, JsonObject]:
    """The last call of each tool."""
    return {line["tool"]: line for line in map(json.loads, record.read_text().splitlines())}


def _edit(platform: Platform) -> None:
    (platform.project / "value.txt").write_text("good\n")
    (platform.project / "site").mkdir(exist_ok=True)
    (platform.project / "site/page").write_text("good\n")


def _ask(platform: Platform, client: Path, words: str) -> None:
    asked = [client, *words.split()[1:]]
    subprocess.run(asked, cwd=platform.project, check=True, capture_output=True)


def _check_all(done: JsonObject, out: Path) -> None:
    assert _visual(done)["outcome"] == "PASS"
    # A search says nothing about the files, and pictures do not say that they are good.
    assert done["passed"] == ["builder test core"]
    lines = _lines(out / "calls.jsonl")
    assert [line["outcome"] for line in lines.values()] == ["pass"] * 3
    shown, found = lines["visual-evidence"], lines["issues"]
    assert (shown["commit"], "status" in shown) == (done["commit"], False)
    assert (found["status"], found["commit"], "returned_files" in found) == (200, None, False)


def test_a_job_has_a_build_pictures_and_a_request(site: Site, api: Api) -> None:
    script = f"echo good > value.txt; {_page('good')}; {SEARCH}; tool builder test package=core"
    done = run(replace(site.setup.order(script), brief=site.brief(), connectors=api.place))
    _check_all(done, site.root / "out")


def test_a_job_in_a_container_has_all_three_as_well(
    platform: Platform, site: Site, api: Api
) -> None:
    _edit(platform)
    with opened(replace(platform.live(), brief=site.brief(), connectors=api.place)) as job:
        for words in (CAPTURE, SEARCH, "tool builder test package=core"):
            _ask(platform, job.client, words)
    _check_all(job.done, platform.ours / "job")


def test_the_command_line_knows_the_judge_and_the_connectors(
    site: Site, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    (site.root / "wanted.txt").write_text("The page has four lines of text.\n")
    order = site.setup.order("")
    script = f"echo good > value.txt; {_page('good')}; {SEARCH}; tool builder test package=core"
    argv = ["jobs", "run", str(order.recipe.root), "--registry", str(order.registry)]
    argv += ["--repo", order.repo, "--clone", str(order.clone), "--base", order.base]
    argv += ["--out", str(order.out), "--connectors", str(api.place), "--judge", str(site.judge)]
    argv += ["--visual-criteria", str(site.root / "wanted.txt"), "--", "sh", "-c", script]
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(SystemExit) as ended:
        command.main()
    assert ended.value.code == 0
    _check_all(json.loads((order.out / "job.json").read_text()), order.out)


# --- who can take pictures ------------------------------------------------------


def test_a_tool_that_is_only_a_request_cannot_take_the_pictures(site: Site) -> None:
    site.ask(described())
    with pytest.raises(RecipeError, match="only a program returns files"):
        load_recipe(site.setup.recipe)


# --- what the record has no room for --------------------------------------------


@pytest.mark.parametrize(("code", "outcome"), [(0, "UNMEASURED"), (1, "FAIL")])
def test_a_verdict_without_room_on_record_shows_nothing_and_hides_no_failure(
    site: Site, code: int, outcome: str
) -> None:
    site.act(f"report['place'] = 'n' * {MOST_TOLD_BYTES}; code = {code}")
    done = site.done(_page("good", f"{CAPTURE} || true"))
    line = _lines(site.root / "out/calls.jsonl")["visual-evidence"]
    assert (line["outcome"], line["commit"]) == ("unknown", done["commit"])
    assert "place" in str(line["left_out"])
    seen = _visual(done)
    assert (seen["outcome"], seen["broken_surfaces"]) == (outcome, ["site"] * code)
    assert seen["problems"] == ["site: the tool gave no verdict: unknown"]


# --- no evidence for a build ----------------------------------------------------


def test_the_proof_of_the_builds_reads_pictures_and_takes_them_for_no_build(
    site: Site, builds: Builds, checker: Checker
) -> None:
    site.done(_page("good"))
    line = _lines(site.root / "out/calls.jsonl")["visual-evidence"]
    assert (line["outcome"], "returned_files" in line) == ("pass", True)
    builds.knows(tested())
    assert checker.on(build(), options=NAMED)[0] == 0
    for options in ((), NAMED):
        code, out = checker.on(build(), line, options=options)
        # It names a commit and a job, so nobody can say that it has nothing to do with a build.
        assert (code, {*bad_fields(out)} >= {"operation", "inputs"}) == (3, True)
        assert [one["verdict"] for one in json.loads(out)["calls"]] == ["PROVEN", "UNPROVEN"]


# --- an interrupt ---------------------------------------------------------------


def test_an_interrupt_waits_for_a_request_that_was_sent_and_for_the_look(
    platform: Platform, site: Site, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, go_on, before = threading.Event(), threading.Event(), list[str]()

    def say(to: BaseHTTPRequestHandler) -> None:
        sent.set()
        go_on.wait(30)
        answer(to, 200, b"{}")

    api.say = say
    real = live._finished

    def finished(order: Live, start: Start, desk: Desk, problems: list[str]) -> JsonObject:
        before.append(desk.record.read_text())
        return real(order, start, desk, problems)

    monkeypatch.setattr(live, "_finished", finished)
    _edit(platform)
    order = replace(platform.live(), brief=site.brief(), connectors=api.place)
    agent: subprocess.Popen[bytes] | None = None
    with pytest.raises(KeyboardInterrupt), opened(order) as job:
        _ask(platform, job.client, CAPTURE)
        agent = subprocess.Popen([job.client, *SEARCH.split()[1:]], stdout=subprocess.DEVNULL)
        assert sent.wait(30)
        threading.Timer(0.5, go_on.set).start()
        raise KeyboardInterrupt
    assert agent is not None
    assert agent.wait(30) == 0
    # Its answer is known and on record before the end of the job is worked out.
    (text,) = before
    assert '"status": 200' in text
    done = json.loads((platform.ours / "job/job.json").read_text())
    assert (_visual(done)["outcome"], done["detail"]) == ("PASS", "")
