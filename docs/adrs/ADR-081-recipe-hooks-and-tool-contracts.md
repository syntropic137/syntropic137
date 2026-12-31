# ADR-081: Recipe Hooks and Tool Contracts

- **Status**: Proposed
- **Date**: 2026-12-25
- **Issue**: [#2453](https://github.com/syntropic137/syntropic137/issues/2453)
- **Related**:
  - [ADR-069-harness-neutral-phase-definition.md](ADR-069-harness-neutral-phase-definition.md) (support tiers, and where harness translation lives)
  - [ADR-080-external-tool-connectors.md](ADR-080-external-tool-connectors.md) (tool credentials stay in the proxy)

## Context

An agent recipe (APS-V1-0005) says which model, prompt, skills and tools an agent gets. It
cannot yet say "this must happen": a rule in a prompt is advice, and an agent under pressure
drops advice. Claude Code, Codex, Antigravity and Pi all have hooks that can enforce a rule,
but with four different formats and four different ideas of what a broken hook means.

That last difference matters most. We ran each harness with a guard whose command does not
exist. Claude Code, by default, and Antigravity both ran the call the guard was there to stop.
A guard that disappears when it breaks is worse than none, because people rely on it.

Tools have a similar gap. A recipe can name a command, but not which arguments are legal or what
its exit codes mean. So agents retry a failed test run as if it were an outage, and treat an
outage as a failed test run.

## Decision

Add `packages/syn-recipe`, which reads two recipe files and compiles them for one harness.
Nothing in the platform imports it yet.

### D1. One neutral hook file, one adapter per harness

`hooks/hooks.yaml` names an event (`session-start`, `pre-tool`, `post-tool`, `stop`), what to
match, a tool to run, and an effect (`block`, `context`, `continue`). Each adapter writes the
harness's own configuration. The hook tool sees the same JSON event everywhere and gives the
same JSON verdict, so it is written once.

### D2. A guard that cannot answer says no

Every compiled hook command is a small shell guard around the dispatcher. If the dispatcher is
missing, crashes, hangs or prints anything that is not an answer, the guard prints the refusal
itself, in the harness's own format. The guard's deadline is shorter than the harness's, so the
harness never gets to decide.

It needs only `/bin/sh` and `sleep`; without `sleep` there is no deadline, so it refuses at once.
This holds as long as `/bin/sh` starts. Where the harness has its own fail-closed switch
(Claude Code's `onFailure: block`, Pi's throwing handler), the adapter uses that as well.

### D3. Enforced means seen

A capability is `enforced` only at or above a harness version on which a probe saw it hold:
`packages/syn-recipe/conformance/probe.py`, or for Codex
`packages/syn-recipe/tests/test_codex_probe.py`. Documentation alone earns `advisory`. A
launch whose recipe requires anything less than `enforced` is refused before a file is written.

| Capability | Claude Code 2.1.358 | Codex | Antigravity 1.6.4 | Pi 1.11.0 |
|---|---|---|---|---|
| `session_start_context` | enforced | advisory | enforced | enforced |
| `pre_tool_block` | enforced | advisory | enforced | enforced |
| `pre_tool_context` | enforced | advisory | unsupported | unsupported |
| `pre_tool_fail_closed` | enforced | advisory | enforced | enforced |
| `post_tool_context` | enforced | advisory | enforced | enforced |
| `stop_continue` | enforced | advisory | enforced | enforced |

Codex is `advisory` because its probe has not run yet, not because it failed. The hosts this was
built on run a review-only Codex with hooks switched off, so CI is where it runs. Pi and Codex are
probed as the real program against a scripted model, since what is being tested is the harness and
not the model.

| Harness | Tiers rest on | What a probe run needs |
|---|---|---|
| Claude Code | 2.1.358, 2026-12-25 | a login; it spends quota |
| Antigravity | 1.6.4, 2026-12-25 | a login; it spends quota |
| Pi | 1.11.0, 2026-12-25 | Pi; no login, no cost |
| Codex | nothing yet | Docker and the workspace image; no login, no cost, runs in CI |

The workspace image pins versions of its own, and moves without this table. Where its harness is
older than the version here, a recipe that requires hooks is refused. The Codex probe prints the
version it found in the image.

For Codex a capability has to hold on every way to a tool that a recipe can guard: the shell,
`apply_patch` and MCP, each called directly and from code mode. The hook has to be told the tool
itself, so that it can let one call go on and refuse another. If one way does not hold, the adapter
has to refuse a recipe that needs it.

What the Codex probe is expected to find was read in the source of Codex 0.160.1 (tag
`rust-v0.160.1`). What is true of the version in the image, the probe's own output says:

- Codex lets a call go on when its hook is missing, crashes, hangs or answers nonsense. So
  `pre_tool_fail_closed` rests on the shell guard of D2 alone. Codex 0.179.0 also knows
  `onFailure: block`. The adapter always sets it, and 0.160.1 ignores it.
- A `pre-tool` hook sees shell commands, `apply_patch`, MCP tools and calls made from code mode. It
  does not see hosted tools such as web search, nor `write_stdin`: what an agent types into a
  command that already runs is not checked.
- A patch sent through the shell (`apply_patch <<EOF`) reaches hooks as a shell command. A rule for
  `write` and `edit` misses it, as it misses any other shell command that writes a file.
- A machine's `/etc/codex/requirements.toml` can switch off all hooks but its owner's.

### D4. A stop hook nudges, the runner decides

No harness lets a crashed stop hook hold the agent, and a hook that always says "not done" must
end somewhere. So a stop hook carries `max_continuations`, and `run_exit_gates` repeats its
check after the harness has exited, using the recipe's own copy of the tool. That result is the
gate.

### D5. A tool contract says what is legal and what the answer means

`tools/<ref>/tool.yaml` may carry a versioned `contract`: operations with an argument template,
closed inputs (a pattern or a list, never a bare string), and a class for every exit code
(`pass`, `fail`, `refused`, `no-verdict`, `unknown`) with retry advice. An undeclared exit code,
a timeout, or a success without JSON is `unknown`, never `pass`.

The contract names a credential; it never holds one (ADR-080). A build service ships only as an
example recipe. The platform names no deployment's tool.

### D6. The upstream recipe schema is not copied

`recipe.yaml` and `agents/*.yaml` belong to the standard's own loader. This package reads
`recipe.yaml` for one purpose: to refuse a recipe that hides `hooks` in `extra_paths`, which an
older loader would silently ignore.

## Consequences

- A rule can be written once and hold on three harnesses, with evidence for each. The Codex
  adapter compiles and is unit-tested, but no recipe launches with it until its probe is green.
- Raising a harness pin is safe for older claims, but a new harness release can still break one.
  Rerun the probe when a pin moves.
- A guard costs a few process starts per matching call.
- The state directory is writable by the agent, because hooks run as the agent's user. An agent
  that edits it can lengthen or shorten its own nudging. It cannot change a guard or an exit gate.
- Antigravity reads hooks only from the workspace, where the agent can write. `verify_bundle`
  notices a change afterwards; it cannot prevent one. The other bundles can be mounted read-only,
  but Codex needs a writable copy of its one hooks file, which an agent could change for a later
  session.
- A shell command can write any file, so a path rule on `write` and `edit` is not complete by
  itself. Pair it with a stop hook that checks the result, as the example does.
- By ADR-069 D6 the adapters live here while the design moves. Their long-term home is
  `agentic-workspace`, next to the harness images.

## Not decided here

Wiring this into workspace provisioning, and moving the two files into the upstream standard.
Both are tracked in #2453.
