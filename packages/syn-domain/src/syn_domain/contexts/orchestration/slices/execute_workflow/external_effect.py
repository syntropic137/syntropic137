"""Whether an agent's tool call may have reached OUTSIDE its workspace (#2400).

FAILS CLOSED: a command touching ``gh`` (after quote removal, so ``g'h'`` too),
or naming ``git`` and ``push``, is an effect unless every ``gh`` segment parses
to a known read and nothing in it is substituted. ``$'...'`` can spell anything,
so it always counts, as do unknown tools and item types.
"""

from __future__ import annotations

import re
import shlex
from pathlib import PurePosixPath

from syn_domain.contexts.orchestration._shared.gh_pr_create import is_gh_pr_create
from syn_domain.contexts.orchestration.slices.execute_workflow.side_effect_free import (
    READ_ONLY_GH,
    SHELL_TOOLS,
    unwrap_shell,
)
from syn_shared.codex_stream import CodexItemType

_LOCAL_TOOLS: frozenset[str] = frozenset(
    {"Read", "Grep", "Glob", "LS", "Write", "Edit", "MultiEdit", "NotebookEdit", "TodoWrite",
     "Skill", "WebFetch", "WebSearch"}
)  # fmt: skip
_LOCAL_CODEX_ITEMS: frozenset[str] = frozenset(
    {CodexItemType.AGENT_MESSAGE, CodexItemType.FILE_CHANGE, "reasoning", "todo_list", "web_search"}
)
_GH_WORD = re.compile(r"(?<![\w-])gh(?![\w-])")
#: Both words anywhere, so ``git -c alias.p=push p`` counts as well as ``git push``.
_GIT_PUSH = re.compile(r"\bgit\b.*\bpush\b", re.DOTALL)
_QUOTING = re.compile(r"[\\'\"]")
_SUBSTITUTION = re.compile(r"\$\(|`|[<>]\(")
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
    plain = _QUOTING.sub("", script or command)
    if "$'" in command or is_gh_pr_create(command) or _GIT_PUSH.search(plain):
        return True
    if not _GH_WORD.search(plain):
        return False
    if script is None or _SUBSTITUTION.search(script):
        return True
    return any(
        not _segment_reads_github(segment)
        for segment in _SEGMENT_SEPARATOR.split(script)
        if _GH_WORD.search(_QUOTING.sub("", segment))
    )


def _segment_reads_github(segment: str) -> bool:
    """A segment that IS a ``gh`` call, and one that only reads."""
    try:
        words = shlex.split(segment)
    except ValueError:
        return False
    if len(words) < 2 or PurePosixPath(words[0]).name != "gh":
        return False
    if words[1] == "api":
        return _gh_api_gets(words[2:])
    return len(words) >= 3 and (words[1], words[2]) in READ_ONLY_GH


def _gh_api_gets(args: list[str]) -> bool:
    return not any(a.startswith((*_GH_API_BODY, "-X", "--method")) for a in args)
