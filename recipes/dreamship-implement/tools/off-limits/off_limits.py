#!/usr/bin/env python3
"""Refuse an edit up front, and look at git at the end for what the shell wrote."""

import json
import subprocess
import sys

FILES = (".github/workflows", "harness/sensors/baseline.json")
WHY = (
    "Undo it. A change to a workflow makes every push of this branch fail, and only its owner "
    "may relax a baseline. If your task needs one of these, say so in your answer."
)


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


event = json.load(sys.stdin)
decision, reason = "allow", ""
if event["event"] == "pre-tool":
    decision = "deny"
    reason = f"{', '.join(event['tool']['paths']) or 'this file'} is off limits. {WHY}"
else:
    # Against the commit this workspace started with, so a commit of the agent's counts too.
    # An agent can rewrite that commit. So what decides is this same check after the agent has
    # ended, in a repository the runner has made anew.
    first = git("rev-list", "--max-parents=0", "HEAD").split()[-1]
    changed = git("diff", "--name-only", first, "--", *FILES)
    changed += git("ls-files", "--others", "--", *FILES)
    if changed:
        decision, reason = "deny", f"off limits:\n{changed}{WHY}"
print(json.dumps({"schema": "apss.hook-verdict/v1", "decision": decision, "reason": reason}))
