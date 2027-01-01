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
BS_PLACE=PLACE uv run syn-recipe call examples/verified-builder build-service test \
  repo=OWNER/NAME sha=FULL_COMMIT_SHA package=NAME
```

`BS_PLACE` says on which workers this example may build: one of the values that `bs remote --help`
lists for `--place`. Without it nothing is built.

The outcome is `pass`, `fail`, `refused`, `no-verdict` or `unknown`, with retry advice. The exit
code is 0, 1 and 2 for the first three, and 3 when there is no answer.

## Give a job its tools

An agent often needs a tool that may not run in its sandbox, because it needs a network or a
credential. The recipe's agent lists such a tool, the operator registers it, and a broker outside
the sandbox runs it ([ADR-082](../../docs/adrs/ADR-082-declared-tools-through-a-job-broker.md)).

```bash
uv run python -m syn_recipe.jobs register DIRECTORY --program NAME --env HOME --env BS_PLACE > registry.yaml
uv run python -m syn_recipe.jobs run RECIPE --agent main --registry registry.yaml \
  --repo OWNER/NAME --clone CLONE --base SHA --out NEW_DIRECTORY -- COMMAND
```

`COMMAND` runs in a copy of the repository, without its history, and finds a client on its `PATH`:

```bash
tool                                    # what this job may use
tool build-service test package=NAME    # exit code 0 pass, 1 fail, 2 refused, 3 no verdict
tool issues comment id=7 text@note.md   # a value from a file, exactly as it is; @- is the input
tool issues list page:=2 closed:=true   # := for a number, true or false; = is always text
```

- **Refused before anything starts:** a tool that is not registered, another contract than the
  recipe's, a file that is not the registered one, or a recipe with one contract under two names. The
  recipe's own `command` never runs.
- **The operator says where builds run.** `--env` passes a variable of the operator on to the tool.
  For the example build tool that has to include `BS_PLACE`, set where the job is started. The agent
  and the recipe cannot change what the tool gets. What was asked for is `place` in the lines of
  `calls.jsonl` about builds.
- **That binds the tool, not the agent.** `run` starts its command as you, with your whole
  environment. If `bs` and its login are on that machine, the command can call `bs` itself and build
  anywhere. The setting holds only where the agent has neither, as in a workspace container.
- **The agent picks only what the contract leaves open.** For a tool that is registered with
  `binds: workspace-commit`, the broker commits the files as they are and fills in `repo` and
  `sha`. Every other input in the contract is the agent's.
- **A tool that builds nothing** is registered with `--binds none`: a search, a ticket, a status.
  It runs in an empty directory and the agent gets its answer, cleaned of what looks like a secret
  and cut where it is nested deeper than 32 levels or after 50,000 values. What Python
  cannot read as one JSON object, for example with some thousand levels, is shown as empty and is
  neither a pass nor a fail, as for every tool. Its `pass` means that the call worked, so it never appears under `passed`. Its contract
  may not have an input named `repo` or `sha`: that would let an agent name a commit of others.
- **A REST API needs no program.** Its `tool.yaml` has `protocol: http` and says which request each
  operation is, see [ADR-082 D7](../../docs/adrs/ADR-082-declared-tools-through-a-job-broker.md). The
  broker sends it through the connector that `credential.ref` names, which has `"access": "broker"`
  in `tools.json`. `register DIRECTORY` alone allows operations that are `read-only`. Add
  `--allow read-only --allow mutating` for one that changes something. `run` finds the connectors at
  `/run/syn-tool-broker/broker.sock`, or where `--connectors` says. The answer of the API is
  under `data.body`. All `max_length` of one operation together may be at most 800,000.
- **A program can return pictures and video** (ADR-082 D9), if its operation says
  `returns_files: true` and you register it with `--may-return-files`. With that flag you state that
  nothing it shows can be a secret. The tool finds an empty directory in `APSS_TOOL_FILES`. It leaves PNG, JPEG, WebM or MP4
  files there, at most 20 of 16 MiB each and 64 MiB together, with names such as `home-1.png` and no
  subdirectories. At 128 MiB or 1000 entries it is stopped while it runs. It has to finish writing
  before it ends: what it left running is killed first. **Only Linux can make sure of that, so on
  macOS the files are always refused.** `returned_files` in the answer is `{"files": [...]}`, with the
  `name`, `type`, `size`, `sha256` and `path` of each, or `{"refused": "WHY"}` if one file breaks a
  rule, or the tool did not run or was stopped. The verdict stays the same, and any verdict can have
  files. **There is a third case:** the broker has the files, but the client could not fetch them.
  Then they are listed without a `path`, `files_error` beside `returned_files` says why, and none is
  left with the agent. `calls.jsonl` does not know of it: it says what was offered. The
  client puts them in a new directory beside itself, or in `TMPDIR` if it cannot write there, and
  never in the project. `NEW_DIRECTORY/files` keeps the bytes under their SHA-256, at most 256 MiB
  for a job.
- **`calls.jsonl`** has one line for each request to run something, also one that was refused or
  could not be read, with what the build cost, and for `protocol: http` with the `status`, and with
  the inputs from the moment the broker begins to send.
  **`job.json`** has the final files as a commit on the base (kept in the clone as `refs/syn/jobs/ID`) and, under `passed`,
  what passed for exactly that commit. An edit after the last build empties that list. `left_out` names what a `.gitignore`
  keeps out of the commit; no build saw those files either.
  If a step at the end of the job fails, the others still run: `detail` names it, `passed` is empty, and
  the commit stays on record if there is one. Without its ref git can delete it, so then it is not
  delivered. A checkout that cannot be removed stays, and `detail` has its path. If `job.json` itself
  cannot be written, the job ends with that error, and the error has the text of the record.
- **Exit code:** 0 if the command succeeded, something passed for the final files, and the visual
  check below is not in the way. 3 if one of the last two is not so, 1 if the command
  failed or a step at the end did, 2 if the job was refused, or if something of the
  operator's changed during it. In that last case there is a `job.json` all the same.

### Have a change looked at

A recipe with a `visual-check.yaml` says which changes can be seen. The file has to be in `extra_paths`
of `recipe.yaml`, and [the DreamShip recipe](../../recipes/dreamship-implement/visual-check.yaml) is an
example. After the agent has ended, code compares its lists with the changed files:

- Every changed file is under `not_visible`: the check is not needed.
- One of them can be seen: the job counts as done only after a judge has passed pictures of exactly the
  final files.
- One of them is on no list: `needed` is `"unknown"`, and that is never a pass. Add a surface that shows
  the file, or declare it under `not_visible`.

[ADR-082](../../docs/adrs/ADR-082-declared-tools-through-a-job-broker.md), D8, says why.

```bash
uv run python -m syn_recipe.jobs run ... --visual-criteria WANTED.txt --judge PROGRAM --judge-maker NAME -- COMMAND
```

`WANTED.txt` has what the task wants to be seen, one thing in each line, at most 20. A line holds for
every surface, or for one if it begins with its name: `[site] The title is blue.` `job.json` has the
result under `visual`. A job of a recipe without a `visual-check.yaml` has no such field.

```json
{
  "schema": "syn137.visual/v1", "needed": true, "outcome": "FAIL", "commit": "<the final files>",
  "because": ["site/page.css"], "because_in_all": 1, "unclassified": [], "unclassified_in_all": 0,
  "problems": [], "broken_surfaces": [],
  "pictures": [{"label": "P01", "surface": "site", "kind": "still", "names": ["home.png"],
                "sha256": "...", "shows": "...", "defects": ["the title is cut off"]}],
  "videos": [{"surface": "site", "name": "tour.mp4", "sha256": "...", "frames": 3}],
  "criteria": [{"surface": "site", "criterion": "...", "met": "yes", "reason": "...",
                "pictures": ["<sha256>"]}],
  "passed_over": 0,
  "judged_by": {"program": "ask-a-model", "sha256": "...", "tries": 1,
                "maker": "google", "agent_maker": "openai", "same_maker": false}
}
```

- `outcome` is `PASS`, `FAIL` or `UNMEASURED`, and `null` only if `needed` is false. A defect is a
  `FAIL`, whatever else is missing. `UNMEASURED` is never a pass. `problems` says what was missing.
  `judged_by` is `null` if no judge was asked, or if it gave no answer that counts.
  `NEW_DIRECTORY/files` has the bytes of each picture under its SHA-256.
- **The capture tool** returns for each surface at least one screenshot (PNG, 8 bits, RGB or RGBA, not
  interlaced, at most 4,000,000 points and 16,384 on a side), a video (`NAME.mp4` or `NAME.webm`), and
  at least 3 frames of each video, named `NAME-frame-01.png`, `NAME-frame-02.png` and so on. It is
  a program, and no tool with `protocol: http`, and is registered with
  `workspace-commit` and `--may-return-files`, so its report has to name the repository, the commit and
  a new job id, like that of a build.
- **The judge** is a program of yours. It gets one JSON object on stdin, with `instructions`, `material`
  and `pictures` (each with `name` and `path`), shows all of that to a model, and prints the model's
  answer and nothing else. Of your variables it gets `PATH`, `HOME`, `USER`, `LANG`, `LC_ALL` and `TZ`,
  as far as they are set, and no other. An answer in the wrong form is asked for again, twice at most,
  and all tries together have 15 minutes. An answer that you do not like is not asked for again.
  **There is no such program for a real model here yet.**
- `same_maker` is true if the judge's model and the agent's are of the same maker, and `null` if one of
  them is not known. The judge's is what you say with `--judge-maker`, and the agent's is the part before
  the slash of `model.name` in its file. It is only a mark, and changes no outcome.
- A judge can be wrong, and nobody has tried yet how often. It has to read a number from a picture made
  for the request. That shows that it can see pictures, and not that it judges the others well. A picture
  that talks it into a good answer in the right form is not noticed here.
- On macOS no tool returns files, so there every change that can be seen is `UNMEASURED`.

### Check that the builds really ran

`calls.jsonl` says what the job got. Whether the builds happened, only the build service can say:

```bash
uv run python -m syn_recipe.jobs.proof NEW_DIRECTORY/calls.jsonl --repo OWNER/NAME
```

For each call that claims a pass or a fail it reads that job from the service. It starts nothing.

| Verdict | Exit code | Meaning |
|---|---|---|
| `PROVEN` | 0 | Everything in the next table was compared, for every such call, and agreed |
| `UNPROVEN` | 3 | Something was missing, unknown, not reached or in a form that is not known; or there is no build |
| `CONTRADICTED` | 4 | The service says something else, or two calls name one job. The field is named |

It ends with 2 if nothing was checked: no usable record, address or credential. JSON
(`syn137.build-proof/v2`) goes to stdout and a summary to stderr.

| Compared | Reported by |
|---|---|
| id of the build job, repository, commit, operation, state, outcome | the service's own record, and again by the worker, as far as it repeats them. All have to agree |
| commit and tree that were built, and that nothing else was there (`source`) | the worker |
| package, arguments (there may be none), when the tests ran | the worker, out of the container in which the tested code ran |
| counts, failed and unfinished tests: only that they support the outcome, by the broker's own rules | the same |
| `build_secs` and `crates_compiled` | the same; the broker took its numbers from there too |

Commits have to be 40 lower-case hex digits on both sides. If the service and the worker both name
the attempt and the worker, those have to agree, and so have the worker's times with each other. The
job may not have run for longer than the call took. A line with a field that the broker does not
write is `UNPROVEN`.

**Whom it trusts.** The record is trusted in nothing: anybody may have written it. The service's own
part of an answer is trusted if it is well formed. The worker's part can be wrong, because the tested
code ran where it was made, so it has to agree with the rest. That finds a mistake, not every forgery.

**Not covered:**

- A service that lies, for example with an old answer or with fields that contradict each other
  under names that are not known here.
- What only the worker says: package, arguments, counts, costs and times. Tested code that can write
  the worker's result can make these fit. The service itself names no times today.
- Builds that are not in the record, and lines that were removed from it.
- Files that a build returned (`returned_files`). The service does not know of them.
- That the list of a `test-report` had every test. The record does not say what was in it.
- The name of the job, the version of the contract, the exact `at` and `seconds` (only that the
  tests ran between them, give or take 5 s), and lines without a verdict. The number of tests, the
  worker and the toolchain are compared with no claim.
- Where a build ran. The summary says which `place` the record asked for, or that none was recorded,
  and never that it ran there. The service names the worker, and only the operator knows which
  workers a place stands for. If the service's answer names a place itself, the two are compared.

- **Only tests can be proven today.** That is what the service reports now, not a rule here: for
  `build`, `check`, `clippy` and `doc`, and for a test whose code did not compile, it names no
  package, no arguments and no time. Such a call is `UNPROVEN` at best, and so is its job.
- **Files that nobody has pushed.** The build tool may send them under a commit of its own, with the
  same files. `--clone CLONE`, a clone that has the job's commits, lets the check compare the trees.
  Without it such a call is `UNPROVEN`. If the commit that was built is in the clone too, its real
  tree is compared as well. If not, the tree is the worker's word, and the output says so. A commit
  that is the same is also compared by its tree only with `--clone`.
- **Other tools.** If the job also had tools that build nothing, name the build tool's contract with
  `--tool ID`. A verdict is then left out only if nothing in it is about a build: another contract,
  another tool name, none of the build tool's operations, and no commit, build job, cost or place.
- **Calls that you do not want checked**, such as those of the tool that takes the pictures of a visual
  check. They name a commit and a job, so they are `UNPROVEN`, and so is the whole job. With
  `--tool ID --not-looked-at OTHER_ID`, once for each contract, they are not checked. That says nothing
  about the tool, which may well build the commit to show it. It has to come from you, because anybody
  may have written the record. A `pass` or `fail` of that contract is checked all the same if something
  else in the line is of a build: a tool name that the record also has for the build tool, one of the
  build tool's operations, a cost, a place or `left_out`. Without a tool name, or with an operation that
  no contract can have, it is too. Such a line is never left out, also not by the point above, and it
  cannot be `PROVEN`. `not_looked_at` in the JSON and the end of the summary name each line that was not
  checked, with its number, contract and operation. **`PROVEN` then means: every other verdict in the
  record is a build and is proven, apart from calls in which nothing is of a build. The listed lines were
  not checked, and if their tool built something, that is not proven.** A capture tool must not report
  `build_secs`, `crates_compiled` or a `place`, or its lines are checked. Version 1 of the JSON had no
  `not_looked_at`.
- **What the record could not hold.** If a build tool says more about its result than fits, the line
  has none of it, `left_out` names the fields, and a `pass` or `fail` is `unknown`. Every line with
  `left_out` is `UNPROVEN` with that reason, whatever its outcome, unless it is about another tool as
  under "Other tools".
- **Limits.** The whole record may have 16 MiB, or nothing is checked. One line may be as long as the
  broker can write it, which is less. One request may take 20 s and the whole check 300 s, git included. What was not reached is `UNPROVEN`.
- **Address and credential** come from where `bs` takes them (`BS_*`, else `~/.config/bs`). It has to
  be the credential that started the builds, because the service shows a job only to its caller. It
  needs 16 characters or more: a shorter one could not be removed safely from what is printed.
- `PROVEN` says that the builds ran, not that they passed, nor that one of them was of the final
  files. That is what `passed` in `job.json` is for.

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
- Only a job can take files. `syn-recipe call` and the eval runner refuse an operation that returns
  some, and do not run it.
- A request for a returned file is not in `calls.jsonl`, unless it is refused. The call that returned
  the file is.

## Launch an agent

The workspace needs `/bin/sh`, `sleep` and Python 3.11 or newer. With an older `python3` every
`on_failure: deny` hook refuses. `Layout(python=...)` names another interpreter.

1. `compile_recipe(...)`, then keep `bundle_digest(...)` somewhere the agent cannot write.
2. Mount the bundle read-only and the state directory writable.
3. `verify_bundle(...)`, then start the harness with the printed flags and environment.
4. After it exits: `verify_bundle(...)` again, then `run_exit_gates(...)`. Those gates, not the
   agent's own word, say whether the work is done.

## Compare harnesses and models

[`src/syn_recipe/evals/README.md`](src/syn_recipe/evals/README.md): run the same recipe on real,
already merged changes, and get a scorecard computed from named test results.

## Prove a harness

```bash
uv run python conformance/probe.py claude --model MODEL
uv run python conformance/probe.py antigravity
uv run python conformance/probe.py pi          # real Pi, scripted local model
```

This starts real agent sessions, so it is not part of CI. Run it when a harness pin moves, then
update `_PROBED` in that harness's adapter.
