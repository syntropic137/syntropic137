"""A phase field the API accepts must reach the domain, or be refused.

`_build_phase_defs` converts an untyped mapping into a `PhaseDefinition`. Because the dict is never validated against a model, a field
it forgets to map is accepted and discarded, and the caller gets 201. Nothing
in the response says the stored workflow differs from the one requested.

Four fields were being dropped when this was written (#1011):

- `provider`, so every codex phase installed through the API silently became a
  claude phase -- including the cross-model review phase, which is the one that
  catches the most defects;
- `allow_delegation`, so cross-harness delegation was silently off;
- `claude_plugins` (#726) and `skills` (#772), so per-phase skill injection
  installed through the API silently injected nothing.

I found `provider` by noticing a workflow run cost 7x less than its
predecessor. The other three were not noticeable at all, which is the argument
for a structural test rather than three more field-specific ones: the failure
mode is silence, so what has to be tested is the MAPPING ITSELF, not each
field's presence one bug at a time.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from syn_api.routes.workflows.commands import _build_phase_defs
from syn_domain.contexts.orchestration import (
    CommandStep,
    InconsistentPhaseKindError,
    PhaseDefinition,
    PhaseExecutionType,
    PhaseKind,
)
from syn_shared.platform_access import PlatformScope

if TYPE_CHECKING:
    from collections.abc import Mapping

pytestmark = pytest.mark.unit

#: Fields the create path deliberately does not accept from a caller. Each one
#: needs a reason, because "not mapped" is exactly the bug this test exists to
#: catch -- an empty exemption list is the healthy state.
_NOT_CALLER_SETTABLE: dict[str, str] = {
    "model_defaulted": (
        "provenance the install handler computes from the model it resolves; a "
        "caller that could set it could make a declared model look defaulted "
        "and have a later reinstall silently keep it"
    ),
}


#: One distinctive, non-default value per field. The fixture is compared
#: against ``PhaseDefinition.model_fields`` below, so a NEW field on the model
#: fails here until someone decides what a caller should be able to send.
_EVERY_FIELD: Mapping[str, object] = {
    "phase_id": "review",
    "name": "Review",
    "order": 3,
    # NOT the default. "sequential" IS the default, so asserting it proves
    # nothing -- deleting the mapping entirely would still satisfy it. That
    # is the tautology this file exists to avoid, and the first version of
    # this fixture contained it.
    "execution_type": "parallel",
    "description": "a description",
    "input_artifact_types": ["markdown"],
    "output_artifact_types": ["json"],
    "prompt_template": "do the thing",
    "max_tokens": 1234,
    "timeout_seconds": 2400,
    "max_cost_usd": 12.5,
    "allowed_tools": ["Read", "Grep"],
    # NOT the default. True is the default, so asserting it would pass with
    # the mapping deleted -- the same tautology the execution_type and
    # sandbox comments describe.
    "clone_repos": False,
    # NOT the default. True is the default, so asserting it would pass with the
    # mapping deleted -- and the value that has to survive is the one that
    # turns the unpushed-work gate's reading of an uncommitted change from
    # "unsaved deliverable" into "build-tool side effect" (#1308).
    "delivers_repo_changes": False,
    # NOT the default ("read"). Dropping the mapping downgrades a declared eval
    # phase to read-only (#1744), which only this value can tell apart.
    "platform_access": "eval",
    # Not the default, which is False: a dropped mapping reads False (PC-116).
    "requires_verdict": True,
    # NOT the default (empty). Below the default 4096 ceiling, so the create
    # path's ceiling check passes and only the mapping is measured (okrs-51p.30).
    # pids_limit 128: below the 256 default ceiling, and not the default.
    "resources": {"memory_mb": 2048, "pids_limit": 128},
    "argument_hint": "[task]",
    "model": "claude-opus-5-5",
    # NOT the default (None). Claude, not codex: a codex phase cannot carry
    # the `max_cost_usd` above, because codex reports usage only when its run
    # has ended and the create path refuses the pair (#1376).
    "provider": "claude",
    "allow_delegation": True,
    "require_delegation": True,
    # NOT the default ("full-access"), so only the caller's value arriving
    # satisfies the assertion; a dropped mapping falls back and fails it.
    "sandbox": "workspace-write",
    # NOT the default (None). Claude for the same #1376 reason as `provider`.
    "fallback_agent": {"provider": "claude", "model": "claude-sonnet-5"},
    "claude_plugins": ["owner/repo@abc123"],
    # Skill refs name a SKILL inside a repo; plugin refs name the repo.
    # The model rejects the plugin spelling here, which is how I learned it.
    "skills": ["owner/repo/some-skill@abc123"],
}


def test_the_fixture_covers_every_field_on_the_model() -> None:
    """A new field on `PhaseDefinition` fails here first.

    Without this, the round-trip below would silently stop covering whatever
    was added -- which is the failure this whole file exists to prevent, one
    level up.
    """
    assert not set(_EVERY_FIELD) & set(_NOT_CALLER_SETTABLE)
    # `recipe` cannot go with `clone_repos: false` or a fallback, so it has its own test below.
    alone = {"kind", "commands", "recipe"}
    assert set(_EVERY_FIELD) | set(_NOT_CALLER_SETTABLE) | alone == set(
        PhaseDefinition.model_fields
    )


def test_a_caller_cannot_set_what_is_not_caller_settable() -> None:
    """Sending an exempt field must not reach the domain."""
    (phase,) = _build_phase_defs([{**_EVERY_FIELD, "model_defaulted": True}])
    assert phase.model_defaulted is False


def test_every_field_a_caller_sends_survives_into_the_domain() -> None:
    """Behavioural, not textual.

    The first version of this test grepped the function body for ``name=``
    and asserted every model field appeared. It was worthless: deleting the
    real ``skills=`` mapping and adding a decoy ``skills=()`` to the
    DEFAULT-phase constructor a few lines below left all eight tests passing.
    A guard that can be satisfied by an unrelated assignment does not measure
    the mapping, and it is worse than no guard because it reads as coverage.

    So this sends a distinctive value for every field and reads the result
    back off the constructed object. Nothing about how the mapping is written
    can satisfy it -- only the value arriving.
    """
    (phase,) = _build_phase_defs([dict(_EVERY_FIELD)])

    assert phase.phase_id == "review"
    assert phase.name == "Review"
    assert phase.order == 3
    assert phase.description == "a description"
    assert phase.input_artifact_types == ["markdown"]
    assert phase.output_artifact_types == ["json"]
    assert phase.prompt_template == "do the thing"
    assert phase.max_tokens == 1234
    assert phase.timeout_seconds == 2400
    assert phase.max_cost_usd == 12.5
    assert phase.allowed_tools == ["Read", "Grep"]
    assert phase.fallback_agent is not None
    assert (phase.fallback_agent.provider, phase.fallback_agent.model) == (
        "claude",
        "claude-sonnet-5",
    )
    # False cannot be produced by any fallback here: the domain field, the
    # `p.get` default and `PhaseYamlDefinition` all default to True, so only
    # the caller's value arriving satisfies this (#1187).
    assert phase.clone_repos is False
    # False cannot be produced by any fallback: the domain field, the `p.get`
    # default and `PhaseYamlDefinition` all default to True, because a phase
    # nobody has thought about must keep the gate (#1308).
    assert phase.delivers_repo_changes is False
    # EVAL cannot be produced by any fallback: every hop defaults to READ, so
    # only the caller's declaration arriving satisfies this (#1744).
    assert phase.platform_access is PlatformScope.EVAL
    assert phase.requires_verdict is True
    # 2048 cannot come from any fallback: every hop defaults to None.
    assert phase.resources.memory_mb == 2048
    assert phase.resources.pids_limit == 128
    assert phase.argument_hint == "[task]"
    assert phase.model == "claude-opus-5-5"
    assert phase.provider == "claude"
    assert phase.allow_delegation is True
    assert phase.require_delegation is True
    assert phase.sandbox == "workspace-write"
    # IDENTITY, not cardinality. The previous version asserted `len(...) == 1`
    # while its comment claimed identity was checked -- so an implementation
    # substituting a wholly different plugin passed. Verified: a mutant
    # returning ("wrong/repo@wrong",) satisfied every assertion here.
    assert phase.claude_plugins[0].source_url.endswith("owner/repo")
    assert phase.claude_plugins[0].version == "abc123"
    assert phase.skills[0].skill_name == "some-skill"
    assert phase.skills[0].source_url.endswith("owner/repo")
    assert phase.execution_type == PhaseExecutionType.PARALLEL


def test_a_recipe_survives_and_is_held_to_the_rule_of_the_yaml() -> None:
    """ADR-082: dropped, the agent runs without its tools. Stored beside these, it never starts."""
    alone = {**_EVERY_FIELD, "recipe": "build-it", "clone_repos": True, "fallback_agent": None}
    (phase,) = _build_phase_defs([alone])
    assert phase.recipe == "build-it"
    for name, value in (("clone_repos", False), ("fallback_agent", _EVERY_FIELD["fallback_agent"])):
        with pytest.raises(ValueError, match=name):
            _build_phase_defs([{**alone, name: value}])


class TestTheFieldsThatWereActuallyDropped:
    """One case per dropped field, so a regression names itself.

    The structural test above catches the class; these say what broke.
    """

    def _phase(self, **extra: object) -> Mapping[str, object]:
        # An agent phase needs a prompt (#963); a command phase must not carry one.
        prompt = {} if extra.get("kind") == "command" else {"prompt_template": "Do the work."}
        return {"phase_id": "review", "name": "Review", "order": 1, **prompt, **extra}

    #: A command phase's steps as the wire carries them, built from the model so
    #: the request cannot drift from what the domain accepts (ADR-078).
    _STEPS = (
        CommandStep(name="cargo-build", run="cargo build", timeout_seconds=900),
        CommandStep(name="size", run="./size.sh", allow_failure=True),
    )

    def _wire_steps(self) -> list[object]:
        """The steps as JSON a caller sends; opaque until `_build_phase_defs` reads them."""
        return [step.model_dump(exclude_none=True) for step in self._STEPS]

    def test_a_command_phase_reaches_the_domain_with_its_steps(self) -> None:
        """kind and commands survive, and the undeclared delivers default is False."""
        (phase,) = _build_phase_defs([self._phase(kind="command", commands=self._wire_steps())])

        assert phase.kind is PhaseKind.COMMAND
        assert phase.commands == self._STEPS
        assert phase.delivers_repo_changes is False
        assert phase.prompt_template is None

    def test_a_command_phase_with_an_agent_field_is_refused_at_create(self) -> None:
        """The API holds a command phase to the YAML's kind rule (ADR-078 D2)."""
        with pytest.raises(InconsistentPhaseKindError, match="prompt_template"):
            _build_phase_defs(
                [self._phase(kind="command", commands=self._wire_steps(), prompt_template="do it")]
            )

    def test_provider_reaches_the_domain(self) -> None:
        """Without this, `codex` phases installed via the API run as claude."""
        (phase,) = _build_phase_defs([self._phase(provider="codex")])
        assert phase.provider == "codex"

    def test_model_still_reaches_the_domain(self) -> None:
        """The one field that DID survive. Kept so a refactor cannot trade one
        dropped field for another."""
        (phase,) = _build_phase_defs([self._phase(model="gpt-5.6-sol")])
        assert phase.model == "gpt-5.6-sol"

    def test_allow_delegation_reaches_the_domain(self) -> None:
        (phase,) = _build_phase_defs([self._phase(allow_delegation=True)])
        assert phase.allow_delegation is True

    def test_an_undeclared_platform_access_stays_read(self) -> None:
        """The negative control for EVAL above: a phase that declares nothing
        gets the read-only token, never more (#1744)."""
        (phase,) = _build_phase_defs([self._phase()])
        assert phase.platform_access is PlatformScope.READ

    def test_an_absent_provider_stays_none(self) -> None:
        """The negative control: mapping must not invent a default. `None`
        means "use the execution default", and a phase that never asked for a
        provider must keep meaning that."""
        (phase,) = _build_phase_defs([self._phase()])
        assert phase.provider is None
        assert phase.allow_delegation is False


class TestTheNestedAgentSpellingIsUnderstood:
    """Our own packaged workflow YAML nests these under `agent:`.

    `workflows/sdlc/research-plan/workflow.yaml` writes
    `agent: {provider: codex, model: gpt-5.6-sol}`. Posting that shape sent
    the whole block into a key nothing reads, so the phase installed with no
    provider AND no model -- silently, with a 201.
    """

    def test_agent_provider_and_model_are_read(self) -> None:
        (phase,) = _build_phase_defs(
            [
                {
                    "phase_id": "review",
                    "name": "Review",
                    "order": 1,
                    "prompt_template": "Do the work.",
                    "agent": {"provider": "codex", "model": "gpt-5.6-sol"},
                }
            ]
        )
        assert phase.provider == "codex"
        assert phase.model == "gpt-5.6-sol"

    def test_a_flat_field_wins_over_the_nested_block(self) -> None:
        """Both spellings present is a caller error, and resolving it silently
        either way is a guess. The explicit top-level field is the one the
        caller wrote last, so it wins -- stated here rather than left to
        whichever `dict` lookup happens to run first."""
        (phase,) = _build_phase_defs(
            [
                {
                    "phase_id": "review",
                    "name": "Review",
                    "order": 1,
                    "prompt_template": "Do the work.",
                    "provider": "claude",
                    "agent": {"provider": "codex"},
                }
            ]
        )
        assert phase.provider == "claude"

    def test_an_agent_block_without_the_keys_changes_nothing(self) -> None:
        (phase,) = _build_phase_defs(
            [
                {
                    "phase_id": "r",
                    "name": "R",
                    "order": 1,
                    "prompt_template": "Do the work.",
                    "agent": {"allow_delegation": True},
                }
            ]
        )
        assert phase.provider is None
        assert phase.allow_delegation is True


class TestBooleansAreNotCoerced:
    """`bool("false")` is True, and JSON callers send strings."""

    @pytest.mark.parametrize("sent", ["false", "true", 1, 0, "yes"])
    def test_a_non_boolean_is_rejected_rather_than_guessed(self, sent: object) -> None:
        """Both guesses are wrong, in opposite directions.

        `bool("false")` enabled delegation the caller asked to disable. The
        first fix silently defaulted a non-bool to False, so `1` and `"true"`
        DISABLED delegation the caller asked to enable -- still a 201, still
        altered state. A malformed value is an error, not an opinion.
        """
        with pytest.raises(ValueError, match="must be a boolean"):
            _build_phase_defs(
                [
                    {
                        "phase_id": "r",
                        "name": "R",
                        "order": 1,
                        "prompt_template": "Do the work.",
                        "allow_delegation": sent,
                    }
                ]
            )

    def test_a_real_true_still_enables_it(self) -> None:
        (phase,) = _build_phase_defs(
            [
                {
                    "phase_id": "r",
                    "name": "R",
                    "order": 1,
                    "prompt_template": "Do the work.",
                    "allow_delegation": True,
                }
            ]
        )
        assert phase.allow_delegation is True


class TestMultiNameSkillsExpand:
    """`names: [a, b]` declares TWO skills, and shorthand cannot prove it.

    The round-trip fixture sends a shorthand skill string, which validates
    identically whether or not expansion runs -- so removing expansion killed
    no test. The verbose form is the only shape where the two paths differ,
    which makes it the only shape that measures this.
    """

    def test_two_names_become_two_skills(self) -> None:
        """Passing the entry straight to `SkillRef` produced ONE skill named
        after the repo. A caller asking for `alpha` and `beta` got a single
        skill called `b`: a wrong identity, which resolves and injects the
        wrong instructions. `main` merely dropped skills -- absent is
        recoverable, wrong is not."""
        (phase,) = _build_phase_defs(
            [
                {
                    "phase_id": "r",
                    "name": "R",
                    "order": 1,
                    "prompt_template": "Do the work.",
                    "skills": [
                        {"source": "github.com/a/b", "version": "v1", "names": ["alpha", "beta"]}
                    ],
                }
            ]
        )

        assert [s.skill_name for s in phase.skills] == ["alpha", "beta"]
        assert all(s.source_url.endswith("a/b") for s in phase.skills)

    def test_the_shorthand_form_still_yields_one(self) -> None:
        """The negative control: expansion must not multiply an ordinary
        entry."""
        (phase,) = _build_phase_defs(
            [
                {
                    "phase_id": "r",
                    "name": "R",
                    "order": 1,
                    "prompt_template": "Do the work.",
                    "skills": ["owner/repo/one-skill@v1"],
                }
            ]
        )

        assert [s.skill_name for s in phase.skills] == ["one-skill"]


@pytest.mark.parametrize("sent", [True, "60", 1.0, 1.5])
def test_a_non_integer_timeout_is_refused_at_create(sent: object) -> None:
    """ADR-078 D4 on the API path, which never passes the YAML validator."""
    with pytest.raises(ValueError, match="must be an integer"):
        _build_phase_defs([{"name": "Build", "timeout_seconds": sent}])


def test_an_integer_timeout_is_kept_at_create() -> None:
    (phase,) = _build_phase_defs(
        [{"name": "Build", "prompt_template": "Build it.", "timeout_seconds": 60}]
    )

    assert phase.timeout_seconds == 60


def test_a_cost_limit_on_a_codex_phase_is_refused_at_create() -> None:
    """#1376: the API create path never passes the YAML validator, so it refuses too."""
    phase = {
        "name": "Experiment",
        "prompt_template": "Try it.",
        "max_cost_usd": 12.5,
        "agent": {"provider": "codex"},
    }

    with pytest.raises(ValueError, match="max_cost_usd on provider 'codex'"):
        _build_phase_defs([phase])


def test_a_cost_limit_on_a_claude_phase_is_kept_at_create() -> None:
    phase = {
        "name": "Experiment",
        "prompt_template": "Try it.",
        "max_cost_usd": 12.5,
        "agent": {"provider": "claude"},
    }

    assert _build_phase_defs([phase])[0].max_cost_usd == 12.5
