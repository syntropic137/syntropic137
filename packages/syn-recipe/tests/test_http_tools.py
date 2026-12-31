"""A tool that is only a description, in a real job, with a real HTTP server on a Unix socket."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingUnixStreamServer
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
import yaml
from test_http_contract import ISSUES, described, one
from test_job_tools import Setup

from syn_recipe.evals.broker import Door
from syn_recipe.evals.sockets import LONGEST_REQUEST
from syn_recipe.http_manifest import HttpContract
from syn_recipe.jobs import http_call
from syn_recipe.jobs.broker import Desk
from syn_recipe.jobs.http_call import CONNECTORS, call_http
from syn_recipe.jobs.registry import Grant, NotSettledError, settle
from syn_recipe.jobs.run import run
from syn_recipe.loader import load_recipe

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from syn_recipe.evals.broker import Submission
    from syn_recipe.jobs.broker import Ask
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue
    from syn_recipe.tools import ToolResult

pytestmark = pytest.mark.unit


@dataclass(frozen=True)
class Seen:
    method: str
    target: str
    headers: dict[str, str]
    body: bytes


def answer(to: BaseHTTPRequestHandler, status: int, body: bytes, **headers: str) -> None:
    to.send_response(status)
    for name, value in headers.items():
        to.send_header(name.replace("_", "-"), value)
    to.send_header("Content-Length", str(len(body)))
    to.end_headers()
    to.wfile.write(body)


def _says_nothing_special(to: BaseHTTPRequestHandler) -> None:
    answer(to, 200, b'{"found": []}')


@dataclass
class Service:
    """Answers every request with ``say``, and keeps what it saw."""

    place: Path
    seen: list[Seen] = field(default_factory=list)
    say: Callable[[BaseHTTPRequestHandler], object] = _says_nothing_special


@pytest.fixture
def service() -> Iterator[Service]:
    # Not in tmp_path: the path of a socket has room for about 100 bytes.
    root = Path(tempfile.mkdtemp(dir="/tmp"))
    here = Service(root / "s")

    class Handler(BaseHTTPRequestHandler):
        def _any(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            headers = {name.lower(): value for name, value in self.headers.items()}
            here.seen.append(Seen(self.command, self.path, headers, body))
            here.say(self)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _any

        def log_message(self, format: str, *args: object) -> None:
            """Nobody reads it."""

    class Server(ThreadingUnixStreamServer):
        daemon_threads = True
        block_on_close = False

        def handle_error(self, request: object, client_address: object) -> None:
            """A client that hangs up is what some tests are about."""

    with Server(str(here.place), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield here
        server.shutdown()
    shutil.rmtree(root)


# --- one call -----------------------------------------------------------------


def send(
    service: Service,
    operation: str = "search",
    manifest: JsonObject = ISSUES,
    **inputs: JsonValue,
) -> ToolResult:
    contract = HttpContract.model_validate(manifest["contract"])
    given: JsonObject = inputs or {"text": "a", "limit": "5"}
    until = time.monotonic() + contract.timeout_s
    return call_http(contract, operation, given, service.place, nullcontext(), until)


def test_each_input_is_encoded_for_its_place(service: Service) -> None:
    text = 'a&limit=9 b/c?d#e%2f+"é\\'
    send(service, text=text, limit="5")
    send(service, "comment", id="7 é?x=1&y#z;v", text=text)
    search, comment = service.seen
    assert (search.method, search.body) == ("GET", b"")
    assert search.target == (
        "/v1/issues?q=a%26limit%3D9%20b%2Fc%3Fd%23e%252f%2B%22%C3%A9%5C&limit=5&state=open"
    )
    assert comment.method == "POST"
    assert comment.target == "/v1/issues/7%20%C3%A9%3Fx%3D1%26y%23z%3Bv/comments"
    assert json.loads(comment.body) == {"body": text, "tags": ["bot", {"by": text}], "draft": False}
    assert comment.headers["content-type"] == "application/json"


def test_a_value_that_looks_like_an_input_stays_a_value(service: Service) -> None:
    send(service, text="{limit}", limit="5")
    send(service, "comment", id="{text}", text="{id}")
    assert "q=%7Blimit%7D&" in service.seen[0].target
    assert "/%7Btext%7D/" in service.seen[1].target
    assert json.loads(service.seen[1].body)["body"] == "{id}"


def test_dots_inside_a_segment_are_fine(service: Service) -> None:
    send(service, "comment", id="v1.2..3", text="x")
    assert service.seen[0].target == "/v1/issues/v1.2..3/comments"


def test_the_request_names_the_connector_and_carries_nothing_of_ours(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    assert send(service).outcome == "pass"
    assert service.seen[0].headers == {
        "host": "issues.tool.syn",
        "accept": "application/json",
        "accept-encoding": "identity",
        "connection": "close",
        "x-syn-tools-delivery": "proxy-injected",
    }


@pytest.mark.parametrize(
    ("status", "outcome", "retry"),
    [
        (200, "pass", "never"),
        (404, "fail", "after-change"),
        (429, "no-verdict", "inspect-first"),
        (201, "unknown", "inspect-first"),
        (500, "unknown", "inspect-first"),
    ],
)
def test_the_status_says_what_happened(
    service: Service, status: int, outcome: str, retry: str
) -> None:
    service.say = lambda to: answer(to, status, b'{"a": 1}')
    result = send(service)
    assert (result.outcome, result.retry, result.status) == (outcome, retry, status)
    assert (result.exit_code, result.data) == (None, {"body": {"a": 1}})
    assert result.as_json()["status"] == status


@pytest.mark.parametrize("status", [200, 404, 429])
@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"ok",
        b"[1",
        b"nul",
        b'{"a": 1} x',
        b'{"a": 1, "a": 2}',
        b'{"a": NaN}',
        b'{"a": "\xff"}',
    ],
)
def test_what_is_not_one_json_value_is_no_verdict(
    service: Service, status: int, body: bytes
) -> None:
    service.say = lambda to: answer(to, status, body)
    result = send(service)
    assert (result.outcome, result.status, result.data) == ("unknown", status, {})
    assert "was not one valid JSON value" in result.detail


def test_a_redirect_is_not_followed(service: Service) -> None:
    service.say = lambda to: answer(to, 302, b"{}", Location="/v1/other", Set_Cookie="a=b")
    assert (send(service).outcome, len(service.seen)) == ("unknown", 1)
    # And a cookie of one answer is in no later request.
    send(service)
    assert "cookie" not in service.seen[1].headers


def test_what_comes_right_after_a_204_is_seen(service: Service) -> None:
    def say(to: BaseHTTPRequestHandler) -> None:
        to.wfile.write(b"HTTP/1.1 204 No Content\r\n\r\n")
        # Not in the same read as the head.
        time.sleep(0.05)
        to.wfile.write(b"{}")

    # Later: one of a few has to be seen, on a machine that is slow too.
    service.say = say
    seen = [send(service, "comment", _DONE, id="7", text="x").outcome for _ in range(5)]
    assert "unknown" in seen


@pytest.mark.parametrize("delivery", ["none", "proxy-injected"])
def test_the_connector_is_told_what_the_contract_says(service: Service, delivery: str) -> None:
    send(service, manifest=described(credential={"ref": "issues", "delivery": delivery}))
    assert service.seen[0].headers["x-syn-tools-delivery"] == delivery


def test_the_time_is_checked_right_before_the_first_byte(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = http_call._send

    def late(connection: http_call._Connection, sent: http_call._Sent, delivery: str) -> None:
        connection.connect()
        time.sleep(1.1)
        real(connection, sent, delivery)

    monkeypatch.setattr(http_call, "_send", late)
    result = send(service, manifest=described(timeout_s=1))
    assert (result.outcome, result.retry) == ("refused", "after-change")
    time.sleep(0.2)
    assert service.seen == []


@pytest.mark.parametrize("name", ["gzip", "deflate", "br", "identity, gzip"])
def test_a_compressed_answer_is_refused(service: Service, name: str) -> None:
    # Readable, so only its header can be the reason.
    service.say = lambda to: answer(to, 200, b'{"a": 1}', Content_Encoding=name)
    result = send(service)
    assert (result.outcome, result.data) == ("unknown", {})
    assert "compressed" in result.detail


def test_a_compressed_answer_that_does_not_say_so_is_not_unpacked(service: Service) -> None:
    service.say = lambda to: answer(to, 200, gzip.compress(b'{"a": 1}'))
    assert send(service).outcome == "unknown"


def test_an_answer_can_say_that_it_is_not_compressed(service: Service) -> None:
    service.say = lambda to: answer(to, 200, b"{}", Content_Encoding="Identity")
    assert send(service).outcome == "pass"


@pytest.mark.parametrize("is_chunked", [False, True])
def test_a_long_answer_is_not_read_to_its_end(service: Service, is_chunked: bool) -> None:
    sent: list[int] = []
    length = ("Content-Length", str(256 * 2**20))

    def say(to: BaseHTTPRequestHandler) -> None:
        to.protocol_version = "HTTP/1.1"
        to.send_response(200)
        to.send_header(*(("Transfer-Encoding", "chunked") if is_chunked else length))
        to.end_headers()
        part = b" " * 2**20
        for _ in range(256):
            to.wfile.write(b"100000\r\n" + part + b"\r\n" if is_chunked else part)
            sent.append(1)

    service.say = say
    result = send(service)
    assert (result.outcome, result.status) == ("unknown", 200)
    assert "longer than" in result.detail
    time.sleep(0.2)
    assert len(sent) < 20


@pytest.mark.parametrize(("more", "outcome"), [(0, "pass"), (1, "unknown")])
def test_the_limit_of_an_answer_is_4_mib(service: Service, more: int, outcome: str) -> None:
    empty = b'{"a": ""}'
    body = empty.replace(b'""', b'"' + b"x" * (4 * 2**20 - len(empty) + more) + b'"')
    assert len(body) == 4 * 2**20 + more
    service.say = lambda to: answer(to, 200, body)
    assert send(service).outcome == outcome


def _drip_headers(to: BaseHTTPRequestHandler) -> None:
    to.wfile.write(b"HTTP/1.1 200 OK\r\n")
    for number in range(99):
        to.wfile.write(f"X-{number}: a\r\n".encode())
        time.sleep(0.2)


def _drip_body(to: BaseHTTPRequestHandler) -> None:
    to.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n")
    for _ in range(99):
        to.wfile.write(b" ")
        time.sleep(0.2)


_PASS: JsonObject = {"class": "pass", "retry": "never"}
_DONE = described(statuses=[{"status": 200} | _PASS, {"status": 204} | _PASS])


def _say_nothing(_: BaseHTTPRequestHandler) -> None:
    time.sleep(20)


@pytest.mark.parametrize("say", [_say_nothing, _drip_headers, _drip_body])
def test_there_is_one_deadline_for_the_whole_call(
    service: Service, say: Callable[[BaseHTTPRequestHandler], None]
) -> None:
    service.say = say
    started = time.monotonic()
    result = send(service, manifest=described(timeout_s=1))
    assert 0.9 < time.monotonic() - started < 15
    assert (result.outcome, result.retry) == ("unknown", "inspect-first")
    assert (result.detail, result.status) == ("no answer within 1 s", None)
    assert len(service.seen) == 1


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"HTTP/1.1 200 OK\r\nContent-",
        b"no http at all\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n8\r\n{}",
        # What came is one JSON value in each of these, and still not known to be all.
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n5\r\n  ",
        b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n{}",
        b"HTTP/1.1 200 OK\r\nContent-Length: many\r\n\r\n{}",
        b"HTTP/1.1 200 OK\r\n\r\n{}",
        b"HTTP/1.0 200 OK\r\n\r\n{}",
        # Its head is cut off, or something comes after it.
        b"HTTP/1.1 204 No Content\r\n",
        b"HTTP/1.1 204 No Content\r\nX-A: b\r\n",
        b"HTTP/1.1 204 No Content\r\n\r\n{}",
        b"HTTP/1.1 204 No Content\r\nContent-Length: 2\r\n\r\n",
        b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n{}",
        b"HTTP/1.1 204 No Content\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n",
    ],
)
def test_a_broken_answer_is_unknown_and_not_asked_for_again(service: Service, raw: bytes) -> None:
    service.say = lambda to: to.wfile.write(raw)
    result = send(service, "comment", _DONE, id="7", text="x")
    assert (result.outcome, result.retry) == ("unknown", "inspect-first")
    assert len(service.seen) == 1


@pytest.mark.parametrize(
    ("raw", "data"),
    [
        (b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}", {"body": {}}),
        (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1\r\n{\r\n1\r\n}\r\n0\r\n\r\n",
            {"body": {}},
        ),
        (b"HTTP/1.1 204 No Content\r\n\r\n", {}),
        (b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n", {}),
    ],
)
@pytest.mark.parametrize("is_kept_open", [False, True])
def test_a_whole_answer_counts_at_once(
    service: Service, raw: bytes, data: JsonObject, is_kept_open: bool
) -> None:
    def say(to: BaseHTTPRequestHandler) -> None:
        to.wfile.write(raw)
        time.sleep(20 if is_kept_open else 0)

    service.say = say
    started = time.monotonic()
    result = send(service, "comment", _DONE, id="7", text="x")
    assert (result.outcome, result.data) == ("pass", data)
    assert time.monotonic() - started < 15


def test_without_a_connector_nothing_was_sent(service: Service) -> None:
    result = send(replace(service, place=service.place.with_name("none")))
    assert (result.outcome, result.status) == ("no-verdict", None)
    assert "nothing was sent" in result.detail


@pytest.mark.parametrize("status", [404, 200])
def test_what_the_connector_refuses_is_no_word_of_the_service(
    service: Service, status: int
) -> None:
    service.say = lambda to: answer(to, status, b'{"error": "x"}', X_Syn_Tools_Refused="1")
    result = send(service)
    assert (result.outcome, result.status, result.data) == ("no-verdict", status, {})
    assert "the connector did not let" in result.detail


# --- in a job -----------------------------------------------------------------


class HttpSetup(Setup):
    """The recipe asks for the example, and the operator has registered the same."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.agent("tools: [issues]")
        shutil.rmtree(self.installed)
        self.installed.mkdir()
        self.describe(ISSUES)

    def describe(self, manifest: JsonObject, theirs: JsonObject | None = None) -> None:
        place = self.recipe / "tools/issues"
        place.mkdir(exist_ok=True)
        (place / "tool.yaml").write_text(yaml.safe_dump(theirs or manifest, sort_keys=False))
        (self.installed / "tool.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
        self.sign()

    def sign(self, **change: object) -> None:
        about: dict[str, object] = {"binds": "none", "env": []}
        self.register("example.issues", **(about | change))

    def settled(self) -> Grant:
        return settle(load_recipe(self.recipe), "main", self.registry)["issues"]

    def offered(self) -> list[str]:
        """The operations in the list that the agent was given."""
        return [*json.loads((self.root / "menu").read_text())["tools"]["issues"]]


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HttpSetup:
    monkeypatch.setenv("SOME_TOKEN", "the-operators-own")
    return HttpSetup(tmp_path)


SEARCH = "tool issues search text='a b' limit=5"
COMMENT = "tool issues comment id=7 text=hello"


def test_an_agent_uses_an_api_without_any_program(setup: HttpSetup, service: Service) -> None:
    body = {"by": "https://me:hunter2@example.org/x", "echo": "the-operators-own", "n": 3}
    service.say = lambda to: answer(to, 200, json.dumps(body).encode())
    order = replace(setup.order(f"{SEARCH} > {setup.root}/said"), connectors=service.place)
    done = run(order)
    said = setup.said()
    assert (said["outcome"], said["status"]) == ("pass", 200)
    shown = {"by": "https://[removed]@example.org/x", "echo": "[removed]", "n": 3}
    assert said["data"] == {"body": shown}
    assert service.seen[0].target == "/v1/issues?q=a%20b&limit=5&state=open"
    # Its pass proves nothing about the files.
    assert (done["exit_code"], done["passed"]) == (0, [])
    (record,) = setup.calls()
    assert (record["outcome"], record["status"]) == ("pass", 200)
    assert (record["operation"], record["inputs"]) == ("search", {"text": "a b", "limit": "5"})
    assert (record["contract"], record["commit"]) == ("example.issues@1.0.0", None)


def test_a_call_without_an_answer_is_on_record_too(setup: HttpSetup) -> None:
    order = setup.order(f"{SEARCH} > {setup.root}/said; true")
    run(replace(order, connectors=setup.root / "none"))
    (record,) = setup.calls()
    assert (record["outcome"], record["status"]) == ("no-verdict", None)
    assert "status" not in setup.said()


def test_only_reading_is_allowed_if_the_operator_says_nothing(
    setup: HttpSetup, service: Service
) -> None:
    root = setup.root
    script = f"tool > {root}/menu; {COMMENT} > {root}/said; tool issues x > {root}/x; true"
    run(replace(setup.order(script), connectors=service.place))
    assert setup.offered() == ["search"]
    said = setup.said()
    assert said["outcome"] == "refused"
    assert said["detail"] == "comment is mutating, which the operator does not allow"
    assert setup.said("x")["detail"] == "issues can: search"
    assert service.seen == []


@pytest.mark.parametrize(
    ("inputs", "says"),
    [
        ("text=a \"limit=$(printf '5\\n6')\"", "does not accept that limit"),
        ("text= limit=5", "does not accept that text"),
        ("text=a", "takes exactly: limit, text"),
        ("text=a limit=5 state=closed", "takes exactly: limit, text"),
    ],
)
def test_what_the_contract_does_not_accept_is_not_sent(
    setup: HttpSetup, service: Service, inputs: str, says: str
) -> None:
    script = f"tool issues search {inputs} > {setup.root}/said; true"
    run(replace(setup.order(script), connectors=service.place))
    assert setup.said()["outcome"] == "refused"
    assert says in str(setup.said()["detail"])
    assert service.seen == []


def test_an_operator_can_allow_a_change(setup: HttpSetup, service: Service) -> None:
    setup.sign(allows=["read-only", "mutating"])
    run(replace(setup.order(f"tool > {setup.root}/menu; {COMMENT}"), connectors=service.place))
    assert setup.offered() == ["search", "comment"]
    assert [seen.method for seen in service.seen] == ["POST"]


def test_remote_compute_needs_a_yes_too(setup: HttpSetup) -> None:
    setup.describe(one("POST", "/v1/{a}", "remote-compute"))
    with pytest.raises(NotSettledError, match="only operations with effects that"):
        setup.settled()
    setup.sign(allows=["remote-compute"])
    assert len(setup.settled().operations) == 1


def _theirs(setup: HttpSetup, old: str, new: str, ours: str = "") -> None:
    """The recipe's contract says something else than the operator's."""
    text = json.dumps(ISSUES)
    assert text.count(old) == 1
    setup.describe(json.loads(text.replace(old, ours or old)), json.loads(text.replace(old, new)))


def test_the_order_of_names_is_no_difference(setup: HttpSetup) -> None:
    _theirs(setup, '{"q": "{text}", "limit": "{limit}"', '{"limit": "{limit}", "q": "{text}"')
    assert setup.settled()


@pytest.mark.parametrize(
    ("break_it", "says"),
    [
        (lambda s: s.sign(binds="workspace-commit"), "register it with binds: none"),
        (lambda s: s.sign(env=["HOME"]), "no programs and no env"),
        (lambda s: s.sign(programs={"git": "0" * 64}), "no programs and no env"),
        (lambda s: s.sign(digest="0" * 64), "is not what was registered"),
        (lambda s: _theirs(s, '"class": "fail"', '"class": "pass"'), "disagree on what"),
        (lambda s: _theirs(s, '"mutating"', '"read-only"'), "disagree on what"),
        (lambda s: _theirs(s, '"ref": "issues"', '"ref": "other"'), "disagree on what"),
        # For Python these are equal.
        (lambda s: _theirs(s, '"draft": false', '"draft": 0'), "disagree on what"),
        (lambda s: _theirs(s, '["bot", {', '["bot", true, {', '["bot", 1, {'), "disagree on what"),
        (lambda s: _theirs(s, '["bot", {', '["bot", 1, {', '["bot", 1.0, {'), "disagree on what"),
    ],
)
def test_a_description_that_does_not_fit_the_registry_never_starts(
    setup: HttpSetup, break_it: Callable[[HttpSetup], object], says: str
) -> None:
    break_it(setup)
    with pytest.raises(NotSettledError, match=says):
        run(setup.order("true"))
    assert not (setup.root / "out").exists()


def test_a_program_cannot_be_allowed_effects_that_nobody_checks(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    setup.register(allows=["read-only"])
    with pytest.raises(NotSettledError, match="allows is only for a tool with protocol: http"):
        run(setup.order("true"))


def test_a_description_that_changes_ends_the_job_unsent(setup: HttpSetup, service: Service) -> None:
    script = f"echo x > {setup.installed}/more; {SEARCH} > {setup.root}/said"
    with pytest.raises(NotSettledError, match="is not what was registered"):
        run(replace(setup.order(script), connectors=service.place))
    assert setup.said()["detail"] == "the broker failed"
    assert service.seen == []


def test_a_description_that_changed_meanwhile_gives_no_answer(
    setup: HttpSetup, service: Service
) -> None:
    def say(to: BaseHTTPRequestHandler) -> None:
        (setup.installed / "more").touch()
        answer(to, 200, b'{"a": 1}')

    service.say = say
    with pytest.raises(NotSettledError, match="is not what was registered"):
        run(replace(setup.order(f"{SEARCH} > {setup.root}/said"), connectors=service.place))
    assert (setup.said()["outcome"], setup.said()["data"]) == ("unknown", {})


def test_nothing_is_sent_if_the_job_ends_during_the_check(
    setup: HttpSetup, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Desk._carry_out

    def carry_out(desk: Desk, ask: Ask) -> ToolResult:
        monkeypatch.setattr(Grant, "check", lambda _: desk.submission.end())
        return real(desk, ask)

    monkeypatch.setattr(Desk, "_carry_out", carry_out)
    run(replace(setup.order(f"{SEARCH} > {setup.root}/said"), connectors=service.place))
    assert service.seen == []
    assert (setup.said()["outcome"], "is over" in str(setup.said()["detail"])) == ("refused", True)


def _desk(setup: HttpSetup, service: Service, door: Door | None = None) -> Desk:
    """A broker without a job around it."""
    submission = SimpleNamespace(door=door or Door(), end=lambda: None)
    grants = {"issues": setup.settled()}
    record = setup.root / "calls.jsonl"
    return Desk("job", grants, {}, cast("Submission", submission), record, connectors=service.place)


def _comment(desk: Desk, inputs: JsonValue) -> tuple[JsonObject, JsonObject]:
    """What the agent gets, and what is on record."""
    _, said = desk.answer({"tool": "issues", "operation": "comment", "inputs": inputs})
    return said, json.loads(desk.record.read_text().splitlines()[-1])


@pytest.mark.parametrize("bad", [".", "..", "a/b", "/", "a\\b", "%2e%2e", "a%2fb", "%"])
def test_a_segment_cannot_leave_its_place(setup: HttpSetup, service: Service, bad: str) -> None:
    setup.sign(allows=["mutating"])
    said, record = _comment(_desk(setup, service), {"id": bad, "text": "private"})
    assert (said["outcome"], said["retry"]) == ("refused", "after-fix-of-request")
    assert str(said["detail"]).startswith("id is a part of a path")
    assert service.seen == []
    # Nothing that was refused is kept, also not what was fine by itself.
    assert (record["outcome"], {"tool", "operation", "inputs"} & {*record}) == ("refused", set())
    assert "private" not in json.dumps(record)


@pytest.mark.parametrize("inputs", [[], ["a"], "a=b", "", 5, 0, True, False, None])
def test_inputs_are_an_object_or_not_there(
    setup: HttpSetup, service: Service, tmp_path: Path, inputs: JsonValue
) -> None:
    http: JsonObject = {"method": "POST", "path": "/v1/restart", "json": {}}
    takes_nothing: JsonObject = {"type": "object", "additionalProperties": False}
    takes_nothing |= {"required": [], "properties": {}}
    operation: JsonObject = {"name": "comment", "effects": "mutating", "http": http}
    setup.describe(described(operations=[operation | {"input": takes_nothing}]))
    setup.sign(allows=["mutating"])
    desk = _desk(setup, service)
    said, record = _comment(desk, inputs)
    assert (said["outcome"], said["detail"]) == (
        "refused",
        "comment: inputs has to be a JSON object",
    )
    assert "inputs" not in record
    assert service.seen == []
    # A program is no different.
    other = tmp_path / "other"
    other.mkdir()
    program = Setup(other)
    desk.grants = settle(load_recipe(program.recipe), "main", program.registry)
    _, said = desk.answer({"tool": "builder", "operation": "test", "inputs": inputs})
    assert said["detail"] == "test: inputs has to be a JSON object"


def test_no_inputs_at_all_are_fine(setup: HttpSetup, service: Service) -> None:
    desk = _desk(setup, service)
    _, said = desk.answer({"tool": "issues", "operation": "search"})
    assert said["detail"] == "search takes exactly: limit, text"


@pytest.mark.parametrize("name", ["repo", "sha"])
def test_an_api_can_have_an_input_with_a_name_of_a_build_tool(
    setup: HttpSetup, service: Service, name: str
) -> None:
    setup.describe(one("GET", f"/v1/{{{name}}}", "read-only", name))
    script = f"tool > {setup.root}/menu; tool issues do > {setup.root}/x; tool issues do {name}=a"
    run(replace(setup.order(script), connectors=service.place))
    menu = json.loads((setup.root / "menu").read_text())["tools"]["issues"]
    assert menu["do"]["takes"] == [name]
    assert setup.said("x")["detail"] == f"do takes exactly: {name}"
    assert [seen.target for seen in service.seen] == ["/v1/a"]


def _is_refused_in_time(setup: HttpSetup, service: Service, desk: Desk) -> None:
    started = time.monotonic()
    said, record = _comment(desk, {"id": "7", "text": "x"})
    assert 0.9 < time.monotonic() - started < 15
    assert (said["outcome"], said["retry"]) == ("refused", "after-change")
    assert "nothing was sent" in str(said["detail"])
    assert (record["outcome"], record["status"]) == ("refused", None)
    time.sleep(0.2)
    assert service.seen == []
    # That is no reason to stop the job.
    assert desk.broken is None
    assert setup.settled()


def test_waiting_for_another_call_counts(setup: HttpSetup, service: Service) -> None:
    setup.describe(described(timeout_s=1))
    setup.sign(allows=["mutating"])
    door = Door()
    desk = _desk(setup, service, door)
    free = threading.Event()

    def hold() -> None:
        with door.held():
            free.set()
            # Not forever: without the rule this test has to fail, and not to hang.
            time.sleep(5)

    other = threading.Thread(target=hold)
    other.start()
    assert free.wait(30)
    started = time.monotonic()
    _is_refused_in_time(setup, service, desk)
    assert time.monotonic() - started < 4
    other.join()
    # And the next one can start.
    assert _comment(desk, {"id": "7", "text": "x"})[0]["outcome"] == "pass"


def test_a_check_that_takes_too_long_counts(
    setup: HttpSetup, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup.describe(described(timeout_s=1))
    setup.sign(allows=["mutating"])
    desk = _desk(setup, service)
    monkeypatch.setattr(Grant, "check", lambda _: time.sleep(1.1))
    _is_refused_in_time(setup, service, desk)


def test_a_program_beside_a_tool_with_free_text_gets_no_longer_input(
    setup: HttpSetup, service: Service, tmp_path: Path
) -> None:
    free: JsonObject = {"type": "string", "max_length": 100_000}
    http: JsonObject = {"method": "POST", "path": "/v1", "json": {"a": "{a}"}}
    takes: JsonObject = {"type": "object", "additionalProperties": False}
    takes |= {"required": ["a"], "properties": {"a": free}}
    operation: JsonObject = {"name": "do", "effects": "mutating", "http": http, "input": takes}
    setup.describe(described(operations=[operation]))
    setup.sign(allows=["mutating"])
    desk = _desk(setup, service)
    other = tmp_path / "other"
    other.mkdir()
    program = Setup(other)
    theirs = settle(load_recipe(program.recipe), "main", program.registry)
    desk.grants = {**desk.grants, **theirs}
    long = tmp_path / "long"
    long.write_text("a" * LONGEST_REQUEST)
    # As the agent does it, over the one socket of the job.
    place = service.place.parent / "job"
    place.mkdir()

    def tool(*words: str) -> JsonObject:
        ran = subprocess.run([str(place / "tool"), *words], capture_output=True, check=False)
        return json.loads(ran.stdout)

    here = os.open(place, os.O_RDONLY)
    try:
        with desk.open(here, sys.executable):
            refused = tool("builder", "test", f"package@{long}")
            accepted = tool("issues", "do", f"a@{long}")
    finally:
        os.close(here)
    assert refused["detail"] == "test does not accept that much"
    assert accepted["outcome"] == "pass"
    assert json.loads(service.seen[0].body) == {"a": long.read_text()}


def _register(directory: Path, *more: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "syn_recipe.jobs", "register", str(directory), *more]
    return subprocess.run(command, capture_output=True, text=True, check=False)


@pytest.mark.parametrize("allow", [[], ["mutating", "read-only"]])
def test_register_prints_what_is_allowed(setup: HttpSetup, allow: list[str]) -> None:
    ran = _register(setup.installed, *(part for effect in allow for part in ("--allow", effect)))
    entry = json.loads(ran.stdout)["tools"]["example.issues"]
    assert (entry["binds"], entry["allows"]) == ("none", allow or ["read-only"])
    setup.registry.write_text(ran.stdout)
    assert len(setup.settled().operations) == (2 if allow else 1)


def test_register_says_nothing_new_about_a_program(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    entry = json.loads(_register(setup.installed).stdout)["tools"]["example.build"]
    assert [*entry] == ["directory", "digest", "programs", "binds", "env"]
    ran = _register(setup.installed, "--allow", "mutating")
    assert (ran.returncode, "only for a tool with protocol: http" in ran.stderr) == (2, True)


def test_a_program_has_no_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    setup = Setup(tmp_path)
    run(setup.order(f"tool builder test package=core > {setup.root}/said; true"))
    assert "status" not in setup.said()
    assert "status" not in setup.calls()[0]


def test_the_default_place_is_the_one_that_the_deployment_mounts() -> None:
    # docker/sidecar-proxy/tests/test_broker_listener.py has the other side of it.
    assert str(CONNECTORS) == "/run/syn-tool-broker/broker.sock"
