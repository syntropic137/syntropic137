# pyright: strict
"""Argument and run-tag contract for the DreamShip `bs` step.

Guarantees every `bs` invocation from a Syntropic137 command phase runs
off-tower (``--place not-tower``), uses only allowed remote/test ops, never
overrides flags owned by the supervisor, and carries a valid ``X-Syn-Run`` tag.
Stdlib only: runs inside workspace images with no third-party packages assumed.
"""

from __future__ import annotations

import re
import socket
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Sequence

REQUIRED_PLACE: Final = "not-tower"
_RUN_TAG_OK: Final = re.compile(r"[\x21-\x7e]{1,128}")
_REMOTE_OPS: Final = frozenset({"test", "build", "check", "clippy", "doc"})
#: `bs test` flags that only make sense running HERE, which a workspace must never do.
_LOCAL_ONLY_FLAGS: Final = frozenset({"--threads", "--build-under", "--shadow-of", "--source"})
#: Flags the supervisor owns: it must know the store and the coordinator to clean up.
_OWNED_FLAGS: Final = frozenset({"--store", "--coordinator", "--where"})


class RefusedArgs(ValueError):
    """The `bs` arguments break the step's contract; nothing was started."""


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
    if not _RUN_TAG_OK.fullmatch(tag):
        raise RefusedArgs("execution id must be printable ASCII without spaces, <= 124 chars")
    return tag


def default_execution_id() -> str:
    host = socket.gethostname().strip()
    return f"ws-{host}" if host else ""
