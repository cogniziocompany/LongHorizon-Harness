"""Postgres queue backend: the requeue keeps the finish policy and refuses an end.

easybutt0n-440, point 3 of PR 289 comment 8032404488: the Postgres requeue
keeps ``on_finish`` and ``result_files``, and refuses an end reason.

The review that opened PR 289 recorded two SURVIVING mutants against the
whole suite:

* "dropped at requeue (PG)" -- the successor loses ``on_finish`` /
  ``result_files``, so a run that was told to close ITSELF falls back to
  "ask" on the retry and waits for a person;
* "store retry guard off (PG)" -- the end-reason refusal is gone from the
  Postgres store, so a run that already said "I cannot do anything more"
  gets a successor anyway.

Those two survived because the live-Postgres requeue tests in
``test_pg_queue.py`` are SKIPPED without ``LH_HARNESS_DB_URL`` (they need a
live server), and because ``test_pg_store_requeue_preserves_fields`` only
checks the column order and the cast -- not the two columns themselves.

So the guard here is HERMETIC: a recording fake connection, in the same style
as ``test_pg_queue_retry_columns.py``.  Every test below fails the moment
the guarded line of ``src/lh_harness/pg_queue.py`` is removed, and passes
with it in place.

Guarded lines (in ``PgQueueStore.requeue``):

* ``on_finish=entry.on_finish,``            -- preserves the finish policy
* ``result_files=list(entry.result_files),`` -- preserves the result files
* the ``raise ValueError(...)`` of the end-reason refusal -- refuses a retry
  of a run that ended WITHOUT asking
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest

from lh_harness import pg_queue
from lh_harness.queue import QueueEntry

# The two policy values the successor must carry over unchanged.
END_POLICY = "end"
END_RESULT_FILES = ["out/report.md", "out/summary.json"]


# --- hermetic: a recording fake connection ----------------------------------
#
# The same shape as the fake in test_pg_queue_retry_columns.py: the store is
# built over a connection that records every statement and keeps the rows it
# was asked to insert, so a requeue can be inspected without a live server.


class _FakeCursor:
    def __init__(self, conn: "_FakeConn") -> None:
        self.conn = conn
        self._result: list[tuple[Any, ...]] = []

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.statements.append((sql, params))
        text = " ".join(sql.split())
        cols = pg_queue._QUEUE_COLUMNS
        if text.startswith("INSERT INTO harness.queue ("):
            row = tuple(params)
            self.conn.rows[row[0]] = row
            self._result = []
        elif text.startswith("UPDATE harness.queue SET"):
            row = tuple(params[: len(cols)])
            self.conn.rows[params[-1]] = row
            self._result = []
        elif text.startswith("SELECT") and "FROM harness.queue WHERE queue_id" in text:
            row = self.conn.rows.get(params[0])
            self._result = [row] if row else []
        elif text.startswith("SELECT") and "FROM harness.queue" in text and "WHERE" not in text:
            self._result = list(self.conn.rows.values())
        else:
            self._result = []

    def fetchone(self) -> Any:
        return self._result[0] if self._result else None

    def fetchall(self) -> list[Any]:
        return list(self._result)

    def close(self) -> None:
        self.conn.closed_cursors += 1


class _FakeConn:
    def __init__(self) -> None:
        self.statements: list[tuple[str, Any]] = []
        self.rows: dict[str, tuple[Any, ...]] = {}
        self.commits = 0
        self.rollbacks = 0
        self.closed_cursors = 0

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        return None


@pytest.fixture()
def fake_store() -> tuple[pg_queue.PgQueueStore, _FakeConn]:
    conn = _FakeConn()
    with patch("lh_harness.pg_queue._pg_connect", return_value=conn):
        store = pg_queue.PgQueueStore("postgresql://fake/scratch")
    return store, conn


def _row_of(conn: _FakeConn, queue_id: str) -> dict[str, Any]:
    return dict(zip(pg_queue._QUEUE_COLUMNS, conn.rows[queue_id]))


def _failed_entry_with_policy(
    store: pg_queue.PgQueueStore,
    *,
    on_finish: str = END_POLICY,
    result_files: list[str] | None = None,
) -> QueueEntry:
    """A FAILED entry that carries a finish policy."""
    entry = store.create(
        {
            "name": "finish policy task",
            "task": "t",
            "workspace": "/w",
            "trio": "kimi",
            "requested_by": "ci",
            "on_finish": on_finish,
            "result_files": list(result_files if result_files is not None else END_RESULT_FILES),
        }
    )
    store.mark_failed(entry.queue_id, "provider_quota | run failed")
    return entry


# --- (a) the requeue preserves on_finish ------------------------------------
#
# Guarded line: `on_finish=entry.on_finish,`
#
# The successor must carry the ORIGINAL entry's finish policy.  When the
# guarded line is removed, QueueEntry's own default ("ask") takes its place
# and the successor silently waits for a person.


def test_the_pg_requeue_keeps_the_on_finish_of_the_original_entry(fake_store) -> None:
    store, conn = fake_store
    original = _failed_entry_with_policy(store, on_finish=END_POLICY)

    successor = store.requeue(original.queue_id, "provider_quota")

    assert successor is not None
    assert successor.on_finish == END_POLICY
    # The column that was written, not only the object in memory.
    assert _row_of(conn, successor.queue_id)["on_finish"] == END_POLICY
    # And it reads back the same way through the store.
    read = store.get(successor.queue_id)
    assert read is not None
    assert read.on_finish == END_POLICY


def test_the_pg_requeue_does_not_fall_back_to_ask(fake_store) -> None:
    """The successor of an "end" entry must not become an "ask" entry."""
    store, conn = fake_store
    original = _failed_entry_with_policy(store, on_finish=END_POLICY)

    successor = store.requeue(original.queue_id, "provider_quota")

    assert successor is not None
    assert successor.on_finish != "ask"
    assert _row_of(conn, successor.queue_id)["on_finish"] != "ask"


def test_the_pg_requeue_keeps_an_ask_entry_an_ask_entry(fake_store) -> None:
    """The other direction: an "ask" entry must stay "ask" on the retry."""
    store, conn = fake_store
    original = store.create(
        {
            "name": "plain task",
            "task": "t",
            "workspace": "/w",
            "trio": "kimi",
            "requested_by": "ci",
        }
    )
    store.mark_failed(original.queue_id, "provider_quota | run failed")

    successor = store.requeue(original.queue_id, "provider_quota")

    assert successor is not None
    assert successor.on_finish == "ask"
    assert _row_of(conn, successor.queue_id)["on_finish"] == "ask"


# --- (b) the requeue preserves result_files ---------------------------------
#
# Guarded line: `result_files=list(entry.result_files),`
#
# A run with on_finish="end" MUST produce the files it named.  When the
# guarded line is removed, the successor carries an empty list and the retry
# can never satisfy its own end condition.


def test_the_pg_requeue_keeps_the_result_files_of_the_original_entry(fake_store) -> None:
    store, conn = fake_store
    original = _failed_entry_with_policy(store)

    successor = store.requeue(original.queue_id, "provider_quota")

    assert successor is not None
    assert list(successor.result_files) == END_RESULT_FILES
    # The JSONB column that was written, not only the object in memory.
    stored = _row_of(conn, successor.queue_id)["result_files"]
    assert json.loads(stored) == END_RESULT_FILES
    # And it reads back the same way through the store.
    read = store.get(successor.queue_id)
    assert read is not None
    assert list(read.result_files) == END_RESULT_FILES


def test_the_pg_requeue_does_not_lose_the_result_files(fake_store) -> None:
    """The successor must not come back with an empty result-file list."""
    store, conn = fake_store
    original = _failed_entry_with_policy(store)

    successor = store.requeue(original.queue_id, "provider_quota")

    assert successor is not None
    assert list(successor.result_files) != []
    stored = _row_of(conn, successor.queue_id)["result_files"]
    assert json.loads(stored) != []


def test_the_pg_requeue_keeps_the_result_files_of_an_ask_entry(fake_store) -> None:
    """An "ask" entry with no result files must not gain any on the retry."""
    store, conn = fake_store
    original = store.create(
        {
            "name": "plain task",
            "task": "t",
            "workspace": "/w",
            "trio": "kimi",
            "requested_by": "ci",
        }
    )
    store.mark_failed(original.queue_id, "provider_quota | run failed")

    successor = store.requeue(original.queue_id, "provider_quota")

    assert successor is not None
    assert list(successor.result_files) == []


# --- (c) the requeue refuses an end reason ----------------------------------
#
# Guarded lines: the `raise ValueError(...)` of the end-reason refusal.
#
# A run that ended WITHOUT asking and did not succeed is never retried.  The
# end reason is looked for in EACH pipe-separated part of the reason text.


@pytest.mark.parametrize(
    "cause",
    [
        "result_missing",
        "result_invalid",
        "max_rounds",
        "needs_input",
        "needs_human",
        "repeated_failure",
    ],
)
def test_the_pg_requeue_refuses_each_end_reason(fake_store, cause: str) -> None:
    store, conn = fake_store
    original = _failed_entry_with_policy(store)

    with pytest.raises(ValueError) as excinfo:
        store.requeue(original.queue_id, cause)

    assert "not retryable" in str(excinfo.value)
    assert cause in str(excinfo.value)
    # No successor was created.
    assert len(conn.rows) == 1


@pytest.mark.parametrize(
    "cause",
    [
        "max_rounds | max_rounds | NO_OUTPUT_STALL | run failed",
        "abort | result_missing | run failed",
        "run failed: result_invalid: rate_limit_429.json",
        "provider_quota | needs_human | run failed",
    ],
)
def test_the_pg_requeue_refuses_an_end_reason_in_any_part_of_the_text(
    fake_store, cause: str
) -> None:
    """The end reason is looked for in EVERY pipe-separated part."""
    store, conn = fake_store
    original = _failed_entry_with_policy(store)

    with pytest.raises(ValueError, match="not retryable"):
        store.requeue(original.queue_id, cause)

    assert len(conn.rows) == 1


def test_the_pg_requeue_refuses_an_end_reason_even_without_a_policy(fake_store) -> None:
    """The refusal does not depend on the entry carrying a finish policy."""
    store, conn = fake_store
    original = store.create(
        {
            "name": "plain task",
            "task": "t",
            "workspace": "/w",
            "trio": "kimi",
            "requested_by": "ci",
        }
    )
    store.mark_failed(original.queue_id, "provider_quota | run failed")

    with pytest.raises(ValueError, match="not retryable"):
        store.requeue(original.queue_id, "max_rounds | run failed")

    assert len(conn.rows) == 1


def test_the_pg_requeue_still_retries_a_failure_that_is_not_an_end_reason(
    fake_store,
) -> None:
    """The refusal is narrow: an ordinary failure IS retried."""
    store, conn = fake_store
    original = _failed_entry_with_policy(store)

    successor = store.requeue(original.queue_id, "provider_quota | run failed")

    assert successor is not None
    assert len(conn.rows) == 2


def test_the_pg_requeue_refuses_a_reason_bearing_file_name_too(fake_store) -> None:
    """A file name that reads like an end reason does NOT make it retryable.

    The text is split on the pipe sign and each part on the colon, so EVERY
    segment of EVERY part is a candidate -- including the bare
    ``result_missing`` in front of a file name.  A run that says
    "result_missing: rate_limit_429.json" DID say it could not produce its
    result, so it is refused, exactly like the file store refuses it.
    """
    store, conn = fake_store
    original = _failed_entry_with_policy(store)

    with pytest.raises(ValueError, match="not retryable"):
        store.requeue(
            original.queue_id, "result_missing: rate_limit_429.json | run failed"
        )

    assert len(conn.rows) == 1


def test_the_pg_requeue_agrees_with_the_file_store_about_the_end_reason() -> None:
    """The two stores cannot disagree about what an end reason is.

    ``queue.py::_end_reason_word`` and ``pg_queue.py::_pg_end_reason_word``
    are the same rule; this pins that, so the two stores cannot drift.
    """
    from lh_harness.queue import _end_reason_word

    texts = [
        "result_missing",
        "max_rounds | max_rounds | NO_OUTPUT_STALL | run failed",
        "run failed: result_invalid: rate_limit_429.json",
        "provider_quota | run failed",
        "",
    ]
    for text in texts:
        assert pg_queue._pg_end_reason_word(text) == _end_reason_word(text), text


# --- the three policy values together --------------------------------------


def test_the_pg_requeue_carries_the_whole_finish_policy(fake_store) -> None:
    """Policy AND result files AND the refusal, in one story.

    A run told to close itself, that failed for an ordinary reason, is
    retried with its policy and its result files; a run that ended WITHOUT
    asking is not retried at all.
    """
    store, conn = fake_store
    original = _failed_entry_with_policy(store)

    successor = store.requeue(original.queue_id, "provider_quota | run failed")
    assert successor is not None
    assert successor.on_finish == END_POLICY
    assert list(successor.result_files) == END_RESULT_FILES

    store.mark_failed(successor.queue_id, "max_rounds | run failed")
    with pytest.raises(ValueError, match="not retryable"):
        store.requeue(successor.queue_id, "max_rounds | run failed")

    # The original and the first successor; the refused retry added nothing.
    assert len(conn.rows) == 2
