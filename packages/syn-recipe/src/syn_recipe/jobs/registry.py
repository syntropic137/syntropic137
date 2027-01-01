"""What the operator lets run outside the sandbox, and which of it a recipe's agent asks for.

A recipe only asks. The program, its arguments and the contract that is enforced come from the
operator's registry (ADR-082, D2), and all of it is settled before a job starts.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator

from syn_recipe.bundle import tree_digest
from syn_recipe.evals.broker import is_named_like_a_secret
from syn_recipe.http_manifest import HttpContract, HttpOperation
from syn_recipe.jobs.record_line import MOST_TEXT_BYTES
from syn_recipe.loader import RecipeError, Tool, load_tool, read_yaml
from syn_recipe.manifest import LONGEST_CONTRACT_NAME, Effects, Strict, is_contract_name
from syn_recipe.runtime.hook_dispatch import as_text

if TYPE_CHECKING:
    from collections.abc import Mapping

    from syn_recipe.loader import RecipeExtensions
    from syn_recipe.manifest import Operation, ToolContract

Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")]

# What the broker fills in for a program (D3). The agent never chooses an input with one of these
# names, and every other input is its own. For a request over HTTP they are names like any other.
BOUND = frozenset({"repo", "sha"})


class NotSettledError(RecipeError):
    """The job may not start: a tool is not registered, or is not what was registered."""


class Registration(Strict):
    """One installed tool."""

    # Of the folder with its tool.yaml, relative to the registry file.
    directory: Annotated[str, StringConstraints(min_length=1)]
    # Of that folder: names, contents and permissions.
    digest: Sha256
    # Programs on PATH that it starts, and the digest of each file.
    programs: dict[Name, Sha256] = Field(default_factory=dict)
    # workspace-commit: the broker commits the workspace, and binds repo and sha to that. A pass
    # is proof for that commit. none: a call is only that, and proves nothing about the files.
    binds: Literal["none", "workspace-commit"]
    # Names of variables of the operator that the tool gets, besides PATH.
    env: tuple[Name, ...] = ()
    # Only for a tool with protocol: http. The effects that an operation may have to be offered
    # here, read-only if nothing is said. A program is not asked: registering it is the yes.
    allows: Annotated[tuple[Effects, ...], Field(min_length=1)] | None = None
    # The operator's word that no picture or video of this tool can show a secret: they cannot be
    # searched for one, as text is. Which operation returns files is up to the contract, and the
    # two have to agree.
    may_return_files: StrictBool = False

    @model_validator(mode="after")
    def _holds_no_credential(self) -> Self:
        # D4: a tool's credential is added by a connector, so no process here ever has it.
        if secret := [name for name in self.env if is_named_like_a_secret(name)]:
            msg = f"{secret[0]} is named like a credential, which a registered tool may not get"
            raise ValueError(msg)
        return self


class Registry(Strict):
    schema_: Literal["syn137.tool-registry/v1"] = Field(alias="schema")
    # By the id of the contract.
    tools: dict[str, Registration]


@dataclass(frozen=True)
class Grant:
    """A tool this job may use: the operator's, under the name the recipe has for it."""

    ref: str
    tool: Tool
    contract: ToolContract | HttpContract
    registration: Registration

    @property
    def builds(self) -> bool:
        return self.registration.binds == "workspace-commit"

    @property
    def operations(self) -> tuple[Operation | HttpOperation, ...]:
        """What the operator lets this job do. Of a program that is all it can."""
        return tuple(o for o in self.contract.operations if not self.withholds(o))

    def withholds(self, operation: Operation | HttpOperation) -> bool:
        if not isinstance(self.contract, HttpContract):
            return False
        return operation.effects not in (self.registration.allows or (Effects.READ_ONLY,))

    def returns_files(self, operation: str) -> bool:
        said = any(o.returns_files for o in self.contract.operations if o.name == operation)
        return said and self.registration.may_return_files

    def env(self) -> dict[str, str]:
        names = ("PATH", *self.registration.env)
        return {name: os.environ[name] for name in names if name in os.environ}

    def check(self) -> None:
        """Raises unless every file is still the registered one."""
        if tree_digest(self.tool.directory) != self.registration.digest:
            msg = f"{self.contract.id}: {self.tool.directory} is not what was registered"
            raise NotSettledError(msg)
        for name, digest in self.registration.programs.items():
            found = shutil.which(name)
            if found is None or file_digest(Path(found)) != digest:
                msg = f"{self.contract.id}: the program {name} is not the registered one"
                raise NotSettledError(msg)


class _AgentTools(BaseModel):
    # Everything else in the file is for the standard's own validator to judge.
    model_config = ConfigDict(frozen=True, extra="ignore")
    tools: tuple[str, ...] | None = None


def file_digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


class _AgentHarness(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    harness: str | None = None


def agent_for(recipe: RecipeExtensions, harness: str) -> str:
    """The one agent of the recipe that is written for ``harness``."""
    files = sorted((recipe.root / "agents").glob("*.yaml"))
    fitting = [f.stem for f in files if read_yaml(f, _AgentHarness).harness == harness]
    if len(fitting) != 1:
        found = " and ".join(fitting) or "none"
        msg = (
            f"{recipe.root.name} needs exactly one agent for the harness {harness}, and has {found}"
        )
        raise NotSettledError(msg)
    return fitting[0]


class _AgentModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    model: object = None


def maker_of(recipe: RecipeExtensions, agent: str) -> str | None:
    """Who made the agent's model, as its file names it: ``MAKER/MODEL``. None if it does not."""
    model = read_yaml(recipe.root / "agents" / f"{agent}.yaml", _AgentModel).model
    parts = as_text(model.get("name")).lower().split("/") if isinstance(model, dict) else []
    # With more parts the first one is a shop that sells the models of others.
    return parts[0] if len(parts) == 2 and all(parts) else None


def asked_for(recipe: RecipeExtensions, agent: str) -> tuple[Tool, ...]:
    """The tools with a contract that this agent lists."""
    path = recipe.root / "agents" / f"{agent}.yaml"
    listed = read_yaml(path, _AgentTools).tools
    if listed is None:
        # Not "everything": outside the sandbox nothing is given that nobody asked for. An agent
        # with `from:` would inherit its list, which only the standard's own loader works out.
        msg = f"{path} has no list of tools; a job is given only what its agent lists"
        raise NotSettledError(msg)
    own = {tool.ref: tool for tool in recipe.tools}
    return tuple(own[ref] for ref in listed if ref in own and own[ref].manifest.contract)


def _to_look_with(recipe: RecipeExtensions, known: Mapping[str, Registration]) -> tuple[Tool, ...]:
    """The tool of the visual check, if the operator has it. If not, the job can still do all that
    nobody has to see, and says of the rest that nobody has seen it."""
    tool = recipe.tool(recipe.visual.capture.tool) if recipe.visual else None
    contract = tool.manifest.contract if tool else None
    return (tool,) if tool and contract and contract.id in known else ()


def _check_one_name_each(recipe: RecipeExtensions) -> None:
    """What a job counts for a tool is by its name in the recipe. With two names for one contract,
    what is said of one would not hold for the other."""
    names = dict[str, str]()
    for tool in recipe.tools:
        if contract := tool.manifest.contract:
            first = names.setdefault(contract.id, tool.ref)
            if first != tool.ref:
                msg = (
                    f"{first} and {tool.ref} are both {contract.id}: a recipe names a contract once"
                )
                raise NotSettledError(msg)


def settle(recipe: RecipeExtensions, agent: str, registry: Path) -> dict[str, Grant]:
    """Every tool the agent asks for, as the operator registered it, or a refusal."""
    _check_one_name_each(recipe)
    known = read_yaml(registry, Registry).tools
    asked = (*asked_for(recipe, agent), *_to_look_with(recipe, known))
    grants = {t.ref: _grant(t, known, registry.resolve().parent) for t in asked}
    if not grants:
        msg = f"the agent {agent} lists no tool with a contract, so there is nothing to broker"
        raise NotSettledError(msg)
    for grant in grants.values():
        grant.check()
    return grants


def _spelled(contract: ToolContract | HttpContract) -> str:
    """For comparing. For Python ``true`` equals ``1`` and ``1.0``, and a service may not agree."""
    return json.dumps(contract.model_dump(mode="json", by_alias=True), sort_keys=True)


def _grant(asked: Tool, known: Mapping[str, Registration], place: Path) -> Grant:
    wanted = asked.manifest.contract
    assert wanted is not None  # asked_for leaves out the others
    registration = known.get(wanted.id)
    if registration is None:
        msg = f"{wanted.id} is not registered here"
        raise NotSettledError(msg)
    tool = load_tool((place / registration.directory).resolve())
    contract = tool.manifest.contract
    if contract is None or contract.id != wanted.id:
        msg = f"{tool.directory} is not {wanted.id}"
        raise NotSettledError(msg)
    if not is_contract_name(f"{contract.id}@{contract.version}"):
        msg = (
            f"{tool.directory}: id and version of the contract have more than "
            f"{LONGEST_CONTRACT_NAME} characters together"
        )
        raise NotSettledError(msg)
    # Which release of the program stands behind a contract is the operator's business.
    same = wanted.model_copy(update={"implementation": contract.implementation})
    if _spelled(contract) != _spelled(same):
        msg = (
            f"the recipe wants {wanted.id} {wanted.version}, and {contract.version} is registered"
            if contract.version != wanted.version
            else f"the recipe and the registry disagree on what {wanted.id} {wanted.version} is"
        )
        raise NotSettledError(msg)
    grant = Grant(asked.ref, tool, contract, registration)
    if isinstance(contract, HttpContract):
        _check_http(grant)
    else:
        _check_runnable(tool, contract, registration)
    return grant


def _check_http(grant: Grant) -> None:
    """Nothing in its registration may promise what a tool without a process cannot keep."""
    about, name = grant.registration, grant.contract.id
    operations = grant.contract.operations
    texts = [o.most_text_bytes for o in operations if isinstance(o, HttpOperation)]
    problems = (
        (about.binds != "none", "is only a request, so register it with binds: none"),
        (bool(about.programs or about.env), "starts nothing, so it has no programs and no env"),
        (about.may_return_files, "answers with JSON alone, so it may not say may_return_files"),
        (max(texts) > MOST_TEXT_BYTES, "has an operation with more free text than a record holds"),
        (not grant.operations, "has only operations with effects that its registration forbids"),
    )
    for is_bad, why in problems:
        if is_bad:
            msg = f"{name}: {why}"
            raise NotSettledError(msg)


def _check_files(contract: ToolContract, registration: Registration) -> None:
    returning = [o.name for o in contract.operations if o.returns_files]
    if returning and not registration.may_return_files:
        msg = f"{contract.id} {returning[0]}: returns files, which its registration does not allow"
        raise NotSettledError(msg)
    if registration.may_return_files and not returning:
        msg = f"{contract.id}: is registered to return files, and no operation of it does"
        raise NotSettledError(msg)


def _check_runnable(tool: Tool, contract: ToolContract, registration: Registration) -> None:
    _check_files(contract, registration)
    if registration.allows is not None:
        # Nobody would look at it, and the operator would think that somebody does.
        msg = f"{contract.id}: allows is only for a tool with protocol: http"
        raise NotSettledError(msg)
    if not tool.has_its_own_program:
        # It runs among the agent's files, and an interpreter could load a module from there.
        msg = f"{contract.id}: the command of a registered tool has to be a file in its folder"
        raise NotSettledError(msg)
    for operation in contract.operations:
        bound = BOUND & {*operation.input.properties}
        if registration.binds == "workspace-commit" and bound != BOUND:
            msg = f"{contract.id} {operation.name}: has to take repo and sha"
            raise NotSettledError(msg)
        if registration.binds == "none" and bound:
            # Most likely a build tool. The agent could name a commit that is not its own.
            msg = (
                f"{contract.id} {operation.name}: takes {min(bound)}, which only the "
                "broker may fill in; register it with binds: workspace-commit"
            )
            raise NotSettledError(msg)
