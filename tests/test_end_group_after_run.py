"""Ending the left-over processes of an ended run's own cgroup (easybutt0n-515, slice B).

Pins the documented behaviour of
``lh_harness.supervisor.service.RunSupervisor._end_terminal_run_group``:

* the mode comes from ``LH_HARNESS_END_GROUP_AFTER_RUN``; ``off`` (the
  default) and ANY unknown value do nothing, ``report`` counts and logs,
  ``on`` ends the group;
* the group is only ever read from the run's own durable owner record
  (``memory_isolation``, mechanism ``cgroup-subtree``) and is read a second
  time right before the end: a resumed run that recorded a NEW group must
  not lose the old one to a stale observation;
* a run whose status is not dead (``alive`` true or absent) is never
  touched; a group may be ended at most three times per run+group;
* the cleanup sits between the terminal gate and the park (and before the
  scratch cleanup), never raises into the poller, and never changes the
  run's status.

Every filesystem fixture is built under ``tmp_path``; the recorder replaces
``worker_isolation.end_worker_group`` in the service module namespace, so no
test touches a real cgroup and no test kills a process.  Synchronous,
pytest + stdlib only.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from lh_harness import worker_isolation
from lh_harness.supervisor import service as service_mod
from lh_harness.supervisor.service import RunSupervisor

MODE_ENV = "LH_HARNESS_END_GROUP_AFTER_RUN"
TERM_ENVS = (MODE_ENV,)  # the only environment variable this file drives

# One run directory shaped like the supervisor's durable records, modelled on
# ``tests/test_scratch_cleanup.py::_seed_run``: ``control/status.json`` and
# ``control/owner.json`` are what ``ControlBus`` reads.
RUNS = "runs"


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _seed_run(
    runs_root: Path,
    run_id: str,
    *,
    status: str,
    alive: bool | None = None,
    cgroup: str | None = None,
    mechanism: str | None = worker_isolation.MECHANISM_CGROUP,
    memory_isolation: dict[str, Any] | None | object = "ABSENT",
    workspace: str | None = None,
) -> Path:
    """One terminal run with (or without) a recorded cgroup group.

    ``alive`` defaults to ``False`` for the three terminal lifecycles the
    slice cares about; pass ``None`` to leave the key out of the record.
    ``memory_isolation`` defaults to ABSENT (no such key in the owner
    record); pass ``None`` explicitly to omit it, a dict to record one.
    Returns the run dir.
    """

    run_dir = runs_root / run_id
    if alive is None and status in {"completed", "failed", "cancelled"}:
        alive = False
    status_doc: dict[str, Any] = {
        "run_id": run_id,
        "status": status,
        "managed": True,
    }
    if alive is not None:
        status_doc["alive"] = alive
    _write_json(run_dir / "control" / "status.json", status_doc)
    owner: dict[str, Any] = {
        "run_id": run_id,
        "state": "running",
        "task": f"task {run_id}",
        "agent": "codex",
        "pid": 0,
    }
    if workspace is not None:
        owner["workspace"] = workspace
    if memory_isolation is not None and memory_isolation is not False:
        if isinstance(memory_isolation, dict):
            owner["memory_isolation"] = memory_isolation
        else:
            rec: dict[str, Any] = {}
            if mechanism is not None:
                rec["mechanism"] = mechanism
            if cgroup is not None:
                rec["cgroup"] = cgroup
            owner["memory_isolation"] = rec
    _write_json(run_dir / "control" / "owner.json", owner)
    return run_dir


class Recorder:
    """Stands in for ``worker_isolation.end_worker_group``; records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, float]] = []
        self.results: list[Any] = []
        self.ok = True
        self.before = 2
        self.left = 0
        self.reason = "gone"
        self.exc: Exception | None = None

    def __call__(self, cgroup_path: str | None, *, timeout: float = 5.0) -> Any:
        if self.exc is not None:
            raise self.exc
        self.calls.append((cgroup_path, timeout))
        return worker_isolation.GroupEnd(self.ok, self.before, self.left, self.reason)


def _supervisor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str | None) -> RunSupervisor:
    """A real ``RunSupervisor`` on fake run dirs, with the env and the recorder set.

    ``mode=None`` leaves ``LH_HARNESS_END_GROUP_AFTER_RUN`` unset.
    Returns the supervisor; the recorder lives on it as ``.end_recorder``.
    """

    for name in TERM_ENVS:
        monkeypatch.delenv(name, raising=False)
    if mode is not None:
        monkeypatch.setenv(name := MODE_ENV, mode)
    rec = Recorder()
    monkeypatch.setattr(worker_isolation, "end_worker_group", rec)
    sup = RunSupervisor(tmp_path / RUNS, workspace_root=None)
    sup.end_recorder = rec  # type: ignore[attr-defined]
    return sup


def _poll(sup: RunSupervisor, run_id: str) -> dict[str, Any]:
    """One real poll: ``status()`` -> ``_refresh`` -> the terminal gate."""

    return sup.status(run_id)


class TestDefaultAndUnknownOff:
    """(a) default and an unknown value: nothing is ever ended, in any terminal state."""

    @pytest.mark.parametrize("mode", [None, "off", "yes", "true", "1", "enabled", "report-only", ""])
    @pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
    def test_recorder_is_never_called(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode, status) -> None:
        sup = _supervisor(tmp_path, monkeypatch, mode)
        _seed_run(tmp_path / RUNS, f"r{status}", status=status, cgroup=f"worker-{status}")
        assert _poll(sup, f"r{status}")["status"] == status
        assert sup.end_recorder.calls == []


class TestModeOn:
    """(b) on: once per ended run, with the recorded group; a second poll adds nothing."""

    @pytest.mark.parametrize("mode", ["on", "ON", "  on  ", "on "])
    def test_mode_is_case_insensitive_and_stripped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode) -> None:
        sup = _supervisor(tmp_path, monkeypatch, mode)
        _seed_run(tmp_path / RUNS, "rnorm", status="failed", cgroup="worker-rnorm")
        assert _poll(sup, "rnorm")["status"] == "failed"
        assert sup.end_recorder.calls == [("worker-rnorm", 2.0)]

    @pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
    def test_each_ended_run_ends_its_group_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status) -> None:
        sup = _supervisor(tmp_path, monkeypatch, "on")
        for st in ("completed", "failed", "cancelled"):
            _seed_run(tmp_path / RUNS, f"r{st}", status=st, cgroup=f"worker-{st}")
        for st in ("completed", "failed", "cancelled"):
            assert _poll(sup, f"r{st}")["status"] == st
            again = _poll(sup, f"r{st}")
            assert again["status"] == st
        expected = [("worker-completed", 2.0), ("worker-failed", 2.0), ("worker-cancelled", 2.0)]
        assert sup.end_recorder.calls == expected


def _install_owner_flipper(
    monkeypatch: pytest.MonkeyPatch, *, at: int, cgroup: str
) -> None:
    """Make every ``read_owner`` from the ``at``-th (1-based) on report a new group.

    One poll of a terminal run performs four ``read_owner`` calls:
    the ``_refresh`` liveness probe, then the two reads of
    ``_end_terminal_run_group`` (the FIRST recorded read and the SECOND, right
    before the end), then ``_park_workspace``.  Flipping at the second recorded
    read (call 3) is exactly a resumed run recording a new group between the
    method's own two reads; the end must then not happen.  ``monkeypatch``
    restores the original after each test.
    """

    counter = {"n": 0}
    orig = service_mod.ControlBus.read_owner

    def flipped(self) -> dict[str, Any]:
        counter["n"] += 1
        doc = orig(self) or {}
        if counter["n"] >= at:
            record = dict(doc.get("memory_isolation") or {})
            record["cgroup"] = cgroup
            doc["memory_isolation"] = record
        return doc

    monkeypatch.setattr(service_mod.ControlBus, "read_owner", flipped, raising=False)


class TestAliveGate:
    """(c) alive True or alive missing: the group is never ended, in any terminal state.

    ``_refresh`` normalises ``alive`` to False before a terminal run reaches the
    ``status()`` read-back, so the GATE is what decides for the poller's own
    snapshot: these cases drive ``_maybe_park_terminal_workspace`` exactly the
    way its three call sites do, with the snapshots it can hold there.
    """

    @pytest.mark.parametrize("alive", [True, None])
    @pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
    def test_not_called_when_alive_is_true_or_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alive, status
    ) -> None:
        sup = _supervisor(tmp_path, monkeypatch, "on")
        _seed_run(tmp_path / RUNS, f"r{status}", status=status, alive=alive, cgroup=f"worker-{status}")
        doc: dict[str, Any] = {"run_id": f"r{status}", "status": status}
        if alive is not None:
            doc["alive"] = alive
        sup._maybe_park_terminal_workspace(f"r{status}", doc)
        assert sup.end_recorder.calls == []


class TestScopeGate:
    """(d) mechanism scope, empty cgroup, no owner record: the recorder is never called."""

    @pytest.mark.parametrize(
        ("label", "kwargs"),
        [
            ("mechanism-not-cgroup", {"mechanism": "cgroup-subtree-legacy"}),
            ("cgroup-empty-string", {"cgroup": ""}),
            ("no-owner-record", {"memory_isolation": None}),
        ],
    )
    def test_recorder_not_called(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label, kwargs
    ) -> None:
        sup = _supervisor(tmp_path, monkeypatch, "on")
        run_id = f"r{label.replace('-', '')}"
        _seed_run(tmp_path / RUNS, run_id, status="failed", **kwargs)
        assert _poll(sup, run_id)["status"] == "failed"
        assert sup.end_recorder.calls == []


class TestRecordChurn:
    """(e) the recorded cgroup changes between the two reads: the end is skipped."""

    def test_changed_between_the_two_reads(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sup = _supervisor(tmp_path, monkeypatch, "on")
        _seed_run(tmp_path / RUNS, "rflip", status="failed", cgroup="worker-old")
        # From the 3rd read_owner call on (the method's SECOND recorded read)
        # the record names a new group, as a resumed run would have recorded.
        _install_owner_flipper(monkeypatch, at=3, cgroup="worker-new")
        assert _poll(sup, "rflip")["status"] == "failed"
        assert sup.end_recorder.calls == []


class TestNotOkRetries:
    """(f) a not-ok result retries: exactly three end calls across four polls."""

    def test_three_calls_across_four_polls(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sup = _supervisor(tmp_path, monkeypatch, "on")
        sup.end_recorder.ok = False
        sup.end_recorder.reason = "still running"
        _seed_run(tmp_path / RUNS, "rbad", status="failed", cgroup="worker-bad")
        for _ in range(4):
            assert _poll(sup, "rbad")["status"] == "failed"
        assert sup.end_recorder.calls == [("worker-bad", 2.0)] * 3


class TestExceptionContained:
    """(g) an exception inside the group-end path never reaches the poller.

    Parking still runs and the run's status is unchanged."""

    def test_exception_inside_group_end(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sup = _supervisor(tmp_path, monkeypatch, "on")
        sup.end_recorder.exc = RuntimeError("synthetic end failure")
        _seed_run(
            tmp_path / RUNS,
            "rboom",
            status="failed",
            cgroup="worker-boom",
            # a non-git directory: the park still runs through to the real
            # ``park_workspace`` (which reports nothing to park there)
            workspace=str(tmp_path / "ws-rboom"),
        )
        parked = {"called": 0}
        orig_park = service_mod.park_workspace

        def spy_park(*args: Any, **kwargs: Any) -> dict[str, Any]:
            parked["called"] += 1
            return orig_park(*args, **kwargs)

        monkeypatch.setattr(service_mod, "park_workspace", spy_park)
        status = _poll(sup, "rboom")
        assert status["status"] == "failed"
        assert sup.end_recorder.calls == []  # the recorder never completed a call
        assert parked["called"] == 1  # parking still ran after the exception


class TestReportMode:
    """(h) report: the left-over count is logged and the group is NOT ended."""

    @pytest.mark.parametrize("below", [False, True])
    def test_report_counts_and_logs_but_never_ends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, below
    ) -> None:
        sup = _supervisor(tmp_path, monkeypatch, "report")
        run_id = "rrpt" if not below else "rrptd"
        # Fake cgroup tree under tmp_path: two "processes" in the group itself
        # and, when ``below``, one more in a sub-group folder below it.
        root = tmp_path / "cgroup-root"
        base = root / "worker-r"
        (base / "cgroup.procs").parent.mkdir(parents=True, exist_ok=True)
        (base / "cgroup.procs").write_text("101\n102\n", encoding="utf-8")
        if below:
            sub = base / "child"
            sub.mkdir(parents=True, exist_ok=True)
            (sub / "cgroup.procs").write_text("201\n", encoding="utf-8")
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", root)
        _seed_run(tmp_path / RUNS, run_id, status="failed", cgroup="worker-r")
        with caplog.at_level(logging.INFO, logger=service_mod.__name__):
            assert _poll(sup, run_id)["status"] == "failed"
        # the recorder (real end_worker_group stand-in) is never called in report mode
        assert sup.end_recorder.calls == []
        expected = 3 if below else 2
        hits = [r for r in caplog.records if "left-over process(es)" in r.getMessage()]
        assert len(hits) == 1
        assert f"run {run_id}: {expected} left-over process(es) in its group, report only" == hits[0].getMessage()
        # a second poll is a no-op: the key is capped at three tries up front
        with caplog.at_level(logging.INFO, logger=service_mod.__name__):
            assert _poll(sup, run_id)["status"] == "failed"
        assert len([r for r in caplog.records if "left-over process(es)" in r.getMessage()]) == 1


class TestOrderWithinParkFlow:
    """(i) order inside the terminal observation: end the group, park, scratch."""

    def test_end_then_park_then_scratch(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sup = _supervisor(tmp_path, monkeypatch, "on")
        run_id = "rord"
        _seed_run(
            tmp_path / RUNS,
            run_id,
            status="failed",
            cgroup="worker-ord",
            # a non-git directory: park runs through the real ``park_workspace``
            workspace=str(tmp_path / "ws-rord"),
        )
        order: list[str] = []

        def spy_end(cgroup_path: str | None, *, timeout: float = 5.0) -> Any:
            order.append("end")
            return sup.end_recorder(cgroup_path, timeout=timeout)

        monkeypatch.setattr(worker_isolation, "end_worker_group", spy_end)
        orig_park = service_mod.park_workspace

        def spy_park(*args: Any, **kwargs: Any) -> dict[str, Any]:
            order.append("park")
            return orig_park(*args, **kwargs)

        monkeypatch.setattr(service_mod, "park_workspace", spy_park)
        orig_scratch = RunSupervisor._cleanup_terminal_run_scratch

        def spy_scratch(self, *args: Any, **kwargs: Any) -> None:
            order.append("scratch")
            return orig_scratch(self, *args, **kwargs)

        monkeypatch.setattr(RunSupervisor, "_cleanup_terminal_run_scratch", spy_scratch, raising=False)
        assert _poll(sup, run_id)["status"] == "failed"
        assert order == ["end", "park", "scratch"]
