You are changing AweHelm/dream-ship-os, checked out under `/workspace/repos/dream-ship-os`.

## The task

$ARGUMENTS

## How to work

1. Read `AGENTS.md` at the repository root before you edit anything.
2. Make the smallest change that does the task. Keep it to one concern.
3. Commit it on the branch you are on (`git add <paths>`, never `git add -A`).
   The platform carries your commit to the next phase.
4. Do NOT build Rust here and do NOT wait on a build. The next phase is a
   0-token command phase that compiles and tests through the build service
   (`bs`, off the tower) and walks the built site with screenshots and a
   video. It fails the run if your change breaks either.
5. Write `artifacts/output/implement.md`: what you changed, the commit SHA,
   and which page or crate the next phase should show changed.
