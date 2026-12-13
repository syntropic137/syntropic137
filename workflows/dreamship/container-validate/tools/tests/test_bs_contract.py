"""Unit tests for the `bs` step argument and run-tag contract."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

pytestmark = pytest.mark.unit

_CONTRACT = Path(__file__).resolve().parents[1] / "bs_contract.py"


def _load_contract() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bs_contract", _CONTRACT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["bs_contract"] = module
    spec.loader.exec_module(module)
    return module


contract = _load_contract()


def test_place_not_tower_is_added_after_the_remote_op() -> None:
    args = contract.enforce_contract(["remote", "test", "AweHelm/x@HEAD", "crate"])
    assert args == ["remote", "test", "--place", "not-tower", "AweHelm/x@HEAD", "crate"]


def test_bs_test_gets_place_not_tower() -> None:
    assert contract.enforce_contract(["test", "crate"]) == ["test", "--place", "not-tower", "crate"]


def test_an_explicit_not_tower_is_kept_once() -> None:
    args = contract.enforce_contract(["remote", "build", "--place=not-tower", "r@HEAD", "c"])
    assert args.count("--place=not-tower") == 1
    assert "--place" not in args


@pytest.mark.parametrize("place", ["tower", "any"])
def test_any_other_place_is_refused(place: str) -> None:
    with pytest.raises(contract.RefusedArgs, match="refused"):
        contract.enforce_contract(["remote", "test", "--place", place, "r@HEAD", "c"])


@pytest.mark.parametrize("flag", ["--where", "--store", "--coordinator", "--where=local"])
def test_flags_the_step_owns_are_refused(flag: str) -> None:
    with pytest.raises(contract.RefusedArgs):
        contract.enforce_contract(["test", flag, "x", "crate"])


@pytest.mark.parametrize("flag", ["--threads", "--build-under", "--shadow-of", "--source"])
def test_local_only_flags_are_refused(flag: str) -> None:
    with pytest.raises(contract.RefusedArgs, match="local-only"):
        contract.enforce_contract(["test", flag, "4", "crate"])


@pytest.mark.parametrize("args", [[], ["snap", "prune"], ["remote", "depinfo", "r@HEAD"]])
def test_other_commands_are_refused(args: list[str]) -> None:
    with pytest.raises(contract.RefusedArgs):
        contract.enforce_contract(args)


@pytest.mark.parametrize(
    "args",
    [
        ["remote", "test", "--place"],
        ["remote", "test", "--place", "not-tower", "--place", "not-tower", "r", "p"],
        ["remote", "test", "--place=not-tower", "--place=not-tower", "r", "p"],
        ["test", "--threads=4", "p"],
        ["test", "--source=abc:tree", "p"],
    ],
)
def test_duplicate_dangling_place_and_local_flag_equals_are_refused(args: list[str]) -> None:
    with pytest.raises(contract.RefusedArgs):
        contract.enforce_contract(args)


def test_place_after_double_dash_is_cargo_arg_not_bs_place() -> None:
    got = contract.enforce_contract(["remote", "test", "r", "p", "--", "--place", "tower"])
    assert got == ["remote", "test", "--place", "not-tower", "r", "p", "--", "--place", "tower"]


def test_run_tag_is_syn_execution_id() -> None:
    assert contract.run_tag_for("exec-abc123") == "syn:exec-abc123"
    assert contract.run_tag_for("exec-abc123", "sub1") == "syn:exec-abc123:sub1"
    assert contract.run_tag_for("x" * 124) == "syn:" + ("x" * 124)


@pytest.mark.parametrize(
    ("execution_id", "submission_id"),
    [
        ("has space", None),
        ("x" * 125, None),
        ("new\nline", None),
        ("exec\n", None),
        ("x" * 124 + "\n", None),
        ("exec-1", "sub\n"),
        ("x" * 120, "y" * 5),
    ],
)
def test_unprintable_or_long_execution_ids_are_refused(
    execution_id: str, submission_id: str | None
) -> None:
    with pytest.raises(contract.RefusedArgs):
        contract.run_tag_for(execution_id, submission_id)


def test_default_execution_id_prefixes_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contract.socket, "gethostname", lambda: "ws-box-01 ")
    assert contract.default_execution_id() == "ws-ws-box-01"
    monkeypatch.setattr(contract.socket, "gethostname", lambda: "  ")
    assert contract.default_execution_id() == ""
