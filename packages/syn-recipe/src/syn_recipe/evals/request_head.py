"""Which headers a request of a trial may have, and whose login it may use.

The agent holds the login of an account that is only for evals. The proxy passes that one on
unchanged and refuses any other, so an agent cannot send its work to an account of its own.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import TYPE_CHECKING

from syn_recipe.evals.model_calls import RefusedError

if TYPE_CHECKING:
    from email.message import Message

    from syn_recipe.evals.model_calls import Provider

_LOGIN = "Authorization"
_OTHER_LOGINS = ("Cookie", "X-Api-Key", "X-Goog-Api-Key", "Proxy-Authorization")
_BETA = "anthropic-beta"


def digest(login: str) -> bytes:
    return hashlib.sha256(login.encode("utf-8", "replace")).digest()


def checked_head(head: Message, provider: Provider, login: bytes) -> dict[str, str]:
    """The headers for the provider. ``login`` is the digest of the one that is expected."""
    given = _once(head, _LOGIN) or ""
    if not hmac.compare_digest(digest(given), login) or any(n in head for n in _OTHER_LOGINS):
        raise RefusedError("this is not the login of this trial")
    if head.get_all("Content-Encoding", ["identity"]) != ["identity"]:
        raise RefusedError("turn compression of requests off: it cannot be checked")
    # A header that is not known is left out, and a beta that is not known is refused.
    found = {name: value for name in provider.headers if (value := _once(head, name)) is not None}
    betas = {beta.strip() for beta in found.get(_BETA, "").split(",")} - {""}
    if unknown := sorted(betas - provider.betas):
        raise RefusedError("a beta is not allowed", unknown[0])
    return {**found, _LOGIN: given, "Accept-Encoding": "identity"}


def _once(head: Message, name: str) -> str | None:
    values = head.get_all(name)
    if values is None:
        return None
    if len(values) != 1 or not re.fullmatch(r"[\x20-\x7e]*", values[0]):
        raise RefusedError("a header is there twice, or is not plain text")
    return values[0]
