"""build OPERATION: build the files in this workspace, exactly as they are now.

Prints one JSON object. Exit code: 0 pass, 1 fail, 2 the request was wrong, 3 no answer.
"""

import http.client
import json
import os
import socket
import sys
from pathlib import Path


class Broker(http.client.HTTPConnection):
    def connect(self) -> None:
        # By its bare name, because the path of a socket has room for about 100 bytes.
        os.chdir(Path(__file__).parent)
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect("build.sock")


if len(sys.argv) != 2:
    sys.exit(__doc__)
broker = Broker("broker")
try:
    broker.request("POST", "/", json.dumps({"operation": sys.argv[1]}))
    response = broker.getresponse()
    said = response.read()
    if response.status != 200:
        print(said.decode(errors="replace"))
        sys.exit(2 if response.status == 400 else 3)
    answer = json.loads(said)
except (OSError, ValueError, http.client.HTTPException) as err:
    print(json.dumps({"error": f"no answer from the build broker: {err}"}))
    sys.exit(3)
print(json.dumps(answer, indent=2))
sys.exit({"pass": 0, "fail": 1, "refused": 2}.get(answer["verdict"], 3))
