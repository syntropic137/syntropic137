"""Only a daemon that answers "no such volume" makes a capture spool unrecoverable."""

import pytest
from agentic_isolation.providers.base import ExecuteResult

from syn_adapters.session_inventory import docker_recovery
from syn_adapters.session_inventory.docker_recovery import DockerSpoolRecovery
from syn_adapters.session_inventory.recovery_worker import CaptureVolumeMissingError
from syn_domain.contexts.agent_sessions import CaptureSpool, CaptureSpoolLease, RunIdentity

pytestmark = pytest.mark.unit

LEASE = CaptureSpoolLease(
    spool=CaptureSpool(
        run=RunIdentity(source_instance_id="source", execution_id="run"),
        session_id="session",
        phase_id="phase",
    ),
    token=1,
    after=0,
)


def _result(code: int, stdout: str = "", stderr: str = "") -> ExecuteResult:
    return ExecuteResult(exit_code=code, stdout=stdout, stderr=stderr, duration_ms=0)


async def _open(monkeypatch: pytest.MonkeyPatch, ls: ExecuteResult) -> None:
    calls: list[list[str]] = []

    async def docker(args: list[str], **_: object) -> ExecuteResult:
        calls.append(args)
        if args[:2] == ["volume", "inspect"]:
            return _result(1, stderr="Cannot connect to the Docker daemon")
        if args[:2] == ["volume", "ls"]:
            return ls
        raise AssertionError(f"unexpected docker call {args}")

    async def fence() -> None:
        return None

    monkeypatch.setattr(docker_recovery, "_docker", docker)
    async with DockerSpoolRecovery("image").open(LEASE, fence=fence):
        raise AssertionError("a missing volume must never be reopened")


async def test_daemon_answering_with_no_such_volume_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(CaptureVolumeMissingError):
        await _open(monkeypatch, _result(0, stdout="\n"))


@pytest.mark.parametrize(
    "ls",
    [
        _result(1, stderr="Cannot connect to the Docker daemon"),
        _result(0, stdout="syn-capture-abc\n"),
    ],
    ids=["daemon-unreachable", "volume-listed"],
)
async def test_any_other_inspect_failure_stays_retryable(
    monkeypatch: pytest.MonkeyPatch, ls: ExecuteResult
) -> None:
    with pytest.raises(FileNotFoundError) as raised:
        await _open(monkeypatch, ls)
    assert not isinstance(raised.value, CaptureVolumeMissingError)
