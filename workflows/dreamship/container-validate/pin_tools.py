#!/usr/bin/env python3
# pyright: strict
"""Pin workflow.yaml's tool fetch to a commit and to the tools' sha256s.

usage: uv run python workflows/dreamship/container-validate/pin_tools.py <commit>

The commit must exist in git and contain every tool byte-for-byte as it is in
the working tree; `--check` verifies both the hashes and the pinned commit.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path
from typing import Final

HERE: Final = Path(__file__).resolve().parent
REPO_ROOT: Final = HERE.parents[2]
TOOLS_REL: Final = "workflows/dreamship/container-validate/tools"
WORKFLOWS: Final = (
    HERE / "workflow.yaml",
    HERE.parent / "container-validate-probe/workflow.yaml",
    HERE.parent / "walkthrough-probe/workflow.yaml",
    HERE.parent / "gauntlet-closed-loop/workflow.yaml",
)
TOOLS: Final = (
    "bs_contract.py",
    "bs_coordinator.py",
    "bs_result.py",
    "bs_step.py",
    "bs_supervise.py",
    "walkthrough.mjs",
    "verdict.py",
    "admission_gate.py",
    "tours/awehelm-site.json",
    "tours/awehelm-com.json",
)
_SUMS: Final = re.compile(r"(cat > SHA256SUMS <<'SUMS'\n)(.*?)(\n\s*SUMS\n)", re.S)
_COMMIT: Final = re.compile(r"(syntropic137/syntropic137/)([^/]+)(/workflows/dreamship/)")
_SHA40: Final = re.compile(r"[0-9a-f]{40}")


def sums(indent: str) -> str:
    lines: list[str] = []
    for name in TOOLS:
        digest = hashlib.sha256((HERE / "tools" / name).read_bytes()).hexdigest()
        lines.append(f"{indent}{digest}  {name}")
    return "\n".join(lines)


def _commit_absent_in_shallow_clone(commit: str) -> bool:
    shallow = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "--is-shallow-repository"],
        capture_output=True,
        text=True,
        check=False,
    )
    if shallow.returncode != 0 or shallow.stdout.strip() != "true":
        return False
    present = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "cat-file", "-e", f"{commit}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    return present.returncode != 0


def verify_commit_matches_tree(commit: str, *, allow_shallow_absent: bool = False) -> None:
    if not _SHA40.fullmatch(commit):
        raise SystemExit(f"pinned commit must be a full 40-hex sha, got {commit!r}")
    if allow_shallow_absent and _commit_absent_in_shallow_clone(commit):
        return
    for name in TOOLS:
        res = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "show", f"{commit}:{TOOLS_REL}/{name}"],
            capture_output=True,
            check=False,
        )
        if res.returncode != 0:
            raise SystemExit(f"commit {commit} missing {TOOLS_REL}/{name}")
        tree_sha = hashlib.sha256((HERE / "tools" / name).read_bytes()).hexdigest()
        git_sha = hashlib.sha256(res.stdout).hexdigest()
        if tree_sha != git_sha:
            raise SystemExit(
                f"tool {name} differs at {commit}: git={git_sha[:12]} tree={tree_sha[:12]}"
            )


def _extract_commit(text: str, workflow: Path) -> tuple[str, int]:
    matches = list(_COMMIT.finditer(text))
    if not matches:
        raise SystemExit(f"{workflow} has no pinned tool commit URL")
    commits = {m.group(2) for m in matches}
    if len(commits) != 1:
        raise SystemExit(f"{workflow} has mismatched pinned tool commits: {sorted(commits)}")
    return next(iter(commits)), len(matches)


def pinned(text: str, commit: str | None, workflow: Path) -> str:
    if _SUMS.search(text) is None:
        raise SystemExit(f"{workflow} has no SHA256SUMS heredoc")
    existing, expected_count = _extract_commit(text, workflow)

    def _replace_sums(m: re.Match[str]) -> str:
        indent = re.match(r"\s*", m.group(3).lstrip("\n")).group(0)  # type: ignore[union-attr]
        return m.group(1) + sums(indent) + m.group(3)

    text = _SUMS.sub(_replace_sums, text)
    if commit is not None:
        verify_commit_matches_tree(commit)
        text, count = _COMMIT.subn(lambda m: m.group(1) + commit + m.group(3), text)
        if count != expected_count:
            raise SystemExit(
                f"{workflow} expected {expected_count} pinned tool commit URL(s), replaced {count}"
            )
    else:
        verify_commit_matches_tree(existing, allow_shallow_absent=True)
    return text


def main(argv: list[str]) -> int:
    if argv == ["--check"]:
        stale = [w for w in WORKFLOWS if pinned(w.read_text(), None, w) != w.read_text()]
        print("tools pinned" if not stale else f"tools NOT pinned in {stale}: run pin_tools.py")
        return 0 if not stale else 1
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    for workflow in WORKFLOWS:
        workflow.write_text(pinned(workflow.read_text(), argv[0], workflow))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
