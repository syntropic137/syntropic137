# Ubiquitous Language: orchestration

## Purpose

The vocabulary of the `orchestration` bounded context. These words have exactly
these meanings in code, in the API, in the CLI and in conversation. Where a term
here disagrees with any other document, this one is canonical.

This is the DOMAIN vocabulary. For event-sourcing patterns - Event, Aggregate,
Projection, Processor - see `es-glossary.md`. For the event store's own terms see
`lib/event-sourcing-platform/docs-site/docs/event-store/concepts/ubiquitous-language.md`.
A term belongs here when it names something this system's users talk about, and
there when it names a mechanism the platform provides.

Every bounded context has one of these, named
`<bounded-context>-ubiquitous-language.md`. See AGENTS.md, "Ubiquitous Language".

A word may mean something different in another context and that is not a
conflict: `resume` here is not `resume` in `github`, where it un-pauses a
Trigger Rule. One meaning per context is the rule, not one meaning globally.

---

## Execution

One run of one Workflow, identified by an `exec-` id, recorded as an event
stream. An Execution is never rewritten: its history is the record of what
happened, including how it ended.

Statuses: `not_started`, `running`, `completed`, `failed`, `cancelled`,
`interrupted`. The last four are terminal. `queued` is not one of them: it
describes a start that has no Execution yet (see Queued Start). There is no paused Execution - see
"Words we do not use".

`interrupted` is what the platform records when it shuts down under a running
Execution (#1381). The in-flight Phase's unpushed work is saved to a quarantine
ref first. Nobody decided the work should stop, so it can be resumed, like
`failed`. When the shutdown budget (`SYN_EXECUTION_INTERRUPT_BUDGET_S`) runs
out before the event is written, the Execution stays `running`, and the next
start's reconciliation fails it as `OrphanedByRestart`.

## Task

What an Execution was asked to do: the free text it was dispatched with, which
is what `$ARGUMENTS` resolves to in a Phase prompt. It is folded into the
Execution's inputs under the `task` key before `WorkflowExecutionStarted` is
written, and read back out by one derivation, `dispatched_task`, so the
execution list and the execution page cannot disagree about it (#1307, #1075).
An Execution with no Task was asked nothing, which is a real answer and not a
Task nobody recorded. The list shows `task_display`, the Task as one line of at
most 80 characters, and never the other inputs.

## Phase

One step of a Workflow inside an Execution, with its own timeout and its own
Workspace. What runs it is its Phase Kind: an agent Phase has an agent, a model
and a prompt; a Command Phase has none of the three. Phases run in a total
order given by `order`, which `WorkflowDefinition.from_yaml` guarantees is
unique per Workflow.

`RUN_AGENT` is the to-do action for "run the Phase's runner": the agent for an
agent Phase, the steps for a Command Phase (ADR-078 D3). The name predates
kinds and was kept so routing needs no to-do projection version bump.

A Phase is completed only when the Execution recorded it so. A Phase that
started and did not complete has no partial credit: there is no mid-phase
resume.

## Phase Kind

What runs a Phase (`PhaseKind`): `agent`, the default and every Phase that
declares nothing, or `command`. A field the kind does not apply, such as a
prompt on a command Phase or `commands` on an agent one, is refused at parse
and again on a stored template (ADR-078 D2).

## Command Phase

A Phase that runs the author's Command Steps in its Workspace instead of an
agent, at 0 tokens (ADR-078). It has no agent session, no model credential and
no Lane 2 cost rows; it keeps the Phase's repository credentials. Its record is
`PhaseCommandsCompleted`, its primary artifact `commands.json`, and its
verdict is decided by the aggregate at collection: a failed gate ends the
Execution with Failure Classification `gate`. Not a Scripted Agent: that one
pretends to be an agent for load tests, and a Command Phase is honestly not one.

## Command Step

One fixed shell line of a Command Phase (`CommandStep`), run as `sh -c` in
`/workspace`, never templated. It has a file-name-safe `name` (its log is
`commands/<name>.log`), an optional own `timeout_seconds`, and `allow_failure`,
which excuses its exit code and its own timeout but never the Phase Deadline.
How it ended is a `CommandStepOutcome`: `passed`, `failed`, `timed_out`,
`skipped`, `interrupted` or `failed_to_start`.

## PhaseCommandsCompleted

The Lane 1 event a Command Phase's steps record (ADR-078 D5): every step's
outcome, exit code and duration, `success` and `timed_out`, and no session,
provider or model. The to-do list goes on to collection whatever it says, so a
failed build's logs are kept; a lost Workspace, in process or across a
restart of the API, rebuilds `commands.json` from it with `tails_lost: true`
(D6, #2169).

## Gate Failure

Failure Classification `gate`: a Command Step the author declared said no, by
a non-zero exit, its own timeout or the Phase Deadline. The platform worked as
designed, so it is kept out of `platform`; a step the platform could not start
is `platform`. Counted as a Trial fail, not an Infra Error.

## Failure Streak

How many Executions of one Workflow have failed in a row, classified
`platform` or `unclassified`, since its last completed Execution (#1569). A
completion resets it to zero. `task`, `correct_refusal` and Gate Failure
neither extend nor reset it: the platform worked and the answer was no.
Cancelled and interrupted Executions do neither: they ended before they could
succeed or fail. Read model: `failure_streak`.

## Failure Streak Threshold

The Failure Streak length at which a trigger may no longer dispatch that
Workflow (`SYN_POLLING_FAILURE_STREAK_THRESHOLD`, default 5, 0 turns it off;
#1569). Such a dispatch is a **refused dispatch**, recorded on the trigger's
dispatch record as `failed` with a reason starting `failure_streak` that names
the streak length, the threshold and the last failed Executions. Only automatic
(trigger-fired) dispatch is refused. A manual run is never refused: a completed
Execution is the only thing that resets the streak, so it is the way out.

## Phase Deadline

When a Phase's agent is killed on its timeout (#1546). The clock starts when
the Phase's workspace is ready (`WorkspaceProvisionedForPhase`), not at
`PhaseStarted`, so the deadline is `provisioned_at` plus the effective timeout,
NOT the Phase's start plus it. The agent is told the same deadline as
`SYN_PHASE_DEADLINE`. Upstream-busy retries inside one run share it; a retried
Phase is provisioned again and gets a new one. It is derived, never recorded as
its own event: the facts it is made of are already events.
A Command Phase's deadline is one monotonic clock started as its first Command
Step starts; each step gets at most what remains (ADR-078 D4).

## Phase Cost Limit

The most a Phase may spend, in USD, before its agent is stopped (`max_cost_usd`,
#1376). The cost-axis twin of the timeout: a Phase fanning out to parallel
subagents turns a time bound into an unbounded cost. Spend is the per-turn
usage on the agent's own stream, priced by `price_tokens` (the same pricing the
execution's cost is built from), and one limit covers every attempt of the
Phase. Crossing it fails the Phase with `cost limit USD X exceeded at USD Y`: a
failure, not a cancel, so the Execution is resumable like one whose Phase hit
its deadline. Checked per turn, not reserved before each call, so turns already
in flight can land above it. Claude only: `codex exec` reports usage once, when
its run has ended, so a limit on a codex Phase could never stop it and is
refused at install. Not a separate budget from the
[Execution Budget](#execution-budget), which counts concurrent Executions, not
money.

## Platform Access

What a Phase's workspace may do against the Syntropic137 API, declared per
Phase as `platform_access` (ADR-072, #1744). It is carried as the scope of the
platform token minted for that Phase's workspace, and it dies with the Phase.
`read` is the default and reads executions, sessions, artifacts, evals and
insights. `eval` adds exactly two writes, both into the eval the Phase's own
Execution belongs to: launching a workflow into that eval, and scoring a run
of it. An `eval` Phase whose Execution is in no eval can write nothing. A Phase that declares nothing is
`read`. The declaration is per Phase, not per Workflow, so the one Phase that
scores does not lend that power to the others.

## Phase Recipe

The agent recipe a Phase runs with, declared per Phase as `recipe` (ADR-082): the
name of a folder in the operator's recipes (`SYN_RECIPES_DIR`). The recipe's agent
whose harness is the Phase's provider gives the Phase instructions, put before its
prompt, and tools: the program `tool` in the workspace, which the platform answers
from outside. The workflow only names the recipe. What a tool runs comes from the
operator's registry, and a workflow whose recipe or tools are not there is refused
before it starts. Such a Phase needs exactly one repository, checked out, and
cannot have a fallback agent. The recipe's hooks are applied to the agent, and a Phase
whose workspace cannot enforce them is refused before the agent starts (ADR-081 D7);
such a Phase cannot delegate either. The checks that would decide after the agent has
ended, its **exit gates**, are not run yet, and the Phase says so in its
`recipe_hooks` observation. Its tools end with the Phase. The record says what
passed for exactly the last files; nothing gates on that record yet.

## Workspace Resource Request

What a Phase asks its workspace to be beyond the deployment default, declared
per Phase as `resources` (`WorkspaceResourceRequest`, okrs-51p.30). Today it
holds two fields, `memory_mb` and `pids_limit`. A Phase that declares nothing
gets the deployment defaults (`SYN_WORKSPACE_MEMORY_LIMIT_MB`,
`SYN_WORKSPACE_PIDS_LIMIT`). Per Phase, not per
Workflow, because a workspace is per Phase: a build that needs 12 GB does not
hold 12 GB through the review Phases after it. It is a **request**, not a
limit the Phase sets: the deployment decides whether it fits the
[Workspace Memory Ceiling](#workspace-memory-ceiling) and the
[Workspace Pids Ceiling](#workspace-pids-ceiling). Pinned with the Phase
in `WorkflowExecutionStarted.pinned_phases`, so a resume runs under the same
request, and the memory and pids limit the container was actually given are
recorded on `WorkspaceCreated.security_settings`.

## Workspace Memory Ceiling

The most memory one Phase may request on this deployment
(`SYN_WORKSPACE_MEMORY_MAX_MB`; unset means the default, so nothing above it).
A request above it is **refused, never clamped**, at install (every install and
update path, in `CreateWorkflowTemplateHandler`), at start (a 422 before any
Phase is paid for), at resume (a 422 before the parent's one resume is spent,
for the Phases the resume would run) and at provisioning: a workspace given less
memory than it declared is OOM-killed mid-run, and that reads as a code bug.

## Workspace Pids Limit

How many processes and threads one workspace container may hold
(`--pids-limit`; `SecurityPolicy.pids_limit`). The deployment default is
`SYN_WORKSPACE_PIDS_LIMIT` (256, the value agentic-workspace used to apply on
its own); a Phase may request more with `resources.pids_limit` (floor 64).
Threads count, which is why parallel test suites hit it. Not a share of the
host: unlike memory, a higher limit does not reserve anything from the
[Workspace Memory Ledger](#workspace-memory-ledger) or count as more than one
Execution.

## Workspace Pids Ceiling

The highest [Workspace Pids Limit](#workspace-pids-limit) one Phase may request
on this deployment (`SYN_WORKSPACE_PIDS_MAX`; unset means 1024, or the
default limit if that is higher). Refused, never clamped, at the same four points as the
[Workspace Memory Ceiling](#workspace-memory-ceiling): a build given fewer pids
than it declared fails late with EAGAIN ("Resource temporarily
unavailable"), which reads as a code bug.

## Workspace Memory Ledger

How much workspace memory one Executor has handed out (`WorkspaceMemoryLedger`,
okrs-51p.30). The [Execution Budget](#execution-budget) counts Executions, which
was exact while every workspace had the same limit; once a Phase can request
more, one Execution is no longer one unit of host. Every workspace reserves its
memory here before its container exists and gives it back only once teardown
**shows the container gone**. A teardown that failed or was interrupted
**leaks** the reservation: it stays charged, logged at ERROR, until a reap that
already exists proves the container gone (the host's labelled reap with the Run
Queue on; the startup reap, before an empty ledger, with it off).
Capacity is `SYN_EXECUTION_MAX_CONCURRENT x SYN_WORKSPACE_MEMORY_LIMIT_MB`, so
with no requests it never makes anyone wait that the budget would not, and a
16 GB Phase on a 4 GB default waits for four shares. First come, first served:
a small workspace never passes a large one that is waiting. A request larger
than the whole capacity runs alone rather than never. Reserves the
**request** (a ceiling), unlike [Run Demand](#run-demand), which is measured:
a request is the author saying the profile understates this Phase. Per
process and not durable, like the budget.

## Phase Profile

What a Phase of one type usually uses, read over every Phase of a Workflow in a
window (#1716): per model, p50/p90 input, output, cache-write and cache-read
tokens and cost; per Phase, p50/p90/p95 CPU-seconds, wall-seconds, CPU-seconds
per wall-second, throttled seconds, memory peak and disk at teardown, each with
the `n` it stands on and coverage counts for Phases that recorded no usage; and
how many Phases were [OOM-killed](#oom-killed), were not, or are unknown, with
every OOM-killed Phase named by Execution and its memory peak. A "phase type" is a Phase id:
every Execution of a Workflow runs the same Phase definitions. Lane 2 only:
read from observations, never from an aggregate. Below ten Phases a percentile
reads `insufficient`. Sizes the capacity model and the
[Execution Budget](#execution-budget); it is not itself a limit.

## Shipped

What agents put into repositories over a window of UTC days, counted only
where an Execution is the author (`GET /metrics/shipped`, `syn metrics
shipped`, the Overview's "Shipped by agents" block). Five tiles, each a window
total, the total of the window of equal length immediately before it, a delta
and one value per day: commits, PRs opened, PRs merged,
[Merge Rate](#merge-rate) and [Repos Touched](#repos-touched). Never the
owner's own work:

- a **commit** is a distinct sha from a `git_commit` hook event in an
  Execution's own stream, attributed to the repository the run cloned under
  that directory name.
- a **PR opened** is a PR a run created: a successful `gh pr create` that is
  the LAST command of the call (so the call's exit status is its own; not
  quoted text, not `--dry-run`), whose output ends in the new PR's URL; a
  trailing `&&` chain of creates records each. Parsed once, at ingestion, from
  the full command and output.
- a **PR merged** is a merge of one of those PRs, seen by the GitHub event
  pipeline (`pull_request`, action `closed`, merged; webhooks and Events API),
  counted on the UTC day of `merged_at`. A merge of a PR no run created is
  not shipped.

## Shipped Ledger

Where shipped facts are kept, once each, by identity (sha; repository and PR
number), with the repository aliases (slug and stable id) that let a PR opened
under one slug match its merge reported under another after a rename or
transfer. The facts are the record and are never reset: merges have no other
source. The daily rollup `shipped_daily` (one row per UTC day x repository x
workflow) is derived from them, recomputed for every key a write touches and
rebuilt whole when its version changes; the read path reads only it. When two
observations claim one fact, the earliest owns it, ties to the smaller
execution id, whatever order they arrive in. Lane 2, beside the telemetry it
comes from; filled from Lane 2 history by a paged, resumable backfill that
keeps sessions it cannot attribute yet and retries them. **Unclear:** merges
before the merge recorder ran, and PRs a run opens without `gh pr create`,
are not in it (#1852).

## Merge Rate

A cohort conversion: of the run PRs OPENED in the window, the share merged by
now, as a percent from 0 to 100 (never a throughput ratio, which exceeds 100
when older PRs merge). The previous window's rate asks the same of its own
cohort, as of now. Its delta is in percentage points ("+5 pts"), not a relative
change. Null when no PR was opened: no data is not 0%.

## Repos Touched

Distinct `owner/name` repositories with a commit, PR opened or PR merged in the
window. A distinct count, never a sum of the daily series: one repo touched on
ten days is one repo touched. Its delta is a plain count ("+3").

## Quota Exhaustion

An upstream failure of kind `quota` (PC-83): the provider's usage allowance for
our account is spent until a reset it names ("try again at Oct 9th, 2026 9:10
PM", or claude's "You've hit your weekly limit · resets Oct 15, 8am (UTC)").
Distinct from capacity, which returns in seconds: a quota returns on a calendar
date, so it is never retried. It hands the Phase to its
[Fallback Agent](#fallback-agent) when it has one; otherwise the Phase fails
with `<provider> quota exhausted until <resets_at>`. **resets_at** is when the
provider says the allowance returns, always UTC. It is unstated when the
provider named no time, or named one that could not be placed. Claude names
its reset without a year, so it is placed at the first matching time after the
reason was read. Recognising either provider's quota is harness knowledge:
agentic-workspace's harness classifiers own it, and this context only maps
their answer to its own kind (#1605).

## Upstream Retry

A same-agent re-run of a Phase attempt that failed on a transient upstream
kind (`capacity`, `rate_limited`) before it showed any activity, inside the same
Phase and Execution (#1303). Bounded at three attempts, separated by a jittered
backoff (30-60s, then 60-120s), all drawn from the one
[Phase Deadline](#phase-deadline) (#1882). Each is recorded as an
`upstream_retry` observation: Lane 2 telemetry, counted per provider and model
at `GET /observability/upstream-retries`, never read back to decide anything.
Not a [Resume](#resume): no new Execution, and no lineage to follow.

## Content Refusal

An upstream failure of kind `refusal`: the provider's content or safety filter
declined the request itself, before or while the model worked on it ("This
content was flagged for possible cybersecurity risk", exec-898cd870650e). It is
not the agent's answer and says nothing about the change: the same request is
routinely served by another provider's model. Resending it to the same filter
gets the same verdict, so it is never retried; it hands the Phase to its
[Fallback Agent](#fallback-agent), under the same rule as a capacity or quota
failure. Recognised by agentic-workspace's harness classifiers (#1605); codex's
only inside its own fault line. **Unclear:** no real
claude refusal output exists in this repo or its submodules, so a claude
refusal is not yet recognised and reads as `unknown`. A refusal that arrives
after the agent only read, searched or spoke still falls back: that is not
[Attempt Work](#attempt-work) (#1825).

## Capture Degraded

A Phase whose workspace started with session capture switched off: the
session-store capability's start-up checks failed (e.g. `store_reachable`), so
agentic-workspace degraded it rather than failing the workspace (AW #27). The
Phase runs and completes normally; its transcripts never reach the store. The
cause is the capability's own `capability_status` verdict (`ready`,
`degraded`, `failed`), read from the workspace's audit row as the agent
launches and recorded then as its own `capability_status` observation, so the
Phase reads as degraded while it runs and keeps that explanation if it never
reaches teardown. The teardown capture verdict reads it again, and its state
then reads `degraded` instead of an unexplained `failed`, `incomplete` or
`unknown`. It still needs a backfill:
degraded is explained, not settled. A verdict that cannot be read is unknown,
never degraded, and never fails the Phase. Not `capture failed`, which means
capture was on and the export broke (#1516).

## Provision Step Timeout

A provisioning step that ran inside the workspace and did not finish before its
deadline (`ProvisionStepTimeoutError`, PC-126). The steps are named by
`ProvisionStep`: `secret_injection` (the ADR-024 setup script, including the
repository clones), `skill_install` (one `skills add`), `codex_sandbox_probe`
and `checkout_verification` (the read-only git reads of each cloned
repository's HEAD). A timeout says the host was too loaded to answer, not that
the step is broken. So it is recorded as an upstream failure of kind
`unavailable`: transient, and the Execution is resumable. A skill install, a
sandbox probe or a checkout verification is retried once in place. A skill
install's retry comes only after the timed-out installer is killed inside the
container: the deadline ends the `docker exec` client, not the installer, and
the installer deletes its destination before copying, so two of them must
never run at once. The setup script is not retried, because a clone killed
mid-transfer would be skipped by the re-run. Resuming provisions a fresh
workspace instead. Each deadline is a Setting.

## Workspace Runtime

The OCI runtime a workspace container runs under: `runc`, `gvisor`, `kata` (a
Kata Containers VM, run through Docker's runtime seam) or `sysbox`. An operator
**requests** one with the `SYN_WORKSPACE_RUNTIME` Setting. Unset means
**auto**: agentic-workspace picks gVisor when Docker has it registered and runc
otherwise. The **effective** runtime is what agentic-workspace's resolver
actually launched the container with. Syntropic137 never decides or detects it,
it only reads the answer back (`IsolationRuntime` on the `IsolationHandle`). An
explicit request Docker cannot honour fails the workspace; it never falls back
to runc. The effective runtime is Lane 2 telemetry, one `Workspace runtime` log
line per workspace, and does not reach an aggregate.

## Workspace Credential Policy

Whether a workspace may hold the host's credentials (`WorkspaceCredentialPolicy`,
#1914). It is a port the orchestration context owns, fixed per backend by its
[Backend Kit](#backend-kit) and never chosen per run, because a workflow cannot
say "this phase needs no credential": a Scripted Agent runs under the same
`claude` or `codex` provider as a real agent. Every credential source asks the
policy. Those sources are the sidecar and token injection at `create_workspace`,
the platform grant, the setup secrets (GitHub App tokens, Claude and Codex auth),
the Claude credential in the agent env, and the session-store write token.
There are two policies:

- **HostCredentials**: every configured host credential is supplied. This is
  the behaviour from before the policy existed.
- **NoCredentials**: nothing from the host reaches the workspace. A phase with
  repositories is refused before a workspace exists, because a repository
  always means a GitHub credential (`clone_repos: false` still credentials it).

## Backend Kit

The one composition point for a workspace backend (`BackendKit`, #1914). Built
once at wiring, it owns every decision that differs between backends: which
image may run and how it is verified, whether sessions are captured, the
[Workspace Credential Policy](#workspace-credential-policy), and the isolation
type reported on the handle. A NoCredentials kit starts only with an image
approved for credential-free runs. Two kits exist:

- **Docker kit**: the default. No credential-free image is pinned yet, so a
  NoCredentials Docker kit cannot start.
- **E2B kit** (#1915, experimental, off unless `SYN_E2B_ENABLED`): always
  NoCredentials, never captures, and its one approved image is its
  [E2B Template](#e2b-template). It also carries the template's CPU and memory,
  refusing a workspace that asks for more, and reads files back through the
  provider because the workspace disk is not on this host.

## E2B Template

The pre-built E2B image every E2B workspace starts from (`SYN_E2B_TEMPLATE`,
#1915), built from the pinned workspace image by agentic-workspace's
`build_template`, which verifies the image digest at build time. E2B sizes a
sandbox by its template, not per request, so the template's CPU and memory are
a ceiling, not a request. Not an OCI image reference: nothing is
cosign-verified when a workspace starts from it.

## Image Manifest

What a workspace image says about itself: `/opt/agentic/version.json`, read
off the running workspace through the provider's file transfer on every
backend (#1913), and recorded per phase on `WorkspaceProvisionedForPhase` as
an **image manifest reading** (`ImageManifestReading`). A reading is exactly
one of three states, never collapsed:

- **read** - the file was there and was a manifest; every field is required,
  none is defaulted;
- **absent** - the workspace has no manifest file. Not an error: no image
  ships one yet (AgentParadise/agentic-workspace#93);
- **unreadable** - the transfer failed, or the file was not a manifest. The
  reason is recorded with it; when the provider refused the file, the
  **file refusal** itself is recorded too (`refusal`).

Provenance, so Lane 1: it is needed after a restart. The `WorkspaceAggregate`
also sees it but is never saved, so it is not provenance. Its
`manifest_digest` is the hash of the build's `manifest.yaml`, not an OCI image
digest, and is never compared with `PINNED_DIGESTS`.

**Unclear:** the expected manifest hash a reading should be compared with
does not exist yet, for Docker or E2B (#1913, blocked on
AgentParadise/agentic-workspace#93), so a reading is recorded, not checked.

## File Refusal

When a workspace's files are read, the provider refuses some entries instead
of returning them. It refuses links, special files, and anything past a read
limit. A **file refusal** (`FileRefusal`) names the path and a typed
reason. A refused file is never recorded as an absent file or an empty one.
Every backend reads through the provider, Docker included (#1913).

The **refusal policy** for a phase's output:

- **a refused file** is recorded on `ArtifactsCollectedForPhase.refused_files`
  (`WorkflowExecutionAggregate.refused_files_for`), and the rest of the output
  is collected;
- **an incomplete walk** (`entry_limit_exceeded`, `depth_exceeded`) fails the
  collection (`OutputCollectionIncompleteError`). The walk stopped, so nobody
  knows which files it missed.

The output kept from a phase that will not complete (failed, cancelled,
interrupted) is best effort, but its refusals are not: they are recorded on
`OutputFilesRefusedForPhase` before the phase's outcome, and read back through
the same `refused_files_for`. A walk that stopped keeps nothing as if it were
whole, and records what stopped it. A refused image manifest records every
refusal the read returned on its UNREADABLE reading (`ImageManifestReading.refusals`).

## Fallback Agent

The agent (provider and model) a Phase declares under `fallback_agent`, to be
re-run on once when its own agent's upstream could not serve it: capacity that
outlived every retry, a Quota Exhaustion (PC-83), or a
[Content Refusal](#content-refusal). The Phase's tools, budget
and sandbox bind the fallback too, so the provider rules that refuse an `agent`
refuse a `fallback_agent` at install. Acted on at execution (#1663): one
attempt, only when the primary's failed attempt did no
[Attempt Work](#attempt-work), drawn from the same phase deadline as every
attempt before it. The SDLC workflows declare claude/opus as the fallback of
their codex verifiers; a verifier that ran on it says so in its report, because
the review was then not cross-family, and the phase's completion records the
fallback's provider and model as the agent that produced it.

## Attempt Work

What a failed attempt did that a run of a different agent, from the top in the
same workspace, would redo or overwrite: anything that may have changed the
workspace or the world beyond it. File edits, commits, pushes, any shell
command not recognised in full as read-only, hook and subagent events, and any
stream shape the parser does not know are all work. The model's words
(assistant text, thinking, codex `reasoning` and `agent_message` items) and
tool calls recognised as read-only (`Read`, `Grep`, `Glob`, `LS`, and shell
commands such as `cat`, `rg --no-config`, `sed -n 1,80p`,
`git --no-pager diff --no-ext-diff --no-textconv`, `gh pr view`) are not.
Measured by `ObservabilityCollector.may_have_written`, with the read-only
recognition in `side_effect_free`. It fails safe: only a positive recognition
says "no work". It decides the [Fallback Agent](#fallback-agent) only. A
same-agent retry of a busy upstream asks the broader question, whether the
attempt showed any activity at all (#1303), because it resends the same prompt.

A shell command is read-only only when its WHOLE line is: a background `&`, a
redirect to anything but exactly `/dev/null`, or a git option that runs
another program (`--ext-diff`, `--textconv`, `--filters`, `-O`) makes it work.
A command's side effects are what IT runs, including any program its
configuration names, whoever installed that configuration and whenever. A plain
`git diff` runs a configured `diff.external` driver, textconv filter or pager,
so it is work; it is read-only only when it switches each of those off
(`--no-pager`, `--no-ext-diff`, `--no-textconv`, and `--no-show-signature` for
`log` and `show`). `git status` is always work: it runs `core.fsmonitor`, and
no option turns that off. `rg` is read-only only with `--no-config`, since its
config file can add `--pre`. Installing configuration (`git config`, `export`,
`VAR=value cmd`) is work as well.

## Review Verdict

What a reviewing Phase concluded about the change in front of it: `certified`
(nothing blocks it) or `blocked` (something must be fixed first). The Phase
REPORTS it, as `review_verdict` in its TASK_RESULT block; the Execution
DECIDES on it. `certified` ends the repair loop: every Phase before the
Workflow's final Phase becomes a Skipped Phase. `blocked`, or no verdict, runs
the next Phase by `order`. A word other than exactly `certified` or `blocked`
is no verdict - it never skips anything.

Not `success`. A Phase that finished a review that blocks the change
succeeded; its verdict is `blocked`.

A Phase that declares `requires_verdict` MUST report one (PC-116): with no
verdict it fails ("verify produced no verdict") instead of advancing by
`order`, because for a review, silence and `blocked` would otherwise look the
same. A Phase without the declaration keeps the rule above.

## Head Verdict

A Review Verdict as given on one commit (`head_sha`), by the Execution that
gave it (#2057). A verdict says nothing about a commit pushed after it. The
head is a full 40-hex commit id, lowercased; a blank or abbreviated SHA is
refused, never matched loosely.

## Ready Override

A recorded decision to clear one head without a `certified` Head Verdict on it:
the head, a reason and the evidence it rests on, none blank. The only way past
a `blocked` or unreviewed head; a PR comment is not one.

## Ready Clearance

Whether a PR head may be marked ready and merged (`clear_for_ready`). Only Head
Verdicts and Ready Overrides on that head count, and the latest recorded one
decides: `certified` or an override clears, `blocked` or nothing refuses
(`no_verdict`). Read in recorded order, never by timestamp. "Ready" means
cleared; it does not mean "finalize ran".

## Skipped Phase

A Phase the Execution decided will never run, because a Review Verdict made it
unnecessary. Recorded on the `NextPhaseReady` decision as `skipped_phase_ids`.
Never started, never completed, never billed.

A Resume carries the skips before its Resume Phase forward as
`inherited_skipped_phase_ids`: a Skipped Phase is not a gap in the completed
prefix, so a Resume neither runs it nor counts it as work still to do (#1681).

## Unresolved Findings

How a `completed` Execution ended when its last Review Verdict was `blocked`:
every repair round the Workflow allows ran, and the last review still refused
the change. Recorded as `review_verdict: blocked` on `WorkflowCompleted`, and
visible on the execution detail API. A `completed` Execution with
`review_verdict: certified` is a certified one; with none, nothing reviewed it.

A status, deliberately not: the run did not fail - every Phase did its job -
and the bound was the Workflow's own decision.

Continuable by a Resume. A `completed` Execution is resumable only when it
ended with Unresolved Findings, and then not at its first unfinished Phase
(there is none) but at its Repair Point: the Phase before the Review that
blocked it - the last round's fix. The Resume inherits every Phase before the
Repair Point and re-runs that round against the findings still open, then its
review and everything after. That fix already ran and may have pushed, so the
Resume must acknowledge external effects. A `completed` Execution that
certified, or that nothing reviewed, still has nothing to resume.

## Repair Point

Where a Resume of an Execution with Unresolved Findings starts: the Phase
immediately before the Phase whose `blocked` verdict the run ended on. Decided
by the aggregate from its replayed Review Verdicts (`ReviewRecord.repair_point`),
never by the caller.

## Delegation

A phase's agent handing part of its work to the **other** harness: a claude
phase to codex, a codex phase to claude. The delegate is a cross-harness child
that reports itself through the platform's `syn-delegate` shim; a harness's
own native subagents are not delegation. The provider alone decides where a
delegate goes, so a phase never names its delegate's harness
(`DELEGATION_TARGET_BY_PRIMARY`).

- **Delegation permission** (`agent.allow_delegation`): the agent MAY
  delegate. Both harnesses' auth is staged. Never gated: a permitted phase
  whose agent did the work itself completed.
- **Required delegation** (`agent.require_delegation`, `AgentConfiguration.require_delegation`):
  the phase MUST delegate. It completes only when a delegate to its
  **required delegate** - the other harness (`AgentConfiguration.required_delegate`) -
  reported success. A delegate to any other harness does not count. Implies
  the permission.
- **Delegation failure** (`DelegationFailure`): the typed account of a
  required delegation that did not happen - `not_attempted` (no delegate to
  the required harness), `failed` (every one failed or never finished),
  `unverifiable` (the record could not be read). Platform-observed, never the
  agent's word (#894).

## Workflow

The definition a run is made from - its Phases and their configuration.
Mutable: installing a Workflow replaces it. An Execution therefore PINS what it
needs rather than reading the Workflow later.

## Declared Skill

A skill a Workflow names, once, with where it names it: the Phases that list
it themselves (`phase_ids`), and whether it is declared at **workflow scope**,
which gives it to every Phase. The two are kept apart: "this Phase asked for
it" and "the Workflow gave it to every Phase" are different facts. One skill is
one `(source, version, name)`, the identity `SkillRef` compares by, so two
versions of a skill are two Declared Skills. Carried on the workflow list as
`skills` (`WorkflowSkillSummary`) so a list of Workflows needs no detail fetch
per Workflow.

## Resume

Continuing an Execution that DID NOT FINISH, by starting a new Execution that
inherits the Phases already completed and restarts at the first one that did
not. Or one that finished with Unresolved Findings, restarting at
its Repair Point.

Applies to `failed` and `interrupted` on request, and to `cancelled` only with
an explicit override - a cancel was a decision, and resuming past it needs a
fresh one.

The new Execution has its own id. The original stays exactly as it was,
including its terminal status, and records that it was resumed. One Resume per
Execution: "already resumed" is a fact about the original, so its stream's
optimistic concurrency is what makes two concurrent requests resolve to one.

`ResumeExecutionCommand` -> `ExecutionResumed` on the ORIGINAL's stream ->
`ResumeStartProcessManager` creates and starts the child. The event is the
decision; the start is a separate, idempotent step. Specified in ADR-014
section 7.

## Fork

Copying any Execution that has completed at least one Phase - INCLUDING a
`completed` one - into a new Execution that starts from a CHOSEN completed
Phase rather than from the first unfinished one.

Where Resume derives its starting point, a Fork is given one. Where Resume
carries the original configuration unchanged, a Fork exists in order to vary
something - a model, a prompt - against the same baseline.

**Not implemented.** Tracked as
[#1468](https://github.com/syntropic137/syntropic137/issues/1468), where it is
the substrate evals need: a fixed prefix and a varying suffix. The word is
reserved so the capability can be built without renaming anything. Until it
ships, an operation that continues unfinished work is a Resume and is called
one. `ci/fitness/code_quality/test_reserved_domain_words.py` fails if `fork`
reappears in this context before that issue claims it.

Until 2026-09-29 the code used `fork` for what this file calls Resume. See
ADR-014 section 7.

## Resume Lineage

The link between an Execution and its Resume, read both ways (#1881). On the
resumed Execution, `resumed_from` names the original and its Resume Phase,
projected from its own `WorkflowExecutionStarted`. On the original,
`resumed_as` names the resumed Execution, projected from its own
`ExecutionResumed`. One Resume per Execution, so `resumed_as` is one id, never
a list, and a chain of Resumes is a line: `latest_resumed_as` follows
`resumed_as` to its end, the run a reader of a failed original wants to open.

## Inherited Phase

A Phase a resumed Execution does not re-run, because the Execution it came from
completed it. Carries the artifact ids that Phase produced, and the id of the
Execution that actually produced them - which may be an ancestor further up a
chain of Resumes, not the immediate predecessor.

## Latest Collection

The ordered artifact ids a Phase's latest `ArtifactsCollectedForPhase` named
(`collected_artifact_ids`, #1006): exactly what it hands forward after a restart,
head first as the alias. A newer collection replaces it, a retry discards it;
a Phase without one predates the event, and its artifact rows are ranked.

## Declared Phase

A Phase an Execution set out to do, as its `WorkflowExecutionStarted` stated
it in `phase_definitions`. The same list `total_phases` counts. An Execution
started before those definitions were recorded (ISS-196) has none.

## Phase Plan

Every Declared Phase of an Execution, in order, each with where it stands:
the status it ran to here, `inherited`, `skipped`, or `pending`. Served on the
execution detail API as `phase_plan` (feedback cee46909). Not `phases`, which
holds only the Phases that started in this Execution.

## Pending Phase

A Declared Phase that has not started, is not an Inherited Phase and is not a
Skipped Phase: work still to come. Only ever a Phase Plan status; a Phase that
starts reports its own.

## Resume Phase

The Phase a resumed Execution starts at: the first Phase, in order, that the
original neither completed nor skipped. Restarted from its beginning.

A Resume Phase that had already STARTED in the original may have pushed or
published something, and re-running it repeats that, so resuming such an
Execution requires the operator to acknowledge it.

## Pin

A fact an Execution records about itself at start so it can be reproduced
without consulting anything mutable: the full runnable configuration of every
Phase, and the commit each repository was at.

A Pin is why a resumed Execution runs what the original ran even if the Workflow
has been edited since.

An Execution's workspaces are checked out at its pinned commits, so the commit
it records is the code it ran on, however far a branch moves while it runs. A
resumed Execution's pinned commits are the original's, so it also runs on the
code the original ran on. A pinned commit no branch or tag of origin still
reaches refuses the Phase; it is never swapped for the branch's head.
(#1458, ADR-058.)

## Declared Skill / Invoked Skill

A **Declared Skill** is one a Phase names in its `skills:`. The platform
installs it into the Phase's workspace and, for a claude Phase that scopes its
tools, grants the `Skill` tool so it can be invoked (#1269). The declared set
read back is the Phase's Pin, never the Workflow as it stands now.

An **Invoked Skill** is a declared or installed skill the agent actually called,
counted per call. Declaring is not using: a Phase can be given a skill and never
reach for it, and `phases[].skill_use.declared_not_invoked` names those.

The two harnesses differ and the difference is reported, not hidden. Claude
invokes a skill through its `Skill` tool, so the call is on the timeline and
skill use is **observed**. Codex has no `Skill` tool: its skills arrive as
context and their use leaves no signal, so a codex Phase reports skill use
**not observable**, never zero invocations. **Unavailable** means the Pin or the
timeline could not be read, so nothing is known either way.

Across an Execution (`skill_use` on the execution detail), a declared skill is
**never invoked** only when every Phase of the Execution was observed and none
invoked it. An agent can invoke a skill its Phase did not declare, so if any
Phase was not observable or unavailable and no observed Phase invoked it, its
use is **not known**: the same refusal to read an unobservable use as a
non-use, one level up.

## Starting Checkout

The commit each pinned repository was actually found at once a Phase's
workspace was provisioned, read back from the workspace rather than taken from
the request, and verified against its pin before the agent is given the
workspace. A repository not at its pin is a Checkout Mismatch and refuses the
Phase. A Continued Branch is held to its branch instead of its pin, since its
head may legitimately be past the pin: it must be at origin's fetched head of
that branch, and that head must contain the pin, or it too is a Checkout
Mismatch. Recorded on every Phase's provisioning; the Execution's Starting
Checkout is the first provisioning's, even when that one recorded none. (#967.)

A Phase's **Checked-out Commits** are its own latest provisioning's reading of
the same thing, served per Phase on the execution detail so a reader can see
which commit each Phase ran on; a retried Phase reports its fresh workspace's.
Not recorded is not the same as none: a run from before the reading served
null, never an empty list. (#1004.)

## Source Commit

The commit one repository was at when an Execution started, as its start
recorded it: its Pin for that repository, the default branch's head or an
eval's frozen baseline. A **Source Commit** names a repository and a commit
and nothing else: no ref is recorded, so none is shown. Its commit may be
unresolved (recorded, but nothing could resolve it), which is a different
statement from an Execution that recorded no Source Commits at all, as every
run before #1457 did. The execution detail serves both apart. (#1457, #1004.)

## Continued Branch

A branch a Resume Phase picks up rather than starting over: one the original's
failing attempt at that same Phase pushed to origin, confirmed at the resumed
Execution's start to be exactly where it was left, together with the PR open
from it. The Resume Phase is checked out at its head; every other Phase still
reads the pinned commit. Recorded on the resumed Execution's start. (#1513,
ADR-058.)

A branch the failing attempt made an Own Push to is also continued when origin's
head is not where the attempt was last seen but is any SHA it pushed there: the
Execution's own unverified commits, which the Resume Phase re-verifies at that
head before changing anything. (PC-128.)

## Own Push

A commit the running Phase's own workspace pushed to origin, recorded as
`PhaseCommitPushed` while the Phase runs, from the workspace's push hook. It
attributes the push to this Execution and nothing else: it does not say the push
landed, and it is not a Branch Observation, which records that a ref moved and
deliberately not who moved it. A Resume reads it to tell the Execution's own
commits from someone else's; a head that is not an Own Push is still
Abandoned. Recorded mid-Phase because the run it exists for, one orphaned by a
restart, never reaches the end of its Phase. Only a push git reports as an update of
an existing branch to the hook's commit is one: creating a branch names no
commit in git's output, so a creation is never an Own Push. (PC-128.)

## Abandoned Branch

A branch a Resume Phase could have continued and deliberately did not, because
it was deleted, force-pushed or moved, its PR was closed, or the forge could not
be asked. Recorded with that reason on the resumed Execution's start; the Phase
starts fresh and is told so. Never a silent omission. (#1513.)

## Quarantine Ref

Where a Phase's unpushed work is saved when the Phase ends without pushing it:
`refs/syn/lost/<execution>/<phase>`, outside every branch, fetched only on
purpose. A Quarantine Ref that LANDED is a fact on the Execution's stream: on
`WorkflowFailed` for a failure, and on `CancelledWorkQuarantined` for a
cancellation, which is recorded after the cancelled Phase's save has run
because `ExecutionCancelled` is written before it. Each carries a diffstat of
what the ref holds. The PR open from the Phase's branch is told once, by a
Quarantine Notice. (#1547.)

## Quarantine Notice

The one comment a PR gets naming the Quarantine Ref its run left behind, edited
rather than repeated when the Phase quarantines again. Owed until a PR exists
to receive it; with none yet, it is asked again on every live pass, and the
platform's clock tick guarantees a pass comes. (#1547.)

## Execution Lifecycle Notice

What the outside world is told when an Execution ends:
`ExecutionLifecycleNotice`. Exactly one is derived from each terminal event,
by `lifecycle_notice`, and none from any other event. It names the Execution,
its Workflow, its Execution Outcome and when it ended. A `failed` notice also
carries the Failure Classification and the error message. A `cancelled` one
carries the cancel reason, when one was given. No notice carries fields that
belong to another outcome. (#1661.)

**Unclear:** `interrupted` is terminal but owes no notice yet. The Execution can
be resumed, and whether to tell anyone about it is decided in #1661.

## Execution Outcome

How an Execution ended, from a notice's point of view: `completed`, `failed`
or `cancelled`. It is narrower than the Execution's status on purpose. It names
only the endings a notice is owed for.

## Execution Lifecycle Sink

Something outside the platform that is told an Execution ended, such as a
webhook or an ntfy topic. Its port is `ExecutionLifecycleSinkPort`. Delivery
MUST be idempotent per (execution, outcome), and it happens live only, never
while events are replayed: rebuilding a read model tells nobody anything.
The adapters are `WebhookExecutionLifecycleSink` and
`NtfyExecutionLifecycleSink`.

## Ntfy Execution Lifecycle Sink

`NtfyExecutionLifecycleSink`: the Execution Lifecycle Sink that publishes each
notice to one ntfy topic as a one-line phone notification, for example
`exec-1 failed (wf-9): platform`. `Title`, `Tags` and `Priority` follow the
Execution Outcome, and a failure is sent at a higher priority. It fails the
same way as the webhook sink: any reply but a 2xx raises
`LifecycleNoticeUndeliveredError`, and so does a timeout or a transport error.

**ntfy cannot dedupe.** The sink sends an `X-Sequence-ID` derived from the
record key (its SHA-256 hex, because ntfy refuses a `:`). Clients that support
sequence IDs replace the earlier notification, so a retry shows once. On
clients that do not, a notice retried after a crash may show twice. The access
token is optional and is never logged.

## Webhook Execution Lifecycle Sink

`WebhookExecutionLifecycleSink`: the Execution Lifecycle Sink that POSTs each
notice as JSON to one URL. Any reply but a 2xx, a timeout or a transport error
raises `LifecycleNoticeUndeliveredError`, so the notice stays owed. It never
retries by itself: the ProcessManager's next pass over owed records is the
retry. Two headers go with each POST:

- **`Idempotency-Key`**: `<execution_id>:<outcome>`, for example
  `exec-1:completed`. This is the same string a Lifecycle Notice Record is
  stored under. A receiver drops a key it has already seen, because a notice
  can be offered more than once.
- **`X-Syn-Signature-256`**: `sha256=<hex>`, an HMAC-SHA256 of the exact body
  bytes keyed by the shared secret. The receiver recomputes it over the bytes it
  received. Neither the secret nor the signature is ever logged.

## Execution Lifecycle Notice ProcessManager

`ExecutionLifecycleNoticeProcessManager`: the ProcessManager that tells an
Execution Lifecycle Sink how each Execution ended. Its projection side writes
one Lifecycle Notice Record per terminal event and nothing on a replay. Its
processor side runs live only, delivers each owed record, and marks it
delivered. A delivery the sink refused stays owed for the next pass. It
subscribes to the clock tick, so that pass also comes on a quiet system.
(#1661.)

## Lifecycle Notice Record

`LifecycleNoticeRecord`: one Execution Lifecycle Notice on the to-do list,
keyed by (execution, outcome), so one Execution that fails and then completes
owes two. Its Notice Delivery is `owed` until the sink accepts it, then
`delivered`. `delivered` is final: a replayed event never reopens it.

## Owed Cancelled Work

A cancelled Execution's landed Quarantine Refs that the event store refused to
take as `CancelledWorkQuarantined`, even after retries. They are kept in a
durable store, keyed by Execution and Phase, and the processor appends them at
the start of its next run. The row is removed after the event is on the
stream. A delete that fails leaves the row to be settled again. The aggregate
records a cancel's work once, so settling it twice still gives one fact.
(#1547.)

## Unrecorded Work

A cancel's landed Quarantine Refs that neither the event store nor the owed
store took. The cancelled result names them in `unrecorded_work`, so the cancel
is not reported as handled: the API turns that result into an execution failure
naming each ref and commit, never a cancelled summary. The processor holds them
in memory and its next run tries both stores again. A restart before then loses
that copy. The refs then survive only in that failure and the error log. (#1547.)

## Admission

The decision that an operation may proceed, recorded before any work begins.
Resuming is admitted or refused against the original's recorded state; the new
Execution is then created and started by a background processor.

An admitted Resume is not a started one. The two are separate facts, and a
successful API response reports the first.

## Execution Budget

How many Executions one Executor runs at once. It is sized at startup from
[Host Capacity](#host-capacity) and [Run Demand](#run-demand), and is never
more than `SYN_EXECUTION_MAX_CONCURRENT`; see [Binding Term](#binding-term). With the Run Queue off, that Executor is the API process itself.
ONE budget bounds every start path: a direct start, a trigger dispatch and the
start of a resumed Execution all claim a slot from it. Sized against memory,
not isolation: each running Execution costs the API memory, and an API killed
for exceeding its limit takes every Execution it hosts with it. (#1557.)

ADR-072 keeps the rule and moves the budget. Today it is a semaphore in each
API process. Under ADR-072 (D3, adopting epic #1612 Step 2) it becomes one
`execution_budget` row **per Executor**, holding that Executor's `capacity`,
`in_use` and `heartbeat_at`. A Claim takes its slot inside the same
transaction that locks the claiming Executor's own row, and only if
`in_use < capacity` there, so no host runs more than its own capacity. Global
capacity is the sum of the rows, a figure for reporting, not one anything
claims against. During a generation overlap or a restart the successor starts
at capacity 0 and receives the predecessor's capacity slot by slot as its runs
release their slots, so one machine's capacity is never counted twice.
`SYN_EXECUTION_MAX_CONCURRENT` seeds an Executor's capacity and is not a
second setting. Its value is measured from memory per running
Execution against the Executor's memory limit. A slot is in use while a run
row is `claimed`, `fencing` or `reaped`, so a crash can hold a slot but never
free one early. (ADR-072 D3, D12.)

Every budget row names its Executor Pool (`execution_budget.pool_id`). A
pool's capacity is the sum of its members' rows, reported and never claimed
against, exactly as global capacity is the sum of every row. (ADR-072 D13.)

## Host Capacity

What the host an Executor runs on has: CPU cores, physical memory and free
disk on the workspace volume, plus its CPU pressure (PSI `some avg60`). It is
read through `HostCapacityPort` at startup. It is NOT the workspace container limits
(`SYN_WORKSPACE_CPU_LIMIT`, `SYN_WORKSPACE_MEMORY_LIMIT_MB`). Those are ceilings
on one run, not facts about the host. (#1715.)

## Run Demand

What one running Execution uses, measured: the median CPU cores and the p95
peak memory and teardown disk, pooled over every phase that ended inside
`SYN_EXECUTION_PROFILE_WINDOW_DAYS` (the [Phase Profile](#phase-profile) data,
#1716). Each phase sample counts because an Execution holds one phase workspace at a time.
Below 10 measured phases there is no Run Demand. A small number is never
substituted for it. (#1715.)

## Binding Term

The term that set the [Execution Budget](#execution-budget) when it was sized
from [Host Capacity](#host-capacity) and [Run Demand](#run-demand). The budget is
`min(operator max, cpu, memory, disk)`, and the binding term names whichever
is smallest: `cpu`, `memory`, `disk` or `operator_max`. When no budget could
be computed, the budget is the operator max (`SYN_EXECUTION_MAX_CONCURRENT`),
and the binding term records the reason: `operator_max_no_profile`,
`operator_max_profiles_unreadable` or `operator_max_host_unreadable`. /health
reports it. (#1715.)

## Queued Start

An admitted start waiting for an Execution Budget slot. It has an id and no
event stream yet, so `queued` is not one of an Execution's statuses: the API
reports `queued` (and `starting`, once it holds a slot and before its stream
opens) from the budget and the start's to-do record, with its position, in
place of a 404. First come, first served. A start already queued in a process
is never queued twice there; across processes, the Execution's first write is
what refuses a second start.

The execution list reports Queued Starts too, as rows with status `queued`,
counted in `status_counts.queued` and selected by `status=queued` (PC-124).
A start waiting in this process is listed with its position; a direct start
whose Execution Request is still owed a start but held by no process is
listed from that record, with no position. A resume's record is keyed by its
parent, so an unheld resume is reported on the parent (`resume_start`), not
as a row. Withdrawing a queued resume is not yet possible (#1677).

## Execution Request

The durable record that a direct start (`POST /workflows/{id}/execute`) was
admitted: `ExecutionRequested`, on its own `ExecutionRequest` stream, written
BEFORE the caller is told 200 and carrying everything the start needs. The
Execution it names does not exist yet. `ExecutionRequestStartProcessManager`
starts it from this record whenever no process already holds it - after a
restart, or when the route's own task never ran - so an accepted start is
never lost while it queues. Resume starts work the same way, from the
parent's `ExecutionResumed`; both use one start to-do list (#1557).

Its stream id is `request-<execution id>` (`execution_request_id`), never the
execution id itself. The event store keys a stream by aggregate id alone, not
by type and id, so a request at the execution's id would BE the execution's
stream, and the start's NoStream write would refuse the run as a duplicate.
That shipped once and stopped every direct start (v0.33.2-beta.8, beta.9).

## Idempotency Key

What a caller names a direct start by so a retry starts nothing new (#2129).
With `idempotency_key`, the execution id is derived from the workflow and the
key (`execution_id_for_key`), so every start with that key writes the same
Execution Request stream and its NoStream guard admits exactly one. A later
start with the key is a **replay**: it answers with the recorded execution
(`replayed: true`) and admits nothing, even while maintenance holds the gate.
A start whose request differs from the recorded one (`same_request`: the key
itself, workflow, inputs, task, repos, tags, and the eval as chosen, not as
resolved) reused the key and is refused with 409. The request records the key,
and the derived id keeps 128 digest bits, so two keys that shared an id would
still be two starts, never a replay. Scoped per workflow: one key on two workflows is
two starts. The eval trial launcher's key is its trial tag.

## Withdraw

What cancelling a Queued Start does to its Execution Request (#1650):
`WithdrawExecutionRequest` -> `ExecutionRequestWithdrawn`, on the request's own
stream. A Queued Start has no Execution to cancel, so `cancel` on one withdraws
its request instead; on an Execution that exists, `cancel` is the Execution's
own and unchanged. Withdrawing twice records one withdrawal.

Withdraw decides about the request only. It does not know whether the
Execution started, and does not need to: both direct start paths read the
request again once they hold an Execution Budget slot, immediately before the
start, and a withdrawn one gives the slot straight back. A start already past
that read when the withdrawal lands still starts, and its own
`WorkflowExecutionStarted` outranks the withdrawal on the to-do list; that run
is cancelled as any other.

A queued Resume has no Execution Request: its only record is the parent's
`ExecutionResumed`. Cancelling one (#1677) withdraws it on the PARENT instead:
`WithdrawResume` -> `ExecutionResumeWithdrawn`, naming the child. The parent
stays resumed (the one-resume rule still holds), `StartResumeHandler` reads the
parent again once the child's start holds its slot and does not start a
withdrawn one, and the parent's `resume_start` record settles `withdrawn`.

## Withdrawn

A start to-do record's terminal status after `ExecutionRequestWithdrawn`, or a
resume start record's after `ExecutionResumeWithdrawn` (#1677).
Never offered again, and no later write walks it back to owed: it yields only
to `started`, as `failed` does. Rebuilt from the events alone on a restart, so a
withdrawn request is never started by a new process. The API reports a Queued
Start whose request is withdrawn as `cancelled`. Not an Execution status, for
the same reason `queued` is not: there is no Execution.

## Executor

The process role that runs Executions (`SYN_EXECUTION_PROCESS_ROLE=executor`,
which ADR-072 spells `SYN_PROCESS_ROLE`; `all`
runs it beside the API in one process). It Claims admitted Executions from the
Run Queue and runs each to a terminal status. The API process admits
Executions and never runs one. Implemented by `ExecutionHost`. One host has a
`host_id` and a generation (its image tag), recorded in `executor_hosts` and
on every container it creates (`syn.host_id`, `syn.host_generation`). The
Run Queue's value for a registered host is `ExecutorHost`: its `host_id`,
container, generation, Event Epoch and the Executor Pool it joins.
Specified in ADR-072.

An Executor is a host, not an Execution: nothing about an Execution's stream
says which Executor ran it.

## Executor Pool

A named group of Executors that share a Pool Priority, a provider, a region,
an Isolation Level and a set of Capabilities: one `executor_pools` row, the
port value `ExecutorPool`. Every Executor joins exactly one, named by
`SYN_EXECUTOR_POOL_ID` (default `default`), when it registers. Its capacity
and health are derived from its members' `execution_budget` rows and never
stored. Provider and Isolation Level come from what runs the workspaces, never
from a setting; region and Capabilities are operator facts.

A pool's definition is the row. An Executor declaring a different definition
for a pool is refused (`PoolDefinitionConflict`) while any other member is
live and not draining; once every other member is draining or gone, the
declaration overwrites the row. That is how a single-member pool is
redefined: change the setting and restart.

Always written in full, "Executor Pool". Bare "pool" means an asyncpg
connection pool in infrastructure code (the `pools` test fixture), and the
short word is left to it. (ADR-072 D13.)

## Pool Priority

The order Executor Pools are tried in: an integer an operator sets per pool
(`SYN_EXECUTOR_POOL_PRIORITY`), 0 first. Local Docker is 0; a second host and
a remote backend such as E2B take higher numbers. A lower-priority pool takes a
run only by Overflow, and a run every pool is too full for stays Queued. Never
"tier", though the owner's direction of 2026-10-14 used that word for it.
(ADR-072 D13, #1917.)

## Overflow

An Executor in a lower-priority Executor Pool claiming a run because every
higher-priority Executor that could take it is full for longer than the
Overflow Delay, draining, stale, or not claiming, and only when the claiming
pool has an Overflow Budget. A run that overflowed is
recorded as such on its row (`overflowed`), as telemetry, never as an event.
Placement is decided in the claim itself, never by a separate process. A run
that a higher Executor could not take anyway (another Event Epoch, or a
NoCredentials pool and an `agent` Workload) did not overflow. (ADR-072 D13,
#1917.)

## Overflow Budget

The operator's daily spend cap for an Executor Pool's Overflow, in whole USD
(`overflow_budget_usd_per_day`, `SYN_EXECUTOR_POOL_OVERFLOW_BUDGET_USD_PER_DAY`).
Fail-closed: a pool with no Overflow Budget claims only runs that no
**registered** higher-priority Executor could take, live or not. A higher
Executor that is draining (a pit stop), stale or dead keeps it idle, and the
runs wait; only `leave` (deregistration) or a restart in the same container
removes one. So an unbudgeted pool claims only when it is the top pool for the
run. A crashed higher host that never returns and never deregisters keeps it
idle for good. Declaring it is what
lets a paid pool such as E2B overflow. Recorded with the pool and not yet
metered; counting spend against it is #2024. Not the Execution Budget, which
is slots, not money. (ADR-072 D13, #1917.)

## Overflow Delay

How long a higher-priority Executor must have been **full** before a lower
pool may overflow past it: saturation duration, measured from that
Executor's `full_since`, not the run's age. Defined per Executor Pool
(`overflow_delay_s`, `SYN_EXECUTOR_POOL_OVERFLOW_DELAY_S`, default 60 s).
The claim reads the **claiming** pool's delay. (ADR-072 D13.)

## Claim Check

The claim statement's stamp on the claiming Executor's own row,
`claim_checked_at`, written each time the claim decides, with or without a
run. A Heartbeat says the loop turned; a Claim Check says the claim ran.
Placement trusts only the Claim Check to advertise room, so an Executor whose
claim keeps failing stops holding work back from lower pools. Stamped only
while the Executor is live and not draining. (ADR-072 D4, D13.)

## Capability

A feature of an Executor Pool's hosts that platform code must understand to
use, such as `nested_docker`. A closed set (`Capability`), because each one
needs code that relies on it; an unknown capability refuses startup. Region
and provider are not Capabilities: they are operator data, held as validated
slugs. (ADR-072 D13.)

## Isolation Level

How strongly an Executor Pool keeps one workspace from another, ordered so it
can be compared as a minimum: `CONTAINER` (10, a shared kernel) below
`MICROVM` (30, a kernel of its own). Taken from the backend, never a setting.
(ADR-072 D13.)

## Run Requirements

What a run needs of the Executor Pool that takes it: allowed providers,
allowed regions, a minimum Isolation Level and required Capabilities. Empty
today, so every pool satisfies every run and placement is by Pool Priority
alone. Requirements that can never be met together are refused at admission.
(ADR-072 D13; lands after Overflow.)

## Unplaceable

An admitted run that no Executor Pool currently registered can satisfy. It
stays `admitted` (Queued) and is counted as unplaceable; it is never claimed
and deferred. Distinct from **waiting**, where a pool could take it but is
full. (ADR-072 D13.)

## Placement

Which Executor Pool an admitted run is claimed into, and whether it got there
by Overflow, decided inside the claim transaction. Recorded on the run row
(`placed_pool`, `overflowed`, `claimed_at`) as infrastructure telemetry.
(ADR-072 D13.)

## Workload

What a run needs its workspace to hold, as the claim reads it
(`RunWorkload`, `execution_runs.workload`): `agent`, a real agent that needs
the host's credentials, or `scripted`, a Scripted Agent that needs none.
Written at `reserve`; every run is `agent` until a start names a Scripted
Agent profile (#1918). Infrastructure state on the run row, not an event.
(#1917, research decision 5.)

## Credential Clause

The part of the claim that keeps credential-free backends away from work that
needs credentials. An Executor Pool records whether its backend's
[Workspace Credential Policy](#workspace-credential-policy) supplies
credentials (`supplies_credentials`, from the Backend Kit, never a setting). A
pool that supplies none claims only `scripted` Workloads, and is never counted
as able to take an `agent` run, so it never holds one back. The research
doc's "Credential policy" is this plus the Workspace Credential Policy itself.
(ADR-072 D13, #1917.)

## Executor Backend

The workspace backend one Executor drives: Docker today, E2B behind
`SYN_E2B_ENABLED`. One Executor drives exactly one, so no code path branches on
backend per run; its value on the Run Queue is the Executor Pool's `provider`.
A remote backend is an Executor in its own, higher-priority pool, never a
router in front of the local one. (Research decision 1, #1917.)

## Recovery Kit

The narrow capability to clean up after a dead Executor on one backend and
account: list the resources an owner left for one run, attach to each with the
ownership check, and kill it. It creates and runs nothing, so a local Docker
Executor can hold an E2B kit without provisioning E2B workspaces
(`SYN_E2B_RECOVERY_API_KEY`). The scopes an Executor holds kits for are its
**recovery scopes**, recorded on its budget row: it fences and takes over runs
claimed in its own Reap Scope or in one of those, and reaps each with the kit
for the claimer's scope, never with its own backend. An Executor without the
kit never fences the run. A failed list or kill keeps the run `fencing`, its
slot charged. The E2B Executor's own reaper is a kit on its own account.
(ADR-072 D5 as amended by C8, research decision 8, #1917.)

## Outage Breaker

Disables an Executor's Claims after K consecutive failed workspace creates
(an E2B outage, a refused quota, a bad template), for a cooldown, then lets
exactly one Claim through (the probe), holding the rest until its create
reports: a failed create disables Claims again at once, a successful one
clears the count. Recorded on the Executor's own budget row
(`create_failures`, `claims_disabled_until`), never by lowering capacity, so
the budget `CHECK` holds while runs are charged and they finish or are fenced
normally. A disabled Executor stamps no Claim Check and holds no lower pool
back. Not a Drain: a Drain is one-way and the Executor exits. (ADR-072 D13,
research decision 2, #1917.)

## Reap Scope

What an Executor's reconciler can actually reap: one Docker daemon, one
provider account. Recorded on its budget row (`reap_scope`), derived from the
backend and never configured. A reconciler fences, takes over and reaps only
runs claimed in its own Reap Scope or one it holds a Recovery Kit for, so a
reconciler that cannot see a workspace can never free its slot. On Docker it is the
daemon's engine ID; on E2B a digest of the account's API key (`e2b-key-...`),
never the key. A budget row with no Reap Scope (written before the column
existed) is reaped by no one until a successor in its own container gives it
that successor's. The same backend's reap gates every release: a claimer closes
its own run only once the reap shows the run's resources gone. (ADR-072 D3, D5,
D13.)

## Run Queue

Where admitted Executions wait for an Executor: the `execution_runs` table,
behind the `ExecutionRunQueue` port. It is infrastructure state, written at
Admission, and never a projection, so a projection replay cannot hide admitted
work from Executors.

A run row moves `opening` -> `admitted` -> `claimed` -> `done`. Admission
writes `opening` before the Execution's stream exists and `admitted` after, so
a row stranded at `opening` is swept to `admitted` (stream present) or
`abandoned`, with reason `start not recorded` (stream confirmed absent; a failed
read leaves it `opening`). `abandoned` is provisional: a late successful open,
or a later sweep that finds the stream, promotes it to `admitted`. An expired
Lease goes `claimed` -> `fencing` -> `reaped` -> `interrupted` (see Fencing). A
resume whose inherited artifacts cannot yet be read is deferred back to
`admitted` with a `retry_at`, releasing its slot (see Claim). `RunCounts` is the
number of rows in each state. The sweep reads each stream through an
`ExecutionStreamProbe`, whose answer is a `StreamPresence`: present, absent or
**unknown**, and unknown is never read as absent. One sweep turn reports what it
resolved as an `OpeningSweep`.

A run row is not an Execution and its states are not Execution statuses.

## Claim

An Executor taking one admitted Execution from the Run Queue to run, and the
`ClaimedRun` that results. It is the ADR-072 form of "claim a slot" under
Execution Budget: one claim is one slot, and taking the slot and taking the
run are the same act. Capacity and claim are one transaction: it locks the
claiming Executor's own `execution_budget` row where `in_use < capacity` and
its Heartbeat is fresh, takes the oldest claimable row with `SKIP LOCKED`,
records its own `executor_id` on it, bumps the Lease token and increments
`in_use`. Each Executor's capacity is measured from memory per running
Execution on that host, never a constant; global capacity is the sum. The slot
stays charged to the claiming Executor while the run is `claimed`, `fencing`
or `reaped`, and is released when the run leaves those states: by `defer`
(a resume returned to `admitted`), `close` or `close_interrupted`. Each release
decrements `in_use` on the charged Executor's row and clears the run's
`executor_id` in one transaction, guarded on the run's state and current
`lease_token`, so a slot is freed exactly once and a stale or repeated release
changes nothing. Closing a row that was never claimed, or was deferred, holds
no charge and changes no `in_use`. A claimed run is never redelivered.

An Executor claims only rows whose Event Epoch it can read, and never claims an
expired Lease to run it.

## Lease

How long a Claim stays valid without renewal: `leased_until`, plus a
`lease_token` bumped on every Claim and every Fencing. The holder renews every
TTL/3 (90 s TTL, 30 s renewal). A renewal whose token was superseded raises
`RunLeaseLost`, and the holder then cancels its own run.

A Lease is not a lock on the Execution. The token fences the Run Queue only:
a fenced holder's `renew` and `close` fail, but its event appends still succeed
until another writer advances the Execution's stream, whose expected-version
check is what then refuses them. The Lease is what says which Executor is alive
and holds the slot.

## Heartbeat

An Executor's write of `heartbeat_at` to its own `execution_budget` row, made
by the claim loop itself as the first step of every turn, once per loop
interval (5 s), and including while idle with no Claim. A turn is bounded: it
never waits for a reap or the opening sweep, and it stops claiming once its turn
budget is spent, so the Heartbeat stops only when the loop does. Never a side
task or separate timer: a wedged claim loop stops writing it, so it stops looking alive. It is
evidence that the Executor's claim loop turned recently, used by the claim
(a stale Executor does not claim), the global capacity report, the reap-window
alert and before reaping an unlabelled container. It decides nothing else, and
it is not Lease renewal, which is per run. An expired
Lease, not a stale heartbeat, is what starts Fencing, and a stopped heartbeat
is not leaving (see Fencing). A Lease belongs to one Claim. A heartbeat belongs
to the host. (ADR-072 D4.)

## Fencing

What happens to a Claim whose Lease expired: another Executor bumps the token
(`fencing`), removes the dead host's containers for that Execution (`reaped`),
then appends `WorkflowInterruptedEvent` and, as a separate later step, closes
the row and frees the slot (`interrupted`). A failed reap stays `fencing` and
is retried, so Fencing has no time bound once a Lease expires.
`fence_expired` returns each one as a `FencedRun`: the Execution and the host
that held it.

Fencing gives the row one **reconciler**, and only that host takes turns on it.
Another Executor replaces it (**takeover**) only once the reconciler has
**left**: its `executor_hosts` row is gone, by clean exit after a Drain, by a
restart in the same container, or by an operator **retiring** it after stopping
it. A stopped heartbeat is not leaving. A `host_id` is never reused.

An expired Lease is never claimed again to run. So an Execution runs at most
once: never a second workspace, never an automatic re-run, and no automatic
Resume after a host dies. An agent on a stalled host can still act until its
container is removed. That effect belongs to the one run (ADR-072 D5).

## Drain (of an executor)

An Executor stops claiming, finishes the Executions it holds, then exits.
Requested by setting `executor_hosts.draining`, which the host reads between
Claims. A local drain (`ExecutionHost.drain()`) is published to the same flag,
so other Executors and Executor Pool redefinition see it too (ADR-072 D13;
the local publish lands with the Claim Check). It is a property of the host: no Execution is signalled, paused or
moved, and admission stays open while it happens. Draining one generation
while the next is already claiming is how Executors upgrade without waiting.

**Not** the pit-stop drain, which closes admission and waits for the whole
platform to have no running Execution (see "Admission pause" under Pause).
"Drain" alone, in this context, means the Executor's.

## Event Epoch

The version of the orchestration events' shapes,
`ORCHESTRATION_EVENT_EPOCH`. Admission records the epoch it wrote with as a run
row's `writer_epoch`, and an Executor claims only rows whose `writer_epoch` is
no higher than its own. So an older Executor never loads events it cannot read:
newer work waits for a newer Executor. Every later append is held to the row's
`reader_epoch`, the least epoch of any host that may still load the stream (the
claimer and the reconciler); it rises only once the host holding it down has
left (ADR-072 D9). Changing an orchestration event's schema
without bumping the epoch fails a fitness test.

## Schema Snapshot

The recorded identity and validation schema of every orchestration event at one
Event Epoch: its `event_type`, its `schema_version` (the version stored and
decoded by), its `@event` version string, and the schema it accepts,
`orchestration_events.epoch-<N>.json` under `ci/fitness/event_sourcing/snapshots/`.
Written once, when the epoch is introduced, and never rewritten. The fitness
test fails when today's events differ from the current epoch's snapshot, so a
schema change, a renamed type or a bumped version has one way to green: bump the
epoch and snapshot the new one.
Titles and descriptions are not part of it; a docstring changes no payload.

## Event Compatibility Gate

`just check-event-compat`: the previous release's own `syn-domain`, built from
its tag, must read what this tree writes, and this tree must read what that
release writes back. Both sides read as the event store does, by `event_type`
and `schema_version`, never by class name. A payload the release cannot read is allowed only when the
Event Epoch is above the release's, because then the claim predicate keeps that
release's Executors off the run. The previous release is the newest `vX.Y.Z`
tag, not an ancestor of `main`.

## Queued

Under ADR-072, an admitted Execution that no Executor has Claimed yet. It is not
the same thing as a Queued Start. A Queued Start, today, has no stream at all.
A Queued Execution has one. Its status is
`running`: the aggregate is running from its start event, and waiting for a
slot is infrastructure state, not a domain decision. The read path shows it as
`queued: true`, derived from the Run Queue. `queued` is a flag, never one of an
Execution's statuses. (#1310 plan section 8, decision 2: Option A, decided
2026-10-05.)

Until ADR-072's admission ships, a start waiting on the in-process budget has
no stream at all, and #1574 reports it as a status of `queued` or `starting`.
That window disappears once Admission opens the stream itself (ADR-072 D12).

## Run-scoped to-do fold

The to-do list one Executor uses for the one Execution it is running: a fresh
`ExecutionTodoProjection` over a `RunTodoStore`, seeded from that Execution's
own events at Claim and discarded with the run. The shared `execution_todo`
projection feeds dashboards only. Nothing an Executor decides reads it.

In code: `RunScopedTodoFold` is the fold and the `ExecutionJournal` that keeps
it current, built by `RunScopedTodoFold.for_execution`. Its events come from an
`ExecutionEventStream`, which is every event one Execution's stream holds, in
order. Because the fold is rebuilt from those events at every Claim, discarding
it loses nothing.

## Eval

An experiment: a Goal, measured by runs that all start from the same Repository
Baseline. Recorded as its own event stream, the Eval aggregate, identified by an
Eval id (`eval-` plus a uuid when the caller supplies none, or derived from a
Stable Key). Its name and tags
describe it and stay editable for its whole life. Its Goal and Baseline are what
it measures, and Freezing fixes them.

A **Stable Key** names one Eval to every caller that holds it: the Eval id is
derived from it (`EvalId.for_key`), so every create with the same key writes the
same stream, and the event store admits only the first. A later or concurrent
create with the key gets that Eval back, or is refused if it asks for a
different one. `eval_suite` keys each case's Eval by its suite and case tags, so
overlapping launches cannot split a case across two Evals. (#1920)

An Eval does not list its runs. An Execution records which Eval it belongs to,
so attaching a run is one write to the Execution and the Eval's stream does not
grow with every run. (Evals plan, #967.)

An Eval is long-lived: the same experiment is run again and again, under
different workflows and models, and every run adds a data point to the same
Eval. Its summary (run count, scored count, Pass Rate, last run and last
Verdict, Variants) is derived at read time and never stored on it.

## Run

An Execution that is a member of an Eval, seen from the Eval: one data point.
Membership is the Execution's (`eval_membership`), never the Eval's. A Run
carries what the dashboard compares: its Workflow, the models its phases
OBSERVED (the model that ran, as recorded on the session, never the alias a
phase declared - `opus` is not a model), its cost and duration, and its Score
if it has one. A Run's workflow version is the one it LAUNCHED from: the
template's installed package version, or its source digest when it has none,
written on the Execution's start event. Never the template's current version,
which is wrong for every Run that started before an update. A Run started
before this was recorded, or a resume, reports none rather than guess.

## Score

A judgement of one Run, recorded on the Eval: a Verdict, an optional number
from 0 to 1, Evidence (markdown: why), the scorer that produced it and its
version, and when. `RecordEvalRunScore` -> `EvalRunScored`. Only a member Run
can be scored (409 otherwise). Scoring is allowed on a Frozen or Archived Eval:
judging a run is not editing what the Eval measures. Re-scoring REPLACES the
Run's current Score; the earlier Scores stay in the Eval's events. Unlike
membership, Scores do grow the Eval's stream, one event per judgement.

The number is STORED as a fraction from 0 to 1 and SHOWN as an integer from 0
to 100 (the trend's `score`, rounded). One quantity, two scales: never record
the 0 to 100 form.

## Judge Model

The model that produced a Score, when a model did (`judge_model` on
`EvalRunScored`, #1788). None for a deterministic scorer such as
`scripts/eval_suite.py`, and for every Score recorded before the field existed.
Not the Scorer: the scorer is the program and its version, the judge model is
the model that program asked.

## Judge Panel

One Claude and one codex model, pinned ids, judging as one (`PanelJudge` in
`scripts/eval_suite.py`, #2108 S5). Its identity names both models and the
prompt version and is the Cohort's scoring protocol, so every arm of a
comparison is judged by the same ruler. The members must agree for a verdict;
a split is `unclear`, which is never a catch.

## Verifier Model

On a trend point, the model the Run's last reporting phase OBSERVED running:
the verifier of a verify run. Every distinct observed model, delegates
included, is listed beside it, so a Run that ran several is never collapsed to
one silently.

## Trend

An Eval's or a Workflow's Runs as chart points, one per Run, newest first and
paged like every list (`GET /evals/{id}/trend`, `GET /workflows/{id}/trend`).
Read from the same sources as the runs views, so a point and its run row
cannot disagree. Carries the Definition Changes to annotate.

## Definition Change

A dated change to what an Eval or Workflow is, recorded from its own stream,
never inferred from its Runs. An Eval's definition version is 1 at creation
and one more per Goal or Baseline edit; a rename or retag is not a change. A
Workflow's is its package version, else its source digest (the same value a
Run records as its workflow version), changed by a create, a reinstall or a
phase edit; a phase edit keeps the version, so two changes can share one.
Dated by the event's recorded time (a Workflow) or the event's own time (an
Eval), but identified and ordered by its position in the stream
(`sequence`, the aggregate nonce): two changes can share a millisecond, and a
clock can step backwards. The version current at a time is the change latest
in the stream among those dated at or before it.

## Verdict

`PASS`, `FAIL` or `ERROR` (`Verdict`, a StrEnum). `ERROR` means the Run could
not be judged (it did not finish, or produced nothing to judge): it counts as
scored, and is left out of the Pass Rate entirely: an unjudged Run is
neither a pass nor a fail. Not the same word as a Review Verdict, which is a
phase's own `certified` / `blocked` about a change; a scorer reads the Review
Verdict and records a Verdict about the Run.

## Pass Rate

`PASS` Runs divided by `PASS` + `FAIL` Runs. `ERROR` Runs are excluded, so a
provision failure never counts as a `FAIL`. None (shown as an em dash) when no
Run is judged `PASS` or `FAIL`: no data is not 0%.

## Variant

The Runs of one Eval that share a Workflow, the workflow version they launched
from, and the same sorted, unique set of observed models. Each Variant has its
own run count, pass count, Pass Rate, average cost (over Runs whose cost is
known) and last run. Two workflows under two models make four Variants of one
Eval; editing a workflow between Runs makes a fifth, because a different
version is a different treatment and pooling them would hide its effect. Runs
with no recorded version group together. Derived at read time from each Run's
execution detail (the observed models and cost are Lane 2 facts), never stored.

A model is observed whether or not it priced: a delegate on a model with no
pricing entry still ran, so it is part of the set and makes its own Variant
(#1743). Observed models are identity, not money, and are carried apart from
the cost split (`observed_models_by_phase` beside `models_by_phase`); an
unpriced model is listed as such, never as a $0 cost.

## Suite

A tag on Evals, not a record: `suite:<name>` plus `case:<case id>` names one
case's Eval, and that Eval is reused by every version of the suite and every
verifier (`scripts/eval_suite.py`). What differs between Runs goes on the Run
as tags: `suite-version:<n>` and `verifier:<workflow id>`.

## Trial

One Run LAUNCHED into an Eval (`association_kind = launched`). An attached
Run is a member of the Eval, not a Trial. A Trial's identity (its Cohort and
`trial:<batch>/<i>`) is read from its launch tags (`inherited_tags`), never
from its editable tags, so a retag cannot move it (#2108).

## Eval Set

The Evals that carry one Suite tag (`suite:<name>`). Not a record: it is read
from tags, like a Suite.

## Roster

The cases of one Eval Set version, written onto the Evals as tags
(`suite-version:<n>`, `split:<s>`, `polarity:<defect|clean>`) before anything
is launched. Coverage, bounds and pairing are computed against it, so a case
never launched counts as n = 0, never as absent (`read_models/eval_sets.py`).

## Cohort

The Trials of one Roster that share a declared treatment and scoring
protocol: suite version, workflow id and version, the digest of the declared
models (`models:<sha256>`) and the scoring protocol (`scorer:<id>`). Declared,
not observed, so a Trial that failed before any model ran still belongs to
its Cohort. Trials never pool across Cohorts.

## Declared Models

The explicit model id each phase of a Trial was launched to run, as
`model:<phase>:<id>` launch tags, one `DeclaredModel` each, written with the
`models:<digest>` cohort tag by `declared_model_tags` and read by
`declared_models_of`. The treatment check
compares each phase's own observed model against them; a Trial launched with
none is not checked, and a phase declared twice with different ids can never
match.

## Image Provenance

Which workspace images a Cohort's Trials ran: every distinct Image Manifest a
phase of a counted Trial read, and how many Trials read none (absent,
unreadable, or never provisioned). Reported beside the figures, never a part of
the Cohort key: one Cohort may span several images.

## Trial Outcome

`pass`, `fail`, `infra_error` or `pending`, derived at read time by one
ordered rule (`classify_trial`) from status, Failure Classification, the
Starting Checkout against the baseline, and the Score. Distinct from Verdict,
the scorer's word. A Run that is not a Trial, ran off the baseline, or ran a
model other than the one declared is an exclusion (`not_a_trial`,
`base_mismatch`, `treatment_mismatch`), counted and never scored.

## Infra Error

A Trial whose result says nothing about the agent: cancelled, interrupted, a
`platform` or `unclassified` failure, completed on an unverified base, or
scored ERROR. Out of n in the conditional figures; a fail in the lower bound
and a pass in the upper. Never scored as 0.

## Referee

The scorer of a Run that the Run's agent cannot see, reach or influence, and
whose verdict no agent carries. For implementer suites it is
`scripts/eval_referee.py`: the scorer at a recorded commit, in a throwaway
container from the pinned workspace image, with the network cut before the
agent's patch runs; the verdict is the scorer's exit code. An in-run verify
phase is never a Referee: it is part of the treatment.

## Control

A patch whose Verdict is known before scoring: the case's reference fix (must
PASS) and the empty patch (must FAIL). Both run through the Referee's exact
path before any agent patch of the case is scored; if either does not hold, no
agent patch of that case is scored.

## pass@k / pass^k / Flaky Case

Per case and Cohort with n judged Trials and c passes: pass@k = 1 - C(n-c, k)
/ C(n, k), pass^k = C(c, k) / C(n, k). A case is Flaky when pass@k > 0 and
pass^k < 1. With n < k there is no figure: the case is short, and
`trials_short` says how many more Trials it needs. Set figures are reported
conditional (over complete cases, labelled partial) and as Roster-wide bounds;
decisions read the bounds.

## Goal

What an Eval sets out to measure, in a sentence or a paragraph. Trimmed, never
empty. A different Goal is a different experiment, so once the Eval is Frozen
the answer is a new Eval, not an edit.

## Repository Baseline

One repository, the ref a person asked for (`requested_ref`: a branch, tag or
sha), and the full commit sha that ref named when it was asked (`commit_sha`).
Every run of the Eval starts from `commit_sha`; `requested_ref` is kept so a
person can see what they asked for. A branch moving later changes nothing.

A Baseline is always resolved before it is recorded, through
`RevisionResolverPort`: one ref that cannot be resolved refuses the whole edit,
and an abbreviated sha never reaches an event. It wraps `RepositoryRef` and
never extends it: `RepositoryRef` says which repository, a Baseline says which
state of it. Each repository appears at most once in an Eval's Baseline.

A Baseline is not a Pin. A Pin is what one Execution records about itself as it
starts; a Baseline is what an Eval requires of every Execution it admits.

The two meet at admission. An Execution launched into an Eval records the
Eval's Frozen Baseline as `eval_baseline` on its `WorkflowExecutionStarted`,
one `EvalBaselinePin` per repository: the Pin of the Baseline it was admitted
against, read from the Eval aggregate once it is Frozen (after a lost freeze
race, the winner's), never from a request or a read model. Empty for an Eval
with no repositories; absent for a run in no Eval.

## Freeze

Fix an Eval's Goal and Baseline, permanently. Admission freezes an Eval before
the first run it admits, as a recorded `EvalFrozen` event, so an edit decided
against the unfrozen Eval loses on the stream version instead of slipping in
behind a run. Freezing a frozen Eval succeeds and records nothing. A frozen
Eval may still be renamed, retagged and archived. There is no unfreeze.

## Archive

Retire something without deleting it: a soft delete, for Workflow templates
and Evals alike. An archived Eval refuses every edit and refuses to be Frozen.
It stays readable, and its history and runs stay intact. Archiving an archived Eval
succeeds and records nothing.

A Workflow template is never archived while it has an active Execution. That is
decided from the template's own stream, not from a read model: every launch is
recorded there first (see Launch), so an archive and a launch racing each other
cannot both succeed (#1588).

## Launch

Starting an Execution of a Workflow template. Recorded on the TEMPLATE's stream
as `WorkflowTemplateExecutionLaunched`, before the Execution's own stream exists,
and refused if the template is Archived. A launch stays active until its start
has an outcome, however long the start takes (#1635): either the Execution's
stream exists, and its own status decides, or the launch is Abandoned. A
launch with neither stops counting as active after a backstop
(`LAUNCH_BACKSTOP`, 24 hours), so a process that died mid-start cannot block
an archive forever. Wall-clock time is only that backstop, never the rule.

## Abandoned Launch

A Launch whose start failed, recorded on the template's stream as
`WorkflowTemplateExecutionLaunchAbandoned` when the start raises. It ends the
wait for the Execution's stream, so an archive is no longer held by it; an
Execution whose stream did open is still judged by its own status. Each start
of an execution id is its own claim, named by the time it recorded its Launch:
a failure abandons only that start's claim, and the Launch is Abandoned only
once every start of it has failed. A retry overlapping a live start, in either
order, never releases it. Not the same
word as an Abandoned Branch, and not a cancellation: nothing is stopped, the
start had already given up.

## Default Eval

The Eval a Workflow's runs join when the launch names none: `default_eval_id`
in workflow YAML, or `PUT /workflows/{id}/default-eval`. Setting one requires
the Eval to exist and not be Archived; clearing one consults no Eval. A
reinstall replaces it with the package's, like every other template field.
Changing it never moves a run that has already started.

## Eval Selection

How a launch chose its Eval, recorded on `WorkflowExecutionStarted` as
`eval_selection` beside `eval_id`: `explicit` (the launch named one),
`workflow_default`, `ordinary` (see Ordinary Run), or `none` (no Eval named and
no Default Eval). Admission loads the Eval aggregate, never a read model, and
refuses a launch into an Eval that is missing or Archived before the
Execution starts.

## Ordinary Run

A launch that asks for no Eval (`--no-eval`, `no_eval: true`), even though its
Workflow has a Default Eval. It cannot also name an Eval.

## Attach

Put an Execution into an Eval after it was launched, in any status, including
terminal ones. It records `ExecutionAttachedToEval` on the Execution's stream,
never on the Eval's, and copies nothing from the Eval: the run keeps the state
it actually started from, and attaching does not Freeze the Eval. An Execution
belongs to at most one Eval. Attaching it to the Eval it already belongs to
succeeds and records nothing; attaching it to a different one is refused until
it is Detached.

Membership is decided before the Eval is consulted. A run already in the Eval
is a no-op success even after the Eval is Archived, so a repeated attach never
turns into a refusal. Only an attach that would record an event asks the Eval
aggregate whether it can take the run.

**Admission point.** An attach reads the Eval aggregate, then writes the
Execution's stream. The two are separate streams with no shared transaction,
and Attach deliberately does not write the Eval's (see Eval). So Archive closes
admission as of the Eval version the attach read: an `EvalArchived` that
commits after that read and before the Execution write does not refuse the
attach. The attach is ordered before the archive: it was decided and admitted
against the open Eval, and the run stays a member of the Archived Eval like any
run admitted earlier. Nothing marks it, and `attached_at` against `archived_at`
is not evidence either way, since the two clocks are stamped at decision time,
not commit time. Detach remedies it, and works on an Archived Eval. Every attach
that reads the Eval after the archive committed is refused. A launch is admitted
the same way.

## Detach

Take an Execution out of the Eval it belongs to. The command names that Eval,
so a stale caller cannot detach a run from an Eval it has since moved to.
Detaching consults no Eval, so it works on an Archived one. It never erases the
launch: `launched_eval_id` still records the Eval the run was launched into.

## Association Kind

How an Execution joined the Eval it belongs to now. `launched`: the launch
chose it. `attached`: it was Attached afterwards. A run Detached and then
Attached again, even to the same Eval, is `attached`, because the current
association was made after the fact.

## Workspace Resource Usage

What one Phase's workspace consumed, measured once as it is torn down: CPU
time, CPU throttling, memory peak, OOM kills, the workspace's disk size, network
bytes, the paths its delete could not remove, and how the provider's fallback
delete went when the host could not delete the directory alone
(`WorkspaceDeleteFallback`: `deleted`, `failed`, or `refused` when the
directory is not one the provider created; `unrecognized` when the provider
reported any other value, a contract mismatch kept distinct from "not
attempted") (`WorkspaceUsage`). The
workspace provider measures it; the Phase that held the workspace records it,
as one `workspace_resource_usage` observation under that Phase's session.

It is telemetry (Lane 2), never domain state: no event, no aggregate, and a
failed measurement or write never fails a Phase. Each field is independently
unknown rather than zero when its read failed. A Phase retried after a failed
attempt held one workspace per attempt, so it has one usage per attempt. It
exists to size the platform against `docs/north-star.md`.

## OOM-killed

A Phase whose workspace the kernel killed for memory, as the provider measured
it (`WorkspaceUsage.oom_killed`): the cgroup's `oom_kill` count above zero, or
Docker's `State.OOMKilled` when the count could not be read. Never inferred
from an exit code: an exit 137 is any SIGKILL, including a stop or a timeout.
Unmeasured is unknown, never "not OOM-killed". Read from
[Workspace Resource Usage](#workspace-resource-usage) through the
[Phase Profile](#phase-profile).

## Stale Workspace Directory

A workspace directory on the host whose one owning Execution is terminal
(`completed`, `failed` or `cancelled`) and has been for the settle period
(`StaleWorkspaceDir`, PC-130, #1983). Terminal is read from the execution read
model's terminal event, never from file times. Its container is already gone,
so unlike an **Orphaned Workspace** (`OrphanedWorkspace`, #1560) it cannot be
guarded from inside.

**Reclaiming** one means deleting it, and only through a `ReclaimableDir`,
which only a guard can produce. A directory is reclaimed only when deleting
it loses nothing, every clause proven: fully readable, no session capture
inside, no container of any name or state binding it, a settled terminal
owner whose captures all went to spool volumes, clean, unstashed, nothing
unversioned outside proven caches, and every commit shown by `git ls-remote`
on a repository the Execution names. Nothing is archived first. Each deletion
is logged as `WorkspaceReclaimed` with its size. Reclaiming is housekeeping,
not domain state: a deletion has no event and no aggregate. Keeping one for
unproven work does (see **Retained Workspace** below, #2321).

**Retained** (`Retained`, `RetainedReason`) is the outcome of a directory a
reclaim pass kept, with the one proof that failed: `unowned`, `not_terminal`,
`mounted`, `unreadable`, `dirty`, `unversioned`, `stash`, `unpushed_unproven`,
`submodule_store_unproven` (any `.git/modules`, never proven), `unreachable_objects`
(any object no ref or reflog reaches: a staged-then-reset blob, a dropped commit),
`capture_unknown`, `identity_changed` or `delete_failed`. Retained is not a
failure; /health counts each reason.

**Retained Workspace** (`PhaseWorkspaceRetained`, #2321) is the domain fact that
a guard kept an Execution's workspace because it could not prove its **work**
safe, so the directory may hold the last copy. It is recorded on the
`WorkflowExecution` aggregate, in any status, by the startup guard of an
**Orphaned Workspace**, and by the stale-directory reclaimer's pass observer
(`record_reclaim_keeps`). The janitor itself still never writes the event
store (#1983): an observer built outside it records each pass's owned keeps.
Only the work reasons count
(`WORK_UNPROVEN`): `unreadable`, `dirty`, `unversioned`, `stash`,
`unpushed_unproven`, `submodule_store_unproven` and `unreachable_objects`. The
others (`not_terminal`, `mounted`, `capture_unknown`, `identity_changed`,
`delete_failed`) say "not yet" or "it moved", not "the work is unproven", and
are only counted. An orphan's keep is named the same way: a walk that could not
finish is `unreadable`, a refused quarantine push `unpushed_unproven`, and
submodule work no quarantine push carries `submodule_store_unproven`.

It names the workspace by its id (`workspace_handle`), never a host path or a
container id, and its Phase from the Execution's own
`WorkspaceProvisionedForPhase`, because neither guard knows the Phase; a
workspace the stream never provisioned names no Phase. It is recorded once per
workspace and reason: keeping the same workspace again adds nothing. Recording never stops the keep: a failure is logged and the directory
stays.

**Unclear:** whether a Retained Workspace that a later pass reclaims (the work
was pushed afterwards, say) should be closed by a second fact. Slice A records
only the keep; #2321 tracks the read side.

**Content proof** (proposed, not yet in code, #2321) is a second judgment of a
directory the guard kept: every tree and blob it holds that no advertised tip
covers, counting HEAD, the index and the working tree separately, is among the
**served objects** of a remote the Execution names. A tree counts only by its
own id, never by its entries, so its paths and modes are proven too. Served
objects are walked only from the tips the remote advertised in that pass. It
overturns only `unpushed_unproven`, `unreachable_objects`, `dirty` and
`unversioned`, never `stash`, `submodule_store_unproven` or `unreadable`, and
drops the **commit envelope** (message, authorship, parents) of what it
deletes. Design: [retained-workspace-content-sweep](../design/retained-workspace-content-sweep.md).

**Claim** is the rename of a directory to `.reclaiming-<workspace id>` before
it is judged the second time, so nothing can reach it at its workspace path.
A claimed directory whose second look fails, or whose `(st_dev, st_ino)`
changed, is put back. One that passes is renamed again to
`.deleting-<workspace id>`, the commit point: it is deleted within each
pass's time budget, and a pass or a restart that finds one only finishes the
delete, never judges it again or puts it back. The name alone authorizes
nothing: a **Deletion Authorization** (`DeletionAuthorization`), written
before the rename under `<base>/.syn-reclaim-auth`, outside every workspace,
binds it to the directory's `(st_dev, st_ino)`; a `.deleting-` directory
without a matching one is retained (`identity_changed`).

Reclaiming touches only scratch: a direct child of the workspace base
directory. Run history (events, Postgres, artifacts, transcripts, telemetry)
is kept for every run, failed runs included, which get no longer hold than
successful ones.

**Unclear:** **Clearance** (AW's verdict that a directory holds nothing it
still needs) is the slice 2 contract, not yet a term in this code (#1983).

**Workspace ownership** is the durable association from a
`WorkspaceProvisionedForPhase` event's Workspace to its Execution. The
`workspace_ownership` projection retains this association after a container
is removed and rebuilds it during replay. A directory with no owner, or with
conflicting owners, is retained (`unowned`). Only a directory with an
explicit `CACHEDIR.TAG` is treated as disposable cache data; an installed
dependency directory can still contain authored changes.

## Scripted Agent

What runs in a Phase's workspace in place of the agent CLI during a load test
(#1310): it replays a recorded session and performs the Phase's real side
effect without spending a token. It is production code with its own contract,
not a test double, which is why it is not called a stub, fake or mock. The
contract lives in `syn_perf.loadtest.scripted_agent_profile`:

- **Scripted Agent Profile** (`ScriptedAgentProfile`) - one load-test run's
  instructions, keyed by Phase id, sent to every workspace as the single
  `SYN_SCRIPTED_AGENT_PROFILE` environment variable. Read-only once validated.
- **Scripted Phase** (`ScriptedPhase`) - what the Scripted Agent does in one
  Phase: the stream it replays, the workload it burns, the side effect it
  performs and the artifact it writes.
- **Scripted Stream** (`ScriptedStream`) - the recorded session a Scripted
  Phase replays, its harness and CLI version, its tool-use count, and the
  pacing.
- **Scripted Agent Model** (`SCRIPTED_AGENT_MODEL`) - the model id every
  replayed stream reports. A session with any other observed model means a
  real harness ran, and the load test stops.
- **Active Phase** - a Phase the server reports as `running` whose agent
  session is `running` with `agent_launch` `launched`. A Phase is `running`
  from `PhaseStarted` and its session from `SessionStarted`, both before its
  workspace exists, so only the session's Agent Launch (`AgentLaunched`, see
  the agent_sessions vocabulary) says an agent is working. The load test's concurrency is the count of Active Phases, never the executions
  it dispatched; a queued start, a provisioning workspace or an idle slot is
  not concurrency (docs/north-star.md).
- **Pass Bar** (`PassBar`, `syn_perf.loadtest.pass_bar`) - what one load-test
  run is held to: N Active Phases sustained, p95 dashboard reads, nothing lost,
  orphaned or dropped at start (#1550), and stored tool operations equal to
  each Scripted Stream's count.

The workspace image that carries a Scripted Agent is still called the stub
image in agentic-workspace; that names the image, not these models.

## Evidence Gate

A hold on the transition from a Phase P to the Phase the aggregate already
decided runs next, while the platform gathers evidence about P's work (ADR-014
section 10). It opens because P declared Evidence Requests, or because the
platform observed `.mutations/` on a head this Execution pushed. It never sits
after the final Phase. Identified by a `gate_id`, recorded by
`EvidenceRequested`, which carries the held next Phase instead of
`NextPhaseReady`.

A gate **opens on any outcome**: once every Evidence Step is Settled, whatever
the outcomes, `NextPhaseReady` follows. Evidence is input to the next Phase,
never a verdict on the Execution, and never changes P's `success`.

Not the [Event Compatibility Gate](#event-compatibility-gate), which is a CI
check on releases. The contracts are in
`_shared/evidence_contract.py`; the rules are `evidence_gate.py` and the
aggregate's decisions `evidence_steps.py`, both in `aggregate_execution/`
(plan PR 5b). A gate opens only when collection carries an Evidence Gate
Policy, and nothing attaches one until the adapters are wired (plan PR 6), so
it is off by default.

## Evidence Gate Policy

What the host tells collection about Evidence Gates: that they are on, and over
which repositories (`EvidenceGatePolicy` on `ArtifactsCollectedCommand`).
Absent is off. The aggregate reads no settings, so this is how a host-side
flag will reach it. That flag, `SYN_EVIDENCE_GATE_ENABLED`, is planned and does
not exist yet: no production code builds a policy, so the gate is always off
until plan PR 6 adds the setting and the adapters (#2085).

## Predetermined Step

An Evidence Step whose outcome the aggregate already knows without any I/O: a
step planned `void` or `unavailable` (an unreadable request, a foreign
repository, a moved head, a PR mismatch), a step Settled `passed` by reuse, a
Patch Removal whose mutation evidence did not pass, or a `required_check` when
nothing was removed. `EvidenceGate.predetermined`. The handler can only Settle
it exactly as decided; the aggregate refuses anything else.

## Evidence Request

What a Phase asks the platform to prove, as one entry of the `evidence` list in
its TASK_RESULT: `kind` (`mutation` or `integration`), `repository`, `branch`,
`pr`, `head_sha` and a non-empty `tests` list of pytest node ids. In code:
`EvidenceRequest`. The `repository` must be one of the Execution's own, so a
Phase cannot aim the platform's token elsewhere. A malformed entry is not
dropped: it becomes a request that Settles `void`, because a dropped request
would read as "no proof needed".

## Declared Evidence

One Evidence Request as a Phase's latest agent run declared it, or, when the
entry was malformed, the reason it could not be one. In code:
`DeclaredEvidence`, carried on `AgentExecutionCompleted.reported_evidence` and
kept per Phase by the aggregate (`EvidenceRecord`). A retry overwrites its
Phase's declarations, as it does a Review Verdict. The Evidence Gate plans
from it when the Phase is collected.

## Observed Head

Where the forge had one branch while a Phase's output was collected: the
repository, the branch, whether it could be read, its head commit, the PR open
from it, and whether `.mutations/` was present at that head (unknown when not
asked, never "absent"). In code: `ObservedHead`, read host-side by
`EvidenceHeadObserver` for every branch the Execution pushed, inherited as a
Continued Branch, or declared, and recorded on `ArtifactsCollectedForPhase`.
The aggregate does no I/O, so this is how the forge's state reaches it.

## Evidence Report

`evidence.json`, schema 1 (`EvidenceReport`): what one run of a repository's
`<kind>-evidence.yml` workflow found on one head. It carries an **evidence
verdict**, `passed`, `failed` or `void`, and, for each requested node id, what
happened to it (`passed`, `failed`, `skipped`, `xfail`, `not_collected`).
Written by code in the PR under test, so it is evidence for a reader, never
authority: a `passed` verdict over a requested test that did not pass does not
parse.

The evidence verdict is not an Eval [Verdict](#verdict) and not a [Review
Verdict](#review-verdict). Its `suite` field counts the pytest run's tests
(`collected`, `passed`, `failed`, `skipped`); it is not an Eval
[Suite](#suite).

## Evidence Step

One planned unit of an Evidence Gate, ordered and indexed from 0: a
`mutation` or `integration` run, or one of the two steps no Phase can declare,
`remove_mutation_patches` (the Patch Removal) and `required_check` (waiting for
CI on the new head). Planned once, when the gate opens. A step whose kind, head
and tests already Settled `passed` earlier in the Execution is not run again: it
Settles `passed` and points at the earlier step (`reused_from`).

## Evidence Attempt

One dispatch of an Evidence Step's workflow, identified by a fresh
`dispatch_id` and bounded by the step's `not_after` deadline. Recorded by
`EvidenceAttemptStarted` BEFORE the dispatch is sent, so any later process
knows which run to look for. A step gets at most two. Retries share the step's
`not_after`.

Not [Attempt Work](#attempt-work), which is what a failed Phase attempt did to
its workspace, and not a [Retry](#words-we-do-not-use) of a Phase. Taking up a
dispatched GitHub run is recorded as `EvidenceRunAdopted` in the plan. That is
not the reserved **Adopt** (an Executor taking over a running Phase). PR 5b
kept the name `EvidenceRunAdopted`: the event and its command
(`RecordEvidenceRunAdoptedCommand`) always say **Evidence Run**, which no
Executor term uses, so the two cannot be read for each other.

## Settled

An Evidence Step that has a final outcome, recorded once by
`EvidenceStepSettled`: `passed`, `failed`, `void` or `unavailable`, with a
reason, the run, and the head it evidences. A step Settles at most once. The
gate opens when the last step Settles.

## Void

An Evidence Step or Evidence Report that proves nothing either way. The run
happened, or was asked for, but its result cannot be read as a pass or a
fail: a requested test was not collected, was skipped, or xfailed; the head
moved; the report disagrees with its run's conclusion; the request was
unreadable. A void step MUST carry a reason. It is not `failed`, which is
evidence against the change.

## Unavailable

An Evidence Step for which no evidence exists, because the platform could not
get any: `permission`, `workflow_absent`, `dispatch_lost`, `runner`,
`superseded` or `timeout`. An unavailable step MUST carry a reason. It falls
back to today's handoff to a person. It says nothing about the change.

## Patch Removal

The platform's own commit S -> S' that deletes `.mutations/` from a PR branch,
made by compare-and-swap on the head, and only at the gate in front of the
final Phase after a `certified` review with every mutation step `passed`. Its
provenance (`before_sha`, `after_sha`, author; `MutationPatchesRemoved`) is
what keeps evidence about S valid at S'. A moved head refuses it and the step
Settles `void`. In code: the `remove_mutation_patches` Evidence Step and
`PatchRemoval`.

## Evidence Manifest

`manifest.json`, schema 1 (`EvidenceManifest`): the authoritative record of one
Evidence Gate, written by the platform from its events, never from an Evidence
Report. It lists every planned Evidence Step with its outcome, reason, run URL,
head SHA and reuse pointer, the Patch Removal provenance if there was one, and
`complete: true`. A step with no report still appears, so a missing report
cannot read as "all passed". `finalize_pr` trusts S -> S' only from here.

## Inherited Evidence Gate

An Evidence Gate a Resume takes over from the Execution it came from, because
that Execution stopped while the gate was still holding its transition: an
`EvidenceRequested` with no `NextPhaseReady` after it (ADR-014 section 10,
point 4). It travels on `ExecutionResumed.inherited_evidence_gate` and on to
the Resume's own start in `resumed_from`, carrying the plan, the steps already
Settled, the Patch Removal if one was made, and the parent's last Evidence
Attempt at each step it never settled.

The Phase the gate followed is an Inherited Phase even if the run stopped
before recording it complete: its output was collected before the gate was
requested. The Resume Phase is the Phase the gate held, which never started,
so no acknowledgement is asked. The Resume's first to-do is the gate's first
unsettled step, and its first attempt at that step carries the parent's nonce,
so the parent's run is adopted rather than posted again. The deadline is new:
a person-started Resume is a new decision. Code:
`domain/aggregate_execution/inherited_evidence.py`.

## Words we do not use

- **Tier** (of executors). We say Pool Priority: an Executor Pool has a
  priority, and "tier" invites a second, fixed hierarchy beside it.

- **Router** (as a process). Reserved for deriving Run Requirements from a
  workflow, which may come later. Placement is decided in the claim
  transaction; there is no routing process, and a central one was rejected
  (ADR-072 D13).

- **Attempt, Sweep** (for a Trial). "Attempt" already means trigger limits and
  "sweep" the admission opening sweep. A launched Run of an Eval is a Trial.
- **Variant** (for a Cohort). Variant keeps its meaning: Runs grouped by
  OBSERVED models. A Cohort is grouped by DECLARED models and scoring protocol.
- **Suite** (as a record or an aggregate). A suite is a tag on Evals. There is
  no Suite stream, and a second aggregate for it was rejected (evals v2).

- **Lock** (an Eval). The word is Freeze. "Lock" already means the skill and
  plugin lock files here, and an Eval is not locked against reading or
  against renaming.

- **Pause.** Deleted 2026-09-29. It recorded an event that nothing in the
  execution path observed - the processor checks `CANCELLED` and nothing else -
  so a paused Execution kept running, and zero such events existed in
  production across 26,917. Cancel is the mechanism that works. Pausing an
  Execution for real would require the processor to observe the status, which
  was never written. Note this is unlike `github`, where a paused Trigger Rule
  genuinely cannot fire.

  Gone with it: `ExecutionPaused`, `ExecutionResumed`, `ExecutionStatus.PAUSED`,
  `PauseExecutionCommand`, `ResumeExecutionCommand`, `ControlSignalType.PAUSE`
  and `.RESUME`, `POST /executions/{id}/pause` and its `resume` twin, and
  `syn control pause` / `syn control resume`. The control plane now carries
  `cancel` only. `inject` is refused at the API (501) and is never admitted
  by `accepts_control`, for the same reason pause went: no executor reads it
  (#1530).

  **Admission pause is NOT this.** `POST /maintenance` pauses ADMISSION: the
  system stops accepting new Executions while a deploy drains. That is a
  property of the deployment, not of an Execution, and it stays. Where a
  to-do record reads `paused` (the resume-start list), it means the record is
  waiting on admission, not that anything was paused by an operator.
- **`can_open_pr`.** Retired after #1477. It was a Phase field that, from
  #1197, decided whether a Phase's token could open a pull request. #1477
  removed the token downgrade it controlled, so it decided nothing, and it was
  then dropped from the Phase and from Pins. After a deprecation window in
  which it loaded with a warning, Workflow YAML that still carries it is
  refused at validate and install with a message naming the Phase and the key
  (#1502). Stored events that carry it replay unchanged, permanently. The
  retired keys are listed in `_shared/retired_phase_fields.py`. There is no
  replacement: every Phase may open and comment on a PR.
- **Adopt / Reattach.** Reserved for #1310 Phase 3, no meaning assigned: a new
  process taking over a phase that is still running after the process that
  started it died. Not built, and deferred until an experiment shows it can be
  (ADR-072). Until then, an Executor that loses an Execution mid-phase Fences
  and interrupts it, and continuing it is a Resume.
- **Branch.** Reserved, no meaning assigned. If a chat-style "branch from here"
  operation is ever wanted, this is where it gets defined.
- **Retry.** A Phase attempt within one Execution (`PhaseRetryScheduled`), never
  a new Execution.
- **Fork, in the process sense.** `GRPC_ENABLE_FORK_SUPPORT` and `os.fork` are
  unrelated to this vocabulary. Renames must not touch them.
