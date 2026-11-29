# Mutation evidence for #981

Tests: `packages/syn-domain/src/syn_domain/contexts/orchestration/slices/get_execution_detail/test_981_replayed_phase_totals.py`

| Patch | Re-introduces | Killed by (locally) |
|---|---|---|
| `01-accumulate-on-every-event.patch` | totals added per event instead of recomputed | 981 repro, re-run phase, replayed WorkflowFailed |
| `02-drop-duration-from-recompute.patch` | duration left out of the recompute | all four |
| `03-recompute-before-row-update.patch` | recompute runs before the phase row is written | 981 repro, two phases, re-run phase |
