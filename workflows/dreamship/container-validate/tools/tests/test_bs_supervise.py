"""Unit tests for bs_supervise: slots, process groups, pumps, stop, and heartbeats."""

from __future__ import annotations

import fcntl
import importlib.util
import io
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

pytestmark = pytest.mark.unit

_TOOLS = Path(__file__).resolve().parents[1]


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, _TOOLS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


contract = _load("bs_contract")
sup = _load("bs_supervise")


def test_a_third_job_waits_while_two_hold_slots(tmp_path: Path) -> None:
    held = []
    for slot in range(2):
        handle = (tmp_path / f"slot-{slot}.lock").open("a")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append(handle)
    with sup.acquire_slot(tmp_path, 2, time.monotonic() + 0.25, poll_s=0.05) as slot:
        assert slot is None
    held[1].close()
    with sup.acquire_slot(tmp_path, 2, time.monotonic() + 1.0, poll_s=0.05) as slot:
        assert slot == 1
    held[0].close()


def test_acquire_slot_aborts_immediately_when_stop_is_set(tmp_path: Path) -> None:
    stop = sup.Stop()
    stop(signal.SIGTERM, None)
    with sup.acquire_slot(tmp_path, 1, time.monotonic() + 10.0, stop=stop) as slot:
        assert slot is None


@pytest.mark.parametrize("cap", [0, 3])
def test_the_cap_cannot_exceed_two(tmp_path: Path, cap: int) -> None:
    with pytest.raises(contract.RefusedArgs), sup.acquire_slot(tmp_path, cap, time.monotonic()):
        pass


def test_kill_group_terminates_sigterm_ignoring_process_group() -> None:
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
        ],
        start_new_session=True,
    )
    try:
        assert sup.group_alive(proc.pid)
        survivors = sup.kill_group(proc, grace_s=0.2)
        assert survivors == 0
        assert not sup.group_alive(proc.pid)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_seen_and_pump_parse_job_id_repo_sha_and_result_dir() -> None:
    job_id = "0123456789abcdef0123456789abcdef"
    payload = (
        f"bs remote: job {job_id} for AweHelm/dream-ship-os@f309c6ee queued\n"
        "bs: PASS -> /tmp/bs-store/run-1\n"
    ).encode()
    seen = sup.Seen()
    sink = io.StringIO()
    sup.pump(io.BytesIO(payload), (sink,), seen)
    assert (seen.job_id, seen.repo, seen.sha) == (job_id, "AweHelm/dream-ship-os", "f309c6ee")
    assert seen.result_dir == "/tmp/bs-store/run-1"
    assert job_id in sink.getvalue()


def test_heartbeat_emits_waiting_line_after_interval(capsys: pytest.CaptureFixture[str]) -> None:
    seen = sup.Seen(job_id="abc123")
    beat = sup.Heartbeat("check", interval_s=0.05, seen=seen)
    beat.tick()
    assert capsys.readouterr().err == ""
    time.sleep(0.06)
    beat.tick()
    err = capsys.readouterr().err
    assert "bs_step: waiting label=check job=abc123" in err


def test_spawn_with_pumps_captures_output_and_returns_wait_value(tmp_path: Path) -> None:
    seen = sup.Seen()
    log_path = tmp_path / "bs.log"
    with log_path.open("w") as log:
        rc = sup.spawn_with_pumps(
            [sys.executable, "-c", "print('bs: PASS -> /tmp/out1')"],
            {},
            log,
            seen,
            lambda p: p.wait(timeout=10),
        )
    assert rc == 0
    assert seen.result_dir == "/tmp/out1"
    assert "bs: PASS" in log_path.read_text()


def test_acquire_slot_refuses_when_deadline_already_expired(tmp_path: Path) -> None:
    with sup.acquire_slot(tmp_path, 1, time.monotonic() - 1.0) as slot:
        assert slot is None


def test_spawn_with_pumps_terminates_child_group_when_wait_raises(tmp_path: Path) -> None:
    captured: list[subprocess.Popen[bytes]] = []

    def _boom(proc: subprocess.Popen[bytes]) -> int:
        captured.append(proc)
        raise RuntimeError("wait boom")

    with pytest.raises(RuntimeError, match="wait boom"), (tmp_path / "bs.log").open("w") as log:
        sup.spawn_with_pumps(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            {},
            log,
            sup.Seen(),
            _boom,
        )
    assert len(captured) == 1
    assert captured[0].poll() is not None
    assert not sup.group_alive(captured[0].pid)


def test_spawn_with_pumps_reaps_surviving_descendant_on_normal_return(tmp_path: Path) -> None:
    captured: list[subprocess.Popen[bytes]] = []
    child = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])"

    def _wait(proc: subprocess.Popen[bytes]) -> int:
        captured.append(proc)
        return proc.wait(timeout=10)

    with (tmp_path / "bs.log").open("w") as log:
        rc = sup.spawn_with_pumps([sys.executable, "-c", child], {}, log, sup.Seen(), _wait)
    assert rc == 0
    assert not sup.group_alive(captured[0].pid)


def test_pump_drains_and_parses_after_sink_oserror() -> None:
    class _BrokenSink(io.StringIO):
        def write(self, s: str) -> int:
            raise OSError("disk full")

    seen = sup.Seen()
    healthy = io.StringIO()
    sup.pump(io.BytesIO(b"bs: PASS -> /tmp/after-err\n"), (_BrokenSink(), healthy), seen)
    assert seen.result_dir == "/tmp/after-err"
    assert "after-err" in healthy.getvalue()
