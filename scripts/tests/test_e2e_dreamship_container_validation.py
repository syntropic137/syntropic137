"""Unit tests for scripts/e2e_dreamship_container_validation.py (d8)."""

from __future__ import annotations

import re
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


def test_cancel_probe_fails_closed_when_job_never_queues(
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
            return self.returncode or 0

        def kill(self) -> None:
            self.returncode = -9

    fake = _FakeProc()
    monkeypatch.setattr(e2e.subprocess, "Popen", lambda *_a, **_kw: fake)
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
    assert fake.terminated is True
