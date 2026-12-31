"""Types of inputs, free text and answers of any shape for a tool with ``protocol: http``."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from typing import TYPE_CHECKING, cast

import pytest
from test_http_contract import described, read
from test_http_tools import HttpSetup, answer, send, service, setup
from test_job_tools import Setup

from syn_recipe.evals.sockets import LONGEST_REQUEST
from syn_recipe.http_inputs import HttpOperationInput
from syn_recipe.jobs.broker import Desk
from syn_recipe.jobs.registry import settle
from syn_recipe.jobs.run import run
from syn_recipe.loader import RecipeError, load_recipe

if TYPE_CHECKING:
    from pathlib import Path

    from test_http_tools import Service

    from syn_recipe.evals.broker import Submission
    from syn_recipe.http_inputs import HttpInput
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

pytestmark = pytest.mark.unit

__all__ = ["service", "setup"]  # the fixtures

NUMBER: JsonObject = {"type": "integer", "minimum": -5, "maximum": 100}
YES_NO: JsonObject = {"type": "boolean"}
TEXT: JsonObject = {"type": "string", "max_length": 100_000}
WORD: JsonObject = {"type": "string", "pattern": ".+"}
MOST = 2**53 - 1


def tool(http: JsonObject, effects: str = "mutating", **inputs: JsonValue) -> JsonObject:
    """A tool with one operation, called ``do``."""
    names: list[JsonValue] = [*inputs]
    takes: JsonObject = {
        "type": "object",
        "additionalProperties": False,
        "required": names,
        "properties": inputs,
    }
    return described(operations=[{"name": "do", "effects": effects, "http": http, "input": takes}])


def body(**inputs: JsonValue) -> JsonObject:
    """Sends each input in the JSON."""
    values: JsonObject = {name: f"{{{name}}}" for name in inputs}
    return tool({"method": "POST", "path": "/v1", "json": values}, **inputs)


def kind(about: JsonObject) -> HttpInput:
    whole = {"type": "object", "additionalProperties": False}
    whole |= {"required": ["a"], "properties": {"a": about}}
    return HttpOperationInput.model_validate(whole).properties["a"]


# --- the contract -------------------------------------------------------------


@pytest.mark.parametrize(
    ("about", "says"),
    [
        ({"type": "string"}, "exactly one of"),
        ({"type": "string", "pattern": "a", "max_length": 5}, "exactly one of"),
        ({"type": "string", "enum": ["a"], "max_length": 5}, "exactly one of"),
        ({"type": "string", "max_length": 0}, "max_length"),
        ({"type": "string", "max_length": 100_001}, "max_length"),
        ({"type": "string", "max_length": True}, "max_length"),
        ({"type": "string", "enum": []}, "enum values"),
        ({"type": "string", "enum": [""]}, "enum values"),
        ({"type": "string", "enum": ["a\nb"]}, "enum values"),
        ({"type": "string", "pattern": "(?=a)"}, "pattern"),
        ({"type": "integer"}, "minimum"),
        ({"type": "integer", "minimum": 1}, "maximum"),
        ({"type": "integer", "minimum": 2, "maximum": 1}, "larger"),
        ({"type": "integer", "minimum": 0, "maximum": MOST + 1}, "maximum"),
        ({"type": "integer", "minimum": -MOST - 1, "maximum": 0}, "minimum"),
        ({"type": "integer", "minimum": 0, "maximum": 1.5}, "maximum"),
        ({"type": "integer", "minimum": False, "maximum": 5}, "minimum"),
        ({"type": "boolean", "enum": ["true"]}, "enum"),
        ({"type": "number", "minimum": 0, "maximum": 1}, "type|tag"),
    ],
)
def test_an_input_has_one_clear_type(tmp_path: Path, about: JsonObject, says: str) -> None:
    with pytest.raises(RecipeError, match=says):
        read(tmp_path, body(a=about))


@pytest.mark.parametrize(
    ("http", "about", "says"),
    [
        ({"method": "GET", "path": "/{a}"}, YES_NO, "a boolean cannot be a part of a path"),
        ({"method": "GET", "path": "/{a}"}, TEXT, "only be used in json"),
        ({"method": "GET", "path": "/", "query": {"q": "{a}"}}, TEXT, "only be used in json"),
        (
            {"method": "POST", "path": "/", "query": {"q": "{a}"}, "json": {"q": "{a}"}},
            TEXT,
            "only be used in json",
        ),
        ({"method": "GET", "path": "/{a}"}, {"type": "string", "enum": ["a", ".."]}, "its enum"),
        ({"method": "GET", "path": "/{a}"}, {"type": "string", "enum": ["a/b"]}, "its enum"),
        ({"method": "GET", "path": "/", "query": {"": "{a}"}}, WORD, "cannot be a name"),
        ({"method": "GET", "path": "/", "query": {"a\nb": "{a}"}}, WORD, "cannot be a name"),
        ({"method": "GET", "path": "/", "query": {"q": "{a}", "r": "a}"}}, WORD, "fills a whole"),
        (
            {"method": "POST", "path": "/", "json": {"q": "{a}", "r": ["{B}"]}},
            WORD,
            "fills a whole",
        ),
        ({"method": "POST", "path": "/", "json": {"q": "{a}", "": 1}}, WORD, "cannot be a name"),
        ({"method": "POST", "path": "/", "json": ["{a}"]}, WORD, "json"),
    ],
)
def test_an_input_and_a_text_fit_their_place(
    tmp_path: Path, http: JsonObject, about: JsonObject, says: str
) -> None:
    with pytest.raises(RecipeError, match=says):
        read(tmp_path, tool(http, a=about))


@pytest.mark.parametrize("is_list", [True, False])
def test_a_body_is_at_most_8_deep(tmp_path: Path, is_list: bool) -> None:
    def nested(levels: int) -> JsonObject:
        value: JsonValue = "{a}"
        for _ in range(levels - 1):
            value = [value] if is_list else {"a": value}
        return tool({"method": "POST", "path": "/", "json": {"a": value}}, a=WORD)

    read(tmp_path, nested(8))
    with pytest.raises(RecipeError, match="more than 8 levels"):
        read(tmp_path, nested(9))


@pytest.mark.parametrize("name", ["type", "minimum", "max_length"])
def test_a_program_still_takes_only_strings_of_a_known_form(tmp_path: Path, name: str) -> None:
    about = {"type": NUMBER, "minimum": WORD | {"minimum": 1}, "max_length": TEXT}[name]
    operation: JsonObject = {
        "name": "do",
        "effects": "read-only",
        "argv": ["{a}"],
        "input": {
            "type": "object",
            "additionalProperties": False,
            "required": ["a"],
            "properties": {"a": about},
        },
    }
    exits: list[JsonValue] = [{"code": 0, "class": "pass", "retry": "never"}]
    manifest = described(operations=[operation], exit_codes=exits)
    contract = manifest["contract"]
    assert isinstance(contract, dict)
    del contract["statuses"]
    program = manifest | {"protocol": "subprocess", "command": "./x"}
    with pytest.raises(RecipeError, match=name):
        read(tmp_path, program)


# --- values -------------------------------------------------------------------


@pytest.mark.parametrize("value", ["0", "7", "-5", "100"])
def test_a_number_has_one_spelling(value: str) -> None:
    assert kind(NUMBER).accepts(value)
    assert kind(NUMBER).as_json(value) == int(value)


@pytest.mark.parametrize(
    "value",
    ["", "-6", "101", "1.0", "1e1", "+7", "07", "-0", " 7", "7\n", "\u0667", "0x7", "9" * 5000],
)
def test_any_other_number_is_refused(value: str) -> None:
    assert not kind(NUMBER).accepts(value)


def test_the_largest_numbers_are_accepted() -> None:
    whole = kind({"type": "integer", "minimum": -MOST, "maximum": MOST})
    assert [whole.accepts(str(n)) for n in (-MOST - 1, -MOST, MOST, MOST + 1)] == [
        False,
        True,
        True,
        False,
    ]


@pytest.mark.parametrize("value", ["", "True", "1", "yes", "null"])
def test_a_boolean_is_true_or_false(value: str) -> None:
    assert not kind(YES_NO).accepts(value)
    assert [kind(YES_NO).as_json(v) for v in ("true", "false")] == [True, False]


@pytest.mark.parametrize("bad", ["", "a\r\nb", "\0", "\x1b[1m", "\x7f", "\x85", "\udc80", "x" * 6])
def test_free_text_has_no_other_control_character(bad: str) -> None:
    text = kind({"type": "string", "max_length": 5})
    assert not text.accepts(bad)
    # The length is one of characters, not of bytes.
    assert text.accepts("\n\t👩\u200d🔬")


def test_a_dash_can_come_first() -> None:
    for about in (WORD, {"type": "string", "enum": ["-x"]}, TEXT):
        assert kind(about).accepts("-x")


@pytest.mark.parametrize("bad", ["", "a\nb", "a\tb", "\0", "\x85", "\udc80"])
def test_other_text_is_one_line(bad: str) -> None:
    # The pattern is not asked: this one would take any of them but the first two.
    assert not kind({"type": "string", "pattern": "[^x]*"}).accepts(bad)
    assert kind(WORD).accepts("👩\u200d🔬\u00a0")


def test_a_type_is_kept_in_json_and_is_text_elsewhere(service: Service) -> None:
    http: JsonObject = {
        "method": "PATCH",
        "path": "/v1/{n}",
        "query": {"n": "{n}", "b": "{b}", "filter[x]": "5"},
        "json": {"n": "{n}", "b": ["{b}", {"w": "{w}"}], "fixed": [1, 2.5, None, True, "5"]},
    }
    manifest = tool(http, n=NUMBER, b=YES_NO, w=WORD)
    send(service, "do", manifest, n="-5", b="false", w="5")
    (seen,) = service.seen
    assert seen.target == "/v1/-5?n=-5&b=false&filter%5Bx%5D=5"
    assert seen.body == (b'{"n": -5, "b": [false, {"w": "5"}], "fixed": [1, 2.5, null, true, "5"]}')


# --- answers ------------------------------------------------------------------


@pytest.mark.parametrize("value", [[], [{"a": 1}], None, 5, "text", False, {"body": 1}])
def test_any_json_value_is_an_answer(service: Service, value: JsonValue) -> None:
    service.say = lambda to: answer(to, 200, json.dumps(value).encode())
    result = send(service)
    assert (result.outcome, result.data) == ("pass", {"body": value})


NO_CONTENT: JsonValue = [
    {"status": 204, "class": "pass", "retry": "never"},
    {"status": 200, "class": "pass", "retry": "never"},
]


def test_a_listed_204_has_no_body(service: Service) -> None:
    service.say = lambda to: to.wfile.write(b"HTTP/1.1 204 No Content\r\n\r\n")
    result = send(service, manifest=described(statuses=NO_CONTENT))
    assert (result.outcome, result.status, result.data) == ("pass", 204, {})
    # It is not listed in the example.
    assert send(service).outcome == "unknown"


@pytest.mark.parametrize(
    "raw",
    [
        b"HTTP/1.1 204 No Content\r\nContent-Length: 2\r\n\r\n{}",
        b"HTTP/1.1 204 No Content\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\n\r\n",
    ],
)
def test_a_204_with_a_body_and_another_without_are_unknown(service: Service, raw: bytes) -> None:
    service.say = lambda to: to.wfile.write(raw)
    assert send(service, manifest=described(statuses=NO_CONTENT)).outcome == "unknown"


# --- from the agent's client to the service -----------------------------------

ODD = "- [ ] first\n\n\tüber = {a} '\"\\ $(x) @me 👩\u200d🔬\u00a0\u2028 last \n"


def _run(setup: HttpSetup, service: Service, script: str) -> None:
    run(replace(setup.order(f"{script}; true"), connectors=service.place))


@pytest.mark.parametrize("how", ["a@{root}/text", "a@- < {root}/text"])
@pytest.mark.parametrize("text", [ODD, "👩" * 100_000])
def test_free_text_arrives_unchanged(
    setup: HttpSetup, service: Service, how: str, text: str
) -> None:
    setup.describe(body(a=TEXT))
    setup.sign(allows=["mutating"])
    (setup.root / "text").write_bytes(text.encode())
    _run(setup, service, f"tool issues do {how.format(root=setup.root)} > {setup.root}/said")
    assert setup.said()["outcome"] == "pass"
    assert json.loads(service.seen[0].body) == {"a": text}
    (record,) = setup.calls()
    assert record["inputs"] == {"a": text}


def test_a_short_text_can_be_an_argument(setup: HttpSetup, service: Service) -> None:
    setup.describe(body(a=TEXT))
    setup.sign(allows=["mutating"])
    _run(setup, service, "tool issues do 'a=- x@y\n\tz '")
    assert json.loads(service.seen[0].body) == {"a": "- x@y\n\tz "}


@pytest.mark.parametrize("raw", [b"a\r\nb", b"\xff", b"", b"x" * 100_001, None])
def test_a_text_that_is_not_accepted_is_not_sent(
    setup: HttpSetup, service: Service, raw: bytes | None
) -> None:
    setup.describe(body(a=TEXT))
    setup.sign(allows=["mutating"])
    if raw is not None:
        (setup.root / "text").write_bytes(raw)
    _run(setup, service, f"tool issues do a@{setup.root}/text > {setup.root}/said")
    assert setup.said()["outcome"] == "refused"
    assert service.seen == []


def test_an_operation_may_take_nothing(setup: HttpSetup, service: Service) -> None:
    setup.describe(tool({"method": "GET", "path": "/v1/me"}, "read-only"))
    _run(setup, service, f"tool issues do > {setup.root}/said; tool issues do a=1 > {setup.root}/x")
    assert (setup.said()["outcome"], service.seen[0].target) == ("pass", "/v1/me")
    assert setup.said("x")["detail"] == "do takes exactly: nothing"
    assert len(service.seen) == 1


def test_only_a_job_with_free_text_takes_long_requests(tmp_path: Path) -> None:
    (tmp_path / "said").mkdir()
    setup = Setup(tmp_path)
    (tmp_path / "text").write_text("a" * LONGEST_REQUEST)
    run(setup.order(f"tool builder test package@{tmp_path}/text > {tmp_path}/out.json; true"))
    (record,) = setup.calls()
    assert "tool" not in record
    assert record["outcome"] == "refused"


def test_a_program_beside_a_tool_with_free_text_gets_no_longer_input(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    grants = settle(load_recipe(setup.recipe), "main", setup.registry)
    desk = Desk("job", grants, {}, cast("Submission", None), tmp_path / "calls.jsonl")
    inputs: JsonObject = {"package": "a" * LONGEST_REQUEST}
    _, said = desk.answer({"tool": "builder", "operation": "test", "inputs": inputs})
    assert (said["outcome"], said["detail"]) == ("refused", "test does not accept that much")


def test_free_text_needs_no_quoting_in_the_client(tmp_path: Path) -> None:
    """The help says how to give a long one: an argument has room for only 128 KiB on Linux."""
    source = tmp_path / "tool"
    from importlib import resources

    source.write_text(resources.files("syn_recipe.runtime").joinpath("tool_client.py").read_text())
    ran = subprocess.run(["python3", str(source), "x"], capture_output=True, text=True, check=False)
    assert ran.returncode == 2
    assert "INPUT@FILE" in json.loads(ran.stdout)["detail"]
