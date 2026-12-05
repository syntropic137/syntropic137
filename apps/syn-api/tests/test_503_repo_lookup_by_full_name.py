"""A repo can be looked up by its owner/name, not only by its id (#503 M4).

`syn repo show owner/name` 404'd: GET /repos/{repo_id} cannot carry a slash,
and nothing else could answer "which repo is acme/api". GET /repos takes a
`full_name` filter so a caller holding only the name can find the id.
"""

import os

import pytest

from syn_api.types import Ok

os.environ.setdefault("APP_ENVIRONMENT", "test")


async def _register(org_id: str, full_name: str) -> str:
    from syn_api.routes.repos import register_repo

    result = await register_repo(organization_id=org_id, full_name=full_name, provider="github")
    assert isinstance(result, Ok), f"register failed: {result}"
    return result.value


async def _org(slug: str) -> str:
    from syn_api.routes.organizations import create_organization

    result = await create_organization(name=slug, slug=slug)
    assert isinstance(result, Ok)
    return result.value


@pytest.mark.unit
async def test_full_name_filter_returns_only_the_named_repo() -> None:
    from syn_api.routes.repos import list_repos_endpoint

    org_id = await _org("m4-filter-org")
    wanted = await _register(org_id, "m4-owner/wanted")
    await _register(org_id, "m4-owner/other")

    response = await list_repos_endpoint(full_name="m4-owner/wanted")

    assert [r.repo_id for r in response.repos] == [wanted]
    assert response.total == 1


@pytest.mark.unit
async def test_full_name_filter_ignores_case_like_github() -> None:
    """GitHub owner/name is case-insensitive; the lookup must be too."""
    from syn_api.routes.repos import list_repos_endpoint

    org_id = await _org("m4-case-org")
    repo_id = await _register(org_id, "M4-Owner/Mixed-Case")

    response = await list_repos_endpoint(full_name="m4-owner/mixed-case")

    assert [r.repo_id for r in response.repos] == [repo_id]


@pytest.mark.unit
async def test_full_name_filter_with_no_match_is_empty() -> None:
    from syn_api.routes.repos import list_repos_endpoint

    response = await list_repos_endpoint(full_name="m4-nobody/nothing")

    assert response.repos == []
    assert response.total == 0
