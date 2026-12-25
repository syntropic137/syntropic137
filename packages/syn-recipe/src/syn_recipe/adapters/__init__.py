"""One adapter per harness."""

from __future__ import annotations

from typing import TYPE_CHECKING

from syn_recipe.adapters.antigravity import AntigravityAdapter
from syn_recipe.adapters.claude_code import ClaudeAdapter, CodexAdapter
from syn_recipe.adapters.pi import PiAdapter
from syn_recipe.capabilities import Harness

if TYPE_CHECKING:
    from collections.abc import Mapping

    from syn_recipe.adapters.base import HarnessAdapter

ADAPTERS: Mapping[Harness, HarnessAdapter] = {
    Harness.CLAUDE: ClaudeAdapter(),
    Harness.CODEX: CodexAdapter(),
    Harness.ANTIGRAVITY: AntigravityAdapter(),
    Harness.PI: PiAdapter(),
}
