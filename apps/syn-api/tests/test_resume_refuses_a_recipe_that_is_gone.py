"""A recipe that is gone since the parent started must not cost the parent its one resume (ADR-082)."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from test_resume_endpoint import (  # pyright: ignore[reportMissingImports]
    PARENT,
    _Executions,
    _point_wiring_at,
)
from test_resume_refuses_a_request_above_todays_ceiling import (  # pyright: ignore[reportMissingImports]
    _parent,
)

from syn_api.routes.executions.resume import ResumeRequest, resume

pytestmark = pytest.mark.unit


async def test_a_remaining_phase_without_its_recipe_is_a_422_and_spends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SYN_RECIPES_DIR", raising=False)
    executions = _Executions(_parent({}, recipes={"implement": "build-it"}))
    _point_wiring_at(executions, monkeypatch)

    with pytest.raises(HTTPException) as caught:
        await resume(PARENT, ResumeRequest())

    assert caught.value.status_code == 422
    assert "phase 'implement' names the recipe 'build-it'" in str(caught.value.detail)
    assert executions.saved == [], "the parent's one resume must not be spent"


async def test_an_inherited_phase_does_not_need_its_recipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SYN_RECIPES_DIR", raising=False)
    executions = _Executions(_parent({}, recipes={"research": "build-it"}))
    _point_wiring_at(executions, monkeypatch)

    assert (await resume(PARENT, ResumeRequest())).resume_phase_id == "plan"
    assert executions.saved == [PARENT]
