"""What a ``tool.yaml`` with ``protocol: http`` may say."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING

import pytest
import yaml

from syn_recipe.http_manifest import HttpContract, HttpToolManifest
from syn_recipe.loader import RecipeError, load_recipe, load_tool
from syn_recipe.manifest import ToolManifest
from syn_recipe.tools import call

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from syn_recipe.loader import Tool
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

pytestmark = pytest.mark.unit

WORD: JsonObject = {"type": "string", "pattern": ".+"}


def takes(*names: str) -> JsonObject:
    required: list[JsonValue] = [*names]
    properties: JsonObject = dict.fromkeys(names, WORD)
    return {
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
    }


ISSUES: JsonObject = {
    "name": "issues",
    "protocol": "http",
    "contract": {
        "id": "example.issues",
        "version": "1.0.0",
        "implementation": {"version": "2.3.0"},
        "credential": {"ref": "issues", "delivery": "proxy-injected"},
        "timeout_s": 30,
        "operations": [
            {
                "name": "search",
                "effects": "read-only",
                "http": {
                    "method": "GET",
                    "path": "/v1/issues",
                    "query": {"q": "{text}", "limit": "{limit}", "state": "open"},
                },
                "input": takes("text", "limit"),
            },
            {
                "name": "comment",
                "effects": "mutating",
                "http": {
                    "method": "POST",
                    "path": "/v1/issues/{id}/comments",
                    "json": {"body": "{text}", "tags": ["bot", {"by": "{text}"}], "draft": False},
                },
                "input": takes("id", "text"),
            },
        ],
        "statuses": [
            {"status": 200, "class": "pass", "retry": "never", "meaning": "Done"},
            {"status": 404, "class": "fail", "retry": "after-change", "meaning": "No such issue"},
            {"status": 429, "class": "no-verdict", "retry": "inspect-first"},
        ],
    },
}


def described(**change: JsonValue) -> JsonObject:
    """The example with other parts of its contract."""
    whole = deepcopy(ISSUES)
    contract = whole["contract"]
    assert isinstance(contract, dict)
    contract.update(change)
    return whole


def one(
    method: str = "GET",
    path: str = "/v1",
    effects: str = "mutating",
    *names: str,
    **http: JsonValue,
) -> JsonObject:
    """The example with a single operation."""
    request: JsonObject = {"method": method, "path": path, **http}
    operation: JsonObject = {
        "name": "do",
        "effects": effects,
        "http": request,
        "input": takes(*(names or ("a",))),
    }
    return described(operations=[operation])


def _with_argv() -> JsonObject:
    """An operation that is a request and a command line."""
    operation: JsonObject = {"name": "do", "effects": "read-only", "argv": ["x"]}
    operation |= {"http": {"method": "GET", "path": "/{a}"}, "input": takes("a")}
    return described(operations=[operation])


def read(tmp_path: Path, manifest: JsonObject) -> Tool:
    folder = tmp_path / "issues"
    folder.mkdir(exist_ok=True)
    (folder / "tool.yaml").write_text(yaml.safe_dump(manifest))
    return load_tool(folder)


def test_a_description_alone_is_a_tool(tmp_path: Path) -> None:
    tool = read(tmp_path, ISSUES)
    assert isinstance(tool.manifest, HttpToolManifest)
    search, comment = tool.manifest.contract.operations
    assert search.http.inputs == {"text", "limit"}
    assert comment.http.inputs == {"id", "text"}


def test_a_program_is_read_as_before(tmp_path: Path) -> None:
    tool = read(tmp_path, {"name": "x", "command": "git", "protocol": "subprocess"})
    assert isinstance(tool.manifest, ToolManifest)
    assert read(tmp_path, {"name": "x", "command": "git"}).manifest.protocol == "mcp-stdio"


@pytest.mark.parametrize(
    "path",
    ["/", "/v1/", "/v1/{a}/", "/{a}", "/v1/documents:analyze/{a}", "/@me/~x/a,b=c;d"],
)
def test_a_plain_path_is_accepted(tmp_path: Path, path: str) -> None:
    names = {} if "{a}" in path else {"query": {"a": "{a}"}}
    read(tmp_path, one("GET", path, **names))


@pytest.mark.parametrize(
    "path",
    [
        "",
        "v1/{a}",
        "https://example.org/{a}",
        "//example.org/{a}",
        "/v1//{a}",
        "/v1/../{a}",
        "/v1/./{a}",
        "/v1%2f/{a}",
        "/v1\\x/{a}",
        "/v1/{a}?x=1",
        "/v1/{a}#x",
        "/v1/a b/{a}",
        "/v1/x-{a}",
        "/v1/{a}{a}",
        "/v1/{A}/{a}",
        "/v1/{a}\n",
    ],
)
def test_any_other_path_is_refused(tmp_path: Path, path: str) -> None:
    with pytest.raises(RecipeError, match=r"has to start with /|neither a plain|fills a whole"):
        read(tmp_path, one("GET", path))


@pytest.mark.parametrize(
    ("manifest", "says"),
    [
        (ISSUES | {"command": "./run"}, "command"),
        (ISSUES | {"args": ["x"]}, "args"),
        (ISSUES | {"args": []}, "args"),
        ({k: v for k, v in ISSUES.items() if k != "contract"}, "contract"),
        (described(credential=None), "credential"),
        (described(exit_codes=[]), "exit_codes"),
        (described(operations=[]), "operations"),
        (_with_argv(), "argv"),
        (described(statuses=[{"status": 199, "class": "pass", "retry": "never"}]), "statuses"),
        (described(statuses=[{"status": 600, "class": "pass", "retry": "never"}]), "statuses"),
        (described(statuses=[]), "statuses"),
        (described(statuses=[{"status": "200", "class": "pass", "retry": "never"}]), "statuses"),
        (described(statuses=[{"status": 200.0, "class": "pass", "retry": "never"}]), "statuses"),
        (described(timeout_s="30"), "timeout_s"),
        (described(timeout_s=30.0), "timeout_s"),
        (one(url="https://example.org", query={"a": "{a}"}), "url"),
        (one(host="example.org", query={"a": "{a}"}), "host"),
        (one(headers={"x": "{a}"}, query={"a": "{a}"}), "headers"),
        (one("HEAD", query={"a": "{a}"}), "method"),
        (one("CONNECT", query={"a": "{a}"}), "method"),
        (one("get", query={"a": "{a}"}), "method"),
        (one(query={"q": "is:open {a}"}), "fills a whole"),
        (one(query={"{a}": "{a}"}), "query"),
        (one("POST", json={"x": {"y": ["to {a}"]}}), "fills a whole"),
        (one("POST", json={"{a}": "{a}"}), "cannot be a name"),
        (one("POST", json={"x": [{"{a}": "{a}"}]}), "cannot be a name"),
        (one("POST", json={"a": "{a}", "n": float("nan")}), "not the same for every reader"),
        (one("GET", json={"a": "{a}"}), "a GET has no json"),
        (one("DELETE", json={"a": "{a}"}), "a DELETE has no json"),
        (one(query={"a": "{a}", "b": "{b}"}), "the same set"),
        (one("GET", "/v1", "mutating", "a", "b", query={"a": "{a}"}), "the same set"),
        (one("PUT", "/{a}", "read-only"), "a PUT is not read-only"),
        (one("PATCH", "/{a}", "read-only"), "a PATCH is not read-only"),
        (one("DELETE", "/{a}", "read-only"), "a DELETE is not read-only"),
        (described(statuses=[{"status": 101, "class": "pass", "retry": "never"}]), "statuses"),
        (described(statuses=[{"status": 200, "class": "pass", "retry": "never"}] * 2), "duplicate"),
    ],
)
def test_what_the_contract_may_not_say(tmp_path: Path, manifest: JsonObject, says: str) -> None:
    with pytest.raises(RecipeError, match=says):
        read(tmp_path, manifest)


def test_operations_have_different_names(tmp_path: Path) -> None:
    manifest = deepcopy(ISSUES)
    contract = manifest["contract"]
    assert isinstance(contract, dict)
    operations = contract["operations"]
    assert isinstance(operations, list)
    contract["operations"] = [operations[0], operations[0]]
    with pytest.raises(RecipeError, match="duplicate operation name"):
        read(tmp_path, manifest)


def test_a_search_can_be_a_post(tmp_path: Path) -> None:
    read(tmp_path, one("POST", "/search", "read-only", json={"query": "{a}"}))


def test_http_is_no_protocol_of_a_program(tmp_path: Path) -> None:
    program = {"name": "x", "command": "./x", "protocol": "http"}
    with pytest.raises(RecipeError, match="command"):
        read(tmp_path, program | {"contract": ISSUES["contract"]})


def test_only_a_broker_calls_it(tmp_path: Path) -> None:
    with pytest.raises(RecipeError, match="only the broker of a job"):
        call(read(tmp_path, ISSUES), "search", {"text": "a", "limit": "5"})


def test_it_cannot_be_a_hook(tmp_path: Path) -> None:
    (tmp_path / "recipe.yaml").write_text("name: r\nversion: 1.0.0\n")
    (tmp_path / "tools").mkdir()
    read(tmp_path / "tools", ISSUES)
    (tmp_path / "hooks").mkdir()
    hook = {
        "id": "guard",
        "event": "stop",
        "run": {"tool": "issues"},
        "effect": "continue",
        "on_failure": "warn",
        "timeout_ms": 1000,
        "max_continuations": 1,
        "verify_after_exit": True,
    }
    hooks = {
        "schema": "apss.recipe-hooks/v1",
        "required_capabilities": ["stop_continue"],
        "hooks": [hook],
    }
    (tmp_path / "hooks/hooks.yaml").write_text(yaml.safe_dump(hooks))
    with pytest.raises(RecipeError, match="not a subprocess tool"):
        load_recipe(tmp_path)


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c["operations"][0]["http"].update(path="/v2/issues"),
        lambda c: c["operations"][0]["http"]["query"].update(state="closed"),
        lambda c: c["credential"].update(ref="other"),
        lambda c: c["statuses"][1].update({"class": "pass"}),
    ],
)
def test_two_contracts_with_any_difference_are_not_equal(
    change: Callable[[object], object],
) -> None:
    other = deepcopy(ISSUES["contract"])
    change(other)
    assert HttpContract.model_validate(ISSUES["contract"]) != HttpContract.model_validate(other)
