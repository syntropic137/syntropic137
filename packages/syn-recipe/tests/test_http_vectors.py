"""The conformance vectors of the standard, through the real broker and a real HTTP server.

``vectors/http-requests.json`` and ``vectors/http-answers.json`` are unchanged copies from the
Agent Paradise Standards System, standards/v1/APS-V1-0005-agent-recipe/fixtures at commit 03484ae.
Its README describes them. Take new copies from there, and never edit these.
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError
from test_http_contract import described
from test_http_tools import answer, service

from syn_recipe.http_manifest import HttpToolManifest
from syn_recipe.jobs.broker import Desk
from syn_recipe.jobs.registry import Grant, Registration
from syn_recipe.loader import Tool
from syn_recipe.manifest import Effects
from syn_recipe.runtime.hook_dispatch import as_object, as_text, as_texts

if TYPE_CHECKING:
    from http.server import BaseHTTPRequestHandler

    from test_http_tools import Service

    from syn_recipe.evals.broker import Submission
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

pytestmark = pytest.mark.unit

__all__ = ["service"]  # the fixture

# Where we are stricter on purpose, by the name of the case. Any other difference fails, and so does
# an entry here that is no difference any more.
# A connector has no path of its own: docker/syn_tools_schema.py refuses an upstream.url with one.
NO_PREFIX = {
    "the path prefix of the base URL comes first",
    "a slash at the end of the prefix is not doubled",
}
# These declare a PUT or a PATCH as read-only. The operator's yes to an operation depends on that
# word, so we refuse the contract. With the right word the request is that of the standard.
CALLED_READ_ONLY = {
    "json: each type of input keeps its type",
    "json: fixed and filled values at any depth",
}


def _load(name: str) -> JsonObject:
    return json.loads((Path(__file__).parent / "vectors" / name).read_text(encoding="utf-8"))


def _cases(vectors: JsonObject) -> list[JsonObject]:
    cases = vectors["cases"]
    assert isinstance(cases, list)
    return [as_object(case) for case in cases]


def _name(case: JsonObject) -> str:
    return as_text(case["name"])


REQUESTS = _cases(_load("http-requests.json"))
ANSWERS = _load("http-answers.json")


def _ask(
    service: Service, monkeypatch: pytest.MonkeyPatch, manifest: JsonObject, inputs: JsonValue
) -> JsonObject:
    """What an agent gets that asks for the only operation, with these values."""
    about = HttpToolManifest.model_validate(manifest)
    here = service.place.parent
    registration = Registration(
        directory=str(here), digest="0" * 64, binds="none", allows=tuple(Effects)
    )
    # No operator's directory is behind it that could have changed.
    monkeypatch.setattr(Grant, "check", lambda _: None)
    grant = Grant("api", Tool("api", here, about), about.contract, registration)
    door = SimpleNamespace(door=SimpleNamespace(held=nullcontext))
    desk = Desk("job", {"api": grant}, {}, cast("Submission", door), here / "calls.jsonl")
    desk.connectors = service.place
    operation = about.contract.operations[0].name
    # As it comes over the socket of the job.
    request = json.loads(json.dumps({"tool": "api", "operation": operation, "inputs": inputs}))
    _, said = desk.answer(request)
    assert desk.broken is None
    return said


def _as_expected(service: Service, said: JsonObject, case: JsonObject) -> bool:
    if case.get("refused"):
        return said["outcome"] == "refused" and not service.seen
    if len(service.seen) != 1:
        return False
    (seen,), wanted = service.seen, as_object(case["request"])
    path, mark, query = seen.target.partition("?")
    headers = {name: as_text(value) for name, value in as_object(wanted["headers"]).items()}
    pairs = sorted(as_texts(wanted["query"]))
    has_body = "body" in wanted
    return (
        (seen.method, path) == (wanted["method"], wanted["path"])
        and (sorted(query.split("&")) if mark else []) == pairs
        and headers.items() <= seen.headers.items()
        and ("content-type" in seen.headers) == has_body == bool(seen.body)
        # As text, because for Python 1 and true are equal.
        and (not has_body or _spelled(json.loads(seen.body)) == _spelled(wanted["body"]))
    )


def _spelled(value: JsonValue) -> str:
    """One text for each JSON value. A number is the same however it is written."""
    if isinstance(value, dict):
        return json.dumps({name: _spelled(item) for name, item in sorted(value.items())})
    if isinstance(value, list):
        return json.dumps([_spelled(item) for item in value])
    is_number = isinstance(value, int | float) and not isinstance(value, bool)
    return repr(float(value)) if is_number else json.dumps(value)


def _without_prefix(case: JsonObject) -> JsonObject:
    prefix = urlsplit(as_text(case["base_url"])).path.rstrip("/")
    request = as_object(case["request"])
    path = as_text(request["path"])
    assert prefix and path.startswith(f"{prefix}/")
    return case | {"request": request | {"path": path.removeprefix(prefix)}}


@pytest.mark.parametrize("case", REQUESTS, ids=_name)
def test_a_request_is_the_one_of_the_standard(
    service: Service, monkeypatch: pytest.MonkeyPatch, case: JsonObject
) -> None:
    operation = as_object(case["operation"])
    if _name(case) in CALLED_READ_ONLY:
        with pytest.raises(ValidationError, match="is not read-only"):
            HttpToolManifest.model_validate(described(operations=[operation]))
        operation = operation | {"effects": "mutating"}
    said = _ask(service, monkeypatch, described(operations=[operation]), case["inputs"])
    if _name(case) in NO_PREFIX:
        assert not _as_expected(service, said, case)
        case = _without_prefix(case)
    assert _as_expected(service, said, case), (said, service.seen)


def test_every_difference_is_one_of_the_vectors() -> None:
    assert {*map(_name, REQUESTS)} >= NO_PREFIX | CALLED_READ_ONLY


@pytest.mark.parametrize("case", _cases(ANSWERS), ids=_name)
def test_an_answer_means_what_the_standard_says(
    service: Service, monkeypatch: pytest.MonkeyPatch, case: JsonObject
) -> None:
    def say(to: BaseHTTPRequestHandler) -> None:
        status = case["status"]
        if isinstance(status, int):
            given = case.get("body_hex")
            raw = bytes.fromhex(given) if isinstance(given, str) else as_text(case["body"]).encode()
            answer(to, status, raw)

    service.say = say
    manifest = described(statuses=ANSWERS["statuses"])
    said = _ask(service, monkeypatch, manifest, {"text": "a", "limit": "5"})
    assert (said["outcome"], len(service.seen)) == (case["class"], 1)
