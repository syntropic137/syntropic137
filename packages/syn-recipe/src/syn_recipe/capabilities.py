"""What each harness can be relied on to do, and when a launch must be refused.

The tiers are ADR-069 D2's. A tier is a promise the platform makes, so it is
``ENFORCED`` only where a live run of that harness showed it. Vendor documentation
alone earns ``ADVISORY``: it may be right, and nobody here has seen it hold.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

    from syn_recipe.manifest import Capability, HookManifest


class Harness(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"
    PI = "pi"


class Tier(StrEnum):
    ENFORCED = "enforced"
    ADVISORY = "advisory"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class Support:
    tier: Tier
    how: str
    # The harness version a live run showed this on. Required for ENFORCED, None otherwise.
    # It is also the floor: nothing here is known about an older version.
    probed_on: str | None = None

    def __post_init__(self) -> None:
        if (self.tier is Tier.ENFORCED) != (self.probed_on is not None):
            msg = f"enforced needs a probed version, and only enforced has one: {self.how}"
            raise ValueError(msg)


@dataclass(frozen=True)
class Refusal:
    capability: Capability
    why: str


def _version(text: str) -> tuple[int, ...]:
    """Release versions only. A pre-release or unreadable version sorts below everything."""
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)*", text):
        return ()
    return tuple(int(part) for part in text.split("."))


def refusals(
    manifest: HookManifest,
    support: Mapping[Capability, Support],
    installed_version: str,
) -> tuple[Refusal, ...]:
    """Why this harness may not run this recipe. Empty means it may launch."""
    found: list[Refusal] = []
    for capability in manifest.required_capabilities:
        entry = support.get(capability)
        if entry is None or entry.tier is Tier.UNSUPPORTED:
            found.append(Refusal(capability, entry.how if entry else "not declared"))
        elif entry.tier is Tier.ADVISORY:
            found.append(Refusal(capability, f"documented but not proven here: {entry.how}"))
        elif _version(installed_version) < _version(entry.probed_on or ""):
            found.append(
                Refusal(capability, f"proven on {entry.probed_on}, found {installed_version}")
            )
    return tuple(found)
