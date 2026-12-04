#!/usr/bin/env python3
"""Host side of ``just selfhost-backup`` and ``just selfhost-restore``.

The backup itself (dump, verify, prune, restore into a staging database and
swap) is ``docker/db-backup/syn-db-backup.sh``, which runs inside the
``db-backup`` service. This program is what runs on the host around it:

``backup``
    Run the same ``backup`` command the scheduled service runs, as the
    database identity the running ``timescaledb`` container reports, and print
    host paths instead of container paths.

``restore FILE [ARGS...]``
    Refuse while executions are in flight (``predeploy_check.py ARGS``; a
    restore discards running executions too), pause the scheduled backup,
    stop the writers, restore FILE, and start the writers again unless the
    restore itself failed. The scheduled backup is resumed, if it was running
    before, only when the restore CLI exited normally (not signal-killed) AND
    no container with the restore's unique name is in a non-terminal state
    (#1813). Interrupted, killed, live, or unknown: it stays paused (exit 1
    if the restore itself succeeded) and the recovery command is printed.

The database's identity (user and database name, never the password) comes
from the running container, not from ``infra/.env``, which can have changed
since the container was created. FILE and ARGS only ever travel as argv, so a
file name is data, never shell.

Exit codes: whatever the step that failed returned; 1 when timescaledb is not
running, FILE does not exist, or whether db-backup is running cannot be
read; 3 when the script refused a populated database
without ``--force`` (the writers are started again, nothing changed).
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

#: The services that write to the database. The same set
#: docs/deployment/timescaledb-2.29-upgrade.md stops before its backup,
#: because they reconnect and write the moment Postgres is reachable.
WRITERS: tuple[str, ...] = ("api", "collector", "event-store", "gateway")

#: The service that runs scheduled backups. Paused (stopped) for the whole
#: restore so it cannot dump, or prune around, a database mid-swap (#1813).
#: The restore itself and its ``--force`` pre-backup run in one-off
#: ``compose run`` containers of the same service, which stopping it does not
#: touch.
SCHEDULER = "db-backup"

#: Where the db-backup service mounts BACKUP_DIR, and BACKUP_DIR's default.
CONTAINER_BACKUP_DIR = "/backups"
DEFAULT_BACKUP_DIR = "/var/backups/syn"

#: syn-db-backup.sh's exit code for "populated database, no --force": nothing
#: was changed, so the writers go back up.
EXIT_REFUSED_UNCHANGED = 3

FORCE = "--force"
_PREDEPLOY_CHECK = Path(__file__).resolve().parent / "predeploy_check.py"


class TimescaleNotRunningError(Exception):
    """The timescaledb container could not report its identity."""


@dataclass(frozen=True)
class DbIdentity:
    """The user and database the running timescaledb container was created with."""

    user: str
    database: str

    def env_args(self) -> list[str]:
        return ["-e", f"PGUSER={self.user}", "-e", f"PGDATABASE={self.database}"]


@dataclass(frozen=True)
class Compose:
    """``docker compose`` with the selfhost files, as the justfile spells it."""

    prefix: tuple[str, ...]

    def argv(self, *args: str) -> list[str]:
        return [*self.prefix, *args]

    def run(self, *args: str) -> int:
        return subprocess.run(self.argv(*args), check=False).returncode

    def is_running(self, service: str) -> bool:
        """Whether SERVICE has a running container; raises CalledProcessError."""
        return bool(self.output("ps", "--status", "running", "--quiet", service).strip())

    def output(self, *args: str) -> str:
        """stdout of a command that must succeed; raises CalledProcessError."""
        return subprocess.run(
            self.argv(*args), check=True, stdout=subprocess.PIPE, text=True
        ).stdout.rstrip("\n")


def db_identity(compose: Compose) -> DbIdentity:
    """Read only POSTGRES_USER and POSTGRES_DB from the running container."""
    try:
        user = compose.output("exec", "-T", "timescaledb", "printenv", "POSTGRES_USER")
        database = compose.output("exec", "-T", "timescaledb", "printenv", "POSTGRES_DB")
    except subprocess.CalledProcessError as exc:
        raise TimescaleNotRunningError from exc
    if not user or not database:
        raise TimescaleNotRunningError
    return DbIdentity(user=user, database=database)


def host_path_line(line: str, backup_dir: str) -> str:
    """Rewrite the container's /backups/ paths to where they are on the host."""
    return line.replace(f"{CONTAINER_BACKUP_DIR}/", f"{backup_dir.rstrip('/')}/")


def backup(compose: Compose, backup_dir: str) -> int:
    identity = db_identity(compose)
    argv = compose.argv(
        "run", "--rm", "--no-TTY", *identity.env_args(), "db-backup", "backup", CONTAINER_BACKUP_DIR
    )
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) as proc:
        assert proc.stdout is not None  # stdout=PIPE
        for line in proc.stdout:
            sys.stdout.write(host_path_line(line, backup_dir))
            sys.stdout.flush()
    return proc.returncode


def run_predeploy_check(args: Sequence[str]) -> int:
    return subprocess.run([sys.executable, str(_PREDEPLOY_CHECK), *args], check=False).returncode


def restore(
    compose: Compose,
    file: str,
    args: Sequence[str],
    predeploy_check: Callable[[Sequence[str]], int] = run_predeploy_check,
) -> int:
    given = Path(file)
    if not given.is_file():
        print(f"❌ No such backup: {file}")
        return 1
    rc = predeploy_check(args)
    if rc != 0:
        return rc

    identity = db_identity(compose)
    try:
        scheduler_was_running = compose.is_running(SCHEDULER)
    except subprocess.CalledProcessError:
        print(f"❌ Could not tell whether {SCHEDULER} is running; nothing was changed")
        return 1

    container = restore_container_name()
    print(f"Pausing scheduled backups: {SCHEDULER}", flush=True)
    try:
        rc = compose.run("stop", SCHEDULER)
        if rc != 0:
            print(f"❌ Could not stop {SCHEDULER}; nothing was restored")
            outcome = RestoreOutcome(rc=rc, cli_rc=None)
        else:
            outcome = _restore_with_scheduler_paused(compose, identity, given, args, container)
        if not scheduler_was_running:
            return outcome.rc
        return _resume_scheduler(compose, container, outcome)
    except BaseException:
        # Interrupted (Ctrl-C) or crashed anywhere, finalization included: the
        # one-off restore container may outlive the docker CLI, and a restart
        # may or may not have happened. Always say how to recover.
        if scheduler_was_running:
            _print_left_paused(compose, container, "Restore interrupted")
        raise


@dataclass(frozen=True)
class RestoreOutcome:
    """The command's exit code, and the restore CLI's own (None if never launched)."""

    rc: int
    cli_rc: int | None


#: Container states a restore cannot leave on its own: it may still run.
#: Anything else docker reports (exited, dead, removing) is over.
_TERMINAL_STATES = frozenset({"exited", "dead", "removing"})


def cli_died_abnormally(cli_rc: int) -> bool:
    """Killed by a signal: negative (Python) or 128+N (a shell's convention)."""
    return cli_rc < 0 or cli_rc >= 128


def _resume_scheduler(compose: Compose, container: str, outcome: RestoreOutcome) -> int:
    """Start SCHEDULER again only if the restore container is provably over."""
    rc = outcome.rc
    # With --rm a finished container vanishes, so "no container" proves
    # nothing when the CLI was killed: it may have died before the start.
    if outcome.cli_rc is not None and cli_died_abnormally(outcome.cli_rc):
        why = f"The restore CLI was killed (exit {outcome.cli_rc})"
        _print_left_paused(compose, container, why)
        return rc or 1
    try:
        states = container_states(container)
    except (subprocess.CalledProcessError, OSError):
        _print_left_paused(compose, container, f"Could not check whether {container} still runs")
        return rc or 1
    live = [s for s in states if s not in _TERMINAL_STATES]
    if live:
        _print_left_paused(compose, container, f"Restore container {container} is {live[0]}")
        return rc or 1
    print(f"Resuming scheduled backups: {SCHEDULER}", flush=True)
    resume_rc = compose.run("start", SCHEDULER)
    if resume_rc != 0:
        print(f"⚠️  Could not restart {SCHEDULER}; scheduled backups are OFF until:")
        print(f"   {shlex.join(compose.argv('start', SCHEDULER))}")
        rc = rc or resume_rc
    return rc


def restore_container_name() -> str:
    """A name no other container has, so the restore can be found after the CLI is gone."""
    return f"syn137-db-restore-{uuid.uuid4().hex[:12]}"


def container_states(name: str) -> list[str]:
    """The state of every container named exactly NAME, in any state; raises if docker cannot say."""
    out = subprocess.run(
        ["docker", "ps", "--all", "--filter", f"name=^/{name}$", "--format", "{{.State}}"],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout
    return [line.strip().lower() for line in out.splitlines() if line.strip()]


def _print_left_paused(compose: Compose, container: str, why: str) -> None:
    print(f"⚠️  {why}; scheduled backups ({SCHEDULER}) left PAUSED.")
    # --all: plain `docker ps` hides `created`, and a created restore can still start.
    check = ["docker", "ps", "--all", "--filter", f"name=^/{container}$", "--format", "{{.State}}"]
    print(f"   Once `{shlex.join(check)}` prints nothing, exited or dead")
    print("   (`created` can still start: keep waiting), resume with:")
    print(f"   {shlex.join(compose.argv('start', SCHEDULER))}")


def _restore_with_scheduler_paused(
    compose: Compose, identity: DbIdentity, given: Path, args: Sequence[str], container: str
) -> RestoreOutcome:
    directory = given.parent.resolve()
    name = given.name
    force = [FORCE] if FORCE in args else []
    writers = " ".join(WRITERS)
    print(f"Stopping writers: {writers}", flush=True)
    rc = compose.run("stop", *WRITERS)
    if rc != 0:
        return RestoreOutcome(rc=rc, cli_rc=None)

    cli_rc = compose.run(
        "run",
        "--rm",
        "--no-TTY",
        "--name",
        container,
        *identity.env_args(),
        "-v",
        f"{directory}:/restore:ro",
        "db-backup",
        "restore",
        f"/restore/{name}",
        *force,
    )
    if cli_rc not in (0, EXIT_REFUSED_UNCHANGED):
        print(
            f"❌ Restore failed (exit {cli_rc}); the database was not replaced. Writers left STOPPED:"
        )
        print(f"   {shlex.join(compose.argv('start', *WRITERS))}")
        return RestoreOutcome(rc=cli_rc, cli_rc=cli_rc)

    print(f"Starting writers: {writers}", flush=True)
    start_rc = compose.run("start", *WRITERS)
    if start_rc != 0:
        return RestoreOutcome(rc=start_rc, cli_rc=cli_rc)
    if cli_rc == 0:
        # The restore paused admission inside the restored data, so the API
        # comes up refusing new starts and re-offers no queued work (#1387).
        print(
            "⏸️  Execution admission is PAUSED: queued and paused work from the backup will not start."
        )
        print(
            "   Review it, then resume with PUT /api/v1/maintenance "
            '{"active": false, "reason": "", "actor": "<you>"}'
        )
    return RestoreOutcome(rc=cli_rc, cli_rc=cli_rc)


def main(
    argv: Sequence[str] | None = None,
    predeploy_check: Callable[[Sequence[str]], int] = run_predeploy_check,
) -> int:
    parser = argparse.ArgumentParser(
        description="Host side of just selfhost-backup and selfhost-restore."
    )
    parser.add_argument(
        "--compose", required=True, help="the docker compose command, e.g. the justfile's"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("backup")
    restore_parser = sub.add_parser("restore")
    restore_parser.add_argument("file")
    restore_parser.add_argument("args", nargs=argparse.REMAINDER)
    ns = parser.parse_args(argv)

    command: str = ns.command
    compose = Compose(prefix=tuple(shlex.split(str(ns.compose))))
    try:
        if command == "backup":
            return backup(compose, os.environ.get("BACKUP_DIR") or DEFAULT_BACKUP_DIR)
        rest: list[str] = [str(a) for a in ns.args]
        return restore(compose, str(ns.file), rest, predeploy_check)
    except TimescaleNotRunningError:
        print("❌ timescaledb is not running")
        return 1


if __name__ == "__main__":
    sys.exit(main())
