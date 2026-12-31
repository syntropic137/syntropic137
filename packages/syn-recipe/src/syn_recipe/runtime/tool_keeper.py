"""Start one tool, wait for it, and then end every process that it started.

Run by ``syn_recipe.tool_files`` with the number of a pipe, and with the command and the variables
as JSON on stdin. Standard library only, because it starts without this package.

A process can leave its group and its session, but on Linux it cannot leave the one that adopts
orphans. That is this program, and it has nothing else to do. So once it has no child any more, no
process of the tool is left. No other system offers this, and there it says that it does not know.

It writes one line for each step: ``started PID`` or ``failed WHY``, ``code N TIME``, and at the end
``ended``, ``left`` (somebody is still there) or ``unknown``.
"""

import contextlib
import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import FrameType

PR_SET_CHILD_SUBREAPER = 36
END_LIMIT_S = 10


def adopt_orphans() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    return ctypes.CDLL(None).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0


def children(parent: int, processes: Path) -> list[int]:
    found = []
    for entry in processes.iterdir():
        # A process can end while we look.
        with contextlib.suppress(OSError):
            if entry.name.isdigit():
                # The name of the program is in brackets, and may have some of its own.
                about = (entry / "stat").read_bytes().rpartition(b")")[2].split()
                if int(about[1]) == parent:
                    found.append(int(entry.name))
    return found


def end_all() -> bool:
    """Whoever is killed leaves its children to us, so this goes on until there are none."""
    until = time.monotonic() + END_LIMIT_S
    while time.monotonic() < until:
        if not any_left(until):
            return True
        for child in children(os.getpid(), Path("/proc")):
            with contextlib.suppress(OSError):
                os.kill(child, signal.SIGKILL)
        time.sleep(0.01)
    return False


def any_left(until: float) -> bool:
    """Take leave of all who have ended, at once: to look through /proc takes much longer."""
    try:
        while time.monotonic() < until and os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        return False
    return True


def wait_for(tool: int) -> int:
    while True:
        # Also orphans end here.
        child, status = os.waitpid(-1, 0)
        if child == tool:
            return os.waitstatus_to_exitcode(status)


def stop(_number: int, _frame: FrameType | None) -> None:
    raise SystemExit


def main() -> None:
    pipe = int(sys.argv[1])

    def say(line: str) -> None:
        # Nobody may be listening any more.
        with contextlib.suppress(OSError):
            os.write(pipe, f"{line}\n".encode())

    asked = json.load(sys.stdin)
    is_adopting = adopt_orphans()
    signal.signal(signal.SIGTERM, stop)
    try:
        tool = subprocess.Popen(
            asked["argv"], env=asked["env"], stdin=subprocess.DEVNULL, start_new_session=True
        )
    except OSError as err:
        say(f"failed {json.dumps(str(err))}")
        return
    try:
        say(f"started {tool.pid}")
        tool.returncode = wait_for(tool.pid)
        say(f"code {tool.returncode} {time.monotonic()!r}")
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        # macOS says "not permitted" of a group that has only just ended.
        with contextlib.suppress(OSError):
            os.killpg(tool.pid, signal.SIGKILL)
        if not is_adopting:
            say("unknown")
        elif end_all():
            say("ended")
        else:
            say("left")
            raise SystemExit(1)


if __name__ == "__main__":
    main()
