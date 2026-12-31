#!/usr/bin/env python3
"""Refuse an edit up front, and look at git at the end for what the shell wrote."""

import json
import os
import subprocess
import sys
import tempfile

FILES = (".github/workflows", "harness/sensors/baseline.json")
WHY = (
    "Undo it. A change to a workflow makes every push of this branch fail, and only its owner "
    "may relax a baseline. If your task needs one of these, say so in your answer."
)


def git(*args, **env):
    done = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        check=True,
        env=os.environ | {"LC_ALL": "C"} | env,
    )
    # Git leaves out what it cannot open, and only warns. That is no "nothing changed".
    closed = [line for line in done.stderr.splitlines(True) if "could not open directory" in line]
    return done.stdout + "".join(closed)


event = json.load(sys.stdin)
decision, reason = "allow", ""
if event["event"] == "pre-tool":
    decision = "deny"
    reason = f"{', '.join(event['tool']['paths']) or 'this file'} is off limits. {WHY}"
else:
    # Against the commit this workspace started with, so a commit of the agent's counts too.
    # Whoever runs the hook says which one that is. If nobody does, the repository was made for
    # this run, and it is the first commit.
    # An agent can rewrite that commit. So what decides is this same check after the agent has
    # ended, in a repository the runner has made anew.
    first = event.get("base") or git("rev-list", "--max-parents=0", "HEAD").split()[-1]
    with tempfile.TemporaryDirectory() as place:
        # Not the agent's index: a mark in there can hide a change.
        index = f"{place}/index"
        git("read-tree", first, GIT_INDEX_FILE=index)
        changed = git("diff", "--name-only", first, "--", *FILES, GIT_INDEX_FILE=index)
        changed += git("ls-files", "--others", "--", *FILES, GIT_INDEX_FILE=index)
    if changed:
        decision, reason = "deny", f"off limits:\n{changed}{WHY}"
print(json.dumps({"schema": "apss.hook-verdict/v1", "decision": decision, "reason": reason}))
