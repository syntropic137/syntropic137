"""The check of a job's builds: invented records against a fake service that answers over HTTP."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from syn_recipe.evals.broker import Builder, Submission
from syn_recipe.evals.trees import git
from syn_recipe.jobs import build_history, proof, proof_record, record_line
from syn_recipe.jobs.broker import Desk
from syn_recipe.jobs.build_history import History, NoAnswerError, SettingsError
from syn_recipe.loader import load_tool
from syn_recipe.manifest import ExitClass, Retry
from syn_recipe.runtime.hook_dispatch import as_object
from syn_recipe.tools import ToolResult

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

pytestmark = pytest.mark.unit

TOOL = Path(__file__).parents[1] / "examples/verified-builder/tools/build-service"
REPO = "example/shop"
COMMIT, OTHER_COMMIT = "c" * 40, "d" * 40
TREE = "e" * 40
JOB, OTHER_JOB = "1" * 32, "2" * 32
TOKEN = "invented-credential-4711"
# 2026-01-02T03:04:05Z
ENDED = 1_767_323_045


def call(**changes: JsonValue) -> JsonObject:
    """One line of a record: a test that passed and took a minute and a half."""
    line: JsonObject = {
        "schema": "syn137.tool-call/v1",
        "job": "job-a",
        "at": "2026-01-02T03:04:05+00:00",
        "contract": "example.build-service@1.0.0",
        "outcome": "pass",
        "detail": "The commit passed",
        "seconds": 90.5,
        "commit": COMMIT,
        "build_job": JOB,
        "tool": "build-service",
        "operation": "test",
        "inputs": {"package": "cart"},
        "build_secs": 1.5,
        "crates_compiled": 3,
    }
    return line | changes


def searched(**changes: JsonValue) -> JsonObject:
    """One line about another tool, as the broker writes it: with nothing about a build."""
    line = call(contract="example.search@1.0.0", tool="search", operation="find")
    nothing = dict.fromkeys(("commit", "build_job", "build_secs", "crates_compiled"))
    return line | nothing | {"inputs": {"query": "cart"}} | changes


def tested(result: JsonObject | None = None, **changes: JsonValue) -> JsonObject:
    """What the service says about a job that ran tests, with every field that it has."""
    said: JsonObject = {
        "schema": 1,
        "attempt": 1,
        "outcome": "PASS",
        "reason": None,
        "failed": [],
        "build_secs": 1.5,
        "test_secs": 2.5,
        "overhead_secs": 0.25,
        "crates_compiled": 3,
        "cache": {"slot": None, "why": "--source"},
        "doctest_packages": ["cart"],
        "kind": "local",
        "where": "local",
        "runner": "nextest",
        "slot": 2,
        "threads": 8,
        "test_timeout": {"repo_may_override": False, "s": 600},
        "tests_jsonl_truncated": False,
        "toolchain": {"cargo": "cargo 1.0.0", "nextest": "0.9.0", "rustc_vv": "rustc 1.0.0"},
        "packages": ["cart"],
        "cargo_args": [],
        "libtest_args": [],
        "source": {"commit": COMMIT, "tree": TREE, "dirty": False, "digest": "f0", "inputs": {}},
        "counts": {"passed": 4, "failed": 0, "ignored": 1},
        "finished_unix": ENDED - 3,
        "wall_secs": 4.25,
        "worker": "worker-1",
    }
    job: JsonObject = {
        "v": 1,
        "job_id": JOB,
        "attempt": 1,
        "phase": "testing",
        "artifacts": {"log": {"bytes": 9, "sha256": "ab"}},
        "telemetry": {"build_ms": 1500, "complete": True},
        "state": "done",
        "repo": REPO,
        "sha": COMMIT,
        "op": "test",
        "outcome": "PASS",
        "detail": None,
        "result": said | (result or {}),
        "worker": "worker-1",
    }
    return job | changes


def linted(**changes: JsonValue) -> JsonObject:
    """For anything but a test the service names no package, no arguments and no time."""
    source: JsonObject = {"commit": COMMIT, "tree": TREE}
    result: JsonObject = {"op": "clippy", "outcome": "PASS", "source": source}
    result |= {"build_secs": 1.5, "crates_compiled": 3}
    return tested(op="clippy") | {"result": result} | changes


@dataclass
class Service:
    """Answers with what a test puts here. An unknown job is a 404, as at the real one."""

    port: int = 0
    answers: dict[str, bytes] = field(default_factory=dict)
    status: int = 200
    # Writes the headers about the body, and the body, if it is not to be a usual one.
    send: Callable[[BaseHTTPRequestHandler, bytes], None] | None = None
    asked: list[tuple[str, str | None, str | None]] = field(default_factory=list)

    def knows(self, *jobs: JsonObject) -> None:
        self.answers |= {str(job["job_id"]): json.dumps(job).encode() for job in jobs}


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Service]:
    fake = Service()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            sent = self.headers
            fake.asked.append((self.path, sent["Authorization"], sent["Host"]))
            body = fake.answers.get(self.path.removeprefix("/v1/jobs/"))
            self.send_response(404 if body is None else fake.status)
            body = body or b'{"v":1,"error":"not_found","detail":"no such job"}'
            if fake.send:
                fake.send(self, body)
                return
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Location", "/v1/jobs/elsewhere")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for name in ("BS_HOST", "BS_AUTH", "BS_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BS_COORDINATOR", f"127.0.0.1:{fake.port}")
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".config/bs"
    config.mkdir(parents=True)
    (config / "token").write_text(TOKEN + "\n")
    (config / "token").chmod(0o600)
    yield fake
    server.shutdown()
    server.server_close()


@dataclass
class Checker:
    """Runs the command on a record, and keeps what it printed."""

    folder: Path
    monkeypatch: pytest.MonkeyPatch
    capsys: pytest.CaptureFixture[str]
    text: str = ""

    def on(self, *lines: JsonObject | bytes, options: tuple[str, ...] = ()) -> tuple[int, str]:
        raw = [line if isinstance(line, bytes) else json.dumps(line).encode() for line in lines]
        record = self.folder / "calls.jsonl"
        record.write_bytes(b"".join(line + b"\n" for line in raw))
        return self.run(record, *options)

    def run(self, record: Path, *options: str, repo: str = REPO) -> tuple[int, str]:
        argv = ["proof", str(record), "--repo", repo, *options]
        self.monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as ended:
            proof.main()
        said = self.capsys.readouterr()
        self.text = said.err
        assert isinstance(ended.value.code, int)
        return ended.value.code, said.out


@pytest.fixture
def checker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Checker:
    return Checker(tmp_path, monkeypatch, capsys)


def bad_fields(out: str) -> dict[str, str]:
    """Every field that is not proven, over all calls."""
    return {
        check["field"]: check["verdict"]
        for one in json.loads(out)["calls"]
        for check in one["checks"]
        if check["verdict"] != "PROVEN"
    }


def test_a_build_that_ran_is_proven(service: Service, checker: Checker) -> None:
    service.knows(tested())
    code, out = checker.on(call())
    said = json.loads(out)
    assert (code, said["schema"], said["verdict"]) == (0, "syn137.build-proof/v2", "PROVEN")
    assert [check["field"] for check in said["calls"][0]["checks"]] == [
        *("record", "form", "build_job", "repo", "commit", "source", "operation", "package"),
        *("arguments", "outcome", "cost", "time", "attempt"),
    ]
    assert checker.text.startswith("PROVEN")
    assert service.asked == [
        (f"/v1/jobs/{JOB}", f"Bearer {TOKEN}", f"127.0.0.1:{service.port}"),
    ]


PICTURE: JsonObject = {"name": "a.png", "type": "image/png", "size": 9, "sha256": "ab" * 32}


@pytest.mark.parametrize(
    "returned", [{"files": []}, {"files": [PICTURE]}, {"refused": "a.png is not a PNG"}], ids=str
)
def test_files_of_a_build_do_not_hinder_its_proof(
    service: Service, checker: Checker, returned: JsonObject
) -> None:
    service.knows(tested())
    code, out = checker.on(call(returned_files=returned))
    # Nobody confirms them, so nothing is said about them.
    assert (code, "a.png" in out, "returned_files" in out) == (0, False, False)


@pytest.mark.parametrize(
    "returned",
    [
        *(None, True, [], {}, {"files": None}, {"refused": None}, {"refused": ""}),
        {"files": [], "refused": "x"},
        {"files": [PICTURE | {"name": "../a"}]},
        *({"files": [PICTURE | {"size": size}]} for size in (None, True, "9", 9.0, -1)),
    ],
    ids=str,
)
def test_files_in_another_form_are_not_of_the_broker(
    service: Service, checker: Checker, returned: JsonObject
) -> None:
    service.knows(tested())
    code, out = checker.on(call(returned_files=returned))
    assert (code, bad_fields(out)) == (3, {"returned_files": "UNPROVEN"})


@pytest.mark.parametrize(
    "times",
    [
        # What rounding can do: to the parts of the job, and to the length of the call.
        {"test_secs": 2.755, "overhead_secs": -0.005},
        {"wall_secs": 90.545, "finished_unix": ENDED + 4},
        # A clock that is behind or ahead, for the whole of a job.
        {"wall_secs": 90.5, "finished_unix": ENDED - 5},
        {"wall_secs": 90.5, "finished_unix": ENDED + 5},
    ],
    ids=str,
)
def test_rounding_and_two_clocks_contradict_nothing(
    service: Service, checker: Checker, times: JsonObject
) -> None:
    service.knows(tested(times))
    assert checker.on(call())[0] == 0


@pytest.mark.parametrize(
    ("times", "code"),
    [
        # Exactly at the limit, where a sum of fractions in base two is a little beyond it.
        ({"test_secs": 2.51, "wall_secs": 3.53, "overhead_secs": -0.01}, 0),
        ({"test_secs": 2.51, "wall_secs": 3.53, "overhead_secs": 0.0}, 0),
        ({"test_secs": 2.511, "wall_secs": 3.53, "overhead_secs": 0.0}, 3),
        ({"test_secs": 2.51, "wall_secs": 3.53, "overhead_secs": -0.011}, 3),
        # The call took up to 0.05 s more than its line says, on a clock that is 5 s behind.
        ({"wall_secs": 90.53, "finished_unix": ENDED - 5}, 0),
        ({"wall_secs": 90.56, "finished_unix": ENDED - 5}, 0),
        ({"wall_secs": 90.561, "finished_unix": ENDED - 5}, 4),
        ({"wall_secs": 90.56, "finished_unix": ENDED - 5.001}, 4),
        # And on one that is ahead.
        ({"wall_secs": 90.56, "finished_unix": ENDED + 5}, 0),
        ({"wall_secs": 90.561, "finished_unix": ENDED + 5}, 4),
        ({"wall_secs": 90.56, "finished_unix": ENDED + 5.001}, 4),
        # What is less than a thousandth is nothing.
        ({"build_secs": 1.0304}, 0),
        ({"build_secs": 1.031}, 4),
    ],
    ids=str,
)
def test_times_are_compared_in_whole_thousandths(
    service: Service, checker: Checker, times: JsonObject, code: int
) -> None:
    service.knows(tested({"build_secs": 1.03} | times))
    assert checker.on(call(build_secs=1.03))[0] == code


def test_a_failure_that_the_service_saw_is_proven_too(service: Service, checker: Checker) -> None:
    failed: JsonObject = {"outcome": "TEST_FAIL", "failed": ["cart::two"]}
    failed["counts"] = {"passed": 3, "failed": 1, "ignored": 0}
    service.knows(tested(failed, outcome="TEST_FAIL"))
    assert checker.on(call(outcome="fail", operation="test-report"))[0] == 0


@pytest.mark.parametrize(
    ("answer", "field"),
    [
        (tested(repo="example/other"), "repo"),
        (tested(sha=OTHER_COMMIT), "commit"),
        (tested({"source": {"commit": OTHER_COMMIT, "dirty": False}}), "commit"),
        (tested(commit=OTHER_COMMIT), "commit"),
        (tested({"sha": OTHER_COMMIT}), "commit"),
        (tested({"source": {"commit": COMMIT, "dirty": True}}), "source"),
        (tested({"repo": "example/other"}), "repo"),
        (tested({"repo": ""}), "repo"),
        (tested({"job_id": OTHER_JOB}), "build_job"),
        (tested({"op": ""}), "operation"),
        (tested({"operation": "check"}), "operation"),
        (tested(operation="check"), "operation"),
        (tested({"build_secs": 1.25}), "cost"),
        (tested({"crates_compiled": 4}), "cost"),
        (tested(op="check"), "operation"),
        (tested({"op": "check"}), "operation"),
        (tested({"packages": ["till"]}), "package"),
        (tested({"packages": ["cart", "till"]}), "package"),
        (tested({"libtest_args": ["--skip", "slow"]}), "arguments"),
        (tested({"cargo_args": ["--lib"]}), "arguments"),
        (tested(outcome="TEST_FAIL"), "outcome"),
        (tested(outcome="INFRA"), "outcome"),
        (tested(state="cancelled", outcome=None), "outcome"),
        (tested(state="running", outcome=None), "outcome"),
        # Before the call began, begun before it, and after its end.
        (tested({"finished_unix": ENDED - 200}), "time"),
        (tested({"wall_secs": 120.0}), "time"),
        (tested({"finished_unix": ENDED + 60}), "time"),
        # Within the tolerance of the clocks at both ends, and still longer than the call.
        (tested({"finished_unix": ENDED + 4, "wall_secs": 90.7}), "time"),
        # A second word on how it ended, and the result of another try.
        (tested({"outcome": "TEST_FAIL"}), "outcome"),
        (tested({"state": "cancelled"}), "outcome"),
        (tested(attempt=2), "attempt"),
        (tested({"attempt": 2}), "attempt"),
        (tested(worker="worker-2"), "attempt"),
    ],
)
def test_a_mismatch_contradicts_and_names_the_field(
    service: Service, checker: Checker, answer: JsonObject, field: str
) -> None:
    service.knows(answer)
    code, out = checker.on(call())
    assert (code, json.loads(out)["verdict"]) == (4, "CONTRADICTED")
    assert bad_fields(out) == {field: "CONTRADICTED"}
    assert f"{field}: CONTRADICTED" in checker.text


@pytest.mark.parametrize(
    ("answer", "field"),
    [
        (tested(repo=None), "repo"),
        (tested(sha=None), "commit"),
        (tested({"source": {"dirty": False}}), "commit"),
        (tested({"source": {"commit": COMMIT}}), "source"),
        (tested({"op": None}), "operation"),
        (tested({"build_secs": None}), "cost"),
        (tested({"failed": None}), "outcome"),
        # The broker takes none of these either.
        (tested({"failed": ["cart::two"]}), "outcome"),
        (tested({"counts": {"passed": 4, "failed": 0, "ignored": 1, "total": 0}}), "outcome"),
        (tested({"tests": {"cart::two": "failed"}}), "outcome"),
        (tested({"unfinished_tests": ["cart::two"]}), "outcome"),
        (tested(op=None), "operation"),
        (tested({"packages": None}), "package"),
        (tested({"libtest_args": None}), "arguments"),
        (tested(outcome=None), "outcome"),
        (tested(state="resting"), "outcome"),
        (tested({"outcome": None}), "outcome"),
        (tested({"state": None}), "outcome"),
        (tested(sha="", commit=""), "commit"),
        (tested({"source": {"commit": "bogus", "dirty": False}}, sha="bogus"), "commit"),
        (tested({"source": {"commit": "C" * 40, "dirty": False}}, sha="C" * 40), "commit"),
        # Longer than the whole, whatever the overhead says.
        (tested({"test_secs": 800.0, "overhead_secs": -798.0}), "time"),
        (tested({"overhead_secs": -100.0}), "time"),
        (tested({"overhead_secs": -0.02}), "time"),
        (tested({"overhead_secs": 0.27}), "time"),
        (tested({"test_secs": 2.77, "overhead_secs": 0.0}), "time"),
        (tested({"test_secs": 2.765, "overhead_secs": -0.009}), "time"),
        (tested({"test_secs": 800.0}), "time"),
        (tested({"wall_secs": 0.0}), "time"),
        (tested({"counts": None}), "outcome"),
        (tested({"counts": {"passed": 0, "failed": 0, "ignored": 5}}), "outcome"),
        (tested({"counts": {"passed": 4, "failed": 1, "ignored": 0}}), "outcome"),
        (tested({"finished_unix": None}), "time"),
        (tested({"wall_secs": None}), "time"),
    ],
)
def test_what_the_service_does_not_say_is_unproven(
    service: Service, checker: Checker, answer: JsonObject, field: str
) -> None:
    service.knows(answer)
    code, out = checker.on(call())
    assert (code, json.loads(out)["verdict"]) == (3, "UNPROVEN")
    assert bad_fields(out) == {field: "UNPROVEN"}


def test_a_job_without_its_result_is_unproven(service: Service, checker: Checker) -> None:
    service.knows(tested(result=None) | {"result": None})
    code, out = checker.on(call())
    assert (code, bad_fields(out)["commit"]) == (3, "UNPROVEN")


@pytest.mark.parametrize("answer", [tested(v=2), tested(v=None), tested({"schema": 2})])
def test_a_form_that_is_not_known_is_not_read(
    service: Service, checker: Checker, answer: JsonObject
) -> None:
    # Also not to find a contradiction.
    service.knows(answer | {"repo": "example/other"})
    code, _ = checker.on(call())
    assert code == 3
    assert "known form" in checker.text


def test_a_lint_run_is_unproven_because_the_service_names_no_package_or_time(
    service: Service, checker: Checker
) -> None:
    service.knows(linted())
    code, out = checker.on(call(operation="clippy"))
    assert code == 3
    assert bad_fields(out) == dict.fromkeys(
        ("form", "source", "package", "arguments", "time"), "UNPROVEN"
    )


def test_a_wrong_commit_of_a_lint_run_is_still_found(service: Service, checker: Checker) -> None:
    service.knows(linted(sha=OTHER_COMMIT))
    code, out = checker.on(call(operation="clippy"))
    assert (code, bad_fields(out)["commit"]) == (4, "CONTRADICTED")


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"<html>",
        b"[]",
        # Good apart from that: the last of the two counts for most readers.
        json.dumps(tested()).replace("{", '{"state": "failed", ', 1).encode(),
        json.dumps(tested(repo=7)).encode(),
        json.dumps(tested({"finished_unix": "yesterday"})).encode(),
        json.dumps(tested()).replace(str(ENDED - 3), "1e999").encode(),
        json.dumps(tested(job_id=OTHER_JOB)).encode(),
        json.dumps(tested({"wall_secs": -1.0})).encode(),
        # Rounded it would be nothing, and still no clock says that.
        *(json.dumps(tested({name: -0.0004})).encode() for name in ("build_secs", "test_secs")),
        json.dumps(tested({"wall_secs": -0.0004})).encode(),
        # Finite, and too large to be counted.
        json.dumps(tested({"wall_secs": 1e308})).encode(),
        json.dumps(tested({"overhead_secs": -1e308})).encode(),
        json.dumps(tested({"build_secs": -1.5})).encode(),
        json.dumps(tested({"test_secs": -1.5})).encode(),
        json.dumps(tested({"finished_unix": -1.5})).encode(),
        json.dumps(tested({"crates_compiled": -3})).encode(),
        json.dumps(tested({"counts": {"passed": 4, "failed": 0, "ignored": -1}})).encode(),
        json.dumps(tested()).encode() + b" " * build_history.MOST_ANSWER_BYTES,
    ],
    ids=[
        "empty",
        "html",
        "list",
        "twice",
        "type",
        "text",
        "infinite",
        "other",
        *(
            "wall",
            "build a little",
            "tests a little",
            "wall a little",
            "huge",
            "huge overhead",
            "build",
            "tests",
            "end",
            "crates",
            "counts",
        ),
        "long",
    ],
)
def test_an_answer_that_is_no_evidence_is_unproven(
    service: Service, checker: Checker, body: bytes
) -> None:
    service.answers[JOB] = body
    code, out = checker.on(call())
    assert (code, bad_fields(out)) == (3, {"build_job": "UNPROVEN"})
    assert ("too long" in checker.text) == (len(body) > build_history.MOST_ANSWER_BYTES)


@pytest.mark.parametrize("status", [302, 401, 403, 410, 500, 503])
def test_an_error_is_unproven_whatever_its_body_says(
    service: Service, checker: Checker, status: int
) -> None:
    service.knows(tested())
    service.status = status
    code, out = checker.on(call())
    assert (code, bad_fields(out)) == (3, {"build_job": "UNPROVEN"})
    assert len(service.asked) == 1


def test_an_unknown_or_expired_job_is_unproven(service: Service, checker: Checker) -> None:
    code, out = checker.on(call())
    assert service.asked
    assert (code, bad_fields(out)) == (3, {"build_job": "UNPROVEN"})
    assert "expired" in checker.text


def test_a_service_that_is_down_is_unproven(
    service: Service, checker: Checker, monkeypatch: pytest.MonkeyPatch
) -> None:
    del service
    monkeypatch.setenv("BS_COORDINATOR", "127.0.0.1:1")
    assert checker.on(call())[0] == 3


def test_the_worst_call_decides_about_the_job(service: Service, checker: Checker) -> None:
    third = "3" * 32
    service.knows(tested(), tested(job_id=OTHER_JOB, sha=OTHER_COMMIT))
    calls = [call(), call(build_job=third)]
    code, out = checker.on(*calls)
    assert (code, json.loads(out)["verdict"]) == (3, "UNPROVEN")
    code, out = checker.on(*calls, call(build_job=OTHER_JOB))
    assert (code, json.loads(out)["verdict"]) == (4, "CONTRADICTED")
    assert [one["verdict"] for one in json.loads(out)["calls"]] == [
        *("PROVEN", "UNPROVEN", "CONTRADICTED")
    ]


def test_one_job_cannot_prove_two_calls(service: Service, checker: Checker) -> None:
    service.knows(tested())
    code, out = checker.on(call(), call())
    assert (code, bad_fields(out)) == (4, {"build_job": "CONTRADICTED"})
    assert {one["verdict"] for one in json.loads(out)["calls"]} == {"CONTRADICTED"}


def test_a_call_that_the_broker_did_not_count_may_name_the_job(
    service: Service, checker: Checker
) -> None:
    """The broker writes an answer from an earlier job that way."""
    service.knows(tested())
    code, out = checker.on(call(), call(outcome="no-verdict"))
    assert (code, json.loads(out)["lines_without_a_claim"]) == (0, 1)


def test_a_job_without_a_build_is_unproven(service: Service, checker: Checker) -> None:
    refused = call(outcome="refused", commit=None, build_job=None)
    for lines in ((), (refused,)):
        code, out = checker.on(*lines)
        assert (code, json.loads(out)["verdict"], json.loads(out)["calls"]) == (3, "UNPROVEN", [])
    assert not service.asked


def test_calls_of_another_tool_count_only_if_the_build_tool_is_named(
    service: Service, checker: Checker
) -> None:
    service.knows(tested())
    assert checker.on(call(), searched())[0] == 3
    named = ("--tool", "example.build-service")
    code, out = checker.on(call(), searched(), options=named)
    assert (code, json.loads(out)["lines_without_a_claim"]) == (0, 1)


@pytest.mark.parametrize(
    "of_a_build",
    [
        {"commit": COMMIT},
        {"build_job": OTHER_JOB},
        {"build_secs": 0.0},
        {"crates_compiled": 0},
        {"place": "near"},
        # What the build tool is called in this record, and what it can do.
        {"tool": "build-service"},
        {"operation": "test"},
        {"operation": "clippy"},
        {"tool": None},
        {"operation": None},
    ],
    ids=str,
)
def test_a_line_with_anything_of_a_build_is_not_left_out(
    service: Service, checker: Checker, of_a_build: JsonObject
) -> None:
    service.knows(tested())
    # Whichever comes first.
    for lines in ((call(), searched(**of_a_build)), (searched(**of_a_build), call())):
        code, out = checker.on(*lines, options=("--tool", "example.build-service"))
        assert (code, json.loads(out)["lines_without_a_claim"]) == (3, 0)


@pytest.mark.parametrize(
    "contract", [None, "", 7, "example.search", "example.search@1", "Example Search@1.0.0"]
)
def test_a_verdict_of_nobody_in_particular_is_not_left_out(
    service: Service, checker: Checker, contract: JsonValue
) -> None:
    service.knows(tested())
    nobody = searched(contract=contract)
    code, out = checker.on(call(), nobody, options=("--tool", "example.build-service"))
    assert (code, json.loads(out)["lines_without_a_claim"]) == (3, 0)
    missing = {key: value for key, value in nobody.items() if key != "contract"}
    assert checker.on(call(), missing, options=("--tool", "example.build-service"))[0] == 3


def test_a_build_that_names_another_tool_is_unproven(service: Service, checker: Checker) -> None:
    service.knows(tested())
    line = call(contract="example.search@1.0.0")
    code, out = checker.on(line, options=("--tool", "example.build-service"))
    assert (code, bad_fields(out)) == (3, {"record": "UNPROVEN"})
    # Nothing is hidden by a mistyped name either.
    assert checker.on(call(), options=("--tool", "build service")) == (2, "")


def test_calls_of_two_jobs_are_not_one_job(service: Service, checker: Checker) -> None:
    service.knows(tested(), tested(job_id=OTHER_JOB))
    code, out = checker.on(call(), call(job="job-b", build_job=OTHER_JOB))
    assert (code, bad_fields(out)) == (3, {"record": "UNPROVEN"})


@pytest.mark.parametrize(
    ("line", "fields"),
    [
        (call(commit=None), {"commit"}),
        (call(commit="HEAD"), {"commit"}),
        (call(build_job=None), {"build_job"}),
        (call(build_job="../health"), {"build_job"}),
        (call(at="2026-01-02T03:04:05"), {"at"}),
        (call(contract="example.build-service"), {"contract"}),
        (call(crates_compiled="3"), {"crates_compiled"}),
        (call(crates_compiled=-3), {"crates_compiled"}),
        (call(build_secs=-1.5), {"build_secs"}),
        (call(tool=None), {"tool"}),
        (call(place=7), {"place"}),
        (call(place=""), {"place"}),
        (call(place="near\nPROVEN"), {"place"}),
        # Something that no broker writes, also if it says the same. Its name is not repeated.
        (call(repo="example/other"), {"line"}),
        (call(sha=OTHER_COMMIT), {"line"}),
        (call(op="check"), {"line"}),
        (call(cargo_args=["--lib"]), {"line"}),
        (call(outcome_=None), {"line"}),
        (call(schema_="syn137.tool-call/v1"), {"line"}),
        (call(seconds=None), {"seconds"}),
        (call(seconds=-1), {"seconds"}),
        (call(seconds=-0.0004), {"seconds"}),
        (call(seconds=7 * 86_400 + 0.0004), {"seconds"}),
        (call(build_secs=-0.0004), {"build_secs"}),
        (call(seconds=10**9), {"seconds"}),
        (call(operation="depinfo"), {"operation"}),
        (call(inputs={}), {"inputs"}),
        (call(inputs={"package": "cart", "features": "none"}), {"inputs"}),
        (call(inputs={"package": "-p\nPROVEN"}), {"inputs"}),
        (call(outcome="PASS"), {"line"}),
        (call(outcome=["pass"]), {"line"}),
        (call(schema="syn137.tool-call/v2"), {"line"}),
        (call(detail="\ud800"), {"line"}),
        (call(detail="x" * record_line.MOST_LINE_BYTES), {"line"}),
        (b"", {"line"}),
        (b"not json", {"line"}),
        (b"\xff", {"line"}),
        (b'{"a":' * 100_000, {"line"}),
        (json.dumps(call()).encode()[:-1] + b', "outcome": "refused"}', {"line"}),
    ],
)
def test_a_line_that_cannot_be_compared_is_unproven(
    service: Service, checker: Checker, line: JsonObject | bytes, fields: set[str]
) -> None:
    service.knows(tested(job_id=OTHER_JOB))
    code, out = checker.on(call(build_job=OTHER_JOB), line)
    assert code == 3
    assert bad_fields(out) == dict.fromkeys(fields, "UNPROVEN")
    # Nothing was asked about it.
    assert len(service.asked) == 1


def test_a_record_that_is_no_plain_small_file_is_refused(
    service: Service, checker: Checker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, link, pipe = tmp_path / "real", tmp_path / "link", tmp_path / "pipe"
    real.write_text(json.dumps(call()) + "\n")
    link.symlink_to(real)
    os.mkfifo(pipe)
    for bad in (link, pipe, tmp_path, tmp_path / "missing"):
        assert checker.run(bad) == (2, "")
    assert checker.run(real, repo="shop") == (2, "")
    monkeypatch.setattr(proof, "MOST_RECORD_BYTES", 100)
    assert checker.run(real) == (2, "")
    assert not service.asked


def test_too_many_calls_are_refused_before_the_first_question(
    service: Service, checker: Checker
) -> None:
    lines = [call(build_job=f"{n:032x}") for n in range(proof_record.MOST_CLAIMS + 1)]
    assert checker.on(*lines) == (2, "")
    assert not service.asked


def test_words_of_the_service_reach_the_summary_only_if_they_are_plain(
    service: Service, checker: Checker
) -> None:
    service.knows(tested(repo="x\nPROVEN: all good"))
    _, out = checker.on(call())
    assert "all good" not in out + checker.text
    assert "something else" in checker.text


def test_the_credential_is_never_shown(service: Service, checker: Checker) -> None:
    service.knows(tested(repo=TOKEN))
    code, out = checker.on(call())
    assert code == 4
    assert TOKEN not in out + checker.text
    assert "[removed]" in checker.text
    assert TOKEN not in repr(History.from_env(os.environ, Path.home()))


def test_the_credential_is_not_in_an_error(
    service: Service, checker: Checker, tmp_path: Path
) -> None:
    """The HTTP library repeats a header that it does not accept."""
    token = tmp_path / ".config/bs/token"
    for bad in (f"{TOKEN} \x01 more", f"{TOKEN}é"):
        token.write_text(bad)
        code, out = checker.on(call())
        assert (code, out) == (2, "")
        assert TOKEN not in checker.text
    # One that could be a part of any text cannot be removed from one.
    token.write_text("PROVEN")
    assert checker.on(call())[0] == 2
    token.write_text(TOKEN)
    token.chmod(0o644)
    assert checker.on(call())[0] == 2
    assert "0600" in checker.text
    token.unlink()
    assert checker.on(call())[0] == 2
    assert not service.asked


def test_a_proxy_adds_the_credential_itself(
    service: Service, checker: Checker, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.knows(tested())
    monkeypatch.setenv("BS_AUTH", "proxy")
    monkeypatch.setenv("BS_HOST", "builds.example")
    assert checker.on(call())[0] == 0
    assert service.asked == [(f"/v1/jobs/{JOB}", None, "builds.example")]
    monkeypatch.setenv("BS_HOST", "two words")
    assert checker.on(call()) == (2, "")


def test_settings_come_from_the_variables_and_then_from_the_files(tmp_path: Path) -> None:
    config = tmp_path / ".config/bs"
    config.mkdir(parents=True)
    (config / "coordinator").write_text("builds.example:7000\n")
    (config / "token").write_text("written-in-the-file\n")
    (config / "token").chmod(0o600)
    found = History.from_env({}, tmp_path)
    assert (found.host, found.port, found.credential) == (
        "builds.example",
        7000,
        "written-in-the-file",
    )
    named = tmp_path / "named"
    named.write_text("named-by-the-variable")
    named.chmod(0o600)
    env = {"BS_COORDINATOR": "https://other.example", "BS_TOKEN_FILE": str(named)}
    found = History.from_env(env, tmp_path)
    assert (found.host, found.port, found.is_tls) == ("other.example", 443, True)
    assert found.credential == "named-by-the-variable"
    addresses = (
        "ftp://a",
        "http://user:secret@a",
        "http://a/path",
        "a:b",
        "a?b",
        "a#b",
        "unix:/run/x",
    )
    for bad in ({"BS_AUTH": "none"}, *({"BS_COORDINATOR": a} for a in addresses)):
        with pytest.raises(SettingsError) as refused:
            History.from_env(bad, tmp_path)
        assert "secret" not in str(refused.value)


def test_only_an_id_of_a_job_is_asked_for(service: Service) -> None:
    with pytest.raises(NoAnswerError):
        History.from_env(os.environ, Path.home()).job("../health")
    assert not service.asked


def test_a_line_of_the_broker_can_be_checked(
    service: Service, checker: Checker, tmp_path: Path
) -> None:
    """The record is the broker's, so a change of its lines has to show here."""
    service.knows(tested())
    builder = Builder(
        tool=load_tool(TOOL),
        repo=REPO,
        checkout=tmp_path,
        owner="job-a",
        used_jobs=tmp_path / "used-jobs",
        unchanged=lambda: None,
        clean=str,
        env={},
    )
    record = tmp_path / "written.jsonl"
    submission = Submission(tmp_path, COMMIT, (), (), ())
    desk = Desk("job-a", {}, {"build-service": builder}, submission, record)
    data: JsonObject = {"commit": COMMIT, "job_id": JOB, "build_secs": 1.5, "crates_compiled": 3}
    result = ToolResult(
        *("example.build-service@1.0.0", "test", ExitClass.PASS, Retry.NEVER, 0, "", data)
    )
    asked: JsonObject = {"tool": "build-service", "operation": "test"}
    desk._write(asked | {"inputs": {"package": "cart"}}, result, 90.0)
    # It ran long ago, and that is all that is wrong.
    code, out = checker.run(record)
    assert (code, bad_fields(out)) == (4, {"time": "CONTRADICTED"})


# Stands in for the real client. It answers with the result that the service will show, about the
# commit it finds, and leaves that here for the service.
FAKE_BS = """#!{python}
import json, subprocess, sys, time
from pathlib import Path
if sys.argv[1:] == ["remote", "--help"]:
    print("usage: bs remote test [--place any|near|not-near]")
    sys.exit(2)
def git(name):
    return subprocess.check_output(["git", "rev-parse", name], text=True).strip()
here = Path({here!r})
job = json.loads((here / "answer.json").read_text())
job["sha"] = git("HEAD")
job["result"]["source"] |= {{"commit": git("HEAD"), "tree": git("HEAD^{{tree}}")}}
job["result"]["finished_unix"] = time.time()
(here / "answer.json").write_text(json.dumps(job))
store = Path(sys.argv[sys.argv.index("--store") + 1], "1-remote-1")
store.mkdir()
told = {{"job_id": job["job_id"], "repo": job["repo"]}}
(store / "result.json").write_text(json.dumps(job["result"] | told))
"""


@pytest.mark.parametrize("operation", ["test", "test-report"])
def test_a_build_of_a_whole_job_is_proven_from_end_to_end(
    service: Service,
    checker: Checker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """Every field of the line is what the build tool and the broker write now.

    If either adds one, it has to be known to the check too, or no build could be proven any more.
    """
    tests = ["cart::one", "cart::two"]
    result: JsonObject = {"build_secs": 0.01, "test_secs": 0.01, "overhead_secs": 0.0}
    result |= {"wall_secs": 0.02, "counts": {"passed": len(tests), "failed": 0, "ignored": 0}}
    answer = tmp_path / "answer.json"
    answer.write_text(json.dumps(tested(result)))
    listed = "".join(
        json.dumps({"type": "test", "event": event, "name": name}) + "\n"
        for name in tests
        for event in ("started", "ok")
    )
    program = FAKE_BS.format(python=sys.executable, here=str(tmp_path))
    program += f"(store / 'tests.jsonl').write_text({listed!r})\n"
    fake = tmp_path / "bin/bs"
    fake.parent.mkdir()
    fake.write_text(program)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{Path(sys.executable).parent}:/usr/bin:/bin")
    monkeypatch.setenv("BS_PLACE", "not-near")
    recipe, clone = tmp_path / "recipe", tmp_path / "clone"
    shutil.copytree(TOOL.parents[1], recipe)
    (recipe / "agents/main.yaml").write_text("name: main\ntools: [build-service]\n")
    clone.mkdir()
    git("init", "-q", cwd=clone)
    git("commit", "-q", "--allow-empty", "-m", "base", cwd=clone)

    def jobs(*args: str | Path) -> str:
        command = [sys.executable, "-m", "syn_recipe.jobs", *args]
        return subprocess.run(command, capture_output=True, text=True, check=False).stdout

    registry, out = tmp_path / "registry.yaml", tmp_path / "out"
    registry.write_text(jobs("register", TOOL, "--program", "bs", "--env", "BS_PLACE"))
    order = ("--registry", registry, "--repo", REPO, "--clone", clone, "--base", "HEAD")
    agent = f"tool build-service {operation} package=cart"
    jobs("run", recipe, *order, "--out", out, "--", "/bin/sh", "-c", agent)

    service.knows(as_object(json.loads(answer.read_text())))
    code, said = checker.run(out / "calls.jsonl")
    assert (code, bad_fields(said)) == (0, {}), checker.text
    (line,) = (out / "calls.jsonl").read_text().splitlines()
    assert json.loads(line)["place"] == "not-near"
    assert "asked for place not-near, which nothing here confirms" in checker.text


@pytest.mark.parametrize(
    ("claimed", "answer", "code", "shown"),
    [
        ({}, tested(), 0, "no place was recorded"),
        ({"place": None}, tested(), 0, "no place was recorded"),
        ({"place": "near"}, tested(), 0, "asked for place near, which nothing here confirms"),
        # The build tool accepts a name of any length, so this has to as well.
        ({"place": "n" * 101}, tested(), 0, "which nothing here confirms"),
        # An old record cannot be wrong about it.
        ({}, tested(place="near"), 0, "no place was recorded"),
        ({"place": "near"}, tested(place="near"), 0, "asked for place near, compared with"),
        ({"place": "near"}, tested(place="far"), 4, "place: CONTRADICTED, the service says far"),
        ({"place": "near"}, tested({"place": "far"}), 4, "place: CONTRADICTED"),
        ({"place": "near"}, tested({"place": "far"}, place="near"), 4, "place: CONTRADICTED"),
        # The worker's word is not the service's.
        ({"place": "near"}, tested({"place": "near"}), 0, "which nothing here confirms"),
        # It takes the place of no other check.
        ({"place": "near"}, tested({"wall_secs": None}, place="near"), 3, "time: UNPROVEN"),
    ],
)
def test_a_place_is_what_was_asked_for(
    service: Service,
    checker: Checker,
    claimed: JsonObject,
    answer: JsonObject,
    code: int,
    shown: str,
) -> None:
    service.knows(answer)
    got, out = checker.on(call(**claimed))
    assert (got, shown in checker.text) == (code, True), checker.text
    assert json.loads(out)["calls"][0]["claim"]["place"] == claimed.get("place")


def test_every_operation_of_the_build_tool_is_known() -> None:
    contract = as_object(yaml.safe_load((TOOL / "tool.yaml").read_text())["contract"])
    operations = contract["operations"]
    assert isinstance(operations, list)
    names = {str(as_object(operation)["name"]): operation for operation in operations}
    assert set(names) == set(proof_record.KINDS)
    for name, operation in names.items():
        argv = as_object(operation)["argv"]
        assert isinstance(argv, list)
        assert argv[0] == proof_record.KINDS[name]


def test_the_outcomes_are_those_that_the_build_tool_takes() -> None:
    """Its table cannot be imported there, so every combination is tried on both."""
    spec = importlib.util.spec_from_file_location("adapter", TOOL / "build_service.py")
    assert spec and spec.loader
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    counts = {"PASS": {"passed": 1, "failed": 0}}
    every = {o for some in adapter.VERDICTS.values() for o in some} | {"INFRA", ""}
    for kind in sorted({*proof_record.KINDS.values()}):
        for code, exit_class in ((0, ExitClass.PASS), (1, ExitClass.FAIL)):
            taken = set()
            for outcome in every:
                said = {"outcome": outcome, "counts": counts.get(outcome, {"failed": 1})}
                try:
                    adapter.check_verdict(said, code, kind)
                except adapter.NoVerdict:
                    continue
                taken.add(outcome)
            # The broker makes no verdict of a run that was void.
            assert taken - {"VOID"} == {*proof.possible(kind, exit_class)}, (kind, code)


def test_a_lint_run_cannot_fail_in_its_tests(service: Service, checker: Checker) -> None:
    failed: JsonObject = {"outcome": "TEST_FAIL", "failed": ["cart::two"], "op": "clippy"}
    failed["counts"] = {"passed": 3, "failed": 1, "ignored": 0}
    service.knows(tested(failed, outcome="TEST_FAIL", op="clippy"))
    code, out = checker.on(call(outcome="fail", operation="clippy"))
    assert (code, bad_fields(out)) == (4, {"outcome": "CONTRADICTED"})


# --- the whole answer, field by field -----------------------------------------

# Fields of a good answer that carry no evidence about a call. Whatever they say, or if they are
# not there, the call is as proven as before. Every other field has to matter.
NO_EVIDENCE = {
    # Where on the worker it ran, and what the service keeps of it that nobody here reads.
    *(("result", "slot"), ("phase",), ("artifacts",), ("telemetry",)),
    # Words for people. The outcome is a field of its own.
    *(("detail",), ("result", "reason")),
    # How the tests were run, and with what. No call claims any of it.
    *(("result", name) for name in ("runner", "threads", "toolchain", "cache", "test_timeout")),
    *(("result", name) for name in ("kind", "where", "doctest_packages")),
    ("result", "tests_jsonl_truncated"),
    # Other names for the files that the commit and the tree already name.
    *(("result", "source", name) for name in ("digest", "inputs")),
}
# These may be missing: no call claims them. If they are there, they have to fit the rest.
MAY_BE_MISSING = {
    *(("worker",), ("result", "worker"), ("attempt",), ("result", "attempt")),
    *(("result", "test_secs"), ("result", "overhead_secs")),
}
# These have to be there, and no call claims their number: only that some passed and none failed.
NUMBER_NOT_CLAIMED = {("result", "counts", "passed"), ("result", "counts", "ignored")}


def fields_of(value: JsonObject, above: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    """The place of every field, down to those that hold no other object with fields."""
    for name, inner in value.items():
        place = (*above, name)
        yield place
        if isinstance(inner, dict) and place not in NO_EVIDENCE:
            yield from fields_of(inner, place)


def another(value: JsonValue) -> JsonValue:
    """Something else of the same type, so that only its meaning can give it away."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, int | float):
        return value + 1000
    if isinstance(value, str):
        return value[:-1] + ("1" if value[-1:] != "1" else "2")
    if isinstance(value, list):
        return [*value, "other"]
    return {"other": 1} if isinstance(value, dict) else "other"


def verdict_with(answer: JsonObject) -> str:
    record = proof.read_record(json.dumps(call()).encode())

    def ask(job_id: str) -> build_history.BuildJob:
        try:
            found = build_history.BuildJob.model_validate_json(json.dumps(answer))
        except ValueError:
            msg = "unreadable"
            raise NoAnswerError(msg) from None
        # As ``History.job`` does.
        if found.v != build_history.KNOWN_ANSWER or found.job_id != job_id:
            msg = "no evidence"
            raise NoAnswerError(msg)
        return found

    return proof.check(record, proof.Evidence(REPO, ask, lambda _: TREE)).verdict


@pytest.mark.parametrize("place", fields_of(tested()), ids=".".join)
def test_every_field_of_a_good_answer_matters(place: tuple[str, ...]) -> None:
    assert verdict_with(tested()) == "PROVEN"
    removed, null, changed = (copy.deepcopy(tested()) for _ in range(3))
    *above, name = place
    inside = [removed, null, changed]
    for step in above:
        inside = [as_object(value[step]) for value in inside]
    del inside[0][name]
    inside[1][name] = None
    inside[2][name] = another(inside[2][name])
    verdicts = [verdict_with(answer) for answer in (removed, null, changed)]
    if place in NO_EVIDENCE:
        # So that the list stays as short as it can be.
        assert verdicts == ["PROVEN"] * 3
    elif place in MAY_BE_MISSING:
        assert (verdicts[:2], verdicts[2] != "PROVEN") == (["PROVEN"] * 2, True)
    else:
        assert "PROVEN" not in verdicts[: 2 if place in NUMBER_NOT_CLAIMED else 3]


def test_a_check_that_did_not_run_is_not_a_check_that_agreed() -> None:
    every = tuple(proof.Check(field=f, verdict=proof.Verdict.PROVEN) for f in sorted(proof.NEEDED))
    assert proof.judge(every) == "PROVEN"
    for n in range(len(every)):
        assert proof.judge(every[:n] + every[n + 1 :]) == "UNPROVEN"
    assert proof.judge(()) == "UNPROVEN"


# --- files that nobody has pushed ---------------------------------------------


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    place = tmp_path / "clone"
    place.mkdir()
    git("init", "-q", cwd=place)
    git("commit", "-q", "--allow-empty", "-m", "of the job", cwd=place)
    return place


def test_a_commit_of_the_build_tool_counts_if_it_has_the_same_files(
    service: Service, checker: Checker, clone: Path
) -> None:
    mine = git("rev-parse", "HEAD", cwd=clone)
    tree = git("rev-parse", "HEAD^{tree}", cwd=clone)
    named = ("--clone", str(clone))

    def built(tree: str | None) -> None:
        source: JsonObject = {"commit": OTHER_COMMIT, "tree": tree, "dirty": False}
        service.knows(tested({"source": source}, sha=OTHER_COMMIT))

    built(tree)
    assert checker.on(call(commit=mine), options=named)[0] == 0
    # Proven, and it says on whose word.
    assert "commit: PROVEN" in checker.text
    assert "only the worker says" in checker.text
    # Without the clone, or if it does not have the commit, nobody can say.
    for line, options in ((call(commit=mine), ()), (call(), named)):
        code, out = checker.on(line, options=options)
        assert (code, bad_fields(out)) == (3, {"commit": "UNPROVEN"})
        assert "same files" in checker.text
    built(None)
    assert checker.on(call(commit=mine), options=named)[0] == 3
    # Git finds the tree of a tree too, and of a tag. Neither is what the broker commits.
    git("tag", "-a", "-m", "x", "v1", cwd=clone)
    for other in (tree, git("rev-parse", "v1", cwd=clone)):
        service.knows(
            tested({"source": {"commit": other, "tree": tree, "dirty": False}}, sha=other)
        )
        code, out = checker.on(call(commit=other), options=named)
        assert (code, bad_fields(out)) == (3, {"commit": "UNPROVEN"})
        assert "no commit" in checker.text
    built(TREE)
    code, out = checker.on(call(commit=mine), options=named)
    assert (code, bad_fields(out)) == (4, {"commit": "CONTRADICTED"})
    assert checker.on(call(), options=("--clone", str(clone / "missing"))) == (2, "")


def test_a_built_commit_that_is_in_the_clone_is_compared_itself(
    service: Service, checker: Checker, clone: Path
) -> None:
    def commit(content: str) -> tuple[str, str]:
        (clone / "file").write_text(content)
        git("add", "-A", cwd=clone)
        git("commit", "-q", "--allow-empty", "-m", "next", cwd=clone)
        said = git("rev-parse", "HEAD", "HEAD^{tree}", cwd=clone).split()
        return said[0], said[1]

    (mine, tree), (same, _), (other, other_tree) = commit("a"), commit("a"), commit("b")
    assert mine != same

    def verdict(claimed: str, built: str, reported: str | None) -> tuple[int, dict[str, str]]:
        source: JsonObject = {"commit": built, "tree": reported, "dirty": False}
        service.knows(tested({"source": source}, sha=built))
        code, out = checker.on(call(commit=claimed), options=("--clone", str(clone)))
        return code, bad_fields(out)

    contradicted = (4, {"commit": "CONTRADICTED"})
    assert verdict(mine, same, tree) == (0, {})
    # Nobody has to take the worker's word for it.
    assert "only the worker says" not in checker.text
    # The worker reports the files of the claim, and the commit has others.
    assert verdict(mine, other, tree) == contradicted
    assert verdict(mine, other, other_tree) == contradicted
    assert verdict(mine, same, other_tree) == contradicted
    assert verdict(mine, mine, other_tree) == contradicted
    # That needs no word of the worker.
    assert verdict(mine, other, None) == contradicted
    # The claimed commit is not here, and the built one is.
    assert verdict(COMMIT, other, tree) == contradicted
    assert verdict(COMMIT, other, other_tree) == (3, {"commit": "UNPROVEN"})


# --- answers that do not end well ---------------------------------------------


def too_short(handler: BaseHTTPRequestHandler, body: bytes) -> None:
    handler.send_header("Content-Length", str(len(body) + 80))
    handler.end_headers()
    handler.wfile.write(body)


def of_no_length(handler: BaseHTTPRequestHandler, body: bytes) -> None:
    handler.end_headers()
    handler.wfile.write(body)


def in_chunks(handler: BaseHTTPRequestHandler, body: bytes, end: bytes = b"0\r\n\r\n") -> None:
    handler.send_header("Transfer-Encoding", "chunked")
    handler.end_headers()
    for start in range(0, len(body), 100):
        part = body[start : start + 100]
        handler.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
    handler.wfile.write(end)


def test_an_answer_in_chunks_is_read_to_its_end(
    service: Service, checker: Checker, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.knows(tested())
    service.send = in_chunks
    assert checker.on(call())[0] == 0
    service.send = partial(in_chunks, end=b"0;last\r\nX-More: 1\r\n\r\n")
    assert checker.on(call())[0] == 0
    # It says no length, so nothing else would notice that the rest is not read.
    good = json.dumps(tested()).encode()
    monkeypatch.setattr(build_history, "MOST_ANSWER_BYTES", len(good))
    service.answers[JOB] = good + b" " * 200
    assert checker.on(call())[0] == 3
    assert "too long" in checker.text


@pytest.mark.parametrize(
    "send",
    [
        too_short,
        of_no_length,
        *(partial(in_chunks, end=end) for end in (b"", b"0\r\n", b"0\r\nX: 1\r\n", b"5\r\nabc")),
    ],
    ids=["short", "no length", "no last chunk", "no last line", "trailer", "short chunk"],
)
def test_an_answer_that_is_cut_short_is_no_evidence(
    service: Service, checker: Checker, send: Callable[[BaseHTTPRequestHandler, bytes], None]
) -> None:
    service.knows(tested())
    service.send = send
    code, out = checker.on(call())
    assert (code, bad_fields(out)) == (3, {"build_job": "UNPROVEN"})


@pytest.mark.parametrize(
    ("end", "why"),
    [
        # Good but for two bytes that belong to nothing, and a size that nobody should wait for.
        (b"4\r\n    XX0\r\n\r\n", "not to the end"),
        (b"ffffffff\r\n    ", "too long"),
    ],
)
def test_a_chunk_has_the_size_that_it_says(
    service: Service, checker: Checker, end: bytes, why: str
) -> None:
    service.knows(tested())
    service.send = partial(in_chunks, end=end)
    assert checker.on(call())[0] == 3
    assert why in checker.text


def test_a_request_has_one_limit_also_if_bytes_keep_coming(
    service: Service, checker: Checker, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slowly(handler: BaseHTTPRequestHandler, body: bytes) -> None:
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        for byte in body[:100]:
            try:
                handler.wfile.write(bytes([byte]))
            except OSError:
                return
            time.sleep(0.1)

    service.knows(tested())
    service.send = slowly
    monkeypatch.setattr(build_history, "REQUEST_LIMIT_S", 0.5)
    started = time.monotonic()
    code, _ = checker.on(call())
    assert (code, time.monotonic() - started < 8) == (3, True)
    assert "in time" in checker.text


def test_what_the_whole_command_does_not_reach_is_unproven(
    service: Service, checker: Checker, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.knows(tested(), tested(job_id=OTHER_JOB))
    monkeypatch.setattr(proof, "COMMAND_LIMIT_S", 0.0)
    code, _ = checker.on(call(), call(build_job=OTHER_JOB))
    assert (code, service.asked) == (3, [])
    assert checker.text.count("not reached") == 2


def test_what_is_compared_too_late_is_unproven() -> None:
    record = proof.read_record(json.dumps(call()).encode())
    answer = build_history.BuildJob.model_validate_json(json.dumps(tested()))
    now = [0.0]

    def left() -> float:
        if now[0] > 1:
            msg = "not reached"
            raise NoAnswerError(msg)
        return 1 - now[0]

    def slow_tree(_: str) -> str:
        now[0] += 2
        return TREE

    def verdict(tree: Callable[[str], str]) -> str:
        return proof.check(record, proof.Evidence(REPO, lambda _: answer, tree, None, left)).verdict

    assert verdict(lambda _: TREE) == "PROVEN"
    assert verdict(slow_tree) == "UNPROVEN"


def test_git_gets_only_the_time_that_is_left(clone: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    limits: list[float | None] = []

    def asked(*args: str, cwd: Path, env: dict[str, str], limit_s: float) -> str:
        limits.append(limit_s)
        raise subprocess.TimeoutExpired(args, limit_s)

    monkeypatch.setattr(proof, "git", asked)
    for left in (3.0, 100.0):
        with pytest.raises(NoAnswerError, match="in time"):
            proof._tree_in(clone, partial(float, left), COMMIT)
    assert limits == [3.0, 20.0]


def test_removing_the_credential_leaves_the_document_whole(
    service: Service, checker: Checker, tmp_path: Path
) -> None:
    """It is as unlucky as it can be: also the name of the job, and an id."""
    (tmp_path / ".config/bs/token").write_text(JOB)
    service.knows(tested())
    code, out = checker.on(call(job=f"job-{JOB}"))
    said = json.loads(out)
    assert (code, said["verdict"], said["calls"][0]["claim"]["seconds"]) == (0, "PROVEN", 90.5)
    assert JOB not in out + checker.text
    assert said["calls"][0]["claim"]["build_job"] == "[removed]"


def test_a_time_is_a_whole_number_of_thousandths() -> None:
    # 1.001 * 1000 is a little less than 1001.
    counted = [build_history.thousandths(n / 1000) for n in range(20_000)]
    assert counted == [*range(20_000)]
