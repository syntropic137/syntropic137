"""What a recipe may say, when a launch is refused, and what the bundle proves."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from recipe_fixtures import ALLOW, CONTEXT, DENY, GUARD, STOP, compile_for, write_recipe

from syn_recipe import bundle
from syn_recipe.adapters import ADAPTERS
from syn_recipe.adapters.base import Layout
from syn_recipe.bundle import (
    BundleChangedError,
    LaunchRefusedError,
    bundle_digest,
    compile_recipe,
    run_exit_gates,
    verify_bundle,
)
from syn_recipe.capabilities import Harness, Support, Tier
from syn_recipe.loader import RecipeError, load_recipe, read_yaml
from syn_recipe.manifest import Capability, ToolInput, ToolManifest

if TYPE_CHECKING:
    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

EXAMPLE = Path(__file__).parents[1] / "examples/verified-builder"


def without(hook: JsonObject, *keys: str) -> JsonObject:
    return {k: v for k, v in hook.items() if k not in keys}


@pytest.mark.parametrize(
    ("hook", "why"),
    [
        (GUARD | {"effect": "continue"}, "cannot continue at pre-tool"),
        (without(GUARD, "match"), "match belongs to tool events"),
        (STOP | {"match": {"tools": ["shell"]}}, "match belongs to tool events"),
        (GUARD | {"effect": "context"}, "only a pre-tool block can deny"),
        (without(STOP, "max_continuations"), "max_continuations"),
        (without(STOP, "verify_after_exit"), "verify_after_exit"),
        (GUARD | {"match": {"tools": ["shell"], "paths": ["a"]}}, "paths cannot scope a shell"),
        (GUARD | {"run": {"tool": "absent"}}, "no tools/absent/tool.yaml"),
        (GUARD | {"surprise": 1}, "Extra inputs"),
    ],
)
def test_a_wrong_hook_is_refused(tmp_path: Path, hook: JsonObject, why: str) -> None:
    with pytest.raises(RecipeError, match=why):
        load_recipe(write_recipe(tmp_path, [hook]))


def test_two_hooks_may_not_share_an_id(tmp_path: Path) -> None:
    with pytest.raises(RecipeError, match="unique"):
        load_recipe(write_recipe(tmp_path, [GUARD, GUARD]))


def test_a_needed_capability_must_be_declared(tmp_path: Path) -> None:
    root = write_recipe(tmp_path, [GUARD])
    file = root / "hooks/hooks.yaml"
    file.write_text(file.read_text().replace("- pre_tool_fail_closed\n", ""))
    with pytest.raises(RecipeError, match="omits pre_tool_fail_closed"):
        load_recipe(root)


@pytest.mark.parametrize("key", ["[a, b]", "!!binary cmVwbw=="])
def test_a_key_that_is_not_plain_is_refused(tmp_path: Path, key: str) -> None:
    (tmp_path / "tool.yaml").write_text(f"{key}: x\n")
    with pytest.raises(RecipeError, match="a key has to be one plain value, on line 1"):
        read_yaml(tmp_path / "tool.yaml", ToolManifest)


@pytest.mark.parametrize("pattern", ["[", "a{4294967296}", "^?a"])
def test_a_broken_pattern_is_named(tmp_path: Path, pattern: str) -> None:
    (tmp_path / "input.yaml").write_text(json.dumps({"type": "string", "pattern": pattern}))
    with pytest.raises(RecipeError, match="is not a regular expression"):
        read_yaml(tmp_path / "input.yaml", ToolInput)


@pytest.mark.parametrize(
    "pattern",
    [
        r"(?=a)a",
        r"(?!a)b",
        r"(?i)a",
        r"(?P<n>a)",
        r"(a)\1",
        r"\Aa",
        r"\w+",
        r"[^]a[b]",
        r"a\-b",
        r"[\d]",
        r"\ba",
        r"a*+",
        r"a++",
        r"(?x)a # b",
        r"\<a",
        r"a{,3}",
        r"[a||b]",
        r"[a&&b]",
        r"[[a]",
        "\\é",
    ],
)
def test_a_pattern_other_implementations_read_differently_is_refused(
    tmp_path: Path, pattern: str
) -> None:
    (tmp_path / "input.yaml").write_text(json.dumps({"type": "string", "pattern": pattern}))
    with pytest.raises(RecipeError, match="not every implementation"):
        read_yaml(tmp_path / "input.yaml", ToolInput)


@pytest.mark.parametrize(
    ("pattern", "value"),
    [
        ("[0-9a-f]{40}", "a" * 40),
        (r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", "org/repo"),
        (r"(?:a|b)+?c", "abc"),
        (r"[a-z0-9]+(\.[0-9]{1,3})*", "v1.20"),
        (r"[\-a]\/[\^b]", "a/^"),
        (r"[^\]\[]*", "x"),
        (r"a{2,}?", "aaa"),
    ],
)
def test_ordinary_patterns_still_work(tmp_path: Path, pattern: str, value: str) -> None:
    (tmp_path / "input.yaml").write_text(json.dumps({"type": "string", "pattern": pattern}))
    assert read_yaml(tmp_path / "input.yaml", ToolInput).accepts(value)


def test_hooks_that_nothing_would_load_are_refused(tmp_path: Path) -> None:
    root = write_recipe(tmp_path, [GUARD])
    (root / "hooks/.env").write_text("TOKEN=x")
    with pytest.raises(RecipeError, match="nothing else"):
        load_recipe(root)
    (root / "hooks/.env").unlink()
    (root / "hooks/hooks.yaml").rename(root / "hooks/hooks.yml")
    with pytest.raises(RecipeError, match=r"holds hooks\.yml"):
        load_recipe(root)
    shutil.rmtree(root / "hooks")
    assert load_recipe(root).hooks is None
    (root / "hooks").symlink_to("nowhere")
    with pytest.raises(RecipeError, match="holds nothing"):
        load_recipe(root)


def test_everything_in_tools_is_a_tool(tmp_path: Path) -> None:
    root = write_recipe(tmp_path, [GUARD])
    (root / "tools/.env").write_text("TOKEN=x")
    with pytest.raises(RecipeError, match="has to be a folder"):
        load_recipe(root)


@pytest.mark.parametrize(
    "command",
    ["bin\\guard.exe", "C:guard.exe", "bin/run", ".bin/run", "./bin/../run", "../run", "./"],
)
def test_a_command_may_not_depend_on_the_workspace(tmp_path: Path, command: str) -> None:
    root = write_recipe(tmp_path, [GUARD])
    (root / "tools/probe/tool.yaml").write_text(
        f"name: probe\ncommand: '{command}'\nprotocol: subprocess\n"
    )
    with pytest.raises(RecipeError, match="has to be a program name"):
        load_recipe(root)


def test_the_tools_folder_may_not_be_a_link(tmp_path: Path) -> None:
    root = write_recipe(tmp_path / "recipe", [GUARD])
    (root / "tools").rename(tmp_path / "elsewhere")
    (root / "tools").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(RecipeError, match="may not be a symlink"):
        load_recipe(root)


@pytest.mark.parametrize("path", ["/src/**", "./a", "a/../b", "a//b", "a/", ""])
def test_a_path_that_can_never_match_is_refused(tmp_path: Path, path: str) -> None:
    guard = {**GUARD, "match": {"tools": ["write"], "paths": [path]}}
    with pytest.raises(RecipeError, match="relative to the workspace"):
        load_recipe(write_recipe(tmp_path, [guard]))


def test_a_second_key_cannot_quietly_win(tmp_path: Path) -> None:
    root = write_recipe(tmp_path, [GUARD])
    file = root / "hooks/hooks.yaml"
    file.write_text(
        file.read_text().replace("on_failure: deny", "on_failure: deny\n  on_failure: warn")
    )
    with pytest.raises(RecipeError, match="duplicate key 'on_failure'"):
        load_recipe(root)


def test_a_binary_key_cannot_quietly_win_either(tmp_path: Path) -> None:
    shutil.copytree(EXAMPLE, tmp_path / "recipe")
    file = next((tmp_path / "recipe/tools").glob("build-service/*.yaml"))
    lines = file.read_text().splitlines(keepends=True)
    at = next(n for n, line in enumerate(lines) if line.strip().startswith("repo:"))
    indent = lines[at][: len(lines[at]) - len(lines[at].lstrip())]
    # After it, because the last of two equal keys wins.
    lines.insert(at + 1, f'{indent}!!binary cmVwbw==: {{type: string, pattern: ".*"}}\n')
    file.write_text("".join(lines))
    with pytest.raises(RecipeError, match="a key has to be one plain value"):
        load_recipe(tmp_path / "recipe")


def test_a_kelvin_sign_does_not_spell_hooks(tmp_path: Path) -> None:
    root = write_recipe(tmp_path, [GUARD])
    with (root / "recipe.yaml").open("a", encoding="utf-8") as f:
        f.write('extra_paths: ["hoo\\u212As"]\n')
    load_recipe(root)


@pytest.mark.parametrize("path", ["./hooks/", "././hooks", "Hooks/a", "/hooks", "hooks/../a"])
def test_hooks_may_not_hide_in_extra_paths(tmp_path: Path, path: str) -> None:
    root = write_recipe(tmp_path, [GUARD])
    with (root / "recipe.yaml").open("a") as f:
        f.write(f"extra_paths: [{path}]\n")
    with pytest.raises(RecipeError, match="extra_paths"):
        load_recipe(root)


@pytest.mark.parametrize("command", ["./../../outside.sh", "./absent.sh"])
def test_a_tool_command_stays_in_its_tool(tmp_path: Path, command: str) -> None:
    root = write_recipe(tmp_path / "recipe", [GUARD])
    (tmp_path / "recipe/outside.sh").write_text("")
    (root / "tools/probe/tool.yaml").write_text(
        f"name: probe\ncommand: {command}\nprotocol: subprocess\n"
    )
    with pytest.raises(RecipeError, match="file in this tool"):
        load_recipe(root)


# --- launch check --------------------------------------------------------------


def try_example(tmp_path: Path, harness: Harness, version: str) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    compile_recipe(
        load_recipe(EXAMPLE),
        ADAPTERS[harness],
        Layout("/bundle", "/state", "/workspace"),
        installed_version=version,
        bundle_dir=tmp_path / "bundle",
        workspace_dir=workspace,
    )


@pytest.mark.parametrize(
    ("harness", "version"),
    [(Harness.CLAUDE, "2.1.358"), (Harness.ANTIGRAVITY, "1.6.4"), (Harness.PI, "1.11.0")],
)
def test_the_example_launches_where_it_was_proven(
    tmp_path: Path, harness: Harness, version: str
) -> None:
    try_example(tmp_path, harness, version)
    assert (tmp_path / "bundle/hooks.json").is_file()


@pytest.mark.parametrize(
    ("harness", "version", "why"),
    [
        (Harness.CODEX, "0.179.0", "not proven here"),
        (Harness.CLAUDE, "2.1.357", "proven on 2.1.358"),
        (Harness.CLAUDE, "2.1.359-beta", "proven on 2.1.358"),
    ],
)
def test_an_unproven_launch_is_refused_and_writes_nothing(
    tmp_path: Path, harness: Harness, version: str, why: str
) -> None:
    with pytest.raises(LaunchRefusedError, match=why):
        try_example(tmp_path, harness, version)
    assert not (tmp_path / "bundle").exists()


def test_every_adapter_states_every_capability() -> None:
    assert all(set(a.support) == set(Capability) for a in ADAPTERS.values())


def test_enforced_cannot_be_claimed_without_a_probe() -> None:
    with pytest.raises(ValueError, match="probed version"):
        Support(Tier.ENFORCED, "trust me")


# --- bundle --------------------------------------------------------------------


def test_codex_is_told_to_block_and_to_keep_a_long_context_whole(tmp_path: Path) -> None:
    compile_for(tmp_path, Harness.CODEX, [GUARD, CONTEXT])
    hooks = json.loads((tmp_path / "bundle/codex-home/hooks.json").read_text())["hooks"]
    ((guard,), (note,)) = (hooks[event][0]["hooks"] for event in ("PreToolUse", "PostToolUse"))
    assert guard["onFailure"] == "block"
    assert "additionalContextLimit" not in guard
    # Above about 2,500 tokens the model would get only a preview.
    assert note["additionalContextLimit"] == 0


def test_an_existing_agy_hooks_file_is_never_overwritten(tmp_path: Path) -> None:
    theirs = tmp_path / "ws/.agents/hooks.json"
    theirs.parent.mkdir(parents=True)
    theirs.write_text("{}")
    with pytest.raises(FileExistsError, match="already exists"):
        compile_recipe(
            load_recipe(EXAMPLE),
            ADAPTERS[Harness.ANTIGRAVITY],
            Layout("/bundle", "/state", "/workspace"),
            installed_version="1.6.4",
            bundle_dir=tmp_path / "bundle",
            workspace_dir=tmp_path / "ws",
        )
    assert theirs.read_text() == "{}"
    assert not (tmp_path / "bundle").exists()


@pytest.mark.parametrize("in_the_way", ["file", "link"])
def test_a_launch_that_cannot_finish_leaves_nothing(tmp_path: Path, in_the_way: str) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    agents = workspace / ".agents"
    agents.write_text("") if in_the_way == "file" else agents.symlink_to(tmp_path)
    with pytest.raises(FileExistsError, match="not a real directory"):
        compile_recipe(
            load_recipe(EXAMPLE),
            ADAPTERS[Harness.ANTIGRAVITY],
            Layout("/bundle", "/state", "/workspace"),
            installed_version="1.6.4",
            bundle_dir=tmp_path / "bundle",
            workspace_dir=workspace,
        )
    assert [p.name for p in tmp_path.iterdir()] == ["ws"]


def test_a_failure_halfway_is_cleaned_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(self: Path, target: Path) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "rename", fail)
    (tmp_path / "ws").mkdir()
    shutil.copytree(EXAMPLE, tmp_path / "ws/recipe")
    read_only = tmp_path / "ws/recipe/tools/protected-paths"
    read_only.chmod(0o555)
    with pytest.raises(OSError, match="disk full"):
        compile_recipe(
            load_recipe(tmp_path / "ws/recipe"),
            ADAPTERS[Harness.ANTIGRAVITY],
            Layout("/bundle", "/state", "/workspace"),
            installed_version="1.6.4",
            bundle_dir=tmp_path / "bundle",
            workspace_dir=tmp_path / "ws",
        )
    assert [p.name for p in tmp_path.iterdir()] == ["ws"]
    read_only.chmod(0o755)
    assert list((tmp_path / "ws/.agents").iterdir()) == []


@pytest.mark.parametrize("name", ["hooks.json", "hook_dispatch.py", "tools/probe/probe.py"])
def test_a_changed_bundle_is_noticed(tmp_path: Path, name: str) -> None:
    compiled = compile_for(tmp_path, Harness.CLAUDE, [GUARD])
    digest = bundle_digest(compiled.bundle)
    verify_bundle(compiled.bundle, compiled.workspace, digest)
    (compiled.bundle / name).write_text("changed")
    with pytest.raises(BundleChangedError, match=name):
        verify_bundle(compiled.bundle, compiled.workspace, digest)


def test_an_agent_that_edits_its_agy_hooks_is_noticed(tmp_path: Path) -> None:
    compiled = compile_for(tmp_path, Harness.ANTIGRAVITY, [GUARD])
    digest = bundle_digest(compiled.bundle)
    (compiled.workspace / ".agents/hooks.json").write_text("{}")
    with pytest.raises(BundleChangedError, match=r"hooks\.json"):
        verify_bundle(compiled.bundle, compiled.workspace, digest)


def test_agy_hooks_that_cannot_be_read_count_as_changed(tmp_path: Path) -> None:
    compiled = compile_for(tmp_path, Harness.ANTIGRAVITY, [GUARD])
    digest = bundle_digest(compiled.bundle)
    (compiled.workspace / ".agents").chmod(0)
    try:
        with pytest.raises(BundleChangedError, match=r"hooks\.json"):
            verify_bundle(compiled.bundle, compiled.workspace, digest)
    finally:
        (compiled.workspace / ".agents").chmod(0o755)


def test_rewriting_the_digests_does_not_help(tmp_path: Path) -> None:
    compiled = compile_for(tmp_path, Harness.CLAUDE, [GUARD])
    digest = bundle_digest(compiled.bundle)
    (compiled.bundle / "digests.json").write_text(json.dumps({"bundle": {}, "workspace": {}}))
    with pytest.raises(BundleChangedError):
        verify_bundle(compiled.bundle, compiled.workspace, digest)


# --- exit gates ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "passed", "detail"),
    [(ALLOW, True, ""), (DENY, False, "no"), ("sys.exit(3)", False, "no verdict: exited 3")],
)
def test_the_exit_gate_decides_without_the_harness(
    tmp_path: Path, script: str, passed: bool, detail: str
) -> None:
    compiled = compile_for(tmp_path, Harness.CLAUDE, [STOP], script)
    shutil.rmtree(compiled.bundle)
    (result,) = run_exit_gates(compiled.recipe, compiled.layout)
    assert (result.hook, result.passed, result.detail) == ("finish", passed, detail)
    assert compiled.launch.exit_gates == ("finish",)


def test_the_workspace_cannot_supply_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_recipe(tmp_path / "recipe", [STOP], DENY)
    monkeypatch.chdir(tmp_path)
    recipe = load_recipe(Path("recipe"))
    workspace = tmp_path / "ws"
    write_recipe(workspace / "recipe", [STOP], ALLOW)
    (result,) = run_exit_gates(recipe, Layout("/b", "/s", str(workspace)))
    assert (result.passed, result.detail) == (False, "no")


def test_a_file_published_just_before_a_failure_is_taken_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def publish(draft: Path, target: Path, published: list[Path]) -> None:
        real(draft, target, published)
        raise OSError("cleanup failed")

    real = bundle._publish
    monkeypatch.setattr(bundle, "_publish", publish)
    (tmp_path / "ws").mkdir()
    with pytest.raises(OSError, match="cleanup failed"):
        compile_recipe(
            load_recipe(EXAMPLE),
            ADAPTERS[Harness.ANTIGRAVITY],
            Layout("/bundle", "/state", "/ws"),
            installed_version="99.0.0",
            bundle_dir=tmp_path / "bundle",
            workspace_dir=tmp_path / "ws",
        )
    assert list((tmp_path / "ws/.agents").iterdir()) == []
