"""easybutt0n-176 (C3, letter a): the run creation is mirrored into queue_events.

The durable receipt that ``create_run`` writes to the file stays the SOURCE;
``harness.queue_events`` holds a MIRROR row for every creation that belongs to
a queue entry, so a row lost in a crash is written again at the next start of
the service.  This file pins the STORE half of that (rules 2 and 3):

* ``mirror_run_creation`` returns exactly one of ``written`` / ``present`` /
  ``no_queue_entry``;
* the foreign key of ``harness.queue_events`` makes a run WITHOUT a queue
  entry un-mirrorable, and the store says so instead of failing;
* the payload carries exactly ``run_id``, ``state``, ``fingerprint``,
  ``key_sha256``, ``created_at``, ``completed_at`` -- never the key itself,
  never the task, result or any other input.

Like ``test_on_finish_policy_store.py``, the Postgres connection is a scripted
fake: no live server, no psycopg driver, no network.  The fake keeps the
two tables in memory and records every statement, so the tests can count rows,
read back the stored payload and see the lock/transaction shape.
"""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Any

import pytest

from lh_harness.pg_queue import PgQueueStore
from lh_harness.supervisor.service import RunSupervisor

EXPECTED_PAYLOAD_KEYS = {
    "run_id",
    "state",
    "fingerprint",
    "key_sha256",
    "created_at",
    "completed_at",
}


# ---------------------------------------------------------------------------
# The fake Postgres connection
# ---------------------------------------------------------------------------


class _FakeDb:
    """The two tables the mirror touches, kept in memory.

    ``queue`` holds the queue-entry rows (by queue_id) and ``events`` holds
    the ``harness.queue_events`` rows as seven-tuples in the INSERT's column
    order (host, queue_id, ts, event, actor, rationale, payload).
    """

    def __init__(self) -> None:
        self.queue: dict[str, dict[str, Any]] = {}
        self.events: list[tuple[Any, ...]] = []
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self.locks: list[tuple[str, tuple[Any, ...]]] = []
        self.commits = 0
        self.rollbacks = 0

    def dispatch(self, sql: str, params: Any) -> list[Any]:
        statement = " ".join(str(sql).split()).lower()
        if "pg_advisory_xact_lock" in statement:
            self.locks.append((statement, tuple(params) if params else ()))
            return []
        if statement.startswith("set local lock_timeout"):
            return []
        if statement.startswith("select 1 from harness.queue where queue_id"):
            queue_id = params[0]
            return [(1,)] if queue_id in self.queue else []
        if statement.startswith("select 1 from harness.queue_events"):
            event, queue_id, run_id, state = params
            for row in self.events:
                if row[1] != queue_id or row[3] != event:
                    continue
                payload = json.loads(row[6])
                if payload.get("run_id") == run_id and payload.get("state") == state:
                    return [(1,)]
            return []
        if statement.startswith("insert into harness.queue_events"):
            self.events.append(tuple(params))
            return []
        raise AssertionError(f"unexpected statement: {sql}")


class _FakeCursor:
    """A cursor over ``_FakeDb``; answers SELECTs and records the statements."""

    def __init__(self, db: _FakeDb) -> None:
        self._db = db
        self._rows: list[Any] = []

    def execute(self, sql: str, params: Any = None) -> None:
        self._rows = self._db.dispatch(sql, params)
        self._db.statements.append((" ".join(str(sql).split()), tuple(params) if params else ()))

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def close(self) -> None:
        return None


class _FakePgConn:
    """The smallest stand-in for a psycopg connection (no live Postgres)."""

    def __init__(self, db: _FakeDb) -> None:
        self._db = db

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._db)

    def commit(self) -> None:
        self._db.commits += 1

    def rollback(self) -> None:
        self._db.rollbacks += 1

    def close(self) -> None:
        return None


def _store_with_fake(db: _FakeDb | None = None) -> tuple[PgQueueStore, _FakeDb]:
    """A ``PgQueueStore`` over the fake connection (the ``__new__`` pattern of
    ``test_on_finish_policy_store.py``: no connect, no migration, no network)."""
    db = db if db is not None else _FakeDb()
    store = PgQueueStore.__new__(PgQueueStore)
    store.database_url = ""
    store._conn = _FakePgConn(db)  # noqa: SLF001 - test needs the live connection
    store._conn_lock = threading.RLock()
    return store, db


def _record(**overrides: Any) -> dict[str, Any]:
    """A durable create-run receipt as ``create_run`` writes it to the file."""
    record = {
        "schema_version": 1,
        "operation": "create",
        "key": "the-raw-idempotency-key",
        "fingerprint": "ab" * 32,
        "run_id": "r-01",
        "state": "creating",
        "queue_id": "q-01",
        "created_at": 1000.0,
    }
    record.update(overrides)
    return record


# ---------------------------------------------------------------------------
# Case b: a creation with a queue id gives two rows; the same call adds none
# ---------------------------------------------------------------------------


def test_mirror_a_creation_gives_two_rows_and_the_same_call_adds_none() -> None:
    store, db = _store_with_fake()
    db.queue["q-01"] = {"queue_id": "q-01", "status": "launched"}

    creating = _record()
    completed = _record(state="completed", completed_at=2000.0)

    assert store.mirror_run_creation(creating) == "written"
    assert store.mirror_run_creation(completed) == "written"

    rows = [row for row in db.events if row[1] == "q-01"]
    assert [row[3] for row in rows] == ["run_creation", "run_creation"]
    # ts is created_at for "creating" and completed_at for "completed".
    assert [row[2] for row in rows] == [1000.0, 2000.0]

    # The same calls again add no row: the mirror is already there.
    assert store.mirror_run_creation(creating) == "present"
    assert store.mirror_run_creation(completed) == "present"
    rows = [row for row in db.events if row[1] == "q-01"]
    assert len(rows) == 2


# ---------------------------------------------------------------------------
# Case e: no queue id, and a queue id whose entry is gone -- no exception
# ---------------------------------------------------------------------------


def test_mirror_without_a_queue_entry_is_no_queue_entry_and_never_raises() -> None:
    store, db = _store_with_fake()

    # A record WITHOUT the queue_id key (an old receipt) is not mirrored.
    direct = _record()
    direct.pop("queue_id")
    assert store.mirror_run_creation(direct) == "no_queue_entry"

    # ... and so is one whose queue_id is null.
    assert store.mirror_run_creation(_record(queue_id=None)) == "no_queue_entry"

    # A queue id whose entry is GONE is the same answer, checked against the
    # table, without raising.
    assert store.mirror_run_creation(_record(queue_id="q-gone")) == "no_queue_entry"

    assert db.events == []
    assert db.rollbacks == 0


# ---------------------------------------------------------------------------
# Case g: the payload has exactly the six keys and carries no inputs
# ---------------------------------------------------------------------------


def test_mirror_payload_has_exactly_six_keys_and_no_inputs() -> None:
    store, db = _store_with_fake()
    db.queue["q-01"] = {"queue_id": "q-01", "status": "launched"}

    key_value = "the-raw-idempotency-key"
    task_text = "a task sentence the payload must never carry"
    record = _record(
        key=key_value,
        task=task_text,
        result={"output": "the result of the run"},
        workspace="/tmp/workspace",
        created_at=1234.5,
        completed_at=5678.25,
        state="completed",
    )
    assert store.mirror_run_creation(record) == "written"
    (host, queue_id, ts, event, actor, rationale, payload_text) = db.events[-1]

    payload = json.loads(payload_text)
    assert set(payload) == EXPECTED_PAYLOAD_KEYS
    assert payload["run_id"] == "r-01"
    assert payload["state"] == "completed"
    assert payload["fingerprint"] == "ab" * 32
    assert payload["key_sha256"] == hashlib.sha256(key_value.encode("utf-8")).hexdigest()
    assert payload["created_at"] == 1234.5
    assert payload["completed_at"] == 5678.25
    # ts is completed_at for "completed"; the row is addressed to the queue.
    assert ts == 5678.25
    assert event == "run_creation"
    assert queue_id == "q-01"

    row_text = json.dumps((host, queue_id, ts, event, actor, rationale, payload_text))
    assert key_value not in row_text
    assert task_text not in row_text
    assert "the result of the run" not in row_text


# ---------------------------------------------------------------------------
# The supervisor half (rules 1 and 4): create_run writes the receipt with a
# queue_id and calls the installed mirror hook after every file write.
# ---------------------------------------------------------------------------
#
# These run the REAL ``create_run``: only the spawn is stubbed
# (``_create_run_once`` returns a result dict, so no worker process is ever
# forked -- no network, no agent binary).  The idempotency bookkeeping, the
# three file writes and the post-write mirror helper are the production code
# under test.


def _supervisor(tmp_path: Any) -> tuple[RunSupervisor, Path]:
    """A real supervisor on a throwaway runs root, with the spawn stubbed."""
    root = tmp_path / "runs"
    supervisor = RunSupervisor(str(root), workspace_root=str(tmp_path))

    def _no_spawn(**kwargs: Any) -> dict[str, Any]:
        return {"id": str(kwargs.get("run_id") or ""), "status": "running"}

    supervisor._create_run_once = _no_spawn  # noqa: SLF001 - the spawn is out of scope
    return supervisor, root


def test_creation_with_a_queue_id_gives_two_rows_and_the_record_names_the_entry(
    tmp_path: Any,
) -> None:
    # Case a: a creation with a queue id stands as two rows (creating and
    # completed), and the durable receipt gains the queue_id key.
    supervisor, root = _supervisor(tmp_path)
    store, db = _store_with_fake()
    db.queue["q-01"] = {"queue_id": "q-01", "status": "launched"}
    supervisor._mirror_run_creation_hook = store.mirror_run_creation  # noqa: SLF001 - installed like the web API does

    result = supervisor.create_run(task="a task", idempotency_key="key-a", queue_id="q-01")
    assert result["status"] == "running"

    rows = [row for row in db.events if row[1] == "q-01"]
    assert len(rows) == 2
    states = [json.loads(row[6])["state"] for row in rows]
    assert states == ["creating", "completed"]
    # ts is created_at for "creating" and completed_at for "completed".
    creating_ts = json.loads(rows[0][6])["created_at"]
    completed_ts = json.loads(rows[1][6])["completed_at"]
    assert rows[0][2] == creating_ts
    assert rows[1][2] == completed_ts

    # The file stays the source: the receipt on disk names the queue entry.
    receipts = sorted((root / ".idempotency").glob("create-*.json"))
    assert len(receipts) == 1
    record = json.loads(receipts[0].read_text(encoding="utf-8"))
    assert record["queue_id"] == "q-01"
    assert record["fingerprint"]
    assert record["state"] == "completed"


def test_a_hook_that_raises_still_leaves_the_creation_complete(
    tmp_path: Any,
) -> None:
    # Case c: a failing mirror never fails or delays the creation, and the
    # file stays complete.
    supervisor, root = _supervisor(tmp_path)

    def broken(record: dict[str, Any]) -> str:
        raise RuntimeError("the database is down")

    supervisor._mirror_run_creation_hook = broken  # noqa: SLF001 - the failure is the point

    result = supervisor.create_run(task="a task", idempotency_key="key-c", queue_id="q-01")
    assert result["status"] == "running"

    receipts = sorted((root / ".idempotency").glob("create-*.json"))
    assert len(receipts) == 1
    record = json.loads(receipts[0].read_text(encoding="utf-8"))
    # The receipt is exactly the final receipt: complete, with the key and
    # the queue id.
    assert record["state"] == "completed"
    assert record["queue_id"] == "q-01"
    assert record["key"] == "key-c"
    assert record["fingerprint"]
    assert record["run_id"]
    assert record["result"] == {"id": record["run_id"], "status": "running"}


def test_a_file_store_supervisor_mirrors_nothing(tmp_path: Any) -> None:
    # Case h: a file-store supervisor installs NO mirror hook (no Postgres
    # queue store owns a ``queue_events`` table), so ``create_run`` does the
    # exact same thing it always did: write the receipt and return.  Nothing
    # is called, nothing is added.
    supervisor, root = _supervisor(tmp_path)
    # The file-store default: no hook.  The helper reads this on every write,
    # so with None it is a no-op by construction.
    assert supervisor._mirror_run_creation_hook is None  # noqa: SLF001 - the default is the point

    # With the default (None) the helper is a no-op by construction, so
    # nothing is called: the creation is exactly what a file store always did.
    result = supervisor.create_run(task="a task", idempotency_key="key-h", queue_id="q-01")
    assert result["status"] == "running"

    # The receipt is written by the file store exactly as before, complete,
    # and no mirror row exists anywhere: nothing was called and the creation
    # was neither failed nor delayed by a mirror.
    receipts = sorted((root / ".idempotency").glob("create-*.json"))
    assert len(receipts) == 1
    record = json.loads(receipts[0].read_text(encoding="utf-8"))
    assert record["state"] == "completed"
    assert record["queue_id"] == "q-01"
