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

A capability is `enforced` only at or above a harness version on which
`packages/syn-recipe/conformance/probe.py` saw it hold. Documentation alone earns `advisory`. A
launch whose recipe requires anything less than `enforced` is refused before a file is written.

| Capability | Claude Code 2.1.358 | Codex | Antigravity 1.6.4 | Pi 1.11.0 |
|---|---|---|---|---|
| `session_start_context` | enforced | advisory | enforced | enforced |
| `pre_tool_block` | enforced | advisory | enforced | enforced |
| `pre_tool_context` | enforced | advisory | unsupported | unsupported |
| `pre_tool_fail_closed` | enforced | advisory | enforced | enforced |
| `post_tool_context` | enforced | advisory | enforced | enforced |
| `stop_continue` | enforced | advisory | enforced | enforced |

Codex is `advisory` because the hosts this was built on run a review-only Codex with hooks
switched off, not because a probe failed. Pi was probed as the real program against a scripted
model, since what is being tested is the harness and not the model.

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

### D7. In a workflow phase, the platform compiles and the container only reads

A phase that names a recipe (`recipe: NAME`, ADR-082) gets that recipe's hooks, or it does not
start.

| What | Where it runs | As whom |
|---|---|---|
| Measure the harness version (`claude --version`) | In the phase's own container, before the agent | The container's user |
| Decide, compile, fingerprint the bundle | The platform's API process | The API's user |
| Run a hook | In the container, started by the harness | The container's user, the same as the agent |
| Compare the bundle with its fingerprint, write the record | The API process, after the agent has ended | The API's user |

**Where the bundle is.** In a directory of its own beside the workspace directory, on the host.
The container sees it at `/opt/syn-recipe`, mounted read-only when the container is created, and
it is empty until the version is known. It is not under `/workspace`, so it is in no diff and in no
output. The counters and the log of the hooks (`/var/agentic/recipe-hooks`) are in memory and go
with the container. The log has hook names, tool names, outcomes and times, no arguments.

**When the bundle's directory goes.** After the container's teardown has succeeded, however the
phase ended. It stays if the teardown fails or holds the container back, and if the API is killed.
Then the reclaimer of old workspaces removes it together with the workspace's own directory, after
the same proofs: no container has the workspace mounted, and nothing in it is lost. Two leftovers
stay until an operator deletes them: a directory that the file system refuses to remove (a warning in
the log), and one whose workspace directory is not there, because the API was killed just before the
one was made or just after it was removed. Neither holds more than a copy of the recipe's hooks.

**What the record says.** `hooks.json` beside the job's other records has a `stage`: `compiled`, then
`agent_started`, once the agent's process has been seen, then `ended`. Only `ended` has
`intact_at_the_end`. Without an agent the stage stays `compiled`.

**What is refused**, each time before the agent starts and with the reason:

| Situation | Refused |
|---|---|
| The harness does not enforce a capability that the recipe requires on any version (Codex today) | When the workflow is started |
| The version in the container is older than the one a capability was proven on, or cannot be read | When the workspace is ready |
| The agent could put another program of the harness's name before the real one on its `PATH` | When the workspace is ready |
| The workspace backend cannot mount the bundle read-only | When the workspace is ready |
| The phase may delegate to the other CLI, which would run without these hooks | When the workspace is ready |

The proven version is the lowest one that is accepted. A newer one is accepted too, although nobody
probed that very version: the record has the version that was found, so a later finding can be
traced to the phases it concerns.

A recipe with tools is also refused, with or without hooks, if the bare name `tool` is another program
on the agent's `PATH` than the recipe's client.

**The checked harness is the one that runs.** The version is asked by the bare name, with the `PATH`
of the container, and the agent is started by the same name and `PATH`, with the client's directory
added at the end. In front of the harness that `PATH` may have no directory that the container's user
can write to or create, and the harness's file may not be writable. So a first attempt cannot
leave another program for the second one, which runs in the same container with the same command.

**Beside the platform's own hooks.** Claude Code takes one `--settings` file, and the platform
passed none before, so the bundle's file has that place. Its documentation says that hooks of all
settings levels and plugins are added up, and that `--settings` comes before the user's, the
project's and the local file. So the platform's hooks (user settings, managed settings, plugins)
stay.

**What settings of the repository or of the agent could do to the hooks.** The repository has
`.claude/settings.json`. The agent can also write `.claude/settings.local.json` and the user's file.
The CLI reads all three again while it runs. A second attempt in the same container finds what the
first one wrote. Attempts are only repeated if the first did nothing that a repetition would redo,
but a phase that delivers no repository changes may have written such a file.

| Attempt to stop or replace the hooks | Answer | Ground |
|---|---|---|
| `disableAllHooks: true` | The bundle's file says `false` | Documented: `--settings` comes before these files, and the value that is left counts |
| A hook of its own that allows the call | Has no effect on a refusal | Documented: `deny` comes before `allow` |
| `env` with `CLAUDE_CODE_SHELL_PREFIX`, a program that gets each hook's command and need not run it | The bundle's hooks have `args`, so they are started without a shell and without the prefix | Documented |
| `env` with `PATH` or `BASH_ENV` | A hook is a script in the bundle with `/bin/sh` and its own `PATH` | Follows from the script |
| `env` with `CLAUDE_CODE_SIMPLE` or `CLAUDE_CODE_SAFE_MODE`, with which no hook of `--settings` runs | The bundle's file sets both to `0` | Documented: its `env` comes first. Assumed: `0` means off, as the documentation says of most such variables |
| `env` with `CLAUDE_CONFIG_DIR` | It moves the user's file, not `--settings`. A project cannot set it | Documented |
| Plugins of the project or the user | They add hooks and take none away | Documented for hooks. For plugins that change the CLI itself nothing was found |
| The bundle's file itself | Read-only mount | Tested with a real container in CI |

Three things are left open. A hook of the project or the user can change a call's input
(`updatedInput`), and it is not documented whether the guard sees the changed one. At worst that gets as
far as a shell command does. `env` can also set variables of
the operating system such as `LD_PRELOAD`, which reach every process that the CLI starts, a hook
too. And a user's file can set variables that are refused in a project's. All three are for the exit gate.

The tests here check what is passed, and that a hook answers when it is started that way. What the CLI
does with it comes from its documentation as of 2026-12-31. The probe that proved 2.1.358 passed the
hooks as shell commands, not with `args`, and in a repository without settings. So before
the first real phase, this table needs a run in the workspace image with a login.

**What a hook runs with.** A clean environment: a `PATH` with only directories that the agent cannot
write to, a `HOME` that does not exist, and `TMPDIR=/workspace/.tmp`. The agent could otherwise put its
own `git` or a Python start-up file in the way of a check. `/tmp` is mounted `noexec`, so a hook program
that writes a file and runs it, as `just` does, has to use `TMPDIR`. The path is in the read-only bundle, so
no setting redirects it. Every place that is both writable and executable in the container is writable for
the agent too, this one included: a hook program should make its own directory there with `mktemp -d`,
and not use a fixed name. The directory of the recipe's client is last on the agent's `PATH`, so
nothing in it can stand in for `claude` or `sleep`.

**Where a stop hook starts counting.** From the commit that was checked out when the phase began. The
platform writes it into the bundle, and the hook's event carries it as `base`. In a clone with its
whole history, the first commit says nothing about what this agent did. In a resumed run, the base
is the branch as the earlier run left it, so only the new phase's changes count.

**What the agent can still do.** It is the same user as its hooks, and it has a shell. It cannot
write to the bundle. It can:

- write a protected file with a shell command, which a guard on file tools does not see;
- start a second `claude` without the bundle, or work in another clone;
- kill a hook that runs, which a guard answers with a refusal, and a stop hook with silence;
- delete the counters, which only changes how often it is reminded;
- rewrite the history of its clone or its git configuration, and so mislead a check that asks git.

The eval runner has the same limits, except that it loads no settings of the user or the project.
A phase loads them, because the platform's own hooks and instructions are there. That is why
D4's exit gate, outside of the agent's reach, is what decides.

**Exit gates do not decide a phase yet.** A phase whose recipe has some says so: a warning in the log,
a `recipe_hooks` observation on its session that lists them under `exit_gates_not_run`, and the
same in the job's record. What is needed to run them:

1. A step of its own in the execution, between the end of the agent and the collection of its outputs,
   for which the aggregate asks and on whose answer it decides. An event for each answer
   (gate, attempt, passed, failed or no verdict), so that a restarted platform does not ask again.
2. A fresh container from the same image, without credentials and network, with the submitted files
   on the recorded base, and the recipe's own copy of the tool, read-only. A gate may run the
   project's code, so it cannot run in the API process.
3. The rules of the eval runner: "no" fails the phase; no verdict is asked for up to three times and
   is then the platform's failure, not the agent's.
4. A result that says "the work was refused", apart from a crash, so that a retry of the platform's own
   accord does not repeat it. The agent may already have pushed its branch by then, so the message
   has to name it.

It changes the events of the execution, so it is a change of its own.

## Consequences

- A rule can be written once and hold on three harnesses, with evidence for each. The Codex
  adapter compiles and is unit-tested, but no recipe launches with it until it is probed.
- Raising a harness pin is safe for older claims, but a new harness release can still break one.
  Rerun the probe when a pin moves.
- A guard costs a few process starts per matching call.
- The state directory is writable by the agent, because hooks run as the agent's user. An agent
  that edits it can lengthen or shorten its own nudging. It cannot change a guard or an exit gate.
- Antigravity reads hooks only from the workspace, where the agent can write. `verify_bundle`
  notices a change afterwards; it cannot prevent one. The other bundles can be mounted read-only.
- A shell command can write any file, so a path rule on `write` and `edit` is not complete by
  itself. Pair it with a stop hook that checks the result, as the example does.
- By ADR-069 D6 the adapters live here while the design moves. Their long-term home is
  `agentic-workspace`, next to the harness images.

## Not decided here

Running exit gates for a phase (D7), a recipe's model and its list of allowed tools in a phase, and
moving the two files into the upstream standard. All are tracked in #2453.
