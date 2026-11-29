"""Whether the workspace image is the pinned one, as /health and startup report it (#951).

``SYN_WORKSPACE_DOCKER_IMAGE`` replaces the pinned ``DEFAULT_WORKSPACE_IMAGE``.
That is the deliberate hot-swap path, so it is never refused; this module only
makes it visible. Every reference it hands out has any registry credential
removed, because /health is served without auth.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_DIGEST_MARKER = "@sha256:"

#: ``[scheme://]userinfo@`` ahead of a registry host: everything up to the last
#: ``@`` before the first ``/``, so a password may itself contain ``@``. The
#: ``/`` is what tells a credential from the ``@sha256:`` digest at the end.
_USERINFO = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)?[^/]*@(?=[^/@]+/)")


@dataclass(frozen=True)
class WorkspaceImageStatus:
    """The configured and pinned image references, credentials redacted."""

    configured: str
    pinned: str
    overridden: bool


def redact_image_reference(reference: str) -> str:
    """Replace any ``user:pass@`` before the registry host with ``***@``."""
    return _USERINFO.sub(lambda m: f"{m['scheme'] or ''}***@", reference)


def workspace_image_status(configured: str, pinned: str) -> WorkspaceImageStatus:
    """Compare the configured workspace image with the pinned one.

    THE RULE: when both references carry a ``@sha256:`` digest, they are the
    same image exactly when the digests match, whatever tag, registry spelling
    or credential surrounds them, since the digest is what Docker pulls. When
    either has no digest, the full references must match exactly.
    """
    if _DIGEST_MARKER in configured and _DIGEST_MARKER in pinned:
        same = configured.rpartition(_DIGEST_MARKER)[2] == pinned.rpartition(_DIGEST_MARKER)[2]
    else:
        same = configured == pinned
    return WorkspaceImageStatus(
        configured=redact_image_reference(configured),
        pinned=redact_image_reference(pinned),
        overridden=not same,
    )


def current_workspace_image_status() -> WorkspaceImageStatus:
    """The status of this process's ``WorkspaceSettings`` against the pin.

    Raises whatever ``WorkspaceSettings`` raises; callers that must not fail
    catch it.
    """
    from syn_shared.settings.workspace import WorkspaceSettings
    from syn_shared.settings.workspace_images import DEFAULT_WORKSPACE_IMAGE

    return workspace_image_status(WorkspaceSettings().docker_image, DEFAULT_WORKSPACE_IMAGE)


def warn_if_workspace_image_overridden() -> None:
    """Log one WARNING at startup when the workspace image is not the pinned one.

    Never raises: a diagnostic must not become a startup prerequisite. No
    exception object is logged, since a settings error can echo its input and
    the input may carry a registry credential.
    """
    try:
        status = current_workspace_image_status()
    except Exception:
        logger.warning("Could not compare the workspace image with the pinned one at startup.")
        return
    if status.overridden:
        logger.warning(
            "SYN_WORKSPACE_DOCKER_IMAGE overrides the pinned workspace image: "
            "workspaces run %s, not the pinned %s.",
            status.configured,
            status.pinned,
        )
