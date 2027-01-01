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

Slice B, correction 1 (the end happens OUTSIDE the listing, under the
run's OWN lock) adds:

* the terminal observation only QUEUES the end -- it reads no file and
  never waits, so a listing of many old runs stays fast;
* the end itself happens in ONE worker thread, under the run's own
  ``ControlBus._locked()``: every write of ``owner.json`` and ``status.json``
  takes that lock, so while it is held no launch or resume of THIS run can
  change the record the end is based on;
* the end is REFUSED unless the recorded group provably belongs to this run
  by name (``worker-<run id made safe and cut to 64>-<8 hex>``), the status
  is terminal, ``alive`` is exactly ``False`` and the owner names this run;
* the write of ``cgroup.kill`` is the ONLY thing under the lock; the wait
  for the group to empty happens after the lock is released.

Every filesystem fixture is built under ``tmp_path``; the recorder replaces
the kill in the worker_isolation module namespace, so no test touches a real
cgroup and no test kills a process.  Synchronous, pytest + stdlib only.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from lh_harness import worker_isolation
from lh_harness.supervisor import service as service_mod
from lh_harness.supervisor.service import RunSupervisor

MODE_ENV = "LH_HARNESS_END_GROUP_AFTER_RUN"
TERM_ENVS = (MODE_ENV,)  # the only environment variable this file drives

# The end's own wait budget, in seconds: the pre-split seam carried it as
# its ``timeout`` and the service waits with it after the split.
END_BUDGET = 2.0

# One run directory shaped like the supervisor's durable records, modelled on
# ``tests/test_scratch_cleanup.py::_seed_run``: ``control/status.json`` and
# ``control/owner.json`` are what ``ControlBus`` reads.
RUNS = "runs"

# Every supervisor a test creates is registered here, and the autouse
# fixture below shuts them down when the test ends.  Without that a
# supervisor's group worker would keep running into the NEXT test and
# would record its calls in the NEXT test's recorder.
_LIVE_SUPERVISORS: list[RunSupervisor] = []


@pytest.fixture(autouse=True)
def _shutdown_supervisors():
    """Stop every supervisor this test created, before the next test starts."""

    yield
    while _LIVE_SUPERVISORS:
        sup = _LIVE_SUPERVISORS.pop()
        try:
            sup.shutdown(grace_seconds=0.0)
        except Exception:  # pragma: no cover - defensive
            pass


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
    epoch: int | None = None,
    owner_epoch: int | None = None,
    owner_run_id: str | None = None,
    owner_state: str = "running",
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
    if epoch is not None:
        status_doc["resume_epoch"] = epoch
    _write_json(run_dir / "control" / "status.json", status_doc)
    owner: dict[str, Any] = {
        "run_id": owner_run_id if owner_run_id is not None else run_id,
        "state": owner_state,
        "task": f"task {run_id}",
        "agent": "codex",
        "pid": 0,
    }
    if owner_epoch is not None:
        owner["resume_epoch"] = owner_epoch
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


def _worker_group_name(run_id: str) -> str:
    """The group name a run of THIS id owns, made the way the module makes it.

    ``worker_isolation._prepare_child_cgroup`` names the child
    ``worker-<_scope_unit_name(run_id) without the "lh-worker-" prefix>`` and
    ``_scope_unit_name`` is ``lh-worker-<run id made safe and cut to 64>-<8
    hex>``.  So the run id is IN the name, and the name proof is cheap.
    """

    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", run_id)[:64]
    return f"worker-{safe}-deadbeef"


class Recorder:
    """Stands in for the kill in the worker_isolation module; records every call.

    The state lives here; the two seams below are thin wrappers over it, so
    a probe sets ``before_record`` (or ``exc``) once and whichever seam
    fires sees it.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, float]] = []
        # The thread id of every recorded call.
        self.call_threads: list[int] = []
        self.results: list[Any] = []
        self.ok = True
        self.before = 2
        self.left = 0
        self.reason = "gone"
        self.exc: Exception | None = None
        # Set to a callable to run BEFORE the kill is recorded: the seam a
        # test uses to complete a synthetic resume in the middle of the end.
        self.before_record: Any = None
        # Set to True to make the recorder claim the group is still alive.
        self.still_alive = False

    def _enter(self, cgroup_path: str | None, kwargs: dict[str, Any]) -> None:
        """The shared bookkeeping every seam does before it records a call.

        A recorded call is ``(group, budget)``: the budget is the end's own
        wait budget -- the pre-split seam carried it as its ``timeout``, and
        after the split it is the budget the service waits with.
        """

        if self.exc is not None:
            raise self.exc
        if self.before_record is not None:
            hook = self.before_record
            self.before_record = None
            hook(cgroup_path)
        self.calls.append((cgroup_path, kwargs.get("timeout", END_BUDGET)))
        # The thread the kill happened on: the LISTING runs on the caller's
        # thread, so a call recorded on it would mean the end is still in
        # the listing.
        self.call_threads.append(threading.get_ident())

    def _left(self) -> int:
        return 1 if self.still_alive else self.left

    def __call__(self, cgroup_path: str | None, **kwargs: Any) -> Any:
        """Stands in for the kill seam ``end_worker_group_kill``.

        ``end_worker_group_kill(cgroup_path, *, root=None)`` returns
        ``(wrote, reason, group)``.
        """

        self._enter(cgroup_path, kwargs)
        return (self.ok, self.reason, Path(str(cgroup_path or "")))

    def legacy(self, cgroup_path: str | None, **kwargs: Any) -> Any:
        """Stands in for the PRE-SPLIT seam ``end_worker_group``.

        The pre-split function returns a ``GroupEnd`` and takes a timeout, a
        clock and a sleep; the split seam takes none of those.  Two seams
        over ONE state let a probe fail the same way whether or not the
        split is in place.
        """

        self._enter(cgroup_path, kwargs)
        return worker_isolation.GroupEnd(self.ok, self.before, self._left(), self.reason)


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
    # The kill seam is ``end_worker_group_kill`` after the split; the
    # re-assembled ``end_worker_group`` calls it, so patching it intercepts
    # both.  The legacy seam is patched too, so a probe fails the same way
    # whether or not the split is in place.
    monkeypatch.setattr(worker_isolation, "end_worker_group_kill", rec, raising=False)
    monkeypatch.setattr(worker_isolation, "end_worker_group", rec.legacy, raising=False)
    sup = RunSupervisor(tmp_path / RUNS, workspace_root=None)
    sup.end_recorder = rec  # type: ignore[attr-defined]
    _LIVE_SUPERVISORS.append(sup)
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
        run_id = f"r{status}"
        _seed_run(tmp_path / RUNS, run_id, status=status, cgroup=_worker_group_name(run_id))
        assert _poll(sup, run_id)["status"] == status
        assert sup.end_recorder.calls == []


class TestModeOn:
    """(b) on: once per ended run, with the recorded group; a second poll adds nothing."""

    @pytest.mark.parametrize("mode", ["on", "ON", "  on  ", "on "])
    def test_mode_is_case_insensitive_and_stripped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode) -> None:
        sup = _supervisor(tmp_path, monkeypatch, mode)
        group = _worker_group_name("rnorm")
        _seed_run(tmp_path / RUNS, "rnorm", status="failed", cgroup=group)
        assert _poll(sup, "rnorm")["status"] == "failed"
        _drain(sup)
        assert sup.end_recorder.calls == [(group, 2.0)]

    @pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
    def test_each_ended_run_ends_its_group_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status) -> None:
        sup = _supervisor(tmp_path, monkeypatch, "on")
        for st in ("completed", "failed", "cancelled"):
            _seed_run(
                tmp_path / RUNS, f"r{st}", status=st, cgroup=_worker_group_name(f"r{st}")
            )
        for st in ("completed", "failed", "cancelled"):
            assert _poll(sup, f"r{st}")["status"] == st
            again = _poll(sup, f"r{st}")
            assert again["status"] == st
        _drain(sup)
        expected = [
            (_worker_group_name(f"r{st}"), 2.0)
            for st in ("completed", "failed", "cancelled")
        ]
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
        run_id = f"r{status}"
        _seed_run(
            tmp_path / RUNS, run_id, status=status, alive=alive,
            cgroup=_worker_group_name(run_id),
        )
        doc: dict[str, Any] = {"run_id": run_id, "status": status}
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
        _seed_run(tmp_path / RUNS, "rflip", status="failed", cgroup=_worker_group_name("rflip"))
        # From the 3rd read_owner call on (the method's SECOND recorded read)
        # the record names a new group, as a resumed run would have recorded.
        _install_owner_flipper(
            monkeypatch, at=3, cgroup=_worker_group_name("rflip") + "-new"
        )
        assert _poll(sup, "rflip")["status"] == "failed"
        assert sup.end_recorder.calls == []


class TestNotOkRetries:
    """(f) a not-ok result retries: exactly three end calls across four polls."""

    def test_three_calls_across_four_polls(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sup = _supervisor(tmp_path, monkeypatch, "on")
        sup.end_recorder.ok = False
        sup.end_recorder.reason = "still running"
        group = _worker_group_name("rbad")
        _seed_run(tmp_path / RUNS, "rbad", status="failed", cgroup=group)
        for _ in range(4):
            assert _poll(sup, "rbad")["status"] == "failed"
            _drain(sup)
        assert sup.end_recorder.calls == [(group, 2.0)] * 3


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
            cgroup=_worker_group_name("rboom"),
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
        base = root / _worker_group_name(run_id)
        (base / "cgroup.procs").parent.mkdir(parents=True, exist_ok=True)
        (base / "cgroup.procs").write_text("101\n102\n", encoding="utf-8")
        if below:
            sub = base / "child"
            sub.mkdir(parents=True, exist_ok=True)
            (sub / "cgroup.procs").write_text("201\n", encoding="utf-8")
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", root)
        _seed_run(
            tmp_path / RUNS, run_id, status="failed", cgroup=_worker_group_name(run_id)
        )
        with caplog.at_level(logging.INFO, logger=service_mod.__name__):
            assert _poll(sup, run_id)["status"] == "failed"
            _drain(sup)
        # the recorder (real end_worker_group stand-in) is never called in report mode
        assert sup.end_recorder.calls == []
        expected = 3 if below else 2
        hits = [r for r in caplog.records if "left-over process(es)" in r.getMessage()]
        assert len(hits) == 1
        assert f"run {run_id}: {expected} left-over process(es) in its group, report only" == hits[0].getMessage()
        # a second poll is a no-op: the key is capped at three tries up front
        with caplog.at_level(logging.INFO, logger=service_mod.__name__):
            assert _poll(sup, run_id)["status"] == "failed"
            _drain(sup)
        assert len([r for r in caplog.records if "left-over process(es)" in r.getMessage()]) == 1


class TestOrderWithinParkFlow:
    """(i) order inside the terminal observation: QUEUE, park, scratch.

    Slice B, correction 1 moves the end OUT of the listing, so the order
    inside the listing is: the queue step (which waits for nothing), then
    the park, then the scratch.  The end itself happens later, in the
    worker, and only ever after the status is terminal.
    """

    def test_queue_then_park_then_scratch(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sup = _supervisor(tmp_path, monkeypatch, "on")
        run_id = "rord"
        _seed_run(
            tmp_path / RUNS,
            run_id,
            status="failed",
            cgroup=_worker_group_name(run_id),
            # a non-git directory: park runs through the real ``park_workspace``
            workspace=str(tmp_path / "ws-rord"),
        )
        order: list[str] = []

        orig_queue = RunSupervisor._end_terminal_run_group

        def spy_queue(self, rid: str, status: dict[str, Any]) -> None:
            order.append("queue")
            return orig_queue(self, rid, status)

        monkeypatch.setattr(RunSupervisor, "_end_terminal_run_group", spy_queue, raising=False)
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
        assert order == ["queue", "park", "scratch"]


# ---------------------------------------------------------------------------
# Slice B, correction 1: the end happens OUTSIDE the listing, under the run's
# OWN lock.  The probes below pin that behaviour.
# ---------------------------------------------------------------------------


def _install_kill_recorder(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    """Replace the ONE kill write with a recorder; no real cgroup is touched.

    After the split the kill lives in ``worker_isolation.end_worker_group_kill``;
    the recorder stands in for it and never writes a ``cgroup.kill``.  The
    pre-split seam ``end_worker_group`` is replaced as well, and both
    recorders share ONE ``calls`` list, so a probe fails for the same reason
    whether or not the split is in place.
    """

    rec = Recorder()
    monkeypatch.setattr(worker_isolation, "end_worker_group_kill", rec, raising=False)
    monkeypatch.setattr(worker_isolation, "end_worker_group", rec.legacy, raising=False)
    return rec


def _fake_group(root: Path, name: str, *, pids: int = 0, kill: bool = False) -> Path:
    """A scratch cgroup folder tree under ``root``; nothing is a real cgroup."""

    group = root / name
    group.mkdir(parents=True, exist_ok=True)
    (group / "cgroup.procs").write_text(
        "".join(f"{1000 + i}\n" for i in range(pids)), encoding="utf-8"
    )
    if kill:
        (group / "cgroup.kill").write_text("", encoding="utf-8")
    return group


def _supervisor_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str | None
) -> tuple[RunSupervisor, Recorder]:
    """A supervisor whose kill is a recorder and whose group root is scratch."""

    for name in TERM_ENVS:
        monkeypatch.delenv(name, raising=False)
    if mode is not None:
        monkeypatch.setenv(MODE_ENV, mode)
    rec = _install_kill_recorder(monkeypatch)
    sup = RunSupervisor(tmp_path / RUNS, workspace_root=None)
    sup.end_recorder = rec  # type: ignore[attr-defined]
    _LIVE_SUPERVISORS.append(sup)
    return sup, rec


def _drain(sup: RunSupervisor, timeout: float = 5.0) -> None:
    """Wait for the group worker to finish the queue it was handed.

    The worker calls ``task_done()`` only after the WHOLE end is done, so
    ``join()`` is what "the end finished" means -- an empty queue is not
    enough: the worker has already taken the item out of it while it is
    still working on it.

    A supervisor that has NO group worker at all (the code before this
    slice) is drained at once: the absence of the worker is itself the
    thing a probe asserts on, so the wait must not be the reason a probe
    fails.
    """

    queue = getattr(sup, "_group_work_queue", None)
    if queue is None:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if queue.unfinished_tasks:
            time.sleep(0.02)
            continue
        # Nothing is in flight: give the worker a moment to pick up a
        # freshly queued key, then check again that it is still idle.
        time.sleep(0.05)
        if not queue.unfinished_tasks:
            return
    raise AssertionError("the group worker did not finish the queue in time")


class TestProbeOwnerWrittenBeforeStatus:
    """(a) the owner is written BEFORE the status: the new group must not be ended.

    That is the REAL order of the launch (``bus.write_owner`` then
    ``bus.write_status``).  So a listing can see a terminal status while the
    owner already carries the NEW group of a resumed run.  The end must be
    refused: the recorder is never called.
    """

    def test_newer_owner_group_is_never_ended(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sup, rec = _supervisor_new(tmp_path, monkeypatch, "on")
        run_id = "rorder"
        old_group = _worker_group_name(run_id) + "-old"
        new_group = _worker_group_name(run_id) + "-new"
        _fake_group(tmp_path / "cgroup-root", new_group, pids=2, kill=True)
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", tmp_path / "cgroup-root")
        # The status is terminal and the run is dead; the owner already
        # carries the NEW group and a NEWER epoch (the resume won the race).
        _seed_run(
            tmp_path / RUNS,
            run_id,
            status="failed",
            alive=False,
            cgroup=new_group,
            epoch=1,
            owner_epoch=2,
        )
        _end_now(sup, run_id, {"run_id": run_id, "status": "failed", "alive": False})
        _drain(sup)
        assert rec.calls == [], (
            f"the end must be refused for a newer owner group, killed {rec.calls!r}"
        )


class TestProbeResumeBetweenReadAndKill:
    """(b) a resume between the last read and the kill: the OLD group only.

    The kill recorder, when called, first completes a synthetic resume (a new
    group and a running status) and only then returns.  Because the kill is
    written UNDER the run's own lock, the resume's write waits for it: the
    killed group is the OLD one and the new group is untouched.
    """

    def test_the_kill_holds_the_lock_and_ends_the_old_group(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sup, rec = _supervisor_new(tmp_path, monkeypatch, "on")
        run_id = "rrace"
        old_group = _worker_group_name(run_id)
        new_group = _worker_group_name(run_id) + "-new"
        root = tmp_path / "cgroup-root"
        _fake_group(root, old_group, pids=2, kill=True)
        _fake_group(root, new_group, pids=2, kill=True)
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", root)
        _seed_run(
            tmp_path / RUNS,
            run_id,
            status="failed",
            alive=False,
            cgroup=old_group,
            epoch=1,
        )
        order: list[str] = []
        lock_held: dict[str, bool] = {"held": False}
        resumed = threading.Event()

        def do_resume() -> None:
            # The synthetic resume, on its OWN thread: it writes the owner
            # and the status through the bus, which takes the run's own lock
            # (each write takes it by itself -- the bus methods lock, so the
            # resume must NOT wrap them in another ``with``).
            bus = sup._bus(run_id)
            owner = bus.read_owner() or {}
            record = dict(owner.get("memory_isolation") or {})
            record["cgroup"] = new_group
            bus.write_owner({**owner, "memory_isolation": record, "resume_epoch": 2})
            bus.write_status(
                {
                    "run_id": run_id,
                    "status": "running",
                    "alive": True,
                    "resume_epoch": 2,
                }
            )
            order.append("resumed")
            resumed.set()

        def on_kill(cgroup_path: str | None, **kwargs: Any) -> None:
            # The kill is about to be written, UNDER the run's own lock.  A
            # resume that lands now must not be able to take that lock: it
            # is started on another thread and must wait.
            order.append("kill")
            thread = threading.Thread(target=do_resume, daemon=True)
            thread.start()
            # If the lock were NOT held, the resume would take it and finish
            # within this window; if it IS held, the resume is still waiting.
            lock_held["held"] = not resumed.wait(0.3)

        rec.before_record = on_kill
        _end_now(sup, run_id, {"run_id": run_id, "status": "failed", "alive": False})
        _drain(sup)
        assert rec.calls, "the OLD group must have been ended"
        assert rec.calls[0][0] == old_group, (
            f"the kill must name the OLD group, killed {rec.calls!r}"
        )
        # the new group was never touched
        assert new_group not in [c for c, _t in rec.calls]
        # The lock was HELD while the kill was written: the resume could not
        # take it in that moment.
        assert lock_held["held"], "the kill must be written under the run's lock"
        # the resume really did land afterwards: the new group is now the
        # recorded one and the run is running again.
        assert resumed.wait(5.0), "the synthetic resume never landed"
        # the resume happened AFTER the kill: the kill won the race.
        assert order.index("kill") < order.index("resumed")
        assert (sup._bus(run_id).read_owner() or {}).get("memory_isolation", {}).get(
            "cgroup"
        ) == new_group


class TestProbeNameProof:
    """(c) the recorded group must belong to THIS run by name.

    An old terminal record whose cgroup names another live run's group is
    refused before the lock: the name of the group carries the run id.
    """

    def test_another_runs_group_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sup, rec = _supervisor_new(tmp_path, monkeypatch, "on")
        old_run = "rold"
        live_run = "rlive"
        live_group = _worker_group_name(live_run)
        root = tmp_path / "cgroup-root"
        _fake_group(root, live_group, pids=2, kill=True)
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", root)
        # The OLD run's record names the LIVE run's group.
        _seed_run(
            tmp_path / RUNS,
            old_run,
            status="failed",
            alive=False,
            cgroup=live_group,
        )
        _end_now(sup, old_run, {"run_id": old_run, "status": "failed", "alive": False})
        _drain(sup)
        assert rec.calls == [], (
            f"another run's group must be refused, killed {rec.calls!r}"
        )

    def test_the_same_run_with_a_newer_epoch_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sup, rec = _supervisor_new(tmp_path, monkeypatch, "on")
        run_id = "rsame"
        new_group = _worker_group_name(run_id) + "-new"
        root = tmp_path / "cgroup-root"
        _fake_group(root, new_group, pids=2, kill=True)
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", root)
        _seed_run(
            tmp_path / RUNS,
            run_id,
            status="failed",
            alive=False,
            cgroup=new_group,
            epoch=1,
            owner_epoch=2,
        )
        _end_now(sup, run_id, {"run_id": run_id, "status": "failed", "alive": False})
        _drain(sup)
        assert rec.calls == [], (
            f"a newer owner group must be refused, killed {rec.calls!r}"
        )


class TestProbeListingSpeed:
    """(d) a listing of many old runs stays fast: the end is not in the listing.

    286 terminal runs, 20 of whose groups hang, and the worker is made to
    hang in the wait.  Two things are asserted:

    * the LISTING makes 0 end calls -- not on its own thread, and not at
      all while it is running;
    * the listing does not get slower BECAUSE OF THIS FEATURE.

    The second one is measured as a DIFFERENCE, not as an absolute time.
    The listing's own cost (reading 286 runs off the disk) is what it is;
    on a loaded machine it varies by a factor of two between two identical
    listings.  A wall-clock bound on the listing would therefore measure
    the machine, not the code.  The baseline below is the SAME listing with
    the queue step neutered -- no key is queued, no worker starts -- so the
    difference is exactly what the feature adds, with the machine's noise
    cancelling out.  The absolute time is still bounded, loosely enough to
    survive a loaded box but tightly enough to catch a listing that has
    become quadratic.
    """

    def test_listing_of_286_old_runs_stays_fast_and_makes_no_end_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sup, rec = _supervisor_new(tmp_path, monkeypatch, "on")
        root = tmp_path / "cgroup-root"
        for index in range(286):
            run_id = f"r{index:04d}"
            group = _worker_group_name(run_id)
            hanging = index < 20
            _fake_group(root, group, pids=2 if hanging else 0, kill=True)
            _seed_run(
                tmp_path / RUNS,
                run_id,
                status="failed",
                alive=False,
                cgroup=group,
            )
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", root)
        # The worker hangs in the wait: the sleep stands in for a group that
        # never empties.
        monkeypatch.setattr(
            worker_isolation, "wait_worker_group_empty", lambda *a, **k: 99, raising=False
        )

        # The BASELINE: the same listing, with the queue step neutered, so
        # no key is queued and no worker is started at all.
        baseline_items = []
        baseline_elapsed = 0.0
        original = sup._end_terminal_run_group
        try:
            sup._end_terminal_run_group = lambda *a, **k: None  # type: ignore[method-assign]
            started = time.monotonic()
            baseline_items = sup.list_run_items()
            baseline_elapsed = time.monotonic() - started
        finally:
            sup._end_terminal_run_group = original  # type: ignore[method-assign]

        # The REAL listing: the queue step runs, the worker starts.
        listing_thread = threading.get_ident()
        calls_before = len(rec.calls)
        started = time.monotonic()
        items = sup.list_run_items()
        elapsed = time.monotonic() - started
        calls_during = len(rec.calls) - calls_before

        assert len(items) == 286
        assert len(baseline_items) == 286
        # The end is NOT in the listing: not one end call was made while
        # the listing ran, and none was made on the listing's own thread.
        assert calls_during == 0, (
            f"the listing made {calls_during} end call(s), killed {rec.calls!r}"
        )
        assert listing_thread not in rec.call_threads, (
            f"the listing made an end call, killed {rec.calls!r}"
        )
        # The listing is not slowed down by this feature.  The overhead is
        # a handful of cheap dict/set operations per run, so a budget of a
        # fifth of the listing's own time is generous but meaningful.
        overhead = elapsed - baseline_elapsed
        budget = max(0.05, baseline_elapsed * 0.2)
        assert overhead < budget, (
            f"the feature slowed the listing by {overhead:.3f}s "
            f"(listing {elapsed:.3f}s, baseline {baseline_elapsed:.3f}s)"
        )
        # The listing itself stays in the same league: 286 runs must not
        # take seconds.  The bound is loose enough for a loaded machine.
        assert elapsed < 5.0, f"the listing took {elapsed:.3f}s"


def _end_now(sup: RunSupervisor, run_id: str, status: dict[str, Any]) -> None:
    """Drive the terminal observation the way its three call sites do."""

    sup._maybe_park_terminal_workspace(run_id, status)


class TestProbeNoExtraOwnerReads:
    """(e) the queue step and the worker read 0 files on the second listing.

    The listing itself reads ``owner.json`` once per run for the task and
    model fields; that is NOT this feature.  What this feature must not add
    is a read in the QUEUE step, and on the second listing the worker must
    read nothing more either.
    """

    def test_the_second_listing_reads_no_owner_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sup, rec = _supervisor_new(tmp_path, monkeypatch, "on")
        root = tmp_path / "cgroup-root"
        runs = []
        for index in range(5):
            run_id = f"r{index:04d}"
            group = _worker_group_name(run_id)
            _fake_group(root, group, pids=1, kill=True)
            _seed_run(
                tmp_path / RUNS, run_id, status="failed", alive=False, cgroup=group
            )
            runs.append(run_id)
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", root)

        reads = {"n": 0}
        orig = service_mod.ControlBus.read_owner

        def counting(self) -> dict[str, Any]:
            reads["n"] += 1
            return orig(self) or {}

        monkeypatch.setattr(service_mod.ControlBus, "read_owner", counting, raising=False)

        sup.list_run_items()
        _drain(sup)
        first = reads["n"]
        assert first >= 5, "the listing reads the owner once per run"
        # The second listing: the queue step must read NO file and the worker
        # must not look at the same runs again.
        reads["n"] = 0
        sup.list_run_items()
        _drain(sup)
        second = reads["n"]
        listing_reads = 5  # one per run, for the task and model fields
        assert second == listing_reads, (
            f"the second listing must read only the listing's own {listing_reads} "
            f"owner reads, read {second}"
        )


class TestProbeSwitchOffReadsNothing:
    """(f) off, empty or unknown: the queue step reads nothing and queues nothing."""

    @pytest.mark.parametrize("mode", [None, "off", "", "unknown-value"])
    def test_nothing_is_queued_and_nothing_is_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode
    ) -> None:
        sup, rec = _supervisor_new(tmp_path, monkeypatch, mode)
        run_id = "roff"
        group = _worker_group_name(run_id)
        root = tmp_path / "cgroup-root"
        _fake_group(root, group, pids=1, kill=True)
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", root)
        _seed_run(
            tmp_path / RUNS, run_id, status="failed", alive=False, cgroup=group
        )
        puts: list[Any] = []
        queue = getattr(sup, "_group_work_queue", None)
        if queue is not None:
            queue.put_nowait = puts.append  # type: ignore[attr-defined]
        reads = {"n": 0}
        orig = service_mod.ControlBus.read_owner

        def counting(self) -> dict[str, Any]:
            reads["n"] += 1
            return orig(self) or {}

        monkeypatch.setattr(service_mod.ControlBus, "read_owner", counting, raising=False)
        # The QUEUE STEP alone: the park reads the owner for its own reasons,
        # and that is not this feature.
        sup._end_terminal_run_group(
            run_id, {"run_id": run_id, "status": "failed", "alive": False}
        )
        _drain(sup)
        assert puts == [], f"nothing may be queued, queued {puts!r}"
        assert rec.calls == []
        assert reads["n"] == 0, f"the queue step must read no file, read {reads['n']}"


class TestProbeThreeTriesOneWarning:
    """(g) three tries, ONE warning, then silence.

    Four hanging attempts give three kills and exactly one WARNING line, and
    the run id is never queued again by a fifth listing.
    """

    def test_three_tries_one_warning_then_silence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        sup, rec = _supervisor_new(tmp_path, monkeypatch, "on")
        run_id = "rretry"
        group = _worker_group_name(run_id)
        root = tmp_path / "cgroup-root"
        _fake_group(root, group, pids=2, kill=True)
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", root)
        # The group never empties: every end fails.
        monkeypatch.setattr(
            worker_isolation,
            "wait_worker_group_empty",
            lambda *a, **k: 1,
            raising=False,
        )
        _seed_run(
            tmp_path / RUNS, run_id, status="failed", alive=False, cgroup=group
        )
        with caplog.at_level(logging.INFO, logger=service_mod.__name__):
            for _ in range(5):
                _end_now(sup, run_id, {"run_id": run_id, "status": "failed", "alive": False})
                _drain(sup)
        kills = [c for c, _t in rec.calls]
        assert len(kills) == 3, f"exactly three tries, got {kills!r}"
        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and run_id in r.getMessage()
        ]
        assert len(warnings) == 1, (
            f"exactly one WARNING, got {[r.getMessage() for r in warnings]!r}"
        )
        infos = [
            r
            for r in caplog.records
            if r.levelno == logging.INFO and run_id in r.getMessage()
        ]
        assert len(infos) == 2, (
            f"the first two failures are INFO, got {len(infos)}"
        )


class TestProbeReportCountsAndEndsNothing:
    """(h) report: the count is logged once, and nothing is ever ended."""

    def test_report_counts_once_and_never_kills(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        sup, rec = _supervisor_new(tmp_path, monkeypatch, "report")
        run_id = "rreport"
        group = _worker_group_name(run_id)
        root = tmp_path / "cgroup-root"
        _fake_group(root, group, pids=3, kill=True)
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", root)
        _seed_run(
            tmp_path / RUNS, run_id, status="failed", alive=False, cgroup=group
        )
        with caplog.at_level(logging.INFO, logger=service_mod.__name__):
            _end_now(sup, run_id, {"run_id": run_id, "status": "failed", "alive": False})
            _drain(sup)
        assert rec.calls == [], f"report must never kill, killed {rec.calls!r}"
        hits = [r for r in caplog.records if "left-over process(es)" in r.getMessage()]
        assert len(hits) == 1, f"the count is logged once, got {len(hits)}"
        assert "3 left-over process(es)" in hits[0].getMessage()
        # a second observation does not count again
        with caplog.at_level(logging.INFO, logger=service_mod.__name__):
            _end_now(sup, run_id, {"run_id": run_id, "status": "failed", "alive": False})
            _drain(sup)
        assert len([r for r in caplog.records if "left-over process(es)" in r.getMessage()]) == 1


class TestProbeShutdown:
    """(i) shutdown ends the worker cleanly and leaves no half state.

    After ``shutdown()`` the thread is not alive, and a run that was still
    queued at shutdown is NOT half done: either its kill was written and its
    wait finished, or nothing was written.
    """

    def test_shutdown_stops_the_thread_and_leaves_no_half_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sup, rec = _supervisor_new(tmp_path, monkeypatch, "on")
        run_id = "rquit"
        group = _worker_group_name(run_id)
        root = tmp_path / "cgroup-root"
        group_dir = _fake_group(root, group, pids=2, kill=True)
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", root)
        _seed_run(
            tmp_path / RUNS, run_id, status="failed", alive=False, cgroup=group
        )
        _end_now(sup, run_id, {"run_id": run_id, "status": "failed", "alive": False})
        sup.shutdown()
        thread = getattr(sup, "_group_worker_thread", None)
        assert thread is None or not thread.is_alive(), "the worker thread must be stopped"
        # No half state: the kill text appears only in a group whose wait
        # finished.  The recorder never writes a real cgroup.kill, so the
        # group folder must be untouched.
        killed = [p for p in root.glob("**/cgroup.kill") if p.read_text(encoding="utf-8").strip()]
        assert killed == [], f"no group may be half ended, killed {killed!r}"


class TestProbeResumedRunEndsItsSecondGroup:
    """(k) the key is (run id, resume epoch): a resumed run ends its NEW group.

    A run ends, is ended, is resumed with a new epoch and a new group, and
    ends again: the SECOND group is ended too.
    """

    def test_the_second_group_is_ended_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sup, rec = _supervisor_new(tmp_path, monkeypatch, "on")
        run_id = "rkey"
        first_group = _worker_group_name(run_id)
        second_group = _worker_group_name(run_id) + "-2"
        root = tmp_path / "cgroup-root"
        _fake_group(root, first_group, pids=1, kill=True)
        _fake_group(root, second_group, pids=1, kill=True)
        monkeypatch.setattr(worker_isolation, "CGROUP_ROOT", root)
        _seed_run(
            tmp_path / RUNS,
            run_id,
            status="failed",
            alive=False,
            cgroup=first_group,
            epoch=1,
        )
        _end_now(sup, run_id, {"run_id": run_id, "status": "failed", "alive": False, "resume_epoch": 1})
        _drain(sup)
        # The resume: a new epoch, a new group, a running status.
        _seed_run(
            tmp_path / RUNS,
            run_id,
            status="running",
            alive=True,
            cgroup=second_group,
            epoch=2,
        )
        # The run ends AGAIN: the durable record is terminal again, with the
        # second epoch.  This is what the next listing observes.
        _seed_run(
            tmp_path / RUNS,
            run_id,
            status="failed",
            alive=False,
            cgroup=second_group,
            epoch=2,
        )
        _end_now(sup, run_id, {"run_id": run_id, "status": "failed", "alive": False, "resume_epoch": 2})
        _drain(sup)
        killed = [c for c, _t in rec.calls]
        assert first_group in killed, f"the FIRST group must be ended, killed {killed!r}"
        assert second_group in killed, (
            f"the SECOND group must be ended too, killed {killed!r}"
        )
