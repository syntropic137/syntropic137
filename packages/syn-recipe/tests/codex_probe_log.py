"""What the Codex probe writes into the log of a CI job, while it runs.

A red run has to be understood from its log alone: the container is gone, and nothing is uploaded.
So each session gets a group, which GitHub folds, with all that its verdict rests on. The text comes
from a program under test. It is written so that GitHub cannot read any of it as a command.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

from syn_recipe.runtime.hook_dispatch import as_object, as_text

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

# In bytes. A group that is longer loses its middle. The groups of all sessions fit in the total,
# and the verdict, which comes after them, does not count against it.
MOST_IN_A_GROUP = 40_000
MOST_IN_ALL = 4_000_000
_MOST_IN_AN_ITEM = 3000
_SECRET = re.compile(r"TOKEN|SECRET|PASSW|CREDENTIAL|AUTH|KEY", re.I)
_CUT = "\n| [...]\n| "


def plain(text: str) -> str:
    """Printable, and nothing in it is a command for GitHub.

    It reads "::" at the start of a line, and "##[" anywhere. Only a line feed ends a line here: a
    carriage return would end one for GitHub too, so it is spelled out like all that is not visible.
    """
    seen = "".join(
        c if c == "\n" or c.isprintable() else c.encode("unicode_escape").decode() for c in text
    )
    return re.sub(r"^(\s*):(?=:)", r"\1: ", seen.replace("##[", "# #["), flags=re.M)


def _cut(text: str, most: int) -> str:
    """The start and the end of it, in bytes: what went wrong is mostly at the end."""
    raw = text.encode()
    if len(raw) <= most:
        return text
    room = most - len(_CUT)
    head, tail = raw[: room // 3], raw[-(room - room // 3) :]
    return head.decode(errors="ignore") + _CUT + tail.decode(errors="ignore")


def _items(value: JsonValue) -> list[JsonObject]:
    return [as_object(v) for v in value] if isinstance(value, list) else []


def _short(value: JsonValue) -> str:
    return _cut(json.dumps(value, ensure_ascii=False), _MOST_IN_AN_ITEM).replace(_CUT, " [...] ")


def session_text(planned: JsonObject, record: JsonObject) -> str:
    """One session: what was asked of it, each request with what is new in it, and what it left."""
    lines = [
        f"trouble: {as_text(record.get('trouble')) or 'none'}",
        f"exit status: {record.get('exit')}",
        f"command: {_short(planned.get('argv'))}",
    ]
    known, offers = 0, ""
    for number, request in enumerate(_items(record.get("requests")), 1):
        now = (
            f"{_short(request.get('offers'))}, declared in exec: {_short(request.get('declares'))}"
        )
        lines.append(f"request {number}, offered: {'the same' if now == offers else now}")
        items = _items(request.get("input"))
        lines += [f"request {number}, new: {_short(item)}" for item in items[known:]]
        known, offers = len(items), now
    lines += [
        f"file {name}: {_short(text)}" for name, text in as_object(record.get("files")).items()
    ]
    for name in ("log", "stdout", "stderr"):
        text = _cut(as_text(record.get(name)), _MOST_IN_AN_ITEM * 2)
        lines += [f"{'hook log' if name == 'log' else name}:", text or "(empty)"]
    return "\n".join(lines)


class CiLog:
    """``write`` goes past pytest's capture. ``env`` is the environment of the job."""

    def __init__(self, write: Callable[[str], None], env: Mapping[str, str]) -> None:
        self._write = write
        self._left = MOST_IN_ALL
        # None of it reaches the container. If that is ever wrong, it still does not get in here.
        # In JSON a value may look different, and of a long one a text may have only a line.
        secrets = {
            form: name
            for name, value in env.items()
            if _SECRET.search(name)
            for form in (value, json.dumps(value)[1:-1], *value.splitlines())
            if len(form) >= 8
        }
        # The longest first, or what is left of it would stay.
        self._secrets = sorted(secrets.items(), key=lambda s: len(s[0]), reverse=True)

    def redact(self, text: str) -> str:
        """Before anything cuts the text: half a secret is not found any more."""
        for value, name in self._secrets:
            text = text.replace(value, f"[the value of {name}]")
        return text

    def clean(self, text: str) -> str:
        """Everything that leaves the test goes through here: groups, results and failures."""
        return plain(self.redact(text))

    def group(self, title: str, text: str) -> None:
        head = f"::group::{self.clean(title)[:200]}".replace("\n", " ")
        body = _cut(
            "\n".join(f"| {line}" for line in self.clean(text).split("\n")), MOST_IN_A_GROUP
        )
        whole = f"{head}\n{body}\n::endgroup::\n"
        size = len(whole.encode())
        if size > self._left:
            whole = f"{head}: left out, the log is full\n::endgroup::\n"
        self._left -= min(size, self._left)
        self._write(whole)

    def verdict(self, lines: list[str]) -> None:
        self._write("".join(f"{self.clean(line)}\n" for line in lines))


class Diary:
    """Turns the lines of the driver into groups, as they arrive."""

    def __init__(self, log: CiLog, plan: JsonObject) -> None:
        self._log = log
        self._planned = {as_text(case.get("name")): case for case in _items(plan.get("cases"))}
        limits: JsonObject = {k: v for k, v in plan.items() if k != "cases"}
        log.group("codex probe: the plan", f"{json.dumps(limits)}\ncases: {list(self._planned)}")

    def line(self, line: str) -> None:
        line = self._log.redact(line)
        try:
            record = as_object(json.loads(line))
        except ValueError:
            self._log.group("codex probe: a line that is not JSON", line)
            return
        name = as_text(record.get("name"))
        if name not in self._planned:
            self._log.group("codex probe: the machine", json.dumps(record, ensure_ascii=False))
            return
        ended = "inconclusive" if record.get("trouble") else f"exit {record.get('exit')}"
        self._log.group(f"codex probe: {name}, {ended}", session_text(self._planned[name], record))
