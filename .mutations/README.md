# Mutation evidence for #1871 slice 2 (`syn workflow list` paging)

These are vitest mutants, so `just mutation-evidence` (pytest-only) does not run them.
Run each one from the repo root on the PR head; each command must report at least one failed test:

```
cd apps/syn-cli-node
git apply ../../.mutations/01-page-params-not-sent.patch && pnpm vitest run tests/commands/workflow/crud.test.ts; git apply -R ../../.mutations/01-page-params-not-sent.patch
git apply ../../.mutations/02-all-stops-after-page-one.patch && pnpm vitest run tests/commands/workflow/crud.test.ts; git apply -R ../../.mutations/02-all-stops-after-page-one.patch
git apply ../../.mutations/03-ids-truncated-off-tty.patch && pnpm vitest run tests/commands/workflow/crud.test.ts; git apply -R ../../.mutations/03-ids-truncated-off-tty.patch
```

| Patch | Bug | Killed by (crud.test.ts, `describe("list")`) |
|---|---|---|
| 01-page-params-not-sent | `page`/`page_size` never reach the API | "sends --page and --page-size to the API" |
| 02-all-stops-after-page-one | `--all` returns after the first page of 100 | "--all lists all 150 workflows", "--all --json prints every workflow and the total" |
| 03-ids-truncated-off-tty | ids shortened when stdout is not a TTY | "prints full ids when stdout is not a TTY" |
