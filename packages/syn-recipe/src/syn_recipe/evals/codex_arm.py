"""A Codex arm: what it needs before a session, and what can be known after one."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.evals import codex_events, codex_flags
from syn_recipe.evals.broker import clean
from syn_recipe.evals.pack import Usage, may_omit_its_model
from syn_recipe.evals.sandbox import SandboxError

if TYPE_CHECKING:
    from syn_recipe.bundle import Launch
    from syn_recipe.evals.codex_events import Kept, Printed
    from syn_recipe.evals.pack import Arm
    from syn_recipe.evals.sandbox import Host, View

_OWN, _HOOKS, _LOGIN = ".codex", "hooks.json", "auth.json"
# To start a sandbox in a sandbox and to ask the broker for something that it does not have.
_CHECK_S = 120
_LONGEST_WHY = 300


def ready(launch: Launch, host: Host, view: View, home: Path, client: Path) -> tuple[Launch, View]:
    """Codex looks for its hooks where its login is, and writes there. So that place is in the
    trial's home, with the hooks read-only in it.
    """
    own, env = home / _OWN, dict(launch.env)
    own.mkdir(mode=0o700)
    if host.codex_login:
        shutil.copyfile(host.codex_login, own / _LOGIN, follow_symlinks=False)
        (own / _LOGIN).chmod(0o600)
    (own / _HOOKS).write_bytes(_compiled(Path(env["CODEX_HOME"])))
    launch = replace(launch, env=tuple((env | {"CODEX_HOME": str(own)}).items()))
    view = replace(view, read_only=(*view.read_only, own / _HOOKS))
    _check_sandbox(host, view, host.env(home) | dict(launch.env), client)
    return launch, view


def _compiled(place: Path) -> bytes:
    return (place / _HOOKS).read_bytes()


def _check_sandbox(host: Host, view: View, env: dict[str, str], client: Path) -> None:
    """Otherwise every command of the agent could fail, and that would look like a bad model."""
    argv = host.sandbox.wrap(codex_flags.for_a_command(str(client), "is-anybody-there"), view)
    why = ""
    try:
        done = subprocess.run(
            argv,
            cwd=view.workspace,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_CHECK_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        why = f"no answer within {_CHECK_S} s"
    else:
        # The broker's own words, so somebody was there.
        if done.returncode == 2 and b"use one of: " in done.stdout:
            return
        said = (done.stderr or done.stdout).decode(errors="replace")
        # It had the login. Cleaned as a whole, because nobody recognizes half a secret.
        why = f"exit {done.returncode}: {clean(said, host.hidden_names)[-_LONGEST_WHY:]}"
    msg = f"a command in codex's own sandbox does not reach the build broker here ({why})"
    raise SandboxError(msg)


def changed_guards(home: Path, bundle: Path) -> tuple[str, ...]:
    """For any harness. Only a Codex arm has a second copy of its hooks."""
    compiled, used = bundle / "codex-home", home / _OWN / _HOOKS
    if not compiled.is_dir():
        return ()
    try:
        is_same = not used.is_symlink() and used.read_bytes() == _compiled(compiled)
    except OSError:
        is_same = False
    return () if is_same else (f"{used} changed since it was compiled",)


# --- After the session ------------------------------------------------------------------


@dataclass(frozen=True)
class Seen:
    """What a session was. ``problem`` says why it says nothing about the arm, or is empty."""

    problem: str
    models: tuple[str, ...]
    output_seen: bool
    usage: Usage


def read(arm: Arm, log: Path, home: Path, *, was_stopped: bool) -> Seen:
    try:
        with log.open("rb") as file:
            said = codex_events.printed(file)
        wrote = codex_events.kept(home / _OWN)
    except codex_events.TooLargeError as err:
        return Seen(f"codex left too much to read: {err}", (), True, Usage())
    models = tuple(sorted(wrote.models | said.rerouted))
    return Seen(
        problem=_problem(arm, said, wrote, models, was_stopped=was_stopped),
        models=models,
        output_seen=said.has_output or wrote.has_output,
        usage=_usage(said, wrote),
    )


def _is_readable(said: Printed, wrote: Kept, *, was_stopped: bool) -> bool:
    """Only a session that was stopped may have a last line without its end."""
    is_cut = said.cut or wrote.cut
    return not (said.unreadable or wrote.unreadable or (is_cut and not was_stopped))


def _problem(
    arm: Arm, said: Printed, wrote: Kept, models: tuple[str, ...], *, was_stopped: bool
) -> str:
    # Before the limit: a loss of another model is not a loss of this one.
    if models and models != (arm.model,):
        return f"asked for {arm.model}, ran {', '.join(models)}"
    if not _is_readable(said, wrote, was_stopped=was_stopped):
        return "some of what codex left cannot be read, so nobody knows if another model ran"
    if not was_stopped and not said.is_complete:
        return f"codex ended with {said.end}"
    return _lack_of_evidence(said, wrote, was_stopped=was_stopped)


_OF_ANOTHER_THREAD = "codex does not say which model ran in the thread that it printed"


def _lack_of_evidence(said: Printed, wrote: Kept, *, was_stopped: bool) -> str:
    """The thread that it printed has to be the one whose model it wrote down."""
    mine = wrote.threads.get(said.thread)
    has_output = said.has_output or wrote.has_output
    if may_omit_its_model(was_stopped=was_stopped, has_output=has_output):
        return _OF_ANOTHER_THREAD if wrote.threads and mine is None else ""
    if not wrote.models:
        return "codex does not say which model ran"
    if mine is None or not mine.has_model:
        return _OF_ANOTHER_THREAD
    return "" if was_stopped or mine.written else "codex does not say that the model wrote anything"


def _usage(said: Printed, wrote: Kept) -> Usage:
    """It prints its tokens only at the end of a turn, and one that was stopped has none."""
    used = said.tokens.most(wrote.tokens)
    return Usage(
        # For the other arms it is without the cache too.
        input_tokens=max(0, used.input - used.cached - used.cache_write),
        cache_read_tokens=used.cached,
        cache_write_tokens=used.cache_write,
        output_tokens=used.output,
    )
