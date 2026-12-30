"""Where the operator's agent recipes and registered tools are (ADR-082)."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class RecipeSettings(BaseSettings):
    """All three are paths as the API process sees them."""

    model_config = SettingsConfigDict(env_prefix="SYN_RECIPES_", env_file=".env", extra="ignore")

    dir: str = Field(
        default="",
        description=(
            "Directory with one folder for each agent recipe that a workflow phase may name. "
            "Empty means that this deployment has none, and a phase that names one is refused."
        ),
    )

    registry: str = Field(
        default="",
        description=(
            "The operator's registry of tools (`python -m syn_recipe.jobs register`). A recipe "
            "only asks for a tool; what runs is what this file names."
        ),
    )

    records_dir: str = Field(
        default="",
        description=(
            "Directory for the record of each job: every use of a tool, and what passed for the "
            "last files. While a job runs it also holds a copy of the project's history. It may "
            "not be inside the workspace directory, which agents can write to."
        ),
    )

    @property
    def is_enabled(self) -> bool:
        return bool(self.dir)

    def places(self) -> tuple[Path, Path, Path]:
        """The recipes, the registry and the records. Raises if one is missing or relative."""
        named = {"DIR": self.dir, "REGISTRY": self.registry, "RECORDS_DIR": self.records_dir}
        for name, value in named.items():
            if not Path(value).is_absolute():
                msg = f"SYN_RECIPES_{name} has to be an absolute path"
                raise ValueError(msg)
        return Path(self.dir), Path(self.registry), Path(self.records_dir)
