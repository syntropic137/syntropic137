"""Building the ``agy`` argv and stdin for a phase (Antigravity CLI).

Called by ``_build_agent_command``. No execution gets that far yet: see
``NOT_OFFERED_YET`` in the orchestration context.

The prompt travels on stdin like every other harness's (#2355), but ``agy``
reads a JSON message there, not plain text, so the prompt is encoded first.
"""

from __future__ import annotations

import json

from syn_domain.contexts.orchestration import require_offered_provider
from syn_shared.agents import AgentProvider


def build_antigravity_command(model: str, *, phase_id: str) -> list[str]:
    """The ``agy`` argv. It never holds the prompt.

    The only code that makes one, so behind the gate there is none to launch.

    ``model`` is an exact slug that includes the effort (``gemini-4-neon-high``).
    ``agy`` refuses a slug it does not know, so there is no silent default.
    ``--no-server`` runs the agent in this process: no daemon outlives the phase.
    """
    require_offered_provider(AgentProvider.ANTIGRAVITY, phase_id=phase_id)
    return [
        "agy",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--model",
        model,
        "--dangerously-skip-permissions",
        "--no-server",
    ]


def antigravity_stdin(prompt: str) -> str:
    """The one stdin line that gives ``agy`` its task."""
    return json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
