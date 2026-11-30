# Mutation evidence: CLI option `choices` (#1871 slice 5, PR #2410)

These are vitest mutants, not pytest ones. Each patch re-introduces one bug in
`apps/syn-cli-node/src/framework/cli.ts`. Run each from the repo root; the
command must FAIL (a named test red) for the mutant to count as killed:

```
git apply .mutations/<patch> && (cd apps/syn-cli-node && pnpm vitest run tests/framework/cli.test.ts tests/commands/triggers.test.ts); git checkout -- apps/syn-cli-node/src
```

| Patch | Bug | Killing tests | Local result (at the commit adding this file) |
|---|---|---|---|
| `01-choices-not-enforced.patch` | choices never checked | `cli.test.ts` "refuses a value outside choices…", "checks every value…"; `triggers.test.ts` "refuses an unknown status with exit 2…" | killed (3 failed) |
| `02-exit-1-not-2.patch` | refused with exit 1 instead of `EXIT_USAGE` (2) | same three | killed (3 failed) |
| `03-first-multiple-value-only.patch` | only the first value of a `multiple` option checked | `cli.test.ts` "checks every value of a multiple option, not just the first" | killed (1 failed) |
