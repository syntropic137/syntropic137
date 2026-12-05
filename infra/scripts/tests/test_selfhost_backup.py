"""Host side of ``just selfhost-backup`` / ``just selfhost-restore``.

``infra/scripts/selfhost_backup.py`` runs here against a stand-in ``docker``
on PATH that records every call, so no stack is needed.
"""

from __future__ import annotations

import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from infra.scripts import selfhost_backup
from infra.scripts.selfhost_backup import SCHEDULER, WRITERS, Compose, main

if TYPE_CHECKING:
    from collections.abc import Sequence

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[3]
_COMPOSE = "docker compose -f docker/docker-compose.yaml -f docker/docker-compose.selfhost.yaml"


class FakeDocker:
    """A ``docker`` on PATH: logs argv, answers printenv, exits as told for run."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls_file = tmp_path / "docker-calls"
        self.bin_dir = tmp_path / "bin"
        self.bin_dir.mkdir()
        self._monkeypatch = monkeypatch
        self.configure()
        monkeypatch.setenv("PATH", f"{self.bin_dir}:{Path('/usr/bin')}:{Path('/bin')}")
        # What a stale shell / infra/.env would say.
        for name, value in {
            "POSTGRES_USER": "file_user",
            "POSTGRES_DB": "file_db",
            "PGUSER": "file_user",
            "PGDATABASE": "file_db",
        }.items():
            monkeypatch.setenv(name, value)

    def configure(
        self,
        *,
        run_exit: int = 0,
        running: bool = True,
        run_output: str = "",
        scheduler_running: bool = True,
        ps_exit: int = 0,
        scheduler_stop_exit: int = 0,
        scheduler_start_exit: int = 0,
        writers_stop_exit: int = 0,
        restore_container_state: str = "",
        container_check_exit: int = 0,
    ) -> None:
        container_id = "0123abcd" if scheduler_running else ""
        writers = " ".join(WRITERS)
        services = (
            # `docker ps --all` (no compose prefix): what state is the restore
            # container in? Empty: no such container.
            f"  \"ps --all --filter name=\"*) printf '%s\\n' '{restore_container_state}'; "
            f"exit {container_check_exit} ;;\n"
            f"  *\" ps \"*) printf '%s\\n' '{container_id}'; exit {ps_exit} ;;\n"
            f'  *" stop {SCHEDULER}") exit {scheduler_stop_exit} ;;\n'
            f'  *" start {SCHEDULER}") exit {scheduler_start_exit} ;;\n'
            f'  *" stop {writers}") exit {writers_stop_exit} ;;\n'
        )
        printenv = (
            '  *"printenv POSTGRES_USER"*) echo container_user ;;\n'
            '  *"printenv POSTGRES_DB"*) echo container_db ;;\n'
            if running
            else '  *printenv*) echo "service not running" >&2; exit 1 ;;\n'
        )
        path = self.bin_dir / "docker"
        path.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{self.calls_file}"\n'
            'case "$*" in\n'
            f"{printenv}"
            f"{services}"
            f"  *\" run \"*) printf '{run_output}'; exit {run_exit} ;;\n"
            "esac\n"
        )
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    @property
    def calls(self) -> list[str]:
        if not self.calls_file.exists():
            return []
        return self.calls_file.read_text().splitlines()

    def run_call(self) -> str:
        return next(c for c in self.calls if " run " in c)


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    return FakeDocker(tmp_path, monkeypatch)


class PredeployCheck:
    def __init__(self, rc: int = 0) -> None:
        self.rc = rc
        self.args: list[str] | None = None

    def __call__(self, args: Sequence[str]) -> int:
        self.args = list(args)
        return self.rc


def _backup_file(tmp_path: Path) -> Path:
    path = tmp_path / "syn-20261008T030000Z.dump"
    path.write_text("x")
    return path


class TestBackup:
    def test_runs_the_scheduled_command_as_the_container_identity(self, docker):
        assert main(["--compose", _COMPOSE, "backup"]) == 0
        run = docker.run_call()
        assert run.startswith(_COMPOSE.removeprefix("docker ") + " run --rm --no-TTY")
        assert (
            "-e PGUSER=container_user -e PGDATABASE=container_db db-backup backup /backups" in run
        )
        assert "file_" not in run

    def test_reports_host_paths(self, docker, monkeypatch, capsys):
        monkeypatch.setenv("BACKUP_DIR", "/srv/syn-backups")
        docker.configure(run_output="backup ok: /backups/syn-20261008T030000Z.dump\\n")
        assert main(["--compose", _COMPOSE, "backup"]) == 0
        assert "backup ok: /srv/syn-backups/syn-20261008T030000Z.dump" in capsys.readouterr().out

    def test_default_backup_dir_when_unset_or_empty(self, docker, monkeypatch, capsys):
        monkeypatch.setenv("BACKUP_DIR", "")
        docker.configure(run_output="/backups/a.dump\\n")
        assert main(["--compose", _COMPOSE, "backup"]) == 0
        assert "/var/backups/syn/a.dump" in capsys.readouterr().out

    def test_failure_exit_code_is_the_backups(self, docker):
        docker.configure(run_exit=5)
        assert main(["--compose", _COMPOSE, "backup"]) == 5

    def test_stopped_database_is_reported_and_nothing_runs(self, docker, capsys):
        docker.configure(running=False)
        assert main(["--compose", _COMPOSE, "backup"]) == 1
        assert "timescaledb is not running" in capsys.readouterr().out
        assert not any(" run " in c for c in docker.calls)


class TestRestore:
    def test_missing_file_is_refused_before_anything_runs(self, tmp_path, docker, capsys):
        check = PredeployCheck()
        missing = tmp_path / "nope.dump"
        assert main(["--compose", _COMPOSE, "restore", str(missing)], check) == 1
        assert f"No such backup: {missing}" in capsys.readouterr().out
        assert check.args is None
        assert docker.calls == []

    def test_in_flight_executions_stop_the_restore(self, tmp_path, docker):
        check = PredeployCheck(rc=1)
        file = _backup_file(tmp_path)
        assert main(["--compose", _COMPOSE, "restore", str(file)], check) == 1
        assert docker.calls == []

    def test_stops_writers_restores_and_starts_them(self, tmp_path, docker, capsys):
        check = PredeployCheck()
        file = _backup_file(tmp_path)
        assert main(["--compose", _COMPOSE, "restore", str(file), "--force"], check) == 0
        assert check.args == ["--force"]
        calls = docker.calls
        run = docker.run_call()
        stop = next(i for i, c in enumerate(calls) if c.endswith(f"stop {' '.join(WRITERS)}"))
        start = next(i for i, c in enumerate(calls) if c.endswith(f"start {' '.join(WRITERS)}"))
        assert stop < calls.index(run) < start
        assert "-e PGUSER=container_user -e PGDATABASE=container_db" in run
        assert f"-v {tmp_path.resolve()}:/restore:ro" in run
        assert run.endswith("db-backup restore /restore/syn-20261008T030000Z.dump --force")
        assert "file_" not in run
        assert "admission is PAUSED" in capsys.readouterr().out

    def test_refused_populated_database_starts_writers_again(self, tmp_path, docker, capsys):
        docker.configure(run_exit=3)
        file = _backup_file(tmp_path)
        assert main(["--compose", _COMPOSE, "restore", str(file)], PredeployCheck()) == 3
        assert any(c.endswith(f"start {' '.join(WRITERS)}") for c in docker.calls)
        assert "PAUSED" not in capsys.readouterr().out
        assert not docker.run_call().endswith("--force")

    def test_failed_restore_leaves_writers_stopped(self, tmp_path, docker, capsys):
        docker.configure(run_exit=1)
        file = _backup_file(tmp_path)
        assert main(["--compose", _COMPOSE, "restore", str(file)], PredeployCheck()) == 1
        assert not any(c.endswith(f"start {' '.join(WRITERS)}") for c in docker.calls)
        out = capsys.readouterr().out
        assert "Writers left STOPPED" in out
        assert f"start {' '.join(WRITERS)}" in out

    @pytest.mark.parametrize(
        "name", ["literal-$(touch {sentinel}).dump", 'a "quoted" `touch {sentinel}` b.dump']
    )
    def test_file_name_is_data_not_shell(self, tmp_path, docker, monkeypatch, name):
        # A relative sentinel, so the name is creatable; a substitution would
        # create it in the working directory.
        monkeypatch.chdir(tmp_path)
        sentinel = tmp_path / "substituted"
        file = tmp_path / name.format(sentinel="substituted")
        file.write_text("x")
        assert main(["--compose", _COMPOSE, "restore", str(file)], PredeployCheck()) == 0
        assert not sentinel.exists(), "the file name was run as a command"
        assert docker.run_call().endswith(f"/restore/{file.name}")


class TestSchedulerPausedDuringRestore:
    """The scheduled db-backup must not run while a restore is in progress (#1813).

    Left running, it can fire mid-restore: dump the database while it is being
    swapped, or have its pg_dump terminated by the swap. It is paused before
    anything changes and resumed however the restore ends.
    """

    _STOP = f"stop {SCHEDULER}"
    _START = f"start {SCHEDULER}"

    @staticmethod
    def _index(calls: list[str], suffix: str) -> int:
        return next(i for i, c in enumerate(calls) if c.endswith(suffix))

    def _restore(self, tmp_path: Path, *extra: str) -> int:
        file = _backup_file(tmp_path)
        return main(["--compose", _COMPOSE, "restore", str(file), *extra], PredeployCheck())

    def test_paused_before_writers_stop_and_resumed_after_restore(self, tmp_path, docker):
        assert self._restore(tmp_path, "--force") == 0
        calls = docker.calls
        run = calls.index(docker.run_call())
        pause = self._index(calls, self._STOP)
        resume = self._index(calls, self._START)
        writers_stop = self._index(calls, f"stop {' '.join(WRITERS)}")
        writers_start = self._index(calls, f"start {' '.join(WRITERS)}")
        assert pause < writers_stop < run < writers_start
        assert run < resume
        assert any(c.endswith(f"ps --status running --quiet {SCHEDULER}") for c in calls)

    def test_resumed_after_a_failed_restore_with_writers_left_stopped(self, tmp_path, docker):
        docker.configure(run_exit=1)
        assert self._restore(tmp_path) == 1
        calls = docker.calls
        assert calls.index(docker.run_call()) < self._index(calls, self._START)
        assert not any(c.endswith(f"start {' '.join(WRITERS)}") for c in calls)

    def test_resumed_after_a_refused_restore(self, tmp_path, docker):
        docker.configure(run_exit=3)
        assert self._restore(tmp_path) == 3
        assert any(c.endswith(self._START) for c in docker.calls)

    def test_resumed_when_the_writers_cannot_be_stopped(self, tmp_path, docker):
        docker.configure(writers_stop_exit=4)
        assert self._restore(tmp_path) == 4
        assert not any(" run " in c for c in docker.calls)
        assert any(c.endswith(self._START) for c in docker.calls)

    def test_left_paused_when_the_restore_is_interrupted(
        self, tmp_path, docker, monkeypatch, capsys
    ):
        # Ctrl-C while the one-off restore container runs: the docker CLI is
        # gone but the container may not be, so resuming could overlap it.
        real_run = Compose.run

        def interrupted(self: Compose, *args: str) -> int:
            rc = real_run(self, *args)
            if args[0] == "run":
                raise KeyboardInterrupt
            return rc

        monkeypatch.setattr(Compose, "run", interrupted)
        with pytest.raises(KeyboardInterrupt):
            self._restore(tmp_path)
        calls = docker.calls
        assert any(" run " in c for c in calls), "the restore container was launched"
        assert not any(c.endswith(self._START) for c in calls)
        out = capsys.readouterr().out
        assert f"scheduled backups ({SCHEDULER}) left PAUSED" in out
        assert f"start {SCHEDULER}" in out

    @staticmethod
    def _interrupt_on(monkeypatch: pytest.MonkeyPatch, target: str, exc: BaseException) -> None:
        """Raise EXC from finalization step TARGET: 'check' or 'resume'."""
        if target == "check":

            def boom(name: str) -> list[str]:
                raise exc

            monkeypatch.setattr(selfhost_backup, "container_states", boom)
            return
        real_run = Compose.run

        def run(self: Compose, *args: str) -> int:
            if args == ("start", SCHEDULER):
                raise exc
            return real_run(self, *args)

        monkeypatch.setattr(Compose, "run", run)

    @pytest.mark.parametrize(
        ("target", "exc"),
        [
            ("check", KeyboardInterrupt()),
            ("resume", KeyboardInterrupt()),
            ("resume", OSError("docker vanished")),
        ],
    )
    def test_interrupted_finalization_still_prints_recovery(
        self, tmp_path, docker, monkeypatch, capsys, target, exc
    ):
        self._interrupt_on(monkeypatch, target, exc)
        with pytest.raises(type(exc)):
            self._restore(tmp_path)
        out = capsys.readouterr().out
        assert f"({SCHEDULER}) left PAUSED" in out
        assert "syn137-db-restore-" in out
        assert f"start {SCHEDULER}" in out
        self._assert_all_state_check_in(out)

    @staticmethod
    def _assert_all_state_check_in(out: str) -> None:
        """The printed check must see every state: plain `docker ps` hides
        `created`, and a created restore container can still start (#1813)."""
        check = re.search(r"Once `(docker ps [^`]*)`", out)
        assert check, out
        assert "--all" in check.group(1).split()
        assert re.search(r"name=\^/syn137-db-restore-[0-9a-f]{12}\$", check.group(1))

    def test_created_container_recovery_uses_an_all_state_check(
        self, tmp_path, docker, monkeypatch, capsys
    ):
        monkeypatch.setattr(selfhost_backup, "container_states", lambda _name: ["created"])
        assert self._restore(tmp_path) != 0
        out = capsys.readouterr().out
        assert f"({SCHEDULER}) left PAUSED" in out
        self._assert_all_state_check_in(out)

    def _container_checks(self, calls: list[str]) -> list[str]:
        return [c for c in calls if c.startswith("ps --all --filter name=")]

    def test_restore_container_has_a_unique_name_and_is_checked(self, tmp_path, docker):
        assert self._restore(tmp_path) == 0
        calls = docker.calls
        name = re.search(
            r" run --rm --no-TTY --name (syn137-db-restore-[0-9a-f]{12}) ",
            calls[calls.index(docker.run_call())],
        )
        assert name, "restore container is not uniquely named"
        checks = self._container_checks(calls)
        assert checks == [f"ps --all --filter name=^/{name.group(1)}$ --format {{{{.State}}}}"]
        assert calls.index(checks[0]) < self._index(calls, self._START)

    def test_names_differ_between_restores(self, tmp_path, docker):
        assert self._restore(tmp_path) == 0
        assert self._restore(tmp_path) == 0
        names = {c.split("--name ")[1].split()[0] for c in docker.calls if " run " in c}
        assert len(names) == 2

    @pytest.mark.parametrize("state", ["running", "created", "restarting", "paused", "weird"])
    @pytest.mark.parametrize("run_exit", [1, 3])
    def test_left_paused_while_the_restore_container_is_not_over(
        self, tmp_path, docker, capsys, run_exit, state
    ):
        # Attach lost (1): the CLI exits, the container may not, or may not
        # even have started yet ("created"). Unknown states count as live.
        docker.configure(run_exit=run_exit, restore_container_state=state)
        assert self._restore(tmp_path) == run_exit
        assert not any(c.endswith(self._START) for c in docker.calls)
        out = capsys.readouterr().out
        assert f"is {state}" in out
        assert f"({SCHEDULER}) left PAUSED" in out
        assert f"start {SCHEDULER}" in out

    def test_live_container_after_a_successful_exit_fails_the_command(self, tmp_path, docker):
        docker.configure(restore_container_state="created")
        assert self._restore(tmp_path) == 1
        assert not any(c.endswith(self._START) for c in docker.calls)

    @pytest.mark.parametrize("state", ["exited", "dead", "removing"])
    def test_resumed_when_the_container_is_over(self, tmp_path, docker, state):
        docker.configure(run_exit=1, restore_container_state=state)
        assert self._restore(tmp_path) == 1
        assert any(c.endswith(self._START) for c in docker.calls)

    @pytest.mark.parametrize("run_exit", [137, 143, 130, -9])
    def test_left_paused_when_the_cli_was_signal_killed(
        self, tmp_path, docker, monkeypatch, capsys, run_exit
    ):
        # --rm makes a finished container vanish, so "no container" proves
        # nothing once the CLI was killed: it may have died before the start.
        if run_exit < 0:
            # subprocess reports death by signal N as -N; a shell cannot exit so.
            real_run = Compose.run

            def negative(self: Compose, *args: str) -> int:
                rc = real_run(self, *args)
                return run_exit if args[0] == "run" else rc

            monkeypatch.setattr(Compose, "run", negative)
        else:
            docker.configure(run_exit=run_exit)
        rc = self._restore(tmp_path)
        assert rc == run_exit
        assert not any(c.endswith(self._START) for c in docker.calls)
        assert not self._container_checks(docker.calls)
        out = capsys.readouterr().out
        assert "restore CLI was killed" in out
        assert f"start {SCHEDULER}" in out

    def test_left_paused_when_the_container_check_fails(self, tmp_path, docker, capsys):
        docker.configure(run_exit=1, container_check_exit=1)
        assert self._restore(tmp_path) == 1
        assert not any(c.endswith(self._START) for c in docker.calls)
        assert "Could not check whether" in capsys.readouterr().out

    def test_failed_container_check_after_success_fails_the_command(self, tmp_path, docker):
        docker.configure(container_check_exit=1)
        assert self._restore(tmp_path) == 1
        assert not any(c.endswith(self._START) for c in docker.calls)

    @pytest.mark.parametrize("run_exit", [0, 1, 3])
    def test_resumed_after_a_normal_exit_with_no_container(self, tmp_path, docker, run_exit):
        docker.configure(run_exit=run_exit)
        assert self._restore(tmp_path) == run_exit
        assert any(c.endswith(self._START) for c in docker.calls)

    def test_not_started_when_it_was_not_running(self, tmp_path, docker):
        docker.configure(scheduler_running=False)
        assert self._restore(tmp_path) == 0
        assert not any(c.endswith(self._START) for c in docker.calls)

    def test_unknown_scheduler_state_changes_nothing(self, tmp_path, docker, capsys):
        docker.configure(ps_exit=1)
        assert self._restore(tmp_path) == 1
        assert not any(" stop " in c or " run " in c for c in docker.calls)
        assert f"Could not tell whether {SCHEDULER} is running" in capsys.readouterr().out

    def test_scheduler_that_will_not_stop_blocks_the_restore(self, tmp_path, docker, capsys):
        docker.configure(scheduler_stop_exit=6)
        assert self._restore(tmp_path) == 6
        calls = docker.calls
        assert not any(" run " in c for c in calls)
        assert not any(c.endswith(f"stop {' '.join(WRITERS)}") for c in calls)
        assert "nothing was restored" in capsys.readouterr().out

    def test_failed_resume_is_reported_and_fails_the_command(self, tmp_path, docker, capsys):
        docker.configure(scheduler_start_exit=7)
        assert self._restore(tmp_path) == 7
        out = capsys.readouterr().out
        assert "scheduled backups are OFF" in out
        assert f"start {SCHEDULER}" in out

    def test_failed_resume_keeps_the_restore_failure_code(self, tmp_path, docker):
        docker.configure(run_exit=1, scheduler_start_exit=7)
        assert self._restore(tmp_path) == 1


class TestArguments:
    def test_leading_dash_file_name_is_a_file_not_an_option(self, tmp_path, docker, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "-backup.dump").write_text("x")
        check = PredeployCheck()
        assert main(["--compose", _COMPOSE, "restore", "--", "-backup.dump", "--force"], check) == 0
        assert check.args == ["--force"]
        assert docker.run_call().endswith("db-backup restore /restore/-backup.dump --force")

    def test_identity_keeps_significant_whitespace(self, tmp_path, docker):
        path = docker.bin_dir / "docker"
        path.write_text(
            path.read_text()
            .replace("echo container_user", "printf '%s\\n' ' spaced user'")
            .replace("echo container_db", "printf '%s\\n' 'db '")
        )
        assert main(["--compose", _COMPOSE, "backup"]) == 0
        assert "-e PGUSER= spaced user -e PGDATABASE=db  db-backup" in docker.run_call()


class TestWritersMatchTheRunbook:
    def test_restore_stops_the_writers_the_upgrade_runbook_stops(self):
        runbook = (_ROOT / "docs" / "deployment" / "timescaledb-2.29-upgrade.md").read_text()
        stopped = re.search(r'docker compose -f "\$CF" stop ([a-z -]+)\n', runbook)
        assert stopped
        assert set(WRITERS) == set(stopped.group(1).split())


class TestRecipesOnlyCallTheProgram:
    """The owner's rule: no logic in the justfile; it calls the tested program."""

    @staticmethod
    def _recipe(name: str) -> list[str]:
        text = (_ROOT / "justfile").read_text()
        match = re.search(rf"^{name}\b.*?:\n((?:    .*\n)+)", text, re.MULTILINE)
        assert match, f"no {name} recipe"
        return [line.strip() for line in match.group(1).splitlines()]

    @pytest.mark.parametrize(
        ("recipe", "call"),
        [
            ("selfhost-backup", "backup"),
            ("selfhost-restore", 'restore -- "$@"'),
        ],
    )
    def test_recipe_is_env_then_one_call(self, recipe, call):
        assert self._recipe(recipe) == [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            "source infra/scripts/selfhost-env.sh",
            "exec uv run python infra/scripts/selfhost_backup.py"
            f' --compose "{{{{compose_selfhost}}}}" {call}',
        ]

    @pytest.mark.skipif(shutil.which("just") is None, reason="just is not installed")
    def test_restore_file_name_reaches_the_program_as_data(self, tmp_path):
        sentinel = tmp_path / "substituted"
        missing = tmp_path / f"literal-$(touch {sentinel}).dump"
        result = subprocess.run(
            ["just", "selfhost-restore", str(missing)],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode != 0
        assert f"No such backup: {missing}" in result.stdout
        assert not sentinel.exists(), "the file name was run as a command"


class TestPublishedCompose:
    """The published install has no db-backup, so no handoff to it either."""

    def test_timescaledb_keeps_the_base_healthcheck_and_no_repo_mounts(self):
        published = yaml.safe_load(
            (_ROOT / "docker" / "docker-compose.syntropic137.yaml").read_text()
        )
        base = yaml.safe_load((_ROOT / "docker" / "docker-compose.yaml").read_text())
        database = published["services"]["timescaledb"]
        assert (
            database["healthcheck"]["test"]
            == base["services"]["timescaledb"]["healthcheck"]["test"]
        )
        assert not [v for v in database["volumes"] if "db_identity" in v or "db-backup" in v]
        assert "db_identity" not in published["volumes"]
        assert "db-backup" not in published["services"]
