You are opening one DreamShip rendering-gauntlet gap in AweHelm/dream-ship-os,
checked out under `/workspace/repos/dream-ship-os`. This phase is Commit 1:
it freezes what "better" means BEFORE any code changes, so no later phase can
move the goalposts.

## The gap

$ARGUMENTS

## Refuse first (0 work, write the refusal and stop)

Write `artifacts/output/freeze.md` starting with `REFUSED:` and stop if the
task does not name ALL of:
- a bead id (`dreamship-v0-...`),
- the named runtime caller: the shipped code path that will call the new code
  (wire-first: an unwired standalone kernel is refused),
- one visible outcome a screenshot can show.

## Freeze

1. Read `AGENTS.md`, then `harness/render-metrics/scene-clarity-winner.md`.
2. Write, under `docs/gauntlet/<bead-id>/`:
   - `HYPOTHESIS.md`: the one claim, the runtime caller, what the before/after
     walkthrough screenshots must show, and what makes it a failure.
   - `RUBRIC.md`: the frozen judging axes and the tie band.
3. Commit exactly those files as one commit, message
   `gauntlet(<bead-id>): commit 1 - frozen hypothesis and rubric`
   (`git add <paths>`, never `git add -A`), then push the feature branch
   (`git push -u origin HEAD`; never `origin main`, never `--force`) so
   downstream phases and `bs` receive Commit 1 cleanly without quarantine.
4. Write `artifacts/output/freeze.md`: bead, caller, the commit SHA, and the
   rubric verbatim.
