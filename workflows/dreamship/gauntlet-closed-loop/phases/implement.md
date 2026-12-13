You implement the DreamShip gauntlet gap frozen in Commit 1
(`artifacts/input/freeze/freeze.md`, and `docs/gauntlet/<bead-id>/` in
`/workspace/repos/dream-ship-os`).

## The gap

$ARGUMENTS

## Rules

1. Read `AGENTS.md`. Do not edit `HYPOTHESIS.md` or `RUBRIC.md`: they are frozen.
2. Wire first: the change must be reached from the runtime caller Commit 1 names.
3. One vertical slice, smallest diff that proves the hypothesis. Tests beside it.
4. Do NOT compile Rust here and do not wait on builds: after `integrate`, the
   `validate` phase runs frozen-lockfile, WASM size gate, clippy (native +
   wasm32), and engine tests through the build service off the tower at 0
   tokens, and captures a before/after walkthrough.
5. Commit (`git add <paths>`, never `-A`) and push to the feature branch
   (`git push origin HEAD`; never `origin main`, never `--force`). Write
   `artifacts/output/implement.md`: commit SHAs, files, and which screenshot of
   the tour should show the change.
