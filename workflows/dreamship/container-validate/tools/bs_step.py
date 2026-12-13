#!/usr/bin/env python3
# pyright: strict
"""Deterministic, 0-token `bs` step for a Syntropic137 command phase.

Runs one AweHelm build-service (`bs`) job from inside a workspace and owns its
whole lifecycle so a cancelled or timed-out workflow never orphans a client or
remote job. Run with ``exec`` (``run: exec python3 .../bs_step.py ...``) so
cancellation signals reach this process directly. Stdlib only.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import secrets
import signal
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from bs_contract import (  # noqa: E402
    RefusedArgs,
    default_execution_id,
    enforce_contract,
    run_tag_for,
)
from bs_coordinator import Coordinator, RemoteCancel, with_connector_defaults  # noqa: E402
from bs_result import (  # noqa: E402
    EXIT_STATUS,
    LOG_FILE,
    REFUSED_EXIT,
    Cleanup,
    StepResult,
    StepStatus,
    existing_result_dirs,
    keep_evidence,
    read_bs_record,
    resolve_result_dir,
    step_exit_code,
    write_refusal,
    write_result,
)
from bs_supervise import (  # noqa: E402
    MAX_CONCURRENT_CEILING,
    Heartbeat,
    Seen,
    Stop,
    acquire_slot,
    group_alive,
    kill_group,
    spawn_with_pumps,
)

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Mapping, Sequence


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


def _store_args(bs_args: list[str], store: Path) -> list[str]:
    head = 2 if bs_args[0] == "remote" else 1
    return [*bs_args[1:head], "--store", str(store), *bs_args[head:]]


def _interrupted_status(stop: Stop) -> StepStatus:
    return StepStatus.CANCELLED if stop.signum is not None else StepStatus.TIMED_OUT


def _cancel_remote(
    coordinator: Coordinator | None, seen: Seen, run_tag: str
) -> tuple[RemoteCancel, str]:
    with seen.lock:
        job_id = seen.job_id
    if coordinator is None:
        return RemoteCancel.FAILED, "no coordinator configured to cancel through"
    return coordinator.cancel_run(run_tag) if job_id is None else coordinator.cancel(job_id)


def _should_cancel_after_exit(
    code: int, seen: Seen, store: Path | None, before_dirs: frozenset[Path]
) -> bool:
    if code == 0:
        return False
    return read_bs_record(resolve_result_dir(seen, store, before_dirs)).outcome is None


def _finish_exited(
    proc: subprocess.Popen[bytes],
    cfg: StepConfig,
    seen: Seen,
    store: Path | None,
    before_dirs: frozenset[Path],
) -> tuple[StepStatus, int | None, Cleanup]:
    code = proc.returncode
    survivors = kill_group(proc, cfg.grace_s) if group_alive(proc.pid) else 0
    status = EXIT_STATUS.get(code, StepStatus.FAILED)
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
    stop: Stop,
    seen: Seen,
    store: Path,
    before_dirs: frozenset[Path],
) -> tuple[StepStatus, int | None, Cleanup]:
    beat = Heartbeat(cfg.label, cfg.heartbeat_s, seen)
    while proc.poll() is None:
        if stop.signum is not None or time.monotonic() >= deadline:
            break
        beat.tick()
        time.sleep(0.1)
    else:
        return _finish_exited(proc, cfg, seen, store, before_dirs)
    survivors = kill_group(proc, cfg.grace_s)
    remote, detail = _cancel_remote(cfg.coordinator, seen, cfg.run_tag)
    return (
        _interrupted_status(stop),
        None,
        Cleanup(
            process_group_killed=survivors == 0,
            survivors=survivors,
            remote_cancel=remote,
            remote_cancel_detail=detail,
        ),
    )


def _result(
    cfg: StepConfig,
    argv: list[str],
    status: StepStatus,
    exit_code: int | None,
    started: float,
    seen: Seen,
    slot: int | None,
    cleanup: Cleanup | None = None,
    result_dir: Path | None = None,
) -> StepResult:
    rec = read_bs_record(result_dir)
    job_id = rec.job_id or seen.job_id
    log_uri = (
        f"{cfg.coordinator.base_uri}/v1/jobs/{job_id}/artifacts/log"
        if job_id and cfg.coordinator
        else None
    )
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


def _clear_evidence(out: Path) -> None:
    for name in ("job-result.json", "job-tests.jsonl"):
        (out / name).unlink(missing_ok=True)


def run_step(cfg: StepConfig, env: Mapping[str, str], stop: Stop) -> StepResult:
    started = time.monotonic()
    deadline = started + cfg.timeout_s
    cfg.out.mkdir(parents=True, exist_ok=True)
    _clear_evidence(cfg.out)
    label_store = cfg.store_root / cfg.label
    label_store.mkdir(parents=True, exist_ok=True)
    store = Path(tempfile.mkdtemp(prefix="run-", dir=label_store))
    argv = [cfg.bs, *cfg.bs_args[:1], *_store_args(cfg.bs_args, store)]
    with acquire_slot(cfg.slots_dir, cfg.max_concurrent, deadline, stop=stop) as slot:
        if slot is None or stop.signum is not None or time.monotonic() >= deadline:
            return _result(cfg, argv, _interrupted_status(stop), None, started, Seen(), slot)
        before_dirs = existing_result_dirs(store)
        child_env = {**env, "BS_RUN_TAG": cfg.run_tag, "BS_WHERE": "remote"}
        seen = Seen()
        with (cfg.out / LOG_FILE).open("w") as log:
            try:
                status, exit_code, cleanup = spawn_with_pumps(
                    argv,
                    child_env,
                    log,
                    seen,
                    lambda p: _wait(p, cfg, deadline, stop, seen, store, before_dirs),
                )
            except OSError as exc:
                log.write(f"bs_step: failed to spawn {cfg.bs!r}: {exc}\n")
                status, exit_code, cleanup = (
                    StepStatus.INFRA,
                    None,
                    Cleanup(remote_cancel=RemoteCancel.NO_JOB, remote_cancel_detail=str(exc)),
                )
        result_dir = resolve_result_dir(seen, store, before_dirs)
        with contextlib.suppress(OSError):
            keep_evidence(result_dir, cfg.out)
        return _result(cfg, argv, status, exit_code, started, seen, slot, cleanup, result_dir)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--bs", default=os.environ.get("BS_BIN", "bs"))
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--slots-dir", type=Path, default=Path("/workspace/.bs-slots"))
    p.add_argument("--store-root", type=Path, default=Path("/workspace/.bs-store"))
    p.add_argument("--max-concurrent", type=int, default=MAX_CONCURRENT_CEILING)
    p.add_argument("--timeout", type=float, required=True, help="seconds for slot wait + job")
    p.add_argument("--grace", type=float, default=10.0)
    p.add_argument("--heartbeat", type=float, default=60.0)
    p.add_argument(
        "--execution-id",
        default=os.environ.get("SYN_EXECUTION_ID", "") or default_execution_id(),
    )
    p.add_argument("--label", default="bs")
    p.add_argument("bs_args", nargs=argparse.REMAINDER)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    ns = _parser().parse_args(argv)
    raw = list(ns.bs_args)[1:] if list(ns.bs_args)[:1] == ["--"] else list(ns.bs_args)
    out: Path = ns.out
    stop = Stop()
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
        _clear_evidence(out)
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
