"""easybutt0n-440: a COMPLETED run with a bad result file ends FAILED.

BLOCKER 1 of the review of PR 289: a run whose result file is missing or
invalid was marked DONE, not FAILED.

The chain that produced the defect, and the chain this file pins down:

1. The completion authority rules the round "completed" and sets
   ``ctx.completion_satisfied = True`` (manager.py, before the gate).
2. The gate decides "failed" with one of the end reasons
   (``result_missing`` / ``result_invalid``) and the manager carries that
   decision into the abort/failure reason -- but the completion flag was
   left standing, so it still said "satisfied".
3. ``_final_report`` ranked ``completion_satisfied`` ABOVE the end reason,
   so the report said status "complete".
4. The launcher reads ``report["completion_satisfied"]`` and takes the
   ``mark_done`` branch on it, so the queue entry said DONE.

The fix is in both places: the failed branch of the end clears
``completion_satisfied``, and ``_final_report`` consults the end reason
first.

Every test here starts from ``completion_satisfied True`` -- the real state
the run is in when the gate runs -- and traverses the whole chain: the
``_human_gate`` decision, the ``_final_report`` status, and the launcher's
own marking of the queue entry.

Every fixture lives in a temporary directory.  The live harness's own runs
folder is never touched.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from lh_harness.launcher import Launcher
from lh_harness.manager import _GateContext, _final_report, _human_gate
from lh_harness.queue import QueueStore, default_queue_config


class _Config:
    """The few config fields the gate reads."""

    max_total_episodes = 1


class _FakeSupervisor:
    """In-memory supervisor stand-in, as the launcher tests use."""

    def __init__(self, runs_root: Path) -> None:
        self.runs_root = runs_root
        self._runs: dict[str, dict[str, Any]] = {}
        self._owners: dict[str, dict[str, Any]] = {}
        self._statuses: dict[str, dict[str, Any]] = {}

    def add_run(
        self,
        run_id: str,
        workspace: str | Path,
        *,
        status: str = "running",
        trio: str | None = None,
    ) -> None:
        self._runs[run_id] = {"id": run_id, "workspace": str(workspace), "trio": trio}
        self._owners[run_id] = {
            "run_id": run_id,
            "workspace": str(workspace),
            "task": "existing task",
            "agent": "codex",
        }
        self._statuses[run_id] = {"status": status, "run_id": run_id}

    def list_run_items(self) -> list[dict[str, Any]]:
        return list(self._runs.values())

    def owner(self, run_id: str) -> dict[str, Any]:
        return self._owners.get(run_id, {})

    def status(self, run_id: str) -> dict[str, Any]:
        return self._statuses.get(run_id, {"status": "idle", "run_id": run_id})

    def _run_logs_dir(self, run_id: str) -> Path:
        return self.runs_root / run_id / "lh_harness"

    def create_run(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("this test never launches a run")


def _gate_context(tmp_path: Path, decision: dict[str, Any]) -> _GateContext:
    """A gate context that starts from ``completion_satisfied True``.

    That is the real state: the completion authority rules "completed"
    and sets the flag BEFORE the gate decides how the run ends.
    """

    async def _hook(_context: dict[str, Any]) -> dict[str, Any]:
        return decision

    return _GateContext(
        human_hook=_hook,
        task="do the thing",
        rounds=[],
        log_dir=tmp_path / "logs",
        config=_Config(),
        events_path=tmp_path / "logs" / "events.jsonl",
        round_budget=3,
        completion_satisfied=True,
    )


def _failed_end_decision(reason: str) -> dict[str, Any]:
    """The gate's decision for a completed run whose result file is bad."""

    return {
        "action": "stop",
        "instructions": "",
        "extra_rounds": 0,
        "reason": reason,
        "finished_without_asking": True,
        "end_outcome": "failed",
        "end_reason": reason,
        "failure_reason": reason,
    }


# ---------------------------------------------------------------------------
# The gate clears the completion flag on a failed end
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reason",
    [
        "result_missing: out/report.json",
        "result_invalid: out/report.json",
    ],
)
def test_the_failed_end_clears_completion_satisfied(tmp_path: Path, reason: str) -> None:
    """A failed end leaves the run NOT satisfied.

    The completion authority had already set the flag (that is what made
    the round "completed"); a missing or invalid result file means the
    task was not satisfied after all, so the flag has to go.
    """
    ctx = _gate_context(tmp_path, _failed_end_decision(reason))

    result = asyncio.run(_human_gate(ctx, "completed", 1, "state"))

    assert result is True
    assert ctx.abort_reason == reason
    assert ctx.failure_reason == reason
    assert ctx.completion_satisfied is False


# ---------------------------------------------------------------------------
# The report consults the end reason before the completion flag
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reason",
    [
        "result_missing: out/report.json",
        "result_invalid: out/report.json",
    ],
)
def test_the_final_report_is_failed_for_a_satisfied_run(tmp_path: Path, reason: str) -> None:
    """The report says FAILED, even though the flag said satisfied.

    ``_final_report`` ranks the end reason ABOVE ``completion_satisfied``.
    This is the second half of the fix: even if the flag somehow stood,
    the end reason alone decides the status.
    """
    report = _final_report(
        task="do the thing",
        rounds=[],
        completion_satisfied=True,
        abort_reason=reason,
        last_plan="",
        task_state="",
        task_contract="",
        max_rounds=3,
        elapsed_seconds=1.0,
    )
    assert report["status"] == "failed"
    assert report["abort_reason"] == reason


def test_the_final_report_is_still_complete_without_an_end_reason() -> None:
    """The reordering does not change an ordinary satisfied run.

    The end reason is what outranks the completion flag; a run with no end
    reason keeps the status it had before this option existed.
    """
    report = _final_report(
        task="do the thing",
        rounds=[],
        completion_satisfied=True,
        abort_reason="",
        last_plan="",
        task_state="",
        task_contract="",
        max_rounds=3,
        elapsed_seconds=1.0,
    )
    assert report["status"] == "complete"
    assert report["completion_satisfied"] is True


def test_an_ordinary_failed_run_keeps_its_status() -> None:
    """A run that failed for an ordinary reason is still "failed"."""

    report = _final_report(
        task="do the thing",
        rounds=[],
        completion_satisfied=False,
        abort_reason="manager_blocked",
        last_plan="",
        task_state="",
        task_contract="",
        max_rounds=3,
        elapsed_seconds=1.0,
    )
    assert report["status"] == "blocked"


# ---------------------------------------------------------------------------
# The whole chain, end to end: gate -> report -> launcher marking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reason",
    [
        "result_missing: out/report.json",
        "result_invalid: out/report.json",
    ],
)
def test_a_satisfied_run_with_a_bad_result_file_is_marked_failed(
    tmp_path: Path, reason: str
) -> None:
    """The queue entry ends FAILED, not DONE.

    This walks the chain the review named:

    * the gate decides the failed end, on a context that starts from
      ``completion_satisfied True``;
    * the report is built from that context;
    * the report is written where the launcher reads it, and the launcher's
      own ``_update_launched_entries`` marks the queue entry.

    The launcher takes the ``mark_done`` branch on
    ``run_status == "completed" or completion_satisfied``, so a report that
    still carried ``completion_satisfied`` would mark the entry DONE.
    """
    # 1. The gate: the run is "completed" and its result file is bad.
    ctx = _gate_context(tmp_path, _failed_end_decision(reason))
    assert asyncio.run(_human_gate(ctx, "completed", 1, "state")) is True
    assert ctx.completion_satisfied is False

    # 2. The report: what the manager hands to the launcher.
    report = _final_report(
        task="do the thing",
        rounds=[],
        completion_satisfied=ctx.completion_satisfied,
        abort_reason=ctx.abort_reason,
        last_plan="",
        task_state="",
        task_contract="",
        max_rounds=3,
        elapsed_seconds=1.0,
        failure_reason=ctx.failure_reason,
    )
    assert report["status"] == "failed"
    assert report["completion_satisfied"] is False
    assert report["abort_reason"] == reason

    # 3. The launcher: the entry must be marked FAILED.
    root = tmp_path / "runs"
    root.mkdir(parents=True)
    store = QueueStore(root)
    supervisor = _FakeSupervisor(root)
    launcher = Launcher(supervisor, store, queue_config=default_queue_config())

    entry = store.create(
        {
            "name": "task 1",
            "task": "do something",
            "workspace": "./workspace",
            "trio": "kimi",
            "priority": 0,
            "requested_by": "ci",
        }
    )
    run_id = "run-bad-result"
    supervisor.add_run(run_id, "./workspace", status="failed")
    updated = store.update(
        type(entry)(**{**entry.__dict__, "status": "launched", "run_id": run_id})
    )
    assert updated is not None

    report_path = root / run_id / "lh_harness" / "report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report), encoding="utf-8")

    launcher._update_launched_entries({})

    marked = store.get(entry.queue_id)
    assert marked is not None
    assert marked.status == "failed", (
        f"the entry must be FAILED for {reason!r}, not {marked.status!r}"
    )


def test_the_launcher_marks_done_on_a_satisfied_report(tmp_path: Path) -> None:
    """The control: the launcher DOES mark DONE on a satisfied report.

    This is the other half of the proof.  It shows that the launcher takes
    its ``mark_done`` branch on ``completion_satisfied`` -- so the test
    above is not passing because the launcher ignores the flag, but
    because the report no longer carries it.
    """
    root = tmp_path / "runs"
    root.mkdir(parents=True)
    store = QueueStore(root)
    supervisor = _FakeSupervisor(root)
    launcher = Launcher(supervisor, store, queue_config=default_queue_config())

    entry = store.create(
        {
            "name": "task 1",
            "task": "do something",
            "workspace": "./workspace",
            "trio": "kimi",
            "priority": 0,
            "requested_by": "ci",
        }
    )
    run_id = "run-satisfied"
    supervisor.add_run(run_id, "./workspace", status="failed")
    updated = store.update(
        type(entry)(**{**entry.__dict__, "status": "launched", "run_id": run_id})
    )
    assert updated is not None

    report_path = root / run_id / "lh_harness" / "report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(
            {
                "status": "complete",
                "completion_satisfied": True,
                "abort_reason": "",
            }
        ),
        encoding="utf-8",
    )

    launcher._update_launched_entries({})

    marked = store.get(entry.queue_id)
    assert marked is not None
    assert marked.status == "done"
