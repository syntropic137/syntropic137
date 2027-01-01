"""The longest line that the broker writes, and the reader of the record that has to take it."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from test_build_proof import call as build
from test_build_proof import checker, tested
from test_build_proof import service as builds
from test_http_contract import described, one
from test_http_tools import HttpSetup, desk_of
from test_http_tools import service as api

from syn_recipe.evals.sockets import LONGEST_REQUEST
from syn_recipe.http_inputs import ESCAPED_BYTES, LONGEST_TEXT
from syn_recipe.jobs import proof
from syn_recipe.jobs.files import Kept, Limits, Returned
from syn_recipe.jobs.record_limits import (
    LONGEST_CONTRACT,
    LONGEST_DETAIL,
    MOST_LINE_BYTES,
    MOST_TEXT_BYTES,
)
from syn_recipe.jobs.registry import NotSettledError

if TYPE_CHECKING:
    from pathlib import Path

    from test_build_proof import Checker
    from test_build_proof import Service as Builds
    from test_http_tools import Service as Api

    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

__all__ = ["api", "builds", "checker"]  # the fixtures

# Twelve bytes in JSON, and four as they are.
WIDE = "\N{WOMAN}"
TEXTS = [f"t{n}" for n in range(8)]
NAMED = ("--tool", "example.build-service")
LONGEST_VERSION = "1.0." + "1" * (LONGEST_CONTRACT - len("example.issues@1.0."))


def _wide(texts: list[str], *, last: int = LONGEST_TEXT, version: str = "1.0.0") -> JsonObject:
    """An operation with free texts and one input of any length, and a long word about a status."""
    names = [*texts, "other"]
    manifest = one("POST", "/v1", "mutating", *names, json={name: f"{{{name}}}" for name in names})
    contract = manifest["contract"]
    assert isinstance(contract, dict)
    operations = contract["operations"]
    assert isinstance(operations, list)
    assert isinstance(operations[0], dict)
    asked = operations[0]["input"]
    assert isinstance(asked, dict)
    lengths = dict.fromkeys(texts, LONGEST_TEXT) | {texts[-1]: last}
    takes: JsonObject = {name: {"type": "string", "max_length": n} for name, n in lengths.items()}
    asked["properties"] = takes | {"other": {"type": "string", "pattern": f"{WIDE}+"}}
    said: JsonObject = {"status": 200, "class": "pass", "retry": "never"}
    said["meaning"] = WIDE * (LONGEST_DETAIL + 1)
    return described(operations=operations, statuses=[said], version=version)


@pytest.fixture
def http(tmp_path: Path) -> HttpSetup:
    (tmp_path / "http").mkdir()
    return HttpSetup(tmp_path / "http")


def test_the_longest_line_of_the_broker_does_not_hinder_the_proof_of_a_build(
    http: HttpSetup, api: Api, builds: Builds, checker: Checker
) -> None:
    http.describe(_wide(TEXTS, version=LONGEST_VERSION))
    http.sign(allows=["mutating"])
    desk = desk_of(http, api)
    inputs: JsonObject = dict.fromkeys(TEXTS, WIDE * LONGEST_TEXT)
    # As JSON, all but the free text has to fit in a request without any.
    bare = len(json.dumps(dict.fromkeys([*TEXTS, "other"], "")))
    most = (LONGEST_REQUEST - bare) // len(json.dumps(WIDE)[1:-1])
    asked: JsonObject = {"tool": "issues", "operation": "do"}
    _, said = desk.answer(asked | {"inputs": inputs | {"other": WIDE * most}})
    assert isinstance(said, dict)
    assert said["outcome"] == "pass"
    line = desk.record.read_bytes().removesuffix(b"\n")
    record = json.loads(line)
    assert record["inputs"] == inputs | {"other": WIDE * most}
    assert record["detail"] == WIDE * LONGEST_DETAIL
    # Not a limit that is merely large: what is left is for files and names.
    assert MOST_LINE_BYTES - 10_000 < len(line) <= MOST_LINE_BYTES < proof.MOST_RECORD_BYTES
    builds.knows(tested())
    code, out = checker.on(build(), line, options=NAMED)
    assert (code, json.loads(out)["lines_without_a_claim"]) == (0, 1)
    # With one more it is not sent, and the record has none of it.
    _, said = desk.answer(asked | {"inputs": inputs | {"other": WIDE * (most + 1)}})
    assert isinstance(said, dict)
    assert (said["outcome"], said["detail"]) == ("refused", "do does not accept that much")
    assert len(api.seen) == 1
    assert len(desk.record.read_bytes().splitlines()[1]) < 1000


def test_the_most_files_have_room_beside_everything_else() -> None:
    limits = Limits()
    file = Kept("a" * 64, "image/jpeg", limits.file_bytes, "f" * 64)
    said = json.dumps(Returned((file,) * limits.files).as_json())
    texts_and_names = LONGEST_REQUEST + MOST_TEXT_BYTES + LONGEST_DETAIL * ESCAPED_BYTES
    # The rest is at most this, for the keys, the ids and the names.
    assert len(said) + 4000 < MOST_LINE_BYTES - texts_and_names


@pytest.mark.parametrize(("more", "code"), [(0, 0), (1, 3)])
def test_a_line_over_the_limit_is_not_read(
    builds: Builds, checker: Checker, more: int, code: int
) -> None:
    builds.knows(tested())
    other: JsonObject = {"contract": "example.issues@1.0.0", "tool": "issues", "operation": "do"}
    other |= dict.fromkeys(("commit", "build_job", "build_secs", "crates_compiled"))
    short = len(json.dumps(build(**other, detail="")))
    line = json.dumps(build(**other, detail="x" * (MOST_LINE_BYTES - short + more))).encode()
    assert len(line) == MOST_LINE_BYTES + more
    assert checker.on(build(), line, options=NAMED)[0] == code


def test_an_operation_with_more_text_than_a_record_holds_is_refused_before_the_job(
    http: HttpSetup,
) -> None:
    http.describe(_wide(TEXTS))
    http.sign(allows=["mutating"])
    assert http.settled()
    http.describe(_wide([*TEXTS, "t8"], last=1))
    http.sign(allows=["mutating"])
    with pytest.raises(NotSettledError, match="more free text than a record holds"):
        http.settled()


def test_a_contract_with_a_longer_name_than_a_record_holds_is_refused(http: HttpSetup) -> None:
    http.describe(described(version=LONGEST_VERSION))
    assert http.settled()
    http.describe(described(version=LONGEST_VERSION + "1"))
    with pytest.raises(NotSettledError, match="too long for the record"):
        http.settled()
