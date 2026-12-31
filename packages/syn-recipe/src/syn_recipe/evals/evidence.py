"""By which rules it was checked who answered, and on which login.

They are part of what an arm and a judge are: what was checked under other rules is another record,
and may not be shown as if today's rules had been kept.
"""

from __future__ import annotations

# Add one whenever a rule about the login, the model or its tokens changes. What has no number is
# from before there was one. 1: the login is asked before and after each session, a model needs a
# positive count of tokens that is its own, and each session file of Codex is checked by itself.
RULES = 1


def older(rules: int) -> str:
    """What to say about a record that today's rules never saw, or empty."""
    if rules == RULES:
        return ""
    return (
        f"checked under older rules (version {rules}, and today's is {RULES}). Nothing that this "
        "page or the README says about logins and models was checked for it"
    )
