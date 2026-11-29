# Mutation evidence for #1871 slice 1 (PR #2406)

These are vitest tests, not pytest. To run each mutant from the repo root:
`git apply <patch>`, then the command below, then `git apply -R <patch>`.

| Patch | Bug re-introduced | Test command (must fail) | Killing tests |
|---|---|---|---|
| `01-json-ignored.patch` | `--json` ignored by `health.ts` and `version.ts` | `pnpm --dir apps/syn-cli-node exec vitest run tests/commands/health.test.ts tests/commands/version.test.ts` | health: "prints exactly the /health body with --json", "still exits non-zero with --json…"; version: "prints the CLI, the server build and the skew…", "reports an unreachable server inside the JSON…" |
| `02-warnings-dropped.patch` | `warnings` left out of the human output | `pnpm --dir apps/syn-cli-node exec vitest run tests/commands/health.test.ts` | "does not say Healthy over a Codex credential warning", "lists warnings beside the reasons when degraded" |
| `03-healthy-unless-unhealthy.patch` | "Healthy" printed whenever status is not "unhealthy" | `pnpm --dir apps/syn-cli-node exec vitest run tests/commands/health.test.ts` | "prints degraded status with reasons", "does not say Healthy over a Codex credential warning", "lists warnings beside the reasons when degraded" |

All three were killed in the implement workspace on 2026-11-29. That run is not trusted evidence.
