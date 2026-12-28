"""Which calls a hook sees, from each harness's own payload."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from syn_recipe.runtime.hook_dispatch import (
    Hook,
    JsonObject,
    matches,
    read_event,
    workspace_paths,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def hook(tools: tuple[str, ...], paths: tuple[str, ...] = (), on_failure: str = "deny") -> Hook:
    return Hook("h", "pre-tool", tools, paths, ("x",), "block", on_failure, 1.0, 0)


def claude(name: str, tool_input: JsonObject, cwd: str = "/w") -> JsonObject:
    return {"session_id": "s", "cwd": cwd, "tool_name": name, "tool_input": tool_input}


def agy(name: str, args: JsonObject) -> JsonObject:
    return {"conversationId": "s", "cwd": "/w", "toolCall": {"id": "1", "name": name, "args": args}}


PATCH = "*** Begin Patch\n*** Update File: src/a.py\n*** Move to: gen/b.py\n@@\n*** End Patch"


@pytest.mark.parametrize(
    ("harness", "payload", "kind", "paths"),
    [
        ("claude", claude("Write", {"file_path": "/w/a"}), "write", ("/w/a",)),
        ("claude", claude("NotebookEdit", {"notebook_path": "/w/n"}), "edit", ("/w/n",)),
        ("claude", claude("mcp__s__t", {}), "mcp", ()),
        ("codex", claude("apply_patch", {"command": PATCH}), "edit", ("src/a.py", "gen/b.py")),
        ("antigravity", agy("write_file", {"Path": "/w/a", "Content": ""}), "write", ("/w/a",)),
        ("antigravity", agy("edit_file", {"Path": "/w/a"}), "edit", ("/w/a",)),
        ("antigravity", agy("read_file", {"Path": "/w/a"}), "read", ("/w/a",)),
        ("pi", claude("edit", {"path": "a"}), "edit", ("a",)),
        ("claude", claude("TodoWrite", {}), None, ()),
    ],
)
def test_reads_the_tool_call(
    harness: str, payload: JsonObject, kind: str | None, paths: tuple[str, ...]
) -> None:
    event = read_event(harness, "pre-tool", payload)
    assert (event.tool_kind, event.paths) == (kind, paths)


@pytest.mark.parametrize(
    ("path", "cwd", "seen"),
    [
        ("/w/generated/a.py", "/w", True),
        ("/w/x/y/generated/z/a.py", "/w", True),
        ("generated/a.py", "/w/x", True),
        ("/w/x/../generated/a.py", "/w", True),
        ("/w/generated.py", "/w", False),
        ("/w/src/a.py", "/w", False),
        ("/w/GENERATED/a.py", "/w", True),
        ("/W/generated/a.py", "/w", True),
        ("generated/a.py", "sub", True),
        ("a.py", "x/generated", True),
        ("/elsewhere/generated/a.py", "/w", False),
    ],
)
def test_path_patterns(path: str, cwd: str, seen: bool) -> None:
    event = read_event("claude", "pre-tool", claude("Edit", {"file_path": path}, cwd))
    assert matches(hook(("edit",), ("**/generated/**",)), event, "/w") is seen


def test_a_symlink_does_not_hide_a_protected_file(tmp_path: Path) -> None:
    (tmp_path / "generated").mkdir()
    (tmp_path / "innocent").symlink_to("generated")
    payload = claude("Write", {"file_path": f"{tmp_path}/innocent/a"}, str(tmp_path))
    event = read_event("claude", "pre-tool", payload)
    assert matches(hook(("write",), ("generated/**",)), event, str(tmp_path))


def test_dots_after_a_symlink_go_where_the_system_goes(tmp_path: Path) -> None:
    (tmp_path / "generated/sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to("generated/sub")
    payload = claude("Write", {"file_path": f"{tmp_path}/link/../a"}, str(tmp_path))
    event = read_event("claude", "pre-tool", payload)
    assert matches(hook(("write",), ("generated/**",)), event, str(tmp_path))


def test_patch_headers_with_windows_line_ends() -> None:
    patch = PATCH.replace("\n", "\r\n")
    event = read_event("codex", "pre-tool", claude("apply_patch", {"command": patch}))
    assert event.paths == ("src/a.py", "gen/b.py")


def test_a_path_that_cannot_be_read_is_looked_at_only_by_a_guard() -> None:
    event = read_event("claude", "pre-tool", claude("Edit", {"new_name_for_path": "a"}))
    assert matches(hook(("edit",), ("generated/**",)), event, "/w")
    assert not matches(hook(("edit",), ("generated/**",), on_failure="warn"), event, "/w")


@pytest.mark.parametrize("tools", [("shell",), ("write",), ("mcp",)])
def test_a_guard_sees_a_tool_nobody_knows(tools: tuple[str, ...]) -> None:
    renamed = read_event("claude", "pre-tool", claude("NewRunner", {"argv": ["rm", "a"]}))
    assert renamed.tool_kind is None
    assert matches(hook(tools), renamed, "/w")
    assert not matches(hook(tools, on_failure="warn"), renamed, "/w")


@pytest.mark.parametrize(
    ("name", "tool_input"),
    [
        ("edit_mcp_config", {"path": "mcp.json"}),
        ("text_editor", {"command": "create", "path": "mcp.json"}),
    ],
)
def test_a_guessed_kind_does_not_hide_a_tool_from_a_guard(
    name: str, tool_input: dict[str, str]
) -> None:
    event = read_event("claude", "pre-tool", claude(name, tool_input))
    assert matches(hook(("edit",), ("mcp.json",)), event, "/w")
    assert event.paths == ("mcp.json",)


def test_only_a_harness_with_mcp_vouches_for_an_mcp_name() -> None:
    guard = hook(("edit",), ("mcp.json",))
    payload = claude("mcp__edit_config", {"path": "mcp.json"})
    assert matches(guard, read_event("pi", "pre-tool", payload), "/w")
    assert not matches(guard, read_event("claude", "pre-tool", payload), "/w")


def test_a_guard_does_not_see_a_tool_known_to_be_harmless() -> None:
    for harness, payload in (
        ("claude", claude("TodoWrite", {})),
        ("codex", claude("update_plan", {})),
        ("antigravity", agy("search_web", {})),
    ):
        event = read_event(harness, "pre-tool", payload)
        assert not matches(hook(("shell",)), event, "/w")


def test_a_codex_patch_that_adds_a_file_is_a_write_too() -> None:
    event = read_event("codex", "pre-tool", claude("apply_patch", {"command": PATCH}))
    assert matches(hook(("write",), ("gen/**",)), event, "/w")


@pytest.mark.parametrize(
    ("root", "same"),
    [
        ("Caf\u00e9", "CAFE\u0301"),
        ("\u03a3", "\u03c2"),
        ("stra\u00dfe", "STRASSE"),
        ("\u01f0", "J\u030c"),
    ],
    ids=["accent", "sigma", "sharp s", "no capital"],
)
def test_the_same_workspace_spelled_differently_is_still_the_workspace(
    root: str, same: str
) -> None:
    found = workspace_paths(f"/tmp/{root}", f"/tmp/{root}", f"/tmp/{same}/generated/a")
    assert found == {"generated/a"}


@pytest.mark.parametrize("workspace", ["/tmp/W", "/tmp/w"])
@pytest.mark.parametrize(
    ("pattern", "name", "expected"),
    [
        ("stra\u00dfe/**", "stra\u00dfe/a", True),
        ("STRASSE/**", "stra\u00dfe/a", True),
        ("stra\u00dfe/**", "STRASSE/a", True),
        ("?.py", "\u00df.py", True),
        ("STRASSE/?.py", "stra\u00dfe/\u00df.py", True),
        ("??.py", "\u00df.py", False),
        ("s?.py", "\u00df.py", False),
        ("s*.py", "\u00df.py", False),
        ("\u01f0/**", "J\u030c/a", True),
        ("\u01f0\u0323/**", "J\u0323\u030c/a", True),
        ("?/a", "J\u030c/a", True),
        ("generated/**", "generated/\u0301a", True),
        ("src/*.py", "src/\u0301a.py", True),
        ("caf?/*", "CAFE\u0301/a", True),
    ],
)
def test_wildcards_count_the_characters_of_the_real_path(
    workspace: str, pattern: str, name: str, expected: bool
) -> None:
    event = read_event("claude", "pre-tool", claude("Write", {"file_path": f"/tmp/W/{name}"}))
    assert matches(hook(("write",), (pattern,)), event, workspace) is expected
