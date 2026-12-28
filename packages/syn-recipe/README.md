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
