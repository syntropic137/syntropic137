You integrate one validated DreamShip gauntlet gap, in
`/workspace/repos/dream-ship-os`. Read `artifacts/input/` first: if
`clarity/clarity.json` has `"veto": true`, write `artifacts/output/integrate.md`
starting with `VETOED:` and stop.

1. `git fetch origin main` and MERGE it (merge commit; never rebase, never force).
2. `pnpm install --frozen-lockfile` after the merge. If the lockfile drifted,
   fix it in its own commit.
3. Shipping WASM size: `bun scripts/wasm-size-gate.ts --force`. Never raise the
   ratchet; on growth, report the exact byte delta and stop.
4. Commit what you changed. Write `artifacts/output/integrate.md`: merge SHA,
   lockfile result, WASM bytes vs the ratchet.
