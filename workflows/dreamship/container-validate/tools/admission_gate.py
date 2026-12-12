#!/usr/bin/env python3
# pyright: strict
"""0-token admission gate: may this change enter the merge train now?

Deterministic, no model. Reads evidence the earlier phases left and the live
P0 lock, and answers ADMIT or HOLD with every reason. It never merges: a
merge stays a human / merge-train decision (DreamShip org policy, no
auto-merge). Fail-closed: anything it cannot read is a HOLD reason.

Checks (KMS handoff 20261209, Phase 5):
- no P0 merge in flight: the ref ``refs/hatc/p0-merge-in-flight`` is absent on origin;
- the batched window: minutes past the hour within ``--window-minutes`` of :00 or :30;
- the validate phase passed (``validation.json`` passed) with 0 surviving bs processes;
- the clarity veto did not fire (``clarity.json`` veto false);
- exactly one cross-model review ran and approved (``review.json``).

usage: admission_gate.py --evidence DIR --repo DIR [--window-minutes 10] [--now-minute M]
exit: 0 ADMIT, 1 HOLD.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

P0_REF: Final = "refs/hatc/p0-merge-in-flight"
RESULT_FILE: Final = "admission.json"


@dataclass(frozen=True)
class Admission:
    schema: int
    admit: bool
    reasons: list[str]
    minute: int
    p0_in_flight: bool | None


def p0_in_flight(repo: Path) -> bool | None:
    """True/False from ``git ls-remote origin <ref>``; None when origin cannot be asked."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "ls-remote", "--exit-code", "origin", P0_REF],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode == 0:
        return True
    if out.returncode == 2:  # --exit-code: no matching ref
        return False
    return None


def in_window(minute: int, width: int) -> bool:
    """Within ``width`` minutes after :00 or :30."""
    return minute % 30 < width


def _load(path: Path) -> Mapping[str, object] | None:
    try:
        loaded: object = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return cast("Mapping[str, object]", loaded) if isinstance(loaded, dict) else None


def evidence_reasons(evidence: Path) -> list[str]:
    reasons: list[str] = []
    validation = _load(evidence / "validation.json")
    if validation is None or validation.get("passed") is not True:
        reasons.append("validate phase did not pass (validation.json missing or passed != true)")
    clarity = _load(evidence / "clarity.json")
    if clarity is None or clarity.get("veto") is not False:
        reasons.append("clarity veto fired or was not recorded (clarity.json veto != false)")
    review = _load(evidence / "review.json")
    if review is None or review.get("reviews") != 1 or review.get("verdict") != "approve":
        reasons.append("not exactly one approving cross-model review (review.json)")
    return reasons


def decide(
    evidence: Path,
    minute: int,
    window: int,
    p0: Callable[[], bool | None],
) -> Admission:
    reasons = evidence_reasons(evidence)
    lock = p0()
    if lock is None:
        reasons.append(f"could not read {P0_REF} on origin (fail-closed)")
    elif lock:
        reasons.append(f"a P0 merge is in flight ({P0_REF} exists)")
    if not in_window(minute, window):
        reasons.append(f"outside the :00/:30 batch window (minute {minute}, width {window})")
    return Admission(schema=1, admit=not reasons, reasons=reasons, minute=minute, p0_in_flight=lock)


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--evidence", type=Path, required=True)
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--window-minutes", type=int, default=10)
    p.add_argument("--now-minute", type=int, default=None, help="for tests; default: UTC now")
    ns = p.parse_args(argv)
    evidence: Path = ns.evidence
    repo: Path = ns.repo
    minute: int = ns.now_minute if ns.now_minute is not None else datetime.now(UTC).minute
    result = decide(evidence, minute, ns.window_minutes, lambda: p0_in_flight(repo))
    (evidence / RESULT_FILE).write_text(json.dumps(asdict(result), indent=2) + "\n")
    print(
        f"admission: {'ADMIT' if result.admit else 'HOLD'} {'; '.join(result.reasons)}",
        file=sys.stderr,
    )
    return 0 if result.admit else 1


if __name__ == "__main__":
    sys.exit(main())
