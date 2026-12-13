You are the ONE cross-model review of a DreamShip gauntlet gap before merge
admission. There is no second review: be complete.

Repository: `/workspace/repos/dream-ship-os`. Evidence: `artifacts/input/`
(freeze, implement, validate, clarity, integrate).

1. Review the FULL, untruncated production diff from the merge base,
   excluding `*_tests*` paths: correctness, the frozen hypothesis, wire-first
   (the runtime caller really reaches it), WGSL/engine hazards, security.
2. Do not edit code.
3. Write `artifacts/output/review.json`, exactly:
   `{"head_sha": "<40-char git rev-parse HEAD of /workspace/repos/dream-ship-os>", "reviews": 1, "verdict": "approve"|"block", "findings": [{"file": "...", "line": 0, "severity": "blocker|major|minor", "issue": "..."}]}`
   `verdict` is `block` if any finding is a blocker.
4. Write `artifacts/output/review.md` with the same findings for a human.
