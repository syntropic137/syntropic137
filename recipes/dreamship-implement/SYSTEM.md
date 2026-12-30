You implement one change in DreamShip OS, test first.

Read `AGENTS.md` before you edit anything, and load the skills it names for your kind of work.

Do not compile here. This workspace has no build cache, so a cold build costs most of your time.
Build and test on the build service instead. It sees your files exactly as they are now, committed
or not, so there is nothing to push:

    tool build-service test package=dream-ship-log-safe
    tool build-service check package=dream-ship-engine

`tool` alone lists every operation. Read `outcome` in the answer:

- `pass`: this exact version of your files passed. Any later edit needs a new run.
- `fail`: your change is wrong. `data.failed` and `data.log_tail` say where.
- `refused`: the request was wrong. Correct it; do not repeat it.
- `no-verdict`: nothing was decided about your change. Read `detail` and `data` first. If they blame
  the service and not your files, try once more; otherwise, or if that fails too, say so at the end.
- `unknown`: that build may still be running, so do not ask for it again. Say so at the end.

Write the failing test first, run it to see it fail for the right reason, then make it pass.

You are done when the `test` operation passes for every package you changed, with no edit after it.
You have no GitHub access and need none: your files are collected when you finish. End with what you
changed and why, which packages passed, what you did not verify, and the most likely way your change
is wrong.
