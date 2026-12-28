"""Building the ``agy`` argv and stdin for a phase (Antigravity CLI).

Not called by ``_build_agent_command`` yet: ``AgentProvider`` has no antigravity
member until the workspace image carries ``agy`` and its login.

The prompt travels on stdin like every other harness's (#2355), but ``agy``
reads a JSON message there, not plain text, so the prompt is encoded first.
"""

from __future__ import annotations

import json


def build_antigravity_command(model: str) -> list[str]:
    """The ``agy`` argv. It never holds the prompt.

    ``model`` is an exact slug that includes the effort (``gemini-4-neon-high``).
    ``agy`` refuses a slug it does not know, so there is no silent default.
    ``--no-server`` runs the agent in this process: no daemon outlives the phase.
    """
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
