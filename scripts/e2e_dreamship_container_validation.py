#!/usr/bin/env python3
"""Container E2E: the dreamship-container-validate `validate` phase, run for real.

What is real here:
- the pinned default workspace image (PINNED_DIGESTS[TOOLCHAIN]),
- the production hardening (SecurityConfig.production().to_docker_run_args()),
  with the phase's declared resources (memory, pids) applied on top,
- the phase's commands, parsed from workflows/dreamship/container-validate/workflow.yaml
  through WorkflowDefinition and run in order with the ADR-078 stop-on-failure rule,
- the AweHelm build service (bs-coord over the tailnet, --place not-tower),
- DreamShip (AweHelm/dream-ship-os) at a pinned SHA, plus a scripted "agent" commit
  that is NOT pushed, so `bs` must ship it as a sealed snapshot bundle.

What stands in for the platform, and why:
- the checkout comes from a local DreamShip clone, not the GitHub App (gap G3);
- the bs caller token is written into the container's /home/agent tmpfs, not
  injected by the ADR-080 proxy (the syn-stack run covers that path);
- steps run through `docker exec`, not CommandPhaseHandler.

Then a cancel probe: a second bs job is started and SIGTERMed once it is queued,
and the probe asserts 0 bs processes left in the container and reads the remote
job's state back from the coordinator.

usage:
  uv run python scripts/e2e_dreamship_container_validation.py \\
      --bs-binary <linux bs for the docker arch> --ds-repo <dream-ship-os clone> \\
      --ds-sha <40-hex on origin> --evidence <dir> [--token-file ~/.config/bs/token]
exit 0 only if the phase passed AND the cancel probe left nothing behind.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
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
COORDINATOR: Final = "100.68.235.109:7878"
AGENT_CHANGE_FILE: Final = "ws_apps/awehelm-site/content/dreamship.html"
AGENT_CHANGE_FROM: Final = "DreamShip OS · closed alpha</p>"
AGENT_CHANGE_TO: Final = "DreamShip OS · closed alpha · checked in a Syntropic137 container</p>"
AGENT_CHANGE_PROOF: Final = "checked in a Syntropic137 container"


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
    agent_commit: str = ""
    execution_id: str = ""
    steps: list[StepRun] = field(default_factory=list)
    phase_passed: bool = False
    change_reached_build: bool = False
    cancel: CancelProbe = field(default_factory=CancelProbe)
    passed: bool = False


def sh(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)  # type: ignore[call-overload]


def prepare_checkout(ds_repo: Path, sha: str, dest: Path) -> str:
    """A shallow checkout at `sha` whose origin is GitHub, plus one unpushed 'agent' commit."""
    dest.mkdir(parents=True)
    sh(["git", "init", "-q", str(dest)])
    sh(["git", "-C", str(dest), "fetch", "-q", "--depth", "1", f"file://{ds_repo}", sha])
    sh(["git", "-C", str(dest), "checkout", "-q", "-B", "syn/validate-e2e", sha])
    sh(["git", "-C", str(dest), "remote", "add", "origin", DS_REMOTE])
    sh(["git", "-C", str(dest), "update-ref", "refs/remotes/origin/main", sha])
    target = dest / AGENT_CHANGE_FILE
    text = target.read_text()
    if AGENT_CHANGE_FROM not in text:
        raise SystemExit(f"agent change anchor missing in {AGENT_CHANGE_FILE}")
    target.write_text(text.replace(AGENT_CHANGE_FROM, AGENT_CHANGE_TO, 1))
    sh(["git", "-C", str(dest), "add", AGENT_CHANGE_FILE])
    sh(
        [
            "git",
            "-C",
            str(dest),
            "-c",
            "user.name=syn-e2e-agent",
            "-c",
            "user.email=agent@syn.invalid",
            "commit",
            "-q",
            "-m",
            "e2e: scripted agent change (not pushed)",
        ],
    )
    return sh(["git", "-C", str(dest), "rev-parse", "HEAD"]).stdout.strip()


def stage_tools(workspace: Path, bs_binary: Path) -> None:
    tools = workspace / ".tools"
    shutil.copytree(
        WORKFLOW_DIR / "tools", tools, ignore=shutil.ignore_patterns("tests", "__pycache__")
    )
    shutil.copy2(bs_binary, tools / "bs")
    (tools / "bs").chmod(0o755)


def start_container(name: str, image: str, workspace: Path, memory_mb: int, pids: int) -> None:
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
            f"BS_COORDINATOR={COORDINATOR}",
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
    """Into the tmpfs home only; never echoed, never on disk in /workspace."""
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


def run_step(name: str, step: CommandStep, logs: Path) -> StepRun:
    started = time.monotonic()
    timeout = step.timeout_seconds or 3600
    with (logs / f"{step.name}.log").open("w") as log:
        try:
            proc = subprocess.run(
                ["docker", "exec", "-w", "/workspace", name, "sh", "-c", step.run],
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                check=False,
            )
            code: int | None = proc.returncode
            outcome = "passed" if code == 0 else "failed"
        except subprocess.TimeoutExpired:
            code, outcome = None, "timed_out"
    return StepRun(step.name, code, round(time.monotonic() - started, 1), outcome)


def cancel_probe(name: str, workspace: Path, token_file: Path) -> CancelProbe:
    probe = CancelProbe()
    out = "/workspace/artifacts/cancel-probe"
    cmd = (
        f"cd /workspace/repos/dream-ship-os && echo $$ > /workspace/.cancel-probe.pid && "
        f"BS_BIN=/workspace/.tools/bs exec python3 /workspace/.tools/bs_step.py --label cancel-probe "
        f"--timeout 1800 --grace 5 --out {out} "
        f"-- remote test AweHelm/dream-ship-os@HEAD dream-ship-log-safe"
    )
    client = subprocess.Popen(
        ["docker", "exec", name, "sh", "-c", cmd],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    log = workspace / "artifacts" / "cancel-probe" / "bs.log"
    end = time.monotonic() + 300
    while time.monotonic() < end and "queued" not in (log.read_text() if log.exists() else ""):
        time.sleep(0.5)
    pid = (workspace / ".cancel-probe.pid").read_text().strip()
    sh(["docker", "exec", name, "kill", "-TERM", pid])
    client.wait(timeout=120)
    probe.step_exit = client.returncode
    result = json.loads((workspace / "artifacts" / "cancel-probe" / "bs-result.json").read_text())
    probe.job_id = result.get("job_id")
    probe.step_status = result.get("status")
    probe.survivors = result["cleanup"]["survivors"]
    probe.remote_cancel = result["cleanup"]["remote_cancel"]
    ps = sh(["docker", "exec", name, "ps", "-eo", "comm="]).stdout.split()
    probe.bs_processes_left = sum(1 for c in ps if c == "bs")
    if probe.job_id:
        probe.remote_state = remote_state(probe.job_id, token_file)
    probe.passed = (
        probe.step_status == "cancelled"
        and probe.survivors == 0
        and probe.bs_processes_left == 0
        and probe.remote_cancel in ("cancelled", "remote_still_running", "not_found")
    )
    return probe


def remote_state(job_id: str, token_file: Path) -> str:
    req = urllib.request.Request(
        f"http://{COORDINATOR}/v1/jobs/{job_id}",
        headers={"Authorization": f"Bearer {token_file.read_text().strip()}"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read())
    return f"{body.get('state')}:{body.get('detail') or ''}"[:200]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--bs-binary", type=Path, required=True)
    p.add_argument("--ds-repo", type=Path, required=True)
    p.add_argument("--ds-sha", required=True)
    p.add_argument("--evidence", type=Path, required=True, help="artifacts + report land here")
    p.add_argument(
        "--workdir", type=Path, required=True, help="the bind-mounted /workspace (large)"
    )
    p.add_argument("--token-file", type=Path, default=Path.home() / ".config" / "bs" / "token")
    p.add_argument("--skip-cancel", action="store_true")
    ns = p.parse_args()

    workflow = WorkflowDefinition.from_file(WORKFLOW_DIR / "workflow.yaml")
    validate = next(ph for ph in workflow.get_domain_phases() if ph.phase_id == "validate")
    image = workspace_image_ref(WorkspaceImageProvider.TOOLCHAIN)
    name = f"syn-e2e-dsval-{uuid.uuid4().hex[:8]}"
    evidence: Path = ns.evidence
    workspace: Path = ns.workdir / name
    logs = evidence / "steps"
    logs.mkdir(parents=True)
    report = Report(image=image, ds_sha=ns.ds_sha, execution_id=name)
    report.agent_commit = prepare_checkout(
        ns.ds_repo, ns.ds_sha, workspace / "repos" / "dream-ship-os"
    )
    stage_tools(workspace, ns.bs_binary)
    (workspace / "artifacts" / "output").mkdir(parents=True)
    try:
        start_container(
            name,
            image,
            workspace,
            validate.resources.memory_mb or 4096,
            validate.resources.pids_limit or 256,
        )
        install_token(name, ns.token_file)
        for step in validate.commands:
            run = run_step(name, step, logs)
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
        report.change_reached_build = built.exists() and AGENT_CHANGE_PROOF in built.read_text()
        if not ns.skip_cancel:
            report.cancel = cancel_probe(name, workspace, ns.token_file)
            print(f"cancel probe: {asdict(report.cancel)}", flush=True)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
        shutil.copytree(workspace / "artifacts", evidence / "artifacts", dirs_exist_ok=True)
    report.passed = (
        report.phase_passed
        and report.change_reached_build
        and (ns.skip_cancel or report.cancel.passed)
    )
    (evidence / "e2e-report.json").write_text(json.dumps(asdict(report), indent=2) + "\n")
    print(f"E2E {'PASS' if report.passed else 'FAIL'}: {evidence / 'e2e-report.json'}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
