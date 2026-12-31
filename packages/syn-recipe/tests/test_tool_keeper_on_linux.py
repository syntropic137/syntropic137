"""What a tool can do to its keeper where every process can see the files of the others."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from test_job_tools import Setup
from test_tool_files import IS_LINUX, NOBODY_KNOWS, PNG, Studio, _refused

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not IS_LINUX, reason="only there can a process open the pipe of another"),
]


def test_a_tool_cannot_speak_for_its_keeper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    studio = Studio(Setup(tmp_path))
    said = studio.look(
        f"(place / 'a.png').write_bytes({PNG!r}); keeper = f'/proc/{{os.getppid()}}/fd'\n"
        "for fd in os.listdir(keeper):\n"
        "    if os.readlink(f'{keeper}/{fd}').startswith('pipe:'):\n"
        "        open(f'{keeper}/{fd}', 'w').write('code 0 0\\nended\\n')\n"
        "os.kill(os.getppid(), 9); time.sleep(5)"
    )
    # The false code was believed, or this shows nothing.
    assert "stdout was not one valid JSON object" in str(said["detail"])
    assert _refused(said) == NOBODY_KNOWS
