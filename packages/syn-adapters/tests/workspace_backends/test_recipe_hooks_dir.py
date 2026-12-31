"""The directory for a recipe's hooks: written outside, read-only inside, gone afterwards."""

from __future__ import annotations

import asyncio
import os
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
    reclaim_recipe_hooks,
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

_ALL_OF_ONE = ["hooks/id-1", "links/ws-1", "owners/id-1"]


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
        root = self.base / RECIPE_HOOKS_DIRNAME
        return sorted(str(p.relative_to(root)) for p in root.glob("*/*"))


@pytest.fixture(autouse=True)
def unverified_image(monkeypatch: pytest.MonkeyPatch) -> None:
    async def as_it_is(image: str) -> str:
        return image

    monkeypatch.setattr(backend_kit, "verify_image_async", as_it_is)


@pytest.mark.unit
async def test_the_container_sees_it_read_only_beside_the_workspace(tmp_path: Path) -> None:
    backend = _Backend(tmp_path)
    handle = await backend.adapter.create(CONFIG)
    here = tmp_path / RECIPE_HOOKS_DIRNAME / "hooks/id-1"
    assert handle.recipe_hooks_dir == str(here)
    assert here.stat().st_mode & 0o777 == 0o755
    assert not list(here.iterdir())
    # The Docker host has another name for the same directory.
    assert [mount.to_docker_run_arg() for mount in backend.mounts()] == [
        f"type=bind,source=/srv/workspaces/{RECIPE_HOOKS_DIRNAME}/hooks/id-1,"
        "target=/opt/syn-recipe,readonly"
    ]
    (here / "bundle").mkdir()
    assert backend.left() == _ALL_OF_ONE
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
    assert backend.left() == ["hooks/id-1"]


def _ends(state: str) -> MagicMock:
    return MagicMock(usage=None, finalization=MagicMock(state=state))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("teardown", "left"),
    [
        (AsyncMock(return_value=_ends("completed")), []),
        (AsyncMock(return_value=_ends("failed")), _ALL_OF_ONE),
        (AsyncMock(return_value=_ends("retained")), _ALL_OF_ONE),
        (AsyncMock(side_effect=OSError("no daemon")), _ALL_OF_ONE),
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
    assert backend.left() == _ALL_OF_ONE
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
        made = workspace.workspace_id
        assert backend.left() == [f"hooks/{made}", "links/ws-1", f"owners/{made}"]
        assert scan_workspace_dirs(str(tmp_path)) == []
    assert backend.left() == []
    async with service.create_workspace("e", with_sidecar=False) as workspace:
        assert workspace.isolation_handle.recipe_hooks_dir is None


def _made(base: Path, number: int) -> RecipeHooksDir:
    made = RecipeHooksDir.make(f"id-{number}", str(base), None)
    (made.here / "bundle").mkdir()
    return made.linked_from(str(base / f"ws-{number}"))


@pytest.fixture
def hooks(tmp_path: Path) -> Path:
    """`ws-1` and its neighbour `ws-2`, each with a file of work and with hooks."""
    for number in (1, 2):
        (tmp_path / f"ws-{number}").mkdir()
        (tmp_path / f"ws-{number}/work").write_text("work")
        _made(tmp_path, number)
    return tmp_path / RECIPE_HOOKS_DIRNAME


def _files(base: Path) -> list[str]:
    return sorted(str(path.relative_to(base)) for path in base.rglob("*"))


def _reclaim_deletes_nothing(base: Path, name: str = "ws-1") -> None:
    before = _files(base)
    reclaim_recipe_hooks(str(base), name)
    assert _files(base) == before


_NEIGHBOUR = ["hooks/id-2", "links/ws-2", "owners/id-2"]


def _entries(hooks: Path) -> list[str]:
    return sorted(str(path.relative_to(hooks)) for path in hooks.glob("*/*"))


@pytest.mark.unit
def test_the_reclaimer_finds_the_hooks_of_a_workspace_by_its_directory(
    hooks: Path, tmp_path: Path
) -> None:
    reclaim_recipe_hooks(str(tmp_path), "ws-1")
    assert _entries(hooks) == _NEIGHBOUR
    assert (hooks / "hooks/id-2/bundle").is_dir()
    assert (tmp_path / "ws-1/work").exists()


@pytest.mark.unit
def test_whoever_made_them_follows_no_link(hooks: Path, tmp_path: Path) -> None:
    made = _made(tmp_path, 3)
    (hooks / "links/ws-3").unlink()
    (hooks / "links/ws-3").symlink_to("id-2")
    made.remove()
    assert _entries(hooks) == sorted(["hooks/id-1", "links/ws-1", "owners/id-1", *_NEIGHBOUR])
    assert (hooks / "hooks/id-2/bundle").is_dir()


@pytest.mark.unit
def test_whoever_made_them_needs_no_link(hooks: Path, tmp_path: Path) -> None:
    """The name was taken, so they have none."""
    (hooks / "links/ws-3").write_text("")
    made = _made(tmp_path, 3)
    assert made.link is None
    made.remove()
    assert "hooks/id-3" not in _entries(hooks)
    assert "owners/id-3" not in _entries(hooks)
    assert "links/ws-3" in _entries(hooks)


@pytest.mark.unit
def test_whoever_made_them_leaves_what_took_their_place(
    hooks: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    made = _made(tmp_path, 3)
    made.here.rename(tmp_path / "moved")
    made.here.symlink_to("id-2")
    before = _files(tmp_path)
    made.remove()
    assert _files(tmp_path) == before
    assert "are left in" in caplog.text


@pytest.mark.unit
def test_an_id_that_is_the_name_of_a_workspace_is_not_taken_for_it(
    hooks: Path, tmp_path: Path
) -> None:
    """Hooks with the id `ws-1` belong to `ws-9`, and `ws-1` has some of its own."""
    other = RecipeHooksDir.make("ws-1", str(tmp_path), None).linked_from("ws-9")
    reclaim_recipe_hooks(str(tmp_path), "ws-1")
    assert _entries(hooks) == sorted(["hooks/ws-1", "links/ws-9", "owners/ws-1", *_NEIGHBOUR])
    # Nor if it has none.
    _reclaim_deletes_nothing(tmp_path)
    other.remove()
    assert _entries(hooks) == _NEIGHBOUR


@pytest.mark.unit
@pytest.mark.parametrize("found", ["directory", "file"])
def test_the_reclaimer_goes_only_through_a_link(
    hooks: Path, tmp_path: Path, found: str, caplog: pytest.LogCaptureFixture
) -> None:
    (hooks / "links/ws-1").unlink()
    if found == "directory":
        (hooks / "links/ws-1/bundle").mkdir(parents=True)
    else:
        (hooks / "links/ws-1").write_text("id-1")
    _reclaim_deletes_nothing(tmp_path)
    assert "are left in" in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize(
    "target", ["absolute", "..", ".", "../ws-2", "../hooks/id-2", "id-2/bundle"]
)
def test_a_link_to_a_path_deletes_nothing(
    hooks: Path, tmp_path: Path, target: str, caplog: pytest.LogCaptureFixture
) -> None:
    link = hooks / "links/ws-1"
    link.unlink()
    link.symlink_to(hooks / "hooks/id-2" if target == "absolute" else target)
    _reclaim_deletes_nothing(tmp_path)
    assert "leads to no id" in caplog.text


@pytest.mark.unit
def test_of_a_link_to_nothing_only_the_link_goes(hooks: Path, tmp_path: Path) -> None:
    (hooks / "links/ws-1").unlink()
    (hooks / "links/ws-1").symlink_to("id-3")
    before = _files(tmp_path)
    reclaim_recipe_hooks(str(tmp_path), "ws-1")
    left = [name for name in before if name != f"{RECIPE_HOOKS_DIRNAME}/links/ws-1"]
    assert _files(tmp_path) == left


@pytest.mark.unit
@pytest.mark.parametrize(
    "record",
    [
        "none",
        "empty",
        "another's",
        "a link",
        "a hard link",
        "a directory",
        "a pipe",
        "a longer name",
    ],
)
def test_a_record_that_does_not_prove_it_deletes_nothing(
    hooks: Path, tmp_path: Path, record: str, caplog: pytest.LogCaptureFixture
) -> None:
    """`ws-1` leads to the hooks of `ws-2`, whose record is all that stands before them."""
    link, owner = hooks / "links/ws-1", hooks / "owners/id-2"
    link.unlink()
    link.symlink_to("id-2")
    if record != "another's":
        owner.unlink()
    if record == "empty":
        owner.write_text("")
    elif record == "a link":
        owner.symlink_to("id-1")  # which says `ws-1`
    elif record == "a hard link":
        owner.hardlink_to(hooks / "owners/id-1")
    elif record == "a directory":
        owner.mkdir()
    elif record == "a pipe":
        os.mkfifo(owner)
    elif record == "a longer name":
        owner.write_text("ws-1\n")
    _reclaim_deletes_nothing(tmp_path)
    assert "No record says" in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize("found", ["link", "file"])
def test_hooks_that_are_no_directory_are_left(
    hooks: Path, tmp_path: Path, found: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Although link and record agree."""
    (hooks / "hooks/id-1/bundle").rmdir()
    (hooks / "hooks/id-1").rmdir()
    if found == "link":
        (hooks / "hooks/id-1").symlink_to("id-2")
    else:
        (hooks / "hooks/id-1").write_text("")
    _reclaim_deletes_nothing(tmp_path)
    assert "are left in" in caplog.text


@pytest.mark.unit
def test_hooks_that_are_left_halfway_keep_what_leads_to_them(
    hooks: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`rmtree` ends like this if somebody else deletes a file that it has just listed."""
    assert hooks.is_dir()
    monkeypatch.setattr("shutil.rmtree", MagicMock(side_effect=FileNotFoundError))
    _reclaim_deletes_nothing(tmp_path)
    assert "are left in" in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize("place", ["", "hooks", "owners", "links"])
def test_a_place_that_is_a_link_deletes_nothing(
    hooks: Path, tmp_path: Path, place: str, caplog: pytest.LogCaptureFixture
) -> None:
    (hooks / place).rename(tmp_path / "moved")
    (hooks / place).symlink_to(tmp_path / "moved")
    _reclaim_deletes_nothing(tmp_path)
    assert "are left in" in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize("name", ["", ".", "..", "../ws-2", "/", "../links/ws-2"])
def test_a_name_that_is_a_path_deletes_nothing(
    hooks: Path, tmp_path: Path, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    assert hooks.is_dir()
    _reclaim_deletes_nothing(tmp_path, name)
    assert "No hooks are removed" in caplog.text


@pytest.mark.unit
def test_a_workspace_without_hooks_is_nothing_to_report(
    hooks: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _reclaim_deletes_nothing(tmp_path, "ws-3")
    # Nor where no recipe has ever been used.
    reclaim_recipe_hooks(str(hooks), "ws-3")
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
        mounted = tmp_path / RECIPE_HOOKS_DIRNAME / "hooks/id-1"
        # By the name that the provider gave the workspace's directory, which is all a reclaimer has.
        (workspace,) = scan_workspace_dirs(str(tmp_path))
        link = tmp_path / RECIPE_HOOKS_DIRNAME / "links" / workspace.workspace_id
        assert str(link.readlink()) == "id-1"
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
    assert not list((tmp_path / RECIPE_HOOKS_DIRNAME).glob("*/*"))
