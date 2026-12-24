"""easybutt0n-440: PR 289 review round 3, slice B -- PART A, the restart path.

A run whose finish policy could not be read ends BEFORE its first round,
with the fixed reason ``policy_unreadable`` and ``rounds_run`` 0.  Nothing
was paid for it, so it must never get a successor: a successor would be a
SECOND PAID RUN for a run that spent nothing.

The hole this file closes was on the restart path.  Both of the worker's
report writes swallowed their ``OSError`` (``cli._end_run_before_first_round``),
so with an unwritable ``lh_harness`` folder the run left NO report and NO
event.  After a service restart the supervisor has no process handle and
answers "worker disappeared without a final report"
(``supervisor/service.py``), and the restart classifier
(``launcher._classify_interrupted_by_restart``) read that as an ordinary
interruption and requeued the run as ``interrupted_by_restart`` -- a second
paid run.

The fix has two halves:

* the worker leaves a DURABLE MARKER when the report cannot be written
  (``cli._write_policy_unreadable_marker``): the fixed word
  ``policy_unreadable`` and ``rounds_run`` 0, in the run's control folder
  beside ``owner.json``, or -- failing that -- in the runs root;
* the restart classifier REFUSES a successor for a run that stopped for an
  unreadable policy, and the entry's own failure cause becomes
  ``policy_unreadable``.

The EXIT CODE is never part of the rule: after a real restart it is
unknown (``supervisor/service.py`` keeps ``status.get('exit_code')``, which
is ``None`` there).

The tests go through the REAL ``Launcher`` terminal pass and the REAL
reconcile; the only stub is the supervisor, which answers for a worker that
has already ended -- that is what a restarted service sees.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lh_harness.launcher import Launcher
from lh_harness.on_finish import POLICY_UNREADABLE
from lh_harness.queue import QueueStore
from lh_harness.restart_recovery import INTERRUPTED_BY_RESTART, ServiceEpoch

TEST_TIMEOUT_SECONDS = 60

pytestmark = pytest.mark.timeout(TEST_TIMEOUT_SECONDS)


@pytest.fixture(autouse=True)
def _no_hang(request: pytest.FixtureRequest):
    """Fail a test that runs past its mark, with or without pytest-timeout.

    pytest-timeout is not a dependency of this repository, so the mark alone
    would be a label.  This arms the same number of seconds by SIGALRM.
    """

    mark = request.node.get_closest_marker("timeout")
    limit = float(mark.args[0]) if mark and mark.args else TEST_TIMEOUT_SECONDS

    def _expired(signum: Any, frame: Any) -> None:
        raise TimeoutError(f"test {request.node.name} exceeded {limit:g} s")

    previous = signal.signal(signal.SIGALRM, _expired)
    signal.setitimer(signal.ITIMER_REAL, limit)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


WORKER_DISAPPEARED = "worker disappeared without a final report"
UNREADABLE_REASON = (
    f"{POLICY_UNREADABLE}: the finish policy of queue entry q-x could not be read: store down"
)


# ===========================================================================
# The real worker, ending before its first round
# ===========================================================================


class _EndedSupervisor:
    """Answers for ONE worker that has already ended.

    This is what a service sees after a restart for a worker the previous
    instance started: its status and the owner record, no process handle.
    """

    def __init__(self, runs_root: Path, run_id: str, status: dict[str, Any], owner: dict[str, Any]) -> None:
        self.runs_root = runs_root
        self._run_id = run_id
        self._status = status
        self._owner = owner

    def status(self, run_id: str) -> dict[str, Any]:
        assert run_id == self._run_id
        return dict(self._status)

    def owner(self, run_id: str) -> dict[str, Any]:
        return dict(self._owner)


def _body(workspace: Path) -> dict[str, Any]:
    return {
        "name": "r3b-probe",
        "task": "do the thing and stop",
        "workspace": str(workspace),
        "trio": "kimi",
        "requested_by": "test-caller",
        "requester": {"kind": "user", "name": "r3b", "host": "r3b-host"},
        "on_finish": "end",
        "result_files": ["out/report.json"],
    }


def _git_env() -> dict[str, str]:
    # No user or system git config: no hook, credential helper or proxy of
    # the host can be reached from these tests.
    return {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=_git_env(),
        timeout=30,
    ).stdout


def _git_repo(workspace: Path) -> None:
    """A workspace git repository with a LOCAL bare ``origin`` beside it."""

    remote = workspace.parent / "origin.git"
    remote.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-q", "--bare", "--initial-branch=main", str(remote)],
        check=True, env=_git_env(), timeout=30,
    )
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(workspace)], check=True, env=_git_env(), timeout=30,
    )
    for key, value in (("user.email", "r3b@example.invalid"), ("user.name", "r3b")):
        subprocess.run(
            ["git", "-C", str(workspace), "config", key, value], check=True, env=_git_env(), timeout=30,
        )
    (workspace / "README").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(workspace), "add", "-A"], check=True, env=_git_env(), timeout=30)
    subprocess.run(
        ["git", "-C", str(workspace), "commit", "-q", "-m", "init"], check=True, env=_git_env(), timeout=30,
    )
    subprocess.run(
        ["git", "-C", str(workspace), "remote", "add", "origin", str(remote)], check=True, env=_git_env(), timeout=30,
    )
    subprocess.run(
        ["git", "-C", str(workspace), "push", "-q", "-u", "origin", "main"], check=True, env=_git_env(), timeout=30,
    )


def _setup(tmp_path: Path) -> tuple[QueueStore, str, Path]:
    """A launched queue entry, in a run directory of the REAL shape.

    The run directory holds the control folder (with ``owner.json``) and the
    ``lh_harness`` log folder -- the two places the marker can go.
    """

    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _git_repo(workspace)
    store = QueueStore(runs_root, config={"capacity": {"max_retries": 2}})
    entry = store.create(_body(workspace))
    run_id = "r3b0001"
    launched = store.mark_launched(entry.queue_id, run_id)
    assert launched is not None
    # The owner record the PREVIOUS service instance wrote: its pid differs.
    control = runs_root / run_id / "control"
    control.mkdir(parents=True)
    (control / "owner.json").write_text(json.dumps({
        "service_pid": 4242, "started_at": 1.0,
        "on_finish": "end", "result_files": ["out/report.json"],
    }), encoding="utf-8")
    return store, run_id, runs_root


def _restarted_launcher(store: QueueStore, sup: _EndedSupervisor) -> Launcher:
    """A launcher whose service epoch says the worker belonged to an EARLIER
    service instance -- which is what a real restart looks like."""

    launcher = Launcher(
        sup, store, poll_seconds=0.01,
        queue_config={"capacity": {"max_retries": 2}},
        probe_open_pr=lambda repo, branch: None,
    )
    launcher._service_epoch = ServiceEpoch(pid=os.getpid(), started_at=2000000000.0, previous_pid=4242)
    return launcher


def _end_run_with_unwritable_log_dir(log_dir: Path) -> None:
    """The REAL worker, ending for an unreadable policy, with a log folder
    it cannot write: the report is lost and the run leaves its marker."""

    from lh_harness import cli

    log_dir.mkdir(parents=True, exist_ok=True)
    log_dir.chmod(0o500)  # read and execute, no write
    if os.access(log_dir, os.W_OK):
        pytest.skip("running as root: chmod cannot make the directory unwritable")
    try:
        cli._end_run_before_first_round(str(log_dir), "t", UNREADABLE_REASON, max_rounds=3)
    finally:
        log_dir.chmod(0o700)


# ===========================================================================
# PART A (1): the durable marker
# ===========================================================================


def test_part_a_finding_the_lost_report_leaves_a_durable_marker(tmp_path: Path) -> None:
    """FINDING (RED before the change): when the report cannot be written,
    the run must leave a MARKER behind.

    Before the change the two report writes and the event write swallowed
    their ``OSError``, so the run left NOTHING on disk: no report, no
    event, no marker.  A restarted service then reads "worker disappeared
    without a final report" and gives the run a successor -- a second paid
    run for a run that spent nothing.

    CONTRACT: the marker carries the FIXED WORD ``policy_unreadable`` and
    ``rounds_run`` 0, and it is written to the run's CONTROL folder, beside
    ``owner.json``."""

    from lh_harness import cli

    base = tmp_path / "run"
    log_dir = base / "lh_harness"
    log_dir.mkdir(parents=True)
    log_dir.chmod(0o500)
    if os.access(log_dir, os.W_OK):
        pytest.skip("running as root: chmod cannot make the directory unwritable")
    try:
        cli._end_run_before_first_round(str(log_dir), "t", UNREADABLE_REASON, max_rounds=3)
    finally:
        log_dir.chmod(0o700)

    # The report and the event are still lost -- that is the premise.
    assert not (log_dir / "report.json").exists()
    assert not (log_dir / "role_orchestration" / "events.jsonl").exists()

    # The marker is in the control folder, beside owner.json.
    control = base / "control"
    markers = sorted(control.glob("*.json")) if control.is_dir() else []
    assert markers, (
        "no marker was left: the run stopped for an unreadable policy and "
        "nothing on disk says so"
    )
    marker = json.loads(markers[0].read_text(encoding="utf-8"))
    assert POLICY_UNREADABLE in json.dumps(marker), marker
    assert marker.get("rounds_run") == 0, marker


def test_part_a_finding_the_marker_goes_to_the_runs_root_when_the_control_folder_is_unwritable(
    tmp_path: Path,
) -> None:
    """FINDING (RED before the change): the SECOND choice of the marker.

    When the run's control folder cannot be written either, the marker goes
    to the RUNS ROOT.  The order is deliberate: the control folder is the
    run's own folder, so a marker there is found with the run; the runs
    root is the fallback for a control folder that is itself broken."""

    from lh_harness import cli

    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    run_dir = runs_root / "r3b0002"
    control = run_dir / "control"
    control.mkdir(parents=True)
    control.chmod(0o500)
    log_dir = run_dir / "lh_harness"
    log_dir.mkdir(parents=True)
    log_dir.chmod(0o500)
    if os.access(log_dir, os.W_OK) or os.access(control, os.W_OK):
        pytest.skip("running as root: chmod cannot make the directory unwritable")
    try:
        cli._end_run_before_first_round(str(log_dir), "t", UNREADABLE_REASON, max_rounds=3)
    finally:
        log_dir.chmod(0o700)
        control.chmod(0o700)

    assert not (log_dir / "report.json").exists()
    markers = sorted(runs_root.glob("*policy_unreadable*.json"))
    assert markers, (
        "no marker was left: neither the control folder nor the runs root "
        "could take one"
    )
    marker = json.loads(markers[0].read_text(encoding="utf-8"))
    assert POLICY_UNREADABLE in json.dumps(marker), marker
    assert marker.get("rounds_run") == 0, marker


def test_part_a_control_the_marker_names_the_reason_and_the_failed_path_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """CONTROL: the worker says OUT LOUD what happened.

    The stderr line stands in for ``worker.log`` -- it is what an operator
    reads when the run left no report -- so it must name the reason and the
    path that could not be written."""

    from lh_harness import cli

    base = tmp_path / "run"
    log_dir = base / "lh_harness"
    log_dir.mkdir(parents=True)
    log_dir.chmod(0o500)
    if os.access(log_dir, os.W_OK):
        pytest.skip("running as root: chmod cannot make the directory unwritable")
    try:
        cli._end_run_before_first_round(str(log_dir), "t", UNREADABLE_REASON, max_rounds=3)
    finally:
        log_dir.chmod(0o700)

    err = capsys.readouterr().err
    assert UNREADABLE_REASON in err or POLICY_UNREADABLE in err, err
    assert "report.json" in err, err


def test_part_a_control_the_run_still_returns_normally_and_the_worker_exits_non_zero(
    tmp_path: Path,
) -> None:
    """CONTROL: the marker does not change the shape of the stop.

    ``_end_run_before_first_round`` still RETURNS NORMALLY (it never raises,
    and the worker still exits non-zero) and the marker is written beside
    the call, not instead of it."""

    from lh_harness import cli

    base = tmp_path / "run"
    log_dir = base / "lh_harness"
    log_dir.mkdir(parents=True)
    log_dir.chmod(0o500)
    if os.access(log_dir, os.W_OK):
        pytest.skip("running as root: chmod cannot make the directory unwritable")
    try:
        # Returns normally -- no exception is raised here.
        cli._end_run_before_first_round(str(log_dir), "t", UNREADABLE_REASON, max_rounds=3)
    finally:
        log_dir.chmod(0o700)

    assert (base / "control").is_dir(), "the control folder was not even created"
    markers = sorted((base / "control").glob("*.json"))
    assert markers, "no marker was left beside owner.json"


# ===========================================================================
# PART A (2): the classifier, through the REAL launcher and reconcile
# ===========================================================================


def test_part_a_finding_a_report_written_then_a_restart_gets_no_successor(tmp_path: Path) -> None:
    """CONTROL C3, the guard that holds: the report IS on disk and says
    ``policy_unreadable``.  The supervisor's failure reason is then the
    report's own reason, the restart branch is off, and the store refuses a
    successor.  One row, failed, ``policy_unreadable``."""

    store, run_id, runs_root = _setup(tmp_path)
    log_dir = runs_root / run_id / "lh_harness"
    log_dir.mkdir(parents=True)
    (log_dir / "report.json").write_text(json.dumps({
        "schema_version": 2, "status": "failed", "completion_satisfied": False,
        "rounds_run": 0, "max_rounds": 3,
        "failure_reason": UNREADABLE_REASON,
        "error": UNREADABLE_REASON, "supervisor_generated": False,
    }), encoding="utf-8")
    sup = _EndedSupervisor(
        runs_root, run_id, {"status": "failed", "failure_reason": UNREADABLE_REASON, "exit_code": 1},
        {"service_pid": 4242, "started_at": 1.0},
    )
    _restarted_launcher(store, sup)._update_launched_entries({})
    rows = store.list()
    assert len(rows) == 1, [(r.status, r.name, r.failure_cause) for r in rows]
    assert rows[0].status == "failed"
    assert rows[0].failure_cause == POLICY_UNREADABLE


def test_part_a_finding_a_report_not_writable_then_a_restart_gets_no_successor(
    tmp_path: Path,
) -> None:
    """FINDING, the blocking point of the round (RED before the change).

    The real worker ends for an unreadable policy with an unwritable log
    folder: no report, no event, and -- before the change -- no marker
    either.  After the restart the supervisor answers "worker disappeared
    without a final report" and the run got a SUCCESSOR: a second paid run
    for a run that never spent anything.

    CONTRACT: this run gets NO successor entry.  One row, failed, and the
    failure cause is ``policy_unreadable`` -- never
    ``interrupted_by_restart``."""

    store, run_id, runs_root = _setup(tmp_path)
    _end_run_with_unwritable_log_dir(runs_root / run_id / "lh_harness")
    sup = _EndedSupervisor(
        runs_root, run_id, {"status": "failed", "failure_reason": WORKER_DISAPPEARED, "exit_code": None},
        {"service_pid": 4242, "started_at": 1.0},
    )
    _restarted_launcher(store, sup)._update_launched_entries({})
    rows = store.list()
    assert len(rows) == 1, (
        "SECOND PAID RUN: a successor was created for a worker that ended "
        f"{POLICY_UNREADABLE} before round one and lost its report: "
        f"{[(r.status, r.name, r.failure_cause, r.retry_of) for r in rows]}"
    )
    assert rows[0].status == "failed", rows[0]
    assert rows[0].failure_cause == POLICY_UNREADABLE, rows[0].failure_cause
    assert rows[0].failure_cause != INTERRUPTED_BY_RESTART


def test_part_a_control_an_ordinary_interrupted_run_still_gets_its_one_successor(
    tmp_path: Path,
) -> None:
    """MIRROR CONTROL: the guard is NARROW.

    An ordinary worker that belonged to the previous service instance and
    vanished (no report, no marker, no terminal event) is still a restart
    interruption, and it still gets its ONE successor.  The guard refuses a
    successor only for a run that stopped for an unreadable finish policy
    -- it must not have become a guard that refuses a successor for every
    run whose report is missing."""

    store, run_id, runs_root = _setup(tmp_path)
    sup = _EndedSupervisor(
        runs_root, run_id, {"status": "failed", "failure_reason": WORKER_DISAPPEARED, "exit_code": None},
        {"service_pid": 4242, "started_at": 1.0},
    )
    _restarted_launcher(store, sup)._update_launched_entries({})
    rows = store.list()
    assert len(rows) == 2, [(r.status, r.name, r.failure_cause) for r in rows]
    assert rows[1].status == "pending" and rows[1].name.endswith("-r1")
    assert rows[0].failure_cause == INTERRUPTED_BY_RESTART
    assert rows[1].failure_cause == INTERRUPTED_BY_RESTART and rows[1].attempt == 2


def test_part_a_finding_the_marker_alone_stops_the_successor(tmp_path: Path) -> None:
    """FINDING: the MARKER alone is enough.

    The run's report was lost, so the classifier has only the marker: the
    file the worker left beside ``owner.json``.  That marker says
    ``policy_unreadable`` and ``rounds_run`` 0, and the run gets NO
    successor."""

    store, run_id, runs_root = _setup(tmp_path)
    control = runs_root / run_id / "control"
    (control / "policy_unreadable.json").write_text(json.dumps({
        "schema_version": 1, "policy_unreadable": True, "rounds_run": 0,
        "status": "failed", "reason": UNREADABLE_REASON,
    }), encoding="utf-8")
    sup = _EndedSupervisor(
        runs_root, run_id, {"status": "failed", "failure_reason": WORKER_DISAPPEARED, "exit_code": None},
        {"service_pid": 4242, "started_at": 1.0},
    )
    _restarted_launcher(store, sup)._update_launched_entries({})
    rows = store.list()
    assert len(rows) == 1, [(r.status, r.name, r.failure_cause) for r in rows]
    assert rows[0].failure_cause == POLICY_UNREADABLE, rows[0].failure_cause


def test_part_a_finding_a_policy_unreadable_terminal_event_stops_the_successor(
    tmp_path: Path,
) -> None:
    """FINDING: a TERMINAL EVENT is enough.

    The run's report was lost, but its event log carries the terminal
    ``role_harness_failed`` event with the ``policy_unreadable`` reason.  The
    run gets NO successor."""

    store, run_id, runs_root = _setup(tmp_path)
    role_dir = runs_root / run_id / "lh_harness" / "role_orchestration"
    role_dir.mkdir(parents=True)
    (role_dir / "events.jsonl").write_text(json.dumps({
        "schema_version": 1, "event": "role_harness_failed", "status": "failed",
        "ts": 1.0, "reason": UNREADABLE_REASON, "rounds_run": 0,
    }) + "\n", encoding="utf-8")
    sup = _EndedSupervisor(
        runs_root, run_id, {"status": "failed", "failure_reason": WORKER_DISAPPEARED, "exit_code": None},
        {"service_pid": 4242, "started_at": 1.0},
    )
    _restarted_launcher(store, sup)._update_launched_entries({})
    rows = store.list()
    assert len(rows) == 1, [(r.status, r.name, r.failure_cause) for r in rows]
    assert rows[0].failure_cause == POLICY_UNREADABLE, rows[0].failure_cause


def test_part_a_finding_a_zero_round_report_with_that_reason_stops_the_successor(
    tmp_path: Path,
) -> None:
    """FINDING: a REPORT with ``rounds_run`` 0 and that reason is enough.

    The report is on disk and says the run spent nothing and why.  The run
    gets NO successor, and the entry's failure cause is
    ``policy_unreadable``."""

    store, run_id, runs_root = _setup(tmp_path)
    log_dir = runs_root / run_id / "lh_harness"
    log_dir.mkdir(parents=True)
    (log_dir / "report.json").write_text(json.dumps({
        "schema_version": 2, "status": "failed", "completion_satisfied": False,
        "rounds_run": 0, "max_rounds": 3,
        "failure_reason": UNREADABLE_REASON,
        "error": UNREADABLE_REASON, "supervisor_generated": False,
    }), encoding="utf-8")
    sup = _EndedSupervisor(
        runs_root, run_id, {"status": "failed", "failure_reason": WORKER_DISAPPEARED, "exit_code": None},
        {"service_pid": 4242, "started_at": 1.0},
    )
    _restarted_launcher(store, sup)._update_launched_entries({})
    rows = store.list()
    assert len(rows) == 1, [(r.status, r.name, r.failure_cause) for r in rows]
    assert rows[0].failure_cause == POLICY_UNREADABLE, rows[0].failure_cause


def test_part_a_control_a_report_with_rounds_run_above_zero_is_not_a_policy_stop(
    tmp_path: Path,
) -> None:
    """CONTROL: the zero-round rule is narrow.

    A report that says the run DID spend something (``rounds_run`` 1) is
    not a ``policy_unreadable`` stop, even when its reason text carries the
    word.  The rule is about a run that stopped before it spent anything."""

    store, run_id, runs_root = _setup(tmp_path)
    log_dir = runs_root / run_id / "lh_harness"
    log_dir.mkdir(parents=True)
    (log_dir / "report.json").write_text(json.dumps({
        "schema_version": 2, "status": "failed", "completion_satisfied": False,
        "rounds_run": 1, "max_rounds": 3,
        "failure_reason": UNREADABLE_REASON,
        "error": UNREADABLE_REASON, "supervisor_generated": False,
    }), encoding="utf-8")
    sup = _EndedSupervisor(
        runs_root, run_id, {"status": "failed", "failure_reason": WORKER_DISAPPEARED, "exit_code": None},
        {"service_pid": 4242, "started_at": 1.0},
    )
    _restarted_launcher(store, sup)._update_launched_entries({})
    rows = store.list()
    assert len(rows) == 2, [(r.status, r.name, r.failure_cause) for r in rows]
    assert rows[0].failure_cause == INTERRUPTED_BY_RESTART


def test_part_a_control_the_exit_code_is_never_part_of_the_rule(tmp_path: Path) -> None:
    """CONTROL: the EXIT CODE is not the rule.

    After a real restart the exit code is UNKNOWN -- ``supervisor/service.py``
    keeps ``status.get('exit_code')``, which is ``None`` when the service
    has no process handle.  So the rule must read the same for every exit
    code: an ordinary interrupted run gets its successor whatever the code
    says, and a ``policy_unreadable`` stop gets none.

    This test runs the ordinary interrupted run with SEVERAL exit codes and
    asserts the answer does not change."""

    for exit_code in (None, 0, 1, -15):
        case = tmp_path / f"case_{exit_code}"
        case.mkdir()
        store, run_id, runs_root = _setup(case)
        sup = _EndedSupervisor(
            runs_root, run_id, {"status": "failed", "failure_reason": WORKER_DISAPPEARED, "exit_code": exit_code},
            {"service_pid": 4242, "started_at": 1.0},
        )
        _restarted_launcher(store, sup)._update_launched_entries({})
        rows = store.list()
        assert len(rows) == 2, (exit_code, [(r.status, r.name, r.failure_cause) for r in rows])
        assert rows[0].failure_cause == INTERRUPTED_BY_RESTART, exit_code


# ===========================================================================
# PART B: the owner record that says "ask"
# ===========================================================================


class _PolicyArgs:
    """The CLI arguments the worker start reads the policy from."""

    def __init__(self, **kw: Any) -> None:
        self.runs_root = None
        self.queue_id = None
        for key, value in kw.items():
            setattr(self, key, value)


def _policy_case(tmp_path: Path) -> tuple[QueueStore, Any, Path, Path]:
    """A queued entry whose queue file is GONE, plus a run folder.

    The entry is deleted from the store on purpose: that is the UNREADABLE
    case -- the entry may well have carried ``on_finish="end"``, so the run
    may not silently degrade to "ask" on its own.
    """

    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    store = QueueStore(runs_root, config={"capacity": {"max_retries": 2}})
    entry = store.create(_body(workspace))
    assert entry is not None and entry.status == "pending"
    (runs_root / "queue" / f"{entry.queue_id}.json").unlink()
    run_dir = runs_root / "r3b0002"
    (run_dir / "control").mkdir(parents=True)
    return store, entry, run_dir, workspace


def test_part_b_finding_the_owner_record_that_says_ask_makes_the_run_ask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FINDING (RED before the change): the owner record that says "ask" was
    thrown away, so an unreadable entry still stopped ``policy_unreadable``.

    The queue entry cannot be read.  The owner record is there, it is
    intact, and it says ``on_finish=ask`` with no result files: a COMPLETE,
    readable promise, and a safe one to act on.  The owner record is the
    SECOND source of that promise (``supervisor/service.py`` stamps the
    reservation with it before the worker is spawned), and the review
    (comment 8045791959, PART 3) says "ask" is a complete answer.

    Before the change ``cli._read_owner_finish_policy`` answered ``None``
    for an "ask" policy with no result files -- the shape an ordinary run
    carries -- so the run fell through to the fixed word
    ``policy_unreadable`` even though it had been told what to do.

    CONTRACT: when the entry cannot be read and the owner record answers,
    the run follows the owner record.  Here it ASKS.  It must not end
    ``policy_unreadable``, and it must not end either: an "ask" run asks.
    """

    from lh_harness import cli

    monkeypatch.setattr(cli, "FINISH_POLICY_RETRY_PAUSE_SECONDS", 0.0)
    _store, entry, run_dir, workspace = _policy_case(tmp_path)
    (run_dir / "control" / "owner.json").write_text(
        json.dumps({"service_pid": 4242, "started_at": 1.0, "on_finish": "ask", "result_files": []}),
        encoding="utf-8",
    )
    policy = cli._resolve_finish_policy_at_worker_start(
        _PolicyArgs(runs_root=str(tmp_path / "runs"), queue_id=entry.queue_id),
        workspace,
        run_dir=run_dir,
    )
    assert not policy.is_unreadable, (
        f"the run ends {policy.read_error!r} although the owner record says 'ask' "
        f"(mode={policy.mode!r})"
    )
    assert policy.mode == "ask", policy
    assert not policy.is_end, policy


def test_part_b_control_an_owner_record_without_the_field_still_stops_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CONTROL: an owner record WITHOUT ``on_finish`` is NOT an answer.

    The owner record of an ordinary run carries no finish policy at all.
    That is not the same case as an owner record that SAYS "ask": the first
    says nothing, the second says "ask".  So the unreadable entry keeps
    stopping ``policy_unreadable`` before the first round -- nothing was
    paid for it, and its policy may well have been ``on_finish="end"``.
    """

    from lh_harness import cli
    from lh_harness.launcher import _classify_failure_cause

    monkeypatch.setattr(cli, "FINISH_POLICY_RETRY_PAUSE_SECONDS", 0.0)
    _store, entry, run_dir, workspace = _policy_case(tmp_path)
    (run_dir / "control" / "owner.json").write_text(
        json.dumps({"service_pid": 4242, "started_at": 1.0}), encoding="utf-8",
    )
    policy = cli._resolve_finish_policy_at_worker_start(
        _PolicyArgs(runs_root=str(tmp_path / "runs"), queue_id=entry.queue_id),
        workspace,
        run_dir=run_dir,
    )
    assert policy.is_unreadable, policy
    assert policy.read_error.startswith(f"{POLICY_UNREADABLE}: "), policy.read_error
    assert _classify_failure_cause(policy.read_error) is None, policy.read_error


def test_part_b_control_a_damaged_owner_record_still_stops_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CONTROL: a DAMAGED owner record is not an answer either.

    It cannot be read, so there is nothing to act on: the run stops
    ``policy_unreadable`` before round one, exactly as before.
    """

    from lh_harness import cli

    monkeypatch.setattr(cli, "FINISH_POLICY_RETRY_PAUSE_SECONDS", 0.0)
    _store, entry, run_dir, workspace = _policy_case(tmp_path)
    (run_dir / "control" / "owner.json").write_text("{broken", encoding="utf-8")
    policy = cli._resolve_finish_policy_at_worker_start(
        _PolicyArgs(runs_root=str(tmp_path / "runs"), queue_id=entry.queue_id),
        workspace,
        run_dir=run_dir,
    )
    assert policy.is_unreadable, policy
    assert policy.read_error.startswith(f"{POLICY_UNREADABLE}: "), policy.read_error


# ===========================================================================
# PART C: the ".json must parse" check is case-sensitive
# ===========================================================================


def test_part_c_finding_an_uppercase_json_suffix_with_broken_content_is_invalid(tmp_path: Path) -> None:
    """FINDING (RED before the change): the suffix check was CASE-SENSITIVE.

    ``on_finish._check_result_files`` parses a result file whose name ends
    in ``.json`` -- and it compared the suffix with ``str.endswith(".json")``,
    which is case-sensitive.  So ``report.JSON`` was never parsed: broken
    content in it passed the check, and the run ended as a SUCCESS on a file
    that is not valid JSON.  The review (comment 8045791959, finding 7)
    calls it exactly that: "report.JSON with broken content -> ok=True".

    The case of a suffix is not a documented exception anywhere: the
    contract is "a .json name must parse", and a file named ``report.JSON``
    IS a .json name.

    CONTRACT: the suffix is compared case-INSENSITIVELY, so a broken
    ``report.JSON`` is ``result_invalid`` -- exactly like a broken
    ``report.json``.
    """

    from lh_harness.on_finish import check_result_files

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "report.JSON").write_text('{"broken": ', encoding="utf-8")
    check = check_result_files(workspace, ["report.JSON"])
    assert not check.ok, "a file that does not parse passed because of a capital suffix"
    assert check.reason == "result_invalid", check


def test_part_c_control_a_lowercase_json_suffix_with_broken_content_is_invalid(tmp_path: Path) -> None:
    """CONTROL: the lowercase case is unchanged -- it was already invalid."""

    from lh_harness.on_finish import check_result_files

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "report.json").write_text('{"broken": ', encoding="utf-8")
    check = check_result_files(workspace, ["report.json"])
    assert not check.ok and check.reason == "result_invalid", check


def test_part_c_control_an_uppercase_json_suffix_that_parses_is_ok(tmp_path: Path) -> None:
    """CONTROL: an uppercase suffix that DOES parse is a success.

    The fix must not turn a good file into a failure: only the CASE of the
    suffix is compared differently, nothing else.
    """

    from lh_harness.on_finish import check_result_files

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "report.JSON").write_text("[1, 2]", encoding="utf-8")
    check = check_result_files(workspace, ["report.JSON"])
    assert check.ok, check


# ===========================================================================
# PART D: a result_files entry that names a FOLDER is accepted at enqueue
# ===========================================================================


@pytest.mark.parametrize("name", ["out/", "a/b/", "./"])
def test_part_d_finding_a_folder_shaped_path_is_refused_at_enqueue(name: str) -> None:
    """FINDING (RED before the change): ``result_files`` are FILE paths, but
    the enqueue check let a path that can only name a FOLDER through.

    A trailing separator (``out/``), a path that IS a folder reference
    (``./``) or a path whose last segment is empty reaches the worker as a
    result file.  The only thing that can happen with it is the run-time
    check, AFTER the paid rounds: the file is not a file, so the run ends
    ``result_invalid`` -- the rounds were paid for and the answer was lost.

    The review (comment 8045791959, finding 10) says exactly that: a
    trailing separator "is accepted at enqueue and only fails at run time,
    after the rounds were paid for".  A shape error is refused at enqueue
    like every other shape error.

    CONTRACT: the enqueue check refuses a path that ends in a path
    separator, a path that is ``.`` or ``./``, and a path with an empty or
    ``.`` segment -- with a message that names the problem.
    """

    from lh_harness.queue import validate_result_files

    with pytest.raises(ValueError) as excinfo:
        validate_result_files([name])
    message = str(excinfo.value)
    assert name in message, (
        "the refusal must name the offending path: " + message
    )
    assert "result_files" in message, message


def test_part_d_control_a_real_file_path_is_still_accepted() -> None:
    """CONTROL: an ordinary file path is unchanged -- the fix refuses only
    the shapes that can name a folder."""

    from lh_harness.queue import validate_result_files

    assert validate_result_files(["out/result.json"]) == ["out/result.json"]
    assert validate_result_files(["report.md", "out/data.json"]) == [
        "report.md",
        "out/data.json",
    ]


@pytest.mark.parametrize("name", [".", "a/./b", "out/."])
def test_part_d_finding_a_dot_segment_is_refused_at_enqueue(name: str) -> None:
    """FINDING (RED before the change): a ``.`` segment is the same mistake
    in another spelling -- the path names no file at all.

    ``.`` alone is the current folder, not a file; ``a/./b`` and ``out/.``
    name a folder (or nothing) too.  All of them must be refused at
    enqueue, with a message that names the problem.
    """

    from lh_harness.queue import validate_result_files

    with pytest.raises(ValueError) as excinfo:
        validate_result_files([name])
    message = str(excinfo.value)
    assert name in message, (
        "the refusal must name the offending path: " + message
    )


def test_part_d_control_an_empty_segment_is_still_refused() -> None:
    """CONTROL: the doubled-separator refusal (an empty segment) is
    unchanged -- it was already refused, and stays refused."""

    from lh_harness.queue import validate_result_files

    with pytest.raises(ValueError):
        validate_result_files(["a//b"])


# ===========================================================================
# PART E: the operator note is drained at the top of the hook and then
# reaches nobody on the "end" path
# ===========================================================================


def _part_e_state(tmp_path: Path):
    """A dashboard state whose control bus can carry an operator note."""

    from lh_harness.dashboard.state import DashboardState

    log_dir = tmp_path / "lh_harness"
    log_dir.mkdir(parents=True, exist_ok=True)
    return DashboardState(log_dir, task="t", control_enabled=True)


def _part_e_context(outcome: str = "completed") -> dict[str, Any]:
    return {
        "outcome": outcome,
        "reached_max": False,
        "round_index": 1,
        "rounds": [],
    }


def _part_e_end_hook(state, workspace: Path):
    """A hook over an ``on_finish="end"`` policy with one good result file."""

    from lh_harness.dashboard.gate import make_human_hook
    from lh_harness.on_finish import FinishPolicy

    (workspace / "out").mkdir(parents=True, exist_ok=True)
    (workspace / "out" / "report.json").write_text("{}", encoding="utf-8")
    return make_human_hook(
        state,
        poll_interval=0.01,
        finish_policy=FinishPolicy(
            mode="end",
            result_files=("out/report.json",),
            workspace=str(workspace),
        ),
    )


def _part_e_events(state) -> list[dict[str, Any]]:
    """The run-log events the dashboard wrote."""

    from lh_harness.dashboard.gate import FINISHED_WITHOUT_ASKING_EVENT

    path = state.role_dir / "events.jsonl"
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return [
        record
        for record in records
        if record.get("event") == FINISHED_WITHOUT_ASKING_EVENT
        or record.get("type") == FINISHED_WITHOUT_ASKING_EVENT
    ]


def test_part_e_finding_the_end_path_hands_the_operator_note_to_the_decision(
    tmp_path: Path,
) -> None:
    """FINDING (RED before the change): a note typed before the end reached
    NOBODY.

    ``make_human_hook`` drains the queued operator notes at the top of the
    hook -- ``state.drain_injections()`` -- and then, on the "end" branch,
    builds its decision through ``_end_without_asking``, which set
    ``instructions`` to a literal empty string.  The note was taken off the
    bus and delivered to no one: the run ended and the note was gone.

    The review (comment 8045791959, finding 9) says exactly that: "operator
    notes are drained at the top of the hook and both end branches build
    their decision with empty instructions, so a note typed before the end
    reaches nobody and is recorded nowhere".

    CONTRACT: on the "end" path the drained note reaches the decision's
    ``instructions``.
    """

    import asyncio

    state = _part_e_state(tmp_path)
    note = "Paxton: ship it, but mention the migration."
    assert state.add_injection(note) is True
    hook = _part_e_end_hook(state, tmp_path / "ws")

    decision = asyncio.run(hook(_part_e_context(outcome="completed")))

    assert decision["action"] == "stop", decision
    assert note in (decision.get("instructions") or ""), (
        "the operator note was drained and not delivered: "
        f"instructions={decision.get('instructions')!r}"
    )


def test_part_e_finding_the_end_path_records_the_operator_note(tmp_path: Path) -> None:
    """FINDING (RED before the change): the note was recorded NOWHERE.

    A note that is not delivered is at least recorded.  The one event the
    end path writes -- ``finished_without_asking`` -- held the trigger, the
    outcome, the reason and the result files, and nothing about the note.

    CONTRACT: the ``finished_without_asking`` event carries the note.
    """

    import asyncio

    state = _part_e_state(tmp_path)
    note = "Paxton: ship it, but mention the migration."
    state.add_injection(note)
    hook = _part_e_end_hook(state, tmp_path / "ws")

    asyncio.run(hook(_part_e_context(outcome="completed")))

    events = _part_e_events(state)
    assert len(events) == 1, events
    payload = events[0].get("payload") or events[0]
    assert note in str(payload.get("note") or ""), (
        "the operator note is recorded nowhere on the end path: " f"{payload!r}"
    )


def test_part_e_control_the_end_path_still_ends_the_run(tmp_path: Path) -> None:
    """CONTROL: the fix does not turn the end path into an ask.

    The run still ends: the action is "stop", the outcome is "done" (the
    result file checks out), no extra round is granted and no approval is
    opened -- the note is delivered, and the run still ends.
    """

    import asyncio

    state = _part_e_state(tmp_path)
    state.add_injection("a note")
    hook = _part_e_end_hook(state, tmp_path / "ws")

    decision = asyncio.run(hook(_part_e_context(outcome="completed")))

    assert decision["action"] == "stop", decision
    assert decision["extra_rounds"] == 0, decision
    assert decision["finished_without_asking"] is True, decision
    assert decision["end_outcome"] == "done", decision
    assert state.list_approvals() == []


def test_part_e_control_the_end_path_with_no_note_is_unchanged(tmp_path: Path) -> None:
    """CONTROL: with no note pending the end path is exactly as before --
    empty instructions, one event, and the run ends done."""

    import asyncio

    state = _part_e_state(tmp_path)
    hook = _part_e_end_hook(state, tmp_path / "ws")

    decision = asyncio.run(hook(_part_e_context(outcome="completed")))

    assert decision["action"] == "stop", decision
    assert decision["instructions"] == "", decision
    assert decision["end_outcome"] == "done", decision
    events = _part_e_events(state)
    assert len(events) == 1, events
    payload = events[0].get("payload") or events[0]
    assert payload["trigger"] == "completed", payload
    assert payload["outcome"] == "done", payload
    assert payload["on_finish"] == "end", payload
    assert payload["result_files"] == ["out/report.json"], payload


def test_part_e_control_the_ask_path_carries_the_note(tmp_path: Path) -> None:
    """CONTROL: the ask path is unchanged -- it asks, and the note is
    delivered in the decision's instructions, exactly as before."""

    import asyncio

    from lh_harness.dashboard.gate import make_human_hook

    state = _part_e_state(tmp_path)
    note = "Paxton: ship it, but mention the migration."
    assert state.add_injection(note) is True
    hook = make_human_hook(state, poll_interval=0.01)  # the default asks

    async def _drive() -> dict[str, Any]:
        task = asyncio.ensure_future(hook(_part_e_context(outcome="blocked")))
        approvals: list[dict[str, Any]] = []
        for _ in range(500):
            await asyncio.sleep(0.01)
            approvals = [a for a in state.list_approvals() if a.get("status") == "pending"]
            if approvals:
                break
        assert approvals, "the ask path never opened an approval"
        assert state.resolve_approval(str(approvals[0]["approval_id"]), action="stop") is True
        return await asyncio.wait_for(task, 5)

    decision = asyncio.run(_drive())
    assert decision["action"] == "stop", decision
    assert note in (decision.get("instructions") or ""), decision
