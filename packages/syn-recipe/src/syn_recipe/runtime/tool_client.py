"""tool NAME OPERATION [INPUT=VALUE ...]: use a tool that this job was given.

Without arguments it lists the tools, their operations and what each one takes. A build tool
sees the files of this workspace exactly as they are now, committed or not.
INPUT:=VALUE is for a number, true or false, where INPUT=VALUE is always text.
INPUT@FILE takes the value from a file and INPUT@- from the standard input, exactly as it is
there. Use it for text that is long or has more than one line.
Prints one JSON object. Exit code: 0 pass, 1 fail, 2 refused, 3 no verdict or no answer.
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
        self.sock.connect("tool.sock")


def pair(word: str) -> tuple[str, str, object]:
    """INPUT=VALUE in three parts, as from ``partition``."""
    name, is_set, value = word.partition("=")
    if (is_set or "@" not in word) and not name.endswith(":"):
        return name, is_set, value
    try:
        if is_set:
            return name[:-1], is_set, json.loads(value)
        name, _, place = word.partition("@")
        raw = sys.stdin.buffer.read() if place == "-" else Path(place).read_bytes()
        return name, "@", raw.decode("utf-8")
    except (OSError, ValueError) as err:
        print(json.dumps({"outcome": "refused", "detail": f"{word}: {err}"}))
        sys.exit(2)


def read(words: list[str]) -> dict[str, object]:
    pairs = [pair(word) for word in words[2:]]
    names = {name for name, _, _ in pairs}
    if len(words) < 2 or len(names) != len(pairs) or not all(is_set for _, is_set, _ in pairs):
        print(json.dumps({"outcome": "refused", "detail": __doc__}))
        sys.exit(2)
    inputs = {name: value for name, _, value in pairs}
    return {"tool": words[0], "operation": words[1], "inputs": inputs}


request = read(sys.argv[1:]) if sys.argv[1:] else {}
broker = Broker("broker")
try:
    broker.request("POST", "/", json.dumps(request))
    answer = json.loads(broker.getresponse().read())
except (OSError, ValueError, http.client.HTTPException) as err:
    print(json.dumps({"error": f"no answer from the tool broker: {err}"}))
    sys.exit(3)
print(json.dumps(answer, indent=2))
is_list = "tools" in answer
sys.exit(0 if is_list else {"pass": 0, "fail": 1, "refused": 2}.get(answer.get("outcome"), 3))
