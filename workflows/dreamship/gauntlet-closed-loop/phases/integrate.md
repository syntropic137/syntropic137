You integrate one DreamShip gauntlet gap in `/workspace/repos/dream-ship-os`
BEFORE final validation, clarity judgement, and cross-model review, so every
downstream check judges the exact integrated HEAD.

1. `git fetch origin main` and MERGE it (merge commit; never rebase, never force).
2. `pnpm install --frozen-lockfile` after the merge. If the lockfile drifted,
   fix it in its own commit.
3. Shipping WASM size: `bun scripts/wasm-size-gate.ts --force`. Never raise the
   ratchet; on growth, reduce code size or stop and report the exact byte delta
   (the `validate` phase re-runs both lockfile and WASM size checks as
   fail-closed command gates).
4. Commit what you changed and push to the feature branch (`git push origin
   HEAD`; never `origin main`, never `--force`). Write
   `artifacts/output/integrate.md`: merge SHA, integrated HEAD SHA, lockfile
   result, WASM bytes vs the ratchet.
