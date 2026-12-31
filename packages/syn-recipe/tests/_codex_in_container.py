"""Runs in the container of ``test_codex_probe.py``: real Codex sessions against a scripted model.

    python3 _codex_in_container.py plan.json

Nothing here judges. It prints one line of JSON about the machine, and one about each session as
soon as that session is over: what the model was sent, what the files look like after, and what the
hooks logged. So a session that hangs costs nobody else's result. Every step has a deadline, and so
has the whole run. Standard library only, because the workspace image has nothing else.

The model speaks the part of the OpenAI Responses API that Codex reads: one POST per step, answered
with server-sent events. What it answers is in the plan. Like a real model it can only call what it
was offered: a scripted call to anything else is not made, and the session says so.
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
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_TEXT = 4000
MAX_FILE = 1_000_000
# How long a killed process may take to be gone.
KILLED_S = 5
_CALLS = {"function_call": "function", "custom_tool_call": "custom"}


# --- what the model may call ----------------------------------------------------


def _flat(tools, namespace=""):
    """(type, namespace, tool) of each. "functions" is the namespace of a tool without one."""
    for tool in tools if isinstance(tools, list) else []:
        if tool.get("type") == "namespace":
            yield from _flat(tool.get("tools"), tool.get("name", ""))
        else:
            yield tool.get("type"), "" if namespace == "functions" else namespace, tool


def _offered(body):
    """Tools stand in the request, or in an item of its input, or in what a search found."""
    items = [
        i for i in body["input"] if i.get("type") in ("additional_tools", "tool_search_output")
    ]
    return [found for part in (body, *items) for found in _flat(part.get("tools"))]


def _looked_up(body, steps):
    """What JavaScript of ours found in ``ALL_TOOLS``, where Codex lists what else there is."""
    asked = {s.get("call_id") for s in steps if "ALL_TOOLS" in s.get("input", "")}
    told = [i.get("output") for i in body["input"] if i.get("call_id") in asked]
    return set(re.findall(r"[\w$]+", json.dumps([t for t in told if t is not None])))


def missing(step, body, steps):
    """What this step calls that this request does not offer. None: it may be sent."""
    if step["type"] == "message":
        return None
    offered = _offered(body)
    names = sorted(f"{kind} {space}.{t.get('name', '')}" for kind, space, t in offered)
    if step["type"] == "tool_search_call":
        is_there = any(kind == "tool_search" for kind, _, _ in offered)
        return None if is_there else f"tool_search, of {names}"
    wanted = (_CALLS[step["type"]], step.get("namespace", ""), step["name"])
    found = [t for kind, space, t in offered if (kind, space, t.get("name")) == wanted]
    if not found:
        return "{} {}.{}, of {}".format(*wanted, names)
    if step["name"] != "exec":
        return None
    # Tools inside JavaScript are declared in the description of the tool that runs it.
    described = found[0].get("description", "")
    for name in re.findall(r"await tools\.([\w$]+)\(", step["input"]):
        is_declared = f"declare const tools: {{ {name}(" in described
        if not is_declared and name not in _looked_up(body, steps):
            return f"tools.{name} in exec, described as: {described[-MAX_TEXT:]}"
    return None


# --- the model ------------------------------------------------------------------


class Model:
    """One session's model. ``steps`` are output items, one for each request."""

    def __init__(self, steps):
        self.steps, self.requests, self.lock = steps, [], threading.Lock()
        self.trouble = ""

    def reply(self, raw):
        body = json.loads(raw)
        with self.lock:
            number = len(self.requests)
            heard = [i for i in body["input"] if i.get("type") != "additional_tools"]
            tools = [t.get("name") or kind for kind, _, t in _offered(body)]
            self.requests.append({"input": heard, "tools": tools})
            item = self.steps[number] if number < len(self.steps) else None
            if item and not self.trouble and (what := missing(item, body, self.steps)):
                self.trouble = f"the model was not offered {what}"
            if self.trouble:
                item = None
        done = {"type": "message", "role": "assistant", "id": f"msg_{number}"}
        done["content"] = [{"type": "output_text", "text": "Done."}]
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


# --- one session ----------------------------------------------------------------


# Processes that run now, for the one that has to end them all.
_RUNNING = set()


def _kill(process):
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


def _read(path):
    try:
        with path.open(errors="replace") as file:
            return file.read(MAX_FILE)
    except OSError:
        return None


def run(argv, place, seconds, **more):
    """(exit code or None, stdout, stderr), in at most ``seconds`` and ``KILLED_S``.

    The output goes to files. A pipe stays open as long as any process has it, also one that has
    left the process group, and then reading it to its end can take for ever.
    """
    out, err = place / "stdout", place / "stderr"
    with out.open("wb") as stdout, err.open("wb") as stderr:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
            **more,
        )
        _RUNNING.add(process)
        try:
            code = process.wait(seconds)
        except subprocess.TimeoutExpired:
            code = None
            _kill(process)
            process.wait(KILLED_S)
        finally:
            _RUNNING.discard(process)
    return code, _read(out) or "", _read(err) or ""


def session(case, plan):
    place = Path(case["place"])
    workspace, home, codex_home = place / "ws", place / "home", place / "codex-home"
    for folder in (workspace, home):
        folder.mkdir(parents=True)
    env = {**os.environ, "HOME": str(home), "CODEX_API_KEY": "placeholder"}
    if case["own_codex_home"]:
        env["CODEX_HOME"] = case["compiled_codex_home"]
    else:
        # As README.md tells a caller to do it. The bundle is read-only, and Codex writes there.
        codex_home.mkdir()
        shutil.copyfile(f"{case['compiled_codex_home']}/hooks.json", codex_home / "hooks.json")
        env["CODEX_HOME"] = str(codex_home)
    trouble = ""
    if case["setup"]:
        setup = ["sh", "-ec", case["setup"]]
        code, _, err = run(setup, place, plan["setup_seconds"], cwd=workspace, env=env)
        if code != 0:
            raise RuntimeError(f"the set-up ended with {code}: {err[-MAX_TEXT:]}")
    model = Model(case["steps"])
    with serve(model) as url:
        argv = [part.replace("$MODEL_URL", url) for part in case["argv"]]
        code, out, err = run(argv, place, plan["seconds"], cwd=workspace, env=env)
    if code is None:
        trouble = f"codex had not ended after {plan['seconds']} s"
    return {
        "name": case["name"],
        "trouble": model.trouble or trouble,
        "exit": code,
        "stdout": out[-MAX_TEXT:],
        "stderr": err[-MAX_TEXT:],
        "files": {name: _read(workspace / name) for name in case["watch"]},
        "log": _read(place / "state/hooks.jsonl") or "",
        "requests": model.requests,
    }


def attempt(case, plan):
    """One broken session must not hide what the others showed."""
    try:
        return session(case, plan)
    except Exception as err:
        said = f"the probe itself failed: {type(err).__name__}: {err}"
        nothing = {"exit": None, "stdout": "", "stderr": "", "files": {}, "log": "", "requests": []}
        return {"name": case["name"], "trouble": said, **nothing}
    finally:
        # The workspace is in memory, and every session leaves a CODEX_HOME behind.
        shutil.rmtree(case["place"], ignore_errors=True)


# --- the whole run --------------------------------------------------------------

_PRINTING = threading.Lock()


def tell(record):
    with _PRINTING:
        print(json.dumps(record), flush=True)


def _stop_after(seconds):
    """Ends this process, and with it the container, whatever is still running."""

    def stop():
        print(f"the probe had not ended after {seconds} s", file=sys.stderr, flush=True)
        for process in tuple(_RUNNING):
            _kill(process)
        os._exit(4)

    timer = threading.Timer(seconds, stop)
    timer.daemon = True
    timer.start()


def machine(plan):
    policy = sorted(str(path) for path in Path(plan["policy"]).glob("*"))
    place = Path(plan["work"])
    place.mkdir(parents=True, exist_ok=True)
    try:
        code, out, err = run(["codex", "--version"], place, plan["setup_seconds"])
        trouble = "" if code == 0 else f"codex --version ended with {code}: {err[-MAX_TEXT:]}"
    except OSError as err:
        out, trouble = "", f"codex cannot be started: {err}"
    return {"version": out.strip(), "trouble": trouble, "uid": os.getuid(), "policy": policy}


def main():
    plan = json.loads(Path(sys.argv[1]).read_text())
    _stop_after(plan["deadline"])
    tell(machine(plan))
    with ThreadPoolExecutor(plan["jobs"]) as pool:
        for case in plan["cases"]:
            pool.submit(lambda c=case: tell(attempt(c, plan)))


if __name__ == "__main__":
    main()
