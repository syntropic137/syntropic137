# syn-recipe

Rules an agent cannot skip, and tools whose answers it cannot misread, written once in a recipe
and compiled for Claude Code, Antigravity or Pi. There is a Codex adapter too, but nobody has seen
its hooks hold yet, so `compile` refuses it. The reasons are in
[ADR-081](../../docs/adrs/ADR-081-recipe-hooks-and-tool-contracts.md).

Nothing in the platform calls this package yet ([#2453](https://github.com/syntropic137/syntropic137/issues/2453)).

## Try it

```bash
cd packages/syn-recipe
uv run syn-recipe check examples/verified-builder
uv run syn-recipe compile examples/verified-builder --harness claude --harness-version 2.1.358 \
  --bundle /tmp/bundle --state /tmp/state --workspace /path/to/repo
```

`compile` prints the flags and environment to add to the harness command, the stop hooks to
re-check afterwards, and the bundle's digest. It refuses, and writes nothing, if the harness has
not been shown to do what the recipe requires.

## Write a hook

```yaml
# hooks/hooks.yaml
schema: apss.recipe-hooks/v1
required_capabilities: [pre_tool_block, pre_tool_fail_closed]
hooks:
  - id: protect-generated
    event: pre-tool
    match: { tools: [write, edit], paths: ["**/generated/**"] }
    run: { tool: protected-paths }
    effect: block
    on_failure: deny
    timeout_ms: 3000
```

| Event | Effect | What a `deny` verdict does |
|---|---|---|
| `session-start` | `context` | nothing; the verdict's `context` reaches the model |
| `pre-tool` | `block` | stops the call and shows the model the reason |
| `pre-tool`, `post-tool` | `context` | nothing; the verdict's `context` reaches the model |
| `stop` | `continue` | sends the agent back to work, about `max_continuations` times at most (the agent can edit the count) |

The tool gets one JSON event on stdin, runs in the workspace with only `PATH`, `HOME`, locale and
temp variables, and prints one verdict:

```json
{"schema": "apss.hook-verdict/v1", "decision": "deny", "reason": "generated; change its source"}
```

A crash, a timeout or anything else on stdout is a failure. `on_failure` decides what that means:
`deny` blocks the call, `warn` lets it go. The dispatcher tries to add a line per run to `hooks.jsonl`
in the state directory; a missing dispatcher leaves none.

Path patterns are relative to the workspace and ignore letter case.

Every hook with `on_failure: deny` sees a tool the dispatcher does not know, because it could be
the very thing the guard is for under a new name. Its `kind` is a guess (`shell` if it carries a
command line, `mcp` if its name says so) or `null`. Known harmless tools, such as `TodoWrite`, are not
shown to guards. The list is `_NO_GUARD_NEEDED` in `runtime/hook_dispatch.py`.

## Write a tool contract

See [`examples/verified-builder/tools/build-service/tool.yaml`](examples/verified-builder/tools/build-service/tool.yaml).

```bash
uv run syn-recipe call examples/verified-builder build-service test \
  repo=OWNER/NAME sha=FULL_COMMIT_SHA package=NAME
```

The outcome is `pass`, `fail`, `refused`, `no-verdict` or `unknown`, with retry advice. The exit
code is 0, 1 and 2 for the first three, and 3 when there is no answer.

## Give a job its tools

An agent often needs a tool that may not run in its sandbox, because it needs a network or a
credential. The recipe's agent lists such a tool, the operator registers it, and a broker outside
the sandbox runs it ([ADR-082](../../docs/adrs/ADR-082-declared-tools-through-a-job-broker.md)).

```bash
uv run python -m syn_recipe.jobs register DIRECTORY --program NAME --env HOME > registry.yaml
uv run python -m syn_recipe.jobs run RECIPE --agent main --registry registry.yaml \
  --repo OWNER/NAME --clone CLONE --base SHA --out NEW_DIRECTORY -- COMMAND
```

`COMMAND` runs in a copy of the repository, without its history, and finds a client on its `PATH`:

```bash
tool                                    # what this job may use
tool build-service test package=NAME    # exit code 0 pass, 1 fail, 2 refused, 3 no verdict
```

- **Refused before anything starts:** a tool that is not registered, another contract than the
  recipe's, or a file that is not the registered one. The recipe's own `command` never runs.
- **The agent picks only what the contract leaves open.** For a tool that is registered with
  `binds: workspace-commit`, the broker commits the files as they are and fills in `repo` and
  `sha`. Every other input in the contract is the agent's.
- **A tool that builds nothing** is registered with `--binds none`: a search, a ticket, a status.
  It runs in an empty directory and the agent gets its answer, cleaned of what looks like a secret
  and cut where it is nested deeper than 32 levels or after 50,000 values. What Python
  cannot read as one JSON object, for example with some thousand levels, is shown as empty and is
  neither a pass nor a fail, as for every tool. Its `pass` means that the call worked, so it never appears under `passed`. Its contract
  may not have an input named `repo` or `sha`: that would let an agent name a commit of others.
- **`calls.jsonl`** has one line for each request to run something, also one that was refused or
  could not be read, with what the build cost. **`job.json`** has the
  final files as a commit on the base (kept in the clone as `refs/syn/jobs/ID`) and, under `passed`,
  what passed for exactly that commit. An edit after the last build empties that list. `left_out` names what a `.gitignore`
  keeps out of the commit; no build saw those files either.
- **Exit code:** 0 if the command succeeded and something passed for the final files, 3 if nothing
  did, 1 if the command failed or its files cannot be submitted, 2 if the job was refused.

### When something else starts the agent

A platform that runs its agents in containers of its own uses `syn_recipe.jobs.live` instead of
`run`: `copy_history(...)` right after the checkout, `opened(...)` around the agent. The agent's
files, the client and its socket are then in a directory that both sides see.

The agent can change that directory at any moment, and the platform sees more than the agent does.
So **nothing of ours reads those files where they are**. Each build and the end of the job take a
copy first (`jobs/snapshot.py`): every directory and file is opened from the one above it, never
through a link, and git works only on the copy. What a `.gitignore` names is not copied, a repository
inside the project is refused, and so is more than `Limits` allows: 200,000 files, 2 GiB, 100 levels,
10 GiB for all builds of a job together, and 10 GiB for the checkout of one build, counted at the
worst that a `.gitattributes` can make of its files. A copy of 16,000 files and 360 MB takes about 4 s.

The agent's own repository is never asked, not even for its index. So an ignored file is left out
also if the agent added it with `git add -f`, and a submodule stays at the commit of the base.
`left_out` in `job.json` names both.

`run` does not do this. Its command already runs as you.

What it does not do yet:

- **It is not a sandbox.** `COMMAND` runs as you, with your environment and files. Wrap it yourself,
  and show the sandbox `NEW_DIRECTORY/workspace` and, read-only, `NEW_DIRECTORY/bin`, nothing else in
  there. The client starts with your own Python by its full path; `--client-python` names another one
  if the sandbox does not have it.
- It does not apply the recipe's hooks, system prompt or model. `compile` prints what a harness needs
  for the hooks.
- It does not repeat the recipe's stop checks after the agent has ended. Until it does, an agent that
  rewrites its own history can get past a guard such as `off-limits`.
- A registered variable may not be named like a credential, but a tool that gets `HOME` can read a
  login file there. ADR-082 wants a connector for that, which only the broker can reach.
- It trusts what the operator registers. A pattern in the contract is matched against what the agent
  sends, without a time limit, so it may not be one that backtracks, such as `(a+)+`.
- `passed` means that the tests in the final files passed. The agent may have changed those tests.

## Launch an agent

The workspace needs `/bin/sh`, `sleep` and Python 3.11 or newer. With an older `python3` every
`on_failure: deny` hook refuses. `Layout(python=...)` names another interpreter.

1. `compile_recipe(...)`, then keep `bundle_digest(...)` somewhere the agent cannot write.
2. Mount the bundle read-only and the state directory writable.
3. `verify_bundle(...)`, then start the harness with the printed flags and environment. For Codex,
   see below.
4. After it exits: `verify_bundle(...)` again, then `run_exit_gates(...)`. Those gates, not the
   agent's own word, say whether the work is done.

Codex also writes to its `CODEX_HOME`, and the printed environment points that into the read-only
bundle. So give every start a new writable copy, and override `CODEX_HOME` after you have applied
the printed environment. With `$BUNDLE` as the compiled bundle, and the whole `codex` command as the
arguments of this script:

```sh
set -e
CODEX_HOME=$(mktemp -d)
export CODEX_HOME
cp "$BUNDLE/codex-home/hooks.json" "$CODEX_HOME/hooks.json"
# A login goes into the copy here, if the run needs one.
cmp "$BUNDLE/codex-home/hooks.json" "$CODEX_HOME/hooks.json"
exec "$@"
```

Never use a copy twice: the agent of the last run could write to it. `verify_bundle` looks at the
bundle and not at the copy, so the comparison is what says that the hooks Codex is about to read are
the compiled ones.

A recipe that requires hooks cannot run with Codex on a machine whose
`/etc/codex/requirements.toml` says `allow_managed_hooks_only = true`. Codex then drops every hook
that is not the owner's own, whatever `CODEX_HOME` says. That is the owner's decision: run the
recipe somewhere else, and do not go around it.

## Compare harnesses and models

[`src/syn_recipe/evals/README.md`](src/syn_recipe/evals/README.md): run the same recipe on real,
already merged changes, and get a scorecard computed from named test results.

## Prove a harness

```bash
uv run python conformance/probe.py claude --model MODEL
uv run python conformance/probe.py antigravity
uv run python conformance/probe.py pi          # real Pi, scripted local model
uv run pytest tests/test_codex_probe.py -m integration   # real Codex, scripted local model
```

The first three are not part of CI, because they need a login or a program CI does not have. Run
one when its harness pin moves, then update `_PROBED` in that harness's adapter. What each needs,
and the versions the tiers rest on, is in
[ADR-081 D3](../../docs/adrs/ADR-081-recipe-hooks-and-tool-contracts.md#d3-enforced-means-seen).

The Codex probe runs in CI with the other integration tests: on `main`, once a week, on release
PRs, and by hand (`gh workflow run ci.yml --ref BRANCH`). It starts the Codex of the pinned
workspace image in a container without a network. It fails, and does not skip, without Docker or
Codex. It prints one line of JSON per capability, and one per measurement. `VERSION` is what the
Codex in the image says of itself:

```json
{"capability": "pre_tool_block", "codex": "VERSION", "valid_run": true, "holds": true, "cases": {"deny-shell": true}}
{"measured": "past-by-shell", "codex": "VERSION", "valid_run": true, "saw": {"walked past the pre-tool guard": "yes"}}
```

A capability holds only if it holds on every way to a tool that a recipe can guard: the shell,
`apply_patch` and MCP, each called directly and from code mode, and if the hook is told which tool it
is. None holds in a run that does not count: the version is not known, it ran as root, or the machine
has a policy of its own, or may have one. Then `valid_run` is false and `invalid_because` says why. A
measurement says `yes`, `no`, or `inconclusive` with a `why`.

A case is inconclusive, and a capability that needs it does not hold, when something could not be
observed. The scripted model calls only tools that Codex offers it, so that is what happens when
Codex renames or drops a tool. It also happens when a file that shows whether a call went through is
unreadable, or not a regular file: only "not found" means that it is not there.

Above those lines the log has a group for each session, written when that session ends: the tools
Codex offered, each request, the hook log, the exit status, and the ends of stdout and stderr. A
group has at most 40 kB, and all of them 4 MB. The probe runs before the other integration tests,
because CI stops at the first failure.

The probe expects no version. What a newer Codex can do shows in what it prints: `native-on-failure`
says `yes` where Codex knows `onFailure: block`.

To turn a green run into tiers, change these together:

1. In `CodexAdapter`, set `_CODEX_PROBED` to the version in those lines, and give every capability
   with `"holds": true` the tier `ENFORCED` and `probed_on=_CODEX_PROBED`. The others stay
   `ADVISORY`, with what was seen as the reason.
2. The expectation of `test_no_codex_tier_is_claimed_without_a_live_run`, with a link to the run.
3. The two tables in ADR-081 D3, and the first paragraph of this file.
4. Read the measurements too. A way past a guard belongs in the capability's `how`.
