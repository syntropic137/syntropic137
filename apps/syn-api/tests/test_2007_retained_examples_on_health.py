"""/health names the directories the reclaimer keeps, not just counts them (#2007).

Asserted on what the probe returns, serialised the way /health serves it, so
a hop that drops the examples between the reclaimer's pass and the response
fails here.
"""

from __future__ import annotations

import pytest

from syn_api.services import health_probes, workspace_reclaim_status
from syn_api.services.workspace_dir_reclaim import ReclaimPass, RetainedDir
from syn_api.services.workspace_reclaim_status import RETAINED_EXAMPLES_PER_REASON, ReclaimStatus
from syn_api.types import RetainedWorkspaceDirs
from syn_domain.contexts.orchestration import RetainedReason

pytestmark = pytest.mark.unit

_SECRET_DETAIL = "could not delete /srv/host/secret-path: PermissionError"


def _served(monkeypatch: pytest.MonkeyPatch, *kept: RetainedDir) -> list[RetainedWorkspaceDirs]:
    status = ReclaimStatus()
    status.record(ReclaimPass(retained=kept), at=1.0)
    monkeypatch.setattr(workspace_reclaim_status, "_status", status)
    health = health_probes.describe_workspace_reclaim()
    assert health is not None
    return health.retained


def _dir(ws: str, size: int, reason: RetainedReason = RetainedReason.DIRTY) -> RetainedDir:
    return RetainedDir(ws, reason, _SECRET_DETAIL, size, execution_id=f"exec-{ws}")


def test_seven_dirs_serve_five_largest_while_totals_cover_all_seven(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sizes = {"ws-a": 30, "ws-b": 70, "ws-c": 10, "ws-d": 50, "ws-e": 50, "ws-f": 20, "ws-g": 60}
    [served] = _served(monkeypatch, *(_dir(ws, size) for ws, size in sizes.items()))
    assert served.count == 7
    assert served.size_bytes == sum(sizes.values()) == 290
    assert [(e.workspace_id, e.size_bytes) for e in served.examples] == [
        ("ws-b", 70),
        ("ws-g", 60),
        ("ws-d", 50),  # ties broken by workspace_id
        ("ws-e", 50),
        ("ws-a", 30),
    ]
    assert served.examples[0].model_dump_json() == (
        '{"workspace_id":"ws-b","execution_id":"exec-ws-b","size_bytes":70}'
    )
    assert _SECRET_DETAIL not in served.model_dump_json()


def test_an_unowned_dir_serves_execution_id_as_null(monkeypatch: pytest.MonkeyPatch) -> None:
    kept = RetainedDir("ws-orphan", RetainedReason.CAPTURE_UNKNOWN, "x", 9, execution_id=None)
    [served] = _served(monkeypatch, kept)
    assert [e.model_dump_json() for e in served.examples] == [
        '{"workspace_id":"ws-orphan","execution_id":null,"size_bytes":9}'
    ]


def test_two_reasons_keep_separate_example_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    served = _served(
        monkeypatch,
        _dir("ws-1", 5, RetainedReason.DIRTY),
        _dir("ws-2", 8, RetainedReason.DELETE_FAILED),
        _dir("ws-3", 3, RetainedReason.DIRTY),
    )
    by_reason = {r.reason: [e.workspace_id for e in r.examples] for r in served}
    assert by_reason == {
        RetainedReason.DIRTY: ["ws-1", "ws-3"],
        RetainedReason.DELETE_FAILED: ["ws-2"],
    }


def test_the_probe_still_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Broken(ReclaimStatus):
        def snapshot(self, now: float) -> workspace_reclaim_status.ReclaimSnapshot:
            raise RuntimeError("boom")

    monkeypatch.setattr(workspace_reclaim_status, "_status", _Broken())
    assert health_probes.describe_workspace_reclaim() is None


def test_the_served_description_states_the_real_cap() -> None:
    description = RetainedWorkspaceDirs.model_fields["examples"].description or ""
    assert f"at most {RETAINED_EXAMPLES_PER_REASON})" in description
