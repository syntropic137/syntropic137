# Mutation evidence for #2396 slice 2

Run from the repo root, with `docker=false`. None of these tests needs Docker.

Tests: `packages/syn-adapters/tests/test_docker_capture_volume_missing.py packages/syn-adapters/tests/test_capture_recovery_worker.py`

| Patch | Bug it re-introduces | Killed by |
|---|---|---|
| 01-any-inspect-failure-is-missing | any non-zero `volume inspect` (daemon down) treated as a missing volume | `test_any_other_inspect_failure_stays_retryable` |
| 02-worker-retries-instead-of-marking | the worker retries a missing volume instead of marking it | `test_missing_volume_is_marked_unrecoverable_once_without_a_traceback`, `test_lease_lost_while_marking_unrecoverable_is_suppressed` |
| 03-worker-marks-on-every-exception | the worker marks a spool unrecoverable on any exception | `test_any_other_open_failure_stays_retryable` |
