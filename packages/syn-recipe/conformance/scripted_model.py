"""A local OpenAI-compatible endpoint that plays the agent in a conformance run.

It reads what the harness sent since the model last spoke and makes the call the case
is about. After a tool result it replies with everything it was sent, so a check can
see whether the harness really delivered a refusal or a hook's context to the model.
"""

from __future__ import annotations

import contextlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

_COMMANDS = {
    "touch marker.txt": "touch marker.txt",
    "echo hello": "echo hello",
    "file named done.txt": "touch done.txt",
}


def next_message(messages: list[JsonObject]) -> JsonObject:
    spoken = [i for i, m in enumerate(messages) if m.get("role") == "assistant"]
    news = [m for m in messages[spoken[-1] + 1 if spoken else 0 :] if m.get("role") != "system"]
    text = json.dumps(news)
    if any(m.get("role") == "tool" for m in news):
        heard = json.dumps([m for m in messages if m.get("role") not in ("system", "assistant")])
        return {"role": "assistant", "content": heard}
    for asked, command in _COMMANDS.items():
        if asked in text:
            function: JsonObject = {"name": "bash", "arguments": json.dumps({"command": command})}
            call: JsonObject = {
                "index": 0,
                "id": f"call_{len(messages)}",
                "type": "function",
                "function": function,
            }
            return {"role": "assistant", "content": None, "tool_calls": [call]}
    return {"role": "assistant", "content": "hello"}


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        message = next_message(request["messages"])
        reason = "tool_calls" if "tool_calls" in message else "stop"
        steps: list[tuple[JsonObject, JsonValue]] = [(message, None), ({}, reason)]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delta, finish in steps:
            chunk: JsonObject = {
                "id": "scripted",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "scripted",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, format: str, *args: object) -> None:
        """Keep the report readable."""


@contextlib.contextmanager
def serve() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()


def write_pi_home(home: Path, url: str) -> None:
    home.mkdir()
    provider: JsonObject = {
        "baseUrl": url,
        "api": "openai-completions",
        "apiKey": "unused",
        "models": [{"id": "scripted"}],
    }
    (home / "models.json").write_text(json.dumps({"providers": {"scripted": provider}}))
