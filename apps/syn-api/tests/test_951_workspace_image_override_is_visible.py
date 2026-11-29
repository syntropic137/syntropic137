"""A SYN_WORKSPACE_DOCKER_IMAGE override is visible on /health and at startup (#951).

Asserted on what CONSUMES the status: the /health payload and the startup log,
not only the pure comparison, so a value computed and dropped one hop later
fails here.
"""

from __future__ import annotations

import logging

import pytest

from syn_api.services import health_probes, lifecycle
from syn_api.services.workspace_image_status import workspace_image_status
from syn_api.types import Ok
from syn_shared.settings.workspace_images import DEFAULT_WORKSPACE_IMAGE

pytestmark = pytest.mark.unit

_ENV = "SYN_WORKSPACE_DOCKER_IMAGE"
_PINNED_REPO, _, _PINNED_DIGEST = DEFAULT_WORKSPACE_IMAGE.rpartition("@sha256:")
#: A digest no build has ever pinned.
_OTHER = "ghcr.io/someone-else/workspace@sha256:" + "e" * 64
_SECRET = "s3cr3t-registry-password"


async def _workspace_image(monkeypatch: pytest.MonkeyPatch, image: str | None) -> object:
    if image is None:
        monkeypatch.delenv(_ENV, raising=False)
    else:
        monkeypatch.setenv(_ENV, image)
    result = await lifecycle.health_check()
    assert isinstance(result, Ok)
    return result.value.model_dump(mode="json").get("workspace_image")


async def _startup_warnings(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, image: str | None
) -> list[str]:
    if image is None:
        monkeypatch.delenv(_ENV, raising=False)
    else:
        monkeypatch.setenv(_ENV, image)
    with caplog.at_level(logging.WARNING):
        await lifecycle.startup(skip_validation=True)
    return [r.getMessage() for r in caplog.records if _ENV in r.getMessage()]


async def test_the_default_is_not_an_override(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert await _workspace_image(monkeypatch, None) == {
        "configured": DEFAULT_WORKSPACE_IMAGE,
        "pinned": DEFAULT_WORKSPACE_IMAGE,
        "overridden": False,
    }
    assert await _startup_warnings(monkeypatch, caplog, None) == []


async def test_a_different_digest_is_an_override_and_warns_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert await _workspace_image(monkeypatch, _OTHER) == {
        "configured": _OTHER,
        "pinned": DEFAULT_WORKSPACE_IMAGE,
        "overridden": True,
    }
    (warning,) = await _startup_warnings(monkeypatch, caplog, _OTHER)
    assert _OTHER in warning
    assert DEFAULT_WORKSPACE_IMAGE in warning


async def test_the_same_digest_under_a_tag_is_not_an_override(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    tagged = f"{_PINNED_REPO}:v9.9.9@sha256:{_PINNED_DIGEST}"
    block = await _workspace_image(monkeypatch, tagged)
    assert block == {"configured": tagged, "pinned": DEFAULT_WORKSPACE_IMAGE, "overridden": False}
    assert await _startup_warnings(monkeypatch, caplog, tagged) == []


def test_a_tag_without_a_digest_is_compared_exactly() -> None:
    assert workspace_image_status("ghcr.io/x/y:v1", "ghcr.io/x/y:v1").overridden is False
    assert workspace_image_status("ghcr.io/x/y:v2", "ghcr.io/x/y:v1").overridden is True
    assert workspace_image_status("ghcr.io/x/y:v1", DEFAULT_WORKSPACE_IMAGE).overridden is True


@pytest.mark.parametrize("scheme", ["", "https://"])
async def test_a_registry_credential_is_redacted_on_health(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, scheme: str
) -> None:
    host_and_path = _OTHER
    image = f"{scheme}robot:{_SECRET}@{host_and_path}"

    block = await _workspace_image(monkeypatch, image)
    assert block == {
        "configured": f"{scheme}***@{host_and_path}",
        "pinned": DEFAULT_WORKSPACE_IMAGE,
        "overridden": True,
    }
    (warning,) = await _startup_warnings(monkeypatch, caplog, image)
    assert _SECRET not in warning
    assert "robot" not in warning


async def test_the_probe_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from syn_api.services import workspace_image_status as module

    def _boom() -> None:
        raise RuntimeError(_SECRET)

    monkeypatch.setattr(module, "current_workspace_image_status", _boom)
    assert health_probes.describe_workspace_image() is None
    result = await lifecycle.health_check()
    assert isinstance(result, Ok)
    assert "workspace_image" not in result.value.model_dump(mode="json", exclude_none=True)


async def test_a_blank_override_omits_the_block_instead_of_failing_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blank value fails WorkspaceSettings validation (#954); /health stays up."""
    assert await _workspace_image(monkeypatch, "   ") is None


async def test_an_unreadable_image_setting_does_not_fail_startup(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The blank value again, at startup: one warning, no credential, no raise."""
    monkeypatch.setenv(_ENV, "   ")
    with caplog.at_level(logging.WARNING):
        result = await lifecycle.startup(skip_validation=True)
    assert isinstance(result, Ok)
    assert any("workspace image" in r.getMessage() for r in caplog.records)
