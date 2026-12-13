"""The `bs` step's contract: off-tower only, <= 2 jobs, and nothing left behind.

The cancel and timeout tests drive the real step as a subprocess against a fake
`bs` whose grandchild ignores SIGTERM, and a fake coordinator that records the
DELETE. "Nothing left behind" is checked by pid, not inferred from exit codes.
"""

from __future__ import annotations

import fcntl
import http.server
import importlib.util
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
    from types import ModuleType

pytestmark = pytest.mark.unit

_TOOLS = Path(__file__).resolve().parents[1]
_STEP = _TOOLS / "bs_step.py"
_FAKE_BS = Path(__file__).resolve().parent / "fake_bs.py"
_JOB_ID = "0123456789abcdef0123456789abcdef"


def _load_step() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bs_step", _STEP)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["bs_step"] = module
    spec.loader.exec_module(module)
    return module


step = _load_step()


# --- the argument contract --------------------------------------------------


def test_place_not_tower_is_added_after_the_remote_op() -> None:
    args = step.enforce_contract(["remote", "test", "AweHelm/x@HEAD", "crate"])
    assert args == ["remote", "test", "--place", "not-tower", "AweHelm/x@HEAD", "crate"]


def test_bs_test_gets_place_not_tower() -> None:
    assert step.enforce_contract(["test", "crate"]) == ["test", "--place", "not-tower", "crate"]


def test_an_explicit_not_tower_is_kept_once() -> None:
    args = step.enforce_contract(["remote", "build", "--place=not-tower", "r@HEAD", "c"])
    assert args.count("--place=not-tower") == 1
    assert "--place" not in args


@pytest.mark.parametrize("place", ["tower", "any"])
def test_any_other_place_is_refused(place: str) -> None:
    with pytest.raises(step.RefusedArgs, match="refused"):
        step.enforce_contract(["remote", "test", "--place", place, "r@HEAD", "c"])


@pytest.mark.parametrize("flag", ["--where", "--store", "--coordinator", "--where=local"])
def test_flags_the_step_owns_are_refused(flag: str) -> None:
    with pytest.raises(step.RefusedArgs):
        step.enforce_contract(["test", flag, "x", "crate"])


@pytest.mark.parametrize("flag", ["--threads", "--build-under", "--shadow-of", "--source"])
def test_local_only_flags_are_refused(flag: str) -> None:
    with pytest.raises(step.RefusedArgs, match="local-only"):
        step.enforce_contract(["test", flag, "4", "crate"])


@pytest.mark.parametrize("args", [[], ["snap", "prune"], ["remote", "depinfo", "r@HEAD"]])
def test_other_commands_are_refused(args: list[str]) -> None:
    with pytest.raises(step.RefusedArgs):
        step.enforce_contract(args)


def test_run_tag_is_syn_execution_id() -> None:
    assert step.run_tag_for("exec-abc123") == "syn:exec-abc123"


@pytest.mark.parametrize("bad", ["has space", "x" * 125, "new\nline"])
def test_unprintable_or_long_execution_ids_are_refused(bad: str) -> None:
    with pytest.raises(step.RefusedArgs):
        step.run_tag_for(bad)


# --- the concurrency cap ----------------------------------------------------


def test_a_third_job_waits_while_two_hold_slots(tmp_path: Path) -> None:
    held = []
    for slot in range(2):
        handle = (tmp_path / f"slot-{slot}.lock").open("a")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append(handle)
    deadline = time.monotonic() + 0.3
    with step.acquire_slot(tmp_path, 2, deadline, poll_s=0.05) as slot:
        assert slot is None
    held[1].close()
    with step.acquire_slot(tmp_path, 2, time.monotonic() + 1, poll_s=0.05) as slot:
        assert slot == 1
    held[0].close()


@pytest.mark.parametrize("cap", [0, 3])
def test_the_cap_cannot_exceed_two(tmp_path: Path, cap: int) -> None:
    with pytest.raises(step.RefusedArgs), step.acquire_slot(tmp_path, cap, time.monotonic()):
        pass


# --- a fake coordinator -----------------------------------------------------


@dataclass
class FakeCoordinator:
    status: int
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
            body = b'{"v":1,"cancelled":1}' if self.path == "/v1/jobs" else b'{"v":1}'
            self.send_response(fake.status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake, server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers kill(0); it holds no resources and no connection.
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        return stat.read_text().split(") ", 1)[1][0] != "Z"
    probe = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return probe.stdout.strip()[:1] not in ("", "Z")


def _start_step(
    tmp_path: Path, port: int, mode: str, timeout: float, *extra: str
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
    argv = [
        sys.executable,
        str(_STEP),
        "--bs",
        str(_FAKE_BS),
        "--out",
        str(tmp_path / "out"),
        "--slots-dir",
        str(tmp_path / "slots"),
        "--store-root",
        str(tmp_path / "bs-store"),
        "--timeout",
        str(timeout),
        "--grace",
        "0.5",
        "--execution-id",
        "exec-test1",
        *extra,
        "--",
        "remote",
        "test",
        "AweHelm/dream-ship-os@HEAD",
        "dream-ship-log-safe",
    ]
    proc = subprocess.Popen(
        argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    return proc, pids


def _wait_for(path: Path, timeout: float = 10.0) -> str:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if path.exists() and path.read_text().strip():
            return path.read_text()
        time.sleep(0.05)
    raise AssertionError(f"{path} never appeared")


def _result(tmp_path: Path) -> dict[str, object]:
    return json.loads((tmp_path / "out" / "bs-result.json").read_text())


# --- lifecycle ----------------------------------------------------------------


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_cancel_kills_the_whole_group_and_cancels_the_queued_job(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int], signum: int
) -> None:
    fake, port = coordinator
    proc, pids_file = _start_step(tmp_path, port, "hang", timeout=60)
    bs_pid, grandchild = (int(p) for p in _wait_for(pids_file).split())
    time.sleep(0.3)  # let the reader see the queued line

    proc.send_signal(signum)
    proc.wait(timeout=20)

    assert proc.returncode == step.CANCELLED_EXIT
    assert not _alive(bs_pid)
    assert not _alive(grandchild), "a SIGTERM-ignoring grandchild survived the step"
    result = _result(tmp_path)
    assert result["status"] == "cancelled"
    assert result["job_id"] == _JOB_ID
    assert result["cleanup"] == {
        "process_group_killed": True,
        "survivors": 0,
        "remote_cancel": "cancelled",
        "remote_cancel_detail": '{"v":1}',
    }
    assert fake.requests == [("DELETE", f"/v1/jobs/{_JOB_ID}", "build-service.tool.syn", None)]


@pytest.mark.parametrize("coordinator", [409], indirect=True)
def test_a_timeout_reports_a_leased_job_as_still_running(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    fake, port = coordinator
    proc, pids_file = _start_step(tmp_path, port, "hang", timeout=2)
    _, grandchild = (int(p) for p in _wait_for(pids_file).split())

    proc.wait(timeout=20)

    assert proc.returncode == step.TIMED_OUT_EXIT
    assert not _alive(grandchild)
    result = _result(tmp_path)
    assert result["status"] == "timed_out"
    cleanup = result["cleanup"]
    assert isinstance(cleanup, dict)
    assert cleanup["survivors"] == 0
    assert cleanup["remote_cancel"] == "remote_still_running"
    assert len(fake.requests) == 1


def test_a_quiet_wait_still_prints_a_heartbeat(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    """A queued job prints nothing; the socket proxy cuts an exec stream silent for 10 min."""
    _, port = coordinator
    proc, _ = _start_step(tmp_path, port, "hang", 2.5, "--heartbeat", "0.5")
    _, stderr = proc.communicate(timeout=20)
    beats = [line for line in stderr.splitlines() if line.startswith("bs_step: waiting")]
    assert len(beats) >= 3, stderr
    assert f"label=bs job={_JOB_ID}" in beats[-1]


@pytest.mark.parametrize(
    ("coordinator", "outcome"), [(200, "cancelled"), (404, "no_job")], indirect=["coordinator"]
)
def test_with_no_job_id_seen_the_run_tag_cancels_whatever_bs_queued(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int], outcome: str
) -> None:
    """bs can queue a job and die before printing its id: the run tag still finds it.

    404 is a coordinator that predates cancel-by-run-tag: nothing to cancel by tag, said so.
    """
    fake, port = coordinator
    proc, pids_file = _start_step(tmp_path, port, "hang-no-job", timeout=60)
    _, grandchild = (int(p) for p in _wait_for(pids_file).split())

    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=20)

    assert not _alive(grandchild)
    cleanup = _result(tmp_path)["cleanup"]
    assert isinstance(cleanup, dict)
    assert cleanup["remote_cancel"] == outcome
    assert [r[1] for r in fake.requests] == ["/v1/jobs"]
    assert len(fake.run_tags) == 1 and fake.run_tags[0] is not None
    assert fake.run_tags[0].startswith("syn:exec-test1:")


def test_a_passing_job_writes_the_structured_result_and_sends_no_delete(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    fake, port = coordinator
    proc, _ = _start_step(tmp_path, port, "pass", timeout=60)
    proc.wait(timeout=20)

    assert proc.returncode == 0
    result = _result(tmp_path)
    assert result["status"] == "passed"
    assert result["outcome"] == "PASS"
    assert result["job_id"] == _JOB_ID
    assert result["snapshot_sha"] == "f309c6ee9ffed01fd8e3b30819177c7d520d441b"
    assert result["worker"] == "burst-test"
    assert result["counts"] == {"passed": 20, "failed": 0, "ignored": 1}
    assert result["cache_hits"] == 0
    assert isinstance(result["run_tag"], str) and result["run_tag"].startswith("syn:exec-test1:")
    assert result["log_uri"] == f"http://build-service.tool.syn/v1/jobs/{_JOB_ID}/artifacts/log"
    assert result["cleanup"] == {
        "process_group_killed": True,
        "survivors": 0,
        "remote_cancel": "not_needed",
        "remote_cancel_detail": "",
    }
    bs_argv = json.loads((tmp_path / "argv.json").read_text())
    assert bs_argv[:2] == ["remote", "test"]
    assert bs_argv[bs_argv.index("--place") + 1] == "not-tower"
    assert fake.requests == []
    # The platform refuses an empty collected file: bs's store stays outside the
    # output dir, and only its non-empty evidence is copied in.
    out = tmp_path / "out"
    assert bs_argv[bs_argv.index("--store") + 1] == str(tmp_path / "bs-store" / "bs")
    assert json.loads((out / "bs-result.json").read_text())["job_id"] == _JOB_ID
    assert all(f.stat().st_size > 0 for f in out.rglob("*") if f.is_file())
    # bs's own result survives beside the step's record instead of being overwritten by it.
    job = json.loads((out / "job-result.json").read_text())
    assert "schema" not in job and job != result
    assert (out / "job-tests.jsonl").stat().st_size > 0


def test_a_refused_argument_starts_nothing(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    _, port = coordinator
    proc, pids_file = _start_step(tmp_path, port, "hang", 60, "--max-concurrent", "3")
    proc.wait(timeout=20)
    assert proc.returncode == step.REFUSED_EXIT
    assert not pids_file.exists()


# --- the route to the build service --------------------------------------------


def test_with_no_coordinator_configured_the_adr080_connector_is_used(tmp_path: Path) -> None:
    env = step.with_connector_defaults({"PATH": "/bin"}, tmp_path)
    assert env["BS_COORDINATOR"] == "http://envoy-proxy:8081"
    assert env["BS_HOST"] == "build-service.tool.syn"
    assert env["BS_AUTH"] == "proxy"
    coordinator = step.Coordinator.from_env(env, tmp_path)
    assert (coordinator.host, coordinator.port, coordinator.bearer) == ("envoy-proxy", 8081, None)


def test_a_configured_coordinator_is_left_alone(tmp_path: Path) -> None:
    env = step.with_connector_defaults({"BS_COORDINATOR": "100.68.235.109:7878"}, tmp_path)
    assert env == {"BS_COORDINATOR": "100.68.235.109:7878"}
    (tmp_path / ".config" / "bs").mkdir(parents=True)
    (tmp_path / ".config" / "bs" / "coordinator").write_text("10.0.0.1:7878\n")
    assert step.with_connector_defaults({}, tmp_path) == {}


# --- Codex p1 regressions ----------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["remote", "test", "--place", "not-tower", "--place", "tower", "r", "p"],
        ["remote", "test", "--place", "not-tower", "--place=any", "r", "p"],
        ["remote", "test", "--place=not-tower", "--place=not-tower", "r", "p"],
        ["remote", "test", "r", "p", "--place"],
        ["test", "--threads=4", "p"],
        ["test", "--source=abc:.", "p"],
    ],
)
def test_duplicate_dangling_place_and_local_flag_equals_are_refused(args: list[str]) -> None:
    with pytest.raises(step.RefusedArgs):
        step.enforce_contract(args)


def test_cancel_while_slots_are_full_returns_cancelled_without_spawning(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    _, port = coordinator
    slots = tmp_path / "slots"
    with (
        step.acquire_slot(slots, 2, time.monotonic() + 10),
        step.acquire_slot(slots, 2, time.monotonic() + 10),
    ):
        proc, pids_file = _start_step(tmp_path, port, "hang", timeout=60)
        time.sleep(0.4)
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    assert proc.returncode == step.CANCELLED_EXIT
    assert not pids_file.exists()
    assert _result(tmp_path)["status"] == "cancelled"


def test_client_exit_after_queueing_cancels_the_remote_job(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    fake, port = coordinator
    disconnect_bs = tmp_path / "fake-disconnect-bs"
    disconnect_bs.write_text(
        f"#!/bin/sh\necho 'bs remote: job {_JOB_ID} for AweHelm/dream-ship-os@f309c6ee queued'\nexit 3\n"
    )
    disconnect_bs.chmod(0o755)
    proc = subprocess.Popen(
        [
            sys.executable,
            str(_STEP),
            "--bs",
            str(disconnect_bs),
            "--out",
            str(tmp_path / "out"),
            "--slots-dir",
            str(tmp_path / "slots"),
            "--store-root",
            str(tmp_path / "bs-store"),
            "--timeout",
            "30",
            "--execution-id",
            "exec-test1",
            "--",
            "remote",
            "test",
            "AweHelm/dream-ship-os@HEAD",
            "dream-ship-log-safe",
        ],
        env={
            **os.environ,
            "BS_COORDINATOR": f"127.0.0.1:{port}",
            "BS_HOST": "build-service.tool.syn",
            "BS_AUTH": "proxy",
            "HOME": str(tmp_path),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    proc.wait(timeout=20)
    assert proc.returncode == 3
    cleanup = _result(tmp_path)["cleanup"]
    assert isinstance(cleanup, dict) and cleanup["remote_cancel"] == "cancelled"
    assert [r[1] for r in fake.requests] == [f"/v1/jobs/{_JOB_ID}"]


def test_concurrent_steps_use_distinct_run_tags_so_cancel_never_hits_sibling(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    fake, port = coordinator
    a_dir, b_dir = tmp_path / "a", tmp_path / "b"
    a_dir.mkdir()
    b_dir.mkdir()
    proc_a, pids_a = _start_step(a_dir, port, "hang-no-id", timeout=60)
    proc_b, pids_b = _start_step(b_dir, port, "hang", timeout=60)
    _wait_for(pids_a)
    _wait_for(pids_b)
    proc_a.send_signal(signal.SIGTERM)
    proc_a.wait(timeout=20)
    proc_b.send_signal(signal.SIGTERM)
    proc_b.wait(timeout=20)
    tag_a = _result(a_dir)["run_tag"]
    tag_b = _result(b_dir)["run_tag"]
    assert isinstance(tag_a, str) and isinstance(tag_b, str)
    assert tag_a != tag_b
    assert fake.run_tags[0] == tag_a


def test_missing_executable_and_bad_coordinator_still_write_result(tmp_path: Path) -> None:
    out_missing = tmp_path / "out-missing"
    rc = step.main(
        [
            "--bs",
            str(tmp_path / "does-not-exist"),
            "--out",
            str(out_missing),
            "--slots-dir",
            str(tmp_path / "slots"),
            "--store-root",
            str(tmp_path / "store"),
            "--timeout",
            "10",
            "--execution-id",
            "exec-test1",
            "--",
            "remote",
            "test",
            "r",
            "p",
        ]
    )
    assert rc == 1
    assert json.loads((out_missing / "bs-result.json").read_text())["status"] == "infra"

    with pytest.raises(step.RefusedArgs):
        step.Coordinator.from_env({"BS_COORDINATOR": "http://127.0.0.1:notaport"}, tmp_path)


def test_place_after_double_dash_is_cargo_arg_not_bs_place() -> None:
    got = step.enforce_contract(["remote", "test", "r", "p", "--", "--place", "tower"])
    assert got == ["remote", "test", "--place", "not-tower", "r", "p", "--", "--place", "tower"]


def test_nonzero_exit_without_job_id_or_stale_prior_result_still_cancels_by_run_tag(
    tmp_path: Path, coordinator: tuple[FakeCoordinator, int]
) -> None:
    # A prior successful run left result.json in the same label store; a new run
    # exits 3 before printing a job id or writing its own result.json.
    fake, port = coordinator
    prior = tmp_path / "bs-store" / "step" / "prior-run"
    prior.mkdir(parents=True)
    (prior / "result.json").write_text(
        json.dumps({"job_id": "job-old", "outcome": "PASS", "repo": "r"})
    )
    disconnect_bs = tmp_path / "fake-no-id-bs"
    disconnect_bs.write_text("#!/bin/sh\nexit 3\n")
    disconnect_bs.chmod(0o755)
    proc = subprocess.Popen(
        [
            sys.executable,
            str(_STEP),
            "--bs",
            str(disconnect_bs),
            "--out",
            str(tmp_path / "out"),
            "--slots-dir",
            str(tmp_path / "slots"),
            "--store-root",
            str(tmp_path / "bs-store"),
            "--timeout",
            "10",
            "--execution-id",
            "exec-stale-1",
            "--",
            "remote",
            "test",
            "r",
            "p",
        ],
        env={
            **os.environ,
            "BS_COORDINATOR": f"127.0.0.1:{port}",
            "BS_HOST": "build-service.tool.syn",
            "BS_AUTH": "proxy",
            "HOME": str(tmp_path),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    proc.wait(timeout=20)
    assert proc.returncode == 3
    res = _result(tmp_path)
    assert res["outcome"] is None
    assert res["job_id"] is None
    cleanup = res["cleanup"]
    assert isinstance(cleanup, dict) and cleanup["remote_cancel"] == "cancelled"
    assert len(fake.run_tags) == 1
    assert fake.run_tags[0] == res["run_tag"]
