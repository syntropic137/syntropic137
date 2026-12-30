# Mutation evidence for #1871 slice 6 (PR #2426)

These tests are vitest, not pytest, so the pytest-based `just mutation-evidence`
runner cannot run them. Run each mutant by hand from the repo root:

```
git apply .mutations/<patch> && (cd apps/syn-cli-node && pnpm exec vitest run <tests>); git apply -R .mutations/<patch>
```

| Patch | Bug it re-introduces | `<tests>` | Expected |
|---|---|---|---|
| `01-display-id-always-truncates.patch` | `displayId` shortens even when stdout is not a TTY | `tests/output/ids.test.ts tests/commands/triggers.test.ts tests/commands/sessions.test.ts` | killed (3 failed in the implement phase) |
| `02-display-id-inverts-tty-check.patch` | `displayId` shortens only when NOT a TTY | `tests/output/ids.test.ts tests/commands/triggers.test.ts tests/commands/sessions.test.ts` | killed (6 failed) |
| `03-triggers-list-bypasses-display-id.patch` | `triggers list` cuts the trigger id itself instead of calling `displayId` | `tests/commands/triggers.test.ts` | killed (2 failed) |
