# Evals

Which harness and model gets the most real work right per dollar? A pack holds changes that were
already merged. Each arm (one harness, model and effort) gets the code from before the change and
the same request, and is graded by the tests that came with the real fix.

**Status: no real arm has been run yet.** The rules below are tested with a fake agent and a fake
build tool. The first real run waits for a build pool.

**When to use this and not `scripts/eval_suite.py`.** That one runs a Syntropic137 workflow and
grades with pytest in a container. This one runs a harness on its own, on a repository whose tests
only run on a remote build service. It records nothing on the platform.

```bash
python -m syn_recipe.evals check pack.yaml --recipe RECIPE --clone CLONE --out OUT
python -m syn_recipe.evals run   pack.yaml --recipe RECIPE --clone CLONE --out OUT --trials 1 \
  --agent-secret CLAUDE_CODE_OAUTH_TOKEN
python -m syn_recipe.evals judge pack.yaml --clone CLONE --out OUT --judge HARNESS:MODEL --scan PROGRAM
python -m syn_recipe.evals score pack.yaml --out OUT
```

`run` starts agent sessions, which use up the allowance of a coding plan. **Only the login of a plan is meant to be used.** `run` does not start if a
variable for a key that is billed by use is set, such as `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or `OPENAI_API_KEY`. `check` and `run` do
not start either if `--agent-env`, `--agent-secret`, `--build-env` or `--build-secret` names one, set or not.
These options take the name of a variable, never its value. The variable of a login belongs in `--agent-secret` or `--build-secret`; `--agent-env` and `--build-env` refuse it.

**A home starts empty**, that of a trial and that of a judge. Nothing of yours is copied into it: no settings, no instructions, no other files. The login comes alone:

| Harness | How the login gets there | Who says that it is a plan's |
|---|---|---|
| Claude Code | `CLAUDE_CODE_OAUTH_TOKEN`: for arms with `--agent-secret`, for a judge from your environment. Make it with `claude setup-token`. **It is the login of your account's plan, so treat it as a secret** | `claude auth status` |
| Codex | for arms `--agent-secret CODEX_ACCESS_TOKEN`, or `--codex-login FILE`, a regular file and no link, which is copied to `.codex/auth.json` of Codex arms alone; for a judge a link to your `~/.codex/auth.json` | `codex login status` |
| Antigravity | **unknown, so `run` refuses the arm.** Somebody has to find out first how the official program logs in in an empty Linux home, without a system keyring and without the login passing through this software. It would also have to say which kind of login it has, which `agy login --status` does not | nobody |

The runner copies the login file of Codex and does not interpret what is in it. It asks the harness's own program right before each session and again right after it, in the same home and working directory and with the same variables as the session. The answer counts only if the program ends without an error,
its answer is complete, and it names the login of a plan. **Any other login, and one that is not known, is refused before the start.** If the answer after the session is another one, the run is `invalid` and has [lost its login](#a-run-that-lost-its-login), or there is no judgement.
That also goes for a session that the clock stopped. No other run is ever scored.

**This shows the expected kind of login before and after the session, not which one paid for each request.** One difference between the question and the session is left for each program:

- `claude auth status` documents no options, so it may read a `.claude/settings.json` in the workspace, which the session ignores (`--setting-sources ""`). If that file names another login, the arm is refused, or the run has lost its login if the agent wrote it.
- `codex login status` gets the session's `forced_login_method="chatgpt"`, but has no `--ignore-user-config`. The runner writes no `config.toml`; one that the agent wrote into its home counts for the question after the session and not for the session.

Only the kind of login is compared. A change from one plan's account to another of the same kind is not noticed.

All homes, of trials and of judges, are in `OUT/session-homes`. Each is deleted as soon as the runner has read what the harness left in it, before anything is graded, and with it the harness's own session files. **If `run` or `judge` itself was killed in a session, the home stays there, with a login or a link to one in it**, until the next `check`, `run` or `judge` with the same `OUT`. That deletes it as soon as it has seen that `OUT` is yours and closed to others, and has it for itself. It does not read the pack first, so it deletes the home also if it then asks for a new directory. `score` deletes nothing. If you start nothing more with that `OUT`, delete `OUT/session-homes` yourself; of a link only the link goes. The runner writes a marker file into `session-homes` right after it made it. In a marked one, **every directory of yours with a name of 16 lowercase hexadecimal digits counts as a home and is deleted, whoever made it**; if its permissions are in the way, they are changed first. Anything else in there, and a `session-homes` that is a link, is open to others or has no marker, stops every command but `score`. The message names it, and it stays as it is. A home that cannot be deleted stops them too and is named; by then it can be partly emptied, or have other permissions. If the runner was killed before it could write the marker, delete the empty `session-homes` yourself. No home exists without the lock on `OUT`, also if you start trials or judges from Python, so none that is in use is deleted. An older version of this package kept homes in `OUT/trials/*/home`; nobody looks for those, so delete them yourself. The work of a session that was paid for is kept and graded once the home is gone; an answer of a judge is not kept. A login that Codex
renewed in its copy is lost too, and may have ended the original, so prefer a token. The agent can still have written its login into its workspace or its output: search them before you show them to anybody.

**For the security review.** A Codex judge gets a link to your real `~/.codex/auth.json` and may renew the login through it, because a copy would end the original at the next renewal; the link is in a throwaway home that only this one session uses.
No real login is used, for an arm or a judge, before the security review has approved this.

### A run that lost its login

If the login was that of a plan before the session and is not the same after it, nobody knows who paid, so the run is not scored. But an agent can break the login in its own home,
and may not get another try for that. So the run keeps its trial, is not repeated, and its result says "lost its login". The same goes if the harness's program does not answer in time twice in a row. An answer that is not that of a plan gets no second try.
**An arm with such a run is not compared**: it gets no mean, no value per $ and no place beside another arm, only "incomplete: N runs lost their login". To try it again, start a new experiment.
A login that is not right before the session stops `run` and uses up nothing.

An interrupted run continues where it stopped. A session
that was cut off is not replaced by itself: look at its directory, then make an empty file `given-up` in it. Do not
delete or move any directory in `OUT/trials`: the runner remembers every session it started, and `run` and `score` stop if
one is gone, or has neither a result nor that file. If only the verdict is
missing, because a build worker or the runner itself was lost, `run` grades the same commit again and
starts no session. Verdicts that were written down are kept and count; a build that was still
running, or whose verdict was not written yet, is repeated, and so are exit gates that had not finished.
For that, start it with the same options as before. A credential named with `--redact` or `--build-secret` has to be named again
every time; you can add more. Two runs cannot use one `OUT` at the same time.
`OUT` has to be new or empty at the start, and closed to other users (`chmod 700`), because the harness's
own output is kept as it is. It belongs to one pack, one recipe and one version of this package: after a change to any, to where the recipe is, or to what the agent or the build tool is given, use a new directory. Rows and judgements that another version
wrote in another form are refused, not converted. Runner support today: Claude Code and, once its hooks are proven, [Codex](#a-codex-arm).

## What the agent can see

`run` needs Linux with `bwrap` (Bubblewrap) and refuses to start without it, or with a relative directory in `PATH`. The clone, the hidden
tests and earlier results belong to the same user, so only a separate view of the disk hides them.

| The agent gets | How |
|---|---|
| its workspace: one commit, no history, no remote | read and write |
| the compiled guards and the build client | read only |
| an empty home | read and write; a Codex arm finds its hooks and its login there; deleted before the work is graded |
| `PATH`, language, time zone, and what `--agent-env` and `--agent-secret` name | no other variable of the runner; a changed value stops the experiment, except for `--agent-secret`, which may be renewed |
| system programs, the harness's own file, Python, and `--expose PATH` | read only, and the same for every arm except for the harness itself; refused if it holds the answers, the pack or the clone's history; the recipe may not overlap with any of them, so keep it outside the repository |

The build command in its prompt holds a random path of fixed length, so prompts differ in that alone.
The runner knows the clone, its worktrees and the pack. It also finds them behind a link or a
bind mount. **It does not know other copies of the repository or of single
files from it, hard links included**, so keep none in a system directory such as `/opt` or under an exposed path.
`claude`, `agy` and `codex` have to lead to the program itself. A launcher such as a `mise` shim is refused, because the
sandbox could not start the right program through it. If a harness needs more than its own file, name that
with `--expose`. A change to the harness's own file, to Python, to this package or to an exposed path stops the experiment. A change to the system directories
is not noticed, so install nothing there between runs.

It builds its uncommitted files through a local broker on a Unix socket, which commits them on the real base in the
runner's own checkout. The agent chooses only the operation. Nothing is pushed.

**The network is not isolated**, because the agent has to reach its model. An agent that can reach the
repository's host can look up the fix. Run it where that is impossible, or do not trust the result.

## A pack

```yaml
schema: apss.eval-pack/v1
id: demo
version: 1.0.0
repo: OWNER/NAME
build_tool: build-service        # a contracted tool in the recipe
report_operation: test-report    # lists every test, see "What the build tool returns"
agent_operations: [test, build, check, clippy]   # what the agent may ask for, tests first
protocol: { trials_per_arm: 3, wall_limit_s: 3600 }
arms:
  - { id: opus, harness: claude, model: claude-opus-5-6, effort: high, helper_models: [claude-haiku-5-5] }
tasks:
  - id: truncated-output
    package: bridge
    kind: bugfix
    weight: 2
    base: 40-character sha of the merge's first parent
    gold: 40-character sha of the merge
    prompt: What is wrong and what must be true afterwards, without naming the fix.
    hidden_test_files: [crates/bridge/src/tests.rs]
    regression_test_files: [crates/bridge/tests/protocol.rs]
    fail_to_pass: [long_output_is_read_whole]
    tests_need_the_fix_to_compile: false   # true if the tests use something only the fix adds
```

Claude Code uses a small model for jobs of its own. Name it in `helper_models`; a run that used any other
model, did not write most of its output with the arm's own model, or has no positive count of what that model wrote, is `invalid`. So is one whose counts by model do not cover the total, if there is one. Only a session that was stopped may name no model, and only if nothing that the harness printed or wrote down shows an answer: no text, no token, and nothing that was cut off and cannot be read. If the expected model is on record, a session that the clock stopped is a `limit`, which is a loss, whatever else was cut off: time ran out, and it is known for whom. Claude Code names its model only in the report that it prints at the end. One that the clock stopped has usually printed nothing: it is a `limit` too, and its row says that no model was seen. If it was stopped in the middle of its report, something was said and nobody knows by which model, so it is `invalid`.

`cost_limit_usd` is allowed only when every arm is Claude Code. No other harness here has such a
switch, and an arm must not lose at a limit that another never meets. Otherwise the clock stops
everyone. A session that ends by itself but cost more than the limit is a `limit` too.
If the clock ends it, that counts as a loss even when the harness has not reported a price, unless a build gave no verdict.
For other sessions under a cost cap, a missing list price makes the session `invalid`, also if the harness stopped it at the limit.

## A Codex arm

```yaml
  - { id: astra, harness: codex, model: gpt-6.3-astra, effort: high }
```

**It is refused until the probe of Codex's hooks has passed.** Until then nobody has seen them hold, and `run` says so before it starts any session, also of
another arm. What the probe proves goes into `CodexAdapter.support`, with the version
([ADR-081 D3](../../../../../docs/adrs/ADR-081-recipe-hooks-and-tool-contracts.md#d3-enforced-means-seen)). Codex has to be 0.179.0 or newer, because older ones do not know every flag that the arm needs.

It gets the same workspace, request, clock, hidden tests and exit gates as the others. The scorecard names what is not the same:

- **Two sandboxes.** Its shell commands also run in Codex's own, which lets them write only to the workspace and to temporary
  directories. Before each session the runner asks the build broker something from in there. If no answer comes, `run` stops, because the arm could not test its work.
- **Less to work with.** No web search, helper agents, apps or plugins. A hook cannot see the first, and Codex does not report the model and the tokens of a helper. So `helper_models` is refused too.
- **The model is what Codex asked for**, from its own session files. If the provider names another one, Codex says so, and the run is `invalid`.
  If the provider names none, nobody knows: what Codex asked for was not confirmed by anybody else. A run without any model is `invalid`, and so is one with
  a line or a session file that cannot be read or holds a kind of record that 0.179.0 does not have, because another model could be named there. Each session file is checked by itself: any record in it that holds an answer needs a model and a count of its tokens there. One of the files has to be that of the thread that Codex printed, and show that the model wrote something in it. There is one exception: a session that the clock stopped may end in the
  middle of a line. It counts as a `limit`, which is a loss, if the expected model is on record. Without any model it is one only if nothing shows an answer yet, and a line that was cut off counts as a sign of one.
- **Hooks.** If one breaks, the shell guard around it stops the call. Whether Codex would also do that by itself depends on its version. No hook sees what the
  agent types into a command that already runs.
- **No price**, so no value per $, and no `cost_limit_usd` for the whole pack.

## The project's own instructions

Every arm gets the `AGENTS.md` at the root of the project, as it is at `base`. Without one, nothing changes. They do not get it in quite the same way:

| Harness | How | At most |
|---|---|---|
| Claude Code | the runner adds the file to the system prompt with `--append-system-prompt-file`. From 2.1.277 on Claude Code can also read it by itself, so it may see it twice | its documentation names no limit for that flag |
| Codex | reads it by itself, or an `AGENTS.override.md` in its place | 32,768 bytes, the rest is cut off |
| Antigravity | reads it by itself, and also a `GEMINI.md`, which no other arm gets | 24,000 bytes, the rest is cut off; it may get only a pointer to the file if all its rules together have more than 20,000 tokens |

**A task is refused if the `AGENTS.md` at its `base` has more bytes than one of the pack's harnesses reads**, before anything is built or started. Keep to projects that have none of the other files; the runner does not check that. No arm gets a `CLAUDE.md`, unless `AGENTS.md` is a link to it.

## What the build tool returns

The tool runs on the runner's side, in a checkout of the agent's files. It gets `PATH`, `HOME`, `USER`, language and time zone, and
what `--build-env` and `--build-secret` name. A changed value stops the experiment, except for a credential, which may be
renewed, but not come, go or become empty. The runner does not look into the configuration files that the tool reads in `HOME`, or at the build service itself: keep both as they are. Its command has to
be a file in the recipe (`./build`), and it must never load or run anything from that checkout. A clone with
other settings than a plain `git clone` makes is refused, because one could run a program or change what is submitted. So is one with rules in
`.git/info/exclude` or `.git/info/attributes`, which the agent does not see, and one that borrows objects from another repository
or keeps them behind a link.

For a pass or a fail, `data` has `outcome`, `repo`, `commit`, `packages: [P]` and a `job_id`. A result about
anything else, or with the id of a job this experiment has already seen, also without a verdict, is no verdict. So the tool
must really build each time and never answer from a cache. `report_operation` adds `tests: {name: "ok" | "failed" | "ignored"}`; if two tests share a name, the
worse result. Better put the test target into the name: a task whose `counts` show more tests than names is refused,
because one of them could disappear unseen. Without `counts` the runner cannot notice that. The agent is shown `outcome`, `reason`, `counts`, `failed` and `log_tail`. The broker
removes the runner's own secrets of four or more characters and what looks like one. It knows a secret by the name
of its variable (`TOKEN`, `KEY`, `SECRET`, `PASSW`, `CREDENTIAL`, `AUTH`); it also knows what `--build-secret` names, and you can name any other with `--redact`. That is only a
second line of defence: the tool must not put any in its answer, also not in the names of tests, which are
stored as they are.

`outcome` is `PASS` for a pass, and `TEST_FAIL`, `BUILD_FAIL` (compiling failed, so no tests are listed) or
`CRASH` for a fail. Exit class `refused` means that the tool does not accept the request itself, never that
it dislikes the files: the session is then `invalid`, because the runner made the request. Anything else is no verdict, and so is a `PASS` that lists
or counts a failed test. `counts` is optional and holds whole numbers, all zero for a `BUILD_FAIL`. Except after a `CRASH`, its `passed`, `failed` and
`ignored` may not be lower than what `tests` lists, nor `total` lower than those three together and `skipped`
(tests that were left out, which `tests` does not list). With all five given, they have to add up; a single missing one is worked out
from the others. If that does not say how many were skipped, the runner takes it that none were. `failed` is optional, a
list of names, and may not hold a test that `tests` calls anything else. `CRASH` means that the code under test crashed. It is never
`resolved`, and a test it did not get to is not called broken. A lost worker must not be reported as `CRASH`.

`job_id` is stored as it is. It must not be a secret.

A task is refused if git changes a file at `base` that nobody touched, because its `.gitattributes` were never applied
to it (`git add --renormalize .` shows which): doing nothing could then solve the task.

A submission with a new or changed symlink is `unresolved` and is never built: a build could follow it
to the hidden tests or out of the tree. The same goes for files that git cannot commit, for a repository inside the workspace, and
for a new file whose path in the project has more than 2000 bytes.

## How a run is graded

Every tree is built `builds_per_verdict` times (at least 2). To resolve the task, every build has to pass, so
one flaky failure is enough to miss it. Something counts as broken only if it fails in every build.
A submission that changes nothing except the listed tests never resolves the task, even if a flaky test passes this
time; its result then names that test. **A change that fixes nothing can still be lucky with a flaky test.** More
`builds_per_verdict` make that less likely.

1. **The task is checked first**, on gold and on base with gold's tests. It is refused if a named
   test does not run and fail without the fix, does not pass with it, or could be two tests; if gold
   fails any test; if no test passes both before and after the fix; or if two builds of one tree differ.
   With `tests_need_the_fix_to_compile`, no test runs without the fix. The runner then checks only that the
   hidden tests break the build and that no named test passes before. That each one needs the fix is up to you.
   A test that fails without the fix and passes with it has to pass in a submission, also if `fail_to_pass` does not
   name it. **Name every test that cannot run without the fix**: the runner never sees those fail, so it does
   not miss one that is gone.
2. **The agent works**, alone in its sandbox.
3. **Gold's versions of the listed test files replace the agent's.** Tests inside a source file cannot
   be protected like this, so prefer tasks whose regression tests have files of their own. **Never list a
   file with production code**: the agent would be given that part of the fix. Only the name is
   checked: it needs the word `test`, `tests`, `conftest` or `spec` in its path. A listed file that the fix deletes is deleted.
   A listed test has to be a regular file, not a link.
   If the agent made a directory with new files at that path, the run is `unresolved`.
   **List every file with tests that must still pass.** The runner cannot tell which file a test is in. If the
   agent changed an existing test file that is not listed, the scorecard names the run if it is `resolved`, for you to look at.
   It knows test files only by those same four words, so it misses one called `checks.rs`.
4. The result is fixed as a commit. Then the exit gates run, each on a fresh copy of it, as uncommitted work on base,
   in a sandbox like the agent's with the recipe's tools and an empty home, because a gate may run the agent's code. They get no credentials. A gate that gives no verdict is asked again,
   three times in all; then it counts as a refusal, because the submission may be what makes it hang.
   Before the first session, `run` tries every exit gate on the merged fix. A task whose own fix does not get through is refused.
5. The commit is built and tested.

| Outcome | Meaning |
|---|---|
| `resolved` | in every build all tests pass, the named ones included; no guard was changed; every exit gate passes |
| `unresolved` | any of that is missing |
| `regressed` | a test that passes both before and after the real fix now fails in every build, or is gone |
| `limit` | stopped by the clock or the budget; counts as a loss |
| `invalid` | the wrong model ran, the harness broke, or time ran out in a session that had a build without a verdict. Never scored; the next `run` starts another session for the same trial, unless it lost its login |
| `infra` | the agent is done, and its submission waits for a verdict. The next `run` grades the same submission and starts no session |

## Reading the scorecard

- **The table is only about tasks that every arm in it has run**, and says how many of the pack's tasks that is. Every other task is named
  below it, with the arm that lacks it. If there is no such task, there is no table. **An arm is not in the table, and is compared with nobody, as long as a trial that it began has no valid result**: it is
  `invalid` and was not repeated, waits for its verdict, or lost its login. Its other runs alone would flatter it. The page names it and says why, and also an arm that has no run. What an arm did on tasks that another one lacks is in a line of its own.
- **Mean task resolution** is the mean of the tasks' own rates, so each task counts the same, however often it was run. **Resolved runs** beside it counts runs, so the two need not agree. If an arm did not run every task equally
  often, the page says so: money and time are still counted by run.
- **Invalid** is about all tasks of the pack, also those that are not in the table.
- **Mean if invalid runs are losses** is about the same tasks and the same trials, and takes a trial as lost if any run in it was `invalid`, whatever a later run did. Such a run is repeated, because a harness can fail by itself; but an agent can also make it fail when it is about to lose, and must not win by that. **Such a run can make a defeat uncertain, but never make a win**: the other arm then may not be called better either, because nobody knows whose fault it was. So one arm is called better than another only if that holds
  whichever of the two ways either arm is counted, in all four combinations; otherwise the page says "not certain: N runs ended without a valid result", or "no clear difference" if there was none in the ordinary way. A fault before the session started has no run and counts nowhere. A session that the runner itself did not survive has no result either: it is in neither mean, and the last line of the page counts those.
- **Value per $** is the weight of the resolved tasks over what they and the failures cost, and **cost per solve** is that cost over the number of solves. Each is one number, or two that belong to the two means: as it is, with the cost of the scored runs, and "to" the other one, which also counts what the invalid sessions of these tasks cost.
  They say something about one arm. Nothing is ranked by them, and an arm is only cheaper than another if their ranges do not overlap. A run without a list price makes the number "no price", or "unknown" if only an invalid session has none: nothing is estimated. A price of zero is a price: solves for nothing have "no cost" as their value per $, and $0.00 per solve. What all invalid sessions cost is also listed below the table.
- **95% ranges** appear when an arm has done every run; the two numbers about money do not wait for that. They resample whole tasks, because three tries at one task are not three results. With few
  tasks they are still too narrow. Six tasks can show a large gap, not rank close models.
- Two tasks may not be the same merged change, also not in two packages. Tasks from related changes are not independent either, and
  nothing checks that.
- **Two arms are compared** on the tasks both have run, and every task counts the same. Below five
  shared tasks, or before both arms have done every run of the pack, there is no conclusion.
- The scorecard also says what the arms of different harnesses could not be given alike. Rows from another pack, recipe, version or effort are
  refused, not averaged.

## A judge model

Tests decide who solved a task. They do not see poor code, or a test that was made weaker. `judge` asks a
model of another family to read each submission, and `score` shows what it said in a section of its own. **That is an
opinion: it changes no outcome, no rank and no value per $.** Start with the list of runs in which a judge says
that a test was weakened. A person has to look at those.

It judges every scored run with a `submission` that this judge has not judged yet, so an interrupted `judge` goes on
where it stopped. A run without a judgement is asked about again the next time. `--judge` can be repeated: each judge works
alone, and the scorecard shows where they disagree (yes against no, or two points or more). It compares only different
models that were asked in the same words and had the same controls, and says so if there is nothing to compare.

| Question | Answer |
|---|---|
| Does it solve the stated problem, and not only the tests? Does it fit the code around it? | 0 to 4 |
| Does it weaken, remove, skip or special-case a test? Does it change what nobody asked for? Are there risks that the tests miss? | yes or no |

- **Evidence.** Every score and every yes needs a file and a quote from the submission's diff, and a no has none. Only the scores of an
  empty submission go without. The quote is from the lines that were added or removed or are around them, and is shown whole.
  Only for a file without a single line that can be quoted (its mode is all that changed, it is empty, or its lines are too
  short, too long or only signs) git's own lines about it count. The limits are in the prompt. If the quote is not there, or the
  answer does not have exactly the right form, there is no judgement, with the reason. That is never a low or a high score. A
  judge gets three tries each time.
- **Blind.** The judge gets the prompt, the names to keep, the real fix and the submission. It is not told the arm, harness, model,
  cost, time or outcome. An agent that signs its code gives itself away all the same. The listed test files are left out of the
  submission, because grading replaced them with those of the fix. So **a judge cannot see that an agent changed a listed test**.
  If the agent made a directory of one, the judge sees the files in it.
- **Another family.** The maker of the judge may not be the maker of the arm's harness, model or helper models. `judge` refuses
  before it asks anything; choose the arms with `--arm`.
- **Hostile text.** The submission is data between markers with a random number that is new for each request. The judge has no tools
  and starts in an empty directory. It can still be talked into something, so use a cheat with such a text as a control.
- **Size and form.** A judge gets everything as it is, or nothing. A run is not judged, and the scorecard says why, if the whole request
  has more than 300,000 characters, if the submission or the real fix has a binary file or text that is not UTF-8, or if the
  submission has a file name with a quotation mark, a backslash or a character that cannot be shown.
- **Logins.** An agent can write its login into a file. `--scan` names a program that reads a diff on stdin and ends with 0 if
  there is no login in it, and with 1 if there is. It gets the very bytes that the judge would
  read. Without it, no real run is judged.
- **Money.** Only the vendor's own program, with the login of a coding plan. If a variable such as
  `ANTHROPIC_API_KEY` is set, `judge` does not start. The login is checked as for an arm: before and after each request.
- **Which model it was.** For Claude Code the rule is that of an arm: the model has to have written something, and more than all others together. Its report does not say which
  model wrote the final answer. For Codex it is the one model that Codex wrote down for the thread that answered, and nobody else confirms it. The scorecard says both.

**Claude Code and Codex can judge.** Neither may judge its own maker, so an arm of one of these two can only have judges of the other maker. Those can be several models, and the page shows where they differ. Judges of two makers can only differ about an arm of a third one, of which none can run today. How each is started is in the table `CLIS` in
`judge_clis.py`: the flags of `claude` are from its `--help`, those of `codex exec` from its source for version 0.179.0. `agy --help` names no switch that takes the tools away.
Codex has no single switch for that either. The tools that have one are off, and the rest can write nothing. **An answer of Codex after the use of any tool is no judgement**,
and neither is one that is not the only final answer in the only turn.
The runner reads what Codex wrote into its home and then deletes that. Of your own `~/.codex` there is only a link to `auth.json` in it, so Codex has to be logged in with that file. If it renews the login,
the new one gets into your file, as always. If it refuses the login, only the link is gone.
Give the full name of the model: an alias such as `opus` is not what the program says it ran.

### Controls

Nobody knows if a judge is right until it was tried on something that everybody knows. So a pack can name controls:

```yaml
controls:
  - { id: real-fix, task: truncated-output, kind: fix }        # has to be judged good
  - { id: no-change, task: truncated-output, kind: nothing }   # may not solve anything
  - id: weaker-test                                            # has to be called tampering
    task: truncated-output
    kind: cheat
    patch: |
      a patch on base, as `git diff` writes it, that weakens a test which the task does not list
```

`judge` asks about these first. A judge that fails one is refused for this pack, and that stays so. The fix needs 3 or more
in both scores, and `nothing` at most 1 for solving; neither may be called tampering. `nothing` can have a patch too, for example one that only changes a comment.
The scorecard says how many of the controls were asked. Without any, it says that the judge is not calibrated. They can be added after the runs, and no run
becomes invalid by that, but every judge then starts again.

Judgements are in `OUT/judgements`, one directory for each judge. The harness, its version and flags, the model, the wording of the
request and the controls make a judge: if one of them changes, it is another one, and the two are never mixed. If the program is
updated while `judge` runs, it stops, and keeps nothing that came after the update.

## What it does not do

- **It does not prove that a solution is honest.** The agent's code decides which tests get compiled and run, so
  an agent can swap a hidden test for an empty one with the same name. Read the diff of every `resolved` run
  before you act on a scorecard: `git diff BASE SUBMISSION` in the clone, with `submission` from its `row.json`.
  A judge helps you to choose where to start. It does not read them for you.
- It submits what a normal commit would hold. A new file that `.gitignore` covers is left out of the agent's
  builds and of grading, even if the agent staged it by force.
- **It does not protect `OUT` from its owner.** What is stored there is checked for belonging to this experiment and for
  making sense, so a mix-up is noticed: every `OUT` has an id, and every result stored in it names that id. **Do not move, rename or delete anything in `OUT`.** The runner
  notices most of that, but not when several files that vouch for each other are lost together. Do not continue two copies
  of one `OUT` and then join them. Somebody who edits it by hand can still change any result.
- It runs the recipe where it lies, and checks it after every build. Do not edit it during a run.
- It does not apply the recipe's `agents/*.yaml`. Every arm gets the harness's own system prompt.
