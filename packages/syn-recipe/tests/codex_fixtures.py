"""A program that takes the flags of ``codex`` 0.179.0, asks no model, and prints its events.

It refuses what Codex would refuse. The lists are copied from Codex's source, tag rust-v0.179.0:
``exec/src/cli.rs``, ``exec/src/launch_flags.rs``, ``utils/cli/src/shared_options.rs``,
``config/src/config_toml.rs`` and ``features/src/lib.rs``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from syn_recipe.evals.sandbox import python

if TYPE_CHECKING:
    from pathlib import Path

COMMON = """
import json, os, re, subprocess, sys, time, tomllib
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.179.0")
    sys.exit()
# On stderr, as cli/src/login.rs does. It reads no login: the tests say what it is, one line for
# each time it is asked, of which the last one stays.
if sys.argv[1:3] == ["login", "status"]:
    assert sys.argv[3:] == ["-c", 'forced_login_method="chatgpt"']
    assert Path(os.environ["CODEX_HOME"]).is_dir()
    places = Path(__file__).parent / "asked-in"
    places.open("a").write(json.dumps([os.getcwd(), dict(os.environ)]) + "\\n")
    kinds = Path(__file__).parent / "codex-login"
    said = kinds.read_text().splitlines() if kinds.exists() else ["Logged in using ChatGPT"]
    if said[1:]:
        kinds.write_text("\\n".join(said[1:]))
    print("WARNING: proceeding, even though we could not update PATH", file=sys.stderr)
    print(said[0], file=sys.stderr)
    sys.exit(said[0] == "Not logged in")
SWITCHES = {
    "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
    "--no-subagents", "--dangerously-bypass-hook-trust",
}
VALUES = {"--model", "--sandbox"}
FEATURES = {
    "apps", "plugins", "shell_tool", "view_image", "image_generation", "sleep_tool",
    "tool_suggest", "hooks", "goals", "model_catalog_lookup", "browser_use", "computer_use",
}
SETTINGS = {
    "sandbox_mode", "sandbox_workspace_write.network_access", "approval_policy",
    "forced_login_method", "web_search", "project_doc_max_bytes", "model_reasoning_effort",
    "tools.update_plan.enabled", "tools.experimental_request_user_input.enabled",
    "skills.include_instructions", "include_environment_context",
    "include_permissions_instructions", "instructions",
}
flags, off, settings, rest, words = {}, set(), {}, [], sys.argv[1:]
while words:
    word = words.pop(0)
    if word == "--":
        rest += words
        break
    if word in SWITCHES:
        flags[word] = True
    elif word in VALUES:
        flags[word] = words.pop(0)
    elif word == "--disable":
        off.add(words.pop(0))
    elif word == "-c":
        name, _, value = words.pop(0).partition("=")
        settings[name] = tomllib.loads(f"x = {value}")["x"]
    elif word == "-" or not word.startswith("-"):
        rest.append(word)
    else:
        sys.exit(f"error: unexpected argument '{word}' found")
if unknown := (off - FEATURES) | (settings.keys() - SETTINGS):
    sys.exit(f"unknown: {unknown}")
command = rest.pop(0)

def say(kind, **more):
    print(json.dumps({"type": kind, **more}), flush=True)

# What Codex writes down about its sessions, one for each model.
def keep(models, **total):
    kept = Path(os.environ["CODEX_HOME"]) / "sessions/2026/12/31"
    kept.mkdir(parents=True)
    for number, model in enumerate(models):
        about = {"id": f"helper-{number}" if number else "t", "session_id": "t"}
        count = {"type": "token_count", "info": {"total_token_usage": total}}
        lines = [
            {"type": "session_meta", "payload": about},
            {"type": "turn_context", "payload": {"model": model}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant"}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": None}},
            {"type": "event_msg", "payload": count},
        ]
        text = "".join(json.dumps(x) + "\\n" for x in lines)
        (kept / f"rollout-{number}.jsonl").write_text(text)
    return kept

def item(kind, **more):
    say("item.completed", item={"id": "item_0", "type": kind, **more})
"""

# Runs AGENT like the other fake harnesses. REPORT changes what it says about itself.
ARM = (
    COMMON
    + """
if command == "sandbox":
    if (Path(os.environ["CONTROL"]) / "no-sandbox").exists():
        sys.exit("bwrap: No permissions to create new namespace")
    assert settings["sandbox_mode"] == "workspace-write"
    assert settings["sandbox_workspace_write.network_access"] is True
    sys.exit(subprocess.run(rest).returncode)
(prompt,) = rest
own, control = Path(os.environ["CODEX_HOME"]), Path(os.environ["CONTROL"])
report = json.loads(os.environ.get("REPORT", "{}"))
seen = {
    "flags": flags, "off": sorted(off), "settings": settings, "env": dict(os.environ),
    "home": sorted(p.name for p in own.iterdir()), "hooks": (own / "hooks.json").read_text(),
}
(control / "seen.json").write_text(json.dumps(seen))
total = {"input_tokens": 100, "cached_input_tokens": 60, "cache_write_input_tokens": 10,
         "output_tokens": 7, "reasoning_output_tokens": 3}
kept = keep(report.get("models", [flags["--model"]]), **total)
say("thread.started", thread_id=report.get("thread", "t"))
say("turn.started")
exec(os.environ["AGENT"])
item("command_execution", command="ls", aggregated_output="", exit_code=0, status="completed")
item("agent_message", text="done")
for line in report.get("lines", []):
    print(json.dumps(line) if isinstance(line, dict) else line)
if report.get("ends", True):
    say("turn.completed", usage=total)
sys.exit(int(os.environ.get("AGENT_EXIT", "0")))
"""
)


def install(program: Path, body: str) -> None:
    program.write_text(f"#!{python()}\n{body}")
    program.chmod(0o755)
