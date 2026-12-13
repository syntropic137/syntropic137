# pyright: strict
"""Process-group supervision, concurrency slots, output pumping, and heartbeats.

Owns the OS-level mechanics that prevent orphaned `bs` clients in a workspace:
flock slot caps (ceiling 2), session/process-group SIGTERM->SIGKILL teardown,
Linux ``PR_SET_PDEATHSIG`` with startup race check, output line parsing, and
periodic stderr heartbeats. Stdlib only.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Final, TextIO

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from bs_contract import RefusedArgs  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

MAX_CONCURRENT_CEILING: Final = 2
_JOB_QUEUED: Final = re.compile(
    r"^bs remote: job (?P<id>[0-9a-f]{32}) for (?P<repo>\S+)@(?P<sha>[0-9a-f]+) queued"
)
_RESULT_DIR: Final = re.compile(r"-> (?P<dir>/\S+)\s*$")


class Stop:
    """Set by a signal handler; read by slot wait and process wait loops."""

    def __init__(self) -> None:
        self.signum: int | None = None

    def __call__(self, signum: int, _frame: object) -> None:
        self.signum = signum


def _try_lock_slot(slots_dir: Path, max_concurrent: int) -> tuple[int, TextIO] | None:
    for slot in range(max_concurrent):
        handle = (slots_dir / f"slot-{slot}.lock").open("a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            continue
        return slot, handle
    return None


@contextlib.contextmanager
def acquire_slot(
    slots_dir: Path,
    max_concurrent: int,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
    poll_s: float = 0.5,
    stop: Stop | None = None,
) -> Iterator[int | None]:
    """Hold one of ``max_concurrent`` flock slots; yields None on deadline or cancellation."""
    if not 1 <= max_concurrent <= MAX_CONCURRENT_CEILING:
        raise RefusedArgs(f"--max-concurrent must be 1..{MAX_CONCURRENT_CEILING}")
    slots_dir.mkdir(parents=True, exist_ok=True)
    while True:
        if (stop is not None and stop.signum is not None) or clock() >= deadline:
            yield None
            return
        locked = _try_lock_slot(slots_dir, max_concurrent)
        if locked is not None:
            slot, handle = locked
            try:
                yield slot
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
                handle.close()
            return
        time.sleep(min(poll_s, max(0.01, deadline - clock())))


def make_parent_death_signal(parent_pid: int) -> Callable[[], None]:
    """Linux: `bs` gets SIGTERM if this supervisor dies (even SIGKILL), with startup race check."""

    def _apply() -> None:
        if not sys.platform.startswith("linux"):
            return
        import ctypes

        pr_set_pdeathsig = 1
        ctypes.CDLL(None, use_errno=True).prctl(pr_set_pdeathsig, signal.SIGTERM, 0, 0, 0)
        if os.getppid() != parent_pid:
            os._exit(128 + signal.SIGTERM)

    return _apply


def group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_group(proc: subprocess.Popen[bytes], grace_s: float) -> int:
    """SIGTERM then SIGKILL the whole group; return how many groups still answer (0 or 1)."""
    pgid = proc.pid
    for sig, wait_s in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 5.0)):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pgid, sig)
        end = time.monotonic() + wait_s
        while time.monotonic() < end:
            proc.poll()
            if not group_alive(pgid):
                return 0
            time.sleep(0.05)
    proc.poll()
    return 1 if group_alive(pgid) else 0


@dataclass
class Seen:
    """What `bs` printed that the step acts on, filled by the reader threads."""

    job_id: str | None = None
    repo: str | None = None
    sha: str | None = None
    result_dir: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def line(self, text: str) -> None:
        queued = _JOB_QUEUED.match(text)
        done = _RESULT_DIR.search(text) if text.startswith("bs: ") else None
        with self.lock:
            if queued:
                self.job_id, self.repo, self.sha = queued["id"], queued["repo"], queued["sha"]
            if done:
                self.result_dir = done["dir"]


def pump(stream: IO[bytes], sinks: Sequence[TextIO], seen: Seen) -> None:
    broken: set[int] = set()
    for raw in iter(stream.readline, b""):
        text = raw.decode("utf-8", "replace")
        seen.line(text.rstrip("\n"))
        for idx, sink in enumerate(sinks):
            if idx in broken:
                continue
            try:
                sink.write(text)
                sink.flush()
            except OSError:
                broken.add(idx)


class Heartbeat:
    """One stderr line per interval, so the exec stream carrying the step is never silent."""

    def __init__(self, label: str, interval_s: float, seen: Seen) -> None:
        self.label, self.interval_s, self.seen = label, interval_s, seen
        self.started = self.last = time.monotonic()

    def tick(self) -> None:
        now = time.monotonic()
        if self.interval_s <= 0 or now - self.last < self.interval_s:
            return
        self.last = now
        with self.seen.lock:
            job = self.seen.job_id or "-"
        print(
            f"bs_step: waiting label={self.label} job={job} elapsed={now - self.started:.0f}s",
            file=sys.stderr,
            flush=True,
        )


def spawn_with_pumps[T](
    argv: Sequence[str],
    env: Mapping[str, str],
    log: TextIO,
    seen: Seen,
    wait_fn: Callable[[subprocess.Popen[bytes]], T],
) -> T:
    """Spawn ``argv`` in a new session with stdout/stderr pumps, run ``wait_fn``, then join."""
    proc = subprocess.Popen(
        list(argv),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env),
        start_new_session=True,
        preexec_fn=make_parent_death_signal(os.getpid()),
    )
    assert proc.stdout is not None and proc.stderr is not None
    pumps = [
        threading.Thread(target=pump, args=(proc.stdout, (log, sys.stdout), seen), daemon=True),
        threading.Thread(target=pump, args=(proc.stderr, (log, sys.stderr), seen), daemon=True),
    ]
    for thread in pumps:
        thread.start()
    try:
        return wait_fn(proc)
    finally:
        if proc.poll() is None or group_alive(proc.pid):
            kill_group(proc, grace_s=1.0)
        for thread in pumps:
            thread.join(timeout=5)
