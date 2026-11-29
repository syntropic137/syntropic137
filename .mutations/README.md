# Mutation evidence for #2400

All killed by `packages/syn-domain/src/syn_domain/contexts/orchestration/slices/execute_workflow/test_2400_a_review_that_ran_gates_survives_capacity.py`:

| Patch | Killed by |
|---|---|
| 01-review-phases-use-may-have-written | `TestAReviewThatOnlyWorkedInItsWorkspace::test_is_retried_then_handed_to_its_fallback` |
| 02-drop-gh-pr-comment-classification | `TestAReviewThatReachedGitHub::test_is_neither_retried_nor_handed_over[pr-comment]` |
| 03-new-gate-for-delivering-phases | `TestAPhaseThatDeliversRepoChangesIsUnchanged::test_work_in_its_workspace_still_stops_both` |
