"""tool NAME OPERATION [INPUT=VALUE ...]: use a tool that this job was given.

Without arguments it lists the tools, their operations and what each one takes. A build tool
sees the files of this workspace exactly as they are now, committed or not.
INPUT:=VALUE is for a number, true or false, where INPUT=VALUE is always text.
INPUT@FILE takes the value from a file and INPUT@- from the standard input, exactly as it is
there. Use it for text that is long or has more than one line.
Prints one JSON object. Exit code: 0 pass, 1 fail, 2 refused, 3 no verdict or no answer.
If an operation returns files, "returned_files" has a list under "files", with the path of each, or
says under "refused" why there is none. The paths are outside the project. If the files could not be
fetched, they have no path, and "files_error" says why.
"""

import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

# Longer than the broker takes to give up on a file.
FILE_LIMIT_S = 60


class Broker(http.client.HTTPConnection):
    def connect(self) -> None:
        # By its bare name, because the path of a socket has room for about 100 bytes.
        os.chdir(Path(__file__).parent)
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect("tool.sock")


class File(NamedTuple):
    name: str
    size: int
    digest: str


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


def new_directory(start: Path) -> Path:
    """Beside this program, or among the temporary files if nothing can be written there."""
    try:
        return Path(tempfile.mkdtemp(prefix="files-", dir=Path(__file__).resolve().parent))
    except OSError:
        place = Path(tempfile.gettempdir()).resolve()
    projects = [folder for folder in (start, *start.parents) if (folder / ".git").exists()]
    if any(place.is_relative_to(project) for project in projects):
        raise OSError("there is no place for files outside of the project")
    return Path(tempfile.mkdtemp(prefix="files-", dir=place))


def fetch(file: File, place: Path) -> str:
    """Ask for the bytes with this digest, and believe nothing else."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", file.name):
        raise ValueError("a file has a name that is not allowed")
    broker = Broker("broker")
    broker.connect()
    broker.sock.settimeout(FILE_LIMIT_S)
    broker.request("POST", "/", json.dumps({"file": file.digest}))
    answer, digest, left = broker.getresponse(), hashlib.sha256(), file.size
    # "x": never over a file, nor through a link.
    with (place / file.name).open("xb") as target:
        while left and (part := answer.read(min(left, 256 * 1024))):
            digest.update(part)
            target.write(part)
            left -= len(part)
    broker.close()
    if left or digest.hexdigest() != file.digest:
        raise ValueError(f"{file.name} did not arrive as it was returned")
    return str(place / file.name)


def fetch_all(files: list[File], start: Path) -> list[str]:
    """The path of each, or an error and nothing left behind."""
    place = new_directory(start)
    try:
        return [fetch(file, place) for file in files]
    except BaseException:
        shutil.rmtree(place, ignore_errors=True)
        raise


def here() -> Path:
    """Where the agent is. It may have removed that directory."""
    try:
        return Path.cwd().resolve()
    except OSError:
        return Path("/")


request = read(sys.argv[1:]) if sys.argv[1:] else {}
started_in = here()
broker = Broker("broker")
try:
    broker.request("POST", "/", json.dumps(request))
    answer = json.loads(broker.getresponse().read())
except (OSError, ValueError, http.client.HTTPException) as err:
    print(json.dumps({"error": f"no answer from the tool broker: {err}"}))
    sys.exit(3)
if returned := answer.get("returned_files", {}).get("files"):
    listed = [File(file["name"], file["size"], file["sha256"]) for file in returned]
    try:
        for file, path in zip(returned, fetch_all(listed, started_in), strict=True):
            file["path"] = path
    except (OSError, ValueError, http.client.HTTPException) as err:
        # The verdict stays what it is.
        answer["files_error"] = f"the files could not be fetched: {err}"
print(json.dumps(answer, indent=2))
is_list = "tools" in answer
sys.exit(0 if is_list else {"pass": 0, "fail": 1, "refused": 2}.get(answer.get("outcome"), 3))
