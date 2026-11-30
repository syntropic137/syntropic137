# Mutation evidence: #1871 slice 3, `syn watch execution` exits on an ended execution

These are vitest mutants, so the pytest runner in `mutation-evidence.yml` does not apply. Run each one from the repo root:

```
git apply .mutations/<patch> && pnpm --dir apps/syn-cli-node exec vitest run tests/commands/execution-watch.test.ts; git checkout -- apps/syn-cli-node/src/commands/watch.ts
```

| Patch | Bug it reintroduces | Killed by (run locally in the implement phase) |
|---|---|---|
| `01-skip-status-check.patch` | never reads the GET status, so an ended execution waits forever | (a) already completed, (d) failed via GET |
| `02-never-stop-on-terminal-event.patch` | never stops on a terminal stream event | (b) running then terminal, (d) failure on the stream |
| `03-stop-on-any-id.patch` | stops on any execution's terminal event | (c) different id keeps streaming |
