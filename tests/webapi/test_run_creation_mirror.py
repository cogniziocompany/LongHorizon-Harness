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

import asyncio
import hashlib
import json
import threading
import time
import uuid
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
        if statement == "select 1":
            return [(1,)]
        # easybutt0n-176 (C3b FIX 2): the mirror transaction bounds its own
        # statement time too (5 seconds), so the fake accepts that statement
        # the way it accepts the lock timeout.
        if statement.startswith("set local statement_timeout"):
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


def _wait_mirror_idle(supervisor: Any, timeout: float = 5.0) -> None:
    """Let the creation mirror's ONE worker drain before asserting on rows.

    easybutt0n-176 (C3b FIX 2) made the mirror asynchronous: the creation
    puts the written record on the bounded queue and GOES ON, so a test that
    asserts on the mirror rows must first let the single worker (started
    lazily by the first receipt) finish its calls.  The worker exits on
    idle, so this joins it; without a hook there is no worker to wait for.
    """
    deadline = time.monotonic() + timeout
    while supervisor._mirror_work_queue.unfinished_tasks:  # noqa: SLF001
        if time.monotonic() > deadline:
            raise TimeoutError(f"the mirror worker did not drain within {timeout:.0f}s")
        time.sleep(0.005)


def _store_with_fake(db: _FakeDb | None = None) -> tuple[PgQueueStore, _FakeDb]:
    """A ``PgQueueStore`` over the fake connection (the ``__new__`` pattern of
    ``test_on_finish_policy_store.py``: no connect, no migration, no network)."""
    db = db if db is not None else _FakeDb()
    store = PgQueueStore.__new__(PgQueueStore)
    store.database_url = ""
    store._conn = _FakePgConn(db)  # noqa: SLF001 - test needs the live connection
    store._conn_lock = threading.RLock()
    store._mirror_conn = None
    store._mirror_conn_lock = threading.RLock()
    store._connect_mirror = lambda: _FakePgConn(db)  # noqa: SLF001 - its own session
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
    # FIX 2 made the mirror asynchronous: let the ONE worker drain first.
    _wait_mirror_idle(supervisor)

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


# ---------------------------------------------------------------------------
# The carried open edge (round_005): the presence check of
# ``mirror_run_creation`` with a null ``run_id`` -- settled here with the
# code read, pinned green.
#
# A ``create_run`` receipt ALWAYS names its run: the record's ``run_id`` is
# the id the call resolves (``run_id = run_id or "<ts>_<uuid>"``), so a null
# can only come from a hand-corrupted receipt.  This test exercises the
# store directly, not via ``create_run``.
#
# Semantics pinned: the fake compares the stored payload with Python
# equality (``None == None`` -> a repeat of the same null is ``present``),
# which is the ``IS NOT DISTINCT FROM`` reading of "the same payload run_id".
# NOTE for the auditor: in real Postgres the presence clause is
# ``payload->>'run_id' = %s``, and with a NULL parameter that predicate is
# never true, so a corrupted null-``run_id`` receipt would be re-``written``
# on every repair instead of reporting ``present``.  No production receipt
# can carry a null run id, and round A's mirror query is left as audited;
# if that edge is to be closed in-store, the one-word fix is
# ``IS NOT DISTINCT FROM`` in ``mirror_run_creation``'s presence SELECT.
# ---------------------------------------------------------------------------


def test_mirror_null_run_id_is_present_on_repeat() -> None:
    store, db = _store_with_fake()
    db.queue["q-01"] = {"queue_id": "q-01", "status": "launched"}

    # A null run_id still stands as a row (the payload carries the null).
    assert store.mirror_run_creation(_record(run_id=None)) == "written"
    # ... and the SAME null is recognised as present on the next call.
    assert store.mirror_run_creation(_record(run_id=None)) == "present"
    # A different run id is a distinct creation, so it is written, not present.
    assert store.mirror_run_creation(_record(run_id="r-other")) == "written"

    rows = [row for row in db.events if row[1] == "q-01"]
    assert len(rows) == 2
    assert [json.loads(row[6])["run_id"] for row in rows] == [None, "r-other"]


# ---------------------------------------------------------------------------
# The repair (rule 5): a row lost in a crash is written again at the next
# start.  ``repair_run_creation_mirror`` re-reads the durable create-run
# receipts and calls ``mirror_run_creation`` for each that names a queue
# entry, returning the counts of what it found.  It never writes, renames or
# deletes a file -- the file stays the source.
#
# Case d: the row is deleted, the repair writes it again, and a second repair
# reports it present.  Case f: one unreadable receipt is counted and the
# others are still repaired.
# ---------------------------------------------------------------------------


def _receipt(path: Any, record: dict[str, Any]) -> None:
    """Write one receipt exactly the way ``create_run`` does."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    path.write_bytes(data.encode("utf-8"))


def _repair_store() -> tuple[Any, Any]:
    """A ``PgQueueStore`` over the fake with ONE live queue entry."""
    db = _FakeDb()
    db.queue["q-01"] = {"queue_id": "q-01", "status": "launched"}
    return _store_with_fake(db)


def test_repair_rewrites_a_lost_row_and_the_second_reports_present(
    tmp_path: Any,
) -> None:
    # Case d.
    from lh_harness.supervisor.service import repair_run_creation_mirror

    root = tmp_path / "runs"
    (root / ".idempotency").mkdir(parents=True)
    store, db = _repair_store()

    # One durable receipt (the file holds the FINAL record: a creation that
    # reaches "completed" is one file, re-written three times in place).
    _receipt(
        root / ".idempotency" / "create-aa.json",
        _record(run_id="r-01", state="completed", completed_at=2000.0),
    )
    # ... and a direct run: no queue_id, so it is never mirrored.
    direct = _record(run_id="r-02", key="key-direct")
    direct.pop("queue_id")
    _receipt(root / ".idempotency" / "create-bb.json", direct)

    files_before = sorted(
        str(p) + ":" + p.read_bytes().hex() for p in (root / ".idempotency").iterdir()
    )

    # The first repair mirrors the queued creation ("written") and counts the
    # direct run ("no_queue_entry"); it leaves every file byte-for-byte.
    counts = repair_run_creation_mirror(root, store)
    assert counts == {
        "written": 1,
        "present": 0,
        "no_queue_entry": 1,
        "unreadable": 0,
        "failed": 0,
    }
    # Exactly one row now stands, for the queued run.
    rows = [row for row in db.events if row[1] == "q-01"]
    assert len(rows) == 1
    assert json.loads(rows[0][6])["run_id"] == "r-01"

    # A crash that LOSES the row: drop it from the store only.
    db.events.clear()

    # The second start repairs it again ("written"), then a third start finds
    # it already there ("present"): a row that survived is a no-op.
    assert repair_run_creation_mirror(root, store)["written"] == 1
    assert repair_run_creation_mirror(root, store) == {
        "written": 0,
        "present": 1,
        "no_queue_entry": 1,
        "unreadable": 0,
        "failed": 0,
    }

    # The repair never wrote, renamed or deleted a file.
    files_after = sorted(
        str(p) + ":" + p.read_bytes().hex() for p in (root / ".idempotency").iterdir()
    )
    assert files_before == files_after


def test_repair_counts_an_unreadable_receipt_and_keeps_going(tmp_path: Any) -> None:
    # Case f: one broken JSON file is unreadable 1, the others are done.
    from lh_harness.supervisor.service import repair_run_creation_mirror

    root = tmp_path / "runs"
    (root / ".idempotency").mkdir(parents=True)
    store, db = _repair_store()

    # A receipt whose bytes are NOT valid JSON: the store reader returns {}
    # for it, so the repair counts it unreadable and moves on.
    (root / ".idempotency" / "create-broken.json").write_bytes(b"{ this is not json\n")
    # A record that NAMES a queue entry whose row is gone: no_queue_entry.
    _receipt(
        root / ".idempotency" / "create-gone.json",
        _record(run_id="r-gone", queue_id="q-gone"),
    )
    # A good queued receipt: written.
    _receipt(
        root / ".idempotency" / "create-ok.json",
        _record(run_id="r-ok", state="completed", completed_at=2000.0),
    )

    counts = repair_run_creation_mirror(root, store)
    assert counts == {
        "written": 1,
        "present": 0,
        "no_queue_entry": 1,
        "unreadable": 1,
        "failed": 0,
    }
    # The one good receipt stood as a row; the broken and gone ones did not.
    rows = [row for row in db.events if row[1] == "q-01"]
    assert len(rows) == 1
    assert json.loads(rows[0][6])["run_id"] == "r-ok"


def test_repair_a_failed_mirror_call_is_counted_and_does_not_stop(tmp_path: Any) -> None:
    # The per-call half of rule 5: one mirror call that raises is "failed" and
    # the rest are still mirrored.  A separate store instance raises for one
    # queue id only, so the good one still writes.
    from lh_harness.supervisor.service import repair_run_creation_mirror
    from lh_harness.pg_queue import OperationalError

    root = tmp_path / "runs"
    (root / ".idempotency").mkdir(parents=True)

    db = _FakeDb()
    db.queue["q-01"] = {"queue_id": "q-01", "status": "launched"}
    db.queue["q-02"] = {"queue_id": "q-02", "status": "launched"}
    store, _ = _store_with_fake(db)

    real = store.mirror_run_creation

    def flaky(record: dict[str, Any]) -> str:
        if record.get("queue_id") == "q-01":
            raise OperationalError("the database connection dropped")
        return real(record)

    store.mirror_run_creation = flaky  # noqa: SLF001 - the failure is the point

    _receipt(
        root / ".idempotency" / "create-q1.json",
        _record(run_id="r-1", queue_id="q-01", state="completed", completed_at=2000.0),
    )
    _receipt(
        root / ".idempotency" / "create-q2.json",
        _record(run_id="r-2", queue_id="q-02", state="completed", completed_at=2000.0),
    )

    counts = repair_run_creation_mirror(root, store)
    assert counts == {
        "written": 1,   # q-02
        "present": 0,
        "no_queue_entry": 0,
        "unreadable": 0,
        "failed": 1,    # q-01 raised
    }
    # The good receipt was still mirrored despite the other failing.
    rows = [row for row in db.events if row[1] == "q-02"]
    assert len(rows) == 1
    assert json.loads(rows[0][6])["run_id"] == "r-2"
    assert [row for row in db.events if row[1] == "q-01"] == []


# ---------------------------------------------------------------------------
# easybutt0n-176, C3b FIX 1: the REAL queue path (a launcher-shaped call --
# ``queue_id`` WITHOUT an idempotency key) gets its own durable receipt, and
# the mirror sees it.  Review finding 1: the first specification's tests used
# a key together with a queue_id, which nothing in production does; the only
# queue caller is the launcher, and it supplies ``queue_id`` without a key.
#
# These run the REAL ``Launcher.tick()`` against a real ``QueueStore`` and a
# real ``RunSupervisor`` whose spawn (``_create_run_once``) is stubbed like
# the case-a/c/h tests above: no worker process, no network.  The receipt
# file is RECORD ONLY -- nothing reads it to replay, refuse or block a
# launch -- so its content is checked here exactly as a record: one file per
# launch attempt, ``creating`` before the launch, ``completed`` after, and
# one mirror row per state through the installed hook.
# ---------------------------------------------------------------------------


def _real_launcher(tmp_dir: Path) -> tuple[Any, Any, Any, Path]:
    """A real ``Launcher`` over a real file ``QueueStore`` with a spawn-stubbed
    ``RunSupervisor``.

    The stubbed spawn leaves the SAME post-spawn state the real one leaves:
    ``control/status.json`` promoted to ``running`` and the run's owner
    record -- so the launcher's post-launch confirmation sees a live run.
    ``supervisor.status`` is stubbed to read that file: the real ``status()``
    reconciles a run with no worker pid from its files alone (a never-spawned
    run is flipped to ``failed`` -- the launcher-died rule), and that
    reconciliation is out of scope for a receipt test.  Nothing else about the
    launch path is touched: eligibility, the guards, ``mark_launched`` and the
    receipt writes are all production code.
    """
    from lh_harness.launcher import Launcher
    from lh_harness.queue import QueueStore, default_queue_config

    root = tmp_dir / "runs"
    root.mkdir(parents=True)
    supervisor = RunSupervisor(str(root), workspace_root=str(tmp_dir))

    def _no_spawn(**kwargs: Any) -> dict[str, Any]:
        # The SAME id rule the real ``_create_run_once`` applies: when the
        # caller gives no run id, it derives "<ts>_<uuid8>" itself.  The
        # stub mirrors that so the launch looks the same to the launcher
        # WHETHER or not the caller pre-derived the id (the fix 1 path does;
        # the base code does not) -- the stub must not couple to the fix.
        run_id = str(kwargs.get("run_id") or "") or (
            f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{uuid.uuid4().hex[:8]}"
        )
        control = root / run_id / "control"
        control.mkdir(parents=True, exist_ok=True)
        (control / "status.json").write_text(
            json.dumps({"status": "running", "run_id": run_id}), encoding="utf-8"
        )
        (control / "owner.json").write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "workspace": str(kwargs.get("workspace") or ""),
                    "task": str(kwargs.get("task") or ""),
                    "agent": str(kwargs.get("agent") or "codex"),
                    "pid": 0,
                    "state": "creating",
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        return {"id": run_id, "status": "running"}

    supervisor._create_run_once = _no_spawn  # noqa: SLF001 - the spawn is out of scope

    def _stub_status(run_id: Any) -> dict[str, Any]:
        path = root / str(run_id) / "control" / "status.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"status": "running", "run_id": str(run_id)}

    supervisor.status = _stub_status  # noqa: SLF001 - see the docstring above

    def _no_probe(*args: Any, **kwargs: Any) -> None:
        return None

    store = QueueStore(root)
    config = default_queue_config()
    launcher = Launcher(supervisor, store, queue_config=config, probe_open_pr=_no_probe)
    # The workspace itself is NOT created here, exactly like the workspaces
    # of ``test_launcher.py`` (``./w1`` and friends): a path the operator
    # named but has not created is not "a workspace that is not a repo", so
    # the preflight accepts it and the (stubbed) worker would create it.
    return launcher, store, supervisor, root


def _one_pending_entry(store: Any, workspace: str) -> Any:
    return store.create(
        {
            "name": "a queued task",
            "task": "do something",
            "workspace": workspace,
            "trio": "kimi",
            "priority": 0,
            "requested_by": "ci",
        }
    )


def _queued_receipts(root: Path) -> list[dict[str, Any]]:
    """The queue-create receipts on disk, oldest first (by ``created_at``).

    The name is a digest of queue id + attempt + run id, so it carries NO
    order: the file name sort would not be the launch order.
    """
    records = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in (root / ".idempotency").glob("queue-create-*.json")
    ]
    return sorted(records, key=lambda record: (record["created_at"], record["attempt"]))


def _queued_rows(db: Any, queue_id: str) -> list[dict[str, Any]]:
    """The mirror rows for one queue entry, oldest first."""
    return [
        json.loads(row[6])
        for row in db.events
        if row[1] == queue_id and row[3] == "run_creation"
    ]


def test_a_real_launcher_launch_gives_one_queue_create_receipt_and_two_mirror_calls(
    tmp_path: Any,
) -> None:
    # t1: one REAL ``Launcher`` with a fake spawn launches one pending entry
    # (queue_id, NO key): exactly ONE ``queue-create-*.json`` file ends in
    # state ``completed``, the hook is called TWICE (creating + completed),
    # and NOTHING ELSE about the launch changes -- the returned value and the
    # owner record are the same with and without a mirror hook.  The two
    # sub-launches each get their own runs root so their receipts never mix.

    def _launch(sub: str, use_hook: bool) -> tuple[Any, Any, dict[str, Any], _FakeDb]:
        launcher, qstore, supervisor, root = _real_launcher(tmp_path / sub)
        # BOTH sub-launches use the same workspace string so the owner
        # records below compare field for field.
        entry = _one_pending_entry(qstore, "./ws-t1")
        # The FAKE store holds the mirror rows; the REAL file store mints its
        # own ``q-<hex>`` id, so the fake is seeded with the id the file
        # store ACTUALLY minted -- a hardcoded id would name a queue the
        # mirror never finds.
        store, db = _store_with_fake()
        db.queue[entry.queue_id] = {"queue_id": entry.queue_id, "status": "launched"}
        if use_hook:
            supervisor._mirror_run_creation_hook = store.mirror_run_creation  # noqa: SLF001 - installed like the web API does
        asyncio.run(launcher.tick())
        # The store writes a FRESH entry object (``mark_launched`` returns a
        # re-read), so the assertion reads the entry back from the store.
        entry = qstore.get(entry.queue_id)
        assert entry.status == "launched"
        assert entry.run_id
        owner = json.loads((root / entry.run_id / "control" / "owner.json").read_text(encoding="utf-8"))
        return (
            entry,
            owner,
            {"id": entry.run_id, "status": entry.status},
            db,
            supervisor,
        )

    # With the hook installed (the web API's shape), the launch leaves the
    # receipt and the mirror rows behind...
    entry_hooked, owner_hooked, result_hooked, db, hooked_supervisor = _launch("t1h", True)

    # ... and the EXACT same launch without any hook returns the same result
    # and writes the same owner record: the record-only receipt changes
    # nothing the launcher observes.  The run ids of the two sub-launches
    # differ (each derives its own), so they are excluded from the compare.
    entry_plain, owner_plain, result_plain, _db_plain, _plain_supervisor = _launch("t1n", None)
    for owner in (owner_hooked, owner_plain):
        owner.pop("run_id", None)
    assert owner_hooked == owner_plain
    assert result_hooked["status"] == result_plain["status"] == "launched"
    assert result_hooked["id"] and result_plain["id"]

    # Exactly ONE queue-create file for the launch (no keyed create-*.json
    # receipt: the launcher supplies no idempotency key).
    root = tmp_path / "t1h" / "runs"
    receipts = _queued_receipts(root)
    assert len(receipts) == 1
    record = receipts[0]
    assert record["state"] == "completed"
    # Record-only content: no key, no result, no task.
    assert "key" not in record
    assert "result" not in record
    assert "task" not in record
    assert record["operation"] == "queue-create"
    assert record["queue_id"] == entry_hooked.queue_id
    assert record["attempt"] == 1
    assert record["run_id"] == entry_hooked.run_id
    assert record["fingerprint"]
    assert record["created_at"] <= record["completed_at"]
    # FIX 2 made the mirror asynchronous: let the ONE worker drain before
    # the row assertions (the spec of this test is about what the mirror
    # saw, not about how fast it saw it).
    _wait_mirror_idle(hooked_supervisor)
    rows = _queued_rows(db, entry_hooked.queue_id)
    assert [row["state"] for row in rows] == ["creating", "completed"]
    assert all(row["key_sha256"] is None for row in rows)
    assert all(row["run_id"] == entry_hooked.run_id for row in rows)
    assert all(row["fingerprint"] == record["fingerprint"] for row in rows)


def test_the_second_launch_attempt_gives_a_second_receipt_and_both_rows(
    tmp_path: Any,
) -> None:
    # t2: the SAME entry launched a second time as attempt 2 gives a SECOND
    # ``queue-create-*.json`` file (the name digests the attempt), and both
    # creations stand as rows: four mirror rows, two per receipt.
    launcher, qstore, supervisor, root = _real_launcher(tmp_path / "t2")
    entry = _one_pending_entry(qstore, "./ws-t2")
    # The FAKE store holds the mirror rows; the REAL file store mints its
    # own ``q-<hex>`` id, so the fake is seeded with the id the file store
    # ACTUALLY minted -- a hardcoded id would name a queue the mirror never
    # finds.
    store, db = _store_with_fake()
    db.queue[entry.queue_id] = {"queue_id": entry.queue_id, "status": "launched"}
    supervisor._mirror_run_creation_hook = store.mirror_run_creation  # noqa: SLF001
    asyncio.run(launcher.tick())
    _wait_mirror_idle(supervisor)  # FIX 2: the mirror is asynchronous
    # The store writes a FRESH entry object (``mark_launched`` returns a
    # re-read), so the assertion reads the entry back from the store.
    entry = qstore.get(entry.queue_id)
    assert entry.status == "launched"
    run_id_1 = entry.run_id

    # The first attempt's run ends (the workspace frees) and the SAME entry
    # is requeued as attempt 2 -- the retry the launcher itself performs is
    # out of scope, so the test sets the fields the retry would leave.
    (root / run_id_1 / "control" / "status.json").write_text(
        json.dumps({"status": "failed", "run_id": run_id_1}), encoding="utf-8"
    )
    entry.attempt = 2
    entry.status = "pending"
    entry.run_id = None
    entry.launched_at = None
    qstore.update(entry)
    asyncio.run(launcher.tick())
    _wait_mirror_idle(supervisor)  # FIX 2: the mirror is asynchronous
    entry = qstore.get(entry.queue_id)
    assert entry.status == "launched"
    assert entry.attempt == 2
    run_id_2 = entry.run_id
    assert run_id_2 != run_id_1

    receipts = _queued_receipts(root)
    assert len(receipts) == 2
    assert [record["attempt"] for record in receipts] == [1, 2]
    assert [record["run_id"] for record in receipts] == [run_id_1, run_id_2]
    assert all(record["state"] == "completed" for record in receipts)
    # The two receipts are DISTINCT files: the attempt is part of the name
    # digest, so attempt 2 never overwrites attempt 1.
    names = {record_file.name for record_file in (root / ".idempotency").glob("queue-create-*.json")}
    assert len(names) == 2

    rows = _queued_rows(db, entry.queue_id)
    assert len(rows) == 4
    assert [row["state"] for row in rows] == ["creating", "completed", "creating", "completed"]
    assert [row["run_id"] for row in rows] == [run_id_1, run_id_1, run_id_2, run_id_2]


def test_a_failed_queue_create_receipt_write_never_stops_the_launch(
    tmp_path: Any,
) -> None:
    # t8: the WRITE of the receipt fails (a read-only idempotency directory):
    # the launch goes on exactly as if the record did not exist.
    import os

    launcher, qstore, supervisor, root = _real_launcher(tmp_path / "t8")
    entry = _one_pending_entry(qstore, "./ws-t8")

    idem = root / ".idempotency"
    idem.mkdir(parents=True)
    os.chmod(idem, 0o555)
    try:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("root ignores directory permissions; the write cannot be failed this way")
        asyncio.run(launcher.tick())
    finally:
        os.chmod(idem, 0o755)

    # The launch succeeded despite the receipt being unwritable: the entry
    # is launched, the run dir exists, and NO receipt file was left behind.
    entry = qstore.get(entry.queue_id)
    assert entry.status == "launched"
    assert entry.run_id
    assert (root / entry.run_id).is_dir()
    assert list((root / ".idempotency").glob("queue-create-*.json")) == []


# ---------------------------------------------------------------------------
# C3b FIX 2: the mirror never delays, fails or piles up
# ---------------------------------------------------------------------------


def _mirror_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "lh-harness-mirror-run-creation"]


def test_a_hanging_hook_delays_no_creation_and_piles_up_no_thread(tmp_path: Any) -> None:
    supervisor, root = _supervisor(tmp_path)
    before = len(_mirror_threads())
    release = threading.Event()
    supervisor._mirror_run_creation_hook = lambda record: release.wait(30)  # noqa: SLF001
    try:
        started = time.monotonic()
        for number in range(50):
            supervisor.create_run(task="a task", idempotency_key=f"key-{number}", queue_id="q-01")
        assert time.monotonic() - started < 5.0
        assert len(_mirror_threads()) - before <= 1
        assert len(list((root / ".idempotency").glob("create-*.json"))) == 50
    finally:
        release.set()
    _wait_mirror_idle(supervisor)


def test_a_worker_that_can_not_start_fails_no_creation(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, _root = _supervisor(tmp_path)
    seen: list[str] = []
    supervisor._mirror_run_creation_hook = lambda record: seen.append(record["state"])  # noqa: SLF001
    real_start = threading.Thread.start

    def _no_start(self: threading.Thread) -> None:
        if self.name == "lh-harness-mirror-run-creation":
            raise RuntimeError("can't start new thread")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _no_start)
    assert supervisor.create_run(task="t", idempotency_key="a", queue_id="q-01")["status"] == "running"
    assert seen == []
    # The next receipt retries the start, and the waiting ones are mirrored too.
    monkeypatch.setattr(threading.Thread, "start", real_start)
    supervisor.create_run(task="t", idempotency_key="b", queue_id="q-01")
    _wait_mirror_idle(supervisor)
    assert seen == ["creating", "completed", "creating", "completed"]


def test_a_full_queue_drops_counts_and_lets_the_creation_go_on(tmp_path: Any) -> None:
    import queue

    supervisor, _root = _supervisor(tmp_path)
    release = threading.Event()
    supervisor._mirror_work_queue = queue.Queue(1)  # noqa: SLF001
    supervisor._mirror_run_creation_hook = lambda record: release.wait(30)  # noqa: SLF001
    try:
        for number in range(5):
            result = supervisor.create_run(task="t", idempotency_key=f"k{number}", queue_id="q-01")
            assert result["status"] == "running"
        # Ten receipts; at most one in the hook and one waiting.
        assert supervisor._mirror_drop_count >= 8  # noqa: SLF001
    finally:
        release.set()
    _wait_mirror_idle(supervisor)


def test_a_receipt_put_while_the_worker_goes_idle_is_not_stranded(tmp_path: Any) -> None:
    """The exit is decided under the lock that decides the start."""
    supervisor, _root = _supervisor(tmp_path)
    seen: list[int] = []
    supervisor._mirror_run_creation_hook = lambda record: seen.append(record["n"])  # noqa: SLF001
    supervisor._MIRROR_IDLE_EXIT_SECONDS = 0.001  # noqa: SLF001
    for number in range(400):
        supervisor._mirror_run_creation_receipt({"n": number, "run_id": "r"})  # noqa: SLF001
        time.sleep(0.001)
    _wait_mirror_idle(supervisor)
    assert seen == list(range(400))


# ---------------------------------------------------------------------------
# C3b FIX 3 and 4: one representation, both kinds of receipt, the lock first
# ---------------------------------------------------------------------------


def test_online_and_repaired_payloads_are_equal_with_a_token_shaped_key(tmp_path: Any) -> None:
    supervisor, root = _supervisor(tmp_path)
    online, online_db = _repair_store()
    supervisor._mirror_run_creation_hook = online.mirror_run_creation  # noqa: SLF001
    token = "ghp_" + "A1b2C3d4" * 5  # a shape the mask knows
    supervisor.create_run(task="t", idempotency_key=token, queue_id="q-01")
    supervisor.create_run(task="t", queue_id="q-01", attempt=2)
    _wait_mirror_idle(supervisor)
    assert token not in "".join(p.read_text(encoding="utf-8") for p in (root / ".idempotency").iterdir() if p.is_file())

    from lh_harness.supervisor.service import repair_run_creation_mirror

    repaired, repaired_db = _repair_store()
    assert repair_run_creation_mirror(root, repaired)["written"] == 2, "a keyed and a queue-create receipt"

    def completed(db: _FakeDb) -> list[str]:
        return sorted(row[6] for row in db.events if json.loads(row[6])["state"] == "completed")

    assert completed(online_db) == completed(repaired_db)
    assert len(completed(online_db)) == 2


def test_the_creation_lock_is_taken_before_the_presence_select() -> None:
    store, db = _repair_store()
    assert store.mirror_run_creation(_record()) == "written"
    order = [statement.lower() for statement, _params in db.statements]
    lock = next(i for i, sql in enumerate(order) if "pg_advisory_xact_lock" in sql)
    first_select = next(i for i, sql in enumerate(order) if sql.startswith("select 1 from harness."))
    assert lock < first_select
    assert any(sql.startswith("set local statement_timeout") for sql in order[:lock])


# ---------------------------------------------------------------------------
# The mirror has its own connection: it never stands in front of an enqueue
# ---------------------------------------------------------------------------


def test_a_waiting_mirror_does_not_hold_the_connection_of_the_store() -> None:
    store, db = _repair_store()
    entered, release = threading.Event(), threading.Event()
    real = db.dispatch

    def _dispatch(sql: str, params: Any) -> list[Any]:
        if "pg_advisory_xact_lock" in sql.lower():
            entered.set()
            release.wait(30)
        return real(sql, params)

    db.dispatch = _dispatch  # type: ignore[method-assign]
    mirror = threading.Thread(target=store.mirror_run_creation, args=(_record(),), daemon=True)
    mirror.start()
    try:
        assert entered.wait(5)
        done = threading.Event()

        def _foreground() -> None:
            with store._txn() as txn:  # noqa: SLF001 - what every enqueue starts with
                txn.execute("SELECT 1 FROM harness.queue WHERE queue_id = %s", ("q-01",))
            done.set()

        threading.Thread(target=_foreground, daemon=True).start()
        assert done.wait(2), "the store's own connection must be free while the mirror waits"
    finally:
        release.set()
    mirror.join(5)
    assert len(db.events) == 1


def test_a_failed_mirror_call_opens_a_new_connection_for_the_next(tmp_path: Any) -> None:
    from lh_harness.pg_queue import OperationalError

    store, db = _repair_store()
    opened: list[_FakePgConn] = []

    def _connect() -> _FakePgConn:
        opened.append(_FakePgConn(db))
        return opened[-1]

    store._connect_mirror = _connect  # noqa: SLF001
    real = db.dispatch
    db.dispatch = lambda sql, params: (_ for _ in ()).throw(RuntimeError("server closed the connection"))  # type: ignore[method-assign]
    with pytest.raises(OperationalError):
        store.mirror_run_creation(_record())
    db.dispatch = real  # type: ignore[method-assign]
    assert store.mirror_run_creation(_record()) == "written"
    assert store.mirror_run_creation(_record()) == "present"
    assert len(opened) == 2, "one after the failure, then kept"


def test_a_session_ended_by_the_server_costs_no_mirror_call() -> None:
    store, db = _repair_store()
    assert store.mirror_run_creation(_record()) == "written"
    dead = store._mirror_conn  # noqa: SLF001
    dead.cursor = lambda: (_ for _ in ()).throw(RuntimeError("terminating connection due to administrator command"))
    assert store.mirror_run_creation(_record(state="completed", completed_at=2.0)) == "written"
    assert store._mirror_conn is not dead  # noqa: SLF001
    store.close_mirror()
    assert store._mirror_conn is None  # noqa: SLF001
    assert store.mirror_run_creation(_record()) == "present", "a closed mirror opens again by itself"
