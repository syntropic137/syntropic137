"""Files that a tool hands to the agent: a real tool process, broker socket and client."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import socket
import subprocess
import sys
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

from syn_recipe.evals import sockets
from syn_recipe.evals.sandbox import python
from syn_recipe.evals.sockets import Attachment, answering, holding, install_client
from syn_recipe.evals.trees import git
from syn_recipe.jobs import broker, files
from syn_recipe.jobs.files import Files, Limits, type_of
from syn_recipe.jobs.live import opened
from syn_recipe.jobs.registry import NotSettledError
from syn_recipe.jobs.run import run
from syn_recipe.loader import RecipeError, load_tool
from syn_recipe.manifest import ExitClass, Operation
from syn_recipe.tools import call

if TYPE_CHECKING:
    from syn_recipe.jobs.files import Returned
    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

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
        self, operations: list[dict[str, object]], *, script: str = "", **registered: object
    ) -> None:
        # One second for a tool that never ends would be too short for one that starts slowly.
        about: dict[str, object] = {"operations": operations, "timeout_s": 60}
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
    listed = said["files"]
    assert isinstance(listed, list)
    assert [file["name"] for file in listed] == [*contents]
    kinds = ["image/png", "image/jpeg", "video/webm", "video/mp4", "image/jpeg"]
    assert [file["type"] for file in listed] == kinds
    workspace = studio.out / "workspace"
    for file in listed:
        path, content = Path(file.pop("path")), contents[file["name"]]
        assert path.read_bytes() == content
        assert (file["size"], file["digest"]) == (len(content), _sha(content))
        assert not path.is_relative_to(workspace)
    # The record has the same, and the job keeps the bytes under these digests.
    (record,) = studio.setup.calls()
    assert record["files"] == listed
    assert "files_refused" not in record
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
        path = Path(json.loads(done.stdout)["files"][0]["path"])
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
        assert [file["digest"] for file in said["files"]] == [_sha(PNG)]  # type: ignore[index,union-attr]
    assert bad["files"] == []
    assert "a.png is not a PNG" in str(bad["files_refused"])
    assert (done["exit_code"], done["passed"]) == (0, ["builder test core"])


def test_a_build_of_something_else_returns_no_files(studio: Studio) -> None:
    script = BUILDER.format(python="").partition("\n")[2].replace('"commit": sha', '"commit": "x"')
    leave = f"Path(os.environ['APSS_TOOL_FILES'], 'a.png').write_bytes({PNG!r})\npassed = "
    studio.install([BUILD], script=script.replace("passed = ", leave), binds="workspace-commit")
    run(studio.setup.order(f"tool builder test package=core > {studio.setup.root}/said"))
    said = studio.setup.said()
    assert (said["outcome"], said["files"], studio.kept()) == ("no-verdict", [], {})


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
    studio.act("answer['env'] = sorted(os.environ)")
    data = call(load_tool(studio.setup.installed), "look", {"query": "a"}).data
    assert "PATH" in str(data["env"])
    assert "APSS_TOOL_FILES" not in str(data["env"])


def test_a_tool_that_is_only_requests_returns_no_files(tmp_path: Path) -> None:
    operation = _look(http={"method": "GET", "path": "/{query}"}, returns_files=True)
    del operation["argv"]
    contract = {name: value for name, value in CONTRACT.items() if name != "exit_codes"}
    contract |= {
        "operations": [operation],
        "statuses": [{"status": "2xx", "class": "pass", "retry": "never"}],
        "credential": {"ref": "api", "delivery": "proxy-injected"},
    }
    text = yaml.safe_dump({"name": "t", "protocol": "http", "contract": contract})
    (tmp_path / "tool.yaml").write_text(text)
    with pytest.raises(RecipeError):
        load_tool(tmp_path)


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
    assert (studio.code, said["outcome"], said["files"]) == (0, "pass", [])
    assert says in str(said["files_refused"])
    (record,) = studio.setup.calls()
    assert (record["files"], record["files_refused"]) == ([], said["files_refused"])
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
        (b"\0\0\0\x20ftypheic", ""),
        (b"\0\0\0\x20ftypqt  ", ""),
        (b"\0\0\0\x20moovisom", ""),
        (b"GIF89a", ""),
        (b"<html>" + PNG, ""),
    ],
)
def test_the_type_is_in_the_first_bytes(start: bytes, kind: str) -> None:
    assert type_of(start) == kind


def _left(place: Files, **contents: bytes) -> Returned:
    """What comes of a call that passed and left these pictures."""
    with place.receiving() as drop:
        for name, content in contents.items():
            (drop.outbox.place / f"{name}.png").write_bytes(content)
        return drop.taken(ExitClass.PASS)


def test_a_job_keeps_no_more_than_its_limit_and_the_same_bytes_once(tmp_path: Path) -> None:
    place = Files(tmp_path / "files", Limits(job_bytes=2 * len(PNG) + 2))
    assert len(_left(place, a=PNG, b=PNG).files) == 2
    assert len(_left(place, c=PNG + b"1").files) == 1
    refused = _left(place, a=PNG, d=PNG + b"2")
    assert (refused.files, "no room" in refused.refused) == ((), True)
    assert {path.name for path in (tmp_path / "files").iterdir()} == {_sha(PNG), _sha(PNG + b"1")}
    # What is there already needs no room.
    assert len(_left(place, a=PNG).files) == 1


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
        returned = drop.taken(ExitClass.PASS)
    assert [file.digest for file in returned.files] == [_sha(PNG)]


def test_a_directory_that_is_replaced_by_a_link_leads_nowhere(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "secret.png").write_bytes(PNG)
    with Files(tmp_path / "files").receiving() as drop:
        drop.outbox.place.rename(tmp_path / "moved")
        drop.outbox.place.symlink_to(other)
        assert drop.taken(ExitClass.PASS).files == ()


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
        returned = drop.taken(ExitClass.PASS)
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
        returned = drop.taken(ExitClass.PASS)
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
    before = alive.stat().st_size
    time.sleep(0.5)
    assert alive.stat().st_size == before


def test_a_child_that_cannot_be_stopped_changes_nothing_that_was_returned(studio: Studio) -> None:
    ready, stop = (studio.setup.root / "control" / name for name in ("ready", "stop"))
    child = (
        "import os, pathlib, sys, time\nfile = open(sys.argv[1], 'r+b', buffering=0)\n"
        f"pathlib.Path({str(ready)!r}).touch()\nend = time.time() + 30\n"
        f"while time.time() < end and not pathlib.Path({str(stop)!r}).exists():\n"
        "    file.seek(20); file.write(os.urandom(8)); time.sleep(0.001)\n"
    )
    try:
        said = studio.look(
            f"(place / 'a.png').write_bytes({PNG + bytes(100)!r})\n"
            f"subprocess.Popen([sys.executable, '-c', {child!r}, str(place / 'a.png')], "
            "stdout=subprocess.DEVNULL, start_new_session=True)\n"
            "while not (control / 'ready').exists(): time.sleep(0.05)"
        )
    finally:
        stop.touch()
    # Either it was seen, or what the agent got is what is on record.
    assert said["outcome"] == "pass"
    assert "files_error" not in said
    listed = said["files"]
    assert isinstance(listed, list)
    assert listed or "still being written" in str(said["files_refused"])
    for file in listed:
        assert _sha(Path(file["path"]).read_bytes()) == file["digest"]
    for digest, content in studio.kept().items():
        assert _sha(content) == digest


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
    assert said["files"] == []
    assert not list(studio.out.glob("tool-files-*"))


def test_a_tool_that_takes_too_long_returns_no_files(studio: Studio) -> None:
    about: dict[str, object] = {"operations": [_look(returns_files=True)], "timeout_s": 2}
    (studio.setup.installed / "tool.yaml").write_text(tool_yaml("./build.py", **about))
    studio.setup.ask(**about)
    studio.setup.register(binds="none", may_return_files=True)
    said = studio.look(f"(place / 'a.png').write_bytes({PNG!r}); time.sleep(50)")
    assert (said["outcome"], said["detail"]) == ("unknown", "no answer within 2 s")
    assert (said["files"], studio.kept()) == ([], {})


@pytest.mark.parametrize("end", ["code = 9", "sys.exit(0)", "os.kill(os.getpid(), 9)"])
def test_without_a_verdict_there_are_no_files(studio: Studio, end: str) -> None:
    said = studio.look(f"(place / 'a.png').write_bytes({PNG!r}); {end}")
    assert (said["outcome"], said["files"], studio.kept()) == ("unknown", [], {})
    assert said["files_refused"] == "files come only with a pass or a fail"


# --- when our own side fails ----------------------------------------------------


def test_a_full_disk_costs_the_files_and_not_the_verdict(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object) -> None:
        raise OSError(errno.ENOSPC, "no space", "/a/path/of/ours")

    monkeypatch.setattr(files, "_copied", full)
    said = studio.look(f"(place / 'a.png').write_bytes({PNG!r})")
    assert (studio.code, said["outcome"], said["files"]) == (0, "pass", [])
    assert said["files_refused"] == "the broker could not keep the files"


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
    assert "files" not in said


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
            "no call of this job returned that file",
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


def test_bytes_that_are_not_what_was_returned_are_not_left_with_the_agent(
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
    assert "path" not in json.dumps(said["files"])
    assert [path.name for path in (studio.out / "bin").iterdir()] == ["tool"]


def _client(tmp_path: Path, name: str, cwd: Path, **env: str) -> dict[str, object]:
    """What the client says if a broker, honest or not, returns one picture with this name."""
    listed: JsonObject = {"name": name, "type": "image/png", "size": len(PNG), "digest": _sha(PNG)}
    path, place = tmp_path / "bytes", tmp_path / "client"
    path.write_bytes(PNG)
    place.mkdir()

    def answer(request: JsonObject) -> tuple[int, JsonObject | Attachment]:
        if "file" in request:
            return 200, Attachment(path.open("rb"), len(PNG))
        return 200, {"outcome": "pass", "files": [listed]}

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
    (file,) = said["files"]  # type: ignore[misc]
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
