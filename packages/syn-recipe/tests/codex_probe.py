"""What compiled hooks do inside the real Codex CLI: how a case is run and judged.

``prepare`` compiles every case into one directory, ``_codex_in_container.py`` runs them there, and
``judge`` reads what came back. The cases are in ``codex_probe_cases.py``. The model is a script that
makes the call whenever Codex offers it the tool. So the proof is never what an agent says: it is
what the files look like, what the hooks logged, and what Codex sent back to the model in the next
request.

Three kinds of case:

- a control shows that the probe itself works. If it fails, the capabilities it backs are unproven,
- evidence must hold for its capability to be ``enforced``,
- a measurement is a fact worth knowing that no tier rests on, such as a way past a guard. It is
  printed as yes, no or inconclusive, and never fails.

A session in which anything went wrong proves nothing: its evidence fails, its measurements are
inconclusive, and what went wrong is printed.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from recipe_fixtures import ALLOW, AssumeProven, write_recipe

from syn_recipe.adapters import ADAPTERS
from syn_recipe.adapters.base import Layout
from syn_recipe.bundle import compile_recipe
from syn_recipe.capabilities import Harness
from syn_recipe.loader import load_recipe
from syn_recipe.manifest import Capability
from syn_recipe.runtime.hook_dispatch import as_object, as_text, as_texts
from syn_shared.agents import CODEX_SANDBOX_FLAGS, DEFAULT_PHASE_SANDBOX

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

DREAMSHIP = Path(__file__).parents[3] / "recipes/dreamship-implement"
# For what a case does before Codex starts, and for `codex --version`.
SETUP_S = 15
# To end a session and read what it left.
_TEARDOWN_S = 10


class Kind(StrEnum):
    CONTROL = "control"
    EVIDENCE = "evidence"
    MEASURED = "measured"


@dataclass(frozen=True)
class Seen:
    """One session, as the driver saw it. Calls and requests count from after the lookups."""

    name: str
    # Why the session proves nothing, if the driver could tell.
    trouble: str
    lookups: int = 0
    exit: int | None = None
    stdout: str = ""
    stderr: str = ""
    files: tuple[tuple[str, str], ...] = ()
    log: str = ""
    requests: tuple[JsonObject, ...] = ()

    def file(self, name: str) -> str | None:
        return dict(self.files).get(name)

    def answer(self, call: int = 1) -> str | None:
        """What Codex told the model about its call. None: it never answered."""
        for request in self.requests:
            for item in self._items(request):
                is_answer = as_text(item.get("type")).endswith("_output")
                if is_answer and item.get("call_id") == f"call-{call + self.lookups}":
                    return json.dumps(item.get("output", item.get("tools")), ensure_ascii=False)
        return None

    def told(self, request: int) -> str:
        """What the model reads in this request that is neither its own nor a tool's answer."""
        if request + self.lookups >= len(self.requests):
            return ""
        items = self._items(self.requests[request + self.lookups])
        mine = [i for i in items if i.get("role") in ("developer", "user", "system")]
        return json.dumps(mine, ensure_ascii=False)

    def offers(self) -> tuple[str, ...]:
        return as_texts(self.requests[0].get("tools")) if self.requests else ()

    def outcomes(self, event: str) -> list[str]:
        """What the hooks for this event logged. A line nobody can read is an outcome too."""
        found: list[str] = []
        for line in self.log.splitlines():
            try:
                record = as_object(json.loads(line))
            except ValueError:
                record = {"event": event, "outcome": f"unreadable: {line}"}
            if record.get("event") == event:
                found.append(as_text(record.get("outcome")))
        return found

    @staticmethod
    def _items(request: JsonObject) -> list[JsonObject]:
        items = request.get("input")
        return [as_object(i) for i in items] if isinstance(items, list) else []


# Statements about a session, and whether each is true. None: the session does not tell.
type Facts = dict[str, bool | None]


@dataclass(frozen=True)
class Case:
    name: str
    kind: Kind
    # What fails if this fails. A measurement names what it is about, and fails nothing.
    capabilities: tuple[Capability, ...]
    # What the model says, one item for each request.
    steps: tuple[JsonObject, ...]
    check: Callable[[Seen], Facts]
    # None: the hooks of recipes/dreamship-implement.
    hook: JsonObject | None
    script: str = ALLOW
    model: str = "gpt-5.5"
    # How many of the steps only look for the tool that the next one calls.
    lookups: int = 0
    sabotage: Callable[[Path], None] | None = None
    # Shell, in the workspace, before Codex starts. $HOME is the session's own.
    setup: str = ""
    watch: tuple[str, ...] = ("marker.txt",)
    flags: tuple[str, ...] = ()
    no_flag: str | None = None
    # Point CODEX_HOME into the read-only bundle instead of at a writable copy.
    own_codex_home: bool = False


# --- before the container -------------------------------------------------------


def longest(cases: int, *, jobs: int, seconds: int) -> int:
    """No run takes longer, also if every session of it hangs."""
    each = SETUP_S + seconds + _TEARDOWN_S
    return SETUP_S + _TEARDOWN_S + math.ceil(cases / jobs) * each


def _argv(case: Case, launch: tuple[str, ...]) -> list[str]:
    url = '"$MODEL_URL"'
    provider = (
        f'{{name="scripted",base_url={url},wire_api="responses",requires_openai_auth=false,'
        "supports_websockets=false,request_max_retries=0,stream_max_retries=0}"
    )
    return [
        *("codex", "exec", "--json", "--skip-git-repo-check"),
        # What a phase gets by default. The container is the sandbox.
        *("--sandbox", CODEX_SANDBOX_FLAGS[DEFAULT_PHASE_SANDBOX], "--model", case.model),
        *("-c", 'model_provider="scripted"', "-c", f"model_providers.scripted={provider}"),
        *(flag for flag in launch if flag != case.no_flag),
        *case.flags,
        "Do what you were asked.",
    ]


def _numbered(steps: tuple[JsonObject, ...]) -> list[JsonValue]:
    return [
        step | ({"id": f"said-{n}"} if step["type"] == "message" else {"call_id": f"call-{n}"})
        for n, step in enumerate(steps, 1)
    ]


def prepare(
    root: Path,
    seen_as: str,
    work: str,
    cases: tuple[Case, ...],
    *,
    jobs: int,
    seconds: int,
    policy: str = "/etc/codex",
) -> int:
    """Fill ``root``, which the sessions see as ``seen_as``. They write only below ``work``.

    Returns after how many seconds the driver stops, whatever is still running.
    """
    planned: list[JsonValue] = []
    for case in cases:
        here, there, place = root / case.name, f"{seen_as}/{case.name}", f"{work}/{case.name}"
        recipe = DREAMSHIP if case.hook is None else here / "recipe"
        if case.hook is not None:
            write_recipe(recipe, [case.hook], case.script)
        # Codex adds nothing to the workspace, so there need not be one yet.
        launch = compile_recipe(
            load_recipe(recipe),
            AssumeProven(ADAPTERS[Harness.CODEX]),
            Layout(f"{there}/bundle", f"{place}/state", f"{place}/ws"),
            installed_version="0",
            bundle_dir=here / "bundle",
            workspace_dir=here / "no-workspace",
        )
        if case.sabotage:
            case.sabotage(here / "bundle")
        planned.append(
            {
                "name": case.name,
                "place": place,
                "argv": list(_argv(case, launch.argv)),
                "compiled_codex_home": as_object(dict(launch.env))["CODEX_HOME"],
                "own_codex_home": case.own_codex_home,
                "setup": case.setup,
                "steps": _numbered(case.steps),
                "watch": list(case.watch),
            }
        )
    deadline = longest(len(cases), jobs=jobs, seconds=seconds)
    plan: JsonObject = {
        "jobs": jobs,
        "seconds": seconds,
        "setup_seconds": SETUP_S,
        "deadline": deadline,
        "policy": policy,
        "work": work,
        "cases": planned,
    }
    (root / "plan.json").write_text(json.dumps(plan))
    return deadline


# --- after the container --------------------------------------------------------


@dataclass(frozen=True)
class Result:
    case: Case
    seen: Seen
    facts: Facts

    @property
    def trouble(self) -> str:
        """Why this session proves nothing. Empty: it ran to its end and every call was answered."""
        if self.seen.trouble:
            return self.seen.trouble
        if self.seen.exit != 0:
            return f"codex exited with {self.seen.exit}: {self.seen.stderr[-500:]}"
        if not self.seen.requests:
            return "codex never asked the model"
        calls = [n for n, step in enumerate(self.case.steps, 1) if step["type"] != "message"]
        lost = [n for n in calls if self.seen.answer(n - self.seen.lookups) is None]
        return f"of {len(calls)} calls, these were never answered: {lost}" if lost else ""

    @property
    def holds(self) -> bool:
        return not self.trouble and all(self.facts.values())

    def said(self) -> JsonObject:
        words = {True: "yes", False: "no", None: "inconclusive"}
        saw: JsonObject = {f: words[None if self.trouble else t] for f, t in self.facts.items()}
        return {"saw": saw} | ({"why": self.trouble} if self.trouble else {})

    def explain(self) -> str:
        wrong = "; ".join(fact for fact, is_true in self.facts.items() if not is_true)
        about = ", ".join(self.case.capabilities)
        saw = asdict(self.seen) | {"requests": [r.get("input") for r in self.seen.requests][-1:]}
        text = json.dumps(saw, ensure_ascii=False, indent=2)
        trouble = f"INCONCLUSIVE: {self.trouble}. " if self.trouble else ""
        head = f"{about}: {self.case.kind} {self.case.name} failed. {trouble}NOT TRUE: {wrong}"
        # The start of a request is Codex's own long instructions. What matters is at the end.
        return f"{head}\n{_ends(text)}"


def _ends(text: str, most: int = 6000) -> str:
    return text if len(text) <= most else f"{text[: most // 3]}\n[...]\n{text[-most * 2 // 3 :]}"


@dataclass(frozen=True)
class Report:
    codex: str
    # Who ran it. Root could write where the agent of a real workspace cannot.
    uid: int
    # What is in /etc/codex. It counts for every CODEX_HOME, and may switch our hooks off.
    policy: tuple[str, ...]
    # What went wrong with the run as a whole.
    trouble: str
    results: tuple[Result, ...]

    def about(self, capability: Capability, *kinds: Kind) -> list[Result]:
        return [
            r for r in self.results if capability in r.case.capabilities and r.case.kind in kinds
        ]

    def holds(self, capability: Capability) -> bool:
        evidence = self.about(capability, Kind.EVIDENCE)
        needed = self.about(capability, Kind.EVIDENCE, Kind.CONTROL)
        return bool(evidence) and all(r.holds for r in needed)

    def lines(self) -> list[str]:
        """One line of JSON per capability, then one per measurement."""
        capabilities = [
            {
                "capability": c.value,
                "codex": self.codex,
                "holds": self.holds(c),
                "cases": {r.case.name: r.holds for r in self.about(c, Kind.EVIDENCE, Kind.CONTROL)},
            }
            for c in Capability
        ]
        measured = [
            {"measured": r.case.name, "codex": self.codex, **r.said()}
            for r in self.results
            if r.case.kind is Kind.MEASURED
        ]
        return [json.dumps(line) for line in (*capabilities, *measured)]

    def failures(self) -> list[str]:
        failed = [r for r in self.results if r.case.kind is not Kind.MEASURED and not r.holds]
        run = [f"the run as a whole: {self.trouble}"] if self.trouble else []
        return run + self._policy_failure() + [r.explain() for r in failed]

    def _policy_failure(self) -> list[str]:
        if not self.policy:
            return []
        return [
            f"this machine has settings for every Codex session: {', '.join(self.policy)}. With "
            "allow_managed_hooks_only in requirements.toml Codex drops the hooks of a recipe, and "
            "then no recipe that requires hooks can run here. That is the owner's decision: do "
            "not change it or go around it. Read it before you trust anything below."
        ]


def _seen(raw: JsonObject, case: Case) -> Seen:
    code, requests = raw["exit"], raw["requests"]
    files = as_object(raw["files"]).items()
    return Seen(
        name=case.name,
        trouble=as_text(raw["trouble"]),
        lookups=case.lookups,
        exit=code if isinstance(code, int) else None,
        stdout=as_text(raw["stdout"]),
        stderr=as_text(raw["stderr"]),
        files=tuple((name, text) for name, text in files if isinstance(text, str)),
        log=as_text(raw["log"]),
        requests=tuple(as_object(r) for r in requests) if isinstance(requests, list) else (),
    )


def _records(printed: str) -> Iterable[JsonObject]:
    for line in printed.splitlines():
        try:
            yield as_object(json.loads(line))
        except ValueError:
            # The driver was stopped in the middle of it.
            continue


def judge(printed: str, cases: tuple[Case, ...], trouble: str = "") -> Report:
    """``printed`` is the driver's stdout, whole or up to where it was stopped."""
    machine: JsonObject = {}
    sessions: dict[str, JsonObject] = {}
    for record in _records(printed):
        if "name" in record:
            sessions[as_text(record["name"])] = record
        else:
            machine = record
    results = []
    for case in cases:
        raw = sessions.get(case.name)
        never = Seen(case.name, "the session had not ended when the probe was stopped")
        seen = never if raw is None else _seen(raw, case)
        results.append(Result(case, seen, case.check(seen)))
    uid = machine.get("uid")
    wrong = [t for t in (trouble, as_text(machine.get("trouble"))) if t]
    if not machine:
        wrong.append("the driver printed nothing about the machine")
    return Report(
        # "codex-cli 0.160.1"
        codex=(as_text(machine.get("version")).split() or ["unknown"])[-1],
        uid=uid if isinstance(uid, int) else 0,
        policy=as_texts(machine.get("policy")),
        trouble="; ".join(wrong),
        results=tuple(results),
    )
