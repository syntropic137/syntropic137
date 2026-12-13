#!/usr/bin/env python3
# pyright: strict
"""Deterministic, 0-token `bs` step for a Syntropic137 command phase.

Runs one AweHelm build-service (`bs`) job from inside a workspace and owns its
whole lifecycle, so a cancelled or timed-out workflow never leaves a `bs`
client or a queued remote job behind (the 2026-12-09 outage: 36 orphaned
clients held bs-coord at 503 for 50 minutes).

Contract (docs/plans/20261211_dreamship-container-validation.md):

* At most ``--max-concurrent`` (ceiling 2) `bs` jobs per workspace, held as
  flock slots under ``--slots-dir``. One workspace serves one phase and phases
  run in order, so this is the per-execution cap.
* Every job runs off the tower (``--place not-tower``) and on the service
  (never ``--where local``), tagged ``X-Syn-Run: syn:<execution-id>``.
* `bs` runs in its own session (process group). On SIGTERM, SIGINT, SIGHUP or
  ``--timeout`` the whole group gets SIGTERM, then SIGKILL after ``--grace``,
  and the step verifies the group is empty. The remote job is then cancelled
  with ``DELETE /v1/jobs/<id>`` (queued or running, on a coordinator with
  AweHelm/build-service branch feat/bs-cancel-running-and-run-tag), or, when
  bs never printed its id, with ``DELETE /v1/jobs`` + ``X-Syn-Run: <run tag>``.
  An older coordinator answers 409 for a leased job: that is recorded as
  ``remote_still_running``, never hidden.
* Writes ``<out>/bs-result.json`` whatever happens, and keeps bs's own
  ``result.json`` / ``tests.jsonl`` beside it as ``job-result.json`` /
  ``job-tests.jsonl``.
* Prints a ``bs_step: waiting`` line every ``--heartbeat`` seconds while bs is
  quiet (a queued job prints nothing): a silent exec stream is cut by the
  workspace's docker socket proxy after 10 minutes, and the platform then
  reads ``docker exec``'s exit 0 as a pass.

Run it with ``exec`` (``run: exec python3 .../bs_step.py ...``) so the signal a
cancelled phase sends reaches this process and not a parent shell.

Stdlib only: the workspace image ships python3 and nothing else is assumed.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import http.client
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import IO, TYPE_CHECKING, Final, TextIO, cast
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

MAX_CONCURRENT_CEILING: Final = 2
REQUIRED_PLACE: Final = "not-tower"
RESULT_FILE: Final = "bs-result.json"
LOG_FILE: Final = "bs.log"
TIMED_OUT_EXIT: Final = 124
CANCELLED_EXIT: Final = 130
REFUSED_EXIT: Final = 2

_JOB_QUEUED: Final = re.compile(
    r"^bs remote: job (?P<id>[0-9a-f]{32}) for (?P<repo>\S+)@(?P<sha>[0-9a-f]+) queued"
)
_RESULT_DIR: Final = re.compile(r"-> (?P<dir>/\S+)\s*$")
_RUN_TAG_OK: Final = re.compile(r"^[\x21-\x7e]{1,128}$")
_REMOTE_OPS: Final = frozenset({"test", "build", "check", "clippy", "doc"})
#: `bs test` flags that only make sense running HERE, which a workspace must never do.
_LOCAL_ONLY_FLAGS: Final = frozenset({"--threads", "--build-under", "--shadow-of", "--source"})
#: Flags this step owns: it must know the store and the coordinator to clean up.
_OWNED_FLAGS: Final = frozenset({"--store", "--coordinator", "--where"})


class StepStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    REFUSED = "refused"
    INFRA = "infra"
    UNKNOWN = "unknown"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class RemoteCancel(StrEnum):
    NOT_NEEDED = "not_needed"
    NO_JOB = "no_job"
    CANCELLED = "cancelled"
    REMOTE_STILL_RUNNING = "remote_still_running"
    NOT_FOUND = "not_found"
    FAILED = "failed"


_EXIT_STATUS: Final = {
    0: StepStatus.PASSED,
    1: StepStatus.FAILED,
    2: StepStatus.REFUSED,
    3: StepStatus.INFRA,
    4: StepStatus.UNKNOWN,
}


class RefusedArgs(ValueError):
    """The `bs` arguments break the step's contract; nothing was started."""


@dataclass(frozen=True)
class Cleanup:
    process_group_killed: bool = False
    survivors: int = 0
    remote_cancel: RemoteCancel = RemoteCancel.NOT_NEEDED
    remote_cancel_detail: str = ""


@dataclass(frozen=True)
class Counts:
    passed: int = 0
    failed: int = 0
    ignored: int = 0


@dataclass(frozen=True)
class StepResult:
    schema: int
    label: str
    run_tag: str
    argv: list[str]
    status: StepStatus
    exit_code: int | None
    outcome: str | None
    job_id: str | None
    repo: str | None
    snapshot_sha: str | None
    worker: str | None
    duration_s: float
    remote_wall_secs: float | None
    cache_hits: int
    cache_why: str | None
    counts: Counts
    log_uri: str | None
    result_dir: str | None
    slot: int | None
    cleanup: Cleanup = field(default_factory=Cleanup)


# --- arguments --------------------------------------------------------------


def enforce_contract(bs_args: Sequence[str]) -> list[str]:
    """Return the `bs` argv with ``--place not-tower`` guaranteed, or refuse."""
    args = list(bs_args)
    if not args:
        raise RefusedArgs("no bs arguments after --")
    _refuse_owned_flags(args)
    return _with_place(args, _op_end(args))


def _refuse_owned_flags(args: list[str]) -> None:
    for owned in _OWNED_FLAGS:
        if owned in args or any(a.startswith(owned + "=") for a in args):
            raise RefusedArgs(f"{owned} is set by the step, not the caller")


def _op_end(args: list[str]) -> int:
    """Index just past the command words (`remote <op>` or `test`); refuses anything else."""
    if args[0] == "remote":
        if len(args) < 2 or args[1] not in _REMOTE_OPS:
            raise RefusedArgs(f"bs remote op must be one of {sorted(_REMOTE_OPS)}")
        return 2
    if args[0] == "test":
        local = sorted(
            {
                flag
                for flag in _LOCAL_ONLY_FLAGS
                if flag in args or any(a.startswith(flag + "=") for a in args)
            }
        )
        if local:
            raise RefusedArgs(f"local-only flags refused in a workspace: {local}")
        return 1
    raise RefusedArgs("only `bs remote <op>` and `bs test` run as a step")


def _check_place_value(value: str) -> None:
    if value != REQUIRED_PLACE:
        raise RefusedArgs(f"--place {value} refused: steps run --place {REQUIRED_PLACE}")


def _with_place(args: list[str], insert_at: int) -> list[str]:
    prefix = args[: args.index("--")] if "--" in args else args
    seen_place = 0
    it = iter(prefix)
    for arg in it:
        if arg == "--place":
            value = next(it, None)
            if value is None:
                raise RefusedArgs("--place requires a value")
            _check_place_value(value)
            seen_place += 1
        elif arg.startswith("--place="):
            _check_place_value(arg.split("=", 1)[1])
            seen_place += 1
    if seen_place > 1:
        raise RefusedArgs("duplicate --place flags refused")
    if seen_place == 1:
        return args
    return [*args[:insert_at], "--place", REQUIRED_PLACE, *args[insert_at:]]


def run_tag_for(execution_id: str, submission_id: str | None = None) -> str:
    tag = f"syn:{execution_id}" if submission_id is None else f"syn:{execution_id}:{submission_id}"
    if not _RUN_TAG_OK.match(tag):
        raise RefusedArgs("execution id must be printable ASCII without spaces, <= 124 chars")
    return tag


# --- concurrency slots ------------------------------------------------------


@contextlib.contextmanager
def acquire_slot(
    slots_dir: Path,
    max_concurrent: int,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
    poll_s: float = 0.5,
    stop: _Stop | None = None,
) -> Iterator[int | None]:
    """Hold one of ``max_concurrent`` flock slots; yields None on deadline or cancellation."""
    if not 1 <= max_concurrent <= MAX_CONCURRENT_CEILING:
        raise RefusedArgs(f"--max-concurrent must be 1..{MAX_CONCURRENT_CEILING}")
    slots_dir.mkdir(parents=True, exist_ok=True)
    while True:
        if stop is not None and stop.signum is not None:
            yield None
            return
        for slot in range(max_concurrent):
            handle = (slots_dir / f"slot-{slot}.lock").open("a")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                continue
            try:
                yield slot
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
                handle.close()
            return
        if (stop is not None and stop.signum is not None) or clock() >= deadline:
            yield None
            return
        time.sleep(min(poll_s, max(0.01, deadline - clock())))


# --- the coordinator, for the one call bs cannot make for us ---------------


@dataclass(frozen=True)
class Coordinator:
    """Where `bs` talks, read exactly the way `bs` reads it (build-service remote.rs `service_from`)."""

    host: str
    port: int
    host_header: str | None
    bearer: str | None

    @property
    def base_uri(self) -> str:
        name = self.host_header or f"{self.host}:{self.port}"
        return f"http://{name}"

    @classmethod
    def from_env(cls, env: Mapping[str, str], home: Path) -> Coordinator:
        cfg = _Settings(env, home / ".config" / "bs")
        host, port = _address(cfg.get("BS_COORDINATOR", "coordinator"))
        return cls(host, port, cfg.get("BS_HOST", "host") or None, cfg.bearer())

    def _delete(self, path: str, extra: Mapping[str, str], timeout_s: float) -> tuple[int, str]:
        """(HTTP status, first 512 bytes of the body); status 0 when the request never completed."""
        headers = {"Host": self.host_header or f"{self.host}:{self.port}", **extra}
        if self.bearer:
            headers["Authorization"] = f"Bearer {self.bearer}"
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout_s)
        try:
            conn.request("DELETE", path, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read(512).decode("utf-8", "replace").strip()
        except (OSError, http.client.HTTPException, ValueError) as exc:
            return 0, f"{type(exc).__name__}: {exc}"
        finally:
            conn.close()

    def cancel(self, job_id: str, timeout_s: float = 15.0) -> tuple[RemoteCancel, str]:
        status, body = self._delete(f"/v1/jobs/{job_id}", {}, timeout_s)
        if status in (200, 202, 204):
            return RemoteCancel.CANCELLED, body
        if status == 409:
            # A coordinator without running-job cancel (build-service before cancel-running).
            return RemoteCancel.REMOTE_STILL_RUNNING, body
        if status == 404:
            return RemoteCancel.NOT_FOUND, body
        return RemoteCancel.FAILED, f"HTTP {status}: {body}"

    def cancel_run(self, run_tag: str, timeout_s: float = 15.0) -> tuple[RemoteCancel, str]:
        """`DELETE /v1/jobs` + `X-Syn-Run`: every live job this caller submitted under the run tag."""
        status, body = self._delete("/v1/jobs", {"X-Syn-Run": run_tag}, timeout_s)
        if status == 200:
            return (
                RemoteCancel.CANCELLED if '"cancelled":0' not in body else RemoteCancel.NO_JOB
            ), body
        if status in (400, 404, 405):
            return RemoteCancel.NO_JOB, f"coordinator has no cancel-by-run-tag (HTTP {status})"
        return RemoteCancel.FAILED, f"HTTP {status}: {body}"


@dataclass(frozen=True)
class _Settings:
    """`$BS_*`, else the file under ~/.config/bs, exactly as `bs` resolves them."""

    env: Mapping[str, str]
    cfg: Path

    def get(self, name: str, file: str) -> str:
        return self.env.get(name, "").strip() or _read(self.cfg / file)

    def bearer(self) -> str | None:
        if (self.get("BS_AUTH", "auth") or "token") == "proxy":
            return None
        return _read(Path(self.env.get("BS_TOKEN_FILE", "") or self.cfg / "token")) or None


def _address(addr: str) -> tuple[str, int]:
    try:
        parts = urlsplit(addr if "://" in addr else f"http://{addr}")
        port = parts.port or 80
    except ValueError as exc:
        raise RefusedArgs(f"invalid coordinator URL: {addr!r}: {exc}") from exc
    if not addr or parts.hostname is None:
        raise RefusedArgs(f"no readable coordinator ($BS_COORDINATOR, ~/.config/bs): {addr!r}")
    return parts.hostname, port


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


# --- the process group ------------------------------------------------------


def _make_parent_death_signal(parent_pid: int) -> Callable[[], None]:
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
class _Seen:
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


def _pump(stream: IO[bytes], sinks: Sequence[TextIO], seen: _Seen) -> None:
    for raw in iter(stream.readline, b""):
        text = raw.decode("utf-8", "replace")
        seen.line(text.rstrip("\n"))
        for sink in sinks:
            sink.write(text)
            sink.flush()


class _Stop:
    """Set by a signal handler; read by the wait loop."""

    def __init__(self) -> None:
        self.signum: int | None = None

    def __call__(self, signum: int, _frame: object) -> None:
        self.signum = signum


# --- result.json ------------------------------------------------------------


@dataclass(frozen=True)
class _BsRecord:
    outcome: str | None = None
    job_id: str | None = None
    repo: str | None = None
    snapshot_sha: str | None = None
    worker: str | None = None
    remote_wall_secs: float | None = None
    cache_slot: str | None = None
    cache_why: str | None = None
    counts: Counts = field(default_factory=Counts)


def read_bs_record(result_dir: Path | None) -> _BsRecord:
    if result_dir is None:
        return _BsRecord()
    try:
        loaded: object = json.loads((result_dir / "result.json").read_text())
    except (OSError, ValueError):
        return _BsRecord()
    if not isinstance(loaded, dict):
        return _BsRecord()
    rec = cast("Mapping[str, object]", loaded)
    source = _obj(rec.get("source"))
    cache = _obj(rec.get("cache"))
    counts = _obj(rec.get("counts"))
    return _BsRecord(
        outcome=_str(rec.get("outcome")),
        job_id=_str(rec.get("job_id")),
        repo=_str(rec.get("repo")),
        snapshot_sha=_str(rec.get("snapshot_sha")) or _str(source.get("commit")),
        worker=_str(rec.get("worker")),
        remote_wall_secs=_num(rec.get("remote_wall_secs")),
        cache_slot=_str(cache.get("slot")),
        cache_why=_str(cache.get("why")),
        counts=Counts(
            passed=int(_num(counts.get("passed")) or 0),
            failed=int(_num(counts.get("failed")) or 0),
            ignored=int(_num(counts.get("ignored")) or 0),
        ),
    )


def _obj(value: object) -> Mapping[str, object]:
    return cast("Mapping[str, object]", value) if isinstance(value, dict) else {}


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _existing_result_dirs(store: Path) -> frozenset[Path]:
    if not store.is_dir():
        return frozenset()
    return frozenset(p for p in store.glob("*") if (p / "result.json").is_file())


def _newest_result_dir(store: Path, ignore: frozenset[Path] = frozenset()) -> Path | None:
    dirs = [p for p in store.glob("*") if p not in ignore and (p / "result.json").is_file()]
    return max(dirs, key=lambda p: p.stat().st_mtime) if dirs else None


# --- the step ---------------------------------------------------------------


@dataclass(frozen=True)
class StepConfig:
    bs: str
    bs_args: list[str]
    out: Path
    slots_dir: Path
    max_concurrent: int
    timeout_s: float
    grace_s: float
    run_tag: str
    label: str
    coordinator: Coordinator | None
    store_root: Path = Path("/workspace/.bs-store")
    heartbeat_s: float = 60.0


def _resolve_result_dir(
    seen: _Seen, store: Path | None, before_dirs: frozenset[Path] = frozenset()
) -> Path | None:
    if seen.result_dir:
        candidate = Path(seen.result_dir)
    else:
        candidate = _newest_result_dir(store, ignore=before_dirs) if store is not None else None
    if candidate is None:
        return None
    if seen.job_id is not None:
        rec = read_bs_record(candidate)
        if rec.job_id is not None and rec.job_id != seen.job_id:
            return None
    return candidate


def _interrupted_status(stop: _Stop) -> StepStatus:
    return StepStatus.CANCELLED if stop.signum is not None else StepStatus.TIMED_OUT


def _spawn_and_wait(
    cfg: StepConfig,
    argv: list[str],
    child_env: dict[str, str],
    deadline: float,
    stop: _Stop,
    seen: _Seen,
    store: Path,
    before_dirs: frozenset[Path],
    log: TextIO,
) -> tuple[StepStatus, int | None, Cleanup]:
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            start_new_session=True,
            preexec_fn=_make_parent_death_signal(os.getpid()),
        )
    except OSError as exc:
        log.write(f"bs_step: failed to spawn {cfg.bs!r}: {exc}\n")
        return (
            StepStatus.INFRA,
            None,
            Cleanup(remote_cancel=RemoteCancel.NO_JOB, remote_cancel_detail=str(exc)),
        )
    assert proc.stdout is not None and proc.stderr is not None
    pumps = [
        threading.Thread(target=_pump, args=(proc.stdout, (log, sys.stdout), seen)),
        threading.Thread(target=_pump, args=(proc.stderr, (log, sys.stderr), seen)),
    ]
    for pump in pumps:
        pump.start()
    outcome = _wait(proc, cfg, deadline, stop, seen, store, before_dirs)
    for pump in pumps:
        pump.join(timeout=5)
    return outcome


def run_step(cfg: StepConfig, env: Mapping[str, str], stop: _Stop) -> StepResult:
    started = time.monotonic()
    deadline = started + cfg.timeout_s
    cfg.out.mkdir(parents=True, exist_ok=True)
    # bs's own store (markers, empty files) stays out of artifacts/output: the
    # platform refuses an empty collected file. The step copies what matters.
    store = cfg.store_root / cfg.label
    argv = [cfg.bs, *cfg.bs_args[:1], *_store_args(cfg.bs_args, store)]
    with acquire_slot(cfg.slots_dir, cfg.max_concurrent, deadline, stop=stop) as slot:
        if slot is None or stop.signum is not None or time.monotonic() >= deadline:
            return _result(cfg, argv, _interrupted_status(stop), None, started, _Seen(), slot)
        before_dirs = _existing_result_dirs(store)
        child_env = {**env, "BS_RUN_TAG": cfg.run_tag, "BS_WHERE": "remote"}
        seen = _Seen()
        with (cfg.out / LOG_FILE).open("w") as log:
            status, exit_code, cleanup = _spawn_and_wait(
                cfg, argv, child_env, deadline, stop, seen, store, before_dirs, log
            )
        result_dir = _resolve_result_dir(seen, store, before_dirs)
        with contextlib.suppress(OSError):
            _keep_evidence(result_dir, cfg.out)
        return _result(cfg, argv, status, exit_code, started, seen, slot, cleanup, result_dir)


def _keep_evidence(result_dir: Path | None, out: Path) -> None:
    """Copy bs's non-empty result files next to bs-result.json, as ``job-*``."""
    if result_dir is None:
        return
    for name in ("result.json", "tests.jsonl"):
        src = result_dir / name
        if src.is_file() and src.stat().st_size > 0:
            (out / f"job-{name}").write_bytes(src.read_bytes())


def _store_args(bs_args: list[str], store: Path) -> list[str]:
    """``--store`` goes right after the op so the step can always find result.json."""
    head = 2 if bs_args[0] == "remote" else 1
    return [*bs_args[1:head], "--store", str(store), *bs_args[head:]]


class _Heartbeat:
    """One stderr line per interval, so the exec stream carrying the step is never silent."""

    def __init__(self, label: str, interval_s: float, seen: _Seen) -> None:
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


def _should_cancel_after_exit(
    code: int, seen: _Seen, store: Path | None, before_dirs: frozenset[Path]
) -> bool:
    if code == 0:
        return False
    return read_bs_record(_resolve_result_dir(seen, store, before_dirs)).outcome is None


def _finish_exited(
    proc: subprocess.Popen[bytes],
    cfg: StepConfig,
    seen: _Seen,
    store: Path | None,
    before_dirs: frozenset[Path],
) -> tuple[StepStatus, int | None, Cleanup]:
    code = proc.returncode
    # bs exited by itself; anything it left in its group is still ours to end.
    survivors = kill_group(proc, cfg.grace_s) if group_alive(proc.pid) else 0
    status = _EXIT_STATUS.get(code, StepStatus.FAILED)
    remote_cancel, detail = (
        _cancel_remote(cfg.coordinator, seen, cfg.run_tag)
        if _should_cancel_after_exit(code, seen, store, before_dirs)
        else (RemoteCancel.NOT_NEEDED, "")
    )
    return (
        status,
        code,
        Cleanup(
            process_group_killed=survivors == 0,
            survivors=survivors,
            remote_cancel=remote_cancel,
            remote_cancel_detail=detail,
        ),
    )


def _wait(
    proc: subprocess.Popen[bytes],
    cfg: StepConfig,
    deadline: float,
    stop: _Stop,
    seen: _Seen,
    store: Path | None = None,
    before_dirs: frozenset[Path] = frozenset(),
) -> tuple[StepStatus, int | None, Cleanup]:
    beat = _Heartbeat(cfg.label, cfg.heartbeat_s, seen)
    while proc.poll() is None:
        if stop.signum is not None or time.monotonic() >= deadline:
            break
        beat.tick()
        time.sleep(0.1)
    else:
        return _finish_exited(proc, cfg, seen, store, before_dirs)
    survivors = kill_group(proc, cfg.grace_s)
    remote, detail = _cancel_remote(cfg.coordinator, seen, cfg.run_tag)
    cleanup = Cleanup(
        process_group_killed=survivors == 0,
        survivors=survivors,
        remote_cancel=remote,
        remote_cancel_detail=detail,
    )
    return _interrupted_status(stop), None, cleanup


def _cancel_remote(
    coordinator: Coordinator | None, seen: _Seen, run_tag: str
) -> tuple[RemoteCancel, str]:
    """By job id when bs printed one; otherwise by run tag, which also catches a job queued unseen."""
    with seen.lock:
        job_id = seen.job_id
    if coordinator is None:
        return RemoteCancel.FAILED, "no coordinator configured to cancel through"
    if job_id is None:
        return coordinator.cancel_run(run_tag)
    return coordinator.cancel(job_id)


def _result(
    cfg: StepConfig,
    argv: list[str],
    status: StepStatus,
    exit_code: int | None,
    started: float,
    seen: _Seen,
    slot: int | None,
    cleanup: Cleanup | None = None,
    result_dir: Path | None = None,
) -> StepResult:
    rec = read_bs_record(result_dir)
    job_id = rec.job_id or seen.job_id
    log_uri = None
    if job_id and cfg.coordinator:
        log_uri = f"{cfg.coordinator.base_uri}/v1/jobs/{job_id}/artifacts/log"
    return StepResult(
        schema=1,
        label=cfg.label,
        run_tag=cfg.run_tag,
        argv=argv,
        status=status,
        exit_code=exit_code,
        outcome=rec.outcome,
        job_id=job_id,
        repo=rec.repo or seen.repo,
        snapshot_sha=rec.snapshot_sha or seen.sha,
        worker=rec.worker,
        duration_s=round(time.monotonic() - started, 3),
        remote_wall_secs=rec.remote_wall_secs,
        cache_hits=1 if rec.cache_slot else 0,
        cache_why=rec.cache_why,
        counts=rec.counts,
        log_uri=log_uri,
        result_dir=str(result_dir) if result_dir else None,
        slot=slot,
        cleanup=cleanup or Cleanup(),
    )


def step_exit_code(result: StepResult) -> int:
    if result.status is StepStatus.TIMED_OUT:
        return TIMED_OUT_EXIT
    if result.status is StepStatus.CANCELLED:
        return CANCELLED_EXIT
    return result.exit_code if result.exit_code is not None else 1


def write_result(out: Path, result: StepResult) -> None:
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / f".{RESULT_FILE}.tmp"
    tmp.write_text(json.dumps(asdict(result), indent=2, sort_keys=True) + "\n")
    tmp.replace(out / RESULT_FILE)


def write_refusal(out: Path, bs_args: list[str], reason: str) -> None:
    """A refused step still leaves its record: nothing ran, and why."""
    out.mkdir(parents=True, exist_ok=True)
    record = {"schema": 1, "status": StepStatus.REFUSED.value, "argv": bs_args, "reason": reason}
    (out / RESULT_FILE).write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")


#: The Syntropic137 external tool connector route to the build service (ADR-080):
#: no token in the workspace, the host-side proxy injects it.
CONNECTOR_DEFAULTS: Final = {
    "BS_COORDINATOR": "http://envoy-proxy:8081",
    "BS_HOST": "build-service.tool.syn",
    "BS_AUTH": "proxy",
}


def with_connector_defaults(env: Mapping[str, str], home: Path) -> dict[str, str]:
    """The ADR-080 route unless the deployment configured a coordinator itself."""
    configured = env.get("BS_COORDINATOR", "").strip() or _read(home / ".config/bs/coordinator")
    return dict(env) if configured else {**env, **CONNECTOR_DEFAULTS}


def default_execution_id() -> str:
    host = socket.gethostname().strip()
    return f"ws-{host}" if host else ""


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--bs", default=os.environ.get("BS_BIN", "bs"))
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--slots-dir", type=Path, default=Path("/workspace/.bs-slots"))
    p.add_argument("--store-root", type=Path, default=Path("/workspace/.bs-store"))
    p.add_argument("--max-concurrent", type=int, default=MAX_CONCURRENT_CEILING)
    p.add_argument("--timeout", type=float, required=True, help="seconds for slot wait + job")
    p.add_argument("--grace", type=float, default=10.0)
    p.add_argument(
        "--heartbeat", type=float, default=60.0, help="seconds between waiting lines; 0 = off"
    )
    p.add_argument(
        "--execution-id",
        default=os.environ.get("SYN_EXECUTION_ID", "") or default_execution_id(),
        help="defaults to $SYN_EXECUTION_ID, else ws-<workspace hostname> (a command phase "
        "is not told its execution id yet; the hostname names the workspace, which names it)",
    )
    p.add_argument("--label", default="bs")
    p.add_argument("bs_args", nargs=argparse.REMAINDER)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    ns = _parser().parse_args(argv)
    raw: list[str] = list(ns.bs_args)
    if raw[:1] == ["--"]:
        raw = raw[1:]
    out: Path = ns.out
    stop = _Stop()
    env = with_connector_defaults(os.environ, Path.home())
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, stop)
    try:
        if not ns.execution_id:
            raise RefusedArgs("--execution-id or $SYN_EXECUTION_ID is required (caller tag)")
        if not 1 <= ns.max_concurrent <= MAX_CONCURRENT_CEILING:
            raise RefusedArgs(f"--max-concurrent must be 1..{MAX_CONCURRENT_CEILING}")
        cfg = StepConfig(
            bs=ns.bs,
            bs_args=enforce_contract(raw),
            out=out,
            slots_dir=ns.slots_dir,
            store_root=ns.store_root,
            max_concurrent=ns.max_concurrent,
            timeout_s=ns.timeout,
            grace_s=ns.grace,
            heartbeat_s=ns.heartbeat,
            run_tag=run_tag_for(ns.execution_id, secrets.token_hex(4)),
            label=ns.label,
            coordinator=Coordinator.from_env(env, Path.home()),
        )
    except RefusedArgs as exc:
        print(f"bs_step: refused: {exc}", file=sys.stderr)
        write_refusal(out, raw, str(exc))
        return REFUSED_EXIT
    result = run_step(cfg, env, stop)
    write_result(out, result)
    print(
        f"bs_step: {result.status} job={result.job_id} outcome={result.outcome} "
        f"survivors={result.cleanup.survivors} remote_cancel={result.cleanup.remote_cancel}",
        file=sys.stderr,
    )
    return step_exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
