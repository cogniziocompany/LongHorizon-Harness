"""easybutt0n-440: the round-3 review probes of PR 289, as tests (file B).

These are the reviewer's probes of the review comment on PR 289 at 7d712ec7,
turned into test files so a fix job can read them on a branch. This file
covers the blocking point of that round and the rest of its findings: the
restart path (a run stopped before round one for ``policy_unreadable`` whose
report never reached the disk gets a successor after a service restart), the
owner record that says "ask", and findings 7, 9 and 10.

Every test states the behaviour the CONTRACT says is right. So at 7d712ec7:

  * a test whose name carries ``_finding`` is RED, and red is the finding;
  * a test whose name carries ``control`` is GREEN, and it is the proof that
    the real path around the finding is alive.

When the findings are fixed, every test in this file is green, and nothing
here needs changing.

The restart tests go through the REAL ``Launcher`` terminal pass and the REAL
reconcile. The only stub is the supervisor, which answers for a worker that
has already ended: that is what a restarted service sees. No stub replaces
any launcher, reconcile or store code.

Nothing here needs the network, a live node, or a path outside ``tmp_path``.
The workspace git repository is local, and its ``origin`` is a local bare
repository beside it. Every test is under a timeout mark, and this file
carries its own SIGALRM guard so a hung test fails instead of hanging, with
or without the pytest-timeout plugin.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lh_harness.dashboard.gate import make_human_hook
from lh_harness.dashboard.state import DashboardState
from lh_harness.launcher import Launcher
from lh_harness.on_finish import POLICY_UNREADABLE, FinishPolicy, check_result_files
from lh_harness.queue import QueueStore, validate_result_files
from lh_harness.restart_recovery import INTERRUPTED_BY_RESTART, ServiceEpoch

TEST_TIMEOUT_SECONDS = 60

pytestmark = pytest.mark.timeout(TEST_TIMEOUT_SECONDS)


@pytest.fixture(autouse=True)
def _no_hang(request: pytest.FixtureRequest):
    """Fail a test that runs past its mark, with or without pytest-timeout.

    pytest-timeout is not a dependency of this repository, so the mark alone
    would be a label. This arms the same number of seconds by SIGALRM.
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
NOTE = "operator note: also fix the migration"


# ===========================================================================
# The restart path: real Launcher, real reconcile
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
        "name": "r3-probe",
        "task": "do the thing and stop",
        "workspace": str(workspace),
        "trio": "kimi",
        "requested_by": "test-caller",
        "requester": {"kind": "user", "name": "r3", "host": "r3-host"},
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
    """A workspace git repository with a LOCAL bare ``origin`` beside it, the
    shape the project's own restart-recovery tests use, so the run-effect
    check can decide without any network."""
    remote = workspace.parent / "origin.git"
    remote.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-q", "--bare", "--initial-branch=main", str(remote)],
        check=True, env=_git_env(), timeout=30,
    )
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(workspace)], check=True, env=_git_env(), timeout=30,
    )
    for key, value in (("user.email", "r3@example.invalid"), ("user.name", "r3")):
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


def _write_report(runs_root: Path, run_id: str, reason: str) -> None:
    """The report ``_end_run_before_first_round`` writes: same keys, same values."""
    log_dir = runs_root / run_id / "lh_harness"
    log_dir.mkdir(parents=True)
    (log_dir / "report.json").write_text(json.dumps({
        "schema_version": 2, "status": "failed", "completion_satisfied": False,
        "rounds_run": 0, "max_rounds": 3,
        "failure_reason": reason,
        "error": reason, "supervisor_generated": False,
    }), encoding="utf-8")


def _setup(tmp_path: Path, *, report: bool) -> tuple[QueueStore, str, Path]:
    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _git_repo(workspace)
    store = QueueStore(runs_root, config={"capacity": {"max_retries": 2}})
    entry = store.create(_body(workspace))
    run_id = "r3c0001"
    launched = store.mark_launched(entry.queue_id, run_id)
    assert launched is not None
    # The owner record the PREVIOUS service instance wrote: its pid differs.
    control = runs_root / run_id / "control"
    control.mkdir(parents=True)
    (control / "owner.json").write_text(json.dumps({
        "service_pid": 4242, "started_at": 1.0,
        "on_finish": "end", "result_files": ["out/report.json"],
    }), encoding="utf-8")
    if report:
        _write_report(runs_root, run_id, UNREADABLE_REASON)
    return store, run_id, runs_root


def _restarted_launcher(store: QueueStore, sup: _EndedSupervisor) -> Launcher:
    # The injected seam is the caller's own probe, honoured as-is by the
    # launcher's restart pass. "No open PR" is a DECIDED answer here, so the
    # reconcile reaches the requeue. No gh, no network.
    launcher = Launcher(
        sup, store, poll_seconds=0.01,
        queue_config={"capacity": {"max_retries": 2}},
        probe_open_pr=lambda repo, branch: None,
    )
    launcher._service_epoch = ServiceEpoch(pid=os.getpid(), started_at=2000000000.0, previous_pid=4242)
    return launcher


def test_control_C3_unreadable_report_on_disk_gets_no_successor(
    tmp_path: Path,
) -> None:
    """CONTROL C3, the guard that holds: the report IS on disk and says
    ``policy_unreadable``. The supervisor's failure reason is then the
    report's own reason, the restart branch is off, and the store refuses a
    successor. One row, failed, ``policy_unreadable``."""
    store, run_id, runs_root = _setup(tmp_path, report=True)
    sup = _EndedSupervisor(
        runs_root, run_id, {"status": "failed", "failure_reason": UNREADABLE_REASON, "exit_code": 1},
        {"service_pid": 4242, "started_at": 1.0},
    )
    _restarted_launcher(store, sup)._update_launched_entries({})
    rows = store.list()
    assert len(rows) == 1, [(r.status, r.name, r.failure_cause) for r in rows]
    assert rows[0].status == "failed"
    assert rows[0].failure_cause == POLICY_UNREADABLE


def test_control_C1_an_interrupted_run_with_its_report_on_disk_still_gets_its_successor(
    tmp_path: Path,
) -> None:
    """CONTROL C1, named in the approval condition: an interrupted run WITH
    ITS REPORT ON DISK still gets its successor.

    The run was interrupted mid-round and its worker wrote a report before
    it died, so the supervisor answers with the report's own failure reason
    (not "worker disappeared"). That is the ordinary retry path: the cause is
    retryable, and the terminal pass hands out ONE successor.

    This is the path a fix for the finding beside it must leave alone. A fix
    that refuses a successor to every failed run would make this control
    red."""
    from lh_harness.launcher import _classify_failure_cause

    reason = "HTTP 429 Too Many Requests"
    assert _classify_failure_cause(reason) == "provider_rate_limit"
    store, run_id, runs_root = _setup(tmp_path, report=False)
    log_dir = runs_root / run_id / "lh_harness"
    log_dir.mkdir(parents=True)
    (log_dir / "report.json").write_text(json.dumps({
        "schema_version": 2, "status": "failed", "completion_satisfied": False,
        "rounds_run": 1, "max_rounds": 3, "failure_reason": reason,
        "error": reason, "supervisor_generated": False,
    }), encoding="utf-8")
    sup = _EndedSupervisor(
        runs_root, run_id, {"status": "failed", "failure_reason": reason, "exit_code": 1},
        {"service_pid": 4242, "started_at": 1.0},
    )
    _restarted_launcher(store, sup)._update_launched_entries({})
    rows = store.list()
    assert len(rows) == 2, [(r.status, r.name, r.failure_cause) for r in rows]
    successor = rows[1]
    assert successor.status == "pending", successor
    # The ordinary retry keeps the name and records which entry it retries.
    assert successor.retry_of == rows[0].queue_id, successor
    assert successor.attempt == rows[0].attempt + 1, (rows[0].attempt, successor.attempt)
    # It came through the ordinary retry, NOT the restart-reconcile branch.
    assert rows[0].failure_cause != INTERRUPTED_BY_RESTART


def test_control_C1b_the_restart_reconcile_branch_is_alive_for_an_ordinary_interrupted_run(
    tmp_path: Path,
) -> None:
    """CONTROL: the restart-reconcile branch itself, the one the finding
    rides on, is alive. An ordinary worker that belonged to the previous
    service instance and took SIGTERM (exit -15) left no report; the
    supervisor answers "worker disappeared". It gets ONE successor, cause
    ``interrupted_by_restart``. So a red beside it is the guard missing for
    the unreadable run, and not a branch that never runs."""
    store, run_id, runs_root = _setup(tmp_path, report=False)
    sup = _EndedSupervisor(
        runs_root, run_id, {"status": "failed", "failure_reason": WORKER_DISAPPEARED, "exit_code": -15},
        {"service_pid": 4242, "started_at": 1.0},
    )
    _restarted_launcher(store, sup)._update_launched_entries({})
    rows = store.list()
    assert len(rows) == 2, [(r.status, r.name, r.failure_cause) for r in rows]
    assert rows[1].status == "pending" and rows[1].name.endswith("-r1")
    assert rows[0].failure_cause == INTERRUPTED_BY_RESTART
    assert rows[1].failure_cause == INTERRUPTED_BY_RESTART and rows[1].attempt == 2


def test_control_C1c_an_ordinary_interrupted_run_with_no_exit_code_still_gets_its_successor(
    tmp_path: Path,
) -> None:
    """MIRROR CONTROL of the finding, added in review round 3 (PART A).

    The finding's probe pinned the worker's exit code to 1 and to -15, and
    neither is what a RESTARTED service really sees: the supervisor has no
    process handle for a worker it did not start, and
    ``supervisor/service.py`` keeps ``status.get('exit_code')``, which is
    ``None`` there.

    So the mirror control is the ordinary interrupted run with the REAL
    values: ``exit_code`` None, NO marker, NO report.  It must still get its
    ONE successor -- the guard of the finding is narrow (it refuses a
    successor only for a run that stopped for an unreadable finish policy),
    and it must not have become a guard that refuses a successor for every
    run whose report is missing.
    """
    store, run_id, runs_root = _setup(tmp_path, report=False)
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


def test_restart_path_finding_an_interrupted_run_whose_report_was_lost_still_gets_its_successor(
    tmp_path: Path,
) -> None:
    """FINDING, the blocking point of the round.

    A worker whose finish policy was unreadable ends before round one and
    exits 1. Both of its report writes swallowed their OSError
    (``_end_run_before_first_round``), so there is no report on disk. After
    the service restarts the supervisor has no handle and answers "worker
    disappeared without a final report".

    CONTRACT: a run stopped for ``policy_unreadable`` must never cost a
    second paid run, whatever is on the disk. So this run gets NO successor
    entry: one row, failed, and not ``interrupted_by_restart``.

    easybutt0n-440, review round 3, PART A: the SET-UP was a gap in this
    probe.  It claimed the report was lost but wrote no evidence of it, and
    it pinned the worker's exit code to 1 -- a number that does not exist
    after a real restart (``supervisor/service.py`` keeps
    ``status.get('exit_code')``, which is ``None`` when the service has no
    process handle).  So the set-up now creates the lost report the way the
    REAL worker creates it: the real
    ``cli._end_run_before_first_round`` with an unwritable ``lh_harness``
    folder, exactly as control C4 does.  The supervisor stub answers
    ``exit_code: None``, the value a restarted service really sees.  The
    ASSERTIONS are unchanged: no successor, and not
    ``interrupted_by_restart``."""
    from lh_harness import cli

    store, run_id, runs_root = _setup(tmp_path, report=False)
    # The real worker, ending for an unreadable policy, with a log folder it
    # cannot write: the report is lost, and the run leaves its own marker.
    log_dir = runs_root / run_id / "lh_harness"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_dir.chmod(0o500)  # read and execute, no write
    if os.access(log_dir, os.W_OK):
        pytest.skip("running as root: chmod cannot make the directory unwritable")
    try:
        cli._end_run_before_first_round(str(log_dir), "t", UNREADABLE_REASON, max_rounds=3)
    finally:
        log_dir.chmod(0o700)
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
    assert rows[0].failure_cause != INTERRUPTED_BY_RESTART, (
        "the run was requeued as an ordinary restart interruption: the end-reason "
        "word never reached the store guard"
    )


def test_restart_path_control_the_lost_report_write_is_really_swallowed(tmp_path: Path) -> None:
    """CONTROL C4: is the premise of the finding reachable? The real
    ``_end_run_before_first_round`` with an unwritable log directory returns
    normally and leaves neither a report nor an event."""
    from lh_harness import cli

    base = tmp_path / "run"
    (base / "lh_harness").mkdir(parents=True)
    (base / "lh_harness").chmod(0o500)  # read and execute, no write
    if os.access(base / "lh_harness", os.W_OK):
        pytest.skip("running as root: chmod cannot make the directory unwritable")

    cli._end_run_before_first_round(str(base / "lh_harness"), "t", UNREADABLE_REASON, max_rounds=3)

    assert not (base / "lh_harness" / "report.json").exists()
    assert not (base / "lh_harness" / "role_orchestration" / "events.jsonl").exists()


# ===========================================================================
# The owner record that says "ask": the run could ask safely, and stops
# ===========================================================================


class _Args:
    def __init__(self, **kw: Any) -> None:
        self.runs_root = None
        self.queue_id = None
        for key, value in kw.items():
            setattr(self, key, value)


def _resolve(tmp_path: Path, store: QueueStore, entry: Any, run_id: str, owner_record: str | None) -> Any:
    from lh_harness import cli

    run_dir = tmp_path / "runs" / run_id
    (run_dir / "control").mkdir(parents=True)
    if owner_record is not None:
        (run_dir / "control" / "owner.json").write_text(owner_record, encoding="utf-8")
    return cli._resolve_finish_policy_at_worker_start(
        _Args(runs_root=str(tmp_path / "runs"), queue_id=entry.queue_id), tmp_path / "ws", run_dir=run_dir,
    )


def _store_with_entry(tmp_path: Path) -> tuple[QueueStore, Any]:
    (tmp_path / "runs").mkdir()
    (tmp_path / "ws").mkdir()
    store = QueueStore(tmp_path / "runs", config={"capacity": {"max_retries": 2}})
    entry = store.create(_body(tmp_path / "ws"))
    assert entry is not None and entry.status == "pending"
    return store, entry


def test_owner_record_says_ask_finding_the_unreadable_run_stops_instead_of_asking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FINDING (non-blocking, judged worth taking in the round).

    The queue entry cannot be read. The owner record is there and it is
    intact, and it says ``on_finish=ask`` with no result files: a complete,
    readable policy, and a safe one to act on.

    CONTRACT: when the entry cannot be read and the owner record answers,
    the run follows the owner record. Here it asks. It must not end
    ``policy_unreadable``."""
    from lh_harness import cli

    monkeypatch.setattr(cli, "FINISH_POLICY_RETRY_PAUSE_SECONDS", 0.0)
    store, entry = _store_with_entry(tmp_path)
    (tmp_path / "runs" / "queue" / f"{entry.queue_id}.json").unlink()
    policy = _resolve(
        tmp_path, store, entry, "r3w0003",
        json.dumps({"service_pid": 1, "on_finish": "ask", "result_files": []}),
    )
    assert not policy.is_unreadable, (
        f"the run ends {policy.read_error!r} although the owner record says 'ask' "
        f"(mode={policy.mode!r})"
    )
    assert policy.mode == "ask", policy


def test_owner_record_control_an_intact_entry_is_read_and_the_policy_is_end(tmp_path: Path) -> None:
    """CONTROL W2: nothing damaged, the entry is read."""
    from lh_harness import cli

    store, entry = _store_with_entry(tmp_path)
    policy = cli._resolve_finish_policy_at_worker_start(
        _Args(runs_root=str(tmp_path / "runs"), queue_id=entry.queue_id),
        tmp_path / "ws", run_dir=tmp_path / "runs" / "r3w0002",
    )
    assert not policy.read_error and policy.is_end, policy
    assert list(policy.result_files) == ["out/report.json"]


def test_owner_record_control_the_owner_record_says_end_the_run_ends_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CONTROL W4: the owner record IS a source when it says 'end'."""
    from lh_harness import cli

    monkeypatch.setattr(cli, "FINISH_POLICY_RETRY_PAUSE_SECONDS", 0.0)
    store, entry = _store_with_entry(tmp_path)
    (tmp_path / "runs" / "queue" / f"{entry.queue_id}.json").unlink()
    policy = _resolve(
        tmp_path, store, entry, "r3w0004",
        json.dumps({"service_pid": 1, "on_finish": "end", "result_files": ["out/report.json"]}),
    )
    assert not policy.read_error and policy.is_end
    assert list(policy.result_files) == ["out/report.json"]


def test_owner_record_control_a_damaged_owner_record_and_a_damaged_entry_still_end_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CONTROL W5: BOTH sources damaged, there is nothing to act on, the run
    ends ``policy_unreadable`` before round one."""
    from lh_harness import cli
    from lh_harness.launcher import _classify_failure_cause

    monkeypatch.setattr(cli, "FINISH_POLICY_RETRY_PAUSE_SECONDS", 0.0)
    store, entry = _store_with_entry(tmp_path)
    (tmp_path / "runs" / "queue" / f"{entry.queue_id}.json").unlink()
    policy = _resolve(tmp_path, store, entry, "r3w0005", "{broken")
    assert policy.is_unreadable
    assert policy.read_error.startswith(f"{POLICY_UNREADABLE}: ")
    assert _classify_failure_cause(policy.read_error) is None


def test_owner_record_control_a_damaged_entry_and_no_owner_record_ends_unreadable_before_round_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CONTROL W1: the real end-before-round-one, with its report written."""
    from lh_harness import cli

    monkeypatch.setattr(cli, "FINISH_POLICY_RETRY_PAUSE_SECONDS", 0.0)
    store, entry = _store_with_entry(tmp_path)
    (tmp_path / "runs" / "queue" / f"{entry.queue_id}.json").write_text("{not json", encoding="utf-8")
    run_dir = tmp_path / "runs" / "r3w0001"
    run_dir.mkdir()
    policy = cli._resolve_finish_policy_at_worker_start(
        _Args(runs_root=str(tmp_path / "runs"), queue_id=entry.queue_id), tmp_path / "ws", run_dir=run_dir,
    )
    assert policy.is_unreadable, policy
    log_dir = run_dir / "lh_harness"
    log_dir.mkdir()
    cli._end_run_before_first_round(log_dir, "t", policy.read_error, max_rounds=3)
    report = json.loads((log_dir / "report.json").read_text(encoding="utf-8"))
    assert report["rounds_run"] == 0
    assert report["status"] == "failed"
    assert report["failure_reason"] == policy.read_error
    assert not (run_dir / "round_01").exists()
    events = [json.loads(line) for line in
              (log_dir / "role_orchestration" / "events.jsonl").read_text(encoding="utf-8").splitlines()
              if line.strip()]
    assert [e["event"] for e in events] == ["role_harness_failed"], events


# ===========================================================================
# Finding 7 -- the ".json must parse" check is case-sensitive
# ===========================================================================


def test_f7_finding_an_uppercase_JSON_name_with_broken_content_is_invalid(tmp_path: Path) -> None:
    """CONTRACT: "a .json name must parse". The case of the suffix is not a
    documented exception."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.JSON").write_text('{"broken": ', encoding="utf-8")
    check = check_result_files(ws, ["report.JSON"])
    assert not check.ok, "a file that does not parse passed because of a capital suffix"
    assert check.reason == "result_invalid"


def test_f7_control_a_lowercase_json_name_with_broken_content_is_invalid(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.json").write_text('{"broken": ', encoding="utf-8")
    check = check_result_files(ws, ["report.json"])
    assert not check.ok and check.reason == "result_invalid"


def test_f7_control_a_lowercase_json_name_that_parses_is_ok(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.json").write_text("[1, 2]", encoding="utf-8")
    assert check_result_files(ws, ["report.json"]).ok


# ===========================================================================
# Finding 9 -- operator notes typed into the UI are drained at the top of the
# gate hook and then dropped on the "end" path
# ===========================================================================


def _state(tmp_path: Path) -> DashboardState:
    log_dir = tmp_path / "lh_harness"
    log_dir.mkdir(parents=True)
    return DashboardState(log_dir, task="t", control_enabled=True)


def _ctx(outcome: str = "completed") -> dict[str, Any]:
    return {"outcome": outcome, "reached_max": False, "round_index": 1, "rounds": []}


def _end_hook(state: DashboardState, ws: Path) -> Any:
    (ws / "out").mkdir(parents=True)
    (ws / "out" / "report.json").write_text("{}", encoding="utf-8")
    return make_human_hook(
        state, poll_interval=0.01,
        finish_policy=FinishPolicy(mode="end", result_files=("out/report.json",), workspace=str(ws)),
    )


def test_f9_finding_the_end_path_hands_a_pending_operator_note_to_nobody(tmp_path: Path) -> None:
    """CONTRACT: an operator note typed into the UI before the run ends is
    carried forward, whichever way the run ends. On the "end" path the hook
    drains the notes at its top and then builds its decision with a literal
    empty ``instructions``, so the note is taken off the bus and delivered to
    no one. It must reach the decision instead."""
    state = _state(tmp_path)
    assert state.add_injection(NOTE) is True
    decision = asyncio.run(_end_hook(state, tmp_path / "ws")(_ctx(outcome="completed")))
    assert decision["action"] == "stop" and decision["end_outcome"] == "done"
    assert NOTE in (decision.get("instructions") or ""), (
        "the operator note was drained and not delivered: "
        f"instructions={decision.get('instructions')!r}"
    )


def test_f9_finding_the_end_path_leaves_no_record_of_the_note(tmp_path: Path) -> None:
    """CONTRACT: a note that is not delivered is at least recorded. On the
    "end" path the event log says the run finished without asking and holds
    nothing about the note."""
    state = _state(tmp_path)
    state.add_injection(NOTE)
    asyncio.run(_end_hook(state, tmp_path / "ws")(_ctx(outcome="completed")))
    events = (tmp_path / "lh_harness" / "role_orchestration" / "events.jsonl").read_text(encoding="utf-8")
    assert NOTE in events, "the note is recorded nowhere on the end path"


def test_f9_control_the_ask_path_carries_the_note(tmp_path: Path) -> None:
    """CONTROL: with the default policy the hook asks, and the note IS
    delivered in the decision's instructions."""
    state = _state(tmp_path)
    assert state.add_injection(NOTE) is True
    hook = make_human_hook(state, poll_interval=0.01)  # the default policy asks

    async def _drive() -> dict[str, Any]:
        task = asyncio.ensure_future(hook(_ctx(outcome="blocked")))
        # The ask path opens an approval and WAITS for a person: be the person.
        approvals: list[dict[str, Any]] = []
        for _ in range(500):
            await asyncio.sleep(0.01)
            approvals = [a for a in state.list_approvals() if a.get("status") == "pending"]
            if approvals:
                break
        assert approvals, "control: the ask path never opened an approval"
        assert state.resolve_approval(str(approvals[0]["approval_id"]), action="stop") is True
        return await asyncio.wait_for(task, 5)

    decision = asyncio.run(_drive())
    assert decision["action"] == "stop"
    assert NOTE in (decision.get("instructions") or "")


def test_f9_control_the_end_path_ends_the_run_with_the_result_file(tmp_path: Path) -> None:
    """CONTROL: with no note pending, the "end" path ends the run done. The
    fixture around the finding is alive."""
    state = _state(tmp_path)
    decision = asyncio.run(_end_hook(state, tmp_path / "ws")(_ctx(outcome="completed")))
    assert decision["action"] == "stop" and decision["end_outcome"] == "done"
    assert state.drain_injections() == []


# ===========================================================================
# Finding 10 -- result_files that name a folder are accepted at enqueue
# ===========================================================================


@pytest.mark.parametrize("name", ["out/", "out\\", "a/b/", "./"])
def test_f10_finding_a_trailing_separator_is_refused_at_enqueue(name: str) -> None:
    """CONTRACT: ``result_files`` are FILE paths. A trailing separator can
    only name a folder, which can only ever end the run ``result_invalid``
    after the paid rounds. It must be refused at enqueue like every other
    shape error."""
    with pytest.raises(ValueError):
        validate_result_files([name])


def test_f10_control_doubled_separator_is_still_refused() -> None:
    with pytest.raises(ValueError):
        validate_result_files(["a//b"])


def test_f10_control_a_trailing_separator_fails_at_run_time(tmp_path: Path) -> None:
    """CONTROL, and it makes the finding concrete: 'out/' is REFUSED at
    enqueue (finding 10), and only the run-time check, after the paid rounds,
    turns it into a failure."""
    with pytest.raises(ValueError):
        validate_result_files(["out/"])
    ws = tmp_path / "ws"
    (ws / "out").mkdir(parents=True)
    check = check_result_files(ws, ["out/"])
    assert not check.ok and check.reason == "result_invalid"
