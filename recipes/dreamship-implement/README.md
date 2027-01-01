# dreamship-implement recipe

Implements one DreamShip OS change, test first, and proves it on the build service instead of
compiling in the workspace. A change that can be seen also has to be looked at. An agent recipe by
APS-V1-0005 1.1.0, with one agent each for Claude
Code (`main`), Codex (`codex`) and Antigravity (`antigravity`).

**Status: no model has run it yet.** What has run is a script in the agent's place, against the
real build service.

| Part | What it does |
|---|---|
| `SYSTEM.md` | How to work, how to read a verdict, when the agent is done |
| `tools/build-service` | The contract the agent asks for. It uploads the files as they are: no push, no GitHub credential |
| `visual-check.yaml` | Which changes can be seen, and what always has to be true of them. Code reads it before the agent starts, and compares it with the changed files after it has ended, so no agent can skip it |
| `tools/visual-evidence` | The contract for the tool that takes the pictures. **No such tool exists yet** |
| `tools/off-limits`, `hooks/` | Refuses changes to `.github/workflows/` and `harness/sensors/baseline.json`, also those a shell made. During the session it is a reminder, because an agent can rewrite its own history; the check after it ends is the gate, and `jobs run` does not run that yet |

## Run it

The operator installs the tool once, outside any workspace, and registers what was installed. Its
`tool.yaml` has the contract of this recipe and names a program of its own; the one in
[`verified-builder`](../../packages/syn-recipe/examples/verified-builder/tools/build-service)
drives `bs`.

```bash
uv run python -m syn_recipe.jobs register /path/to/build-service --program bs --env HOME --env BS_PLACE \
  > registry.yaml

BS_PLACE=PLACE uv run python -m syn_recipe.jobs run recipes/dreamship-implement --agent main \
  --registry registry.yaml --repo AweHelm/dream-ship-os --clone CLONE --base SHA --out NEW_DIRECTORY \
  -- COMMAND
```

For a change that can be seen, add `--visual-criteria FILE`, `--judge PROGRAM` and
`--judge-maker NAME`. See
[how a change is looked at](../../packages/syn-recipe/README.md#have-a-change-looked-at).

`PLACE` says on which workers the builds may run: one of the values that `bs remote --help` lists
for `--place`. Without it every build is refused.

`COMMAND` starts the agent in a copy of the repository, with `tool` on its `PATH`. See
[the package's README](../../packages/syn-recipe/README.md#give-a-job-its-tools) for what a job
leaves behind, and for what this command does not do.

## Changes that can be seen

**Until somebody registers `awehelm.visual-evidence`, every such change ends as `UNMEASURED`, with exit
code 3.** So does every change of a file that `visual-check.yaml` does not know, with `needed` as
`"unknown"`. **That is so for the code of the engine**, because it can change every picture and no surface
shows it yet. Changes of documentation, CI and tests alone work as before.

The agent takes the pictures itself, so that it can correct what it sees. Then code gives the same
pictures to a judge. Code knows that every picture was sent to the agent's client to its last byte, and
not whether the agent looked at one. So
only the judge's look counts. The judge has to read a number from a picture, which shows that it can see
pictures, and not that it is right about these.

| Agent | How it opens a picture |
|---|---|
| `main` (Claude Code) | `Read` |
| `codex` | `view_image` |
| `antigravity` | `view_file`. Not tried yet, and nobody has shown that it can |

What the tool has to do, besides its [contract](tools/visual-evidence/tool.yaml):

- `capture` builds the commit, opens the surface, and returns the files that
  [the package's README](../../packages/syn-recipe/README.md#have-a-change-looked-at) lists. It returns
  them also with exit code 1, if there are some.
- Exit code 0 says that the surface was shown, and nothing about how it looks. 1 says that the commit
  does not build, or that the surface broke, for example with an error in the browser. 3 is for what is
  not the commit's fault, such as a machine without a GPU.
- Each frame shows something. A blank picture means `UNMEASURED`.
- Its JSON has `outcome` (`PASS` for 0; `BUILD_FAIL` or `CRASH` for 1), `repo`, `commit` and a new
  `job_id`. `effects` is `remote-compute`: it changes nothing but its own job.

To add a surface, name it in `visual-check.yaml` and in `SYSTEM.md`, and teach the tool to open it. Only
what surely cannot be seen belongs under `not_visible`.

## Check it

```bash
apss-dev run agent-recipe validate recipes/dreamship-implement   # the standard's validator
uv run syn-recipe check recipes/dreamship-implement
```
