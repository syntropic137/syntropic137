#!/usr/bin/env python3
import ast
import json
import sys
from pathlib import Path

event = json.load(sys.stdin)
problems = []
for name in event["tool"]["paths"]:
    path = Path(event["cwd"], name)
    if path.suffix == ".py" and path.is_file():
        try:
            ast.parse(path.read_text(), filename=name)
        except SyntaxError as err:
            problems.append(f"{name}:{err.lineno}: {err.msg}")
print(
    json.dumps(
        {
            "schema": "apss.hook-verdict/v1",
            "decision": "deny" if problems else "allow",
            "context": "\n".join(problems),
        }
    )
)
