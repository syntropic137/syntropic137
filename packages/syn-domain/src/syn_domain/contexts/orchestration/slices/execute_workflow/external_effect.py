"""Whether an agent's tool call may have reached OUTSIDE its workspace (#2400).

`side_effect_free` answers "did this change the workspace". A phase that
delivers no repo changes (a review) does not care about that: its workspace is
scratch, and a fresh attempt loses nothing in it. What such a phase must not do
twice is what a fresh workspace cannot undo, which is a write to GitHub: a push,
a PR comment or review, a PR or issue edit.

ASKED IN THE DIRECTION THAT FAILS SAFE, like `side_effect_free`, but about a
different boundary. The claim made here is "this stayed inside", and it is made
for everything EXCEPT what may talk to GitHub. Any `gh` call is an effect unless
it is one of the read-only pairs or a plain GET of ``gh api``. Any command that
names both ``git`` and ``push`` is an effect, however it is spelled. Any tool or
item type this module does not know is an effect too: an MCP tool can comment
on a PR as easily as ``gh`` can. The cost of a false "effect" is a review that
does not retry, which is what happened before this module. The cost of a false
"inside" is a second comment on someone's PR.
"""

from __future__ import annotations

import re
import shlex
from pathlib import PurePosixPath

from syn_domain.contexts.orchestration.slices.execute_workflow.side_effect_free import (
    READ_ONLY_GH,
    SHELL_TOOLS,
    unwrap_shell,
)
from syn_shared.codex_stream import CodexItemType

#: Claude tools that act only on the workspace or only read from the web.
#: `Task`/`Agent` are absent: a subagent's calls are not decided here.
_LOCAL_TOOLS: frozenset[str] = frozenset(
    {"Read", "Grep", "Glob", "LS", "Write", "Edit", "MultiEdit", "NotebookEdit", "TodoWrite",
     "Skill", "WebFetch", "WebSearch"}
)  # fmt: skip

#: Codex item types that stay inside the workspace. ``reasoning``, ``todo_list``
#: and ``web_search`` have no `CodexItemType` member.
_LOCAL_CODEX_ITEMS: frozenset[str] = frozenset(
    {CodexItemType.AGENT_MESSAGE, CodexItemType.FILE_CHANGE, "reasoning", "todo_list", "web_search"}
)

#: ``gh`` as a word anywhere: a program, an argument to xargs, inside ``$(...)``.
_GH_WORD = re.compile(r"(?<![\w./-])gh(?![\w-])")
#: Both words anywhere, so ``git -c alias.p=push p`` counts as well as ``git push``.
_GIT_PUSH = re.compile(r"\bgit\b.*\bpush\b", re.DOTALL)
_SEGMENT_SEPARATOR = re.compile(r"\|\|?|&&|;|&|\n")
#: ``gh api`` options that send a body, which makes its default method POST.
_GH_API_BODY: tuple[str, ...] = ("-f", "-F", "--field", "--raw-field", "--input")


def tool_call_reaches_outside(tool_name: str, command: object = None) -> bool:
    """Whether a claude tool call may have written beyond the workspace."""
    if tool_name in SHELL_TOOLS:
        return not isinstance(command, str) or command_reaches_outside(command)
    return tool_name not in _LOCAL_TOOLS


def codex_item_reaches_outside(item_type: object, command: object) -> bool:
    """Whether a codex item may have written beyond the workspace."""
    if item_type == CodexItemType.COMMAND_EXECUTION:
        return not isinstance(command, str) or command_reaches_outside(command)
    return item_type not in _LOCAL_CODEX_ITEMS


def command_reaches_outside(command: str) -> bool:
    """Whether a shell command line may push, or may write to GitHub through ``gh``."""
    script = unwrap_shell(command)
    if script is None:
        return bool(_GH_WORD.search(command) or _GIT_PUSH.search(command))
    if _GIT_PUSH.search(script):
        return True
    return any(
        not _segment_reads_github(segment)
        for segment in _SEGMENT_SEPARATOR.split(script)
        if _GH_WORD.search(segment)
    )


def _segment_reads_github(segment: str) -> bool:
    """A segment that IS a ``gh`` call, and one that only reads."""
    try:
        words = shlex.split(segment)
    except ValueError:
        return False
    if not words or PurePosixPath(words[0]).name != "gh" or len(words) < 2:
        return False
    if words[1] == "api":
        return _gh_api_gets(words[2:])
    return len(words) >= 3 and (words[1], words[2]) in READ_ONLY_GH


def _gh_api_gets(args: list[str]) -> bool:
    """``gh api`` with no body and no method, or with ``GET`` named outright."""
    if any(a.startswith(_GH_API_BODY) for a in args):
        return False
    for index, arg in enumerate(args):
        method = _method_of(arg, args[index + 1 : index + 2])
        if method is not None and method.upper() != "GET":
            return False
    return True


def _method_of(arg: str, following: list[str]) -> str | None:
    if arg in {"-X", "--method"}:
        return following[0] if following else ""
    if arg.startswith("--method="):
        return arg.removeprefix("--method=")
    if arg.startswith("-X"):
        return arg.removeprefix("-X")
    return None
