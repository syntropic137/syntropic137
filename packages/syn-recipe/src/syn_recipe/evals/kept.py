"""What an experiment keeps on disk. There is one version of it, and nothing is converted."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, ValidationError

from syn_recipe.evals.trees import write_whole

if TYPE_CHECKING:
    from pathlib import Path

    from syn_recipe.evals.pack import Row


class ExperimentChangedError(RuntimeError):
    """The pack or the recipe is not the one this output directory was started with."""


def read_whole[T: BaseModel](path: Path, kind: type[T]) -> T:
    try:
        return kind.model_validate_json(path.read_text())
    except ValidationError as err:
        msg = (
            f"{path} is not what this version writes; use the version that made it, or a new --out"
        )
        raise ExperimentChangedError(msg) from err


def keep_row(out: Path, row: Row) -> None:
    path = out / "trials" / row.attempt / "row.json"
    write_whole(path, row.model_dump_json(by_alias=True, indent=2))
