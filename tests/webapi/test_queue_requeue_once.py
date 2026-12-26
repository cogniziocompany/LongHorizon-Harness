"""easybutt0n-176: one failed entry has at most ONE live successor, in both stores."""
import os
import threading
from pathlib import Path

import pytest

from lh_harness.queue import DuplicateQueueEntryError, PgQueueStore, QueueStore

BODY = {
    "name": "once", "task": "t", "workspace": "/w", "trio": "kimi", "max_rounds": 3, "requested_by": "ci",
    "requester": {"kind": "ai", "name": "a", "host": "h", "agent": "claude", "session_id": "s", "cwd": "/w"},
}


@pytest.fixture(params=["file", "postgres"])
def store(request, tmp_path: Path):
    if request.param == "file":
        return QueueStore(tmp_path / "runs")
    url = os.environ.get("LH_HARNESS_DB_URL")
    if not url:
        pytest.skip("LH_HARNESS_DB_URL not set; Postgres backend unavailable")
    if url.split("?")[0].rstrip("/").endswith("/lh_harness"):
        pytest.skip("LH_HARNESS_DB_URL names the production database lh_harness")
    pg = PgQueueStore(url)
    with pg._txn() as txn:  # noqa: SLF001 - test-only reset of a scratch database
        txn.execute("TRUNCATE harness.queue_events, harness.queue")
    return pg


def _failed(store):
    entry = store.create(dict(BODY))
    store.mark_failed(entry.queue_id, "executor timeout")
    return entry.queue_id


def test_requeue_at_the_same_moment_makes_one_successor(store) -> None:
    # A store per caller: threads of ONE Postgres store take turns on its
    # connection anyway, and would hide a missing lock on the server.
    callers = [PgQueueStore(store.database_url) for _ in range(4)] if isinstance(store, PgQueueStore) else [store] * 4
    for _ in range(8):
        queue_id = _failed(store)
        barrier, got = threading.Barrier(4), []

        def ask(caller):
            barrier.wait(5)
            got.append(caller.requeue(queue_id, "executor timeout").queue_id)

        threads = [threading.Thread(target=ask, args=(caller,)) for caller in callers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        assert len(got) == 4 and len(set(got)) == 1
        live = [e.queue_id for e in store.list() if e.retry_of == queue_id]
        assert live == [got[0]]
        store.mark_done(got[0])


def test_requeue_again_returns_the_live_successor(store) -> None:
    queue_id = _failed(store)
    first = store.requeue(queue_id, "executor timeout")
    store.mark_launched(first.queue_id, "run-1")
    assert store.requeue(queue_id, "executor timeout").queue_id == first.queue_id


def test_requeue_again_returns_a_blocked_successor_too(store) -> None:
    """Blocked is the third live status, next to pending and launched."""
    queue_id = _failed(store)
    first = store.requeue(queue_id, "executor timeout")
    assert store.record_block(first.queue_id).status == "blocked"
    assert store.requeue(queue_id, "executor timeout").queue_id == first.queue_id


def test_requeue_after_the_successor_ended_makes_a_new_one(store) -> None:
    queue_id = _failed(store)
    first = store.requeue(queue_id, "executor timeout")
    store.mark_failed(first.queue_id, "executor timeout")
    assert store.requeue(queue_id, "executor timeout").queue_id != first.queue_id


def test_create_with_the_name_of_a_live_entry_names_that_entry(store) -> None:
    """The refusal is the caller's 409 in both stores, not a crash while building it."""
    first = store.create(dict(BODY))
    with pytest.raises(DuplicateQueueEntryError) as refused:
        store.create(dict(BODY))
    assert first.queue_id in str(refused.value)
