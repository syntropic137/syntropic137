#!/usr/bin/env python3
"""Container E2E: the dreamship-container-validate `validate` phase, run for real.

What is real here:
- the pinned default workspace image (PINNED_DIGESTS[TOOLCHAIN]),
- the production hardening (SecurityConfig.production().to_docker_run_args()),
  with the phase's declared resources (memory, pids) applied on top,
- the phase's commands, parsed from workflows/dreamship/container-validate/workflow.yaml
  through WorkflowDefinition and run in order under a single monotonic phase deadline
  with the ADR-078 stop-on-failure rule,
- the AweHelm build service (bs-coord on the tailnet, address from --coordinator
  or BS_COORD_ADDR / BS_COORDINATOR; --place not-tower),
- DreamShip (AweHelm/dream-ship-os) at a pinned 40-hex SHA on origin.

Then a cancel probe: a second bs job at `--ds-sha` is started and SIGTERMed once
it is queued; full PASS requires an identified job, 0 bs processes left,
`remote_cancel == "cancelled"`, verified `"cancelled"` remote state, and
confirmed container removal.

usage:
  BS_COORD_ADDR=<host:port> uv run python scripts/e2e_dreamship_container_validation.py \\
      --bs-binary <linux bs for the docker arch> --ds-repo <dream-ship-os clone> \\
      --ds-sha <40-hex on origin> --evidence <dir> --workdir <dir> \\
      [--coordinator <host:port or url>] [--token-file ~/.config/bs/token]
exit 0 only if the phase passed, cancel probe verified remote cancellation, and
container removal is confirmed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final

from agentic_isolation.config import SecurityConfig

from syn_domain.contexts.orchestration._shared.workflow_definition import WorkflowDefinition
from syn_shared.settings.workspace_images import WorkspaceImageProvider, workspace_image_ref

if TYPE_CHECKING:
    from syn_domain.contexts.orchestration._shared.command_phase import CommandStep

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
WORKFLOW_DIR: Final = REPO_ROOT / "workflows" / "dreamship" / "container-validate"
DS_REMOTE: Final = "https://github.com/AweHelm/dream-ship-os.git"
_SHA40: Final = re.compile(r"[0-9a-f]{40}")
_PID_RE: Final = re.compile(r"^[1-9][0-9]{0,9}$")
_JOB_ID_RE: Final = re.compile(r"\bjob ([0-9a-f]{32})\b")


@dataclass
class StepRun:
    name: str
    exit_code: int | None
    duration_s: float
    outcome: str


@dataclass
class CancelProbe:
    job_id: str | None = None
    step_exit: int | None = None
    step_status: str | None = None
    survivors: int | None = None
    remote_cancel: str | None = None
    bs_processes_left: int | None = None
    remote_state: str | None = None
    passed: bool = False


@dataclass
class Report:
    image: str
    ds_sha: str
    execution_id: str = ""
    steps: list[StepRun] = field(default_factory=list)
    phase_passed: bool = False
    site_built: bool = False
    validation_passed: bool = False
    container_removed: bool = False
    cancel: CancelProbe = field(default_factory=CancelProbe)
    passed: bool = False


def sh(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)  # type: ignore[call-overload]


def normalize_coordinator(raw: str | None) -> str:
    """Validate and return a coordinator base URL (http:// or https://, no path/query)."""
    value = (raw or "").strip()
    if not value:
        raise ValueError(
            "coordinator address is required (--coordinator or BS_COORD_ADDR / BS_COORDINATOR)"
        )
    if any(ch.isspace() for ch in value):
        raise ValueError(f"coordinator address must not contain whitespace: {value!r}")
    candidate = value if "://" in value else f"http://{value}"
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"unsupported coordinator scheme: {parsed.scheme!r}")
    if not parsed.hostname or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError(f"coordinator must be host[:port] or http(s)://host[:port]: {value!r}")
    if parsed.username or parsed.password:
        raise ValueError("coordinator URL must not embed credentials")
    return f"{parsed.scheme}://{parsed.netloc}"


def validate_sha40(sha: str) -> str:
    cleaned = sha.strip()
    if not _SHA40.fullmatch(cleaned):
        raise ValueError(f"--ds-sha must be a 40-char lowercase hex commit SHA, got {sha!r}")
    return cleaned


def effective_step_timeout(step_timeout: int | None, phase_deadline: float, now: float) -> float:
    """Return remaining seconds allowed for this step, or <= 0 if phase deadline elapsed."""
    remaining = phase_deadline - now
    if remaining <= 0:
        return 0.0
    return min(float(step_timeout or 3600), remaining)


def prepare_checkout(ds_repo: Path, sha: str, dest: Path) -> str:
    """Create a shallow checkout at pinned `sha` whose origin points at GitHub."""
    dest.mkdir(parents=True)
    sh(["git", "init", "-q", str(dest)])
    sh(["git", "-C", str(dest), "fetch", "-q", "--depth", "1", f"file://{ds_repo}", sha])
    sh(["git", "-C", str(dest), "checkout", "-q", "-B", "syn/validate-e2e", sha])
    sh(["git", "-C", str(dest), "remote", "add", "origin", DS_REMOTE])
    sh(["git", "-C", str(dest), "update-ref", "refs/remotes/origin/main", sha])
    return sh(["git", "-C", str(dest), "rev-parse", "HEAD"]).stdout.strip()


def stage_tools(workspace: Path, bs_binary: Path) -> None:
    tools = workspace / ".tools"
    shutil.copytree(
        WORKFLOW_DIR / "tools", tools, ignore=shutil.ignore_patterns("tests", "__pycache__")
    )
    shutil.copy2(bs_binary, tools / "bs")
    (tools / "bs").chmod(0o755)


def start_container(
    name: str,
    image: str,
    workspace: Path,
    coordinator_url: str,
    memory_mb: int,
    pids: int,
) -> None:
    hardening = [
        a
        for a in SecurityConfig.production(codex_sandbox=True).to_docker_run_args()
        if not a.startswith("--pids-limit")
    ]
    sh(
        [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--user",
            "1000:1000",
            *hardening,
            f"--pids-limit={pids}",
            f"--memory={memory_mb}m",
            "--cpus=4",
            "-v",
            f"{workspace}:/workspace",
            "-e",
            f"BS_COORDINATOR={coordinator_url}",
            "-e",
            "BS_TOKEN_FILE=/home/agent/.config/bs/token",
            "-e",
            f"SYN_EXECUTION_ID={name}",
            image,
            "sleep",
            "infinity",
        ],
    )


def install_token(name: str, token_file: Path) -> None:
    """Write caller token into tmpfs home only; never echoed, never on disk in /workspace."""
    with token_file.open("rb") as src:
        subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                name,
                "sh",
                "-c",
                "umask 077; mkdir -p /home/agent/.config/bs && cat > /home/agent/.config/bs/token",
            ],
            stdin=src,
            check=True,
        )


def signal_container_process(
    name: str,
    pid_file: Path,
    client: subprocess.Popen[bytes] | subprocess.Popen[str],
    grace_s: float = 15.0,
) -> None:
    """Signal the in-container process before terminating the docker exec client."""
    pid = pid_file.read_text().strip() if pid_file.exists() else ""
    if _PID_RE.fullmatch(pid):
        subprocess.run(
            ["docker", "exec", name, "kill", "-TERM", pid],
            capture_output=True,
            timeout=15,
            check=False,
        )
        try:
            client.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            subprocess.run(
                ["docker", "exec", name, "kill", "-KILL", pid],
                capture_output=True,
                timeout=15,
                check=False,
            )
    if client.poll() is None:
        client.terminate()
        try:
            client.wait(timeout=10)
        except subprocess.TimeoutExpired:
            client.kill()
            client.wait(timeout=10)


def remove_container(name: str) -> bool:
    """Force-remove container and confirm absence via `docker ps` (fail closed on daemon errors)."""
    try:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30, check=False)
        listed = subprocess.run(
            ["docker", "ps", "-a", "--filter", f"name=^/{name}$", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return listed.returncode == 0 and name not in listed.stdout.splitlines()


def run_step(
    name: str,
    workspace: Path,
    step: CommandStep,
    logs: Path,
    phase_deadline: float,
) -> StepRun:
    started = time.monotonic()
    timeout = effective_step_timeout(step.timeout_seconds, phase_deadline, started)
    if timeout <= 0:
        return StepRun(step.name, None, 0.0, "phase_deadline_exceeded")
    pid_file = workspace / ".active-step.pid"
    pid_file.unlink(missing_ok=True)
    wrapped = f"echo $$ > /workspace/.active-step.pid && {step.run}"
    with (logs / f"{step.name}.log").open("w") as log:
        proc = subprocess.Popen(
            ["docker", "exec", "-w", "/workspace", name, "sh", "-c", wrapped],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            code: int | None = proc.wait(timeout=timeout)
            outcome = "passed" if code == 0 else "failed"
        except subprocess.TimeoutExpired:
            signal_container_process(name, pid_file, proc)
            code, outcome = None, "timed_out"
        except BaseException:
            signal_container_process(name, pid_file, proc)
            raise
    return StepRun(step.name, code, round(time.monotonic() - started, 1), outcome)


def evaluate_cancel_probe(probe: CancelProbe) -> bool:
    """Fail-closed pass rule: requires job_id, zero survivors, and verified cancelled remote state."""
    return bool(
        probe.job_id
        and probe.step_status == "cancelled"
        and probe.survivors == 0
        and probe.bs_processes_left == 0
        and probe.remote_cancel == "cancelled"
        and probe.remote_state is not None
        and probe.remote_state.startswith("cancelled:")
    )


def cancel_remote_job(coordinator_url: str, job_id: str, token_file: Path) -> None:
    try:
        token = token_file.read_text().strip()
        req = urllib.request.Request(
            f"{coordinator_url}/v1/jobs/{urllib.parse.quote(job_id, safe='')}",
            method="DELETE",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=15):
            pass
    except (urllib.error.URLError, TimeoutError, OSError):
        pass


def cancel_remote_run(coordinator_url: str, run_tag: str, token_file: Path) -> None:
    try:
        token = token_file.read_text().strip()
        req = urllib.request.Request(
            f"{coordinator_url}/v1/jobs",
            method="DELETE",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Syn-Run": run_tag,
            },
        )
        with urllib.request.urlopen(req, timeout=15):
            pass
    except (urllib.error.URLError, TimeoutError, OSError):
        pass


def _scraped_job_id(workspace: Path) -> str | None:
    result_path = workspace / "artifacts" / "cancel-probe" / "bs-result.json"
    if result_path.exists():
        try:
            jid = json.loads(result_path.read_text()).get("job_id")
            if isinstance(jid, str) and jid:
                return jid
        except (OSError, json.JSONDecodeError):
            pass
    log_path = workspace / "artifacts" / "cancel-probe" / "bs.log"
    if log_path.exists():
        match = _JOB_ID_RE.search(log_path.read_text(errors="replace"))
        if match is not None:
            return match.group(1)
    return None


def cancel_probe(
    name: str,
    workspace: Path,
    ds_sha: str,
    coordinator_url: str,
    token_file: Path,
    wait_queued_s: float = 300.0,
) -> CancelProbe:
    probe = CancelProbe()
    out = "/workspace/artifacts/cancel-probe"
    pid_file = workspace / ".cancel-probe.pid"
    pid_file.unlink(missing_ok=True)
    cmd = (
        f"cd /workspace/repos/dream-ship-os && echo $$ > /workspace/.cancel-probe.pid && "
        f"BS_BIN=/workspace/.tools/bs exec python3 /workspace/.tools/bs_step.py --label cancel-probe "
        f"--timeout 1800 --grace 5 --out {out} "
        f"-- remote test AweHelm/dream-ship-os@{ds_sha} dream-ship-log-safe"
    )
    client = subprocess.Popen(
        ["docker", "exec", name, "sh", "-c", cmd],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    completed_cleanly = False
    try:
        log = workspace / "artifacts" / "cancel-probe" / "bs.log"
        end = time.monotonic() + wait_queued_s
        queued = False
        while time.monotonic() < end:
            if log.exists() and "queued" in log.read_text(errors="replace"):
                queued = True
                break
            if client.poll() is not None:
                break
            time.sleep(0.5)
        if not queued or not pid_file.exists():
            return probe
        pid = pid_file.read_text().strip()
        if not _PID_RE.fullmatch(pid):
            return probe
        sh(["docker", "exec", name, "kill", "-TERM", pid])
        client.wait(timeout=120)
        probe.step_exit = client.returncode
        completed_cleanly = True
    except (subprocess.SubprocessError, OSError):
        return probe
    finally:
        if client.poll() is None:
            signal_container_process(name, pid_file, client)
        if not completed_cleanly:
            jid = _scraped_job_id(workspace)
            if jid:
                cancel_remote_job(coordinator_url, jid, token_file)
            cancel_remote_run(coordinator_url, f"syn:{name}", token_file)

    result_path = workspace / "artifacts" / "cancel-probe" / "bs-result.json"
    if not result_path.exists():
        return probe
    result = json.loads(result_path.read_text())
    probe.job_id = result.get("job_id")
    probe.step_status = result.get("status")
    cleanup = result.get("cleanup") or {}
    probe.survivors = cleanup.get("survivors")
    probe.remote_cancel = cleanup.get("remote_cancel")
    ps = sh(["docker", "exec", name, "ps", "-eo", "comm="]).stdout.split()
    probe.bs_processes_left = sum(1 for c in ps if c == "bs")
    if probe.job_id:
        if probe.remote_cancel != "cancelled":
            cancel_remote_job(coordinator_url, probe.job_id, token_file)
        probe.remote_state = remote_state(coordinator_url, probe.job_id, token_file)
    probe.passed = evaluate_cancel_probe(probe)
    return probe


def remote_state(coordinator_url: str, job_id: str, token_file: Path) -> str:
    try:
        token = token_file.read_text().strip()
        req = urllib.request.Request(
            f"{coordinator_url}/v1/jobs/{urllib.parse.quote(job_id, safe='')}",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read())
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return f"error:{exc}"[:200]
    return f"{body.get('state')}:{body.get('detail') or ''}"[:200]


def _install_signal_handlers() -> None:
    def _raise_interrupt(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _raise_interrupt)
    signal.signal(signal.SIGINT, _raise_interrupt)


def main() -> int:
    _install_signal_handlers()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--bs-binary", type=Path, required=True)
    p.add_argument("--ds-repo", type=Path, required=True)
    p.add_argument("--ds-sha", required=True)
    p.add_argument("--evidence", type=Path, required=True, help="artifacts + report land here")
    p.add_argument(
        "--workdir", type=Path, required=True, help="the bind-mounted /workspace (large)"
    )
    p.add_argument(
        "--coordinator",
        default=os.environ.get("BS_COORD_ADDR") or os.environ.get("BS_COORDINATOR"),
        help="bs-coord address (host:port or http(s)://host:port); defaults to BS_COORD_ADDR / BS_COORDINATOR",
    )
    p.add_argument("--token-file", type=Path, default=Path.home() / ".config" / "bs" / "token")
    p.add_argument("--skip-cancel", action="store_true")
    ns = p.parse_args()

    try:
        ds_sha = validate_sha40(ns.ds_sha)
        coordinator_url = normalize_coordinator(ns.coordinator)
    except ValueError as exc:
        print(f"e2e: {exc}", file=sys.stderr)
        return 2
    if not ns.bs_binary.is_file():
        print(f"e2e: --bs-binary not found: {ns.bs_binary}", file=sys.stderr)
        return 2
    if not ns.token_file.is_file():
        print(f"e2e: --token-file not found: {ns.token_file}", file=sys.stderr)
        return 2

    workflow = WorkflowDefinition.from_file(WORKFLOW_DIR / "workflow.yaml")
    validate = next(ph for ph in workflow.get_domain_phases() if ph.phase_id == "validate")
    image = workspace_image_ref(WorkspaceImageProvider.TOOLCHAIN)
    name = f"syn-e2e-dsval-{uuid.uuid4().hex[:8]}"
    evidence: Path = ns.evidence
    workspace: Path = ns.workdir / name
    logs = evidence / "steps"
    logs.mkdir(parents=True)
    report = Report(image=image, ds_sha=ds_sha, execution_id=name)
    prepare_checkout(ns.ds_repo, ds_sha, workspace / "repos" / "dream-ship-os")
    stage_tools(workspace, ns.bs_binary)
    (workspace / "artifacts" / "output").mkdir(parents=True)
    phase_deadline = time.monotonic() + (validate.timeout_seconds or 3600)
    try:
        start_container(
            name,
            image,
            workspace,
            coordinator_url,
            validate.resources.memory_mb or 4096,
            validate.resources.pids_limit or 256,
        )
        install_token(name, ns.token_file)
        for step in validate.commands:
            run = run_step(name, workspace, step, logs, phase_deadline)
            report.steps.append(run)
            print(f"step {run.name}: {run.outcome} ({run.duration_s}s)", flush=True)
            if run.outcome != "passed" and not step.allow_failure:
                break
        report.phase_passed = len(report.steps) == len(validate.commands) and all(
            s.outcome == "passed" for s in report.steps
        )
        built = (
            workspace / "repos/dream-ship-os/ws_apps/awehelm-site/dist/site/dreamship/index.html"
        )
        report.site_built = built.exists()
        vf = workspace / "artifacts" / "output" / "validation.json"
        if vf.exists():
            report.validation_passed = bool(json.loads(vf.read_text()).get("passed"))
        if not ns.skip_cancel:
            report.cancel = cancel_probe(name, workspace, ds_sha, coordinator_url, ns.token_file)
            print(f"cancel probe: {asdict(report.cancel)}", flush=True)
    finally:
        try:
            cancel_remote_run(coordinator_url, f"syn:{name}", ns.token_file)
        finally:
            report.container_removed = remove_container(name)
        if (workspace / "artifacts").exists():
            shutil.copytree(workspace / "artifacts", evidence / "artifacts", dirs_exist_ok=True)
    report.passed = (
        report.phase_passed
        and report.site_built
        and report.validation_passed
        and report.container_removed
        and (ns.skip_cancel or report.cancel.passed)
    )
    (evidence / "e2e-report.json").write_text(json.dumps(asdict(report), indent=2) + "\n")
    print(f"E2E {'PASS' if report.passed else 'FAIL'}: {evidence / 'e2e-report.json'}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
