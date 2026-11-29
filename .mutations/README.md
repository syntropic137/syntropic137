# Mutation evidence for #2007 part 1

Kill test: `apps/syn-api/tests/test_2007_retained_examples_on_health.py` (no Docker needed).

| Patch | Bug | Killed by |
|---|---|---|
| 01-no-cap.patch | every retained dir is served, no cap of 5 | test_seven_dirs_serve_five_largest_while_totals_cover_all_seven |
| 02-smallest-first.patch | examples ordered smallest first | test_seven_dirs_..., test_two_reasons_keep_separate_example_lists |
| 03-totals-from-examples.patch | count and size_bytes computed from the capped examples | test_seven_dirs_serve_five_largest_while_totals_cover_all_seven |
