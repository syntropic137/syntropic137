"""Compile a recipe's hooks into a bundle for one harness, and prove it is intact."""

from __future__ import annotations

import hashlib
import json
import shutil
import stat
import tempfile
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.adapters.base import Root, as_json, of_event
from syn_recipe.capabilities import refusals
from syn_recipe.manifest import HookEvent
from syn_recipe.runtime import hook_dispatch

if TYPE_CHECKING:
    from collections.abc import Callable

    from syn_recipe.adapters.base import HarnessAdapter, Layout, NativeConfig
    from syn_recipe.loader import RecipeExtensions
    from syn_recipe.manifest import Hook, HookManifest
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

DIGEST_FILE = "digests.json"


class LaunchRefusedError(RuntimeError):
    """This harness cannot give the recipe what it requires."""


class BundleChangedError(RuntimeError):
    """A compiled file is missing or is not what was compiled."""


@dataclass(frozen=True)
class Launch:
    """What the caller adds to the harness command line and environment."""

    argv: tuple[str, ...]
    env: tuple[tuple[str, str], ...]
    # Hooks whose own result is not the gate. Run `run_exit_gates` after the harness exits.
    exit_gates: tuple[str, ...]


@dataclass(frozen=True)
class GateResult:
    hook: str
    passed: bool
    detail: str
    # False if it crashed, ran out of time or said nothing usable. It has not passed then.
    has_verdict: bool = True


def _hook_argv(recipe: RecipeExtensions, hook: Hook) -> tuple[str, ...]:
    tool = recipe.tool(hook.run.tool)
    command = tool.manifest.command
    if command.startswith("."):
        command = f"{{bundle}}/tools/{tool.ref}/{command.removeprefix('./')}"
    return (command, *tool.manifest.args, *hook.run.args)


def _hooks_json(recipe: RecipeExtensions, manifest: HookManifest, workspace: str) -> str:
    hooks: list[JsonValue] = [
        {
            "id": hook.id,
            "event": hook.event.value,
            "tools": [k.value for k in hook.match.tools] if hook.match else [],
            "paths": list(hook.match.paths) if hook.match else [],
            "argv": list(_hook_argv(recipe, hook)),
            "effect": hook.effect.value,
            "on_failure": hook.on_failure.value,
            "timeout_s": hook.timeout_ms / 1000,
            "max_continuations": hook.max_continuations or 0,
        }
        for hook in manifest.hooks
    ]
    return as_json({"workspace": workspace, "hooks": hooks})


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _stage(
    recipe: RecipeExtensions,
    manifest: HookManifest,
    native: NativeConfig,
    layout: Layout,
    staging: Path,
) -> tuple[str, ...]:
    """Write the whole bundle. Returns the files that also have to go into the workspace."""
    for ref in sorted({h.run.tool for h in manifest.hooks}):
        shutil.copytree(recipe.tool(ref).directory, staging / "tools" / ref)
    runtime = resources.files("syn_recipe.runtime").joinpath("hook_dispatch.py")
    (staging / "hook_dispatch.py").write_bytes(runtime.read_bytes())
    (staging / "hooks.json").write_text(_hooks_json(recipe, manifest, layout.workspace))
    outside: JsonObject = {}
    for file in native.files:
        folder = "workspace" if file.root is Root.WORKSPACE else ""
        draft = staging / folder / file.path
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(file.content)
        if folder:
            outside[file.path] = _digest(draft)
    inside: JsonObject = {
        str(p.relative_to(staging)): _digest(p) for p in sorted(staging.rglob("*")) if p.is_file()
    }
    (staging / DIGEST_FILE).write_text(as_json({"bundle": inside, "workspace": outside}))
    return tuple(outside)


def _publish(draft: Path, target: Path, published: list[Path]) -> None:
    """Put a file in the workspace, complete at once and never over an existing one."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".syn-recipe-") as complete:
        complete.write(draft.read_bytes())
        complete.flush()
        Path(complete.name).chmod(0o644)
        target.hardlink_to(complete.name)
        published.append(target)


def _remove(staging: Path) -> None:
    # A tool directory may be read-only, and then its copy is too.
    for path in (staging, *staging.rglob("*")):
        if path.is_dir():
            path.chmod(0o700)
    shutil.rmtree(staging, ignore_errors=True)


def _check_free(workspace: Path, name: str) -> None:
    target = workspace / name
    if target.exists() or target.is_symlink():
        msg = f"{target} already exists; merging would let the repository change the guards"
        raise FileExistsError(msg)
    for parent in target.parents:
        if parent == workspace:
            return
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            msg = f"{parent} is not a real directory"
            raise FileExistsError(msg)


def tree_digest(
    root: Path, *, but_not: str = "", skip: Callable[[Path], bool] = lambda _: False
) -> str:
    """One id for ``root`` and all that is under it: names, contents and permissions.

    Also for an empty directory, because a tool can look whether it is there. ``but_not`` is a
    name that is left out wherever it is, with everything below. ``skip`` says so for one path.
    """
    total = hashlib.sha256()
    for path in (root, *sorted(root.rglob("*"))):
        name = path.relative_to(root)
        if but_not in name.parts or skip(path):
            continue
        if path.is_symlink():
            total.update(f"{name}\0link\0{path.readlink()}\n".encode())
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0
        if path.is_file():
            total.update(f"{name}\0{mode:o}\0{_digest(path)}\n".encode())
        elif not path.is_symlink():
            kind = "directory" if path.is_dir() else "special"
            total.update(f"{name}\0{kind}\0{mode:o}\n".encode())
    return total.hexdigest()


def refuse_unproven(
    recipe: RecipeExtensions, adapter: HarnessAdapter, installed_version: str
) -> None:
    refused = refusals(recipe.hooks, adapter.support, installed_version) if recipe.hooks else ()
    if refused:
        why = "; ".join(f"{r.capability}: {r.why}" for r in refused)
        msg = f"{adapter.harness} {installed_version} may not run {recipe.root.name}: {why}"
        raise LaunchRefusedError(msg)


def compile_recipe(
    recipe: RecipeExtensions,
    adapter: HarnessAdapter,
    layout: Layout,
    *,
    installed_version: str,
    bundle_dir: Path,
    workspace_dir: Path,
) -> Launch:
    """Write the bundle, or refuse.

    ``bundle_dir`` and ``workspace_dir`` are where to write now; ``layout`` holds the
    same places as the harness will see them. Mount the bundle read-only: the agent
    runs as a user that could otherwise edit its own guards.
    """
    manifest = recipe.hooks
    if manifest is None:
        msg = f"{recipe.root} has no hooks/hooks.yaml"
        raise ValueError(msg)
    refuse_unproven(recipe, adapter, installed_version)
    native = adapter.compile(manifest.hooks, layout)
    if bundle_dir.exists() and any(bundle_dir.iterdir()):
        msg = f"{bundle_dir} is not empty"
        raise FileExistsError(msg)
    for file in native.files:
        if file.root is Root.WORKSPACE:
            _check_free(workspace_dir, file.path)

    # Built beside its final place and renamed last, so a bundle is whole or absent.
    bundle_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{bundle_dir.name}-", dir=bundle_dir.parent))
    published: list[Path] = []
    try:
        for name in _stage(recipe, manifest, native, layout, staging):
            _publish(staging / "workspace" / name, workspace_dir / name, published)
        staging.chmod(0o755)
        staging.rename(bundle_dir)
    except BaseException:
        for path in published:
            path.unlink(missing_ok=True)
        _remove(staging)
        raise
    return Launch(
        argv=native.argv,
        env=native.env,
        exit_gates=tuple(h.id for h in of_event(manifest.hooks, HookEvent.STOP)),
    )


def bundle_digest(bundle_dir: Path) -> str:
    """One id for everything that was compiled. Keep it outside the workspace."""
    return _digest(bundle_dir / DIGEST_FILE)


def verify_bundle(bundle_dir: Path, workspace_dir: Path, expected_digest: str) -> None:
    """Refuse a bundle that is not the one compiled. Call right before launch and after exit."""
    if not (bundle_dir / DIGEST_FILE).is_file() or bundle_digest(bundle_dir) != expected_digest:
        msg = f"{bundle_dir / DIGEST_FILE} changed since it was compiled"
        raise BundleChangedError(msg)
    recorded = hook_dispatch.as_object(json.loads((bundle_dir / DIGEST_FILE).read_text()))
    for root, base in (("bundle", bundle_dir), ("workspace", workspace_dir)):
        for name, digest in hook_dispatch.as_object(recorded[root]).items():
            path = base / name
            try:
                is_same = not path.is_symlink() and path.is_file() and _digest(path) == digest
            except OSError:
                # An agent can close the directory above it.
                is_same = False
            if not is_same:
                msg = f"{path} changed since it was compiled"
                raise BundleChangedError(msg)


def run_exit_gates(recipe: RecipeExtensions, layout: Layout) -> tuple[GateResult, ...]:
    """Repeat every stop hook's check, now that the harness has no say in it.

    A stop hook only nudges: the harness ignores one that crashes, and stops asking at
    the continuation limit. This result is the one that decides whether the work is done.
    Tools are taken from the recipe, not from the bundle the agent could reach.
    """
    return tuple(run_exit_gate(recipe, hook, layout.workspace) for hook in exit_gates(recipe))


def exit_gates(recipe: RecipeExtensions) -> tuple[Hook, ...]:
    return tuple(of_event(recipe.hooks.hooks if recipe.hooks else (), HookEvent.STOP))


def run_exit_gate(
    recipe: RecipeExtensions,
    hook: Hook,
    workspace: str,
    wrap: Callable[[list[str]], list[str]] = lambda argv: argv,
) -> GateResult:
    """One gate. It may run the project's own code, so ``wrap`` can put it into a sandbox."""
    root = str(recipe.root)
    runtime_hook = hook_dispatch.Hook(
        id=hook.id,
        event=hook.event.value,
        tools=(),
        paths=(),
        argv=tuple(wrap([a.replace("{bundle}", root) for a in _hook_argv(recipe, hook)])),
        effect=hook.effect.value,
        on_failure=hook.on_failure.value,
        timeout_s=hook.timeout_ms / 1000,
        max_continuations=0,
    )
    event = hook_dispatch.Event(event="stop", session="", cwd=workspace)
    try:
        verdict = hook_dispatch.run_tool(runtime_hook, event, workspace, 0)
    except hook_dispatch.HookFailure as err:
        return GateResult(hook.id, passed=False, detail=f"no verdict: {err}", has_verdict=False)
    return GateResult(hook.id, passed=verdict.decision == "allow", detail=verdict.text)
