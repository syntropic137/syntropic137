#!/usr/bin/env python3
# pyright: strict
"""Pin workflow.yaml's tool fetch to a commit and to the tools' sha256s.

usage: uv run python workflows/dreamship/container-validate/pin_tools.py <commit>

The commit must be pushed and contain the tools byte-for-byte as they are in
the working tree; `--check` verifies the YAML already matches the files.
"""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path
from typing import Final

HERE: Final = Path(__file__).resolve().parent
WORKFLOWS: Final = (
    HERE / "workflow.yaml",
    HERE.parent / "container-validate-probe" / "workflow.yaml",
    HERE.parent / "gauntlet-closed-loop" / "workflow.yaml",
    HERE.parent / "walkthrough-probe" / "workflow.yaml",
)
TOOLS: Final = (
    "bs_step.py",
    "walkthrough.mjs",
    "verdict.py",
    "admission_gate.py",
    "tours/awehelm-site.json",
    "tours/awehelm-com.json",
)
_SUMS: Final = re.compile(r"(cat > SHA256SUMS <<'SUMS'\n)(.*?)(\n\s*SUMS\n)", re.S)
_COMMIT: Final = re.compile(r"(syntropic137/syntropic137/)([^/]+)(/workflows/dreamship/)")


def sums(indent: str) -> str:
    lines: list[str] = []
    for name in TOOLS:
        digest = hashlib.sha256((HERE / "tools" / name).read_bytes()).hexdigest()
        lines.append(f"{indent}{digest}  {name}")
    return "\n".join(lines)


def pinned(text: str, commit: str | None) -> str:
    match = _SUMS.search(text)
    if match is None:
        raise SystemExit("workflow.yaml has no SHA256SUMS heredoc")
    indent = re.match(r"\s*", match.group(3).lstrip("\n")).group(0)  # type: ignore[union-attr]
    text = _SUMS.sub(lambda m: m.group(1) + sums(indent) + m.group(3), text)
    if commit is not None:
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise SystemExit("commit must be a full 40-hex sha")
        text = _COMMIT.sub(lambda m: m.group(1) + commit + m.group(3), text)
    return text


def main(argv: list[str]) -> int:
    if argv == ["--check"]:
        stale = [w for w in WORKFLOWS if pinned(w.read_text(), None) != w.read_text()]
        print("tools pinned" if not stale else f"tools NOT pinned in {stale}: run pin_tools.py")
        return 0 if not stale else 1
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    for workflow in WORKFLOWS:
        workflow.write_text(pinned(workflow.read_text(), argv[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
