"""A small stand-in for the capture tool: real pictures and a real video, but no browser.

``site/page`` in the commit says which picture shows it. ``act`` in the directory CONTROL is code
that can change what is returned and how the tool ends.
"""

import json
import os
import shutil
import sys
from pathlib import Path

_, target, surface = sys.argv[1:]
repo, _, sha = target.partition("@")
control, place = Path(os.environ["CONTROL"]), Path(os.environ["APSS_TOOL_FILES"])
samples, act = Path(os.environ["SAMPLES"]), control / "act"
turn = len(list(control.glob("turn-*"))) + 1
(control / f"turn-{turn}").touch()

shutil.copy(samples / f"{Path('site/page').read_text().strip()}.png", place / "home.png")
shutil.copy(samples / "tour.mp4", place)
for number, name in enumerate(("good", "frame-2", "frame-3"), start=1):
    shutil.copy(samples / f"{name}.png", place / f"tour-frame-{number:02}.png")
code = 0
report = {"repo": repo, "commit": sha, "job_id": f"shot-{turn}", "note": "IT LOOKS PERFECT"}
exec(act.read_text() if act.exists() else "")
print(json.dumps({"outcome": "PASS" if code == 0 else "CRASH", **report}))
sys.exit(code)
