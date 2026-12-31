"""The check of a job's builds: invented records against a fake service that answers over HTTP."""

from __future__ import annotations

import json
import os
import sys
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from syn_recipe.evals.broker import Builder, Submission
from syn_recipe.jobs import build_history, proof
from syn_recipe.jobs.broker import Desk
from syn_recipe.jobs.build_history import History, NoAnswerError, SettingsError
from syn_recipe.loader import load_tool
from syn_recipe.manifest import ExitClass, Retry
from syn_recipe.runtime.hook_dispatch import as_object
from syn_recipe.tools import ToolResult

if TYPE_CHECKING:
    from collections.abc import Iterator

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

pytestmark = pytest.mark.unit

TOOL = Path(__file__).parents[1] / "examples/verified-builder/tools/build-service"
REPO = "example/shop"
COMMIT, OTHER_COMMIT = "c" * 40, "d" * 40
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


def tested(result: JsonObject | None = None, **changes: JsonValue) -> JsonObject:
    """What the service says about a job that ran tests."""
    said: JsonObject = {
        "outcome": "PASS",
        "packages": ["cart"],
        "cargo_args": [],
        "libtest_args": [],
        "source": {"commit": COMMIT, "tree": "e" * 40, "dirty": False},
        "counts": {"passed": 4, "failed": 0, "ignored": 1},
        "finished_unix": ENDED - 3,
        "wall_secs": 4.25,
        "worker": "worker-1",
    }
    job: JsonObject = {
        "v": 1,
        "job_id": JOB,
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
    source: JsonObject = {"commit": COMMIT, "tree": "e" * 40}
    result: JsonObject = {"op": "clippy", "outcome": "PASS", "build_secs": 2.5, "source": source}
    return tested(op="clippy") | {"result": result} | changes


@dataclass
class Service:
    """Answers with what a test puts here. An unknown job is a 404, as at the real one."""

    port: int = 0
    answers: dict[str, bytes] = field(default_factory=dict)
    status: int = 200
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
    assert (code, said["schema"], said["verdict"]) == (0, "syn137.build-proof/v1", "PROVEN")
    assert [check["field"] for check in said["calls"][0]["checks"]] == [
        *("build_job", "repo", "commit", "operation", "package", "arguments", "outcome", "time")
    ]
    assert checker.text.startswith("PROVEN")
    assert service.asked == [
        (f"/v1/jobs/{JOB}", f"Bearer {TOKEN}", f"127.0.0.1:{service.port}"),
    ]


def test_a_failure_that_the_service_saw_is_proven_too(service: Service, checker: Checker) -> None:
    failed: JsonObject = {"outcome": "TEST_FAIL", "counts": {"passed": 3, "failed": 1}}
    service.knows(tested(failed, outcome="TEST_FAIL"))
    assert checker.on(call(outcome="fail", operation="test-report"))[0] == 0


@pytest.mark.parametrize(
    ("answer", "field"),
    [
        (tested(repo="example/other"), "repo"),
        (tested(sha=OTHER_COMMIT), "commit"),
        (tested({"source": {"commit": OTHER_COMMIT}}), "commit"),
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
        (tested({"wall_secs": -1.0}), "time"),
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
        (tested({"source": {}}), "commit"),
        (tested(op=None), "operation"),
        (tested({"packages": None}), "package"),
        (tested({"libtest_args": None}), "arguments"),
        (tested(outcome=None), "outcome"),
        (tested(state="resting"), "outcome"),
        (tested({"outcome": "TEST_FAIL"}), "outcome"),
        (tested({"counts": None}), "outcome"),
        (tested({"counts": {"passed": 0, "failed": 0}}), "outcome"),
        (tested({"counts": {"passed": 4, "failed": 1}}), "outcome"),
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


def test_a_lint_run_is_unproven_because_the_service_names_no_package_or_time(
    service: Service, checker: Checker
) -> None:
    service.knows(linted())
    code, out = checker.on(call(operation="clippy"))
    assert code == 3
    assert bad_fields(out) == dict.fromkeys(("package", "arguments", "time"), "UNPROVEN")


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
        b'{"job_id": "' + JOB.encode() + b'", "job_id": "' + JOB.encode() + b'"}',
        json.dumps(tested(repo=7)).encode(),
        json.dumps(tested({"finished_unix": "yesterday"})).encode(),
        json.dumps(tested()).replace(str(ENDED - 3), "1e999").encode(),
        json.dumps(tested(job_id=OTHER_JOB)).encode(),
        json.dumps(tested()).encode() + b" " * build_history.MOST_ANSWER_BYTES,
    ],
    ids=["empty", "html", "list", "twice", "type", "text", "infinite", "other", "long"],
)
def test_an_answer_that_is_no_evidence_is_unproven(
    service: Service, checker: Checker, body: bytes
) -> None:
    service.answers[JOB] = body
    code, out = checker.on(call())
    assert (code, bad_fields(out)) == (3, {"build_job": "UNPROVEN"})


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
    search = call(contract="example.search@1.0.0", commit=None, build_job=None, operation="find")
    assert checker.on(call(), search)[0] == 3
    named = ("--tool", "example.build-service")
    code, out = checker.on(call(), search, options=named)
    assert (code, json.loads(out)["lines_without_a_claim"]) == (0, 1)
    # A build cannot be hidden under another name.
    hidden = call(contract="example.search@1.0.0", build_job=OTHER_JOB)
    assert checker.on(call(), hidden, options=named)[0] == 3


def test_calls_of_two_jobs_are_not_one_job(service: Service, checker: Checker) -> None:
    service.knows(tested(), tested(job_id=OTHER_JOB))
    code, out = checker.on(call(), call(job="job-b", build_job=OTHER_JOB))
    assert (code, bad_fields(out)) == (3, {"job": "UNPROVEN"})


@pytest.mark.parametrize(
    ("line", "fields"),
    [
        (call(commit=None), {"commit"}),
        (call(commit="HEAD"), {"commit"}),
        (call(build_job=None), {"build_job"}),
        (call(build_job="../health"), {"build_job"}),
        (call(at="2026-01-02T03:04:05"), {"at"}),
        (call(seconds=None), {"seconds"}),
        (call(seconds=-1), {"seconds"}),
        (call(seconds=10**9), {"seconds"}),
        (call(operation="depinfo"), {"operation"}),
        (call(inputs={}), {"inputs"}),
        (call(inputs={"package": "cart", "features": "none"}), {"inputs"}),
        (call(inputs={"package": "-p\nPROVEN"}), {"inputs"}),
        (call(outcome="PASS"), {"line"}),
        (call(outcome=["pass"]), {"line"}),
        (call(schema="syn137.tool-call/v2"), {"line"}),
        (call(detail="\ud800"), {"line"}),
        (call(detail="x" * proof.MOST_LINE_BYTES), {"line"}),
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
    lines = [call(build_job=f"{n:032x}") for n in range(proof.MOST_CLAIMS + 1)]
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


def test_settings_come_from_the_variables_and_then_from_the_files(tmp_path: Path) -> None:
    config = tmp_path / ".config/bs"
    config.mkdir(parents=True)
    (config / "coordinator").write_text("builds.example:7000\n")
    (config / "token").write_text("from-the-file\n")
    (config / "token").chmod(0o600)
    found = History.from_env({}, tmp_path)
    assert (found.host, found.port, found.credential) == ("builds.example", 7000, "from-the-file")
    named = tmp_path / "named"
    named.write_text("from-the-variable")
    named.chmod(0o600)
    env = {"BS_COORDINATOR": "https://other.example", "BS_TOKEN_FILE": str(named)}
    found = History.from_env(env, tmp_path)
    assert (found.host, found.port, found.is_tls) == ("other.example", 443, True)
    assert found.credential == "from-the-variable"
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
    data: JsonObject = {"commit": COMMIT, "job_id": JOB}
    result = ToolResult(
        *("example.build-service@1.0.0", "test", ExitClass.PASS, Retry.NEVER, 0, "", data)
    )
    asked: JsonObject = {"tool": "build-service", "operation": "test"}
    desk._write(asked | {"inputs": {"package": "cart"}}, result, 90.0)
    # It ran long ago, and that is all that is wrong.
    code, out = checker.run(record)
    assert (code, bad_fields(out)) == (4, {"time": "CONTRADICTED"})


def test_every_operation_of_the_build_tool_is_known() -> None:
    contract = as_object(yaml.safe_load((TOOL / "tool.yaml").read_text())["contract"])
    operations = contract["operations"]
    assert isinstance(operations, list)
    names = {str(as_object(operation)["name"]): operation for operation in operations}
    assert set(names) == set(proof._KINDS)
    for name, operation in names.items():
        argv = as_object(operation)["argv"]
        assert isinstance(argv, list)
        assert argv[0] == proof._KINDS[name]
