"""easybutt0n-493 (slice B2): the queue option ``on_lost_executor``.

The worker side exists since PR 332 (``HarnessConfig.on_lost_executor``, the
CLI's ``--on-lost-executor``).  This file covers the QUEUE side of it: the
option can be set when a task is QUEUED, so the value reaches the worker on
the first start, on every resume and on every retry.

Contract:

* ``"continue"`` is the default (and the value an omitted field takes);
  ``"ask"`` is the only other value; the two come from
  ``ON_LOST_EXECUTOR_CHOICES`` in ``src/lh_harness/types.py`` -- no second
  list may exist.
* Any other value is refused at enqueue with 422 naming BOTH allowed values.
* Unlike ``on_finish = "end"`` the field needs NO caller permission:
  asking is the STRICTER way, so nobody may gate it away.
* The FILE store keeps it; an old entry WITHOUT the key reads back as
  ``"continue"``; a retry and a requeue carry it over.

q1: enqueue "ask" over HTTP and over the MCP tool: stored and read back;
    the default is "continue"; a third value gives 422 naming both values.
q2: file store: an entry without the key reads as continue; a retry and a
    requeue keep ask.
q3: PostgreSQL store (in the way
    tests/webapi/test_pg_queue_requeue_finish_policy.py drives it -- hermetic,
    a recording fake connection over ``_pg_connect``): a row written before
    the column reads as continue; an insert stores the value; a retry and a
    requeue keep ask.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from lh_harness import pg_queue
from lh_harness.mcp_tools import dispatch
from lh_harness.queue import QueueStore
from lh_harness.types import ON_LOST_EXECUTOR_CHOICES
from lh_harness.webapi.server import create_app


def _client(tmp_path: Path) -> TestClient:
    root = tmp_path / "runs"
    root.mkdir(parents=True, exist_ok=True)
    # TestClient sends Host: testserver; bind_host must agree or the loopback
    # host check rejects every request.
    return TestClient(
        create_app(runs_root=root, auth_token="secret", bind_host="testserver")
    )


def _store(tmp_path: Path) -> QueueStore:
    root = tmp_path / "runs"
    root.mkdir(parents=True, exist_ok=True)
    return QueueStore(root)


def _body(**extra: Any) -> dict[str, Any]:
    """A minimal enqueue body (the autouse conftest runs legacy mode, so no
    requester block is required)."""
    body: dict[str, Any] = {
        "name": "t",
        "task": "do the thing",
        "workspace": "/tmp/eb493-ws",
        "trio": "kimi",
        "requested_by": "test-caller",
    }
    body.update(extra)
    return body


def _fail_and_requeue(store: QueueStore, queue_id: str) -> Any:
    """Fail an entry and ask the store for its successor (the retry)."""
    store.mark_failed(queue_id, "provider stall")
    return store.requeue(queue_id, "provider stall")


# ---------------------------------------------------------------------------
# q1: enqueue over HTTP and over the MCP tool
# ---------------------------------------------------------------------------


def test_q1_http_enqueue_ask_is_stored_and_read_back(tmp_path: Path) -> None:
    """HTTP: "ask" is accepted, stored, and read back from the entry."""
    client = _client(tmp_path)
    resp = client.post(
        "/api/queue",
        json=_body(name="q1-http-ask", on_lost_executor="ask"),
        headers={"Authorization": "Bearer secret"},
    )
    assert resp.status_code == 200, resp.text
    entry = _store(tmp_path).get(resp.json()["queue_id"])
    assert entry is not None
    assert entry.on_lost_executor == "ask"


def test_q1_http_enqueue_defaults_to_continue(tmp_path: Path) -> None:
    """HTTP: an omitted field reads back as "continue", the default."""
    client = _client(tmp_path)
    resp = client.post(
        "/api/queue",
        json=_body(name="q1-http-default"),
        headers={"Authorization": "Bearer secret"},
    )
    assert resp.status_code == 200, resp.text
    entry = _store(tmp_path).get(resp.json()["queue_id"])
    assert entry is not None
    assert entry.on_lost_executor == "continue"


def test_q1_http_third_value_is_422_naming_both_values(tmp_path: Path) -> None:
    """HTTP: a third value is refused with 422 naming the allowed values."""
    client = _client(tmp_path)
    resp = client.post(
        "/api/queue",
        json=_body(name="q1-http-bad", on_lost_executor="abort"),
        headers={"Authorization": "Bearer secret"},
    )
    assert resp.status_code == 422, resp.text
    detail = resp.json().get("detail", "")
    assert "continue" in detail
    assert "ask" in detail
    # Nothing was stored for the refused value.
    store = _store(tmp_path)
    assert all(e.name != "q1-http-bad" for e in store.list())


def test_q1_mcp_tool_enqueue_ask_is_stored_and_read_back(tmp_path: Path) -> None:
    """MCP: the same field through ``harness_enqueue_task`` is stored."""
    store = _store(tmp_path)
    out = dispatch(
        "harness_enqueue_task",
        dict(_body(name="q1-mcp-ask", on_lost_executor="ask")),
        queue_store=store,
        registry=None,
        supervisor=None,
        auth_token=None,
        request_token=None,
    )
    assert out.get("ok"), out
    entry = store.get(out["queue_id"])
    assert entry is not None
    assert entry.on_lost_executor == "ask"


def test_q1_mcp_tool_default_is_continue_and_third_value_is_refused(
    tmp_path: Path,
) -> None:
    """MCP: the default is "continue"; a third value is a 422 naming both."""
    store = _store(tmp_path)
    out = dispatch(
        "harness_enqueue_task",
        dict(_body(name="q1-mcp-default")),
        queue_store=store,
        registry=None,
        supervisor=None,
        auth_token=None,
        request_token=None,
    )
    assert out.get("ok"), out
    assert store.get(out["queue_id"]).on_lost_executor == "continue"

    refused = dispatch(
        "harness_enqueue_task",
        dict(_body(name="q1-mcp-bad", on_lost_executor="abort")),
        queue_store=store,
        registry=None,
        supervisor=None,
        auth_token=None,
        request_token=None,
    )
    assert refused.get("code") == 422, refused
    error = str(refused.get("error"))
    assert "continue" in error
    assert "ask" in error


def test_q1_the_allowed_values_come_from_the_one_list() -> None:
    """The store's allowed values are ``ON_LOST_EXECUTOR_CHOICES`` themselves."""
    from lh_harness import queue as queue_module

    assert queue_module.ON_LOST_EXECUTOR_CHOICES == ON_LOST_EXECUTOR_CHOICES
    assert set(ON_LOST_EXECUTOR_CHOICES) == {"continue", "ask"}


# ---------------------------------------------------------------------------
# q2: the file store
# ---------------------------------------------------------------------------


def test_q2_a_file_store_entry_without_the_key_reads_as_continue(
    tmp_path: Path,
) -> None:
    """An old entry (JSON written before the field existed) reads back as
    "continue" -- the legacy behavior, never an error."""
    root = tmp_path / "runs"
    entry_dir = root / "queue"
    entry_dir.mkdir(parents=True)
    data = {
        "queue_id": "q-legacy00000001",
        "name": "q2-legacy",
        "task": "do the thing",
        "workspace": "/tmp/eb493-ws",
        "max_rounds": 5,
        "trio": "kimi",
        "priority": 0,
        "requested_by": "test-caller",
        "status": "pending",
        "created_at": 1.0,
        "updated_at": 1.0,
        "launched_at": None,
        "last_checked_at": None,
        "attempt": 1,
        # No "on_lost_executor" key: the entry predates the field.
    }
    (entry_dir / "q-legacy00000001.json").write_text(
        json.dumps(data, indent=2), encoding="utf-8"
    )

    entry = _store(tmp_path).get("q-legacy00000001")

    assert entry is not None
    assert entry.on_lost_executor == "continue"


def test_q2_a_file_store_entry_keeps_ask_round_trip(tmp_path: Path) -> None:
    """The file store persists the value: write "ask", read "ask"."""
    store = _store(tmp_path)
    entry = store.create(_body(name="q2-roundtrip", on_lost_executor="ask"))

    found = store.get(entry.queue_id)

    assert found is not None
    assert found.on_lost_executor == "ask"
    # The JSON on disk carries the key, so a later reader sees it too.
    raw = (tmp_path / "runs" / "queue" / f"{entry.queue_id}.json").read_text(
        encoding="utf-8"
    )
    assert json.loads(raw)["on_lost_executor"] == "ask"


def test_q2_a_retry_keeps_ask(tmp_path: Path) -> None:
    """A retry (successor) of an "ask" entry keeps "ask"."""
    store = _store(tmp_path)
    original = store.create(_body(name="q2-retry", on_lost_executor="ask"))
    successor = _fail_and_requeue(store, original.queue_id)

    assert successor is not None
    assert successor.on_lost_executor == "ask"


def test_q2_a_requeue_keeps_ask(tmp_path: Path) -> None:
    """Every requeue of an "ask" entry keeps "ask" -- including past the
    first retry, so the value survives the whole retry chain."""
    store = _store(tmp_path)
    original = store.create(_body(name="q2-requeue", on_lost_executor="ask"))
    first = _fail_and_requeue(store, original.queue_id)
    second = _fail_and_requeue(store, first.queue_id)

    assert first is not None
    assert first.on_lost_executor == "ask"
    assert second is not None
    assert second.on_lost_executor == "ask"


# ---------------------------------------------------------------------------
# q3: the PostgreSQL store
# ---------------------------------------------------------------------------
#
# In the way tests/webapi/test_pg_queue_requeue_finish_policy.py drives the
# PG store: HERMETIC, a recording fake connection over ``_pg_connect`` (the
# live-server PG tests skip without ``LH_HARNESS_DB_URL``, and this pattern
# is the repo's guard for exactly that gap).  Every test below fails the
# moment the guarded line of ``src/lh_harness/pg_queue.py`` is removed, and
# passes with it in place:
#
# * the ``ADD COLUMN IF NOT EXISTS on_lost_executor`` migration statement;
# * the ``on_lost_executor`` value in ``_entry_values`` (insert);
# * ``on_lost_executor=entry.on_lost_executor,`` in ``requeue``.
#
# A row written before the column carries NULL where the column would sit;
# the store must read that back as "continue", exactly like the file store
# reads an old entry without the key.


class _FakeCursor:
    def __init__(self, conn: "_FakeConn") -> None:
        self.conn = conn
        self._result: list[Any] = []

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
def pg_fake_store() -> tuple[pg_queue.PgQueueStore, _FakeConn]:
    conn = _FakeConn()
    with patch("lh_harness.pg_queue._pg_connect", return_value=conn):
        store = pg_queue.PgQueueStore("postgresql://fake/scratch")
    return store, conn


def _pg_body(**extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "t",
        "task": "do the thing",
        "workspace": "/tmp/eb493-ws",
        "trio": "kimi",
        "requested_by": "test-caller",
    }
    body.update(extra)
    return body


def _store_columns() -> tuple[str, ...]:
    """The column list the store EFFECTIVELY uses on the fake connection.

    The fake connection answers the store's ``information_schema`` probe
    with nothing, so the store's effective column list (``store._cols``)
    is the full list WITHOUT the digest column.  Rows handed to or read
    from the fake must carry exactly that shape, position for position.
    """
    return tuple(c for c in pg_queue._QUEUE_COLUMNS if c != "arg_digest")


def _row_dict(conn: _FakeConn, row: tuple[Any, ...]) -> dict[str, Any]:
    """A stored row keyed by the column list the store reads it with."""
    return dict(zip(_store_columns(), row))


def _legacy_pg_row(queue_id: str) -> tuple[Any, ...]:
    """A row written BEFORE the column existed: NULL where it would sit.

    A SQL row of an old schema still occupies the position a later column
    takes, with NULL in it (SELECT lists columns by position), so the tuple
    carries ``None`` there -- the store must read that back as "continue".
    """
    from lh_harness.queue import DEFAULT_GTM_MANAGER, DEFAULT_ON_FINISH

    cols = pg_queue._QUEUE_COLUMNS
    values: dict[str, Any] = {
        "queue_id": queue_id,
        "name": "q3-legacy",
        "task": "do the thing",
        "workspace": "/tmp/eb493-ws",
        "max_rounds": 5,
        "trio": "kimi",
        "priority": 0,
        "requested_by": "test-caller",
        "branch": None,
        "continue_branch": False,
        "base_check": None,
        "status": "pending",
        "run_id": None,
        "reason": None,
        "skip_reasons": "[]",
        "created_at": 1.0,
        "updated_at": 1.0,
        "launched_at": None,
        "last_checked_at": None,
        "dedup_key": None,
        "retry_of": None,
        "attempt": 1,
        "failure_cause": None,
        "not_before": None,
        "wait_reason": None,
        "time_limit_minutes": None,
        "model": None,
        "roles": None,
        "gtm_manager": DEFAULT_GTM_MANAGER,
        "interrupted_run": None,
        "successor": None,
        "needs_review": False,
        "work_origin": None,
        "on_finish": DEFAULT_ON_FINISH,
        "result_files": None,
        "on_lost_executor": None,  # SQL NULL: the row predates the column
        "requested_by_claimed": None,
        "arg_digest": None,
    }
    return tuple(values[column] for column in cols)


def _fail_and_requeue_pg(store: pg_queue.PgQueueStore, queue_id: str) -> Any:
    """Fail an entry and ask the store for its successor (the retry)."""
    store.mark_failed(queue_id, "provider stall")
    return store.requeue(queue_id, "provider stall")


def test_q3_the_migration_adds_the_column_if_not_exists(pg_fake_store) -> None:
    """The migration statement exists and uses ADD COLUMN IF NOT EXISTS --
    exactly the on_finish column's pattern."""
    store, conn = pg_fake_store
    # One normalized line per ALTER statement the store ran on connect.
    migrate_sql = " | ".join(
        " ".join(sql.split()) for sql, _ in conn.statements if "ALTER TABLE" in sql
    )
    assert "ADD COLUMN IF NOT EXISTS on_lost_executor" in migrate_sql, (
        "the store's migration adds no on_lost_executor column with "
        "ADD COLUMN IF NOT EXISTS: " + migrate_sql
    )


def test_q3_a_pg_row_without_the_column_reads_as_continue(pg_fake_store) -> None:
    """A row written before the column (NULL there) reads back as
    "continue" -- the legacy behavior, never an error and never "ask"."""
    store, conn = pg_fake_store
    conn.rows["q-legacypg000001"] = _legacy_pg_row("q-legacypg000001")

    entry = store.get("q-legacypg000001")

    assert entry is not None
    assert entry.on_lost_executor == "continue"


def test_q3_a_pg_insert_stores_ask(pg_fake_store) -> None:
    """The INSERT carries the value: write "ask", the stored row holds
    "ask", and the store reads it back."""
    store, conn = pg_fake_store
    entry = store.create(_pg_body(name="q3-insert", on_lost_executor="ask"))

    stored = _row_dict(conn, conn.rows[entry.queue_id])
    assert stored["on_lost_executor"] == "ask"
    read = store.get(entry.queue_id)
    assert read is not None
    assert read.on_lost_executor == "ask"


def test_q3_a_pg_insert_defaults_to_continue(pg_fake_store) -> None:
    """An omitted field is stored as "continue", the default -- never a
    NULL that a later reader would have to guess about."""
    store, conn = pg_fake_store
    entry = store.create(_pg_body(name="q3-insert-default"))

    stored = _row_dict(conn, conn.rows[entry.queue_id])
    assert stored["on_lost_executor"] == "continue"


def test_q3_a_pg_retry_keeps_ask(pg_fake_store) -> None:
    """A retry (successor) of an "ask" entry keeps "ask" -- both in the
    returned entry and in the row the store wrote."""
    store, conn = pg_fake_store
    original = store.create(_pg_body(name="q3-retry", on_lost_executor="ask"))
    successor = _fail_and_requeue_pg(store, original.queue_id)

    assert successor is not None
    assert successor.on_lost_executor == "ask"
    stored = _row_dict(conn, conn.rows[successor.queue_id])
    assert stored["on_lost_executor"] == "ask"
    read = store.get(successor.queue_id)
    assert read is not None
    assert read.on_lost_executor == "ask"


def test_q3_a_pg_requeue_keeps_ask(pg_fake_store) -> None:
    """Every requeue of an "ask" entry keeps "ask" -- including past the
    first retry, so the value survives the whole retry chain."""
    store, conn = pg_fake_store
    original = store.create(_pg_body(name="q3-requeue", on_lost_executor="ask"))
    first = _fail_and_requeue_pg(store, original.queue_id)
    second = _fail_and_requeue_pg(store, first.queue_id)

    assert first is not None
    assert first.on_lost_executor == "ask"
    assert second is not None
    assert second.on_lost_executor == "ask"
    stored_first = _row_dict(conn, conn.rows[first.queue_id])
    stored_second = _row_dict(conn, conn.rows[second.queue_id])
    assert stored_first["on_lost_executor"] == "ask"
    assert stored_second["on_lost_executor"] == "ask"


def test_q3_a_pg_retry_does_not_fall_back_to_continue(pg_fake_store) -> None:
    """The other direction: a retry of an "ask" entry must never silently
    become a "continue" entry (never silently weaker)."""
    store, conn = pg_fake_store
    original = store.create(_pg_body(name="q3-no-fallback", on_lost_executor="ask"))
    successor = _fail_and_requeue_pg(store, original.queue_id)

    assert successor is not None
    assert successor.on_lost_executor == "ask"
    stored = _row_dict(conn, conn.rows[successor.queue_id])
    assert stored["on_lost_executor"] != "continue"
