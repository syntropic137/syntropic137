"""The directory for a recipe's hooks: written outside, read-only inside, gone afterwards."""

from __future__ import annotations

import asyncio
import shlex
import subprocess
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from agentic_isolation.providers.base import ExecuteResult

from syn_adapters.workspace_backends import backend_kit
from syn_adapters.workspace_backends.agentic.adapter import AgenticIsolationAdapter
from syn_adapters.workspace_backends.backend_kit import BackendKit
from syn_adapters.workspace_backends.errors import WorkspaceProvisionError
from syn_adapters.workspace_backends.recipe_hooks_dir import (
    RECIPE_HOOKS_DIRNAME,
    RecipeHooksDir,
    remove_recipe_hooks,
)
from syn_adapters.workspace_backends.service import WorkspaceService
from syn_adapters.workspace_backends.service.workspace_service import WorkspaceServiceConfig
from syn_adapters.workspace_backends.stale_dirs import scan_workspace_dirs
from syn_domain.contexts.orchestration.domain.aggregate_workspace.value_objects import (
    IsolationConfig,
)
from syn_shared.settings.session_store import SessionStoreSettings
from syn_shared.workspace_paths import WORKSPACE_TMPDIR

if TYPE_CHECKING:
    from pathlib import Path

    from agentic_isolation import MountConfig

    from syn_adapters.workspace_backends.agentic.credentials import WorkspaceCredentials

# The platform's name for the workspace. The provider gives its directory another, `ws-1` here.
CONFIG = IsolationConfig(execution_id="e", workspace_id="id-1", recipe_hooks=True)


class _Backend:
    """The adapter over a provider that makes no container."""

    def __init__(self, base: Path, kit: BackendKit | None = None) -> None:
        self.base = base
        container = MagicMock(id="c-1", metadata={"workspace_dir": str(base / "ws-1")})
        self.provider = MagicMock(
            create=AsyncMock(return_value=container),
            execute=AsyncMock(return_value=ExecuteResult(exit_code=0, stdout="", stderr="")),
            teardown=AsyncMock(
                return_value=MagicMock(usage=None, finalization=MagicMock(state="completed"))
            ),
        )

        def provide(_: WorkspaceCredentials) -> MagicMock:
            return self.provider

        self.adapter = AgenticIsolationAdapter(
            workspace_container_dir=str(base),
            workspace_host_dir="/srv/workspaces",
            session_store=SessionStoreSettings(url=None, _env_file=None),
            kit=kit,
            provider=provide,
        )

    def mounts(self) -> list[MountConfig]:
        (config,) = self.provider.create.call_args.args
        return cast("list[MountConfig]", config.mounts)

    def left(self) -> list[str]:
        return sorted(p.name for p in self.base.glob(f"{RECIPE_HOOKS_DIRNAME}/*"))


@pytest.fixture(autouse=True)
def unverified_image(monkeypatch: pytest.MonkeyPatch) -> None:
    async def as_it_is(image: str) -> str:
        return image

    monkeypatch.setattr(backend_kit, "verify_image_async", as_it_is)


@pytest.mark.unit
async def test_the_container_sees_it_read_only_beside_the_workspace(tmp_path: Path) -> None:
    backend = _Backend(tmp_path)
    handle = await backend.adapter.create(CONFIG)
    here = tmp_path / RECIPE_HOOKS_DIRNAME / "id-1"
    assert handle.recipe_hooks_dir == str(here)
    assert here.stat().st_mode & 0o777 == 0o755
    assert not list(here.iterdir())
    # The Docker host has another name for the same directory.
    assert [mount.to_docker_run_arg() for mount in backend.mounts()] == [
        f"type=bind,source=/srv/workspaces/{RECIPE_HOOKS_DIRNAME}/id-1,"
        "target=/opt/syn-recipe,readonly"
    ]
    (here / "bundle").mkdir()
    assert (here.parent / "ws-1").resolve() == here.resolve()
    await backend.adapter.destroy(handle)
    assert backend.left() == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("chosen", "recipe_hooks", "made"),
    [
        (None, True, [str(WORKSPACE_TMPDIR)]),
        ("/workspace/other", True, ["/workspace/other", str(WORKSPACE_TMPDIR)]),
        ("/workspace/other", False, ["/workspace/other"]),
    ],
)
async def test_the_hooks_temporary_directory_exists_whatever_the_agents_is(
    tmp_path: Path, chosen: str | None, recipe_hooks: bool, made: list[str]
) -> None:
    backend = _Backend(tmp_path)
    config = IsolationConfig(
        execution_id="e",
        workspace_id="ws-1",
        recipe_hooks=recipe_hooks,
        environment={"TMPDIR": chosen} if chosen else {},
    )
    await backend.adapter.create(config)
    (call,) = backend.provider.execute.call_args_list
    assert shlex.split(call.args[1]) == ["mkdir", "-p", *made]


@pytest.mark.unit
async def test_a_phase_without_a_recipe_has_none(tmp_path: Path) -> None:
    backend = _Backend(tmp_path)
    handle = await backend.adapter.create(IsolationConfig(execution_id="e", workspace_id="ws-1"))
    assert handle.recipe_hooks_dir is None
    assert backend.mounts() == []
    assert not list(tmp_path.iterdir())


@pytest.mark.unit
async def test_a_backend_somewhere_else_says_that_it_has_none(tmp_path: Path) -> None:
    backend = _Backend(tmp_path, BackendKit(shares_host_kernel=False))
    assert (await backend.adapter.create(CONFIG)).recipe_hooks_dir is None
    assert backend.mounts() == []


@pytest.mark.unit
async def test_a_refused_image_leaves_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backend_kit, "verify_image_async", AsyncMock(side_effect=OSError("no")))
    backend = _Backend(tmp_path)
    with pytest.raises(OSError, match="no"):
        await backend.adapter.create(CONFIG)
    backend.provider.create.assert_not_called()
    assert backend.left() == []


@pytest.mark.unit
async def test_it_stays_if_nobody_knows_whether_there_is_a_container(tmp_path: Path) -> None:
    """The provider tries to remove what it began, and does not say whether it could."""
    backend = _Backend(tmp_path)
    backend.provider.create.side_effect = OSError("no")
    with pytest.raises(WorkspaceProvisionError, match="no"):
        await backend.adapter.create(CONFIG)
    assert backend.left() == ["id-1"]


def _ends(state: str) -> MagicMock:
    return MagicMock(usage=None, finalization=MagicMock(state=state))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("teardown", "left"),
    [
        (AsyncMock(return_value=_ends("completed")), []),
        (AsyncMock(return_value=_ends("failed")), ["id-1", "id-1.owner", "ws-1"]),
        (AsyncMock(return_value=_ends("retained")), ["id-1", "id-1.owner", "ws-1"]),
        (AsyncMock(side_effect=OSError("no daemon")), ["id-1", "id-1.owner", "ws-1"]),
    ],
    ids=["completed", "failed", "retained", "raised"],
)
async def test_after_a_failed_start_it_goes_only_with_the_container(
    tmp_path: Path, teardown: AsyncMock, left: list[str]
) -> None:
    backend = _Backend(tmp_path)
    backend.provider.execute.return_value = ExecuteResult(exit_code=1, stdout="", stderr="full")
    backend.provider.teardown = teardown
    with pytest.raises(WorkspaceProvisionError, match="could not create TMPDIR"):
        await backend.adapter.create(CONFIG)
    teardown.assert_awaited_once()
    assert backend.left() == left


@pytest.mark.unit
async def test_a_second_cancellation_does_not_remove_it_before_the_container(
    tmp_path: Path,
) -> None:
    backend = _Backend(tmp_path)
    is_making, is_ending, may_end = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def never_made(*_: object) -> None:
        is_making.set()
        await asyncio.Event().wait()

    async def slowly(*, target: object) -> MagicMock:
        is_ending.set()
        await may_end.wait()
        return _ends("completed")

    backend.provider.execute = never_made
    backend.provider.teardown = slowly
    creating = asyncio.create_task(backend.adapter.create(CONFIG))
    await is_making.wait()
    creating.cancel()
    await is_ending.wait()
    creating.cancel()
    with pytest.raises(asyncio.CancelledError):
        await creating
    assert backend.left() == ["id-1", "id-1.owner", "ws-1"]
    may_end.set()
    async with asyncio.timeout(10):
        while backend.left():
            await asyncio.sleep(0.01)


@pytest.mark.unit
async def test_the_service_asks_for_it_and_nothing_takes_it_for_a_workspace(tmp_path: Path) -> None:
    backend = _Backend(tmp_path)
    service = WorkspaceService(
        config=WorkspaceServiceConfig(),
        isolation=backend.adapter,
        sidecar=MagicMock(),
        token_injection=MagicMock(),
        event_stream=MagicMock(),
    )
    async with service.create_workspace("e", with_sidecar=False, recipe_hooks=True) as workspace:
        assert workspace.isolation_handle.recipe_hooks_dir is not None
        assert backend.left() == sorted(
            [workspace.workspace_id, f"{workspace.workspace_id}.owner", "ws-1"]
        )
        assert scan_workspace_dirs(str(tmp_path)) == []
    assert backend.left() == []
    async with service.create_workspace("e", with_sidecar=False) as workspace:
        assert workspace.isolation_handle.recipe_hooks_dir is None


def _two_workspaces(base: Path) -> Path:
    """`ws-1` and its neighbour `ws-2`, each with a file of work and with hooks."""
    for number in (1, 2):
        (base / f"ws-{number}").mkdir()
        (base / f"ws-{number}/work").write_text("work")
        made = RecipeHooksDir.make(f"id-{number}", str(base), None)
        (made.linked_from(str(base / f"ws-{number}")).here / "bundle").mkdir()
    return base / RECIPE_HOOKS_DIRNAME


def _files(base: Path) -> list[str]:
    return sorted(str(path.relative_to(base)) for path in base.rglob("*"))


@pytest.mark.unit
@pytest.mark.parametrize("name", ["ws-1", "id-1"], ids=["by its directory", "by its id"])
def test_the_hooks_of_one_workspace_go_with_all_that_leads_to_them(
    tmp_path: Path, name: str
) -> None:
    hooks = _two_workspaces(tmp_path)
    remove_recipe_hooks(str(tmp_path), name)
    assert sorted(path.name for path in hooks.iterdir()) == ["id-2", "id-2.owner", "ws-2"]
    assert (hooks / "id-2/bundle").is_dir()
    assert (tmp_path / "ws-1/work").exists()


@pytest.mark.unit
@pytest.mark.parametrize(
    "target", ["id-2", "..", ".", "/absolute", "ws-2", "../ws-2", "id-2/bundle", "id-2.owner"]
)
def test_a_link_that_leads_elsewhere_deletes_nothing(
    tmp_path: Path, target: str, caplog: pytest.LogCaptureFixture
) -> None:
    hooks = _two_workspaces(tmp_path)
    link = hooks / "ws-1"
    link.unlink()
    link.symlink_to(hooks / "id-2" if target == "/absolute" else target)
    before = _files(tmp_path)
    remove_recipe_hooks(str(tmp_path), "ws-1")
    assert _files(tmp_path) == before
    assert "does not lead to hooks of its workspace" in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize("record", [None, "ws-2", ""], ids=["none", "another's", "empty"])
def test_a_link_without_a_record_that_agrees_deletes_nothing(
    tmp_path: Path, record: str | None
) -> None:
    hooks = _two_workspaces(tmp_path)
    (hooks / "id-1.owner").unlink()
    if record is not None:
        (hooks / "id-1.owner").write_text(record)
    before = _files(tmp_path)
    remove_recipe_hooks(str(tmp_path), "ws-1")
    assert _files(tmp_path) == before


@pytest.mark.unit
@pytest.mark.parametrize("target", ["other", "..", ".", "../ws-2", "id-2/bundle", "/absolute"])
def test_a_record_that_agrees_is_not_enough(
    tmp_path: Path, target: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The target has to be a directory directly below ours, and no link to one."""
    hooks = _two_workspaces(tmp_path)
    (hooks / "other").symlink_to("id-2")
    there = hooks / ("id-2" if target == "/absolute" else target)
    (hooks / "ws-1").unlink()
    (hooks / "ws-1").symlink_to(there if target == "/absolute" else target)
    there.with_name(f"{there.name}.owner").write_text("ws-1")
    before = _files(tmp_path)
    remove_recipe_hooks(str(tmp_path), "ws-1")
    assert _files(tmp_path) == before
    assert "does not lead to hooks of its workspace" in caplog.text


@pytest.mark.unit
def test_of_a_link_to_nothing_only_the_link_goes(tmp_path: Path) -> None:
    hooks = _two_workspaces(tmp_path)
    (hooks / "ws-1").unlink()
    (hooks / "ws-1").symlink_to("id-3")
    before = _files(tmp_path)
    remove_recipe_hooks(str(tmp_path), "ws-1")
    assert _files(tmp_path) == [name for name in before if name != f"{RECIPE_HOOKS_DIRNAME}/ws-1"]


@pytest.mark.unit
@pytest.mark.parametrize("name", ["", ".", "..", "../ws-2", "/", "id-2/bundle"])
def test_a_name_that_is_a_path_deletes_nothing(
    tmp_path: Path, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    _two_workspaces(tmp_path)
    before = _files(tmp_path)
    remove_recipe_hooks(str(tmp_path), name)
    assert _files(tmp_path) == before
    assert "No hooks are removed" in caplog.text


@pytest.mark.unit
def test_our_directory_as_a_link_deletes_nothing(tmp_path: Path) -> None:
    hooks = _two_workspaces(tmp_path)
    hooks.rename(tmp_path / "moved")
    hooks.symlink_to("moved")
    before = _files(tmp_path)
    remove_recipe_hooks(str(tmp_path), "ws-1")
    assert _files(tmp_path) == before


@pytest.mark.unit
def test_a_workspace_without_hooks_is_nothing_to_report(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _two_workspaces(tmp_path)
    before = _files(tmp_path)
    remove_recipe_hooks(str(tmp_path), "ws-3")
    assert _files(tmp_path) == before
    assert not caplog.records


@pytest.mark.integration
async def test_a_real_container_reads_what_is_written_later_and_cannot_change_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As root in the container, which is more than an agent is."""
    monkeypatch.setenv("SYN_AGENT_NETWORK", "bridge")
    subprocess.run(["docker", "pull", "-q", "alpine:3"], check=True, capture_output=True)
    adapter = AgenticIsolationAdapter(
        default_image="alpine:3", workspace_container_dir=str(tmp_path)
    )
    handle = await adapter.create(CONFIG)

    async def sh(script: str) -> tuple[int, str]:
        done = await adapter.execute(handle, ["sh", "-c", script], timeout_seconds=30)
        return done.exit_code, done.stdout.strip()

    try:
        assert handle.recipe_hooks_dir is not None
        mounted = tmp_path / RECIPE_HOOKS_DIRNAME / "id-1"
        # By the name that the provider gave the workspace's directory, which is all a reclaimer has.
        (workspace,) = scan_workspace_dirs(str(tmp_path))
        assert (mounted.parent / workspace.workspace_id).resolve() == mounted.resolve()
        # Renamed into its place, as the real bundle is.
        (mounted / "draft").mkdir()
        (mounted / "draft/guard").write_text("guard\n")
        (mounted / "draft").rename(mounted / "bundle")
        guard = "/opt/syn-recipe/bundle/guard"
        assert await sh(f"cat {guard}") == (0, "guard")
        for change in (
            f"echo x > {guard}",
            f"rm {guard}",
            f"chmod 777 {guard}",
            "mv /opt/syn-recipe/bundle /opt/syn-recipe/x",
            "mount -o remount,rw /opt/syn-recipe",
            "umount /opt/syn-recipe",
        ):
            assert (await sh(change))[0] != 0, change
        assert (mounted / "bundle/guard").read_text() == "guard\n"
        # A hook is a program in there, and may write one of its own and run it (`just` does).
        (mounted / "bundle/start").write_text("#!/bin/sh\necho started\n")
        (mounted / "bundle/start").chmod(0o755)
        assert await sh("/opt/syn-recipe/bundle/start") == (0, "started")
        run = "cp /opt/syn-recipe/bundle/start {0}/x && {0}/x"
        assert await sh(run.format(WORKSPACE_TMPDIR)) == (0, "started")
        assert (await sh(run.format("/tmp")))[0] == 126
    finally:
        # The container's root made these, and we may not be root.
        await sh("chmod -R a+rwX /workspace")
        await adapter.destroy(handle)
    assert not list((tmp_path / RECIPE_HOOKS_DIRNAME).iterdir())
