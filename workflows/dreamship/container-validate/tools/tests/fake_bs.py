#!/usr/bin/env python3
"""A stand-in `bs` for the step's tests. Behaviour comes from FAKE_BS_MODE.

* ``pass``: print the queued line, write result.json under --store, print the
  final line, exit 0.
* ``hang``: print the queued line, fork a grandchild that IGNORES SIGTERM (the
  worst case: only a group SIGKILL ends it), record both pids in FAKE_BS_PIDS,
  then sleep forever.
* ``hang-no-job``: like hang, but bs never reported a queued job.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

JOB_ID = "0123456789abcdef0123456789abcdef"
SHA = "f309c6ee9ffed01fd8e3b30819177c7d520d441b"


def _store(argv: list[str]) -> Path:
    return Path(argv[argv.index("--store") + 1])


def _hang(report_job: bool) -> None:
    if report_job:
        print(
            f"bs remote: job {JOB_ID} for AweHelm/dream-ship-os@{SHA[:12]} queued", file=sys.stderr
        )
        sys.stderr.flush()
    child = os.fork()
    if child == 0:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        while True:
            time.sleep(1)
    Path(os.environ["FAKE_BS_PIDS"]).write_text(f"{os.getpid()} {child}\n")
    while True:
        time.sleep(1)


def _pass(argv: list[str]) -> None:
    print(f"bs remote: job {JOB_ID} for AweHelm/dream-ship-os@{SHA[:12]} queued", file=sys.stderr)
    out = _store(argv) / f"1-remote-{JOB_ID}"
    out.mkdir(parents=True)
    record = {
        "job_id": JOB_ID,
        "outcome": "PASS",
        "repo": "AweHelm/dream-ship-os",
        "source": {"commit": SHA},
        "worker": "burst-test",
        "remote_wall_secs": 12.5,
        "cache": {"slot": None, "why": "--source"},
        "counts": {"passed": 20, "failed": 0, "ignored": 1},
    }
    (out / "result.json").write_text(json.dumps(record))
    (out / "tests.jsonl").write_text(json.dumps({"name": "log_safe::t", "ok": True}) + "\n")
    print(f'bs: PASS {{"passed":20}} in 12.5 s (remote burst-test, job {JOB_ID}) -> {out}')
    Path(os.environ["FAKE_BS_ARGV"]).write_text(json.dumps(argv))


def main() -> int:
    mode = os.environ["FAKE_BS_MODE"]
    if mode == "pass":
        _pass(sys.argv[1:])
        return 0
    _hang(report_job=mode == "hang")
    return 0


if __name__ == "__main__":
    sys.exit(main())
