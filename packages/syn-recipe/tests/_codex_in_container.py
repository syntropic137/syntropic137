"""Runs in the container of ``test_codex_probe.py``: real Codex sessions against a scripted model.

    python3 _codex_in_container.py plan.json

Nothing here judges. It prints what every session did as one JSON document: what the model was
sent, what the files look like after, and what the hooks logged. Standard library only, because
the workspace image has nothing else.

The model speaks the part of the OpenAI Responses API that Codex reads: one POST per step, answered
with server-sent events. What it answers is in the plan, so it always makes the call.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_TEXT = 4000


def _tool_names(tools, inside=""):
    """Every name the model may call. Codex sends namespaces as a tool with tools in it."""
    names = []
    for tool in tools if isinstance(tools, list) else []:
        name = inside + str(tool.get("name") or tool.get("type"))
        nested = _tool_names(tool.get("tools"), f"{name}.")
        names += nested or [name]
    return names


def _offered(body):
    # Some models get their tools as an item of the input instead.
    extra = [i for i in body.get("input", []) if i.get("type") == "additional_tools"]
    return [n for part in (body, *extra) for n in _tool_names(part.get("tools"))]


class Model:
    """One session's model. ``steps`` are output items, one for each request."""

    def __init__(self, steps):
        self.steps, self.requests, self.lock = steps, [], threading.Lock()

    def reply(self, raw):
        body = json.loads(raw)
        with self.lock:
            number = len(self.requests)
            heard = [i for i in body["input"] if i.get("type") != "additional_tools"]
            self.requests.append({"input": heard, "tools": _offered(body)})
        done = {"type": "message", "role": "assistant", "id": f"msg_{number}"}
        done["content"] = [{"type": "output_text", "text": "Done."}]
        item = self.steps[number] if number < len(self.steps) else None
        return self._stream(number, self._fill(item, raw.decode()) if item else done)

    @staticmethod
    def _fill(item, heard):
        """A running command gets its number from Codex, so the script cannot know it."""
        session = re.findall(r"session ID (\d+)", heard)
        return json.loads(
            json.dumps(item).replace(r"\"$SESSION\"", session[-1] if session else "0")
        )

    @staticmethod
    def _stream(number, item):
        usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        name = f"resp_{number}"
        events = (
            {"type": "response.created", "response": {"id": name}},
            {"type": "response.output_item.done", "item": item},
            {"type": "response.completed", "response": {"id": name, "usage": usage}},
        )
        return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


@contextmanager
def serve(model):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            is_ours = self.path.split("?")[0].endswith("/responses")
            self._answer(200, model.reply(raw)) if is_ours else self._answer(404, b"{}")

        def do_GET(self):
            self._answer(404, b"{}")

        def _answer(self, status, body):
            self.send_response(status)
            kind = "text/event-stream" if status == 200 else "application/json"
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()


def _read(path):
    try:
        return path.read_text(errors="replace")
    except OSError:
        return None


def _run(argv, cwd, env, seconds):
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    try:
        out, err = process.communicate(timeout=seconds)
        return process.returncode, out, err
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        out, err = process.communicate()
        return None, out, err


def session(case, seconds):
    place = Path(case["place"])
    workspace, home, codex_home = place / "ws", place / "home", place / "codex-home"
    for folder in (workspace, home):
        folder.mkdir(parents=True)
    env = {**os.environ, "HOME": str(home), "CODEX_API_KEY": "placeholder"}
    if case["own_codex_home"]:
        env["CODEX_HOME"] = case["compiled_codex_home"]
    else:
        # copy(), not copytree(): the copy of a read-only directory would be read-only too.
        codex_home.mkdir()
        for file in Path(case["compiled_codex_home"]).iterdir():
            shutil.copyfile(file, codex_home / file.name)
        env["CODEX_HOME"] = str(codex_home)
    if case["setup"]:
        subprocess.run(["sh", "-ec", case["setup"]], cwd=workspace, env=env, check=True)
    model = Model(case["steps"])
    with serve(model) as url:
        argv = [part.replace("$MODEL_URL", url) for part in case["argv"]]
        code, out, err = _run(argv, workspace, env, seconds)
    return {
        "name": case["name"],
        "exit": code,
        "stdout": out[-MAX_TEXT:],
        "stderr": err[-MAX_TEXT:],
        "files": {name: _read(workspace / name) for name in case["watch"]},
        "log": _read(place / "state/hooks.jsonl") or "",
        "requests": model.requests,
    }


def attempt(case, seconds):
    """One broken session must not hide what the others showed."""
    try:
        return session(case, seconds)
    except Exception as err:
        said = f"the probe itself failed: {type(err).__name__}: {err}"
        nothing = {"exit": None, "stdout": "", "files": {}, "log": "", "requests": []}
        return {"name": case["name"], "stderr": said, **nothing}


def main():
    plan = json.loads(Path(sys.argv[1]).read_text())
    version = subprocess.run(["codex", "--version"], capture_output=True, text=True, check=True)
    with ThreadPoolExecutor(plan["jobs"]) as pool:
        ran = list(pool.map(lambda c: attempt(c, plan["seconds"]), plan["cases"]))
    policy = sorted(str(path) for path in Path(plan["policy"]).glob("*"))
    seen = {"version": version.stdout.strip(), "uid": os.getuid(), "policy": policy}
    print(json.dumps(seen | {"sessions": ran}))


if __name__ == "__main__":
    main()
