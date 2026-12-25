#!/usr/bin/env python3
"""One tool, two hooks: refuse an edit up front, and check git at stop for shell writes."""

import json
import subprocess
import sys

event = json.load(sys.stdin)
decision, reason = "allow", ""
if event["event"] == "pre-tool":
    decision = "deny"
    reason = f"{', '.join(event['tool']['paths']) or 'this file'} is generated; change its source"
else:
    changed = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all", "--", ":(glob)**/generated/**"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if changed:
        decision, reason = "deny", f"generated files differ from the last commit:\n{changed}"
print(json.dumps({"schema": "apss.hook-verdict/v1", "decision": decision, "reason": reason}))
