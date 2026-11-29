"""Whether the workspace image is the pinned one, as /health and startup report it (#951).

The ``SYN_WORKSPACE_DOCKER_IMAGE`` override is never refused, only made visible.
/health is served without auth, so every reference handed out is redacted.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_DIGEST_MARKER = "@sha256:"

#: ``[scheme://]userinfo@``: everything up to the LAST ``@`` that is not the
#: ``@sha256:`` digest separator. An image reference has no other ``@``, so a
#: password may contain ``@`` or ``/``; leading whitespace is dropped too.
_USERINFO = re.compile(
    r"^\s*(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)?.*@(?!sha256:[0-9A-Fa-f]*\s*$)", re.DOTALL
)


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
    """This process's ``WorkspaceSettings`` against the pin. Raises what they raise."""
    from syn_shared.settings.workspace import WorkspaceSettings
    from syn_shared.settings.workspace_images import DEFAULT_WORKSPACE_IMAGE

    return workspace_image_status(WorkspaceSettings().docker_image, DEFAULT_WORKSPACE_IMAGE)


def warn_if_workspace_image_overridden() -> None:
    """Log one WARNING at startup when the image is not the pinned one. Never raises.

    No exception is logged: a settings error can echo a credential-bearing input.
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
