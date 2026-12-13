#!/usr/bin/env python3
# pyright: strict
"""0-token admission gate: may this change enter the merge train now?

Deterministic, fail-closed: reads validation.json, clarity.json, review.json, and
the live P0 ref ``refs/hatc/p0-merge-in-flight`` on origin; writes admission.json
and exits 0 ADMIT, 1 HOLD, or 2 invalid arguments. Never merges.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import stat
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
MAX_EVIDENCE_BYTES: Final = 1_048_576
MAX_WINDOW_MINUTES: Final = 15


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
    return False if out.returncode == 2 else None


def in_window(minute: int, width: int) -> bool:
    """Within ``width`` minutes after :00 or :30, rejecting out-of-range inputs."""
    return 0 <= minute <= 59 and 1 <= width <= MAX_WINDOW_MINUTES and minute % 30 < width


def _open_dir(evidence: Path) -> int:
    return os.open(evidence, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))


def _read_regular_bytes(dir_fd: int, name: str) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_EVIDENCE_BYTES:
            return None
        buf = bytearray()
        while len(buf) <= MAX_EVIDENCE_BYTES:
            chunk = os.read(fd, MAX_EVIDENCE_BYTES + 1 - len(buf))
            if not chunk:
                return bytes(buf)
            buf.extend(chunk)
        return None
    except OSError:
        return None
    finally:
        os.close(fd)


def _load(dir_fd: int, name: str) -> Mapping[str, object] | None:
    raw = _read_regular_bytes(dir_fd, name)
    if raw is None:
        return None
    try:
        loaded: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError, OverflowError):
        return None
    return cast("Mapping[str, object]", loaded) if isinstance(loaded, dict) else None


def _zero_survivors(validation: Mapping[str, object]) -> bool:
    bs = validation.get("bs")
    if not isinstance(bs, list) or not bs:
        return False
    for item in cast("list[object]", bs):
        if not isinstance(item, dict):
            return False
        survivors = cast("Mapping[str, object]", item).get("survivors")
        if type(survivors) is not int or survivors != 0:
            return False
    return True


def _review_approved(review: Mapping[str, object] | None) -> bool:
    if review is None:
        return False
    count = review.get("reviews")
    return type(count) is int and count == 1 and review.get("verdict") == "approve"


def evidence_reasons(evidence: Path) -> list[str]:
    try:
        dir_fd = _open_dir(evidence)
    except OSError:
        return [
            "validate phase did not pass (evidence dir unreadable or symlink)",
            "clarity veto fired or was not recorded (evidence dir unreadable or symlink)",
            "not exactly one approving cross-model review (evidence dir unreadable or symlink)",
        ]
    try:
        validation = _load(dir_fd, "validation.json")
        clarity = _load(dir_fd, "clarity.json")
        review = _load(dir_fd, "review.json")
    finally:
        os.close(dir_fd)
    reasons: list[str] = []
    if validation is None or validation.get("passed") is not True:
        reasons.append("validate phase did not pass (validation.json missing or passed != true)")
    elif not _zero_survivors(validation):
        reasons.append("validate phase did not prove zero surviving bs processes (validation.json)")
    if clarity is None or clarity.get("veto") is not False:
        reasons.append("clarity veto fired or was not recorded (clarity.json veto != false)")
    if not _review_approved(review):
        reasons.append("not exactly one approving cross-model review (review.json)")
    return reasons


def decide(evidence: Path, minute: int, window: int, p0: Callable[[], bool | None]) -> Admission:
    reasons = evidence_reasons(evidence)
    lock = p0()
    if lock is None:
        reasons.append(f"could not read {P0_REF} on origin (fail-closed)")
    elif lock:
        reasons.append(f"a P0 merge is in flight ({P0_REF} exists)")
    if not in_window(minute, window):
        reasons.append(f"outside the :00/:30 batch window (minute {minute}, width {window})")
    return Admission(schema=1, admit=not reasons, reasons=reasons, minute=minute, p0_in_flight=lock)


def _clear_result(evidence: Path) -> None:
    try:
        dir_fd = _open_dir(evidence)
    except OSError:
        return
    try:
        os.unlink(RESULT_FILE, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    finally:
        os.close(dir_fd)


def _write_result(evidence: Path, payload: bytes) -> None:
    dir_fd = _open_dir(evidence)
    tmp = f".{RESULT_FILE}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, 0o600, dir_fd=dir_fd)
        try:
            view = memoryview(payload)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            os.unlink(tmp, dir_fd=dir_fd)
            raise
        os.close(fd)
        os.replace(tmp, RESULT_FILE, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def _bounded_int(lo: int, hi: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        val = int(raw)
        if not (lo <= val <= hi):
            raise argparse.ArgumentTypeError(f"must be between {lo} and {hi}, got {val}")
        return val

    return parse


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--evidence", type=Path, required=True)
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--window-minutes", type=_bounded_int(1, MAX_WINDOW_MINUTES), default=10)
    p.add_argument(
        "--now-minute", type=_bounded_int(0, 59), default=None, help="UTC minute (tests)"
    )
    ns = p.parse_args(argv)
    evidence: Path = ns.evidence
    minute: int = ns.now_minute if ns.now_minute is not None else datetime.now(UTC).minute
    _clear_result(evidence)
    result = decide(evidence, minute, ns.window_minutes, lambda: p0_in_flight(ns.repo))
    _write_result(evidence, (json.dumps(asdict(result), indent=2) + "\n").encode("utf-8"))
    print(
        f"admission: {'ADMIT' if result.admit else 'HOLD'} {'; '.join(result.reasons)}",
        file=sys.stderr,
    )
    return 0 if result.admit else 1


if __name__ == "__main__":
    sys.exit(main())
