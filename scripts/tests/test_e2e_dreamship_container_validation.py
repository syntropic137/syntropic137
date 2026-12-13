"""Unit tests for scripts/e2e_dreamship_container_validation.py (d8)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from scripts import e2e_dreamship_container_validation as e2e

pytestmark = pytest.mark.unit


def test_normalize_coordinator_accepts_host_port_and_http_urls() -> None:
    assert e2e.normalize_coordinator("bs-coord.example:7878") == "http://bs-coord.example:7878"
    assert e2e.normalize_coordinator("https://bs-coord.example:8443") == (
        "https://bs-coord.example:8443"
    )
    assert e2e.normalize_coordinator("http://127.0.0.1:7878/") == "http://127.0.0.1:7878"


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "",
        "   ",
        "ftp://bs-coord.example:7878",
        "http://user:pass@bs-coord.example:7878",
        "http://bs-coord.example:7878/v1",
        "bs coord:7878",
    ],
)
def test_normalize_coordinator_rejects_invalid_values(bad: str | None) -> None:
    with pytest.raises(ValueError):
        e2e.normalize_coordinator(bad)


def test_validate_sha40_enforces_lowercase_40_hex() -> None:
    sha = "a1b2c3d4" * 5
    assert e2e.validate_sha40(sha) == sha
    for bad in ("HEAD", "a" * 39, "A" * 40, "z" * 40):
        with pytest.raises(ValueError):
            e2e.validate_sha40(bad)


def test_e2e_script_contains_no_hardcoded_private_ips_or_tailnet_hosts() -> None:
    text = Path(e2e.__file__).read_text()
    assert not re.search(r"\b100\.\d+\.\d+\.\d+\b", text)
    assert not re.search(r"\.ts\.net\b", text)


def test_evaluate_cancel_probe_requires_job_id_and_verified_remote_cancel() -> None:
    good = e2e.CancelProbe(
        job_id="0" * 32,
        step_status="cancelled",
        survivors=0,
        remote_cancel="cancelled",
        bs_processes_left=0,
        remote_state="cancelled:by caller",
    )
    assert e2e.evaluate_cancel_probe(good) is True

    # Missing job_id, remote_still_running (G1), coordinator error, or active state must fail.
    for overrides in (
        {"job_id": None},
        {"remote_cancel": "remote_still_running"},
        {"remote_cancel": "not_found"},
        {"remote_state": "running:still active"},
        {"remote_state": "error:timed out"},
        {"remote_state": None},
        {"survivors": 1},
        {"bs_processes_left": 1},
    ):
        probe = e2e.CancelProbe(**{**good.__dict__, **overrides})
        assert e2e.evaluate_cancel_probe(probe) is False, overrides


def test_cancel_probe_signals_container_pid_before_client_terminate_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeProc:
        def __init__(self) -> None:
            self.terminated = False
            self.returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = -15

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return self.returncode or 0

        def kill(self) -> None:
            self.returncode = -9

    fake = _FakeProc()
    sent_cmds: list[list[str]] = []

    def _fake_popen(*_a: object, **_kw: object) -> _FakeProc:
        (tmp_path / ".cancel-probe.pid").write_text("4242\n")
        return fake

    def _fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        sent_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(e2e.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(e2e.subprocess, "run", _fake_run)
    cancel_calls: list[tuple[str, str, str | None]] = []

    class _FakeResp:
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    def _fake_urlopen(req: object, timeout: float = 15) -> _FakeResp:
        del timeout
        method = req.get_method()  # type: ignore[attr-defined]
        url = req.full_url  # type: ignore[attr-defined]
        run_hdr = req.headers.get("X-syn-run")  # type: ignore[attr-defined]
        cancel_calls.append((method, url, run_hdr))
        return _FakeResp()

    monkeypatch.setattr(e2e.urllib.request, "urlopen", _fake_urlopen)
    log_dir = tmp_path / "artifacts" / "cancel-probe"
    log_dir.mkdir(parents=True)
    jid = "a" * 32
    (log_dir / "bs.log").write_text(f"bs remote: job {jid} submitted\n")
    token = tmp_path / "token"
    token.write_text("tok")
    probe = e2e.cancel_probe(
        "c-test",
        tmp_path,
        "a" * 40,
        "http://bs-coord.example:7878",
        token,
        wait_queued_s=0.05,
    )
    assert probe.passed is False
    assert ["docker", "exec", "c-test", "kill", "-TERM", "4242"] in sent_cmds
    assert fake.terminated is True
    assert ("DELETE", f"http://bs-coord.example:7878/v1/jobs/{jid}", None) in cancel_calls
    assert ("DELETE", "http://bs-coord.example:7878/v1/jobs", "syn:c-test") in cancel_calls


def test_remove_container_fails_closed_on_daemon_error_and_persisting_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Persisting container -> False.
    def _still_there(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        stdout = "c-stuck\n" if cmd[:2] == ["docker", "ps"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    monkeypatch.setattr(e2e.subprocess, "run", _still_there)
    assert e2e.remove_container("c-stuck") is False

    # Docker daemon error on ps -> False (fail closed, never treated as absent).
    def _daemon_err(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        rc = 1 if cmd[:2] == ["docker", "ps"] else 0
        return subprocess.CompletedProcess(cmd, rc, "", "Cannot connect to Docker daemon")

    monkeypatch.setattr(e2e.subprocess, "run", _daemon_err)
    assert e2e.remove_container("c-err") is False

    # Daemon responds 0 and container not listed -> True.
    def _removed(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(e2e.subprocess, "run", _removed)
    assert e2e.remove_container("c-gone") is True


def test_effective_step_timeout_caps_by_remaining_phase_deadline() -> None:
    assert e2e.effective_step_timeout(1500, phase_deadline=1000.0, now=600.0) == 400.0
    assert e2e.effective_step_timeout(300, phase_deadline=1000.0, now=600.0) == 300.0
    assert e2e.effective_step_timeout(300, phase_deadline=1000.0, now=1005.0) == 0.0
