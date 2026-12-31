"""Types of inputs, free text and answers of any shape for a tool with ``protocol: http``."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from typing import TYPE_CHECKING, cast

import pytest
import yaml
from pydantic import ValidationError
from test_http_contract import described, read
from test_http_tools import HttpSetup, answer, send, service, setup
from test_job_tools import Setup

from syn_recipe.evals.sockets import LONGEST_REQUEST
from syn_recipe.http_inputs import HttpOperationInput
from syn_recipe.http_manifest import HttpToolManifest
from syn_recipe.jobs.broker import Desk
from syn_recipe.jobs.registry import settle
from syn_recipe.jobs.run import run
from syn_recipe.loader import RecipeError, load_recipe, load_tool
from syn_recipe.manifest import ToolManifest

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
INF, NAN = float("inf"), float("nan")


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
        ({"type": "integer", "minimum": 1.0, "maximum": 5}, "minimum"),
        ({"type": "string", "max_length": 5.0}, "max_length"),
        ({"type": "boolean", "enum": ["true"]}, "enum"),
        ({"type": "string", "pattern": "a", "enum": None}, "enum is null"),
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
        ({"method": "POST", "path": "/", "json": {"q": ["{a}", {"b": {"": 1}}]}}, WORD, "a name"),
        ({"method": "POST", "path": "/", "json": {"q": ["{a}", {"b{c}": 1}]}}, WORD, "a name"),
        ({"method": "POST", "path": "/", "json": {"q": ["{a}", {"b\x7f": 1}]}}, WORD, "a name"),
        ({"method": "GET", "path": "/{a}", "query": {"page": 5}}, WORD, "query"),
        ({"method": "GET", "path": "/{a}", "query": {"open": True}}, WORD, "query"),
        ({"method": "GET", "path": "/{a}", "query": {"q": None}}, WORD, "query"),
        ({"method": "GET", "path": "/{a}", "query": None}, WORD, "query is null"),
        ({"method": "POST", "path": "/{a}", "json": None}, WORD, "json is null"),
    ],
)
def test_an_input_and_a_text_fit_their_place(
    tmp_path: Path, http: JsonObject, about: JsonObject, says: str
) -> None:
    with pytest.raises(RecipeError, match=says):
        read(tmp_path, tool(http, a=about))


@pytest.mark.parametrize("is_list", [True, False])
def test_a_plain_value_is_no_level(tmp_path: Path, is_list: bool) -> None:
    deep = "[" * 7 + ("1, null" if is_list else '"{a}"') + "]" * 7
    extra = ', "b": "{a}"' if is_list else ""
    fine = tool(
        {"method": "POST", "path": "/", "json": json.loads(f'{{"x": {deep}{extra}}}')}, a=WORD
    )
    read(tmp_path, fine)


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


@pytest.mark.parametrize("value", [True, 0, "false", None])
def test_no_input_beside_the_declared_ones(value: JsonValue) -> None:
    whole = {"type": "object", "additionalProperties": value, "required": [], "properties": {}}
    with pytest.raises(ValidationError, match="additionalProperties"):
        HttpOperationInput.model_validate(whole)
    assert HttpOperationInput.model_validate(whole | {"additionalProperties": False})


# --- values -------------------------------------------------------------------


@pytest.mark.parametrize("value", [0, 7, -5, 100, 5.0, 1e2, -0.0])
def test_a_number_in_its_bounds_is_accepted(value: float) -> None:
    assert kind(NUMBER).accepts(value)
    assert (
        kind(NUMBER).as_text(value) == json.dumps(kind(NUMBER).as_json(value)) == f"{value + 0:.0f}"
    )


@pytest.mark.parametrize(
    "value", [-6, 101, "5", "", 5.5, 1e300, INF, NAN, True, False, None, [5], {"a": 5}]
)
def test_nothing_else_is_a_number(value: JsonValue) -> None:
    """Also not True, which is an int for Python, and nothing is converted."""
    assert not kind(NUMBER).accepts(value)


@pytest.mark.parametrize("number", [MOST, -MOST])
def test_a_fixed_whole_number_is_one_that_every_reader_keeps(tmp_path: Path, number: int) -> None:
    def fixed(value: int) -> JsonObject:
        return tool({"method": "POST", "path": "/{a}", "json": {"x": [{"y": value}]}}, a=WORD)

    read(tmp_path, fixed(number))
    with pytest.raises(RecipeError, match="whole number beyond"):
        read(tmp_path, fixed(number + (1 if number > 0 else -1)))


@pytest.mark.parametrize("number", [0.1, 1e-300, 1.7976931348623157e308, 5e-324, 1e16, -0.5])
def test_another_fixed_number_arrives_as_it_is(service: Service, number: float) -> None:
    send(
        service,
        "do",
        tool({"method": "POST", "path": "/{a}", "json": {"x": number}}, a=WORD),
        a="x",
    )
    assert json.loads(service.seen[0].body) == {"x": number}


@pytest.mark.parametrize(
    ("written", "number"),
    [
        ("5.0000000000000001", 5),
        ("1e-400", 0),
        ("9007199254740990.5", MOST - 1),
        ("9007199254740991.4", MOST),
        ("9007199254740991.5", None),
        ("9007199254740992", None),
        ("5.000000000000001", None),
        ("1e400", None),
    ],
)
def test_a_number_is_judged_by_its_binary64_value(
    setup: HttpSetup, service: Service, written: str, number: int | None
) -> None:
    setup.describe(body(n={"type": "integer", "minimum": 0, "maximum": MOST}))
    setup.sign(allows=["mutating"])
    _run(setup, service, f"tool issues do n:={written}")
    sent = [seen.body for seen in service.seen]
    assert sent == ([] if number is None else [b'{"n": %d}' % number])


def test_the_largest_numbers_are_accepted() -> None:
    whole = kind({"type": "integer", "minimum": -MOST, "maximum": MOST})
    accepted = [whole.accepts(n) for n in (-MOST - 1, -MOST, MOST, MOST + 1)]
    assert accepted == [False, True, True, False]
    assert whole.as_text(-MOST) == "-9007199254740991"


@pytest.mark.parametrize("value", ["true", "", 1, 0, None, []])
def test_a_boolean_is_nothing_else(value: JsonValue) -> None:
    assert not kind(YES_NO).accepts(value)
    assert [kind(YES_NO).as_text(v) for v in (True, False)] == ["true", "false"]


@pytest.mark.parametrize("about", [WORD, TEXT, {"type": "string", "enum": ["5", "true"]}])
def test_text_is_nothing_else(about: JsonObject) -> None:
    assert [kind(about).accepts(v) for v in ("5", 5, True, None, ["5"])] == [True] + [False] * 4


@pytest.mark.parametrize("bad", ["", "a\r\nb", "\0", "\x1b[1m", "\x7f", "\udc80", "x" * 6])
def test_free_text_has_no_other_control_character(bad: str) -> None:
    text = kind({"type": "string", "max_length": 5})
    assert not text.accepts(bad)
    # The length is one of characters, not of bytes.
    assert text.accepts("\n\t👩\u200d🔬")


def test_a_dash_can_come_first() -> None:
    for about in (WORD, {"type": "string", "enum": ["-x"]}, TEXT):
        assert kind(about).accepts("-x")


@pytest.mark.parametrize("bad", ["", "a\nb", "a\tb", "\0", "\x7f", "\udc80"])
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
    send(service, "do", manifest, n=-5, b=False, w="5")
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


TYPED: JsonObject = {"n": NUMBER, "b": YES_NO, "w": WORD}


def test_the_client_says_what_is_no_text(setup: HttpSetup, service: Service) -> None:
    setup.describe(body(**TYPED))
    setup.sign(allows=["mutating"])
    _run(setup, service, f"tool > {setup.root}/menu; tool issues do n:=-5.0 b:=true w=5")
    assert json.loads(service.seen[0].body) == {"n": -5, "b": True, "w": "5"}
    (record,) = setup.calls()
    assert record["inputs"] == {"n": -5, "b": True, "w": "5"}
    menu = json.loads((setup.root / "menu").read_text())["tools"]["issues"]["do"]
    assert menu["takes"] == ["b:=true|false", "n:=NUMBER", "w"]


@pytest.mark.parametrize(
    ("given", "says"),
    [
        ("n=5 b:=true w=x", "does not accept that n: write n:=NUMBER"),
        ("n:=true b:=true w=x", "does not accept that n: write n:=NUMBER"),
        ("n:=5.5 b:=true w=x", "does not accept that n"),
        ("n:=5 b=true w=x", "does not accept that b: write b:=true|false"),
        ("n:=5 b:=1 w=x", "does not accept that b"),
        ("n:=5 b:=true w:=5", "does not accept that w"),
        ("n:=5 b:=true w:=null", "does not accept that w"),
        ("n:=5 b:=true", "takes exactly: b:=true|false, n:=NUMBER, w"),
        ("n:=05 b:=true w=x", "n:=05"),
    ],
)
def test_no_input_is_converted(setup: HttpSetup, service: Service, given: str, says: str) -> None:
    setup.describe(body(**TYPED))
    setup.sign(allows=["mutating"])
    _run(setup, service, f"tool issues do {given} > {setup.root}/said")
    assert setup.said()["outcome"] == "refused"
    assert says in str(setup.said()["detail"])
    assert service.seen == []


def test_a_program_takes_no_number(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    run(setup.order(f"tool builder test package:=5 > {tmp_path}/said; true"))
    assert setup.said()["detail"] == "test does not accept that package"


# --- YAML 1.2 -----------------------------------------------------------------


def _with_value(tmp_path: Path, plain: str) -> JsonValue:
    """What a plain text in the body of a request is read as."""
    folder = tmp_path / "issues"
    folder.mkdir(exist_ok=True)
    http: JsonObject = {"method": "POST", "path": "/{a}", "json": {"x": "HERE"}}
    text = yaml.safe_dump(tool(http, a=WORD))
    assert text.count("x: HERE") == 1
    (folder / "tool.yaml").write_text(text.replace("x: HERE", f"x: {plain}"))
    manifest = load_tool(folder).manifest
    assert isinstance(manifest, HttpToolManifest)
    request = manifest.contract.operations[0].http
    assert request.json_ is not None
    return request.json_["x"]


@pytest.mark.parametrize(
    "plain",
    [
        "yes",
        "no",
        "on",
        "off",
        "Yes",
        "ON",
        "y",
        "1:30",
        "1_000",
        "2026-12-31",
        "1.2.3",
        "=",
        "<<",
        "1E+",
    ],
)
def test_what_only_yaml_1_1_takes_for_a_value_is_text(tmp_path: Path, plain: str) -> None:
    assert _with_value(tmp_path, plain) == plain


@pytest.mark.parametrize(
    ("plain", "value"),
    [
        ("true", True),
        ("True", True),
        ("TRUE", True),
        ("FALSE", False),
        ("NULL", None),
        ("false", False),
        ("null", None),
        ("~", None),
        ("", None),
        ("0", 0),
        ("-12", -12),
        ("+5", 5),
        ("0o17", 15),
        ("0x1F", 31),
        (".5", 0.5),
        ("+.5", 0.5),
        ("5.", 5.0),
        ("1.50", 1.5),
        ("1e3", 1000.0),
        ('"012"', "012"),
        ("'true'", "true"),
        ("[on, 1]", ["on", 1]),
        ("{on: off}", {"on": "off"}),
    ],
)
def test_what_every_reader_reads_the_same_is_a_value(
    tmp_path: Path, plain: str, value: JsonValue
) -> None:
    found = _with_value(tmp_path, plain)
    assert (found, type(found)) == (value, type(value))


@pytest.mark.parametrize(
    "plain",
    [
        *("012", "00", "-012", "01.5", "0b11", "-0x1", "+0o7", "0X1F"),
        *(".nan", ".NaN", ".inf", "-.INF", "+.inf"),
        *("!!str 5", "!!bool yes", "!!int 5", "! 5", "!!binary aGk=", "1e999"),
    ],
)
def test_what_readers_read_differently_is_refused(tmp_path: Path, plain: str) -> None:
    with pytest.raises(RecipeError, match=r"not the same for every reader|a tag such|JSON"):
        _with_value(tmp_path, plain)


def test_a_program_is_read_as_ever(tmp_path: Path) -> None:
    folder = tmp_path / "x"
    folder.mkdir()
    file = folder / "tool.yaml"
    file.write_text("name: x\ncommand: git\nprotocol: subprocess\nargs: [!!str 5, 'on']\n")
    manifest = load_tool(folder).manifest
    assert isinstance(manifest, ToolManifest)
    assert manifest.args == ("5", "on")
    # By YAML 1.1 this is a boolean, and no text.
    file.write_text("name: x\ncommand: git\nprotocol: subprocess\nargs: [on]\n")
    with pytest.raises(RecipeError, match="args"):
        load_tool(folder)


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
