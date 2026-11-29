"""A SYN_WORKSPACE_DOCKER_IMAGE override is visible on /health and at startup (#951).

Asserted on the serialized /health body and the startup log, not only the pure
comparison, so a value computed and dropped one hop later fails here.
"""

from __future__ import annotations

import json
import logging

import pytest

from syn_api.services import lifecycle
from syn_api.services import workspace_image_status as module
from syn_api.types import Ok
from syn_shared.settings.workspace_images import DEFAULT_WORKSPACE_IMAGE as PIN

pytestmark = pytest.mark.unit

_ENV = "SYN_WORKSPACE_DOCKER_IMAGE"
_REPO, _, _DIGEST = PIN.rpartition("@sha256:")
#: The normal hot-swap: the pinned repository, a digest no build has pinned.
_OTHER = f"{_REPO}@sha256:" + "e" * 64


async def _observe(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, image: str | None
) -> tuple[object, list[str]]:
    """The /health ``workspace_image`` as sent on the wire, and the startup WARNINGs."""
    if image is None:
        monkeypatch.delenv(_ENV, raising=False)
    else:
        monkeypatch.setenv(_ENV, image)
    result = await lifecycle.health_check()
    assert isinstance(result, Ok)
    with caplog.at_level(logging.WARNING):
        assert isinstance(await lifecycle.startup(skip_validation=True), Ok)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    return json.loads(result.value.model_dump_json())["workspace_image"], warnings


def _about_image(warnings: list[str]) -> list[str]:
    return [w for w in warnings if _ENV in w]


@pytest.mark.parametrize("image", [None, PIN, f"{_REPO}:v9.9.9@sha256:{_DIGEST}"])
async def test_the_pinned_digest_is_not_an_override(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, image: str | None
) -> None:
    block, warnings = await _observe(monkeypatch, caplog, image)
    assert block == {"configured": image or PIN, "pinned": PIN, "overridden": False}
    assert _about_image(warnings) == []


async def test_a_different_digest_in_the_same_repository_is_an_override_and_warns_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    block, warnings = await _observe(monkeypatch, caplog, _OTHER)
    assert block == {"configured": _OTHER, "pinned": PIN, "overridden": True}
    (warning,) = _about_image(warnings)
    assert _OTHER in warning and PIN in warning


def test_identity_is_the_digest_or_else_the_exact_reference() -> None:
    assert not module.workspace_image_status(f"other:5000/a/b@sha256:{_DIGEST}", PIN).overridden
    assert not module.workspace_image_status("ghcr.io/x/y:v1", "ghcr.io/x/y:v1").overridden
    assert module.workspace_image_status("ghcr.io/x/y:v2", "ghcr.io/x/y:v1").overridden
    assert module.workspace_image_status("ghcr.io/x/y:v1", PIN).overridden


@pytest.mark.parametrize(
    "prefix", ["robot:pw@", "https://robot:pw@", "  https://robot:pw@", "robot:p/w@x@"]
)
async def test_a_registry_credential_is_redacted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, prefix: str
) -> None:
    block, warnings = await _observe(monkeypatch, caplog, prefix + _OTHER)
    assert isinstance(block, dict) and block["overridden"] is True
    assert block["configured"].endswith(f"***@{_OTHER}")
    for published in (json.dumps(block), *warnings):
        assert "robot" not in published and "pw" not in published and "p/w" not in published


@pytest.mark.parametrize("cause", ["blank setting", "read raises"])
async def test_an_unreadable_image_is_null_on_health_and_never_raises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, cause: str
) -> None:
    if cause == "read raises":

        def _boom() -> None:
            raise RuntimeError("robot:pw")

        monkeypatch.setattr(module, "current_workspace_image_status", _boom)
    block, warnings = await _observe(monkeypatch, caplog, "   ")
    assert block is None
    assert any("workspace image" in w for w in warnings)
    assert not any("robot" in w for w in warnings)
