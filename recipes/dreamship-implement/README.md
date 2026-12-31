# dreamship-implement recipe

Implements one DreamShip OS change, test first, and proves it on the build service instead of
compiling in the workspace. An agent recipe by APS-V1-0005 1.0.0, with one agent each for Claude
Code (`main`), Codex (`codex`) and Antigravity (`antigravity`).

**Status: no model has run it yet.** What has run is a script in the agent's place, against the
real build service.

| Part | What it does |
|---|---|
| `SYSTEM.md` | How to work, how to read a verdict, when the agent is done |
| `tools/build-service` | The contract the agent asks for. It uploads the files as they are: no push, no GitHub credential |
| `tools/off-limits`, `hooks/` | Refuses changes to `.github/workflows/` and `harness/sensors/baseline.json`, also those a shell made. During the session it is a reminder, because an agent can rewrite its own history; the check after it ends is the gate, and neither `jobs run` nor a workflow phase runs that yet |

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

`PLACE` says on which workers the builds may run: one of the values that `bs remote --help` lists
for `--place`. Without it every build is refused.

`COMMAND` starts the agent in a copy of the repository, with `tool` on its `PATH`. See
[the package's README](../../packages/syn-recipe/README.md#give-a-job-its-tools) for what a job
leaves behind, and for what this command does not do.

## Check it

```bash
apss-dev run agent-recipe validate recipes/dreamship-implement   # the standard's validator
uv run syn-recipe check recipes/dreamship-implement
```
