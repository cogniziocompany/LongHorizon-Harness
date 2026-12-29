"""easybutt0n-493 slice C: every way to a NEW run asks for the lost processes first.

Review 8199601666, point 6: a retry, an owed retry of an older cause and the
``-r1`` of a service restart each started beside a living shell of the old run.
Real processes; a doubt here is a record whose start time is not the process's.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import uuid
from pathlib import Path

import pytest

from lh_harness.lost_processes import LOST_EPISODE_UNSETTLED, successor_doubt
from lh_harness.restart_recovery import reconcile_interrupted_run
from lh_harness.supervisor.service import RunSupervisor
from lh_harness.utils import episode_registry as reg
from tests.test_resume import _terminal_run
from tests.webapi.test_restart_run_recovery import _enqueue, _successors, env  # noqa: F401


@pytest.fixture
def lost_shell():
    """A living shell in its own session, like the one a killed worker leaves."""
    episode = uuid.uuid4().hex
    shell = subprocess.Popen(["/bin/sh", "-c", "sleep 60"], start_new_session=True, env={**os.environ, reg.EPISODE_ID_ENV: episode})

    def record(runs_root: Path, run_id: str, *, proven: bool) -> Path:
        role_dir = runs_root / run_id / "lh_harness" / "role_orchestration"
        reg._start_index(role_dir / "episodes")
        ticks = reg._read_process(shell.pid).start_ticks if proven else "1"
        reg._announce(role_dir / "episodes", episode)
        path = role_dir / "episodes" / f"{episode}.json"
        path.write_text(json.dumps({
            "version": 1, "run_id": run_id, "episode_id": episode, "pid": shell.pid, "pgid": shell.pid, "sid": shell.pid,
            "start_ticks": ticks, "boot_id": reg._boot_id(), "state": "open", "opened_at": "2026-12-29T00:00:00+00:00",
        }))
        with (role_dir / "events.jsonl").open("a") as handle:
            handle.write(json.dumps({"event": "role_harness_start", "episode_registry": True}) + "\n")
        return path

    record.alive = lambda: shell.poll() is None
    yield record
    if shell.poll() is None:
        os.killpg(shell.pid, signal.SIGKILL)
    shell.wait(timeout=5)


@pytest.mark.parametrize("proven", [True, False])
def test_a_retry_through_the_api_path(tmp_path: Path, monkeypatch, lost_shell, proven: bool) -> None:
    (tmp_path / "workspace").mkdir()
    supervisor = RunSupervisor(tmp_path / "runs", workspace_root=tmp_path / "workspace")
    run_id, started = "20990101T000000Z_retry", []

    def create(**kwargs):
        started.append(lost_shell.alive())
        return {"id": kwargs["run_id"], "owner": {}}

    monkeypatch.setattr(supervisor, "_create_run_once", create)
    _terminal_run(supervisor, supervisor.runs_root / run_id, run_id)
    lost_shell(supervisor.runs_root, run_id, proven=proven)
    if proven:
        supervisor.resume(run_id, mode="retry")
        assert started == [False], "the new run was started beside the lost shell"
        return
    with pytest.raises(ValueError, match=LOST_EPISODE_UNSETTLED):
        supervisor.resume(run_id, mode="retry")
    assert started == [] and lost_shell.alive()


def _failed(env):  # noqa: F811
    root, store, supervisor_, make = env
    launcher, entry = make(), _enqueue(store)
    asyncio.run(launcher.tick())
    launched = store.get(entry.queue_id)
    supervisor_.kill(launched.run_id, owner_pid=999_999, started_at=1.0)
    return root, store, supervisor_, launcher, launched


@pytest.mark.parametrize("proven", [True, False])
def test_the_r1_of_a_service_restart(env, lost_shell, proven: bool) -> None:  # noqa: F811
    root, store, supervisor_, launcher, launched = _failed(env)
    lost_shell(root, launched.run_id, proven=proven)
    launched.status = "failed"
    store.update(launched)
    made = reconcile_interrupted_run(
        store, launched, runs_root=root, epoch=launcher._service_epoch,
        status=supervisor_.status(launched.run_id), owner=supervisor_.owner(launched.run_id),
    )
    assert lost_shell.alive() is (not proven)
    assert len(_successors(store, launched.queue_id)) == (1 if proven else 0)
    if not proven:
        entry = store.get(launched.queue_id)
        assert made is None and entry.needs_review and LOST_EPISODE_UNSETTLED in entry.reason


@pytest.mark.parametrize("proven", [True, False])
def test_an_owed_retry_with_an_older_cause(env, lost_shell, proven: bool) -> None:  # noqa: F811
    root, store, _, launcher, launched = _failed(env)
    lost_shell(root, launched.run_id, proven=proven)
    launched.status = "failed"
    launched.skip_reasons = ["retry owed: executor timeout"]
    store.update(launched)
    for _ in range(3):
        launcher._settle_owed_successors(store.list())
    assert lost_shell.alive() is (not proven)
    assert len(_successors(store, launched.queue_id)) == (1 if proven else 0)
    if not proven:
        assert any(LOST_EPISODE_UNSETTLED in reason for reason in store.get(launched.queue_id).skip_reasons)


def test_a_living_or_unknown_worker_keeps_its_processes(tmp_path: Path, lost_shell) -> None:
    lost_shell(tmp_path, "run", proven=True)
    assert "still alive" in successor_doubt(tmp_path, "run", worker_alive=True)
    assert "still alive" in successor_doubt(None, "run", worker_alive=True)
    assert "not known" in successor_doubt(tmp_path, "run", worker_alive=None)
    worker = subprocess.Popen(["/bin/sh", "-c", "sleep 60; :", "lh_harness", "--run-id=run"])
    try:
        assert "still alive" in successor_doubt(tmp_path, "run")
    finally:
        worker.kill()
        worker.wait()
    assert lost_shell.alive()


@pytest.mark.parametrize("error, doubt", [(PermissionError, True), (FileNotFoundError, False), (ProcessLookupError, False)])
def test_an_unreadable_process_is_a_doubt_and_an_ended_one_is_not(tmp_path: Path, lost_shell, monkeypatch, error, doubt: bool) -> None:
    lost_shell(tmp_path, "run", proven=True)
    real = Path.read_bytes

    def read_bytes(self):
        if self.name == "cmdline":
            raise error("no")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    assert bool(successor_doubt(tmp_path, "run")) is doubt and lost_shell.alive() is doubt


def test_an_owed_retry_waits_when_nobody_knows_whether_the_worker_lives(env, lost_shell, monkeypatch) -> None:  # noqa: F811
    root, store, supervisor_, launcher, launched = _failed(env)
    lost_shell(root, launched.run_id, proven=True)
    launched.status = "failed"
    launched.skip_reasons = ["retry owed: executor timeout"]
    store.update(launched)

    def unknown(run_id):
        raise OSError("owner record not readable")

    monkeypatch.setattr(supervisor_, "_is_alive", unknown, raising=False)
    launcher._settle_owed_successors(store.list())
    assert lost_shell.alive() and not _successors(store, launched.queue_id)
    assert any("not known" in reason for reason in store.get(launched.queue_id).skip_reasons)


@pytest.mark.parametrize("run_id", ["..", "a/b", "../x"])
def test_a_run_id_never_leaves_the_runs_root(tmp_path: Path, run_id: str) -> None:
    assert LOST_EPISODE_UNSETTLED in successor_doubt(tmp_path, run_id)


def test_what_can_not_be_answered_is_a_doubt(tmp_path: Path, monkeypatch) -> None:
    import lh_harness.lost_processes as lost

    monkeypatch.setattr(lost, "settle_lost_processes", lambda *a: 1 / 0)
    assert "ZeroDivisionError" in successor_doubt(tmp_path, "run")
    assert successor_doubt(None, "run") == "" and successor_doubt(tmp_path, None) == ""
