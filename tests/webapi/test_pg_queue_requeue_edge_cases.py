"""Postgres queue backend: the requeue's FAILURE and SILENCE edges.

easybutt0n-440, point 3 of PR 289 comment 8032404488 -- the Postgres requeue
keeps ``on_finish`` and ``result_files``, and refuses an end reason -- and the
three edges the same contract names:

* the store is NOT REACHABLE: the run ends FAILED with a clear reason, and it
  is NEVER silently downgraded to "ask";
* the entry is MISSING although a queue id was given: the run ends FAILED with
  a clear reason, not a silent "ask";
* a run started WITHOUT a queue id: it stays "ask", byte for byte as today.

The review that opened PR 289 recorded two SURVIVING mutants against the
whole suite:

* "dropped at requeue (PG)" -- the successor loses ``on_finish`` /
  ``result_files``, so a run that was told to close ITSELF falls back to
  "ask" on the retry and waits for a person;
* "store retry guard off (PG)" -- the end-reason refusal is gone from the
  Postgres store, so a run that already said "I cannot do anything more"
  gets a successor anyway.

``tests/webapi/test_pg_queue_requeue_finish_policy.py`` guards those two (and
the third line of the requeue) with a recording fake connection.  This file
guards the SILENCE edges of the SAME code path, over the SAME fake
connection, with no live Postgres anywhere:

* the store refuses the connection -- ``OperationalError`` -- so the requeue
  cannot read the entry: the successor is NOT created, and the reason is
  named instead of the run quietly asking;
* the store answers, but the entry is gone: the requeue refuses, and says
  why;
* no queue id at all: no policy is read, and the run asks -- exactly as
  before.

Every test here fails the moment the guarded behaviour of
``src/lh_harness/pg_queue.py`` / ``src/lh_harness/on_finish.py`` is removed,
and passes with it in place.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from lh_harness import pg_queue
from lh_harness.on_finish import FinishPolicy, finish_policy_for_queue_entry
from lh_harness.queue import QueueEntry


# --- hermetic: a recording fake connection ----------------------------------
#
# The same shape as the fake in test_pg_queue_requeue_finish_policy.py: the
# store is built over a connection that records every statement and keeps the
# rows it was asked to insert, so a requeue can be inspected without a live
# server.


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


class _RefusedCursor:
    """A cursor over a Postgres that is DOWN: every query raises."""

    def execute(self, sql: str, params: Any = None) -> None:
        raise RuntimeError("could not connect to server")

    def fetchone(self) -> Any:
        raise RuntimeError("could not connect to server")

    def fetchall(self) -> list[Any]:
        return []

    def close(self) -> None:
        return None


class _RefusedConn:
    """A connection over a Postgres that is DOWN."""

    def cursor(self) -> _RefusedCursor:
        return _RefusedCursor()

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


@pytest.fixture()
def fake_store() -> tuple[pg_queue.PgQueueStore, _FakeConn]:
    conn = _FakeConn()
    with patch("lh_harness.pg_queue._pg_connect", return_value=conn):
        store = pg_queue.PgQueueStore("postgresql://fake/scratch")
    return store, conn


def _failed_entry(store: pg_queue.PgQueueStore, *, on_finish: str = "end") -> QueueEntry:
    """A FAILED entry that carries a finish policy."""
    entry = store.create(
        {
            "name": "edge task",
            "task": "t",
            "workspace": "/w",
            "trio": "kimi",
            "requested_by": "ci",
            "on_finish": on_finish,
            "result_files": ["out/report.md"],
        }
    )
    store.mark_failed(entry.queue_id, "provider_quota | run failed")
    return entry


# --- (1) the store is NOT REACHABLE ------------------------------------------
#
# Guarded behaviour: a store that cannot be reached raises ``OperationalError``
# (``pg_queue.py::get``), so the requeue cannot read the entry and MUST NOT
# create a successor.  The reason is named -- it is never a silent "ask".
#
# The policy read on the same dead store carries the reason, so the run ends
# FAILED with it.


def test_the_pg_store_that_is_not_reachable_refuses_the_requeue() -> None:
    """A Postgres that is down: the requeue reads nothing and creates nothing."""
    pg = pg_queue.PgQueueStore.__new__(pg_queue.PgQueueStore)
    pg._conn = _RefusedConn()
    pg.database_url = ""

    with pytest.raises(pg_queue.OperationalError) as excinfo:
        pg.requeue("q-whatever", "provider_quota | run failed")

    # The reason is named, not swallowed.
    assert "could not read queue entry" in str(excinfo.value)
    assert "could not connect to server" in str(excinfo.value)


def test_the_pg_store_that_is_not_reachable_never_silently_asks(tmp_path) -> None:
    """A dead store must NOT degrade the finish policy to a plain "ask".

    The policy of an entry that HAS one but cannot be read carries the
    reason; the run ends FAILED with it.  A silent "ask" would hang a run
    that was told to close itself.
    """
    policy = finish_policy_for_queue_entry(
        tmp_path / "runs", "q-dead", store=_refused_store()
    )

    assert policy.read_error
    assert "could not be read" in policy.read_error
    assert "q-dead" in policy.read_error
    # NOT a plain ask: the reason is attached.
    assert policy.is_unreadable is True


def _refused_store() -> pg_queue.PgQueueStore:
    pg = pg_queue.PgQueueStore.__new__(pg_queue.PgQueueStore)
    pg._conn = _RefusedConn()
    pg.database_url = ""
    return pg


def test_the_pg_store_that_is_not_reachable_is_reported_as_failed() -> None:
    """The OperationalError says the store is down, in plain words."""
    with pytest.raises(pg_queue.OperationalError) as excinfo:
        _refused_store().get("q-dead")

    message = str(excinfo.value)
    assert "could not read queue entry" in message
    assert "q-dead" in message or "could not connect to server" in message


# --- (2) the entry is MISSING although a queue id was given ------------------
#
# Guarded behaviour: ``pg_queue.py::requeue`` returns None when the entry is
# gone (``entry = self.get(queue_id); if entry is None: return None``), so
# NO successor is created.  And the policy read of the same missing entry
# carries the reason, so the run ends FAILED with it.


def test_the_pg_requeue_of_a_missing_entry_creates_no_successor(fake_store) -> None:
    """The entry is gone: the requeue creates nothing."""
    store, conn = fake_store

    successor = store.requeue("q-gone", "provider_quota | run failed")

    assert successor is None
    assert len(conn.rows) == 0


def test_the_pg_missing_entry_never_silently_asks(tmp_path) -> None:
    """A queue id was given but the entry is gone: the run fails loudly."""
    policy = finish_policy_for_queue_entry(
        tmp_path / "runs", "q-gone", store=_empty_store()
    )

    assert policy.read_error
    assert "not found" in policy.read_error
    assert "q-gone" in policy.read_error
    assert policy.is_unreadable is True


def _empty_store() -> Any:
    class _EmptyStore:
        def get(self, queue_id: str) -> Any:
            return None

    return _EmptyStore()


# --- (3) NO QUEUE ID: byte for byte as today --------------------------------
#
# Guarded behaviour: ``on_finish.py::finish_policy_for_queue_entry`` returns
# the plain default when there is no queue id, and
# ``cli.py::_resolve_finish_policy`` does the same.  The run asks, exactly as
# it did before this task.


def test_the_pg_no_queue_id_asks_exactly_as_today(tmp_path) -> None:
    """No queue id: the default "ask" policy, with no reason attached."""
    policy = finish_policy_for_queue_entry(tmp_path / "runs", None)

    assert policy.mode == "ask"
    assert policy.result_files == ()
    assert getattr(policy, "read_error", "") == ""
    assert getattr(policy, "is_unreadable", False) is False


def test_the_worker_without_a_queue_id_asks_exactly_as_today() -> None:
    """The worker's own entry point: no queue id, the default "ask" policy."""
    from lh_harness.cli import _resolve_finish_policy

    class _Args:
        queue_id = None
        runs_root = None

    policy = _resolve_finish_policy(_Args(), "/w")

    assert policy.mode == "ask"
    assert policy.result_files == ()
    assert getattr(policy, "read_error", "") == ""


def test_the_worker_without_a_queue_id_never_reads_the_store() -> None:
    """No queue id: the store is not consulted at all.

    A store that would raise on every call is still never touched, so a
    run that was not launched from the queue is unaffected by a dead queue
    backend -- byte for byte as today.
    """

    class _ExplodingStore:
        def get(self, queue_id: str) -> Any:
            raise AssertionError("the store must not be consulted without a queue id")

    with patch(
        "lh_harness.on_finish.select_configured_queue_store",
        return_value=_ExplodingStore(),
    ):
        policy = finish_policy_for_queue_entry(
            "/runs", None, store=None, project=None
        )

    assert policy.mode == "ask"
    assert getattr(policy, "read_error", "") == ""


# --- the whole edge, in one story -------------------------------------------


def test_the_pg_requeue_edge_cases_in_one_story(fake_store, tmp_path) -> None:
    """The three edges together, over the same fake connection.

    A store that is down says so; an entry that is gone says so; a run
    without a queue id asks.  None of the three is a silent ask.
    """
    store, conn = fake_store

    # (a) The store is not reachable: the requeue creates nothing.
    with pytest.raises(pg_queue.OperationalError):
        _refused_store().requeue("q-dead", "provider_quota | run failed")

    # (b) The entry is missing although a queue id was given.
    assert store.requeue("q-gone", "provider_quota | run failed") is None
    assert len(conn.rows) == 0

    # (c) No queue id: the run asks, exactly as today.
    policy = finish_policy_for_queue_entry(tmp_path / "runs", None)
    assert policy.mode == "ask"
    assert getattr(policy, "read_error", "") == ""
