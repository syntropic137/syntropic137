"""The visual check together with the other kinds of tools, and with the limits of the record."""

from __future__ import annotations

import http.client
import json
import shutil
import socket
import subprocess
import threading
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
import yaml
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
from syn_recipe.jobs.registry import NotSettledError
from syn_recipe.jobs.run import run
from syn_recipe.loader import RecipeError, load_recipe

if TYPE_CHECKING:
    from http.server import BaseHTTPRequestHandler
    from pathlib import Path

    from test_http_tools import Service as Api

    from syn_recipe.jobs.broker import Desk
    from syn_recipe.jobs.live import Live
    from syn_recipe.jobs.snapshot import Start
    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

__all__ = ["_a_system_that_can_say_it", "api"]  # the fixtures

SEARCH = "tool issues search text=a limit=5"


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


@pytest.mark.parametrize("asks_for", [["builder", "shots-too"], ["builder"]], ids=len)
def test_the_capture_contract_cannot_have_a_second_name(site: Site, asks_for: list[str]) -> None:
    """A call by the other name would be a build that passed, and a defect that it found unknown."""
    tools = site.setup.recipe / "tools"
    shutil.copytree(tools / "visual-evidence", tools / "shots-too")
    site.setup.agent(f"tools: [{', '.join(asks_for)}]")
    with pytest.raises(NotSettledError, match="shots-too and visual-evidence are both"):
        site.done("tool shots-too capture surface=site")
    assert not (site.root / "out").exists()


@pytest.mark.parametrize("name", ["builder", "issues"])
def test_no_contract_can_have_a_second_name(site: Site, name: str) -> None:
    tools = site.setup.recipe / "tools"
    shutil.copytree(tools / name, tools / "zz")
    with pytest.raises(NotSettledError, match=f"{name} and zz are both"):
        site.done("true")
    assert not (site.root / "out").exists()


# --- a picture that did not arrive ----------------------------------------------


def _post(request: JsonObject) -> http.client.HTTPConnection:
    """As the client does it, in the directory of the socket."""
    broker = http.client.HTTPConnection("broker")
    broker.sock = socket.socket(socket.AF_UNIX)
    broker.sock.settimeout(60)
    broker.sock.connect("tool.sock")
    broker.request("POST", "/", json.dumps(request))
    return broker


@pytest.mark.parametrize(("asks_again", "outcome"), [(False, "UNMEASURED"), (True, "PASS")])
def test_a_file_counts_only_when_its_last_byte_was_sent(
    platform: Platform,
    site: Site,
    monkeypatch: pytest.MonkeyPatch,
    asks_again: bool,
    outcome: str,
) -> None:
    # More than a socket holds, so the broker sees that nobody reads the rest.
    site.act("(place / 'tour.mp4').open('ab').write(bytes(8 * 2**20))")
    _edit(platform)
    order = replace(platform.live(), brief=site.brief())
    # The directory is gone when the job has ended.
    with opened(order) as job, monkeypatch.context() as inside:
        inside.chdir(job.client.parent)
        asked: JsonObject = {"tool": "visual-evidence", "operation": "capture"}
        said = json.loads(_post(asked | {"inputs": {"surface": "site"}}).getresponse().read())
        files = {file["name"]: file for file in said["returned_files"]["files"]}
        video = files.pop("tour.mp4")
        for file in files.values():
            assert len(_post({"file": file["sha256"]}).getresponse().read()) == file["size"]
        leaving = _post({"file": video["sha256"]})
        with leaving.getresponse() as answer:
            assert len(answer.read(1000)) == 1000
        leaving.close()
        if asks_again:
            assert len(_post({"file": video["sha256"]}).getresponse().read()) == video["size"]
    seen = _visual(job.done)
    assert seen["outcome"] == outcome
    missing = [] if asks_again else ["site: the agent did not fetch tour.mp4"]
    assert seen["problems"] == missing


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
