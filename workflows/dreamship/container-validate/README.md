# dreamship-container-validate

An agent changes DreamShip; a 0-token command phase (ADR-078) then proves the
change inside the workspace container. Design and gaps:
[docs/plans/20261211_dreamship-container-validation.md](../../../docs/plans/20261211_dreamship-container-validation.md).

| Phase | Kind | What it does |
|---|---|---|
| `implement` | agent (Opus) | Makes one change, commits it |
| `validate` | command | `bs` test + check off the tower, builds `ws_apps/awehelm-site`, walks it, writes the verdict |

## Evidence (all under `artifacts/output/` of `validate`)

| Path | What |
|---|---|
| `bs/<label>/job-result.json`, `job-tests.jsonl` | bs's own result and per-test lines, copied out of its store |
| `bs/<label>/bs-result.json` | `job_id`, `snapshot_sha`, `status`, `outcome`, `duration_s`, `cache_hits`, `log_uri`, `counts`, `worker`, `run_tag`, `cleanup` |
| `bs/<label>/bs.log` | the `bs` client's output |
| `walkthrough/NN-<name>.png` | one screenshot per tour step, each checked non-blank |
| `walkthrough/walkthrough.webm` | video of the whole tour |
| `walkthrough/walkthrough.json` | per-shot pixel spread, console errors, page errors, failed requests |
| `validation.json`, `validate.md` | the pass/fail record |

## Tools (`tools/`)

- `bs_step.py`: runs one `bs` job. `--place not-tower` enforced, `--where
  local` refused, at most 2 concurrent per workspace (flock slots), run tag
  `syn:<execution-id>`. On cancel or timeout it kills `bs`'s process group
  (SIGTERM, then SIGKILL), checks nothing survived, and `DELETE`s the remote
  job by id, or every job under its run tag when bs never printed an id. A
  coordinator without running-job cancel answers 409 for a leased job; that is
  recorded as `remote_still_running`.
- `walkthrough.mjs`: serves a built static dir on 127.0.0.1 and drives a JSON
  tour with the image's Playwright. Exit 0 passed, 1 failed, 2 refused, 3
  skipped (WebGPU tour on a software adapter: never a pass).
- `verdict.py`: bundles the above into `validation.json` and `validate.md`.

The phase fetches the tools from this repository at a pinned commit and
checks them by sha256. Run `uv run python workflows/dreamship/container-validate/pin_tools.py <commit>`
after changing any tool, once that commit is pushed.

## Running it

Needs, per deployment:

- `bs` on the workspace image's PATH (design gap G5; locally, the derived
  image in `tools/image/`).
- A route to the build service: ADR-080 tool `build-service` (`BS_COORDINATOR=http://envoy-proxy:8081`,
  `BS_HOST=build-service.tool.syn`, `BS_AUTH=proxy`) or a direct tailnet route.
- The GitHub App installed on `AweHelm/dream-ship-os` (gap G3).

Container proof without the stack: `uv run python scripts/e2e_dreamship_container_validation.py`.
