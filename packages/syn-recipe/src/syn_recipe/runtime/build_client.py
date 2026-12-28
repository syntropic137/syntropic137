"""build OPERATION: build the files in this workspace, exactly as they are now.

Prints one JSON object. Exit code: 0 pass, 1 fail, 2 the request was wrong, 3 no answer.
"""

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

if len(sys.argv) != 2:
    sys.exit(__doc__)
address = Path(__file__).with_name("build.address").read_text()
body = json.dumps({"operation": sys.argv[1]}).encode()
# The broker is on this machine. A proxy would see its secret address, or lose the request.
direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with direct.open(address, data=body) as response:
        answer = json.load(response)
except urllib.error.HTTPError as err:
    print(err.read().decode(errors="replace"))
    sys.exit(2 if err.code == 400 else 3)
except (OSError, ValueError) as err:
    print(json.dumps({"error": f"no answer from the build broker: {err}"}))
    sys.exit(3)
print(json.dumps(answer, indent=2))
sys.exit({"pass": 0, "fail": 1, "refused": 2}.get(answer["verdict"], 3))
