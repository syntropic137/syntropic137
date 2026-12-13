"""End-to-end subprocess tests for bs_step.py (pass, cancel, timeout, stale-store, refusal)."""

from __future__ import annotations

import http.server
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.unit

_STEP = Path(__file__).resolve().parents[1] / "bs_step.py"
_FAKE_BS = Path(__file__).resolve().parent / "fake_bs.py"
_JOB_ID = "0123456789abcdef0123456789abcdef"


@dataclass
class FakeCoordinator:
    status: int = 200
    requests: list[tuple[str, str, str | None, str | None]] = field(default_factory=list)
    run_tags: list[str | None] = field(default_factory=list)


@pytest.fixture
def coordinator(request: pytest.FixtureRequest) -> Iterator[tuple[FakeCoordinator, int]]:
    fake = FakeCoordinator(status=getattr(request, "param", 200))

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_DELETE(self) -> None:
            fake.requests.append(
                ("DELETE", self.path, self.headers.get("Host"), self.headers.get("Authorization"))
            )
            fake.run_tags.append(self.headers.get("X-Syn-Run"))
            self.send_response(fake.status)
            self.end_headers()
            self.wfile.write(b'{"cancelled":1}')

        def log_message(self, format: str, *args: object) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield fake, port
    finally:
        httpd.shutdown()
        httpd.server_close()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat_file = Path(f"/proc/{pid}/stat")
    if stat_file.exists():
        return stat_file.read_text().rsplit(")", 1)[1].split()[0] != "Z"
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(out.stdout.strip()) and not out.stdout.strip().startswith("Z")


def _spawn(
    tmp_path: Path,
    port: int,
    mode: str,
    *,
    bs: Path = _FAKE_BS,
    timeout: float = 30.0,
    bs_args: list[str] | None = None,
    store_root: Path | None = None,
) -> tuple[subprocess.Popen[str], Path]:
    pids = tmp_path / "pids"
    env = {
        **os.environ,
        "FAKE_BS_MODE": mode,
        "FAKE_BS_PIDS": str(pids),
        "FAKE_BS_ARGV": str(tmp_path / "argv.json"),
        "BS_COORDINATOR": f"127.0.0.1:{port}",
        "BS_HOST": "build-service.tool.syn",
        "BS_AUTH": "proxy",
        "HOME": str(tmp_path),
    }
    cmd = [
        sys.executable,
        str(_STEP),
        "--bs",
        str(bs),
        "--out",
        str(tmp_path / "out"),
        "--slots-dir",
        str(tmp_path / "slots"),
        "--store-root",
        str(store_root or (tmp_path / "bs-store")),
        "--timeout",
        str(timeout),
        "--grace",
        "0.2",
        "--heartbeat",
        "0",
        "--execution-id",
        "exec-e2e",
        "--",
        *(bs_args or ["remote", "test", "AweHelm/dream-ship-os@HEAD", "dream-ship-log-safe"]),
    ]
    return subprocess.Popen(
        cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ), pids


def _result(tmp_path: Path) -> dict[str, object]:
    return json.loads((tmp_path / "out" / "bs-result.json").read_text())


def _wait_pids(path: Path) -> list[int]:
    end = time.monotonic() + 10.0
    while time.monotonic() < end:
        if path.exists() and path.read_text().strip():
            return [int(p) for p in path.read_text().split()]
        time.sleep(0.05)
    raise AssertionError("fake_bs never recorded pids")


def test_pass_writes_structured_result_copies_evidence_and_skips_delete(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    fake, port = coordinator
    proc, _ = _spawn(tmp_path, port, "pass")
    assert proc.wait(timeout=20) == 0
    res = _result(tmp_path)
    assert res["status"] == "passed"
    assert res["job_id"] == _JOB_ID
    assert (tmp_path / "out" / "job-result.json").is_file()
    assert fake.requests == []


def test_sigterm_kills_grandchild_and_cancels_remote_job(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    fake, port = coordinator
    proc, pids_file = _spawn(tmp_path, port, "hang")
    pids = _wait_pids(pids_file)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=20) == 130
    assert all(not _pid_alive(p) for p in pids)
    res = _result(tmp_path)
    assert res["status"] == "cancelled"
    assert [r[1] for r in fake.requests] == [f"/v1/jobs/{_JOB_ID}"]


@pytest.mark.parametrize("coordinator", [409], indirect=True)
def test_timeout_records_remote_still_running_on_409(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    _, port = coordinator
    proc, pids_file = _spawn(tmp_path, port, "hang", timeout=0.6)
    pids = _wait_pids(pids_file)
    assert proc.wait(timeout=20) == 124
    assert all(not _pid_alive(p) for p in pids)
    cleanup = _result(tmp_path)["cleanup"]
    assert isinstance(cleanup, dict) and cleanup["remote_cancel"] == "remote_still_running"


def test_nonzero_exit_ignores_stale_store_and_cancels_by_run_tag(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    fake, port = coordinator
    prior = tmp_path / "bs-store" / "bs" / "prior-run"
    prior.mkdir(parents=True)
    (prior / "result.json").write_text(json.dumps({"job_id": "job-old", "outcome": "PASS"}))
    bad_bs = tmp_path / "exit3-bs"
    bad_bs.write_text("#!/bin/sh\nexit 3\n")
    bad_bs.chmod(0o755)
    proc, _ = _spawn(tmp_path, port, "pass", bs=bad_bs)
    assert proc.wait(timeout=20) == 3
    res = _result(tmp_path)
    assert res["outcome"] is None
    assert fake.run_tags == [res["run_tag"]]


def test_refused_args_and_missing_binary_write_result(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    _, port = coordinator
    proc, _ = _spawn(
        tmp_path, port, "pass", bs_args=["remote", "test", "--place", "tower", "r", "p"]
    )
    assert proc.wait(timeout=20) == 2
    assert _result(tmp_path)["status"] == "refused"

    miss_dir = tmp_path / "miss"
    miss_dir.mkdir()
    proc2, _ = _spawn(miss_dir, port, "pass", bs=tmp_path / "no-such-bs")
    assert proc2.wait(timeout=20) == 1
    assert _result(miss_dir)["status"] == "infra"


def test_concurrent_same_label_steps_isolate_result_stores(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    fake, port = coordinator
    shared = tmp_path / "shared-store"
    dir_ok, dir_fail = tmp_path / "ok", tmp_path / "fail"
    dir_ok.mkdir()
    dir_fail.mkdir()
    bad_bs = tmp_path / "slow-exit3-bs"
    bad_bs.write_text("#!/bin/sh\nsleep 0.4\nexit 3\n")
    bad_bs.chmod(0o755)
    p_fail, _ = _spawn(dir_fail, port, "pass", bs=bad_bs, store_root=shared)
    p_ok, _ = _spawn(dir_ok, port, "pass", store_root=shared)
    assert p_ok.wait(timeout=20) == 0
    assert p_fail.wait(timeout=20) == 3
    res_fail = _result(dir_fail)
    assert res_fail["outcome"] is None
    assert res_fail["job_id"] is None
    assert fake.run_tags == [res_fail["run_tag"]]


def test_retry_reusing_out_clears_stale_job_evidence(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    _, port = coordinator
    p_ok, _ = _spawn(tmp_path, port, "pass")
    assert p_ok.wait(timeout=20) == 0
    assert (tmp_path / "out" / "job-result.json").is_file()
    p_infra, _ = _spawn(tmp_path, port, "pass", bs=tmp_path / "no-such-bs")
    assert p_infra.wait(timeout=20) == 1
    assert _result(tmp_path)["status"] == "infra"
    assert not (tmp_path / "out" / "job-result.json").exists()
    assert not (tmp_path / "out" / "job-tests.jsonl").exists()
