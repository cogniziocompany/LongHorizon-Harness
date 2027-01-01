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
