# DreamShip container validation: `bs` step + in-container walkthrough

- **Date**: 2026-12-11
- **Branch**: `feat/syn-bs-dreamship-container-e2e`
- **Related**: ADR-078 (command phase), ADR-080 (external tool connectors),
  okrs-51p.30 research (lane `syn137_dreamship-build`),
  KMS handoff `20261209-handoff_syn137-gauntlet-and-build-service-integration.md`

## Goal

An agent that changes DreamShip inside a Syntropic137 workspace can, without
leaving the container: compile and test through the AweHelm build service
(`bs`), and walk the built app taking screenshots and a video, so it checks its
own work before review. Both checks are 0-token command steps (ADR-078), not an
LLM waiting on a build.

## What already works (measured 2026-12-11, local Docker 29.9.3, arm64)

| Capability | Evidence |
|---|---|
| Container reaches `bs-coord` (bs-coord on the tailnet, port from `BS_COORD_ADDR`) | TCP connect from a container on Docker Desktop: ok |
| `bs remote test` needs no checkout for a pinned SHA | `bs remote test --place not-tower AweHelm/dream-ship-os@f309c6ee dream-ship-log-safe` from an empty dir: PASS 20 tests, 37.6 s, burst worker |
| `bs` speaks ADR-080 natively | `BS_COORDINATOR=http://envoy-proxy:8081`, `BS_HOST=build-service.tool.syn`, `BS_AUTH=proxy`; run tag `X-Syn-Run` from `$BS_RUN_TAG` (build-service `skills/build-service/SKILL.md`) |
| `bs` builds for linux/arm64 | `cargo build --release -p client` in `rust:1.100.0-bookworm`, 9 s warm |
| Command phases (ADR-078) | `kind: command`, steps `sh -c` in `/workspace`, one deadline, cancel -> `workspace.interrupt()`, logs + anything under `artifacts/output/` collected |
| Browser + video in the hardened workspace image | toolchain image (default) ships chrome-headless-shell r1243, Node Playwright 1.63, Playwright's ffmpeg. `recordVideo` wrote WebM under `--read-only --cap-drop=ALL --pids-limit=256` |
| WebGPU in the container | with `--enable-unsafe-webgpu --enable-features=Vulkan` on a `http://127.0.0.1` origin: adapter = SwiftShader (software). lavapipe/llvmpipe is present for native Vulkan |

## Gaps

| # | Gap | Owner | Effect | Workaround here |
|---|---|---|---|---|
| G1 | `bs` cancels only **queued** jobs (`DELETE /v1/jobs/{id}`); a leased/running job returns 409 and always runs to the end. No list or cancel by caller or run tag | build-service | A cancelled syn run cannot stop a running remote job | Step kills its local process group (0 orphan clients), DELETEs queued jobs, and records any still-running job id as `remote_still_running` in its JSON. File build-service issue for running-job cancel |
| G2 | `syn137` bs token is refused for `AweHelm/dream-ship-os` (403 `repo ... not allowed for this token`) | build-service ops | Proper caller identity unusable for DreamShip | Local proof uses the Mac caller token with `X-Syn-Run: syn:<execution-id>`; token allowlist change requested |
| G3 | Local dev GitHub App (`syn137-engineer-development`) is not installed on `AweHelm/dream-ship-os` (private) | owner | Local stack cannot clone or push DreamShip, so an agent phase cannot hand a branch to a command phase | Container E2E harness feeds the checkout as a git bundle (the same shape the platform clone produces); the syn-stack run uses `bs` on a pinned SHA with no clone |
| G4 | `bs` release ships `x86_64-linux-gnu` only | build-service | arm64 workspaces (Mac dev) need a local build | Built `bs` for linux/arm64 from build-service `c1099593` |
| G5 | `bs` is not in any workspace image | agentic-workspace | Steps must fetch it | Step installs a pinned, sha256-checked binary into `/workspace/.tools`. Image change prepared in an AW worktree |
| G6 | DreamShip engine panics before ready on a software WebGPU adapter (DreamShip bead `dreamship-v0-q6j4`) | DreamShip | Engine walkthrough cannot pass in a GPU-less container | Walkthrough harness records `SKIPPED (no hardware adapter)`, never a pass; the guaranteed target is a DreamShip web surface that needs no WebGPU (`ws_apps/awehelm-site`) |
| G7 | `/dev/shm` is Docker's 64 MB; no `--shm-size` | agentic-workspace | Chromium crashes on large pages | Launch with `--disable-dev-shm-usage` |
| G8 | WebM has no artifact type (stored as `application/octet-stream`); CLI has no raw download | syn137 | Video is stored but untyped | Fetch via `GET /artifacts/{id}/raw`; follow-up issue |
| G9 | Per-execution `bs` concurrency is not a platform concept | syn137 | Cap must be enforced by the step | Step-level flock semaphore under `/workspace/.bs-slots` (one workspace per phase, phases sequential) |

## Design

### `bs` step (`workflows/dreamship/container-validate/tools/bs_step.py`)

Stdlib-only, typed Python. Drives the `bs` CLI (harness knowledge stays in
build-service); does not reimplement the protocol.

1. Acquire one of N=2 flock slots (`--max-concurrent`, hard ceiling 2).
2. Spawn `bs ...` in a new session (`start_new_session=True`) with
   `BS_RUN_TAG=syn:<execution-id>`, `BS_WHERE=remote`, and `--place not-tower`
   enforced (refuses `--place tower|any` and `--where local`).
3. Parse `bs remote: job <id> ... queued` from stderr to learn the job id.
4. On SIGTERM/SIGINT/SIGHUP or its own `--timeout`: SIGTERM the process group,
   wait a grace period, SIGKILL the group, then `DELETE /v1/jobs/<id>` through
   the same coordinator/auth `bs` used. 409 -> `remote_still_running` (G1).
5. Write `bs-result.json`: `job_id`, `snapshot_sha`, `status`, `outcome`,
   `exit_code`, `duration_s`, `cache_hits`, `log_uri`, `counts`, `worker`,
   `run_tag`, `cleanup` (`process_group_killed`, `remote_cancel`).

### Walkthrough step (`workflows/dreamship/container-validate/tools/walkthrough.mjs`)

Node + the image's global Playwright. Serves a built static dir on
`127.0.0.1`, runs a JSON tour (goto, wait, click, key, scroll, screenshot),
records a WebM, checks each screenshot is not blank (pixel spread in-page) and
that there were zero console errors, page errors and failed requests. Writes
`walkthrough.json` + PNGs + WebM under `artifacts/output/walkthrough/`. A
WebGPU tour on a software adapter is `skipped`, never `passed`.

### Workflow (`workflows/dreamship/container-validate/workflow.yaml`)

`implement` (agent, optional) -> `validate` (command): install tools ->
`bs` compile/test (not-tower, <=2 jobs) -> build the web surface -> walkthrough
-> `validation.json` verdict. All artifacts under `artifacts/output/`.

## Proof plan

1. Unit tests: slot cap, flag enforcement, signal/timeout cleanup with a fake
   `bs` that forks children (0 survivors), job-id parsing, DELETE on cancel,
   409 handling (fake coordinator).
2. Container E2E (`scripts/e2e_dreamship_container_validation.py`): real
   toolchain image, production hardening flags, real `bs-coord`, DreamShip at a
   pinned SHA. Asserts PASS, PNG + WebM artifacts, and 0 leftover processes
   after a mid-job cancel.
3. Local syn stack (`just dev`): the same workflow, command phase, artifacts
   fetched through the API.
