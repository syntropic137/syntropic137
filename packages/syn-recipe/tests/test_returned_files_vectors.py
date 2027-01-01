"""The cases of APS-V1-0005, section 5.5, with a real tool, broker and client."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from test_job_tools import Setup
from test_tool_files import Studio, _limited, _look

from syn_recipe import tool_files

if TYPE_CHECKING:
    from collections.abc import Mapping

pytestmark = pytest.mark.unit

VECTORS = json.loads((Path(__file__).parent / "fixtures/returned-files.json").read_text())
CASES = {case["name"]: case for case in VECTORS["cases"]}

# Where we refuse files that the standard lets a runtime take, and why. The standard allows a
# runtime to check more. Any other difference fails, and so does an entry that is none any more.
STRICTER: Mapping[str, str] = {}

EXITS = {"pass": 0, "fail": 1, "refused": 2, "no-verdict": 3}
# No contract here lists it.
NOT_LISTED = 9
# Enough for a tool to start and write on a busy machine.
SHORT_S = 5

LEAVE = """
for entry in {entries!r}:
    path = place / entry["name"]
    if entry["kind"] == "file":
        path.write_bytes(bytes.fromhex(entry["hex"]))
        for n in range(1, entry.get("hard_links", 1)):
            os.link(path, control / f"link-{{n}}")
    elif entry["kind"] == "symlink":
        path.symlink_to(entry["target"])
    elif entry["kind"] == "directory":
        path.mkdir()
    elif entry["kind"] == "fifo":
        os.mkfifo(path)
    else:
        raise ValueError(entry["kind"])
(control / "written").touch()
"""
ENDS = {"exited": "", "timed-out": "time.sleep(60)", "killed": "os.kill(os.getpid(), 9)"}
SAYS = {"json": "", "unreadable": "print('not JSON'); sys.exit(code)"}


def test_the_vectors_are_those_that_this_test_knows() -> None:
    assert VECTORS["schema"] == "apss.returned-files-vectors/v1"
    assert len(CASES) == len(VECTORS["cases"]) > 0
    assert STRICTER.keys() <= CASES.keys()


@pytest.mark.parametrize("name", CASES)
def test_the_outcome_is_that_of_the_standard(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case: dict[str, Any] = CASES[name]
    control = tmp_path / "control"
    control.mkdir()
    monkeypatch.setenv("CONTROL", str(control))
    _limited(monkeypatch, **VECTORS["limits"])
    # What the keeper finds out is tested in test_tool_files.py. Here the case says it.
    monkeypatch.setattr(tool_files, "_is_over", lambda _: case["all_writers_ended"])
    studio = Studio(Setup(tmp_path))
    studio.install(
        [_look(returns_files=True)],
        exit_codes=[{"code": c, "class": k, "retry": "never"} for k, c in EXITS.items()],
        timeout_s=SHORT_S if case["ended"] == "timed-out" else 60,
    )
    code = EXITS.get(case["class"], NOT_LISTED)
    said = studio.look(
        f"{LEAVE.format(entries=case['entries'])}\ncode = {code}\n"
        f"{ENDS[case['ended']]}\n{SAYS[case['stdout']]}"
    )
    # Or the tool failed, and the case shows nothing.
    assert (control / "written").exists()
    if case["stdout"] == "json":
        assert said["outcome"] == case["class"]

    outcome = said["returned_files"]
    assert isinstance(outcome, dict)
    (record,) = studio.setup.calls()
    if name in STRICTER or case.get("refused"):
        assert [*outcome] == ["refused"]
        assert outcome["refused"]
        assert record["returned_files"] == outcome
        assert not studio.kept()
        assert name not in STRICTER or "files" in case, "this is no difference any more"
        return
    # The agent also gets a path, which is of the client and not of the outcome.
    for file, wanted in zip(outcome["files"], case["files"], strict=True):
        content = Path(file.pop("path")).read_bytes()
        assert content == studio.kept()[wanted["sha256"]]
    assert outcome == {"files": case["files"]}
    assert record["returned_files"] == outcome
