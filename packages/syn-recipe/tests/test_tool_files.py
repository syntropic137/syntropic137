"""Files that a tool hands to the agent: a real tool process, broker socket and client."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml
from pydantic import ValidationError
from test_job_live import Platform
from test_job_tools import BUILDER, CONTRACT, INPUT, Setup, tool_yaml

from syn_recipe import cli, tool_files
from syn_recipe.evals import sockets
from syn_recipe.evals.sandbox import python
from syn_recipe.evals.sockets import Attachment, answering, holding, install_client
from syn_recipe.evals.trees import git
from syn_recipe.jobs import broker, files
from syn_recipe.jobs.files import Files, Limits, type_of
from syn_recipe.jobs.live import opened
from syn_recipe.jobs.registry import NotSettledError
from syn_recipe.jobs.run import run
from syn_recipe.loader import load_tool
from syn_recipe.manifest import Operation
from syn_recipe.runtime import tool_keeper
from syn_recipe.tool_files import KeptProgram, Outbox, StoppedError, start
from syn_recipe.tools import InvalidCallError, call

if TYPE_CHECKING:
    from collections.abc import Iterator

    from syn_recipe.jobs.files import Drop, Returned
    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

IS_LINUX = sys.platform.startswith("linux")
REAL_IS_OVER = tool_files._is_over
NOBODY_KNOWS = "nobody can say that every process of the tool has ended"

PNG = b"\x89PNG\r\n\x1a\n" + b"a picture"
JPEG = b"\xff\xd8\xff\xe0" + b"a photo"
EBML = b"\x1a\x45\xdf\xa3\x01\0\0\0\0\0\0\x1f\x42\x86\x81\x01\x42\xf7\x81\x01"
WEBM = EBML + b"\x42\x82\x84webm" + b"a video"
MP4 = b"\0\0\0\x20ftypisom\0\0\2\0" + b"another video"

BUILD: dict[str, object] = {
    "name": "test",
    "argv": ["test", "{repo}@{sha}", "{package}"],
    "effects": "remote-compute",
    "input": INPUT,
    "returns_files": True,
}

# It does what the test says, with `place` as the directory for its files.
ACTOR = """
import json, os, socket, subprocess, sys, time
from pathlib import Path
place = Path(os.environ["APSS_TOOL_FILES"]) if "APSS_TOOL_FILES" in os.environ else None
control = Path(os.environ["CONTROL"])
answer, code = {"place": str(place), "found": os.listdir(place) if place else None}, 0
exec((control / "act").read_text())
print(json.dumps(answer))
sys.exit(code)
"""


def _look(name: str = "look", **more: object) -> dict[str, object]:
    word = {"type": "string", "pattern": "[a-z]+"}
    given = {"type": "object", "additionalProperties": False}
    inputs = given | {"required": ["query"], "properties": {"query": word}}
    return {
        "name": name,
        "argv": [name, "{query}"],
        "effects": "read-only",
        "input": inputs,
        **more,
    }


class Studio:
    """A job with a tool that may return files."""

    def __init__(self, setup: Setup) -> None:
        self.setup, self.out = setup, setup.root / "out"
        self.install([_look(returns_files=True)])

    def install(
        self,
        operations: list[dict[str, object]],
        *,
        script: str = "",
        exit_codes: object = CONTRACT["exit_codes"],
        timeout_s: int = 60,
        **registered: object,
    ) -> None:
        about = CONTRACT | {
            "operations": operations,
            "timeout_s": timeout_s,
            "exit_codes": exit_codes,
        }
        (self.setup.installed / "tool.yaml").write_text(tool_yaml("./build.py", **about))
        self.setup.ask(**about)
        text = f"#!{sys.executable}\n{script or ACTOR}"
        (self.setup.installed / "build.py").write_text(text)
        self.setup.register(**{"binds": "none", "may_return_files": True, **registered})

    def act(self, what: str) -> None:
        (self.setup.root / "control/act").write_text(what)

    def look(self, what: str, then: str = "", operation: str = "look") -> dict[str, object]:
        """What the agent is told if the tool does this. Its verdict is always that of the tool."""
        self.act(what)
        ask = f"tool builder {operation} query=a > {self.setup.root}/said; code=$?"
        done = run(self.setup.order(f"{ask}; {then or 'true'}; exit $code"))
        self.code = done["exit_code"]
        return self.setup.said()

    def kept(self) -> dict[str, bytes]:
        place = self.out / "files"
        return {path.name: path.read_bytes() for path in place.iterdir()} if place.exists() else {}


def _outcome(said: dict[str, object]) -> dict[str, object]:
    files = said["returned_files"]
    assert isinstance(files, dict)
    return files


def _returned(said: dict[str, object]) -> list[dict[str, str]]:
    """The list of files, and it is an error if there is a refusal."""
    outcome = _outcome(said)
    assert [*outcome] == ["files"], outcome
    listed = outcome["files"]
    assert isinstance(listed, list)
    return listed


def _refused(said: dict[str, object]) -> str:
    """Why there are no files, and it is an error if there is a list."""
    outcome = _outcome(said)
    assert [*outcome] == ["refused"], outcome
    return str(outcome["refused"])


@pytest.fixture
def as_it_is() -> None:
    """For a test that must see what this system can really say."""


@pytest.fixture(autouse=True)
def _a_system_that_can_say_it(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside of Linux the broker returns no files at all. So that the other rules can be tested
    there too, the word of the keeper that it does not know is enough in these tests."""
    if not IS_LINUX and "as_it_is" not in request.fixturenames:
        monkeypatch.setattr(
            tool_files, "_is_over", lambda status: status in (0, tool_keeper.CANNOT_KNOW)
        )


@pytest.fixture
def studio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Studio:
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    monkeypatch.delenv("APSS_TOOL_FILES", raising=False)
    return Studio(Setup(tmp_path))


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _limited(monkeypatch: pytest.MonkeyPatch, **limits: int) -> None:
    monkeypatch.setattr(broker, "Files", partial(Files, limits=Limits(**limits)))


# --- the whole way --------------------------------------------------------------


def test_the_agent_gets_the_files_that_the_tool_left(studio: Studio) -> None:
    contents = {"a.png": PNG, "b.jpg": JPEG, "c.webm": WEBM, "d.mp4": MP4, "e.jpeg": JPEG}
    said = studio.look(
        "".join(f"(place / {n!r}).write_bytes({c!r})\n" for n, c in contents.items())
    )
    assert (studio.code, said["outcome"]) == (0, "pass")
    listed = _returned(said)
    assert [file["name"] for file in listed] == [*contents]
    kinds = ["image/png", "image/jpeg", "video/webm", "video/mp4", "image/jpeg"]
    assert [file["type"] for file in listed] == kinds
    workspace = studio.out / "workspace"
    for file in listed:
        path, content = Path(file.pop("path")), contents[file["name"]]
        assert path.read_bytes() == content
        assert (file["size"], file["sha256"]) == (len(content), _sha(content))
        assert not path.is_relative_to(workspace)
    # The record has the same, and the job keeps the bytes under these digests.
    (record,) = studio.setup.calls()
    assert record["returned_files"] == {"files": listed}
    assert studio.kept() == {_sha(content): content for content in contents.values()}
    # The tool got a new directory, outside of the workspace, that did not stay.
    data = said["data"]
    assert isinstance(data, dict)
    assert data["found"] == []
    assert not Path(data["place"]).is_relative_to(workspace)
    assert not Path(data["place"]).exists()


def test_the_files_of_a_container_job_are_beside_the_project_and_in_no_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    platform = Platform(tmp_path)
    studio = Studio(platform.operator)
    studio.act(f"(place / 'a.png').write_bytes({PNG!r})")
    with opened(platform.live()) as job:
        ask = [job.client, "builder", "look", "query=a"]
        done = subprocess.run(ask, capture_output=True, text=True, check=True, cwd=platform.project)
        path = Path(_returned(json.loads(done.stdout))[0]["path"])
        assert path.read_bytes() == PNG
        assert path.is_relative_to((platform.shared / ".tools").resolve())
    names = platform.in_commit(str(job.done["commit"]))
    assert "a.png" not in "".join(names)


def test_a_build_returns_files_with_its_verdict_and_bad_ones_do_not_change_it(
    studio: Studio,
) -> None:
    leave = "Path(os.environ['APSS_TOOL_FILES'], 'a.png').write_bytes(Path('shot').read_bytes())\n"
    script = BUILDER.format(python="").partition("\n")[2]
    script = script.replace("passed = ", f"{leave}passed = ")
    studio.install([BUILD], script=script, binds="workspace-commit")
    root = studio.setup.root
    (root / "shot.py").write_text(f"open('shot', 'wb').write({PNG!r})")
    shot = f"{sys.executable} {root}/shot.py"
    done = run(
        studio.setup.order(
            f"{shot}; tool builder test package=core > {root}/failed; "
            f"echo good > value.txt; tool builder test package=core > {root}/passed; "
            f"echo no picture > shot; tool builder test package=core > {root}/bad"
        )
    )
    failed, passed, bad = (studio.setup.said(name) for name in ("failed", "passed", "bad"))
    # A picture of what is broken is the reason to have this.
    assert (failed["outcome"], passed["outcome"], bad["outcome"]) == ("fail", "pass", "pass")
    for said in (failed, passed):
        assert [file["sha256"] for file in _returned(said)] == [_sha(PNG)]
    assert "a.png is not a PNG" in _refused(bad)
    assert (done["exit_code"], done["passed"]) == (0, ["builder test core"])


def test_a_build_without_a_verdict_that_counts_still_returns_its_files(studio: Studio) -> None:
    script = BUILDER.format(python="").partition("\n")[2].replace('"commit": sha', '"commit": "x"')
    leave = f"Path(os.environ['APSS_TOOL_FILES'], 'a.png').write_bytes({PNG!r})\npassed = "
    studio.install([BUILD], script=script.replace("passed = ", leave), binds="workspace-commit")
    run(studio.setup.order(f"tool builder test package=core > {studio.setup.root}/said"))
    said = studio.setup.said()
    assert (said["outcome"], len(_returned(said))) == ("no-verdict", 1)


# --- only who may ---------------------------------------------------------------


def test_an_operation_that_returns_no_files_hears_nothing_of_them(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Not even if we have the variable, and the operator lets the tool have it.
    monkeypatch.setenv("APSS_TOOL_FILES", str(studio.setup.root))
    studio.install([_look(), _look("show", returns_files=True)], env=["CONTROL", "APSS_TOOL_FILES"])
    said = studio.look("answer['env'] = sorted(os.environ)")
    data = said["data"]
    assert isinstance(data, dict)
    assert data["place"] == "None"
    assert "APSS_TOOL_FILES" not in data["env"]
    (record,) = studio.setup.calls()
    for told in (said, record):
        assert not {name for name in told if "file" in name}
    assert not (studio.out / "files").exists()


def test_a_tool_that_is_called_without_a_job_hears_nothing_of_them(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APSS_TOOL_FILES", str(studio.setup.root))
    studio.install([_look()], may_return_files=False)
    studio.act("answer['env'] = sorted(os.environ)")
    data = call(load_tool(studio.setup.installed), "look", {"query": "a"}).data
    assert "PATH" in str(data["env"])
    assert "APSS_TOOL_FILES" not in str(data["env"])


def test_whoever_has_no_place_for_files_refuses_the_operation(
    studio: Studio, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    studio.install([_look(returns_files=True), _look("plain")])
    shutil.copytree(
        studio.setup.installed, studio.setup.recipe / "tools/builder", dirs_exist_ok=True
    )
    studio.act("(control / 'ran').touch()")
    ran = studio.setup.root / "control/ran"

    def called(operation: str) -> tuple[object, str]:
        words = ["syn-recipe", "call", str(studio.setup.recipe), "builder", operation, "query=a"]
        monkeypatch.setattr(sys, "argv", words)
        with pytest.raises(SystemExit) as end:
            cli.main()
        said = capsys.readouterr()
        return end.value.code, said.err or said.out

    code, said = called("look")
    assert (code, ran.exists()) == (2, False)
    assert "look returns files, and only a job can take them" in said
    assert "python -m syn_recipe.jobs run" in said
    # The other operation of the same tool still works there.
    assert (called("plain")[0], ran.exists()) == (0, True)
    # Every other caller that gives no place gets the same.
    with pytest.raises(InvalidCallError, match="only a job can take them"):
        call(load_tool(studio.setup.installed), "look", {"query": "a"})


def test_a_call_that_is_refused_before_it_starts_has_an_outcome_too(studio: Studio) -> None:
    studio.install([_look(returns_files=True), _look("plain")])

    def ask(tool: str, operation: str, **inputs: str) -> JsonObject:
        return {"tool": tool, "operation": operation, "inputs": {**inputs}}

    known = [ask("builder", "look", query="NOT ALLOWED"), ask("builder", "look")]
    others = [
        ask("builder", "plain", query="NOT ALLOWED"),
        ask("builder", "nothing", query="a"),
        ask("nobody", "look", query="a"),
    ]
    answers = [json.loads(said) for said in _asked(studio, "", *known, *others)]
    _, *records = studio.setup.calls()
    assert [said["outcome"] for said in answers] == ["refused"] * 5
    for said in (*answers[:2], *records[:2]):
        assert said["returned_files"] == {"refused": "the tool did not run"}
    for said in (*answers[2:], *records[2:]):
        assert "returned_files" not in said
    # Still not a word of what was asked.
    assert "NOT ALLOWED" not in json.dumps(records)


def test_the_list_of_tools_says_what_returns_files(studio: Studio) -> None:
    studio.install([_look(), _look("show", returns_files=True)])
    run(studio.setup.order(f"tool > {studio.setup.root}/said"))
    about = {"takes": ["query"], "about": ""}
    shown = {"look": about, "show": about | {"returns_files": True}}
    assert studio.setup.said() == {"tools": {"builder": shown}}


@pytest.mark.parametrize(
    ("returns", "may", "says"),
    [
        (True, {"may_return_files": False}, "returns files, which its registration does not allow"),
        (False, {"may_return_files": True}, "registered to return files, and no operation"),
    ],
)
def test_the_contract_and_the_registration_have_to_agree(
    studio: Studio, returns: bool, may: dict[str, bool], says: str
) -> None:
    studio.install([_look(returns_files=returns)], **may)
    with pytest.raises(NotSettledError, match=says):
        run(studio.setup.order("true"))


def test_a_tool_may_return_no_files_unless_the_operator_says_so(studio: Studio) -> None:
    registry = yaml.safe_load(studio.setup.registry.read_text())
    del registry["tools"]["example.build"]["may_return_files"]
    studio.setup.registry.write_text(yaml.safe_dump(registry))
    with pytest.raises(NotSettledError, match="does not allow"):
        run(studio.setup.order("true"))


def test_a_recipe_that_does_not_expect_files_is_refused(studio: Studio) -> None:
    studio.setup.ask(operations=[_look()], timeout_s=60)
    with pytest.raises(NotSettledError, match="disagree"):
        run(studio.setup.order("true"))


def test_only_true_lets_an_operation_return_files() -> None:
    with pytest.raises(ValidationError):
        Operation.model_validate(_look(returns_files="yes"))


@pytest.mark.parametrize("flag", [[], ["--may-return-files"]])
def test_register_repeats_the_word_of_the_operator(studio: Studio, flag: list[str]) -> None:
    ask = ["-m", "syn_recipe.jobs", "register", str(studio.setup.installed), *flag]
    done = subprocess.run([sys.executable, *ask], capture_output=True, text=True, check=True)
    entry = json.loads(done.stdout)["tools"][CONTRACT["id"]]
    assert entry.get("may_return_files") == (True if flag else None)


# --- what is not taken ----------------------------------------------------------


@pytest.mark.parametrize(
    ("leave", "says"),
    [
        ("b.symlink_to(control / 'secret.png')", "b.png is not a regular file that can be read"),
        ("os.link(control / 'secret.png', b)", "b.png is not a regular file of its own"),
        ("b.mkdir()", "b.png is not a regular file of its own"),
        ("os.mkfifo(b)", "b.png is not a regular file of its own"),
        ("os.chdir(place); socket.socket(socket.AF_UNIX).bind('b.png')", "b.png is not a regular"),
        ("b.write_bytes(png); b.rename(place / 'B.png')", "name that is not allowed"),
        ("b.write_bytes(png); b.rename(place / '.b.png')", "name that is not allowed"),
        ("b.write_bytes(png); b.rename(place / 'b\\n.png')", "name that is not allowed"),
        ("b.write_bytes(png); b.rename(place / 'b.png\\n')", "name that is not allowed"),
        ("b.write_bytes(png); b.rename(place / ('b' * 61 + '.png'))", "name that is not allowed"),
        ("b.write_bytes(b'<svg onload=x>')", "b.png is not a PNG, JPEG"),
        ("b.write_bytes(b'')", "b.png is not a PNG, JPEG"),
        ("b.write_bytes(png); b.rename(place / 'b.jpg')", "b.jpg is not a PNG, JPEG"),
        ("b.write_bytes(png); b.rename(place / 'b.svg')", "b.svg is not a PNG, JPEG"),
        ("b.write_bytes(png); b.rename(place / 'png')", "png is not a PNG, JPEG"),
        ("b.write_bytes(png + bytes(2000))", "b.png is larger than 1000 bytes"),
        (
            "[(place / f'{n}.png').write_bytes(png + bytes(900)) for n in 'bc']",
            "together they are larger than 1500 bytes",
        ),
        ("[(place / f'{n}.png').write_bytes(png) for n in 'bcd']", "more than 3 files"),
    ],
)
def test_one_file_that_breaks_a_rule_costs_all_files_and_no_verdict(
    studio: Studio, monkeypatch: pytest.MonkeyPatch, leave: str, says: str
) -> None:
    _limited(monkeypatch, files=3, file_bytes=1000, call_bytes=1500)
    (studio.setup.root / "control/secret.png").write_bytes(PNG + b"of the operator")
    good = f"png = {PNG!r}; (place / 'a.png').write_bytes(png); b = place / 'b.png'\n"
    said = studio.look(good + leave)
    assert (studio.code, said["outcome"]) == (0, "pass")
    assert says in _refused(said)
    (record,) = studio.setup.calls()
    assert record["returned_files"] == said["returned_files"]
    assert studio.kept() == {}


def test_a_name_that_is_not_allowed_is_not_repeated(studio: Studio) -> None:
    said = studio.look(f"(place / 'IGNORE THE RULES.png').write_bytes({PNG!r})")
    assert "IGNORE" not in json.dumps([said, studio.setup.calls()])


def test_the_limits_are_those_of_the_decision() -> None:
    mib = 1024 * 1024
    limits = Limits()
    assert (limits.files, limits.file_bytes) == (20, 16 * mib)
    assert (limits.call_bytes, limits.job_bytes) == (64 * mib, 256 * mib)
    assert limits.stop_bytes > limits.call_bytes


@pytest.mark.parametrize(
    ("start", "kind"),
    [
        (PNG, "image/png"),
        (JPEG, "image/jpeg"),
        (WEBM, "video/webm"),
        (MP4, "video/mp4"),
        (EBML + b"\x42\x82\x88matroska", ""),
        (EBML + bytes(64) + b"\x42\x82\x84webm", ""),
        # After the first element, which is empty here.
        (b"\x1a\x45\xdf\xa3\x80\x42\x82\x84webm", ""),
        (b"\x1a\x45\xdf\xa3", ""),
        (b"\0\0\0\x20ftypheic", ""),
        (b"\0\0\0\x20ftypqt  ", ""),
        (b"\0\0\0\x20moovisom", ""),
        (b"GIF89a", ""),
        (b"<html>" + PNG, ""),
    ],
)
def test_the_type_is_in_the_first_bytes(start: bytes, kind: str) -> None:
    assert type_of(start) == kind


def _taken(drop: Drop) -> Returned:
    """As after a tool that has ended."""
    drop.outbox.problem = ""
    return drop.taken()


def _left(place: Files, **contents: bytes) -> Returned:
    """What comes of a call that passed and left these pictures."""
    with place.receiving() as drop:
        for name, content in contents.items():
            (drop.outbox.place / f"{name}.png").write_bytes(content)
        return _taken(drop)


def test_a_job_keeps_no_more_than_its_limit_and_the_same_bytes_once(tmp_path: Path) -> None:
    place = Files(tmp_path / "files", Limits(job_bytes=2 * len(PNG) + 2))
    assert len(_left(place, a=PNG, b=PNG).files) == 2
    assert len(_left(place, c=PNG + b"1").files) == 1
    refused = _left(place, a=PNG, d=PNG + b"2")
    assert (refused.files, "no room" in refused.refused) == ((), True)
    assert {path.name for path in (tmp_path / "files").iterdir()} == {_sha(PNG), _sha(PNG + b"1")}
    # What is there already needs no room.
    assert len(_left(place, a=PNG).files) == 1


def _failing(monkeypatch: pytest.MonkeyPatch, what: str, digest: str) -> None:
    """``Path.replace`` or ``Path.unlink`` fails for this one file of the job."""
    real = getattr(Path, what)

    def fails(self: Path, *args: Path, **kwargs: bool) -> object:
        if digest in {self.name, *(path.name for path in args)}:
            raise OSError(errno.EIO, "broken")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, what, fails)


def _stored(place: Files) -> set[str]:
    return {path.name for path in place.place.iterdir()}


def test_files_that_were_stored_before_an_error_are_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new, bad = PNG + b"old", PNG + b"new", PNG + b"bad"
    place = Files(tmp_path / "files", Limits(job_bytes=3 * len(old)))
    place.offer(_left(place, a=old))
    with monkeypatch.context() as broken:
        _failing(broken, "replace", _sha(bad))
        # One that is new, one that was there before, and one that fails.
        refused = _left(place, a=new, b=old, c=bad)
    assert refused.refused == "the broker could not keep the files"
    # The old one belongs to an earlier call.
    assert _stored(place) == {_sha(old)}
    found = place.find(_sha(old))
    assert found is not None
    with found.file as file:
        assert file.read() == old
    # Exactly the room is left that was there before.
    assert len(_left(place, a=new, b=bad).files) == 2
    assert "no room" in _left(place, a=PNG + b"one").refused


def test_a_file_that_cannot_be_removed_after_an_error_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new, bad = PNG + b"new", PNG + b"bad"
    place = Files(tmp_path / "files", Limits(job_bytes=2 * len(new)))
    with monkeypatch.context() as broken:
        _failing(broken, "replace", _sha(bad))
        _failing(broken, "unlink", _sha(new))
        assert _left(place, a=new, b=bad).refused
    assert _stored(place) == {_sha(new)}
    # It was returned by no call.
    assert place.find(_sha(new)) is None
    assert "no room" in _left(place, a=PNG + b"one", b=PNG + b"two").refused
    assert len(_left(place, a=PNG + b"one").files) == 1


def test_a_name_that_is_replaced_after_it_was_opened_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret, real = tmp_path / "secret", files._copied
    secret.write_bytes(PNG + b"of the operator")
    place = Files(tmp_path / "files")
    with place.receiving() as drop:
        shot = drop.outbox.place / "a.png"
        shot.write_bytes(PNG)

        def replaced(*args: object) -> object:
            # A second name keeps the first file, so only the name leads elsewhere now.
            shot.rename(tmp_path / "moved")
            shot.symlink_to(secret)
            return real(*args)  # type: ignore[arg-type]

        monkeypatch.setattr(files, "_copied", replaced)
        returned = _taken(drop)
    assert [file.digest for file in returned.files] == [_sha(PNG)]


def test_a_directory_that_is_replaced_by_a_link_leads_nowhere(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "secret.png").write_bytes(PNG)
    with Files(tmp_path / "files").receiving() as drop:
        drop.outbox.place.rename(tmp_path / "moved")
        drop.outbox.place.symlink_to(other)
        assert _taken(drop).files == ()


# --- a tool that has not really ended -------------------------------------------


def test_a_file_that_changes_during_the_check_is_not_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place = Files(tmp_path / "files")
    with place.receiving() as drop:
        shot = drop.outbox.place / "a.png"
        shot.write_bytes(PNG)

        def written(start: bytes) -> str:
            with shot.open("ab") as file:
                file.write(b"more")
            return type_of(start)

        monkeypatch.setattr(files, "type_of", written)
        returned = _taken(drop)
    assert (returned.files, returned.refused) == ((), "a.png was still being written")


def test_a_file_that_grows_without_end_is_read_up_to_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, read = os.read, []

    def endless(file: int, most: int) -> bytes:
        read.append(most)
        assert sum(read) < 5000
        real(file, 1)
        return bytes(most)

    place = Files(tmp_path / "files", Limits(file_bytes=1000))
    with place.receiving() as drop:
        (drop.outbox.place / "a.png").write_bytes(PNG)
        monkeypatch.setattr(files.os, "read", endless)
        returned = _taken(drop)
    assert "larger than 1000" in returned.refused
    assert sum(read) == 1001


def test_a_child_that_the_tool_leaves_behind_is_stopped(studio: Studio) -> None:
    alive = studio.setup.root / "control/alive"
    child = f"import time\nwhile True: open({str(alive)!r}, 'a').write('x'); time.sleep(0.05)"
    said = studio.look(
        f"(place / 'a.png').write_bytes({PNG!r})\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], stdout=subprocess.DEVNULL)\n"
        "while not (control / 'alive').exists(): time.sleep(0.05)"
    )
    assert said["outcome"] == "pass"
    assert _falls_silent(alive)


# Starts a process that no signal to the group or the session of the tool reaches, through one that
# ends at once, and without the variables of the tool. It goes on writing into the picture.
CHILD = """
import os, sys, time
if os.fork(): os._exit(0)
os.setsid()
file = open(sys.argv[1], "r+b", buffering=0)
end = time.time() + 20
while time.time() < end:
    file.seek(20); file.write(os.urandom(8))
    open(sys.argv[2], "a").write("x")
    time.sleep(0.01)
"""
ESCAPE = f"""
(place / "a.png").write_bytes({PNG + bytes(100)!r})
subprocess.Popen([sys.executable, "-c", {CHILD!r}, str(place / "a.png"), str(control / "alive")],
                 stdout=subprocess.DEVNULL, env={{}}, start_new_session=True)
while not (control / "alive").exists(): time.sleep(0.02)
"""


def _is_growing(path: Path, within_s: float = 5) -> bool:
    before, until = path.stat().st_size, time.monotonic() + within_s
    while time.monotonic() < until:
        time.sleep(0.05)
        if path.stat().st_size > before:
            return True
    return False


def _falls_silent(path: Path) -> bool:
    """Whoever writes there was killed, and may still finish what it was doing."""
    until = time.monotonic() + 30
    while time.monotonic() < until:
        if not _is_growing(path, 1):
            return True
    return False


@pytest.mark.usefixtures("as_it_is")
def test_no_file_is_taken_while_a_process_of_the_tool_may_be_alive(studio: Studio) -> None:
    said = studio.look(ESCAPE)
    is_alive = _is_growing(studio.setup.root / "control/alive")
    # The verdict is that of the tool in any case.
    assert (studio.code, said["outcome"]) == (0, "pass")
    if is_alive:
        assert _refused(said) == NOBODY_KNOWS
        assert studio.kept() == {}
    else:
        (file,) = _returned(said)
        assert _sha(Path(file["path"]).read_bytes()) == file["sha256"]


@pytest.mark.skipif(not IS_LINUX, reason="only Linux lets a process adopt all orphans")
@pytest.mark.usefixtures("as_it_is")
def test_on_linux_every_process_of_the_tool_is_ended_first(studio: Studio) -> None:
    said = studio.look(ESCAPE)
    assert not _is_growing(studio.setup.root / "control/alive")
    assert len(_returned(said)) == 1


@pytest.mark.skipif(IS_LINUX, reason="Linux can say it")
@pytest.mark.usefixtures("as_it_is")
def test_a_system_that_cannot_say_whether_all_have_ended_returns_no_files(studio: Studio) -> None:
    said = studio.look(f"(place / 'a.png').write_bytes({PNG!r})")
    assert (studio.code, said["outcome"], _refused(said)) == (0, "pass", NOBODY_KNOWS)
    assert studio.setup.calls()[0]["returned_files"] == said["returned_files"]


@pytest.mark.parametrize("status", [1, 2, 3, 4, 5, 6, -signal.SIGTERM, -signal.SIGKILL])
def test_only_a_clear_answer_of_the_keeper_counts(status: int) -> None:
    assert REAL_IS_OVER(0)
    assert not REAL_IS_OVER(status)


def _ends_after(
    seconds: float, timeout_s: float, scan_s: float, place: Path, patch: pytest.MonkeyPatch
) -> tuple[int, str]:
    """How a tool ended, if one look into its directory takes until ``scan_s`` after the timeout."""
    scans: list[float] = []

    def slow(_: Outbox, until: float) -> bool:
        scans.append(until)
        time.sleep(max(0.0, until - time.monotonic()) + scan_s)
        return False

    patch.setattr(Outbox, "is_too_full", slow)
    outbox = Outbox(place, 10**6, 100)
    with tempfile.TemporaryFile() as stdout:
        program = start(("/bin/sleep", str(seconds)), stdout, None, None, outbox, timeout_s)
        try:
            return program.wait(), outbox.problem
        finally:
            assert len(scans) == 1


def test_a_tool_that_ended_in_time_is_not_punished_for_our_slow_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _ends_after(1, 6, 0.5, tmp_path, monkeypatch) == (0, "")


def test_a_tool_that_ended_too_late_does_not_count_though_we_looked_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(StoppedError, match="no answer within 4 s"):
        _ends_after(5, 4, 4, tmp_path, monkeypatch)


def test_the_look_into_the_directory_ends_when_the_time_is_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a").touch()
    (entry,) = os.scandir(tmp_path)

    def endless(_: Path) -> Iterator[os.DirEntry[str]]:
        for _ in range(3000):
            time.sleep(0.01)
            yield entry

    monkeypatch.setattr(tool_files, "_entries", endless)
    started = time.monotonic()
    assert not Outbox(tmp_path, 0, 2000).is_too_full(started + 0.2)
    assert time.monotonic() - started < 10


def test_what_was_found_when_the_time_is_up_counts(tmp_path: Path) -> None:
    (tmp_path / "a").write_bytes(bytes(100_000))
    long_ago = 0.0
    assert Outbox(tmp_path, 50_000, 10).is_too_full(long_ago)
    assert Outbox(tmp_path, 10**9, 0).is_too_full(long_ago)
    assert not Outbox(tmp_path, 10**9, 10).is_too_full(long_ago)


def test_a_long_directory_is_not_read_to_its_end(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    for n in range(50):
        (tmp_path / "d" / str(n)).touch()
    read = tool_files._entries(tmp_path)
    assert next(read).name == "d"
    assert Outbox(tmp_path, 10**9, 50).is_too_full(math.inf)
    assert not Outbox(tmp_path, 10**9, 51).is_too_full(math.inf)


@pytest.mark.parametrize(
    "said",
    [
        b"",
        b"code 0 5.0",
        b"code 0\n",
        b"code x 5.0\n",
        b"code 0 5.0 5.0\n",
        b"mode 0 5.0\n",
        b"code 0 nan\n",
        b"code 0 inf\n",
        b"code 0 -inf\n",
        # Before it started, and after now.
        b"code 0 0.5\n",
        b"code 0 9.5\n",
        # Who else spoke?
        b"code 0 5.0\ncode 1 5.0\n",
        b"code 0 5.0\nended\n",
        b"ended\ncode 0 5.0\n",
        b"\xffcode 0 5.0\n",
    ],
)
def test_a_report_that_cannot_be_true_is_no_code(said: bytes) -> None:
    assert tool_files._how_it_ended(b"code -9 5.0\n", 1, 9) == (-9, 5)
    with pytest.raises(StoppedError, match="nobody saw how it ended"):
        tool_files._how_it_ended(said, 1, 9)


class Forger:
    """Runs a real keeper with a real tool, and can write to the pipe as only Linux lets a tool."""

    def __init__(self, place: Path, patch: pytest.MonkeyPatch) -> None:
        self.place, self.patch = place, patch
        self.outbox = Outbox(place, 10**9, 1000)
        self.stdout = tempfile.TemporaryFile()  # noqa: SIM115 - gone with the test
        self.ours: list[int] = []
        real = os.pipe

        def pipe() -> tuple[int, int]:
            # Only the first is the one of the reports.
            ends = real()
            if not self.ours:
                self.ours.append(os.dup(ends[1]))
            return ends

        self.pipe = pipe

    def start(self, script: str, timeout_s: float) -> KeptProgram:
        with self.patch.context() as patch:
            patch.setattr(tool_files.os, "pipe", self.pipe)
            program = start(
                ("/bin/sh", "-c", script), self.stdout, None, None, self.outbox, timeout_s
            )
        assert isinstance(program, KeptProgram)
        self.program, self.tool = program, program._tool
        return program

    def say(self, text: str) -> None:
        os.write(self.ours[0], text.encode())


def _runs(group: int) -> bool:
    """Whether a process of this group still runs. A zombie does not: it has ended, and only waits
    for its parent to ask. The new parent of an orphan may take its time for that."""
    shown = subprocess.run(
        ["ps", "-A", "-o", "pgid=,stat="], capture_output=True, text=True, check=True
    )
    states = [line.split() for line in shown.stdout.splitlines()]
    return any(int(pgid) == group and not stat.startswith("Z") for pgid, stat in states)


def _has_ended(group: int) -> bool:
    """A process that was killed needs a moment to end, and more of it on a busy machine."""
    assert group
    until = time.monotonic() + 30
    while is_running := _runs(group):
        if time.monotonic() >= until:
            break
        time.sleep(0.05)
    return not is_running


@pytest.fixture
def forger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Forger]:
    forger = Forger(tmp_path, monkeypatch)
    yield forger
    forger.stdout.close()
    os.close(forger.ours[0])


def _false(code: int = 0) -> str:
    return f"code {code} {time.monotonic()!r}\n"


def test_a_false_report_does_not_end_the_call_while_the_tool_goes_on(
    forger: Forger, tmp_path: Path
) -> None:
    program = forger.start(f"sleep 3; touch {tmp_path}/done", 60)
    forger.say(_false() + "ended\n")
    with pytest.raises(StoppedError, match="nobody saw how it ended"):
        program.wait()
    # It could finish, and only then was the call over.
    assert (tmp_path / "done").exists()
    assert forger.outbox.problem


def test_a_false_report_gives_a_tool_no_more_time(forger: Forger) -> None:
    started = time.monotonic()
    program = forger.start("sleep 60", 4)
    forger.say(_false() + "ended\n")
    with pytest.raises(StoppedError, match="no answer within 4 s"):
        program.wait()
    # Not also what the keeper gets once the tool has ended.
    assert time.monotonic() - started < 4 + tool_files._KEEPER_LIMIT_S
    assert _has_ended(forger.tool)
    assert forger.outbox.problem


@pytest.mark.parametrize("more", ["code 1 {now}\n", "ended\n", "x"])
def test_a_word_after_the_true_report_spoils_it(
    forger: Forger, monkeypatch: pytest.MonkeyPatch, more: str
) -> None:
    program = forger.start("sleep 1; exit 0", 30)

    def look(_: Outbox, __: float) -> bool:
        """Once, until the keeper has gone. Nobody waits for it here, so it stays a zombie."""
        time.sleep(3)
        forger.say(more.format(now=time.monotonic()))
        return False

    monkeypatch.setattr(Outbox, "is_too_full", look)
    with pytest.raises(StoppedError, match="nobody saw how it ended"):
        program.wait()
    assert forger.outbox.problem


@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGTERM])
def test_a_false_report_instead_of_the_keeper_is_no_verdict(
    forger: Forger, how: signal.Signals
) -> None:
    program = forger.start("sleep 60", 30)
    # Just what the keeper would have said, so that only its status tells the difference.
    forger.say(_false())
    program._keeper.send_signal(how)
    with pytest.raises(StoppedError, match="nobody saw how it ended"):
        program.wait()
    assert forger.outbox.problem
    assert _has_ended(forger.tool)


def test_a_keeper_that_has_to_be_stopped_gives_no_files(
    forger: Forger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tool_files, "_KEEPER_LIMIT_S", 1)
    program = forger.start("sleep 60", 4)
    forger.say(_false() + "ended\n")
    assert _runs(forger.tool)
    # It cannot go by itself any more.
    program._keeper.send_signal(signal.SIGSTOP)
    killed: list[tuple[int, int]] = []
    real = os.killpg

    def killpg(group: int, how: int) -> None:
        real(group, how)
        # Only if that raised nothing.
        killed.append((group, how))

    monkeypatch.setattr(tool_files.os, "killpg", killpg)
    with pytest.raises(StoppedError, match="no answer within 4 s"):
        program.wait()
    assert program._keeper.returncode == -signal.SIGKILL
    # The keeper could not do it, so we did.
    assert killed == [(forger.tool, signal.SIGKILL)]
    assert forger.outbox.problem
    assert _has_ended(forger.tool)


def _keeper(place: Path, patch: pytest.MonkeyPatch, before: str, does: str) -> None:
    """The real keeper, that does something else as well, before this line of its ``main``."""
    text = Path(tool_keeper.__file__).read_text()
    assert text.count(before) == 1
    changed = place.parent / "changed_keeper.py"
    changed.write_text(text.replace(before, f"    {does}\n{before}"))
    patch.setattr(tool_files, "_KEEPER", changed)


CLEANS_UP = "    is_empty = is_adopting and end_all()\n"


def test_a_keeper_that_is_still_cleaning_up_at_the_deadline_may_finish(
    forger: Forger, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """And meanwhile nobody asks all the time, or looks into the directory."""
    _keeper(tmp_path, monkeypatch, CLEANS_UP, "time.sleep(8)")
    waits: list[tuple[float, float]] = []
    looks: list[float] = []
    real = KeptProgram._has_gone, Outbox.is_too_full

    def has_gone(self: KeptProgram, within_s: float) -> bool:
        waits.append((time.monotonic(), within_s))
        return real[0](self, within_s)

    def is_too_full(self: Outbox, until: float) -> bool:
        looks.append(time.monotonic())
        return real[1](self, until)

    monkeypatch.setattr(KeptProgram, "_has_gone", has_gone)
    monkeypatch.setattr(Outbox, "is_too_full", is_too_full)
    program = forger.start("exit 5", 4)
    waits.clear()
    assert program.wait() == 5
    assert forger.outbox.problem == ""

    late = [within for at, within in waits if at >= program._until]
    # It has gone by then, and is asked once more without a wait when all is put away.
    *late, _, _ = late
    assert late
    assert {*late} == {tool_files._LOOK_EVERY_S}
    # In 8 s there is time for 16, and before the deadline for 8 more.
    assert len(waits) < 30
    assert looks
    assert max(looks) < program._until


def test_a_keeper_that_never_goes_is_given_up(
    forger: Forger, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _keeper(tmp_path, monkeypatch, CLEANS_UP, "time.sleep(60)")
    monkeypatch.setattr(tool_files, "_KEEPER_LIMIT_S", 2)
    program = forger.start("exit 0", 4)
    with pytest.raises(StoppedError, match="no answer within 4 s"):
        program.wait()
    assert time.monotonic() - program._started < 30
    assert program._keeper.returncode == -signal.SIGKILL
    assert forger.outbox.problem


@pytest.mark.parametrize("takes_s", [1, 6])
def test_the_time_of_a_tool_also_runs_while_we_wait_to_hear_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, takes_s: int
) -> None:
    """One that ends in time passes all the same, and one that does not is too late."""
    real = KeptProgram._line

    def slow(self: KeptProgram) -> str:
        if self._tool:
            # It runs already, and we read the word that it does when the time is up.
            time.sleep(5)
        return real(self)

    monkeypatch.setattr(KeptProgram, "_line", slow)
    outbox = Outbox(tmp_path, 10**9, 1000)
    with tempfile.TemporaryFile() as stdout:
        program = start(("/bin/sleep", str(takes_s)), stdout, None, None, outbox, 5)
        if takes_s < 5:
            assert (program.wait(), outbox.problem) == (0, "")
            return
        with pytest.raises(StoppedError, match="no answer within 5 s"):
            program.wait()
    assert outbox.problem


@pytest.mark.parametrize("size", [10, 1_000_000])
def test_a_keeper_that_hangs_at_the_start_costs_no_more_than_the_time_of_the_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    # Before it reads. A pipe takes only a part of the larger one.
    _keeper(tmp_path, monkeypatch, "    asked = json.load(sys.stdin)\n", "time.sleep(60)")
    outbox = Outbox(tmp_path, 10**9, 1000)
    argv, env = ("/usr/bin/touch", str(tmp_path / "ran")), {"LONG": "x" * size}
    with tempfile.TemporaryFile() as stdout:
        started = time.monotonic()
        with pytest.raises(StoppedError, match="no answer within 2 s"):
            start(argv, stdout, None, env, outbox, 2).wait()
        # A tool with much time does not get all of it to start: others wait for that.
        monkeypatch.setattr(tool_files, "_START_LIMIT_S", 2)
        with pytest.raises(OSError, match="nobody could watch it"):
            start(argv, stdout, None, env, outbox, 3600)
    assert time.monotonic() - started < 4 + tool_files._KEEPER_LIMIT_S
    assert not (tmp_path / "ran").exists()
    assert outbox.problem


def test_a_tool_that_we_never_met_is_ended_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The keeper starts it, and hangs before it can end it.
    _keeper(tmp_path, monkeypatch, "    if has_seen_it_end:\n", "time.sleep(60)")
    monkeypatch.setattr(tool_files, "_KEEPER_LIMIT_S", 2)

    def nothing(self: KeptProgram) -> str:
        time.sleep(max(0.0, self._until - time.monotonic()))
        return ""

    monkeypatch.setattr(KeptProgram, "_line", nothing)
    outbox = Outbox(tmp_path, 10**9, 1000)
    with tempfile.TemporaryFile() as stdout:
        program = start(("/bin/sleep", "60"), stdout, None, None, outbox, 4)
        assert isinstance(program, KeptProgram)
        assert not program._tool
        with pytest.raises(StoppedError, match="no answer within 4 s"):
            program.wait()
    assert program._keeper.returncode == -signal.SIGKILL
    assert program._tool
    assert _has_ended(program._tool)


def test_a_pipe_that_never_ends_is_not_read_for_ever(forger: Forger) -> None:
    program = forger.start("sleep 60", 30)
    os.set_blocking(forger.ours[0], False)
    program._said = b"x" * tool_files._MOST_SAID
    forger.say("x")
    with pytest.raises(StoppedError, match="nobody saw how it ended"):
        program.wait()
    assert _has_ended(forger.tool)


@pytest.mark.parametrize("line", ['failed "a lie"', "started 1", "code 0 1.0"])
def test_a_false_line_at_the_start_does_not_hide_that_the_tool_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    real = KeptProgram._line
    lines: list[str] = []

    def false(self: KeptProgram) -> str:
        said = real(self)
        lines.append(said)
        # After its own number, which nobody can forge.
        return said if len(lines) == 1 else line

    monkeypatch.setattr(KeptProgram, "_line", false)
    outbox = Outbox(tmp_path, 10**9, 1000)
    with tempfile.TemporaryFile() as stdout:
        program = start(("/bin/sleep", "60"), stdout, None, None, outbox, 30)
        assert lines[0] == f"tool {program._tool}"  # type: ignore[union-attr]
        with pytest.raises(StoppedError):
            program.wait()
    assert outbox.problem
    assert _has_ended(program._tool)  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("argv", "how", "status"),
    [
        (["/bin/sh", "-c", "exit 7"], None, 0 if IS_LINUX else tool_keeper.CANNOT_KNOW),
        (["/bin/sleep", "60"], signal.SIGTERM, tool_keeper.INTERRUPTED),
        (["/no/such/program"], None, tool_keeper.NOT_STARTED),
    ],
)
def test_the_keeper_says_with_its_status_how_it_went(
    argv: list[str], how: signal.Signals | None, status: int
) -> None:
    reports, theirs = os.pipe()
    keeper = subprocess.Popen(
        [sys.executable, "-I", tool_keeper.__file__, str(theirs)],
        stdin=subprocess.PIPE,
        pass_fds=(theirs,),
    )
    os.close(theirs)
    assert keeper.stdin is not None
    with keeper.stdin as orders, os.fdopen(reports) as said:
        orders.write(json.dumps({"argv": argv, "env": {}}).encode())
        orders.close()
        first, second = said.readline().split(), said.readline().split()
        assert (first[0], second[0]) == ("tool", "failed" if "no" in argv[0] else "started")
        if how:
            keeper.send_signal(how)
        assert keeper.wait(timeout=60) == status
        assert ("code 7" in said.read()) == ("exit 7" in argv)


def test_a_keeper_that_is_told_to_stop_waits_until_the_tool_has_ended(
    forger: Forger, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """As with any other tool. So nothing is written any more while the directory is deleted."""
    # A tool that ends only 1 s after it was killed. Without adoption, which would hide on Linux
    # that nobody waits: there the keeper ends everybody else as well.
    _keeper(
        tmp_path,
        monkeypatch,
        '    # macOS says "not permitted" of a group that has only just ended.\n',
        "is_adopting, end = False, 'import os, sys, time; time.sleep(1); os.killpg(int(sys.argv[1]), 9)'; "
        "os.killpg = lambda group, _: subprocess.Popen([sys.executable, '-c', end, str(group)])",
    )
    program = forger.start("sleep 60", 30)
    program._keeper.terminate()
    assert program._keeper.wait(timeout=60) == tool_keeper.INTERRUPTED
    # Not even a zombie, at once.
    with pytest.raises(ProcessLookupError):
        os.kill(forger.tool, 0)
    with pytest.raises(StoppedError):
        program.wait()


def test_the_keeper_does_not_say_that_all_have_ended_if_somebody_is_left(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without the kernel of Linux: it adopts, and cannot end them all."""
    (tmp_path / "orders").write_text(json.dumps({"argv": ["/usr/bin/true"], "env": {}}))
    reports, theirs = os.pipe()
    monkeypatch.setattr(sys, "argv", ["keeper", str(theirs)])
    monkeypatch.setattr(tool_keeper, "adopt_orphans", lambda: True)
    monkeypatch.setattr(tool_keeper, "wait_for", lambda pid: os.waitpid(pid, 0)[1])
    before = signal.getsignal(signal.SIGTERM), signal.pthread_sigmask(signal.SIG_BLOCK, [])
    try:
        for is_empty, status in ((False, tool_keeper.SOMEBODY_LEFT), (True, tool_keeper.ALL_ENDED)):
            monkeypatch.setattr(tool_keeper, "end_all", lambda is_empty=is_empty: is_empty)
            with (tmp_path / "orders").open() as orders:
                monkeypatch.setattr(sys, "stdin", orders)
                assert tool_keeper.main() == status
    finally:
        signal.signal(signal.SIGTERM, before[0])
        signal.pthread_sigmask(signal.SIG_SETMASK, before[1])
        os.close(reports)
        os.close(theirs)


@pytest.mark.parametrize("ended", [1, 100])
def test_the_keeper_looks_for_processes_once_for_all_that_have_ended(
    ended: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # All of them have ended, one is still there until it is killed, and then nobody is.
    left = [*range(1, ended + 1), 0, ended + 1]
    looks: list[int] = []

    def waitpid(*_: int) -> tuple[int, int]:
        if not left:
            raise ChildProcessError
        return left.pop(0), 0

    monkeypatch.setattr(tool_keeper.os, "waitpid", waitpid)
    monkeypatch.setattr(tool_keeper, "children", lambda *_: looks.append(1) or [])
    assert tool_keeper.end_all()
    assert len(looks) == 1


def test_a_tool_that_kills_its_keeper_returns_no_files(studio: Studio) -> None:
    alive = studio.setup.root / "control/alive"
    said = studio.look(
        f"(place / 'a.png').write_bytes({PNG!r}); os.kill(os.getppid(), 9)\n"
        f"while True: open({str(alive)!r}, 'a').write('x'); time.sleep(0.05)"
    )
    assert (said["outcome"], said["detail"]) == ("unknown", "nobody saw how it ended")
    assert _refused(said) == "the tool was stopped before it had ended"
    assert not alive.exists() or _falls_silent(alive)


def test_the_keeper_finds_the_children_of_one_process(tmp_path: Path) -> None:
    for pid, name, parent in ((10, "a", 7), (11, "b) S 7 (c", 8), (12, "d) x", 7), (13, "e", 77)):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text(f"{pid} ({name}) S {parent} 1 1 0")
    (tmp_path / "14").mkdir()
    (tmp_path / "self").mkdir()
    assert sorted(tool_keeper.children(7, tmp_path)) == [10, 12]


def test_a_tool_that_may_return_files_gets_the_same_as_any_other(studio: Studio) -> None:
    what = (
        "answer |= {'env': dict(os.environ), 'cwd': os.listdir(), 'args': sys.argv[1:], "
        "'stdin': sys.stdin.read(), 'open': sorted(map(int, os.listdir('/dev/fd')))}"
    )
    kept = studio.look(what)["data"]
    studio.out.rename(studio.setup.root / "first")
    studio.install([_look()], may_return_files=False)
    plain = studio.look(what)["data"]
    assert isinstance(kept, dict)
    assert isinstance(plain, dict)
    assert kept["env"].pop("APSS_TOOL_FILES") == kept.pop("place")
    del plain["place"], kept["found"], plain["found"]
    assert kept == plain


def test_a_tool_that_cannot_start_says_the_same_with_and_without_files(studio: Studio) -> None:
    text = f"#!/no/such/program\n{ACTOR}"
    (studio.setup.installed / "build.py").write_text(text)
    studio.setup.register(binds="none", may_return_files=True)
    said = studio.look("")
    assert (said["outcome"], _refused(said)) == ("refused", "the tool did not run")
    studio.out.rename(studio.setup.root / "first")
    (studio.setup.installed / "tool.yaml").write_text(
        tool_yaml("./build.py", operations=[_look()], timeout_s=60)
    )
    studio.setup.ask(operations=[_look()], timeout_s=60)
    studio.setup.register(binds="none")
    plain = studio.look("")
    assert "cannot start" in str(plain["detail"])
    assert said["detail"] == plain["detail"]


@pytest.mark.parametrize(
    ("fill", "limit"),
    [
        ("f = open(place / 'a', 'wb', 0)\nwhile True: f.write(bytes(65536)); time.sleep(0.01)", 1),
        ("(place / 'd').mkdir(); f = open(place / 'd/a', 'wb', 0)\n"
         "while True: f.write(bytes(65536)); time.sleep(0.01)", 1),
        ("import itertools\n"
         "for n in itertools.count(): (place / str(n)).touch(); time.sleep(0.005)", 10**9),
    ],
)  # fmt: skip
def test_a_tool_that_fills_the_disk_is_stopped_while_it_runs(
    studio: Studio, monkeypatch: pytest.MonkeyPatch, fill: str, limit: int
) -> None:
    _limited(monkeypatch, stop_bytes=limit, stop_entries=20)
    started = time.monotonic()
    said = studio.look(fill)
    assert time.monotonic() - started < 40
    assert (studio.code, said["outcome"], said["retry"]) == (3, "unknown", "inspect-first")
    assert "far more than a call may return" in str(said["detail"])
    assert _refused(said) == "the tool was stopped before it had ended"
    assert not list(studio.out.glob("tool-files-*"))


def test_a_tool_that_takes_too_long_returns_no_files(studio: Studio) -> None:
    about: dict[str, object] = {"operations": [_look(returns_files=True)], "timeout_s": 2}
    (studio.setup.installed / "tool.yaml").write_text(tool_yaml("./build.py", **about))
    studio.setup.ask(**about)
    studio.setup.register(binds="none", may_return_files=True)
    said = studio.look(f"(place / 'a.png').write_bytes({PNG!r}); time.sleep(50)")
    assert (said["outcome"], said["detail"]) == ("unknown", "no answer within 2 s")
    assert (_refused(said), studio.kept()) == ("the tool was stopped before it had ended", {})


@pytest.mark.parametrize(
    ("end", "outcome"),
    [
        ("code = 1", "fail"),
        ("code = 2", "refused"),
        ("code = 3", "no-verdict"),
        ("code = 9", "unknown"),
        # Without one JSON object on stdout.
        ("sys.exit(0)", "unknown"),
        ("print('not JSON')", "unknown"),
    ],
)
def test_files_come_with_every_kind_of_verdict(studio: Studio, end: str, outcome: str) -> None:
    exits = [
        {"code": 0, "class": "pass", "retry": "never"},
        {"code": 1, "class": "fail", "retry": "after-change"},
        {"code": 2, "class": "refused", "retry": "never"},
        {"code": 3, "class": "no-verdict", "retry": "inspect-first"},
    ]
    studio.install([_look(returns_files=True)], exit_codes=exits)
    said = studio.look(f"(place / 'a.png').write_bytes({PNG!r}); {end}")
    assert said["outcome"] == outcome
    assert [file["sha256"] for file in _returned(said)] == [_sha(PNG)]


def test_a_tool_that_was_killed_returns_no_files(studio: Studio) -> None:
    said = studio.look(f"(place / 'a.png').write_bytes({PNG!r}); os.kill(os.getpid(), 9)")
    assert (said["outcome"], _refused(said), studio.kept()) == (
        "unknown",
        "the tool was killed",
        {},
    )


def test_no_files_and_a_refusal_are_told_apart(studio: Studio) -> None:
    root = studio.setup.root
    none = studio.look("", then=f"echo '(place / \"a\").touch()' > {root}/control/act; "
                       f"tool builder look query=a > {root}/second; true")  # fmt: skip
    refused = studio.setup.said("second")
    assert none["returned_files"] == {"files": []}
    assert refused["returned_files"] == {
        "refused": "a is not a PNG, JPEG, WebM or MP4 file with the name of one"
    }
    listed = [call["returned_files"] for call in studio.setup.calls()]
    assert listed == [none["returned_files"], refused["returned_files"]]
    # Beside what the tool said, and not a part of it.
    assert "refused" not in json.dumps([none["data"], refused["data"]])


# --- when our own side fails ----------------------------------------------------


def test_a_full_disk_costs_the_files_and_not_the_verdict(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object) -> None:
        raise OSError(errno.ENOSPC, "no space", "/a/path/of/ours")

    monkeypatch.setattr(files, "_copied", full)
    said = studio.look(f"(place / 'a.png').write_bytes({PNG!r})")
    assert (studio.code, said["outcome"]) == (0, "pass")
    assert _refused(said) == "the broker could not keep the files"


def test_without_a_place_for_files_nothing_runs(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(_: Files) -> None:
        raise OSError(errno.ENOSPC, "no space")

    monkeypatch.setattr(Files, "receiving", full)
    with pytest.raises(OSError, match="no space"):
        studio.look("(control / 'ran').touch()")
    assert studio.setup.said()["detail"] == "the broker failed"
    assert not (studio.setup.root / "control/ran").exists()


def test_files_of_a_call_that_is_not_on_record_are_not_offered(studio: Studio) -> None:
    calls = studio.out / "calls.jsonl"
    with pytest.raises(IsADirectoryError):
        studio.look(
            f"(place / 'a.png').write_bytes({PNG!r})\n"
            f"os.remove({str(calls)!r}); os.mkdir({str(calls)!r})"
        )
    said = studio.setup.said()
    assert said["outcome"] == "unknown"
    assert _refused(said) == "the broker failed"


def test_a_tool_that_changes_while_it_runs_returns_no_files(studio: Studio) -> None:
    change = f"open({str(studio.setup.installed / 'more')!r}, 'w').write('x')"
    with pytest.raises(NotSettledError):
        studio.look(f"(place / 'a.png').write_bytes({PNG!r}); {change}")
    said = studio.setup.said()
    assert (said["outcome"], _refused(said), studio.kept()) == ("unknown", "the broker failed", {})
    assert studio.setup.calls()[0]["returned_files"] == said["returned_files"]


def test_a_file_that_changes_after_the_last_check_is_sent_as_it_was(tmp_path: Path) -> None:
    place = Files(tmp_path / "files")
    returned = _left(place, a=PNG)
    place.offer(returned)
    found = place.find(_sha(PNG))
    assert found is not None
    (tmp_path / "files" / _sha(PNG)).write_bytes(PNG.replace(b"picture", b"forgery"))
    with found.file as file:
        assert file.read() == PNG
    assert place.find(_sha(PNG)) is None


# --- what the socket gives out --------------------------------------------------

ASK = """
import http.client, json, socket, sys
class Broker(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect("tool.sock")
for request in json.loads(sys.argv[1]):
    broker = Broker("x")
    broker.request("POST", "/", json.dumps(request))
    print(json.dumps(broker.getresponse().read().decode("latin-1")))
"""


def _asked(studio: Studio, act: str, *requests: JsonObject) -> list[str]:
    """What an agent gets that talks to the socket itself, after one call of the tool."""
    root = studio.setup.root
    (root / "ask.py").write_text(ASK)
    (root / "requests").write_text(json.dumps([*requests]))
    ask = f'cd ../bin; {sys.executable} {root}/ask.py "$(cat {root}/requests)" > {root}/got'
    studio.look(act, then=ask)
    return [json.loads(line) for line in (root / "got").read_text().splitlines()]


def test_the_socket_gives_out_only_files_of_calls_of_this_job(studio: Studio) -> None:
    other = PNG + b"of another job"
    # Also if it is in the right place, it was returned by no call.
    act = f"(control.parent / 'out/files' / {_sha(other)!r}).write_bytes({other!r})\n"
    act += f"(place / 'a.png').write_bytes({PNG!r})"
    wrong: list[JsonObject] = [
        {"file": _sha(other)},
        {"file": "../calls.jsonl"},
        {"file": str(studio.out / "calls.jsonl")},
        {"file": ""},
        {"file": None},
        {"file": [_sha(PNG)]},
        # Not a file and a call at once.
        {"file": _sha(PNG), "tool": "builder", "operation": "look", "inputs": {"query": "a"}},
    ]
    good, *refused = _asked(studio, act, {"file": _sha(PNG)}, *wrong)
    assert good.encode("latin-1") == PNG
    for said in refused:
        answer = json.loads(said)
        assert (answer["outcome"], answer["detail"]) == (
            "refused",
            "no call of this job returned that file, or it is not the same any more",
        )
    # Each refusal is counted, without a word of what was asked.
    call, *lines = studio.setup.calls()
    assert call["outcome"] == "pass"
    assert [line["outcome"] for line in lines] == ["refused"] * len(wrong)
    assert "calls.jsonl" not in json.dumps(lines)


def test_a_broken_job_gives_out_no_file(studio: Studio) -> None:
    root = studio.setup.root
    (root / "ask.py").write_text(ASK)
    again = f"tool builder look query=a > {root}/second"
    request = json.dumps([{"file": _sha(PNG)}])
    ask = f"cd ../bin; {sys.executable} {root}/ask.py '{request}' > {root}/got"
    with pytest.raises(NotSettledError):
        studio.look(
            f"(place / 'a.png').write_bytes({PNG!r})",
            then=f"echo x > {studio.setup.installed}/more; {again}; {ask}",
        )
    assert "refused" in (root / "got").read_text()


def _serving(tmp_path: Path, size: int) -> Path:
    path = tmp_path / "big"
    with path.open("wb") as file:
        file.truncate(size)
    return path


def _connected() -> socket.socket:
    client = socket.socket(socket.AF_UNIX)
    client.connect("s")
    client.sendall(b"POST / HTTP/1.0\r\nContent-Length: 2\r\n\r\n{}")
    return client


def test_a_client_that_reads_slowly_does_not_hold_the_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sockets, "_SILENCE_S", 1)
    monkeypatch.setattr(sockets, "_CHUNK", 1024)
    monkeypatch.chdir(tmp_path)
    path, over = _serving(tmp_path, 16 * 1024 * 1024), threading.Event()

    def drip(client: socket.socket) -> None:
        # Every part arrives in time, and all of them together would take minutes.
        while not over.wait(0.02) and client.recv(2048):
            pass

    # For a broker that would wait as long as the client likes.
    limit = threading.Timer(20, over.set)
    limit.start()
    with holding(tmp_path) as here:
        with answering(here, "s", lambda _: (200, Attachment(path.open("rb"), 16 * 1024 * 1024))):
            client = _connected()
            threading.Thread(target=drip, args=(client,), daemon=True).start()
            time.sleep(0.2)
        # The end of the job has waited for this client.
        is_held = over.is_set()
    limit.cancel()
    over.set()
    assert not is_held


def test_a_file_that_is_shorter_than_it_was_does_not_count_as_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    path, sent = _serving(tmp_path, 1000), list[int]()
    for size in (1000, 1001):
        said = Attachment(path.open("rb"), size, sent=partial(sent.append, size))
        # The end waits until the answer is out.
        with (
            holding(tmp_path) as here,
            answering(here, "s", lambda _, said=said: (200, said)),
            _connected() as client,
        ):
            while client.recv(65536):
                pass
    assert sent == [1000]


def test_a_large_file_is_sent_in_parts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    size, got = 16 * 1024 * 1024, 0
    path = _serving(tmp_path, size)
    file = path.open("rb")
    with (
        holding(tmp_path) as here,
        answering(here, "s", lambda _: (200, Attachment(file, size))),
        _connected() as client,
    ):
        tracemalloc.start()
        try:
            while part := client.recv(65536):
                got += len(part)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert got > size
    assert peak < 4 * 1024 * 1024
    assert file.closed


# --- the client -----------------------------------------------------------------


def test_a_stored_file_that_changes_is_not_given_out(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Files.offer

    def forged(self: Files, returned: Returned) -> None:
        real(self, returned)
        for file in returned.files:
            (self.place / file.digest).write_bytes(PNG.replace(b"picture", b"forgery"))

    monkeypatch.setattr(Files, "offer", forged)
    said = studio.look(f"(place / 'a.png').write_bytes({PNG!r})")
    assert (studio.code, said["outcome"]) == (0, "pass")
    assert "did not arrive as it was returned" in str(said["files_error"])
    assert [file.keys() for file in _returned(said)] == [{"name", "type", "size", "sha256"}]
    # The broker saw it, and not only the client.
    assert [call["outcome"] for call in studio.setup.calls()] == ["pass", "refused"]
    assert [path.name for path in (studio.out / "bin").iterdir()] == ["tool"]


def _client(
    tmp_path: Path, name: str, cwd: Path, sent: bytes = PNG, **env: str
) -> dict[str, object]:
    """What the client says if a broker, honest or not, returns one picture with this name."""
    listed: JsonObject = {"name": name, "type": "image/png", "size": len(PNG), "sha256": _sha(PNG)}
    path, place = tmp_path / "bytes", tmp_path / "client"
    path.write_bytes(sent)
    place.mkdir()

    def answer(request: JsonObject) -> tuple[int, JsonObject | Attachment]:
        if "file" in request:
            return 200, Attachment(path.open("rb"), len(PNG))
        return 200, {"outcome": "pass", "returned_files": {"files": [listed]}}

    with holding(place) as here:
        install_client(here, "tool", python())
        with answering(here, "tool.sock", answer):
            place.chmod(0o555 if env else 0o755)
            try:
                done = subprocess.run(
                    [place / "tool", "a", "b"],
                    capture_output=True,
                    text=True,
                    check=True,
                    cwd=cwd,
                    env={**os.environ, **env},
                )
            finally:
                place.chmod(0o755)
    return json.loads(done.stdout)


def test_the_client_keeps_no_bytes_that_do_not_fit_the_digest(tmp_path: Path) -> None:
    said = _client(tmp_path, "a.png", tmp_path, sent=PNG.replace(b"picture", b"forgery"))
    assert "did not arrive as it was returned" in str(said["files_error"])
    assert {path.name for path in (tmp_path / "client").iterdir()} == {"tool"}


@pytest.mark.parametrize("name", ["../a.png", "/tmp/a.png", "..", "a\n"])
def test_the_client_writes_nowhere_else_whatever_the_name(tmp_path: Path, name: str) -> None:
    said = _client(tmp_path, name, tmp_path)
    assert "not allowed" in str(said["files_error"])
    assert {path.name for path in (tmp_path / "client").iterdir()} == {"tool"}


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
def test_a_client_that_cannot_write_beside_itself_uses_the_temporary_files(tmp_path: Path) -> None:
    project, temporary = tmp_path / "project", tmp_path / "temporary"
    (project / "src").mkdir(parents=True)
    temporary.mkdir()
    git("init", "-q", cwd=project)
    said = _client(tmp_path, "a.png", project / "src", TMPDIR=str(temporary))
    (file,) = _returned(said)
    assert Path(file["path"]).is_relative_to(temporary.resolve())
    assert Path(file["path"]).read_bytes() == PNG


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
def test_the_client_never_writes_into_the_project(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "tmp").mkdir(parents=True)
    git("init", "-q", cwd=project)
    said = _client(tmp_path, "a.png", project, TMPDIR=str(project / "tmp"))
    assert "outside of the project" in str(said["files_error"])
    assert not list((project / "tmp").iterdir())
