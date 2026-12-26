"""easybutt0n-176: a busy store must not cost an entry its retry.

The entry is failed first and its successor is asked for after that.  A lock that
stays busy, or a lost database, used to end the pass there, and no later pass looks
at failed entries.
"""
import asyncio

import pytest
from fastapi import HTTPException

import lh_harness.launcher as launcher_module
from lh_harness.launcher import Launcher
from tests.webapi.test_launcher_quota_backoff import (  # noqa: F401
    _config,
    _enqueue,
    _pending,
    _requeued_events,
    _Supervisor,
    env,
)
from tests.webapi.test_queue_requeue_once import store as pg_or_file  # noqa: F401


def _busy(monkeypatch, store, busy: dict) -> None:
    real = store.requeue

    def requeue(*args, **kwargs):
        if busy["on"]:
            raise HTTPException(status_code=503, detail="the queue is busy")
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "requeue", requeue)


def _tick(launcher) -> None:
    asyncio.run(launcher.tick())


def test_a_busy_store_defers_the_retry_and_a_later_pass_makes_it_once(env, monkeypatch) -> None:  # noqa: F811
    root, store, supervisor, clock, make = env
    busy = {"on": True}
    _busy(monkeypatch, store, busy)
    supervisor.fail_with = ConnectionError("provider 429 Too Many Requests")
    entries = [_enqueue(store, "one"), _enqueue(store, "two")]
    launcher = make()
    _tick(launcher)
    _tick(launcher)
    failed = [store.get(entry.queue_id) for entry in entries]
    assert [entry.status for entry in failed] == ["failed", "failed"]
    assert all(entry.skip_reasons[-1].startswith("retry owed: ") for entry in failed)
    assert all(sum(reason.startswith("retry owed: ") for reason in entry.skip_reasons) == 1 for entry in failed)
    assert not _requeued_events(root) and not _pending(store)

    busy["on"] = False
    supervisor.fail_with = None
    _tick(make())  # another launcher: the note is on the entry, not in memory
    _tick(launcher)
    for entry in entries:
        assert [e.attempt for e in store.list() if e.retry_of == entry.queue_id] == [2]
        assert store.get(entry.queue_id).skip_reasons[-1] == "owed successor settled"
    assert len(_requeued_events(root)) == 2


def test_the_note_survives_in_both_stores(pg_or_file, tmp_path) -> None:  # noqa: F811
    any_store = pg_or_file
    launcher = Launcher(_Supervisor(tmp_path / "runs"), any_store, queue_config=_config(), probe_open_pr=None)
    entry = _enqueue(any_store)
    failed = any_store.mark_failed(entry.queue_id, "executor timeout")
    launcher._owe_successor(failed, "retry owed: executor timeout", HTTPException(status_code=503))
    assert any_store.get(entry.queue_id).skip_reasons[-1] == "retry owed: executor timeout"
    launcher._settle_owed_successors(any_store.list())
    [successor] = [e for e in any_store.list() if e.retry_of == entry.queue_id]
    assert successor.status == "pending" and successor.failure_cause == "executor timeout"
    launcher._settle_owed_successors(any_store.list())
    assert len([e for e in any_store.list() if e.retry_of == entry.queue_id]) == 1


def test_a_refused_retry_is_not_owed(env, monkeypatch) -> None:  # noqa: F811
    root, store, supervisor, clock, make = env
    entry = _enqueue(store)
    failed = store.mark_failed(entry.queue_id, "executor timeout")
    monkeypatch.setattr(store, "requeue", lambda *a, **k: (_ for _ in ()).throw(ValueError("exceeded max_retries (2)")))
    make()._handle_retry(failed, "executor timeout")
    assert not any(reason.startswith("retry owed") for reason in store.get(entry.queue_id).skip_reasons)


def test_an_interrupted_run_is_recovered_by_a_later_pass(env, monkeypatch) -> None:  # noqa: F811
    root, store, supervisor, clock, make = env
    calls = []

    def reconcile(queue_store, failed_entry, **kwargs):
        calls.append(failed_entry.queue_id)
        if len(calls) == 1:
            raise HTTPException(status_code=503, detail="the queue is busy")
        return queue_store.requeue(failed_entry.queue_id, "interrupted_by_restart", name_suffix="-r1")

    monkeypatch.setattr(launcher_module, "reconcile_interrupted_run", reconcile)
    entry = _enqueue(store)
    failed = store.mark_failed(entry.queue_id, "interrupted_by_restart")
    launcher = make()
    assert launcher._recover_interrupted_run(failed, failed, {}) is None
    assert store.get(entry.queue_id).skip_reasons[-1].startswith("recovery owed: ")
    launcher._settle_owed_successors(store.list())
    launcher._settle_owed_successors(store.list())
    assert calls == [entry.queue_id] * 2
    assert [e.name for e in store.list() if e.retry_of == entry.queue_id] == ["quota task-r1"]


def test_a_double_failure_leaves_the_event_with_the_entry(env, monkeypatch) -> None:  # noqa: F811
    root, store, supervisor, clock, make = env
    entry = _enqueue(store)
    failed = store.mark_failed(entry.queue_id, "executor timeout")
    busy = {"on": True}
    _busy(monkeypatch, store, busy)
    monkeypatch.setattr(store, "update", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    with pytest.raises(OSError):
        make()._handle_retry(failed, "executor timeout")
    lines = (root / "queue" / "service_events.jsonl").read_text(encoding="utf-8").splitlines()
    assert any("queue.requeue_deferred" in line and entry.queue_id in line for line in lines)


def test_a_successor_that_was_there_is_named_as_such(env) -> None:  # noqa: F811
    root, store, supervisor, clock, make = env
    entry = _enqueue(store)
    failed = store.mark_failed(entry.queue_id, "executor timeout")
    launcher = make()
    launcher._handle_retry(failed, "executor timeout")
    launcher._handle_retry(failed, "executor timeout")
    first, second = _requeued_events(root)
    assert first["successor"] == second["successor"]
    assert "already_existed" not in first and second["already_existed"] is True


def test_a_list_from_before_another_launcher_settled_it_does_nothing(env) -> None:  # noqa: F811
    root, store, supervisor, clock, make = env
    entry = _enqueue(store)
    store.mark_failed(entry.queue_id, "executor timeout")
    store.record_skip(entry.queue_id, "retry owed: executor timeout")
    listed = store.list()
    make()._settle_owed_successors(store.list())
    make()._settle_owed_successors(listed)
    assert store.get(entry.queue_id).skip_reasons == ["retry owed: executor timeout", "owed successor settled"]
    assert len(_requeued_events(root)) == 1


def test_a_skip_is_recorded_on_a_failed_entry_in_both_stores(pg_or_file) -> None:  # noqa: F811
    entry = _enqueue(pg_or_file)
    pg_or_file.mark_failed(entry.queue_id, "executor timeout")
    pg_or_file.record_skip(entry.queue_id, "why")
    assert pg_or_file.get(entry.queue_id).skip_reasons == ["why"]

