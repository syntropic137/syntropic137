"""What a tool can do to its keeper where every process can see the files of the others."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from test_job_tools import Setup
from test_tool_files import IS_LINUX, PNG, Studio, _refused

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not IS_LINUX, reason="only there can a process open the pipe of another"),
]


@pytest.mark.parametrize("how", [0, 9, 15])
def test_a_tool_cannot_speak_for_its_keeper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: int
) -> None:
    """It writes what the keeper would, and leaves it alone, kills it or tells it to stop."""
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    studio = Studio(Setup(tmp_path))
    said = studio.look(
        f"(place / 'a.png').write_bytes({PNG!r}); keeper = f'/proc/{{os.getppid()}}/fd'\n"
        "for fd in os.listdir(keeper):\n"
        "    if os.readlink(f'{keeper}/{fd}').startswith('pipe:'):\n"
        "        open(f'{keeper}/{fd}', 'w').write(f'code 0 {time.monotonic()!r}\\n')\n"
        f"os.kill(os.getppid(), {how}); time.sleep(3); (control / 'done').touch()"
    )
    assert (said["outcome"], said["detail"]) == ("unknown", "nobody saw how it ended")
    assert _refused(said) == "the tool was stopped before it had ended"
    # Without a signal it could finish. Otherwise it was ended.
    assert (tmp_path / "control/done").exists() == (how == 0)
