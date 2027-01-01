"""A program that returns files and a tool with ``protocol: http``, side by side in one job."""

from __future__ import annotations

import errno
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
import yaml
from test_http_contract import described, one, read
from test_http_tools import HttpSetup, _register, desk_of, service
from test_job_tools import Setup
from test_tool_files import PNG, Studio, _look, _refused, _returned

from syn_recipe import tool_files
from syn_recipe.evals.broker import Door
from syn_recipe.jobs.broker import Desk
from syn_recipe.jobs.registry import NotSettledError, settle
from syn_recipe.jobs.run import run
from syn_recipe.loader import RecipeError, load_recipe

if TYPE_CHECKING:
    from test_http_tools import Service

    from syn_recipe.evals.broker import Submission
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

pytestmark = pytest.mark.unit

__all__ = ["service"]  # the fixture

SEARCH = "tool issues search text=a limit=5"


def desk_of_grants(setup: Setup, service: Service) -> Desk:
    """A broker without a job around it, for all that the recipe asks for."""
    submission = SimpleNamespace(door=Door(), end=lambda: None)
    grants = settle(load_recipe(setup.recipe), "main", setup.registry)
    record = setup.root / "calls.jsonl"
    return Desk("job", grants, {}, cast("Submission", submission), record, connectors=service.place)


@pytest.fixture
def http(tmp_path: Path) -> HttpSetup:
    (tmp_path / "http").mkdir()
    return HttpSetup(tmp_path / "http")


@pytest.fixture
def both(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, http: HttpSetup) -> Studio:
    """A recipe that asks for one tool of each kind, and an operator who registered both."""
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    # Whether every process has ended is tested elsewhere, and only Linux can say it.
    monkeypatch.setattr(tool_files, "_is_over", lambda _: True)
    studio = Studio(Setup(tmp_path))
    setup = studio.setup
    setup.agent("tools: [builder, issues]")
    shutil.copytree(http.recipe / "tools/issues", setup.recipe / "tools/issues")
    known = yaml.safe_load(setup.registry.read_text())
    theirs = yaml.safe_load(http.registry.read_text())["tools"]["example.issues"]
    known["tools"]["example.issues"] = theirs | {"directory": str(http.installed)}
    setup.registry.write_text(yaml.safe_dump(known))
    return studio


def test_a_job_has_a_tool_of_each_kind(both: Studio, service: Service) -> None:
    root = both.setup.root
    both.act(f"(place / 'a.png').write_bytes({PNG!r})")
    script = f"tool > {root}/menu; tool builder look query=a > {root}/file; {SEARCH} > {root}/api; "
    script += (
        f"tool builder look query=1 > {root}/bad; tool issues search text=a > {root}/less; true"
    )
    run(replace(both.setup.order(script), connectors=service.place))
    menu = json.loads((root / "menu").read_text())["tools"]
    assert menu["builder"]["look"] == {"takes": ["query"], "about": "", "returns_files": True}
    assert menu["issues"] == {"search": {"takes": ["limit", "text"], "about": ""}}
    file, api, bad, less = (both.setup.said(name) for name in ("file", "api", "bad", "less"))
    # Each has what belongs to its kind, for the agent and on record, and nothing of the other.
    (returned,) = _returned(file)
    assert Path(returned.pop("path")).read_bytes() == PNG
    assert (file["outcome"], api["outcome"], api["status"]) == ("pass", "pass", 200)
    assert api["data"] == {"body": {"found": []}}
    assert _refused(bad) == "the tool did not run"
    assert (bad["outcome"], less["outcome"]) == ("refused", "refused")
    on_file, on_api, on_bad, on_less = both.setup.calls()
    assert (on_file["returned_files"], on_file["inputs"]) == ({"files": [returned]}, {"query": "a"})
    assert (on_api["status"], on_api["inputs"]) == (200, {"text": "a", "limit": "5"})
    assert [on_less["tool"], on_less["operation"], on_less["status"]] == ["issues", "search", None]
    # What a program did not accept may be any text of the agent.
    assert not {"tool", "operation", "inputs"} & {*on_bad}
    for told in (file, bad, on_file, on_bad):
        assert "status" not in told
    for told in (api, less, on_api, on_less):
        assert "returned_files" not in told
    assert len(service.seen) == 1


def test_a_request_for_a_file_is_never_a_call(http: HttpSetup, service: Service) -> None:
    desk = desk_of(http, service)
    asked: JsonObject = {"tool": "issues", "operation": "search", "file": "a" * 64}
    asked["inputs"] = {"text": "a", "limit": "5"}
    _, said = desk.answer(asked)
    assert isinstance(said, dict)
    assert said["outcome"] == "refused"
    assert "no call of this job returned that file" in str(said["detail"])
    assert "returned_files" not in said
    assert service.seen == []
    record = json.loads(desk.record.read_text())
    assert (record["outcome"], "inputs" in record) == ("refused", False)


def test_a_request_for_a_file_has_no_outcome_of_files(both: Studio, service: Service) -> None:
    setup = both.setup
    asked: JsonObject = {"tool": "builder", "operation": "look", "inputs": {"query": "a"}}
    desk = desk_of_grants(setup, service)
    _, said = desk.answer(asked | {"file": "a" * 64})
    assert isinstance(said, dict)
    assert (said["outcome"], "returned_files" in said) == ("refused", False)
    # As opposed to a call that is refused.
    _, said = desk.answer(asked | {"inputs": {}})
    assert isinstance(said, dict)
    assert said["returned_files"] == {"refused": "the tool did not run"}


def test_no_files_without_the_word_of_the_operator(both: Studio) -> None:
    """A job with such a registration never starts. This is the second line behind that."""
    setup = both.setup
    grant = settle(load_recipe(setup.recipe), "main", setup.registry)["builder"]
    assert grant.returns_files("look")
    silent = grant.registration.model_copy(update={"may_return_files": False})
    assert not replace(grant, registration=silent).returns_files("look")


# --- a tool with protocol: http returns no files --------------------------------


def _saying(value: JsonValue) -> JsonObject:
    """The example with one operation that says this about files."""
    manifest = one("GET", "/v1/{a}", "read-only")
    contract = manifest["contract"]
    assert isinstance(contract, dict)
    operations = contract["operations"]
    assert isinstance(operations, list)
    assert isinstance(operations[0], dict)
    operations[0]["returns_files"] = value
    return manifest


def test_an_http_contract_can_say_that_it_returns_no_files(http: HttpSetup) -> None:
    # It is the default, so it does not matter which of the two files says it.
    http.describe(_saying(False), one("GET", "/v1/{a}", "read-only"))
    assert not http.settled().returns_files("do")


@pytest.mark.parametrize(
    ("value", "says"),
    [(True, "only a program returns files"), (None, "returns_files"), ("yes", "returns_files")],
)
def test_an_http_contract_cannot_say_that_it_returns_files(
    tmp_path: Path, value: JsonValue, says: str
) -> None:
    with pytest.raises(RecipeError, match=says):
        read(tmp_path, _saying(value))


def test_an_http_tool_cannot_be_registered_to_return_files(http: HttpSetup) -> None:
    http.describe(described())
    assert http.settled()
    http.sign(may_return_files=True)
    with pytest.raises(NotSettledError, match=r"example\.issues: answers with JSON alone"):
        http.settled()
    ran = _register(http.installed, "--may-return-files")
    assert (ran.returncode, "not for a tool with protocol: http" in ran.stderr) == (2, True)
    assert _register(http.installed).returncode == 0


# --- whoever a program left behind ----------------------------------------------


@pytest.mark.parametrize("returns_files", [True, False])
def test_a_directory_that_cannot_be_deleted_does_not_end_the_job(
    both: Studio, monkeypatch: pytest.MonkeyPatch, returns_files: bool
) -> None:
    both.install([_look(returns_files=returns_files)], may_return_files=returns_files)
    both.setup.agent("tools: [builder]")
    real = os.rmdir

    def rmdir(path: str, *, dir_fd: int | None = None) -> None:
        if Path(path).name.startswith("call-"):
            # As if somebody had just made a new file there.
            raise OSError(errno.ENOTEMPTY, "Directory not empty", path)
        real(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "rmdir", rmdir)
    both.act("answer['cwd'] = os.listdir()")
    ask = "tool builder look query=a"
    run(both.setup.order(f"{ask} > {both.setup.root}/one; {ask} > {both.setup.root}/two"))
    for said in (both.setup.said("one"), both.setup.said("two")):
        assert said["outcome"] == "pass"
        data = said["data"]
        assert isinstance(data, dict)
        # The next call has a new one.
        assert data["cwd"] == []
