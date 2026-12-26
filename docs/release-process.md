# Release Process

## Overview

Syntropic137 uses **trunk-based development** with a dedicated `release` branch for production deployments. Development happens on `main`, and releases are cut by merging `main` into `release`. A security or urgent bug fix can instead ship as a [hotfix](#hotfix-release): a `hotfix/vX.Y.Z` branch off the last release tag, merged into `release` and then forward into `main`.

## Branch Strategy

| Branch | Purpose | Deploys |
|--------|---------|---------|
| `main` | Development trunk, all PRs target here | Nothing (CI only) |
| `release` | Production deployments | Docker images, CLI, docs |
| `feat/*` | Feature branches (short-lived) | Nothing (CI runs on the PR, not the branch push) |
| `hotfix/vX.Y.Z` | One fix off the last release tag ([Hotfix Release](#hotfix-release)) | Through its PR into `release` |

## First-Time Setup

These are the manual, one-time steps required before the automated release pipeline works. Based on the v0.19.0 release setup experience.

### NPM Organization and Packages

#### 1. Create the npm Organization

Create `@syntropic137` at https://www.npmjs.com/org/create (if not already done).

#### 2. @syntropic137/cli (main repo - `apps/syn-cli-node`)

1. Login to npm with org scope:
   ```bash
   npm login --scope=@syntropic137
   ```
2. Initial manual publish to claim the package name:
   ```bash
   cd apps/syn-cli-node
   pnpm install && pnpm build
   npm publish --access public
   ```
3. Configure Trusted Publisher on npmjs.com:
   - Go to https://www.npmjs.com/package/@syntropic137/cli/access
   - Add Trusted Publisher: repo=`syntropic137/syntropic137`, workflow=`release-create.yml`, environment=`npm-publish-cli`
   - Add a second Trusted Publisher: repo=`syntropic137/syntropic137`, workflow=`release-beta.yaml`, environment=`npm-publish-cli`
   - **Important:** The workflow must be the **caller** (`release-create.yml` or `release-beta.yaml`), not the callee (`release-cli.yaml`). GitHub mints the OIDC token with the caller's workflow name.
4. Create the `npm-publish-cli` GitHub environment: repo Settings > Environments > New > `npm-publish-cli`
5. After Trusted Publishing is configured, the `CLI_PUBLISH_NPM_TOKEN` secret is no longer needed and can be deleted.

#### 3. @syntropic137/setup (setup repo - `syntropic137-setup`)

1. Login (same org scope as above):
   ```bash
   npm login --scope=@syntropic137
   ```
2. Initial manual publish to claim the package name:
   ```bash
   cd /path/to/syntropic137-setup
   npm install && npm run build
   npm publish --access public
   ```
3. Configure Trusted Publisher on npmjs.com:
   - Go to https://www.npmjs.com/package/@syntropic137/setup/access
   - Add Trusted Publisher: repo=`syntropic137/syntropic137-setup`, workflow=`publish.yml`, environment=`npm-publish`
   - Under Allowed actions, enable direct publish (`publish.yml` runs `npm publish`). Without it the publish fails with `403 OIDC permission denied for this action`. Leave dist-tags off.
   - Changing the repo name later means deleting and recreating the entry (the fields are fixed once saved).
4. Create the `npm-publish` GitHub environment on the `syntropic137-setup` repo.

### NPM Trusted Publishing Requirements

- npm >= 11.5.1 and Node >= 22.14.0 (for OIDC token exchange)
- Do NOT set `NODE_AUTH_TOKEN` - it overrides OIDC
- Do NOT set `registry-url` in `setup-node` - it creates `.npmrc` that interferes with OIDC
- The `--provenance` flag is still recommended even though docs say it is automatic
- npm returns E404 (not 401/403) for auth failures on scoped packages - this is misleading but means "not authenticated"

### GitHub Environments

Two environments are needed across the two repos:

| Environment | Repository | Purpose |
|-------------|------------|---------|
| `npm-publish-cli` | `syntropic137/syntropic137` | CLI publishes via `release-cli.yaml` |
| `npm-publish` | `syntropic137/syntropic137-setup` | setup package publishes via `publish.yml` |

### NPX Template Sync Setup

1. Create a fine-grained PAT with these permissions, scoped to the `syntropic137-setup` repo only:
   - Actions: Read & Write
   - Contents: Read-only
   - Metadata: Read-only
2. Add as `NPX_DISPATCH_TOKEN` secret on the main `syntropic137/syntropic137` repo.
3. Enable "Allow GitHub Actions to create and approve pull requests" at BOTH org level AND repo level. The repo-level setting is grayed out if the org does not allow it.

### Release Branch Setup

1. Create `release` branch from main (already done for this project):
   ```bash
   gh api repos/syntropic137/syntropic137/git/refs --method POST \
     -f ref=refs/heads/release -f sha=$(git rev-parse main)
   ```
2. Branch ruleset: PR required, merge commits only (no squash, no rebase), required checks `Release Gate`, `CI Success`, `Compose Stack Smoke Test` and `Release Source`, admin bypass.
3. Vercel: set production branch to `release` in project settings.

### Docker / Container Setup

- **GHCR authentication** uses the built-in `GITHUB_TOKEN` - no additional setup needed.
- **Cosign keyless signing** uses Sigstore OIDC - no additional setup needed.
- **Multi-arch builds** (amd64 + arm64) use QEMU emulation via `docker/setup-qemu-action`.
- **event-store is not built here.** ESP publishes it. The release pins
  `event-store:v<ESP version>`, where the version is read from ESP's root
  `package.json` at the `lib/event-sourcing-platform` gitlink, and fails if that
  tag is not published. There is no `latest` fallback (#1515), so **ESP must
  release before syn137 does** whenever the gitlink names a new ESP version.
  `just check-event-store-pin` (part of `preflight`, so every PR) runs the same
  check. Logic: `scripts/resolve_event_store_digest.py`.

## v0.28.0 Rollout Constraints

> **Read this before starting the Production Release steps below.** Two
> constraints came out of the cross-model release-risk review of #1057. Both are
> specific to v0.28.0: one is a read-path window that opens the moment a stack
> with existing data upgrades, the other removes the assumption that a binary
> rollback is available. Neither is visible from the release pipeline, and
> neither shows up in a validation run - the
> [Release Validation Runbook](testing/release-validation.md) tears the stack
> down with `docker compose down -v` before upgrading, so it always runs against
> an empty event store, where neither constraint can manifest.
>
> **Delete this section once v0.28.0 has shipped and the decision below is
> recorded.** It documents one release, not the process.

### The projection rebuild window

v0.28.0 bumps three projection versions:

| Projection (`PROJECTION_NAME`) | v0.27.0 | v0.28.0 |
|---|---|---|
| `session_summaries` | 3 | 4 |
| `workflow_execution_details` | 6 | 9 |
| `workflow_phase_metrics` | 2 | 5 |

When a deploy changes any projection's version, the coordinator **clears that
projection, deletes its checkpoint, and restarts the ONE shared subscription
from global nonce 0**. There is a single subscription, so while it replays, **no
projection advances** - not only the three that were bumped.

**How this lies to you.** During the replay the platform is up, accepting
writes, and dispatching executions normally. The containers run. But the read
models are behind, so `GET /api/v1/executions/{id}` returns **404 for an
execution that was just dispatched and is running fine**. From outside, that is
indistinguishable from the platform having lost the execution.

**This has already caused a near-miss.** On a beta deploy an operator came close
to rolling back a healthy stack because freshly dispatched executions were
404ing. Nothing was wrong; the rebuild was in progress. **Do not diagnose
execution 404s as data loss until catch-up completes.** Checkpoint position is
what distinguishes the two: a 404 while projections are short of the store head
is a rebuild, a 404 once they have reached it is a real problem.

**How long it takes is not known in advance.** One rebuild, on the
v0.28.0-beta.6 deploy, was **measured at 8m46s**. That is a single measurement,
not a bound. The replay is proportional to the number of events in the store,
and the production event-store size was not available to the reviewer who
recorded it, so the production window has not been measured at all. Do not
quote 8m46s as an expected duration, and do not use it to set a timeout or an
alerting threshold.

#### Procedure

**1. Announce the read-path window before deploying.** Do this before the
upgrade, not after someone reports a 404. State that for the duration of the
rebuild, newly dispatched executions may return 404 from the API and the
dashboard may show stale or missing data; that this is expected; and that no
action is required. For a public release, this belongs in the **Upgrade Notes**
of the release PR body (step 3 below), which is what becomes the GitHub Release
notes users read.

**2. Watch the read path from the moment the new images start.** The field to
watch is `subscription.status`, which reports `catching_up` during the rebuild
and `healthy` once it is done:

```bash
curl -s http://localhost:8137/api/v1/health \
  | jq '{status, subscription: {status: .subscription.status, is_catching_up: .subscription.is_catching_up, lag: .subscription.lag, lagging: [.subscription.lagging_projections[] | {projection, position, lag}]}}'
```

During the rebuild, expect `subscription.status` to be `catching_up` with the
three bumped projections in `lagging_projections`:

```json
{
  "status": "healthy",
  "subscription": {
    "status": "catching_up",
    "is_catching_up": true,
    "lag": 41822,
    "lagging": [
      {
        "projection": "session_summaries",
        "position": 0,
        "lag": 41822
      },
      {
        "projection": "workflow_execution_details",
        "position": 0,
        "lag": 41822
      },
      {
        "projection": "workflow_phase_metrics",
        "position": 0,
        "lag": 41822
      }
    ]
  }
}
```

> Top-level `status` stays `healthy` throughout, deliberately: the process is
> alive and accepting writes, and taking it out of rotation would turn a stale
> read path into an outage. `subscription.status` is the field that describes
> the read path. **Reading only the top-level `status` tells you nothing about
> the rebuild** - that is precisely how the near-miss above happened.
>
> `position: 0` means the projection has no checkpoint row at all, which is what
> a projection looks like immediately after a version bump clears it. The `lag`
> values are illustrative; they scale with your store.
>
> Use `/api/v1/health`, **not** `/health`. Against the selfhost stack `/health`
> returns the dashboard SPA's HTML with a 200, which looks like a passing check
> and is not one. Substitute your own host and port for `localhost:8137`.

**3. The window is over when all three projections reach the store head.** That
is the done condition, and it is met when **both** of these hold in the same
response:

- `subscription.status` is `"healthy"`, and
- `subscription.lagging_projections` is `[]`

`lagging_projections` lists every projection short of the head, so an empty list
is the assertion that all three have reached it. Equivalently, `subscription.lag`
is `0`.

**Both conditions, not just the first.** `subscription.status` can read `healthy`
while `lagging_projections` is still non-empty: `is_catching_up` requires the
coordinator to be replaying AND some projection to be behind, so once the
coordinator goes live with a projection still short of the head (and not yet past
the stall threshold), the status returns to `healthy` before the rebuild has
finished. Poll on both:

```bash
while true; do
  read -r st behind < <(curl -s http://localhost:8137/api/v1/health \
    | jq -r '"\(.subscription.status) \(.subscription.lagging_projections | length)"')
  echo "status=$st behind=$behind"
  [ "$st" = "healthy" ] && [ "$behind" = "0" ] && { echo "read path caught up"; break; }
  [ "$st" = "stalled" ] && { echo "STALLED - waiting will not help"; break; }
  sleep 15
done
```

Expected final line, and the only output that means done:

```
read path caught up
```

The loop terminates two other ways, and **neither is done**: `STALLED - waiting
will not help`, or you interrupting it while it still prints
`status=catching_up`. Treat both as the window still being open.

- [ ] Read-path window announced **before** the upgrade
- [ ] `subscription.status` polled after the new images started
- [ ] `subscription.status` is `healthy` **and** `lagging_projections` is `[]`
- [ ] No execution 404 observed during the window was reported as data loss

> **If `subscription.status` is `stalled` rather than `catching_up`,** this
> procedure does not apply and waiting will not help. `catching_up` ends by
> itself; `stalled` means a projection is behind and its checkpoint has stopped
> moving, and it needs intervention. They are independent signals, so a replay
> that wedges partway through reports both.

> **If `/api/v1/health` is unreachable or has no `subscription` block,** read the
> checkpoint table directly - it is the source these fields are computed from.
> The store head must be read in the *same* query: a checkpoint position means
> nothing on its own, only relative to the head it is chasing.
>
> ```bash
> docker exec syn137-timescaledb psql -U syn -d syn -c \
>   "WITH head AS (
>        SELECT COALESCE(MAX(global_nonce), 0) AS position
>          FROM events
>         WHERE tenant_id = 'syn'
>    ),
>    expected (projection_name, version) AS (
>        VALUES ('session_summaries', 4),
>               ('workflow_execution_details', 9),
>               ('workflow_phase_metrics', 5)
>    )
>    SELECT e.projection_name,
>           COALESCE(c.global_position, 0) AS position,
>           head.position                  AS head,
>           COALESCE(c.version, 0)         AS version,
>           e.version                      AS want_version,
>           c.updated_at,
>           COALESCE(c.global_position, 0) >= head.position
>             AND COALESCE(c.version, 0) = e.version AS done
>      FROM expected e
>      CROSS JOIN head
>      LEFT JOIN projection_checkpoints c USING (projection_name)
>     ORDER BY e.projection_name;"
> ```
>
> **Done is the `done` column reading `t` on all three rows.** Nothing less.
> The query always returns exactly three rows, so a projection that is missing,
> behind, or still on its old version shows up as `f` rather than vanishing from
> the output.
>
> **Equal, stable positions are NOT done, and must not be read as done.** Three
> checkpoints agreeing with each other and not advancing between two reads is
> exactly what a replay wedged partway through looks like: with the head at 500,
> three rows stuck at 400 are equal and perfectly stable while the read path is
> 100 events behind and executions are still 404ing. That is why the comparison
> above is against `head`, not against the other rows. Position equality across
> rows is not a completion signal in either direction - discard it.
>
> The three parts of the `done` condition each rule out a different way of being
> behind, which is why all three are required:
>
> | Term | Rules out |
> |---|---|
> | `position >= head` | The wedged replay above, and any projection still catching up |
> | `COALESCE(c.global_position, 0)` | A **missing** checkpoint row. A version bump deletes the row before replaying, so during this very window a not-yet-started projection has no row at all. `IN (...)` would have returned two rows that look finished; the `LEFT JOIN` from the literal list returns three, and the absent one reads `position 0`, `done f`. |
> | `version = want_version` | A projection fully caught up to head on its **old** schema - it never rebuilt, so its checkpoint is at head and its data is still v0.27 shaped |
>
> Because `head` and the checkpoints are read in one statement, they come from a
> single snapshot and cannot skew. On a stack still taking writes the head keeps
> advancing, so a healthy projection may briefly read `f` and then `t` on the
> next run; a wedged one never reaches `t`. Repeat the query rather than
> relaxing the condition.
>
> Container name, user, database and `tenant_id` are whatever your deployment
> sets - the values above are the compose defaults (`POSTGRES_USER`,
> `POSTGRES_DB` and `EVENT_STORE_TENANT_ID`, all defaulting to `syn`). Confirm
> them with `docker ps` and `~/.syntropic137/.env` rather than assuming these.
> Both tables live in the same database, which is what lets one query join them:
> the event store and the API's checkpoint store are pointed at the same
> Postgres by `DATABASE_URL` and `SYN_OBSERVABILITY_DB_URL` respectively. If a
> deployment ever separates them, this fallback cannot establish done at all and
> `/api/v1/health` is the only source that can.

### The rollback asymmetry

Forward replay is fine. Rollback is not symmetric with it.

v0.28 keeps the event type and version identifiers unchanged - both are still
`("SessionCompleted", "v1")` and `("WorkflowFailed", "v1")` - while **adding**
two fields:

| Event | Field added | Default |
|---|---|---|
| `SessionCompleted` | `agent_launch` | `unknown` |
| `WorkflowFailed` | `failed_phase_duration_seconds` | `None` |

Both are defaulted, so **every v0.27 event reads forward correctly under
v0.28**. Schema introspection at the reviewed head confirmed neither new field
is required:

```
SessionCompletedEvent required: session_id, status, completed_at, total_input_tokens,
                                total_output_tokens, total_tokens, operation_count
agent_launch default: unknown

WorkflowFailedEvent required: workflow_id, execution_id, failed_at, error_message,
                              completed_phases, total_phases
failed_phase_duration_seconds default: None
```

**The failure is one-directional.** The v0.27 models use `extra="forbid"`,
inherited from `DomainEvent`, so once v0.28 has written either field a v0.27
build can **reject that event during replay**:

```
1 validation error for WorkflowFailedEvent
failed_phase_duration_seconds
  Extra inputs are not permitted [type=extra_forbidden, input_value=None, input_type=NoneType]
```

**Binary rollback stops being safe at the moment the first v0.28 event is
appended - not at deploy time.** The gap between "we deployed" and "rollback is
no longer free" is however long it takes for one session to complete or one
workflow to fail.

**How this lies to you.** A rollback rehearsed against a freshly deployed v0.28
stack that has not yet completed a session will pass, because the events that
break it do not exist yet. The rehearsal proves nothing about the state you
would actually be rolling back from.

Note also that the field is present even at its default value. The write path
serializes with `model_dump(mode="json")`, which does not drop `None`, so a
`WorkflowFailed` carrying `failed_phase_duration_seconds: null` still contains
the key - that null payload is what produces the error quoted above. Do not
assume that "no phase was in flight", or an `agent_launch` of `unknown`, leaves
the v0.27 shape intact. It does not.

#### DECISION REQUIRED - the owner must choose one before rollout

**Not decided. Neither option below has been chosen, and nothing else in this
document assumes one.**

- [ ] **(a) Forward-fix-only once the first v0.28 event is written.**
      Cheapest: nothing to build before rollout. **Cost:** removes binary
      rollback as an option for this release. Any regression found after the
      first `SessionCompleted` or `WorkflowFailed` is written must be fixed by
      rolling forward.

- [ ] **(b) Backport tolerant parsing of those two fields to the rollback build,
      before rollout.** Preserves binary rollback. **Cost:** a backport plus a
      build, both finished and published *before* v0.28 ships - a backport that
      lands afterwards does not help, because the build that needs it is the one
      already sitting there as the rollback target.

**Owner decision:** _(unfilled - record the option, the date, and who decided,
here, before rollout)_

#### Verifying whichever option is chosen

The test is the same for both; only the pass condition differs. Do not
substitute a rehearsal on an empty store: the whole constraint is about events
v0.28 has already written.

1. **Append representative v0.28 `SessionCompleted` and `WorkflowFailed` events
   to a disposable event store.** Representative means at least one of each,
   produced by a real v0.28 run rather than hand-written JSON - the point is to
   test what v0.28 actually serializes. Disposable means a store you can destroy,
   not a copy of production.
2. **Boot the exact rollback image against that store** - the published digest
   you would actually roll back to, resolved from the registry with
   `docker buildx imagetools inspect <ref>`, not a local tag and not a rebuild
   from the v0.27 source tree.
3. **Force aggregate and projection replay**, so those events are parsed rather
   than skipped. Bumping a projection version on the rollback build is one way to
   force it. The requirement is that replay actually reaches the v0.28 events -
   a process that merely starts proves nothing.

Pass conditions:

- **Under option (b):** the rollback build consumes every one of those events.
  Replay completes, and `subscription.status` reaches `healthy` with
  `lagging_projections` empty. A single `extra_forbidden` in the logs is a
  failure even if the process stays up.
- **Under option (a):** this test is expected to fail, and the runbook must then
  **explicitly prohibit binary rollback for this release** rather than leaving it
  unstated. An unstated prohibition fails the same way the rebuild window did:
  the operator discovers it during the incident.

> **What was not checked.** The facts above come from a review pinned to one
> commit range. The pinned rollback image was not inspected, and no production
> event store was examined. This section records that the constraint exists and
> how to verify it. It does not report that the verification has been run.

## Production Release

### 1. Bump Version

```bash
just bump-version 0.20.0
```

This updates every version-carrying file atomically, regenerates `uv.lock`,
reinstalls and re-runs `just codegen`, then re-runs `--check`. Validate
independently with `just check-version`.

The codegen step is not optional: since
[#1380](https://github.com/syntropic137/syntropic137/issues/1380) `openapi.json`'s
`info.version` is read from the installed package rather than a hardcoded
literal, so the committed spec and the CLI/dashboard types generated from it
change with the version. Commit whatever it rewrites along with the bump, or
`codegen-check` fails on the release PR.

It also regenerates the root `CHANGELOG.md` with `just changelog --release
<version>`: every PR merged since the last `vX.Y.Z` tag moves out of
`## [Unreleased]` into `## [<version>] - <today, UTC>`, so the release PR carries
an up-to-date changelog. Commit it with the bump.

`CHANGELOG.md` ([Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/))
is generated by `scripts/changelog.py` and is never edited by hand or by feature
PRs - with ~10 agent PRs open at once, a file each of them appended to would
conflict on every merge. How it is built:

- **Membership and sections come from git** (`git log --merges`, every merge
  subject `Merge pull request #N from ...`, not only first-parent). A
  `Merge #N: title` subject (from `gh pr merge --subject`) counts only when
  its commit is listed in `CUSTOM_SUBJECT_MERGES` in `scripts/changelog.py`,
  each checked with `gh pr view N --json mergeCommit`: the subtree's and forks'
  `Merge #28:` commits are another repository's PRs (#1878), and ancestry
  cannot tell them apart. Merge with the default subject and nothing is needed.
  A release is
  `vPREV..vX` between stable tags; tags live on `release`, so nothing assumes a
  tag is an ancestor of `main`. Prerelease tags are not sections. The main ->
  release PR is skipped.
- **Wording**: the PR title, or the first bullet of the PR body's
  `## Release notes` section when `gh` is available. `--offline` (or no `gh`)
  uses titles only; which PRs appear, and where, is identical either way.
- **Category** from the conventional-commit type: `feat` -> Added, `fix` ->
  Fixed, `security` -> Security; otherwise a leading *remove/drop/delete* ->
  Removed, *deprecate* -> Deprecated; everything else -> Changed.

`just changelog` regenerates the file between releases if you want Unreleased
current on `main`; `just changelog-check` exits 1 with a diff if it is stale.
That check is deliberately not in preflight or CI: every merge to `main` makes
the file stale, so it would fail unrelated PRs. (It is unrelated to the
release-gate CI job also named `changelog-check`, which only requires the
release PR body to carry notes.)

### 2. Commit and Push

Stage by name. A blanket `git add -A` sweeps in anything else lying in the
tree, and agent Bash guards (Claude Code `PreToolUse` hooks) refuse it. These are the files `just
bump-version` rewrote for v1.0.1:

```bash
git add pyproject.toml uv.lock CHANGELOG.md \
  apps/syn-api/pyproject.toml \
  packages/syn-adapters/pyproject.toml packages/syn-collector/pyproject.toml \
  packages/syn-domain/pyproject.toml packages/syn-perf/pyproject.toml \
  packages/syn-shared/pyproject.toml packages/syn-tokens/pyproject.toml \
  apps/syn-cli-node/package.json apps/syn-dashboard-ui/package.json \
  apps/syn-docs/package.json apps/syn-ui/package.json \
  packages/syn-ui/data/package.json packages/syn-ui/skyline-core/package.json \
  packages/syn-ui/skyline-svelte-v5/package.json packages/syn-ui/themes/package.json \
  schemas/plugin/workflow.schema.json schemas/plugin/triggers.schema.json \
  schemas/plugin/phase-frontmatter.schema.json \
  apps/syn-docs/openapi.json
git status --short   # anything else the bump modified? add it by name
git commit -m "chore: bump version to v0.20.0"
git push origin main
```

The list is not fixed. The Python packages come from `[tool.uv.workspace]`
(see [Version Files Reference](#version-files-reference)), and `just codegen`
can rewrite generated types or docs if the API changed since the last
regeneration. `git status --short` after the add is the check: add by name
every remaining change the bump produced, and leave out anything it did not.

### 2a. Rehearse the upgrade on production data

Production data must never be lost, and the [Release Validation
Runbook](testing/release-validation.md) runs against an empty event store, so it
cannot see a projection rebuild. Before the release PR, replay a fresh
production event-store backup through the current release and upgrade it in
place to the candidate, on a local machine:

```bash
scripts/rehearse_upgrade.sh --dump <events-YYYYMMDDTHHMMSSZ.dump> \
  --from v0.33.1 --to-ref origin/main \
  --to-event-store ghcr.io/syntropic137/event-store@sha256:<candidate digest>
```

The backup is a `pg_dump -Fc` of the `events` table. The script is safe by
construction and exits 3 before touching anything unless: the Docker daemon is
local (`DOCKER_CONTEXT` unset, `DOCKER_HOST` unset or `unix://`, the selected
context a unix socket), the container, volume and network listings all
succeed and none shows a `syn137rehearse-*` name, `--workdir` (if given) does
not exist yet, the created API and collector containers run
`APP_ENVIRONMENT=selfhost` (durable stores) and carry no credential (checked by
name, before restore and again once running), and each image's own
`op_available()`, probed in a one-off container, reports 1Password unusable:
`op` is shadowed by a stub that always fails, so even a cached login cannot
resolve the vault. The project name is generated, compose runs with an empty
host environment, and no docker socket is reachable from inside. It starts the
`--from` release's digest-pinned compose under that project, restores
the dump, waits for every projection to reach the head, snapshots counts, then
swaps in the candidate compose and images (built from `--to-ref` unless
`--to-api-image`/`--to-collector-image` are given) and measures the rebuild.
It fails on: fewer rows in any table (event store and every projection,
printed as a before/after table), a table that disappeared, an execution missing or changed with no new events
on its stream, fewer sessions, `/evals` unavailable, a held or halted
projection, a spot-checked execution detail that differs, or a catch-up
timeout. Its exit trap removes the build worktree and, unless `--keep` is
passed, the compose project and only the volumes and networks carrying its
generated prefix. The stubbed checks live in
`scripts/tests/test_1769_rehearse_upgrade_refuses_unsafe.py`; a real run needs a
local Docker daemon. Quote its catch-up time in the release
PR's **Upgrade Notes**: that is the read-path window step 2 of the rollout
constraints above warns about.

### 3. Open Release PR

Open a PR from `main` to `release`. **The PR body becomes the GitHub Release notes** - write meaningful release notes here. The release-gate check enforces a minimum of 20 characters. Use this format as a guide:

```markdown
## What's Changed

- Brief description of each notable change
- Bug fixes, new features, breaking changes

## Upgrade Notes

Any migration steps or config changes required.
```

The `release-create.yml` workflow reads the merged PR body verbatim and sets it as the GitHub Release description. Write it for end users, not for internal tracking.

### 4. Release Gate Checks

The following checks run automatically on the PR:

- **Version consistency** - every version-carrying file matches, version > current release
- **Release notes** - PR body has content (minimum 20 characters)
- **Docker dry-run** - all 6 container images build successfully (single-arch, no push)
- **Full CI** - tests, lint, typecheck, security scans (same as any PR)

### 5. Merge

Merge the PR as a merge commit (not squash, not rebase). This triggers `release-create.yml` which:

1. Reads version from `pyproject.toml`
2. Creates git tag `v0.20.0`
3. Creates GitHub Release with the PR body as release notes
4. Calls `release-containers.yaml` → builds 6 multi-arch Docker images, signs with cosign, pushes to GHCR, attaches release assets (digest-pinned compose, SHA256SUMS)
5. Calls `release-cli.yaml` → builds and publishes `@syntropic137/cli` to npm with Sigstore provenance
6. Dispatches template sync to `syntropic137-setup`
7. Vercel deploys docs from `release` branch

### 6. Post-Release Verification

- [ ] GitHub Release exists with all assets
- [ ] Docker images tagged on GHCR (`v0.20.0`, `v0.20`, `latest`)
- [ ] `npm info @syntropic137/cli` shows new version
- [ ] Docs site updated at production URL

### 7. Publish the npx setup package

The release pipeline only *opens* a template-sync PR on `syntropic137-setup`. It
cannot finish the job: that repo requires code-owner review, and its
`publish.yml` is `workflow_dispatch`-only on purpose for supply-chain reasons.
Both remaining steps are human, and until they happen
`npx @syntropic137/setup` keeps handing new users the PREVIOUS release's
templates.

This step used to read "Template sync PR opened on syntropic137-setup", which is
satisfied by the one part that already automates itself. Opening a PR is not
publishing, so the box could be ticked on every release while npm stayed
behind - which is how v0.28.0 shipped with `@syntropic137/setup` still on
0.27.0 (#1227).

- [ ] Merge the sync PR on `syntropic137-setup`
      (`gh pr list --repo syntropic137/syntropic137-setup`)
- [ ] Confirm the merged `package.json` version equals this release
- [ ] Dispatch the publish workflow:
      `gh workflow run publish.yml --repo syntropic137/syntropic137-setup`
- [ ] **Verify against npm, not the workflow's exit code:**
      `npm view @syntropic137/setup version` returns this release

## Beta Release

**A beta is a test deploy. There are no GitHub prereleases.** Never run
`gh release create --prerelease`: a GitHub Release is a published claim, and
seven `v0.28.0-beta.*` prereleases created in roughly 48 hours, one per test
deploy, filled the release list with entries that marked nothing. A beta
produces no GitHub Release, no npm publish and no release notes.

The path: deploy the beta to the selfhost host, test it there, then cut the
real release through the [Production Release](#production-release) flow.

1. **Tag (optional, a plain git tag only).** `git tag v0.20.0-beta.1 <sha> &&
   git push origin v0.20.0-beta.1`. No workflow triggers on a tag push
   (`release-containers.yaml` runs via `workflow_call` or a branch-guarded
   `workflow_dispatch`, never on a tag push), so this marks the commit and
   nothing else.
2. **Deploy.** Read the [Test Deploy runbook](deployment/test-deploy.md) in full
   before touching the host. Two build paths:
   - **Direct, the default:** `just pit-stop 0.20.0-beta.1`
     (`scripts/pit_stop.sh`). It bumps in its own worktree at `origin/main`
     (`--ref` to change that), builds `linux/amd64` locally, ships with
     `docker save | docker load` (no registry push), repoints the compose pins,
     pauses admission, waits for the drain, recreates api + gateway, verifies,
     resumes admission and proves a phase reaches `running`. Use
     `--stage-only` while runs are in flight and `--swap-only` once drained;
     `--dry-run` echoes every mutating command.
   - **Registry:** `just release-local 0.20.0-beta.1` (`just/release.just`)
     builds the six core images for amd64 + arm64 and pushes them to GHCR. It
     skips `event-store` and `agentic-workspace`; move those with `just
     release-retag <image> <from> <to>`. The images are not cosign-signed and
     carry no SBOM, so this path never exercises signing; signature problems
     surface only at the real release. Then follow the runbook's
     update and recreate steps on the host.

   Never build on the production host.
3. **Test.** Verify with a run that completes and delivers, not only a phase
   reaching `running`.
4. **Release.** When the beta holds, bump to the stable version and follow
   [Production Release](#production-release).

**Pit stop safety:**

- **Never kill a running pit stop.** Read its log tail first; once it is past
  `gate`, let it finish. One swapper at a time: no manual `--swap-only` while a
  watch that can swap is armed. After any interruption, run `docker ps -a | grep
  syn137-` on the host and `compose up -d` anything left in `Created`.
- **An abort during swap or verify leaves admission paused.** That abort is
  fail-closed and does not ungate; the script prints the recovery. (A drain
  abort reopens admission itself, since nothing was recreated; a probe failure
  happens after ungate.) The common case is verify timing out during a
  projection rebuild window. Check images, docker
  CLI and pins by hand (runbook section 5, step 5), wait for `/api/v1/health`
  subscription lag 0, then `PUT /api/v1/maintenance` with `{"active": false,
  "reason": "", "actor": "pit_stop.sh"}` and verify a phase reaches `running`.
- **A stale collector is a warning, never a stop.** The precheck compares the
  deployed `collector` with the digest the newest stable release's
  `docker-compose.syntropic137.yaml` pins, warns when they differ (a tag pin
  always does), and skips with a warning if the asset cannot be fetched; the
  pit stop never moves the collector, that is the release upgrade's job (#2144).
- **Group beta content by deploy risk.** A changed projection `VERSION` opens a
  rebuild window; keep those out of a beta meant to ship unrelated fixes fast.

A prerelease version gets no `CHANGELOG.md` section: `bump-version` leaves its
changes under `## [Unreleased]`, and they are listed under the stable release
that ships them.

`release-beta.yaml` (fires when a GitHub prerelease is published) still exists,
which is why npm trusts it as a publisher above. It is not part of this
process: do not trigger it.

## Hotfix Release

A hotfix ships one already-merged fix on top of the last release, without the
beta. Design and rationale: [ADR-077](adrs/ADR-077-hotfix-release-path.md).
`release-source.yml` enforces the shape below with `main`'s copy of the
checker (`pull_request_target`), so a hotfix PR cannot rewrite it.

### Hotfix or beta-gated release?

| | Hotfix | Beta-gated release |
|---|---|---|
| Security: a CVE, advisory or compromise affecting a shipped image, dependency or pin | yes | |
| Production outage or data-loss bug in the released version, with a small, already-merged fix | yes | |
| A quick bug patch: small, already merged to `main`, cherry-picks cleanly onto the release tag | yes | |
| Anything touching an event schema, a projection `VERSION`, a migration or the event store | | yes |
| Features, refactors, dependency upgrades with no advisory | | yes |
| A fix that does not cherry-pick cleanly onto the release tag | | yes |
| Several unrelated fixes | | yes |

When in doubt, it is a beta-gated release.

### What a hotfix skips and keeps

Skips: the beta (pit stop, live run) and the upgrade rehearsal. Keeps: every
required check on the PR into `release` (`CI Success`, `Release Gate`,
`Compose Stack Smoke Test`, `Release Source`), and the owner's `release-publish` approval.

### Steps (example: v1.0.5 off v1.0.4)

1. **Land the fix on `main` first**, through a normal PR. Note its commit SHA
   (the fix commit, not the PR's merge commit).
2. **Cut the hotfix branch from the release tag** and push it:
   ```bash
   git fetch origin --tags
   git worktree add -b hotfix/v1.0.5 ../syntropic137_worktrees/hotfix-v1.0.5 v1.0.4
   cd ../syntropic137_worktrees/hotfix-v1.0.5 && git push -u origin hotfix/v1.0.5
   ```
3. **Bring each fix in through its own PR into the hotfix branch**, as an
   unmodified `git cherry-pick -x` (the `-x` trailer is how the gate finds the
   `main` commit; an edited pick fails its patch-id check):
   ```bash
   git switch -c hotfix/v1.0.5-cloudflared v1.0.4
   git cherry-pick -x <fix sha>
   git push -u origin hotfix/v1.0.5-cloudflared
   gh pr create --base hotfix/v1.0.5 --title "<the main PR's title>" --body "Cherry-pick of #N for v1.0.5."
   gh pr merge <pr> --merge
   ```
   The merge commit is what puts the fix in `CHANGELOG.md`; the PR title is
   its wording and its conventional-commit type its section (`security` ->
   Security). A pick that conflicts is not a hotfix: use the beta.
4. **Bump on the hotfix branch** and push:
   ```bash
   git switch hotfix/v1.0.5 && git pull
   just bump-version 1.0.5
   git add <each file git status lists>
   git commit -m "chore: bump version to v1.0.5"
   git push
   ```
   The commit subject is exact; the gate looks for it.
5. **Write the notes, then open the PR into `release`** (the body is the
   GitHub Release text and is read from the frozen event payload):
   ```bash
   gh pr create --base release --head hotfix/v1.0.5 --title "Release v1.0.5 (hotfix)" --body-file notes.md
   ```
   Lead with a `## Security` (or `## Fixed`) section: what, the advisory link,
   and the one-line upgrade for self-hosters.
6. **Merge on green** with a merge commit; the owner approves `release-publish`.
   Verify the release exactly as in [Post-Release Verification](#6-post-release-verification),
   and publish the npx setup package (step 7 above).
7. **Forward-merge into `main`** with a merge commit:
   ```bash
   gh pr create --base main --head hotfix/v1.0.5 --title "Forward-merge hotfix v1.0.5 into main"
   ```
   Resolve conflicts in favour of `main` except the version files, which take
   the hotfix's version; regenerate `uv.lock` (`uv lock`) and `CHANGELOG.md`
   (`just changelog`) rather than hand-merging them. Until this lands, the
   next `main -> release` PR fails `release-source`.

A beta in flight renumbers to the next patch (1.0.5-beta.2 becomes 1.0.6-beta.1).

## Failure Recovery

| Failure Point | Recovery |
|---------------|----------|
| Release gate fails | Fix the issue on `main`, update the PR |
| `release-create.yml` fails | Investigate logs, re-run workflow manually |
| Container build fails | Fix Dockerfile on `main`, bump patch, new release PR |
| npm publish fails | Fix package issue, bump patch, new release PR |
| Template sync fails | Manually trigger on syntropic137-setup |

## Version Files Reference

`scripts/workflows/bump_version.py` does not carry a list of Python packages.
It derives them from `[tool.uv.workspace]` in the root `pyproject.toml` - the
same members/exclude globs uv resolves - so a package added under `apps/` or
`packages/` is bumped and checked from the day it is added. Today that resolves
to the root plus `syn-api`, `syn-adapters`, `syn-collector`, `syn-domain`,
`syn-perf`, `syn-recipe`, `syn-shared` and `syn-tokens`.

**Also written by the bump:**
- `apps/syn-cli-node/package.json`, `apps/syn-dashboard-ui/package.json`,
  `apps/syn-docs/package.json` - the Node manifests versioned in lockstep
- the three `schemas/plugin/*.schema.json` `$id` values

**Written by `uv`, not by the script:** `uv.lock`. `just bump-version` runs
`uv lock` after the script and then re-runs `--check`, which compares every
workspace record in the lockfile against the new version.

**Not included** (independent versioning):
- `lib/agentic-workspace/` - separate project
- `lib/event-sourcing-platform/` - separate project
- `packages/openclaw-plugin/` - independent plugin

**Accepted version forms:** `X.Y.Z` and `X.Y.Z-{alpha,beta,rc}.N`, and nothing
else. The grammar is deliberately narrower than SemVer: uv canonicalises PEP
440 more broadly than the script's semver-to-PEP-440 mapping, and any form the
two spell differently would be accepted and then immediately reported stale by
the `--check` that follows the bump.

## Workflow Architecture

```
PR: main → release, or hotfix/vX.Y.Z → release
  ├── ci.yml (full CI suite)
  ├── release-source.yml (pull_request_target: main's copy judges the head
  │                       as git objects; hotfix secret scan; ADR-077)
  └── release-gate.yml  (thin orchestrator - 4 reusable checks + 3 inline security scans)
        ├── checks/version-check.yml       - every version file consistent, version > release
        ├── checks/changelog-check.yml     - PR body >= 20 chars
        ├── checks/codegen-sync.yml        - CLI types, CLI docs, API docs all current
        ├── checks/docker-dry-run.yml      - all container images build (single-arch, cached)
        ├── osv-scan (inline)
        ├── pip-audit (inline)
        ├── dependency-review (inline)
        └── release-gate-success (aggregator)

Merge to release
  └── release-create.yml  (triggered by push to release)
        │
        ├── create-release job
        │     ⏸ environment: release-publish  ← MANUAL APPROVAL REQUIRED HERE
        │     ├── read version from pyproject.toml
        │     ├── create git tag
        │     └── create GitHub Release (PR body = release notes)
        │
        ├── pre-publish-validation job  (needs: create-release)
        │     └── checks/codegen-sync.yml  (workflow_call - reused from gate)
        │
        ├── release-containers.yaml  (workflow_call, needs: pre-publish-validation)
        │     ├── build-scan-push (multi-arch)
        │     └── release-assets (compose, SHA256SUMS, cosign sig, npx dispatch)
        │
        └── release-cli.yaml  (workflow_call, needs: pre-publish-validation)
              └── publish (npm OIDC, provenance)
```

### Workflow Files

| File | Purpose |
|------|---------|
| `.github/workflows/release-gate.yml` | Thin orchestrator - calls checks + inline security scans |
| `.github/workflows/release-create.yml` | Release pipeline - create tag/release, publish containers + CLI |
| `.github/workflows/release-source.yml` | `pull_request_target`, main's trusted copy: the head is `main` (on `origin/main`) or a hotfix cut from the last release tag, same repository; gitleaks on hotfix commits (ADR-077) |
| `.github/workflows/_check-version.yml` | Version consistency: every version file matches, bumped vs release |
| `.github/workflows/_check-changelog.yml` | PR body length validation (takes `pr_body` input) |
| `.github/workflows/_check-codegen-sync.yml` | Runs `just codegen`, checks for drift (CLI types, API docs, CLI docs) |
| `.github/workflows/_check-docker-dry-run.yml` | All container images build successfully (single-arch, GHA cache) |
| `.github/workflows/release-containers.yaml` | Multi-arch build, cosign sign, push to GHCR, release assets |
| `.github/workflows/release-cli.yaml` | Build + publish `@syntropic137/cli` to npm (OIDC, provenance) |
| `scripts/workflows/bump_version.py` | Version bump script; `--check` (consistency) and `--check-release` (semver vs release branch) |
| `scripts/workflows/check_release_source.py` | Release-source rules; called by `release-source.yml` |
| `scripts/workflows/check_drift.py` | Drift detection; called by `codegen-sync.yml` to check git diff + untracked files for generated paths |

## Branch Protection (release)

- Require PR (no direct push)
- Required status checks: `Release Gate`, `CI Success`, `Compose Stack Smoke Test`, `Release Source` (all GitHub Actions, integration 15368). `Release Source` is required since 2026-10-27 (ADR-077).
- The checks are matched by job name. Renaming any of these jobs must update the ruleset in the same change, or every PR into `release` blocks on a check that never reports.
- Merge commits only (no squash, no rebase — squashing rewrites history and forces rebasing main on every release)
- No force pushes, no deletions
- Admin bypass for emergencies

## Poka-Yoke Rules

These rules exist to prevent out-of-order publishing. Do not work around them.

### The only valid release entry point is `release-create.yml`

`release-containers.yaml` and `release-cli.yaml` are **internal callees** - they must only be triggered by `release-create.yml` via `workflow_call`. Direct triggers are poka-yoke protected:

- **`release.published` is intentionally absent** from both publish workflows. A manually created GitHub Release (via UI, `gh release create`, or an AI agent) does not trigger publishing - it bypasses the approval gate.
- **`workflow_dispatch` is branch-guarded** - both workflows reject dispatch from any branch other than `release`.
- **`workflow_dispatch` dry_run defaults to `true`** on both workflows - dispatch with default inputs never pushes anything.

### The approval gate

The `create-release` job in `release-create.yml` uses `environment: release-publish`. GitHub pauses here and waits for a human to approve before creating the tag, the GitHub Release, or calling any publish workflow. **You must approve this manually every time.**

### How to safely re-trigger a failed publish step

If containers or CLI publish fails after the GitHub Release was already created:

```bash
# Re-trigger CLI publish (version must match package.json on the release branch)
gh workflow run release-cli.yaml \
  --repo syntropic137/syntropic137 \
  --ref release \
  -f version=vX.Y.Z \
  -f dry_run=false

# Re-trigger containers publish
gh workflow run release-containers.yaml \
  --repo syntropic137/syntropic137 \
  --ref release \
  -f version=vX.Y.Z \
  -f dry_run=false
```

Both commands must be run against `--ref release`. Any other ref will be rejected by the branch guard.

### Do not create GitHub Releases manually

Creating a release via the GitHub UI, `gh release create`, or any automated tool does NOT trigger publishing (by design). It will create the tag and GitHub Release but nothing will be built or published. The only way to publish is through the `release-create.yml` orchestrator.

## Known Gotchas

- **npm E404 on scoped packages:** npm returns E404 on PUT for scoped packages when auth fails. This is misleading - it means "not authenticated", not "package not found".
- **npm Trusted Publishing version requirement:** OIDC-based registry auth requires npm >= 11.5.1. Older npm versions only use OIDC for Sigstore provenance signing, NOT for registry authentication.
- **Missing README on npmjs.com:** The `files` array in `package.json` must explicitly include `README.md` or it will not appear on the npm package page.
- **GITHUB_TOKEN loop prevention:** Releases and events created by `GITHUB_TOKEN` do NOT trigger other workflows (GitHub's anti-loop mechanism). That is why `release-create.yml` uses reusable workflow calls (`workflow_call`) instead of relying on `release.published` events.
- **Org-level Actions permission gates repo setting:** The GitHub org-level "Allow Actions to create and approve pull requests" setting gates the repo-level setting. If the checkbox is grayed out at repo level, check org settings first.
- **PAT permissions for `gh workflow run`:** A PAT used for `gh workflow run` needs Contents: Read-only in addition to Actions: Read & Write. The GraphQL `defaultBranchRef` resolution requires Contents access.
