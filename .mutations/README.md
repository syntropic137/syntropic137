# Mutation evidence for #1871 slice 4

Each patch is killed by
`packages/syn-adapters/tests/test_realtime_projection.py::TestInterruptionEndsTheRunStream::test_workflow_interrupted_closes_only_its_run_stream_and_reaches_activity`.

| Patch | Bug |
|---|---|
| 01-interrupt-not-terminal | forwarded without the terminal sentinel |
| 02-interrupt-not-subscribed | adapter does not subscribe, coordinator drops the event |
| 03-interrupt-wrong-channel | broadcast on another execution's channel instead of activity |
