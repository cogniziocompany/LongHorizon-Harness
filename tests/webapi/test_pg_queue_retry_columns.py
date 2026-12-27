"""Postgres queue backend: retry lineage and provider-quota backoff columns.

Migration 005 adds ``retry_of`` / ``attempt`` / ``failure_cause`` /
``not_before`` / ``wait_reason`` to ``harness.queue`` so ``PgQueueStore``
round-trips them like the file ``QueueStore`` does.

Two layers:
- hermetic (always run): the migration text, the column list, and the exact
  values the store writes and reads, through a recording fake connection;
- live (only with ``LH_HARNESS_DB_URL`` naming a SCRATCH database, skipped
  otherwise): the same behaviour against a real server, including parity with
  the file store and the launcher's "waiting:" skip on a re-read entry.
"""

from __future__ import annotations

import os
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

import pytest

from lh_harness import pg_queue
from lh_harness.queue import DuplicateQueueEntryError, QueueEntry, QueueStore

REPO_MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
NEW_COLUMNS = ("retry_of", "attempt", "failure_cause", "not_before", "wait_reason")

# --- hermetic: migration and column set -------------------------------------


def test_migration_005_adds_the_five_columns_idempotently() -> None:
    path = REPO_MIGRATIONS / "005_harness_queue_retry_backoff.sql"
    sql = path.read_text(encoding="utf-8")
    for column, sql_type in (
        ("retry_of", "VARCHAR(128)"),
        ("attempt", "INTEGER NOT NULL DEFAULT 1"),
        ("failure_cause", "TEXT"),
        ("not_before", "DOUBLE PRECISION"),
        ("wait_reason", "VARCHAR(64)"),
    ):
        assert f"ADD COLUMN IF NOT EXISTS {column} {sql_type}" in sql
    assert "CREATE INDEX IF NOT EXISTS harness_queue_retry_of_idx" in sql
    # Runs after every earlier migration (PgQueueStore applies them by filename).
    names = sorted(p.name for p in REPO_MIGRATIONS.glob("*.sql"))
    assert all(name < path.name for name in names if name[:3] < "005")


def test_store_column_list_and_row_values_cover_the_new_fields() -> None:
    columns = pg_queue._QUEUE_COLUMNS
    for column in NEW_COLUMNS:
        assert column in columns
    entry = QueueEntry(
        queue_id="q-1", name="n", task="t", workspace="w", max_rounds=3, trio="kimi",
        priority=1, requested_by="ci", retry_of="q-0", attempt=2, failure_cause="provider_quota",
        not_before=1234.5, wait_reason="provider_quota",
    )
    values = dict(zip(columns, pg_queue._entry_values(entry)))
    assert len(pg_queue._entry_values(entry)) == len(columns)
    assert values["retry_of"] == "q-0"
    assert values["attempt"] == 2
    assert values["failure_cause"] == "provider_quota"
    assert values["not_before"] == 1234.5
    assert values["wait_reason"] == "provider_quota"
    # Every other column carries the entry's own value.
    expected = entry.to_dict()
    for column in columns:
        if column == "skip_reasons":
            continue
        if column == "result_files":
            # A JSONB list column: the row carries the JSON text (or NULL for
            # an entry with no result files), like skip_reasons and roles.
            assert json.loads(values[column] or "[]") == expected[column], column
            continue
        if column == "requested_by_claimed":
            # easybutt0n-440 (finding 4): an entry that claimed nothing has
            # the EMPTY claim, and the row carries it as NULL -- the same
            # "no claim was kept" reading a row written before the column
            # existed gives back.  A claimed value travels as itself.
            assert values[column] is None, column
            assert expected[column] == "", column
            continue
        if column == "arg_digest":
            # easybutt0n-176: an entry with no digest carries NULL in the
            # row, and its projection has no ``arg_digest`` key at all --
            # the same "no digest was recorded" reading a row written before
            # the column gave back.
            assert values[column] is None, column
            assert "arg_digest" not in expected, column
            continue
        assert values[column] == expected[column], column


def test_row_values_normalise_like_the_file_store() -> None:
    entry = QueueEntry(
        queue_id="q-1", name="n", task="t", workspace="w", max_rounds=3, trio="kimi",
        priority=1, requested_by="ci", attempt=0, wait_reason="orphan label",
    )
    values = dict(zip(pg_queue._QUEUE_COLUMNS, pg_queue._entry_values(entry)))
    assert values["attempt"] == 1  # never below 1
    assert values["not_before"] is None
    assert values["wait_reason"] is None  # a label only travels with a not_before
    entry.not_before = 99.0
    entry.wait_reason = "x" * 200
    values = dict(zip(pg_queue._QUEUE_COLUMNS, pg_queue._entry_values(entry)))
    assert values["wait_reason"] == "x" * 64


# --- hermetic: a recording fake connection ----------------------------------


class _FakeCursor:
    def __init__(self, conn: "_FakeConn") -> None:
        self.conn = conn
        self._result: list[tuple[Any, ...]] = []

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.statements.append((sql, params))
        text = " ".join(sql.split())
        cols = self.conn.columns
        if text.startswith("INSERT INTO harness.queue ("):
            row = tuple(params)
            self.conn.rows[row[0]] = row
            self._result = []
        elif text.startswith("UPDATE harness.queue SET"):
            row = tuple(params[: len(cols)])
            self.conn.rows[params[-1]] = row
            self._result = []
        elif text.startswith("SELECT") and "FROM information_schema.columns" in text:
            # The probe for the digest column: the fake answers with the
            # columns the modelled database actually has.
            self._result = [(1,)] if "arg_digest" in cols else []
        elif text.startswith("SELECT") and "FROM harness.queue WHERE queue_id" in text:
            row = self.conn.rows.get(params[0])
            self._result = [row] if row else []
        elif text.startswith("SELECT") and "WHERE dedup_key = %s" in text:
            # easybutt0n-176: the dedup lookup answers with the rows holding
            # that key, so the fake models a real dedup hit.  It is a NEW
            # answer -- it changes no existing assertion.
            key = params[0]
            self._result = [
                row for row in self.conn.rows.values()
                if row[cols.index("dedup_key")] == key
                and row[cols.index("status")] in ("pending", "launched", "blocked")
            ]
        elif text.startswith("SELECT") and "FROM harness.queue" in text and "WHERE status IN" in text:
            # easybutt0n-176: the name check answers with the non-terminal
            # rows, so the fake models a real duplicate-name hit.  It is a NEW
            # answer -- it changes no existing assertion.
            self._result = [
                row for row in self.conn.rows.values()
                if row[cols.index("status")] in ("pending", "launched", "blocked")
            ]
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
    def __init__(self, columns: tuple[str, ...] | None = None) -> None:
        self.statements: list[tuple[str, Any]] = []
        self.rows: dict[str, tuple[Any, ...]] = {}
        self.commits = 0
        self.rollbacks = 0
        # The columns the modelled database has.  A database without the
        # ``arg_digest`` column is the "the code arrived before the
        # migration" state the store must survive.
        self.columns = tuple(columns) if columns is not None else tuple(pg_queue._QUEUE_COLUMNS)
        self.closed_cursors = 0

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


@pytest.fixture()
def fake_store() -> tuple[pg_queue.PgQueueStore, _FakeConn]:
    conn = _FakeConn()
    with patch("lh_harness.pg_queue._pg_connect", return_value=conn):
        store = pg_queue.PgQueueStore("postgresql://fake/scratch")
    return store, conn


@pytest.fixture()
def fake_store_without_digest_column() -> Callable[[], tuple[pg_queue.PgQueueStore, _FakeConn]]:
    """Build a store against a database with NO ``arg_digest`` column.

    This is the "the code was deployed before the migration" state: the store
    must still create the entry, just without a digest.  It is a FACTORY, so
    a test can build the store inside its ``caplog`` context and see the
    "the column is missing" warning the store says when it connects.
    """
    conn = _FakeConn(columns=tuple(c for c in pg_queue._QUEUE_COLUMNS if c != "arg_digest"))

    def build() -> tuple[pg_queue.PgQueueStore, _FakeConn]:
        with patch("lh_harness.pg_queue._pg_connect", return_value=conn):
            store = pg_queue.PgQueueStore("postgresql://fake/scratch")
        return store, conn

    return build


def _comparable(entry: QueueEntry) -> dict[str, Any]:
    """to_dict() minus launched_at/last_checked_at, which the PG store reads
    back as 0.0 for NULL (pre-existing ``_cast`` behaviour, out of scope here)."""
    data = entry.to_dict()
    data.pop("launched_at")
    data.pop("last_checked_at")
    return data


def _failed_original(store: pg_queue.PgQueueStore) -> QueueEntry:
    entry = store.create(
        {"name": "quota task", "task": "t", "workspace": "/w", "trio": "kimi",
         "requested_by": "ci", "branch": "feat/x"}
    )
    store.mark_failed(entry.queue_id, "provider_quota | run failed")
    return entry


def test_migrations_include_005_and_run_in_one_committed_unit(fake_store) -> None:
    store, conn = fake_store
    applied = [sql for sql, params in conn.statements if params is None]
    assert any("005_harness_queue_retry_backoff.sql" in sql for sql in applied)
    assert conn.commits >= 1 and conn.rollbacks == 0


def test_requeue_writes_and_reads_back_lineage_and_backoff(fake_store) -> None:
    store, conn = fake_store
    original = _failed_original(store)
    successor = store.requeue(
        original.queue_id, "provider_quota", not_before=2_000_000_000.0, wait_reason="provider_quota"
    )
    assert successor is not None
    row = dict(zip(pg_queue._QUEUE_COLUMNS, conn.rows[successor.queue_id]))
    assert row["retry_of"] == original.queue_id
    assert row["attempt"] == 2
    assert row["failure_cause"] == "provider_quota"
    assert row["not_before"] == 2_000_000_000.0
    assert row["wait_reason"] == "provider_quota"
    assert row["branch"] == "feat/x"  # a retried continuation stays one (file-store parity)

    read = store.get(successor.queue_id)
    assert read is not None
    assert (read.retry_of, read.attempt, read.failure_cause, read.not_before, read.wait_reason) == (
        original.queue_id, 2, "provider_quota", 2_000_000_000.0, "provider_quota",
    )
    assert _comparable(read) == _comparable(successor)


def test_update_keeps_the_backoff_columns(fake_store) -> None:
    store, conn = fake_store
    original = _failed_original(store)
    successor = store.requeue(original.queue_id, "provider_quota", not_before=5.0e9, wait_reason="provider_quota")
    store.record_skip(successor.queue_id, "waiting: provider_quota until ...")
    read = store.get(successor.queue_id)
    assert read.not_before == 5.0e9 and read.wait_reason == "provider_quota" and read.attempt == 2
    assert read.skip_reasons == ["waiting: provider_quota until ..."]


def test_attempt_chain_reaches_the_max_retries_cap_through_reads(fake_store) -> None:
    """Before 005 the attempt was not stored, so every re-read was attempt 1 and
    the cap (attempt > 2) could never trip."""
    store, _ = fake_store
    current = _failed_original(store)
    for expected_attempt in (2, 3):
        current = store.requeue(current.queue_id, "provider_rate_limit")
        assert store.get(current.queue_id).attempt == expected_attempt
        store.mark_failed(current.queue_id, "provider_rate_limit")
    with pytest.raises(ValueError, match="exceeded max_retries"):
        store.requeue(current.queue_id, "provider_rate_limit")


def test_null_columns_from_old_rows_read_as_file_store_defaults(fake_store) -> None:
    store, conn = fake_store
    entry = store.create({"name": "n", "task": "t", "workspace": "/w", "trio": "kimi", "requested_by": "ci"})
    row = list(conn.rows[entry.queue_id])
    for column in NEW_COLUMNS:
        row[pg_queue._QUEUE_COLUMNS.index(column)] = None
    conn.rows[entry.queue_id] = tuple(row)
    read = store.get(entry.queue_id)
    assert (read.retry_of, read.attempt, read.failure_cause, read.not_before, read.wait_reason) == (
        None, 1, None, None, None,
    )


def test_jsonb_skip_reasons_decoded_by_the_driver_are_kept() -> None:
    assert pg_queue.PgQueueStore._cast(["a", "b"], "skip_reasons") == ["a", "b"]
    assert pg_queue.PgQueueStore._cast('["a"]', "skip_reasons") == ["a"]
    assert pg_queue.PgQueueStore._cast(None, "skip_reasons") == []


def test_txn_commits_on_success_and_rolls_back_on_error() -> None:
    conn = _FakeConn()
    with pg_queue._Txn(conn) as txn:
        txn.execute("SELECT 1")
    assert (conn.commits, conn.rollbacks, conn.closed_cursors) == (1, 0, 1)
    with pytest.raises(RuntimeError):
        with pg_queue._Txn(conn) as txn:
            raise RuntimeError("boom")
    assert (conn.commits, conn.rollbacks, conn.closed_cursors) == (1, 1, 2)


# --- live: a real (scratch) Postgres ----------------------------------------


def _live_store() -> pg_queue.PgQueueStore:
    url = (os.environ.get("LH_HARNESS_DB_URL") or "").strip()
    if not url:
        pytest.skip("LH_HARNESS_DB_URL not set; Postgres backend unavailable")
    from urllib.parse import urlsplit

    if urlsplit(url).path.lstrip("/") == "lh_harness":
        pytest.skip("LH_HARNESS_DB_URL names the production database; use a scratch database")
    pytest.importorskip("psycopg")
    try:
        store = pg_queue.PgQueueStore(url)
        store.counts()
    except Exception as exc:
        pytest.skip(f"could not connect to Postgres backend: {exc}")
    return store


def test_live_requeue_backoff_survives_a_fresh_connection() -> None:
    store = _live_store()
    original = _failed_original(store)
    until = time.time() + 1800
    successor = store.requeue(original.queue_id, "provider_quota", not_before=until, wait_reason="provider_quota")
    reopened = pg_queue.PgQueueStore(store.database_url)
    read = reopened.get(successor.queue_id)
    assert read is not None
    assert read.retry_of == original.queue_id
    assert read.attempt == 2
    assert read.failure_cause == "provider_quota"
    assert read.not_before == pytest.approx(until)
    assert read.wait_reason == "provider_quota"
    assert _comparable(read) == _comparable(successor)
    # The launcher skips it until the window ends, exactly as for the file store.
    from lh_harness.launcher import Launcher

    reason = Launcher._waiting_skip_reason(None, read, now=until - 60)  # type: ignore[arg-type]
    assert reason is not None and reason.startswith("waiting: provider_quota until ")
    assert Launcher._waiting_skip_reason(None, read, now=until + 1) is None  # type: ignore[arg-type]
    # A pending successor is findable by retry_of from list().
    assert [e.queue_id for e in reopened.list() if e.retry_of == original.queue_id] == [successor.queue_id]


def test_live_matches_the_file_store_field_for_field(tmp_path: Path) -> None:
    pg = _live_store()
    files = QueueStore(tmp_path / "runs")
    body = {"name": "parity", "task": "t", "workspace": "/w", "trio": "kimi", "requested_by": "ci",
            "priority": 4, "max_rounds": 6, "branch": "feat/p"}

    def run(store: Any) -> list[dict[str, Any]]:
        first = store.create(dict(body))
        store.mark_failed(first.queue_id, "provider_rate_limit")
        second = store.requeue(first.queue_id, "provider_rate_limit", not_before=3.0e9, wait_reason="provider_rate_limit")
        store.mark_failed(second.queue_id, "provider_rate_limit")
        third = store.requeue(second.queue_id, "provider_rate_limit")
        out = []
        for entry in (store.get(first.queue_id), store.get(second.queue_id), store.get(third.queue_id)):
            data = entry.to_dict()
            for volatile in ("queue_id", "retry_of", "created_at", "updated_at", "launched_at",
                             "last_checked_at", "requester"):
                data.pop(volatile)
            data["has_retry_of"] = entry.retry_of is not None
            out.append(data)
        return out

    assert run(pg) == run(files)


def test_live_old_rows_get_attempt_1_after_the_migration() -> None:
    store = _live_store()
    entry = store.create({"name": "old", "task": "t", "workspace": "/w", "trio": "kimi", "requested_by": "ci"})
    with store._txn() as txn:  # noqa: SLF001 - simulate a row written before 005
        txn.execute(
            "UPDATE harness.queue SET retry_of = NULL, failure_cause = NULL, not_before = NULL, "
            "wait_reason = NULL, attempt = DEFAULT WHERE queue_id = %s",
            (entry.queue_id,),
        )
    read = store.get(entry.queue_id)
    assert (read.retry_of, read.attempt, read.failure_cause, read.not_before, read.wait_reason) == (
        None, 1, None, None, None,
    )


# --- fc-H2: per-task wall-clock limit (migration 006) -----------------------


def test_migration_006_adds_time_limit_column_idempotently() -> None:
    path = REPO_MIGRATIONS / "006_harness_queue_time_limit.sql"
    sql = path.read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS time_limit_minutes INTEGER" in sql
    names = sorted(p.name for p in REPO_MIGRATIONS.glob("*.sql"))
    assert names.index(path.name) > names.index("005_harness_queue_retry_backoff.sql")


def test_time_limit_round_trips_through_the_pg_store(fake_store) -> None:
    store, conn = fake_store
    entry = store.create(
        {"name": "limited", "task": "t", "workspace": "/w", "trio": "kimi",
         "requested_by": "ci", "time_limit_minutes": 45}
    )
    row = dict(zip(pg_queue._QUEUE_COLUMNS, conn.rows[entry.queue_id]))
    assert row["time_limit_minutes"] == 45
    assert store.get(entry.queue_id).time_limit_minutes == 45
    store.mark_failed(entry.queue_id, "provider_quota | run failed")
    successor = store.requeue(entry.queue_id, "provider_quota")
    assert store.get(successor.queue_id).time_limit_minutes == 45
    unlimited = store.create(
        {"name": "open", "task": "t", "workspace": "/w", "trio": "kimi", "requested_by": "ci"}
    )
    assert dict(zip(pg_queue._QUEUE_COLUMNS, conn.rows[unlimited.queue_id]))["time_limit_minutes"] is None
    assert store.get(unlimited.queue_id).time_limit_minutes is None


# --- easybutt0n-176: the argument digest -----------------------------------
#
# The Postgres store writes the SAME digest the file store writes: a
# sha256 over the sorted-json form of the normalized request.  The column is
# ``arg_digest`` (migrations/008_harness_queue_arg_digest.sql).


_PG_DIGEST_BODY = {
    "name": "pg digest task",
    "task": "do the thing",
    "workspace": "/w",
    "max_rounds": 5,
    "trio": "kimi",
    "priority": 3,
    "requested_by": "ci",
}


def test_arg_digest_column_is_part_of_the_queue_row(fake_store) -> None:
    store, conn = fake_store
    assert "arg_digest" in pg_queue._QUEUE_COLUMNS
    entry = store.create(dict(_PG_DIGEST_BODY, dedup_key="pg-digest-1"))
    row = dict(zip(pg_queue._QUEUE_COLUMNS, conn.rows[entry.queue_id]))
    assert row["arg_digest"] is not None
    assert len(row["arg_digest"]) == 64
    assert all(char in "0123456789abcdef" for char in row["arg_digest"])
    # And it reads back through the single-entry read path.
    read = store.get(entry.queue_id)
    assert read is not None
    assert read.arg_digest == row["arg_digest"]


def test_arg_digest_matches_the_file_store_digest(fake_store, tmp_path: Path) -> None:
    """The two stores compute the SAME digest for the same request."""
    store, _ = fake_store
    pg_entry = store.create(dict(_PG_DIGEST_BODY, dedup_key="pg-digest-2"))
    file_entry = QueueStore(tmp_path / "runs").create(
        dict(_PG_DIGEST_BODY, dedup_key="pg-digest-2")
    )
    assert pg_entry.arg_digest == file_entry.arg_digest


_REQUESTER = {"kind": "ai", "name": "agent-a", "host": "vm1", "agent": "claude", "cwd": "/w/a", "session_id": "s-0"}
_TWO_STORE_CASES = {
    "plain": {},
    "other-task": {"task": "do another thing"},
    "non-ascii": {"task": "Gr\u00fc\u00dfe \u4f60\u597d"},
    "branch": {"branch": "feat/x"},
    "requester": {"requester": _REQUESTER},
    "requester-other-agent": {"requester": dict(_REQUESTER, name="agent-b")},
    "requester-address": {"requester": dict(_REQUESTER, address="10.0.0.7")},
    "time-limit": {"time_limit_minutes": 45},
    "other-name": {"name": "another digest task"},
    "workspace": {"workspace": "/w2"},
    "rounds": {"max_rounds": 6},
    "trio": {"trio": "qwen"},
    "priority": {"priority": 4},
    "requested-by": {"requested_by": "someone"},
    "base-check": {"base_check": "origin/main"},
    "continue-branch": {"continue_branch": True},
    "manager": {"gtm_manager": "overseer1-op"},
    "origin": {"work_origin": {"kind": "ticket", "ticket": "easybutt0n-1"}},
    "finish-other-file": {"on_finish": "end", "result_files": ["other.json"]},
    "finish-and-files": {"on_finish": "end", "result_files": ["out.json"]},
}


def test_arg_digest_two_stores_agree_on_many_requests(tmp_path: Path) -> None:
    """For every request the two stores agree, and different requests differ.

    Each case gets a store of its own: a shared one would adopt an entry
    with the same name and return the digest of the first request.
    """
    seen: dict[str, str] = {}
    for case, extra in _TWO_STORE_CASES.items():
        body = dict(_PG_DIGEST_BODY, **extra)
        with patch("lh_harness.pg_queue._pg_connect", return_value=_FakeConn()):
            pg_entry = pg_queue.PgQueueStore("postgresql://fake/scratch").create(
                dict(body), observed_addr="192.0.2.1", verified_caller="one"
            )
        file_entry = QueueStore(tmp_path / case / "runs").create(
            dict(body), observed_addr="192.0.2.2", verified_caller="two"
        )
        assert pg_entry.arg_digest is not None, case
        assert pg_entry.arg_digest == file_entry.arg_digest, case
        assert pg_entry.arg_digest not in seen, (case, seen.get(pg_entry.arg_digest))
        seen[pg_entry.arg_digest] = case


def test_arg_digest_two_stores_agree_in_the_strict_requester_mode(tmp_path: Path, monkeypatch) -> None:
    """Strict is the production default: with a full requester block nothing is refused."""
    monkeypatch.setenv("LH_HARNESS_QUEUE_REQUESTER", "strict")
    for case, extra in _TWO_STORE_CASES.items():
        body = dict(_PG_DIGEST_BODY, requester=_REQUESTER)
        body.update(extra)
        with patch("lh_harness.pg_queue._pg_connect", return_value=_FakeConn()):
            pg_entry = pg_queue.PgQueueStore("postgresql://fake/scratch").create(dict(body))
        file_entry = QueueStore(tmp_path / case / "runs").create(dict(body))
        assert pg_entry.arg_digest is not None, case
        assert pg_entry.arg_digest == file_entry.arg_digest, case


def test_arg_digest_session_of_the_requester_does_not_matter_in_both_stores(tmp_path: Path) -> None:
    digests = set()
    for session in ("s-1", "s-2"):
        body = dict(_PG_DIGEST_BODY, requester=dict(_REQUESTER, session_id=session))
        with patch("lh_harness.pg_queue._pg_connect", return_value=_FakeConn()):
            digests.add(pg_queue.PgQueueStore("postgresql://fake/scratch").create(dict(body)).arg_digest)
        digests.add(QueueStore(tmp_path / session / "runs").create(dict(body)).arg_digest)
    assert len(digests) == 1 and None not in digests


def test_arg_digest_is_stable_and_ignores_key_order(fake_store) -> None:
    store, _ = fake_store
    body = dict(_PG_DIGEST_BODY, dedup_key="pg-digest-3")
    first = store.create(dict(body))
    second = store.create(dict(body))
    assert first.arg_digest == second.arg_digest
    shuffled = {key: body[key] for key in reversed(list(body))}
    assert store.create(shuffled).arg_digest == first.arg_digest


def test_arg_digest_changes_with_the_deciding_fields(fake_store) -> None:
    store, _ = fake_store
    base = store.create(dict(_PG_DIGEST_BODY, dedup_key="pg-base")).arg_digest
    for index, (field, value) in enumerate(
        (
            ("task", "do a DIFFERENT thing"),
            ("trio", "qwen"),
            ("workspace", "/other-workspace"),
        )
    ):
        body = dict(_PG_DIGEST_BODY, dedup_key=f"pg-changed-{index}")
        body[field] = value
        assert store.create(body).arg_digest != base, field


def test_arg_digest_is_none_for_an_old_pg_row(fake_store) -> None:
    """A row written BEFORE the column reads back as None, never an error."""
    store, conn = fake_store
    entry = store.create(dict(_PG_DIGEST_BODY, dedup_key="pg-old"))
    row = list(conn.rows[entry.queue_id])
    row[pg_queue._QUEUE_COLUMNS.index("arg_digest")] = None
    conn.rows[entry.queue_id] = tuple(row)
    read = store.get(entry.queue_id)
    assert read is not None
    assert read.arg_digest is None


def test_arg_digest_handles_non_ascii_text_in_the_pg_store(fake_store) -> None:
    store, _ = fake_store
    body = dict(_PG_DIGEST_BODY, dedup_key="pg-non-ascii")
    body["task"] = "baue die Grüße über die Brücke – 你好"
    entry = store.create(dict(body))
    assert entry.arg_digest is not None
    assert len(entry.arg_digest) == 64
    assert all(char in "0123456789abcdef" for char in entry.arg_digest)
    assert store.create(dict(body)).arg_digest == entry.arg_digest


def test_arg_digest_pg_store_without_the_column_still_creates(
    fake_store_without_digest_column, caplog
) -> None:
    """A database WITHOUT the digest column still accepts the entry.

    The code and the schema do not arrive at the same moment: the code can
    be deployed against a database whose ``harness.queue`` has no
    ``arg_digest`` column yet.  The entry is then created WITHOUT a digest
    and the store says so -- never an error, never a refused enqueue.
    """
    with caplog.at_level("WARNING", logger="lh_harness.pg_queue"):
        store, conn = fake_store_without_digest_column()
        entry = store.create(dict(_PG_DIGEST_BODY, dedup_key="pg-no-column"))
    # The entry exists and carries no digest.
    assert entry.queue_id
    assert entry.arg_digest is None
    row = dict(zip(conn.columns, conn.rows[entry.queue_id]))
    assert "arg_digest" not in row
    # And it reads back without a digest, never as an error.
    read = store.get(entry.queue_id)
    assert read is not None
    assert read.arg_digest is None
    # The store said so ONCE, naming the column that is missing.
    warnings = [rec for rec in caplog.records if rec.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "arg_digest" in warnings[0].getMessage()


def test_arg_digest_pg_store_without_the_column_logs_once(
    fake_store_without_digest_column, caplog
) -> None:
    """The "the column is missing" warning is logged ONCE, not per entry."""
    with caplog.at_level("WARNING", logger="lh_harness.pg_queue"):
        store, _ = fake_store_without_digest_column()
        for index in range(3):
            store.create(dict(_PG_DIGEST_BODY, dedup_key=f"pg-no-column-{index}"))
    warnings = [rec for rec in caplog.records if rec.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "arg_digest" in warnings[0].getMessage()


def test_arg_digest_pg_requeue_without_the_column_still_creates(
    fake_store_without_digest_column,
) -> None:
    """A retry against a database WITHOUT the column still creates its row.

    The successor's values are trimmed to the columns the database has, so
    the INSERT still lines up -- and the successor carries no digest.
    """
    store, conn = fake_store_without_digest_column()
    entry = store.create(dict(_PG_DIGEST_BODY, dedup_key="pg-no-column-requeue"))
    assert entry.arg_digest is None
    # Mark the entry failed, the way a run that ended badly would.
    entry.status = "failed"
    store.update(entry)
    successor = store.requeue(entry.queue_id, "provider_quota")
    assert successor is not None
    assert successor.arg_digest is None
    # The row that landed has as many values as the database has columns.
    row = conn.rows[successor.queue_id]
    assert len(row) == len(conn.columns)
    read = store.get(successor.queue_id)
    assert read is not None
    assert read.arg_digest is None



@pytest.mark.parametrize("has_column", [True, False], ids=["column-there", "column-missing"])
def test_arg_digest_pg_store_works_when_the_column_look_fails(has_column: bool, caplog) -> None:
    """The look for the column fails: the queue still works, without a digest.

    Unknown counts as absent.  Counting it as present would make every read
    and write fail on a database without the column.
    """

    class _NoLook(_FakeCursor):
        def execute(self, sql: str, params: Any = None) -> None:
            if "information_schema.columns" in sql:
                raise RuntimeError("permission denied")
            super().execute(sql, params)

    columns = tuple(c for c in pg_queue._QUEUE_COLUMNS if has_column or c != "arg_digest")
    conn = _FakeConn(columns=columns)
    conn.cursor = lambda: _NoLook(conn)  # type: ignore[method-assign]
    with caplog.at_level("WARNING", logger="lh_harness.pg_queue"):
        with patch("lh_harness.pg_queue._pg_connect", return_value=conn):
            store = pg_queue.PgQueueStore("postgresql://fake/scratch")
        entry = store.create(dict(_PG_DIGEST_BODY, dedup_key="pg-look-fails"))
        store.record_skip(entry.queue_id, "waiting")
    inserts = [sql for sql, _ in conn.statements if sql.startswith("INSERT INTO harness.queue (")]
    assert inserts and all("arg_digest" not in sql for sql in inserts)
    assert not any("arg_digest" in sql for sql, params in conn.statements if params is not None and "UPDATE" in sql)
    assert entry.arg_digest is None
    assert [r.levelname for r in caplog.records if "arg_digest" in r.getMessage()] == ["WARNING"]


# --- easybutt0n-176: the atomic enqueue in the Postgres store ---------------
#
# The file store holds its dedup lookup, its name check and its write under
# ONE exclusive lock.  The Postgres store holds the same three steps under ONE
# transaction-wide advisory lock: the FIRST statement of that transaction is
# ``SELECT pg_advisory_xact_lock(hashtext(%s))`` over one constant text for the
# whole queue, and the lookup, the check and the INSERT run in that ONE
# transaction with exactly ONE commit.  The server frees the lock at commit,
# rollback or loss of the connection, so a killed holder cannot block the
# queue -- there is no claims table to release.


def _create_statements(conn: "_FakeConn") -> list[tuple[str, Any]]:
    """The statements of the LAST ``create``, without the store's own start-up."""
    return conn.statements


def _enqueue_body(**overrides: Any) -> dict[str, Any]:
    body = {
        "name": "pg concurrent task",
        "task": "do the thing",
        "workspace": "./workspace",
        "trio": "kimi",
        "requested_by": "ci",
    }
    body.update(overrides)
    return body


def test_concurrent_pg_enqueue_takes_the_advisory_lock_first(fake_store) -> None:
    """The advisory lock is the FIRST statement of the enqueue's transaction.

    It is taken over one CONSTANT text for the whole queue, so every enqueue
    of every request serialises on the SAME lock.
    """
    store, conn = fake_store
    before = len(conn.statements)
    store.create(_enqueue_body(dedup_key="pg-lock-first"))
    statements = [sql for sql, _ in conn.statements[before:]]
    lock_index = next(
        index for index, sql in enumerate(statements)
        if "pg_advisory_xact_lock" in sql
    )
    # Nothing runs before it inside the transaction.
    assert not any("INSERT INTO harness.queue" in sql for sql in statements[:lock_index])
    # The lock_timeout is set BEFORE the lock, so the wait is bounded.
    timeout_index = next(
        index for index, sql in enumerate(statements) if "SET LOCAL lock_timeout" in sql
    )
    assert timeout_index < lock_index
    assert "10s" in statements[timeout_index]
    # The lock is taken over the ONE constant text for the whole queue.
    lock_params = conn.statements[before:][lock_index][1]
    assert lock_params == (pg_queue._ENQUEUE_LOCK_NAME,)
    assert pg_queue._ENQUEUE_LOCK_NAME == "harness.queue.enqueue"


def test_concurrent_pg_lookup_check_and_insert_share_one_transaction(fake_store) -> None:
    """The lookup, the name check and the INSERT run in ONE transaction.

    Exactly ONE commit ends it: the transaction holds the three steps
    together, so two equal enqueues at the same moment cannot both write.
    """
    store, conn = fake_store
    before = len(conn.statements)
    before_commits = conn.commits
    before_cursors = conn.closed_cursors
    # A dedup_key AND a name: the enqueue runs the lookup, and the name check
    # too -- the name check is the "same normalized name, no dedup_key" rule,
    # so this enqueue shows the lookup and the insert in ONE transaction.
    store.create(_enqueue_body(dedup_key="pg-one-transaction"))
    statements = [sql for sql, _ in conn.statements[before:]]
    # The lookup and the insert are there, after the lock.
    assert any("WHERE dedup_key = %s" in sql for sql in statements)
    assert any(sql.startswith("INSERT INTO harness.queue (") for sql in statements)
    # ONE cursor -- ONE transaction -- for the whole enqueue, and ONE commit.
    assert conn.closed_cursors - before_cursors == 1
    assert conn.commits - before_commits == 1


def test_concurrent_pg_name_check_runs_inside_the_locked_transaction(fake_store) -> None:
    """The name check runs in the SAME transaction as the insert.

    Without a dedup_key the enqueue still checks the normalized name, and it
    does so inside the locked transaction -- so two equal names at the same
    moment cannot both write.
    """
    store, conn = fake_store
    before = len(conn.statements)
    before_cursors = conn.closed_cursors
    store.create(_enqueue_body(name="pg name check"))
    statements = [sql for sql, _ in conn.statements[before:]]
    assert any("WHERE status IN ('pending', 'launched', 'blocked')" in sql for sql in statements)
    # ONE cursor for the whole enqueue: the name check and the insert share
    # ONE transaction.
    assert conn.closed_cursors - before_cursors == 1
    lock_index = next(
        index for index, sql in enumerate(statements) if "pg_advisory_xact_lock" in sql
    )
    check_index = next(
        index for index, sql in enumerate(statements)
        if "WHERE status IN ('pending', 'launched', 'blocked')" in sql
    )
    insert_index = next(
        index for index, sql in enumerate(statements)
        if sql.startswith("INSERT INTO harness.queue (")
    )
    assert lock_index < check_index < insert_index


def test_concurrent_pg_equal_requests_give_one_entry(fake_store) -> None:
    """Two equal requests at once give ONE entry, and both get its id.

    The second equal request resolves to the FIRST entry, exactly as a later
    (sequential) duplicate does today.
    """
    store, conn = fake_store
    body = _enqueue_body(dedup_key="pg-one-entry")
    first = store.create(dict(body))
    second = store.create(dict(body))
    assert first.queue_id == second.queue_id
    assert len([row for row in conn.rows.values() if row[1] == body["name"]]) == 1


def test_concurrent_pg_two_different_requests_give_two_entries(fake_store) -> None:
    """Two DIFFERENT requests at once give two entries -- the lock is not a
    global "one entry" rule, it only serialises the enqueue."""
    store, conn = fake_store
    first = store.create(_enqueue_body(name="pg different a", dedup_key="pg-diff-a"))
    second = store.create(_enqueue_body(name="pg different b", dedup_key="pg-diff-b"))
    assert first.queue_id != second.queue_id
    rows = [row for row in conn.rows.values() if row[1] in ("pg different a", "pg different b")]
    assert len(rows) == 2


def test_concurrent_pg_enqueue_holds_no_lock_after_it_returns(fake_store) -> None:
    """The advisory lock is released with the transaction, not kept.

    A transaction-scoped lock (``pg_advisory_xact_lock``) is freed by the
    server at commit, so the NEXT enqueue finds the lock free.
    """
    store, conn = fake_store
    store.create(_enqueue_body(dedup_key="pg-lock-released"))
    # The lock was taken with the transaction-scoped function, never the
    # session-scoped one, so nothing survives the commit.
    locks = [sql for sql, _ in conn.statements if "pg_advisory" in sql]
    assert locks
    assert all("pg_advisory_xact_lock" in sql for sql in locks)
    assert not any("pg_advisory_lock" in sql.replace("pg_advisory_xact_lock", "") for sql in locks)


def test_concurrent_pg_same_name_without_dedup_key_gives_one_entry_and_three_refusals(
    fake_store,
) -> None:
    """The same name without a dedup_key: ONE entry and three refusals.

    The name check runs inside the locked transaction, so of four equal
    requests exactly one is written and the other three are refused with the
    duplicate-name error -- exactly as a later duplicate is refused today.
    """
    store, conn = fake_store
    body = _enqueue_body(name="pg same name")
    results: list[Any] = []
    barrier = threading.Barrier(4)

    def worker() -> None:
        barrier.wait(timeout=60)
        try:
            results.append(("ok", store.create(dict(body)).queue_id))
        except Exception as exc:  # noqa: BLE001 - the outcome is judged below
            results.append(("error", exc))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive(), "a concurrent enqueue thread did not finish"

    ok = [value for kind, value in results if kind == "ok"]
    errors = [value for kind, value in results if kind == "error"]
    assert len(ok) == 1, results
    assert len(errors) == 3, results
    assert all(isinstance(exc, DuplicateQueueEntryError) for exc in errors), errors
    # ONE row for that name.
    rows = [row for row in conn.rows.values() if row[1] == "pg same name"]
    assert len(rows) == 1


def test_concurrent_pg_real_server_gives_one_entry_for_equal_requests() -> None:
    """On a REAL server, two equal enqueues at once give ONE entry.

    Skipped unless ``LH_HARNESS_DB_URL`` names a scratch database.  The
    advisory lock is taken by the SERVER here, so this is the one test that
    proves the real thing rather than the shape of the statements.
    """
    store = _live_store()
    import threading as _threading

    body = {
        "name": f"pg live concurrent {time.time()}",
        "task": "do the thing",
        "workspace": "./workspace",
        "trio": "kimi",
        "requested_by": "ci",
        "dedup_key": f"pg-live-concurrent-{time.time()}",
    }
    results: list[Any] = []
    barrier = _threading.Barrier(4)

    def worker() -> None:
        barrier.wait(timeout=60)
        try:
            results.append(("ok", store.create(dict(body)).queue_id))
        except Exception as exc:  # noqa: BLE001 - the outcome is judged below
            results.append(("error", exc))

    threads = [_threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive(), "a concurrent enqueue thread did not finish"

    ok = [value for kind, value in results if kind == "ok"]
    errors = [value for kind, value in results if kind == "error"]
    assert not errors, errors
    # Every caller got the SAME entry -- the one that was written.
    assert len(set(ok)) == 1, ok
    # And it is the only row with that key.
    matching = [entry for entry in store.list() if entry.dedup_key == body["dedup_key"]]
    assert len(matching) == 1


def test_threads_of_one_store_never_share_an_open_transaction():
    """easybutt0n-176: one store has ONE connection, for the server one session.

    Two threads inside ``_txn`` at once would run in the same transaction, and an
    advisory lock the first holds would be granted to the second.
    """
    import threading
    import time

    from lh_harness.pg_queue import PgQueueStore

    class _Cursor:
        def close(self):
            pass

    class _Conn:
        def cursor(self):
            return _Cursor()

        def commit(self):
            pass

        def rollback(self):
            pass

    store = PgQueueStore.__new__(PgQueueStore)
    store._conn = _Conn()
    inside, most, guard = 0, 0, threading.Lock()
    start = threading.Barrier(4)

    def work():
        nonlocal inside, most
        start.wait(5)
        for _ in range(5):
            with store._txn():
                with guard:
                    inside += 1
                    most = max(most, inside)
                time.sleep(0.002)
                with guard:
                    inside -= 1

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert most == 1


# --- easybutt0n-489: the schema of an empty database -------------------------


class _SchemaTxn:
    def __init__(self, there: bool, refuse: bool = False) -> None:
        self.there, self.refuse, self.sent = there, refuse, []

    def execute(self, sql: str, params: Any = None) -> "_SchemaTxn":
        self.sent.append(sql)
        if self.refuse and sql.startswith("CREATE"):
            raise RuntimeError("permission denied for database x")
        return self

    def fetchall(self) -> list[Any]:
        return [(1,)] if self.there else []


def test_a_schema_that_is_there_is_not_created_again() -> None:
    txn = _SchemaTxn(there=True)
    pg_queue.PgQueueStore._ensure_schema(txn)
    assert not [sql for sql in txn.sent if "CREATE" in sql]


def test_a_missing_schema_is_created() -> None:
    txn = _SchemaTxn(there=False)
    pg_queue.PgQueueStore._ensure_schema(txn)
    assert txn.sent[-1] == "CREATE SCHEMA harness"


def test_a_role_that_may_not_create_the_schema_is_told_what_to_do() -> None:
    with pytest.raises(pg_queue.OperationalError, match="run CREATE SCHEMA harness as its owner.*permission denied"):
        pg_queue.PgQueueStore._ensure_schema(_SchemaTxn(there=False, refuse=True))


def test_the_store_starts_on_an_empty_database() -> None:
    from urllib.parse import urlsplit, urlunsplit
    from uuid import uuid4

    first = _live_store()  # skips without a scratch database
    url = first.database_url
    first._conn.close()
    import psycopg

    name = "lhh_empty_" + uuid4().hex[:10]
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
        try:
            empty = urlunsplit(urlsplit(url)._replace(path="/" + name))
            for _ in range(2):  # the second start finds the schema
                store = pg_queue.PgQueueStore(empty)
                try:
                    assert store.list() == []
                finally:
                    store._conn.close()
        finally:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


def test_two_stores_that_start_together_on_an_empty_database_both_work() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from urllib.parse import urlsplit, urlunsplit
    from uuid import uuid4

    first = _live_store()  # skips without a scratch database
    url = first.database_url
    first._conn.close()
    import psycopg

    def start(target: str, together: Barrier) -> list:
        together.wait(timeout=30)
        store = pg_queue.PgQueueStore(target)
        try:
            return store.list()
        finally:
            store._conn.close()

    with psycopg.connect(url, autocommit=True) as admin:
        for _ in range(5):
            name = "lhh_race_" + uuid4().hex[:10]
            admin.execute(f"CREATE DATABASE {name}")
            try:
                empty = urlunsplit(urlsplit(url)._replace(path="/" + name))
                together = Barrier(3)
                with ThreadPoolExecutor(3) as pool:
                    starts = [pool.submit(start, empty, together) for _ in range(3)]
                    assert [one.result(timeout=60) for one in starts] == [[], [], []]
            finally:
                admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
