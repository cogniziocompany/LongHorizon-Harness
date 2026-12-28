"""Postgres-backed store for the fleet task queue.

``PgQueueStore`` mirrors the file-backed ``QueueStore`` surface one-to-one so
the two stores are interchangeable behind ``QueueStore``.  It is selected by
``queue_backend="postgres"`` plus a ``database_url`` in the project config; the
file store remains the default and stays hermetic -- Postgres is never a hard
dependency of the test suite.

The driver is imported lazily so this module (and therefore ``QueueStore``)
imports cleanly on hosts without ``psycopg``.  A missing driver is handled
exactly like a missing connection: every method raises ``OperationalError``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import socket
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterator
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    # Import cycle: lh_harness.queue selects PgQueueStore lazily (see
    # _select_queue_store), so this module must not import from .queue at
    # module level. Runtime uses below import the shared names lazily instead.
    from .queue import QueueEntry

# Column names mirror QueueEntry.to_dict() field-for-field; see docs/queue.md.
_COLUMN_QUEUE_ID = "queue_id"
_COLUMN_NAME = "name"
_COLUMN_TASK = "task"
_COLUMN_WORKSPACE = "workspace"
_COLUMN_MAX_ROUNDS = "max_rounds"
_COLUMN_TRIO = "trio"
_COLUMN_PRIORITY = "priority"
_COLUMN_REQUESTED_BY = "requested_by"
_COLUMN_BRANCH = "branch"
_COLUMN_CONTINUE_BRANCH = "continue_branch"
_COLUMN_BASE_CHECK = "base_check"
_COLUMN_STATUS = "status"
_COLUMN_RUN_ID = "run_id"
_COLUMN_REASON = "reason"
_COLUMN_SKIP_REASONS = "skip_reasons"
_COLUMN_CREATED_AT = "created_at"
_COLUMN_UPDATED_AT = "updated_at"
_COLUMN_LAUNCHED_AT = "launched_at"
_COLUMN_LAST_CHECKED_AT = "last_checked_at"
_COLUMN_DEDUP_KEY = "dedup_key"
# Retry lineage and provider-quota backoff (migration 005): persisted like the
# file store persists them, so a requeued entry keeps its attempt count (the
# max_retries cap) and its not_before window across a re-read.
_COLUMN_RETRY_OF = "retry_of"
_COLUMN_ATTEMPT = "attempt"
_COLUMN_FAILURE_CAUSE = "failure_cause"
_COLUMN_NOT_BEFORE = "not_before"
_COLUMN_WAIT_REASON = "wait_reason"
# Per-task wall-clock limit (task fc-H2, migration 006).
_COLUMN_TIME_LIMIT_MINUTES = "time_limit_minutes"
# Per-task launch overrides (LHH-QUEUE-HOTRELOAD R6, persisted in R9): ``model``
# is one validated model id; ``roles`` is the create_fleet_run-shaped per-role
# pin set (a dict; the legacy string form of ``roles`` is the trio alias and
# lands in the ``trio`` column instead).  See _MIGRATION_TASK_OVERRIDES_SQL.
_COLUMN_MODEL = "model"
_COLUMN_ROLES = "roles"
# The go-to-market manager (GTM-MANAGER-G1-a, 2026-10-22): the overseer that
# owns the task -- ``overseer1`` or ``overseer1-op``.  Migration 007 adds the
# column; a row written before it (NULL) reads back as the default manager.
_COLUMN_GTM_MANAGER = "gtm_manager"
# Restart-recovery lineage (task easybutt0n-17, migration 009): the successor's
# ``interrupted_run`` (the run whose worker died with the service), the
# original's ``successor`` (the one entry created for it), and the
# ``needs_review`` flag (set when the interrupted run's effects could not be
# determined, so NO successor is created and a human looks at the entry).
# Same persistence story as the file store's JSON.
_COLUMN_INTERRUPTED_RUN = "interrupted_run"
_COLUMN_SUCCESSOR = "successor"
_COLUMN_NEEDS_REVIEW = "needs_review"
# The record-only work-origin block (task easybutt0n-17, migration 010): where
# the work came from -- a YouTrack ticket, a goal-board item, or an ops chore.
# Stored as JSONB so the file store's JSON and this column hold the SAME
# shape; a row written before the column reads back NULL, exactly how the
# file store loads an entry written before the field existed.
_COLUMN_WORK_ORIGIN = "work_origin"
# The finish policy (easybutt0n-440): ``on_finish`` is "ask" (the default, and
# the value a row written before the column reads back as) or "end";
# ``result_files`` is the JSONB list of workspace-relative paths a run with
# "end" must produce.  Both mirror the file store's persistence of
# QueueEntry.on_finish / QueueEntry.result_files (queue.py).
_COLUMN_ON_FINISH = "on_finish"
_COLUMN_RESULT_FILES = "result_files"
# easybutt0n-493 (slice B2): the lost-executor option, ``on_lost_executor`` --
# "continue" (the default, and the value a row written before the column
# reads back as) or "ask"; the two come from ON_LOST_EXECUTOR_CHOICES
# (types.py), there is no second list.  Mirrors the file store's persistence
# of QueueEntry.on_lost_executor (queue.py); a row written before the column
# reads back NULL, exactly how the file store loads an entry written before
# the field existed ("continue").
_COLUMN_ON_LOST_EXECUTOR = "on_lost_executor"
# easybutt0n-440: the CLIENT's own ``requested_by`` text, kept aside when the
# server stamped the VERIFIED identity into ``requested_by`` (an
# ``on_finish = "end"`` enqueue).  Mirrors the file store's persistence of
# QueueEntry.requested_by_claimed (queue.py); a row written before the column
# reads back empty, exactly how the file store loads an entry written before
# the field existed.
_COLUMN_REQUESTED_BY_CLAIMED = "requested_by_claimed"
# The digest of the normalized request the entry was created from
# (easybutt0n-176): 64 hex characters over the fields that decide the work.
_COLUMN_ARG_DIGEST = "arg_digest"
# easybutt0n-176: the ONE advisory lock every enqueue takes; its text is a
# CONSTANT, so the lookup, the name check and the insert are one unit.
_ENQUEUE_LOCK_NAME = "harness.queue.enqueue"
_ENQUEUE_LOCK_TIMEOUT_SECONDS = 10.0
# easybutt0n-176 (C3): the prefix of the advisory lock one run creation takes
# per queue entry, so two callers mirroring the SAME creation write ONE row.
_MIRROR_LOCK_PREFIX = "harness.queue.run_creation"
# easybutt0n-176 (C3b FIX 2): the creation mirror runs on the supervisor's
# ONE worker thread, so the store side keeps its OWN statement and lock
# timeout -- 5 seconds, shorter than the enqueue's -- so one hanging mirror
# call frees the worker after that instead of holding it for ever.
_MIRROR_STATEMENT_TIMEOUT_SECONDS = 5.0
_MIRROR_LOCK_TIMEOUT_SECONDS = 5.0
# easybutt0n-489: taken before the first look at the schema, so two stores that
# start on one empty database set it up one after the other.  Without it the
# second one died on a name the first had just made.
_MIGRATE_LOCK_NAME = "harness.queue.migrate"
# ``requester`` (task 300) still has no column; see ``create``.
_QUEUE_COLUMNS = (
    _COLUMN_QUEUE_ID,
    _COLUMN_NAME,
    _COLUMN_TASK,
    _COLUMN_WORKSPACE,
    _COLUMN_MAX_ROUNDS,
    _COLUMN_TRIO,
    _COLUMN_PRIORITY,
    _COLUMN_REQUESTED_BY,
    _COLUMN_BRANCH,
    _COLUMN_CONTINUE_BRANCH,
    _COLUMN_BASE_CHECK,
    _COLUMN_STATUS,
    _COLUMN_RUN_ID,
    _COLUMN_REASON,
    _COLUMN_SKIP_REASONS,
    _COLUMN_CREATED_AT,
    _COLUMN_UPDATED_AT,
    _COLUMN_LAUNCHED_AT,
    _COLUMN_LAST_CHECKED_AT,
    _COLUMN_DEDUP_KEY,
    _COLUMN_RETRY_OF,
    _COLUMN_ATTEMPT,
    _COLUMN_FAILURE_CAUSE,
    _COLUMN_NOT_BEFORE,
    _COLUMN_WAIT_REASON,
    _COLUMN_TIME_LIMIT_MINUTES,
    _COLUMN_MODEL,
    _COLUMN_ROLES,
    _COLUMN_GTM_MANAGER,
    _COLUMN_INTERRUPTED_RUN,
    _COLUMN_SUCCESSOR,
    _COLUMN_NEEDS_REVIEW,
    _COLUMN_WORK_ORIGIN,
    _COLUMN_ON_FINISH,
    _COLUMN_RESULT_FILES,
    _COLUMN_REQUESTED_BY_CLAIMED,
    _COLUMN_ARG_DIGEST,
    # The list grows at its tail only (see the pin in
    # tests/webapi/test_pg_queue_task_overrides.py): the lost-executor option
    # (easybutt0n-493, slice B2) is appended after the digest -- the last.
    _COLUMN_ON_LOST_EXECUTOR,
)

# LHH-QUEUE-HOTRELOAD R9: the two per-task override columns, applied in-code
# (the round's one-source-file budget keeps the statements next to the column
# list rather than in a migrations/*.sql file).  Same ADD COLUMN IF NOT EXISTS
# pattern as migrations 005/006: a no-op once the columns exist, existing rows
# read back NULL, exactly how the file store loads an entry written before the
# fields existed (both are ``None`` on legacy entries).
_MIGRATION_TASK_OVERRIDES_SQL = """\
-- LHH-QUEUE-HOTRELOAD R9: per-task launch overrides (model/roles) on the
-- Postgres queue backend, mirroring the file store's persistence of
-- QueueEntry.model / QueueEntry.roles (queue.py R6).
ALTER TABLE harness.queue
    ADD COLUMN IF NOT EXISTS model VARCHAR(256),
    ADD COLUMN IF NOT EXISTS roles JSONB;
"""

# Task easybutt0n-17: the restart-recovery lineage columns, applied in-code
# (same pattern and same single committed unit as _MIGRATION_TASK_OVERRIDES_SQL).
# A no-op once the columns exist; a row written before them reads back NULL /
# false, exactly how the file store loads an entry written before the fields
# existed.
#
# Migration NUMBERING: the migrations/*.sql files are numbered 001..008 (008 is
# the queue migration tombstone, PR #173).  This in-code statement continues
# that sequence as 009 so the two do not claim the same number; it is applied
# in the same committed unit as the file migrations above, so a store connect
# can never leave a schema that accepts the old columns but not the new ones.
_MIGRATION_RESTART_RECOVERY_SQL = """\
-- easybutt0n-17 (migration 009): restart-recovery lineage on the Postgres
-- queue backend, mirroring the file store's persistence of
-- QueueEntry.interrupted_run / QueueEntry.successor / QueueEntry.needs_review
-- (queue.py).
ALTER TABLE harness.queue
    ADD COLUMN IF NOT EXISTS interrupted_run VARCHAR(128),
    ADD COLUMN IF NOT EXISTS successor VARCHAR(64),
    ADD COLUMN IF NOT EXISTS needs_review BOOLEAN NOT NULL DEFAULT FALSE;
"""

# easybutt0n-17 (migration 010): the record-only work-origin block on the
# Postgres queue backend, mirroring the file store's persistence of
# QueueEntry.work_origin (queue.py).  JSONB, so the column holds the SAME
# shape as the file store's JSON: {"kind": ..., "ticket": ..., "goal_ref": ...}.
# A no-op once the column exists; a row written before it reads back NULL,
# exactly how the file store loads an entry written before the field existed.
_MIGRATION_WORK_ORIGIN_SQL = """\
-- easybutt0n-17 (migration 010): the optional, record-only work-origin
-- block on the Postgres queue backend, mirroring the file store's
-- persistence of QueueEntry.work_origin (queue.py).
ALTER TABLE harness.queue
    ADD COLUMN IF NOT EXISTS work_origin JSONB;
"""

# easybutt0n-440: the finish-policy columns on the Postgres queue backend,
# mirroring the file store's persistence of QueueEntry.on_finish and
# QueueEntry.result_files (queue.py).  Same ADD COLUMN IF NOT EXISTS pattern:
# a no-op once the columns exist; a row written before them reads back NULL
# and NULL, exactly how the file store loads an entry written before the
# fields existed ("ask" and an empty list).
_MIGRATION_ON_FINISH_SQL = """\
-- easybutt0n-440: the finish policy (on_finish) and the result files a run
-- with on_finish='end' must produce, on the Postgres queue backend.
ALTER TABLE harness.queue
    ADD COLUMN IF NOT EXISTS on_finish VARCHAR(16),
    ADD COLUMN IF NOT EXISTS result_files JSONB;
"""

# easybutt0n-493 (slice B2): the lost-executor option on the Postgres queue
# backend, mirroring the file store's persistence of QueueEntry.on_lost_executor
# (queue.py).  Same ADD COLUMN IF NOT EXISTS pattern as the on_finish column
# above: a no-op once the column exists; a row written before it reads back
# NULL and the entry loads as "continue", exactly how the file store loads an
# entry written before the field existed.
_MIGRATION_ON_LOST_EXECUTOR_SQL = """\
-- easybutt0n-493 (slice B2): what happens when the run's executor is lost
-- (on_lost_executor: "continue" or "ask"), on the Postgres queue backend.
ALTER TABLE harness.queue
    ADD COLUMN IF NOT EXISTS on_lost_executor VARCHAR(16);
"""

# easybutt0n-440: the client's own ``requested_by`` text, kept aside when the
# server stamped the VERIFIED identity into ``requested_by`` (an
# ``on_finish = "end"`` enqueue).  Mirrors the file store's persistence of
# QueueEntry.requested_by_claimed (queue.py).  Same ADD COLUMN IF NOT EXISTS
# pattern: a no-op once the column exists; a row written before it reads back
# empty, exactly how the file store loads an entry written before the field
# existed.
_MIGRATION_REQUESTED_BY_CLAIMED_SQL = """\
-- easybutt0n-440: the client's own requested_by text, kept aside when the
-- verified identity was stamped into requested_by (on_finish='end').
ALTER TABLE harness.queue
    ADD COLUMN IF NOT EXISTS requested_by_claimed VARCHAR(256);
"""

# Same bound the file store applies in ``QueueStore.requeue``.
_MAX_WAIT_REASON_CHARS = 64


def _entry_values(entry: QueueEntry) -> list[Any]:
    """One row's values in ``_QUEUE_COLUMNS`` order (the single source for
    INSERT and UPDATE, so a new column cannot be written by one and not the
    other)."""
    from .queue import (  # lazy: import cycle
        DEFAULT_GTM_MANAGER,
        DEFAULT_ON_FINISH,
        DEFAULT_ON_LOST_EXECUTOR,
        GTM_MANAGERS,
        ON_FINISH_VALUES,
        ON_LOST_EXECUTOR_CHOICES,
    )

    not_before = entry.not_before
    if isinstance(not_before, bool) or not isinstance(not_before, (int, float)):
        not_before = None
    wait_reason = entry.wait_reason
    if not_before is None or not wait_reason:
        wait_reason = None
    else:
        wait_reason = str(wait_reason)[:_MAX_WAIT_REASON_CHARS]
    attempt = entry.attempt
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        attempt = 1
    time_limit = getattr(entry, "time_limit_minutes", None)
    if isinstance(time_limit, bool) or not isinstance(time_limit, int) or time_limit < 1:
        time_limit = None
    # R9 per-task launch overrides.  ``model`` is stored as-validated at
    # enqueue/edit (persistence never re-validates against the live list, so
    # a queued task survives a changing gateway list); the shape guard only
    # keeps a hand-built entry from writing a non-string.  ``roles`` is the
    # dict pin set serialised like ``skip_reasons`` (``json.dumps`` into the
    # JSONB column), ``None`` when the entry carries no pins -- an empty dict
    # is kept verbatim so the file store's on-disk shape round-trips 1:1.
    model = getattr(entry, "model", None)
    if not isinstance(model, str) or not model.strip():
        model = None
    else:
        model = model.strip()
    roles = getattr(entry, "roles", None)
    roles_json = json.dumps(roles) if isinstance(roles, dict) else None
    # The go-to-market manager (GTM-MANAGER-G1-a).  Stored as validated at
    # enqueue (persistence never re-validates, so a queued task survives a
    # change of the known set); the shape guard only keeps a hand-built entry
    # from writing something that is not one of the two managers.  A missing
    # or unknown value falls back to the default manager, so the column is
    # never NULL for a row the store wrote.
    gtm_manager = getattr(entry, "gtm_manager", None)
    if not isinstance(gtm_manager, str) or gtm_manager.strip() not in GTM_MANAGERS:
        gtm_manager = DEFAULT_GTM_MANAGER
    else:
        gtm_manager = gtm_manager.strip()
    # The record-only work-origin block (task easybutt0n-17).  Serialised into
    # the JSONB column exactly like ``skip_reasons``/``roles``: the dict is
    # stored verbatim so the column holds the SAME shape as the file store's
    # JSON and a re-read round-trips it 1:1.  ``None`` when the entry carries
    # no block (a legacy row, or an entry enqueued without one); a non-dict
    # never reaches the column (the enqueue path validated it already, so
    # this only guards a hand-built entry).
    work_origin = getattr(entry, "work_origin", None)
    work_origin_json = json.dumps(work_origin) if isinstance(work_origin, dict) else None
    # The finish policy (easybutt0n-440).  ``on_finish`` is stored as the two
    # known values; anything else falls back to the default so the column is
    # never NULL for a row the store wrote and never holds a value the
    # enqueue path refused.  ``result_files`` is JSONB, the same shape as the
    # file store's JSON.
    on_finish = getattr(entry, "on_finish", None)
    if not isinstance(on_finish, str) or on_finish.strip() not in ON_FINISH_VALUES:
        on_finish = DEFAULT_ON_FINISH
    else:
        on_finish = on_finish.strip()
    result_files = getattr(entry, "result_files", None)
    result_files_json = (
        json.dumps([str(item) for item in result_files])
        if isinstance(result_files, (list, tuple)) and result_files
        else None
    )
    # The lost-executor option (easybutt0n-493, slice B2), exactly like
    # ``on_finish`` two lines up: stored as the two known values (the one
    # list, ON_LOST_EXECUTOR_CHOICES); anything else falls back to the
    # default so the column is never NULL for a row the store wrote and
    # never holds a value the enqueue path refused.
    on_lost_executor = getattr(entry, "on_lost_executor", None)
    if (
        not isinstance(on_lost_executor, str)
        or on_lost_executor.strip() not in ON_LOST_EXECUTOR_CHOICES
    ):
        on_lost_executor = DEFAULT_ON_LOST_EXECUTOR
    else:
        on_lost_executor = on_lost_executor.strip()
    arg_digest = getattr(entry, "arg_digest", None)  # easybutt0n-176: NULL if none
    return [
        entry.queue_id,
        entry.name,
        entry.task,
        entry.workspace,
        entry.max_rounds,
        entry.trio,
        entry.priority,
        entry.requested_by,
        entry.branch,
        entry.continue_branch,
        entry.base_check,
        entry.status,
        entry.run_id,
        entry.reason,
        json.dumps(entry.skip_reasons),
        entry.created_at,
        entry.updated_at,
        entry.launched_at,
        entry.last_checked_at,
        entry.dedup_key,
        entry.retry_of,
        attempt,
        entry.failure_cause,
        float(not_before) if not_before is not None else None,
        wait_reason,
        time_limit,
        model,
        roles_json,
        gtm_manager,
        getattr(entry, "interrupted_run", None),
        getattr(entry, "successor", None),
        bool(getattr(entry, "needs_review", False)),
        work_origin_json,
        on_finish,
        result_files_json,
        getattr(entry, "requested_by_claimed", None) or None,
        arg_digest,
        on_lost_executor,  # easybutt0n-493: appended last, like the digest
    ]


class _Txn:
    """One unit of work on the store's connection, shaped like the calls the
    store makes (``execute`` / ``fetchone`` / ``fetchall`` / ``commit``).

    psycopg 3 closes a connection at the end of ``with connection:`` and a
    connection has no ``fetchall``, so the store's ``with self._txn() as txn``
    blocks could never run against a real server (every PG test skipped at
    ``counts()``).  This wrapper runs the block on a cursor, commits on a clean
    exit (which also ends a read's implicit transaction, so the connection is
    never left idle in transaction) and rolls back on an exception.
    """

    def __init__(self, conn: Any, lock: Any = None) -> None:
        self._conn = conn
        self._cur: Any = None
        # The threads of one store share ONE connection, and for the server that
        # is one session: without this lock their statements land in the same
        # transaction, any commit ends it for all of them, and an advisory lock
        # one thread holds is granted to the next (easybutt0n-176).
        self._lock = lock if lock is not None else nullcontext()

    def __enter__(self) -> "_Txn":
        self._lock.__enter__()
        try:
            self._cur = self._conn.cursor()
        except BaseException:
            self._lock.__exit__(None, None, None)
            raise
        return self

    def execute(self, sql: str, params: Any = None) -> "_Txn":
        self._cur.execute(sql, params)
        return self

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()

    def commit(self) -> None:
        self._conn.commit()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            try:
                self._cur.close()
            except Exception:
                pass
            self._lock.__exit__(None, None, None)
        return False


class OperationalError(RuntimeError):
    """Raised when the Postgres backend is unavailable or the query fails."""


def _pg_connect(database_url: str, **options: Any) -> Any:
    try:
        # Imported lazily so hosts without psycopg still import this module.
        from psycopg import connect
    except ImportError as exc:  # pragma: no cover - driver absent
        raise OperationalError(
            "psycopg is not installed; install it to use the Postgres queue store"
        ) from exc
    url = _resolve_connection_url(database_url)
    try:
        return connect(url, **options)
    except Exception as exc:  # pragma: no cover - host/credential dependent
        raise OperationalError(f"cannot connect to Postgres: {exc}") from exc


def _resolve_connection_url(database_url: str) -> str:
    """Build the connection URL from the config URL and the env-supplied password.

    The URL (host, schema, database) comes from ``database_url`` in config; the
    password comes only from the ``LH_HARNESS_DB_PASSWORD`` environment variable --
    never baked into config, a migration, a fixture, a doc, or a commit.  If the URL
    already carries a password it wins, so this only supplies the credential when
    the URL is missing one.
    """
    password = os.environ.get("LH_HARNESS_DB_PASSWORD") or None
    if not password:
        return database_url
    if "password=" in database_url:
        return database_url
    parsed = urlsplit(database_url)
    if not parsed.username or not parsed.password:
        return f"{database_url}?password={password}"
    # URL already has a user/password; do not clobber it with the env password.
    return database_url


def _pg_end_reason_word(cause: Any) -> str:
    """The end-reason word of a failure text, or "" when it is not one.

    easybutt0n-440: a run that ended WITHOUT asking (``on_finish="end"``) and
    did not succeed is never retried -- the file store refuses to create a
    successor, and this store refuses it the same way.

    The reason the launcher hands over is the JOINED text
    (``abort_reason | failure_reason | <runtime signals> | run <status>``),
    so the end reason sits in ONE of the pipe-separated parts, not
    necessarily in the first one.  A run that stalled once and then ran out
    of rounds ends with ``max_rounds | max_rounds | NO_OUTPUT_STALL | run
    failed``: reading only the leading word of the whole text would miss
    the end reason and let this store create a successor for a run that
    already said it could not do anything more.

    Only the word of a segment counts when it matches EXACTLY, so a file name
    that looks like a provider rate limit (``result_missing:
    rate_limit_429.json``) can never make this end look retryable.

    The text is split on the PIPE sign and each part is then split on the
    COLON, so every segment of every part is a candidate.  That also covers
    a text that carries a prefix of its own (``run failed:
    result_missing: rate_limit_429.json``), where the end reason is the
    second colon-segment of the first pipe-part.

    The rule is the file store's (``queue.py::_end_reason_word``); this
    copy is the same rule, so the two stores cannot disagree about it.
    """

    from .queue import ON_FINISH_END_REASONS

    text = str(cause or "").strip().lower()
    if not text:
        return ""
    for part in text.split("|"):
        for segment in part.split(":"):
            word = segment.strip()
            if word in ON_FINISH_END_REASONS:
                return word
    return ""


class PgQueueStore:
    """Postgres-backed store for queue entries.

    The public surface matches :class:`QueueStore` exactly:
    ``create`` / ``list`` / ``get`` / ``update`` / ``delete`` /
    ``set_priority`` / ``mark_launched`` / ``mark_done`` / ``mark_failed`` /
    ``record_skip`` / ``counts``.  ``_normalize_request`` and ``QueueEntry``
    validation live in ``queue.py`` so the two stores reject the same bad input.
    """

    # The columns of THIS database; ``__init__`` replaces it after one look.
    _cols: tuple[str, ...] = _QUEUE_COLUMNS
    # One transaction at a time on this store's connection; ``__init__`` gives
    # every store a lock of its own.
    _conn_lock: Any = threading.RLock()

    def __init__(self, database_url: str) -> None:
        if not isinstance(database_url, str) or not database_url:
            raise ValueError("database_url is required")
        self.database_url = database_url
        self._conn = _pg_connect(database_url)
        self._conn_lock = threading.RLock()
        self._mirror_conn: Any = None
        self._mirror_conn_lock = threading.RLock()
        self._migrate()
        self._cols = self._queue_columns()  # easybutt0n-176: probed once

    def _values(self, entry: QueueEntry) -> list[Any]:
        """One row's values in ``self._cols`` order, for this database."""
        return [value for column, value in zip(_QUEUE_COLUMNS, _entry_values(entry)) if column in self._cols]

    def _queue_columns(self) -> tuple[str, ...]:
        """The columns this database has: with or without the digest column.

        The code and the migration do not arrive at the same moment, so a
        database without the column must still work: the store then writes
        its entries WITHOUT the digest and says so ONCE.
        """
        try:
            with self._txn() as txn:
                txn.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = 'harness' AND table_name = 'queue' AND column_name = %s", (_COLUMN_ARG_DIGEST,))
                has_column = bool(txn.fetchall())
        except Exception as exc:  # noqa: BLE001 - an open question must not stop the queue
            # Unknown counts as absent: without the column every statement still
            # works on both kinds of database, with it all of them could fail.
            logger.warning("could not look for the %s column, entries are created without an argument digest: %s", _COLUMN_ARG_DIGEST, exc)
            return tuple(c for c in _QUEUE_COLUMNS if c != _COLUMN_ARG_DIGEST)
        if not has_column:
            logger.warning("harness.queue has no %s column yet: entries are created without an argument digest until the migration adds it", _COLUMN_ARG_DIGEST)
        return _QUEUE_COLUMNS if has_column else tuple(c for c in _QUEUE_COLUMNS if c != _COLUMN_ARG_DIGEST)

    def _txn(self) -> _Txn:
        return _Txn(self._conn, self._conn_lock)

    def _connect_mirror(self) -> Any:
        """Open the creation mirror's own connection; bounded like its statements.

        One session more per service.  ``tcp_user_timeout`` ends a call whose
        server vanished without a word: the statement timeout lives on the
        server and could not.
        """
        seconds = int(_MIRROR_LOCK_TIMEOUT_SECONDS)
        return _pg_connect(self.database_url, connect_timeout=seconds, tcp_user_timeout=seconds * 1000)

    def _reopen_a_dead_mirror_connection(self) -> None:
        """A kept session the server has ended is noticed BEFORE it is used.

        Without this the first mirror after a server restart fails and only the
        second works.  One round trip per mirror call, on the worker thread; a
        lock timeout is no dead session and is never repeated here.
        """
        try:
            with _Txn(self._mirror_conn) as probe:
                probe.execute("SELECT 1")
        except Exception:  # noqa: BLE001 - whatever is wrong with it, take a new one
            self.close_mirror()
            self._mirror_conn = self._connect_mirror()

    def close_mirror(self) -> None:
        """End the mirror's session; the next mirror call opens a new one."""
        with self._mirror_conn_lock:
            old, self._mirror_conn = self._mirror_conn, None
            if old is not None:
                try:
                    old.close()
                except Exception:  # noqa: BLE001 - it is thrown away either way
                    pass

    @contextmanager
    def _mirror_txn(self) -> Iterator[_Txn]:
        """One transaction on the mirror's OWN connection (easybutt0n-176, C3b).

        The mirror is best effort and may wait for a lock.  On the store's one
        connection it would hold ``_conn_lock`` for that time, and an enqueue
        could not even begin: measured on PostgreSQL 16, 4.7 seconds.  So it
        gets a session of its own, opened by the first mirror call.  Any failure
        closes it, and the next call opens a new one: a dead session must not
        stop every later mirror.
        """
        with self._mirror_conn_lock:
            if self._mirror_conn is None:
                self._mirror_conn = self._connect_mirror()
            else:
                self._reopen_a_dead_mirror_connection()
            try:
                with _Txn(self._mirror_conn) as txn:
                    yield txn
            except BaseException:
                self.close_mirror()
                raise

    def _migrate(self) -> None:
        """Apply the queue migrations idempotently on first connect.

        Migrations live under the repository ``migrations/`` directory and are
        ordered by filename.  Each file is a schema statement batch that is a
        no-op if the objects already exist.  Runs inside a transaction so a
        partial file never leaves the schema half-applied.
        """
        try:
            with self._txn() as txn:
                txn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (_MIGRATE_LOCK_NAME,))
                self._ensure_schema(txn)
                for sql in self._read_migrations():
                    txn.execute(sql)
                # LHH-QUEUE-HOTRELOAD R9: the per-task override columns are
                # applied in-code (see _MIGRATION_TASK_OVERRIDES_SQL) inside
                # the same single committed unit as the file migrations, so a
                # store connect can never leave a schema that accepts the old
                # columns but not the new ones.
                txn.execute(_MIGRATION_TASK_OVERRIDES_SQL)
                # easybutt0n-17: the restart-recovery lineage columns, in the
                # same single committed unit as the migrations above.
                txn.execute(_MIGRATION_RESTART_RECOVERY_SQL)
                # easybutt0n-17: the record-only work-origin column, in the
                # same single committed unit as the migrations above.
                txn.execute(_MIGRATION_WORK_ORIGIN_SQL)
                # easybutt0n-440: the finish-policy columns, in the same single
                # committed unit as the migrations above.
                txn.execute(_MIGRATION_ON_FINISH_SQL)
                # easybutt0n-493 (slice B2): the lost-executor option column,
                # in the same single committed unit as the migrations above.
                txn.execute(_MIGRATION_ON_LOST_EXECUTOR_SQL)
                # easybutt0n-440: the claimed-requested_by column, in the same
                # single committed unit as the migrations above.
                txn.execute(_MIGRATION_REQUESTED_BY_CLAIMED_SQL)
                txn.commit()
        except Exception as exc:
            raise OperationalError(f"migration failed: {exc}") from exc

    @staticmethod
    def _ensure_schema(txn: _Txn) -> None:
        """The ``harness`` schema, made when an empty database has none.

        Looked for first: ``CREATE SCHEMA IF NOT EXISTS`` asks for the right to
        create even when the schema is there, and a role may not have it.
        """
        txn.execute("SELECT 1 FROM pg_namespace WHERE nspname = 'harness'")
        if txn.fetchall():
            return
        try:
            txn.execute("CREATE SCHEMA harness")
        except Exception as exc:
            raise OperationalError(
                "the database has no schema 'harness' and this role could not create it; "
                f"run CREATE SCHEMA harness as its owner: {exc}"
            ) from exc

    @staticmethod
    def _read_migrations() -> list[str]:
        """Return the ordered list of migration SQL strings for the queue schema.

        Migrations live under the repository ``migrations/`` directory (``harness``
        schema), not next to this module, so the search is anchored to the repo root
        and falls back to the in-package location for a fresh checkout.  Ordering is
        by filename so ``001_harness_queue`` runs before ``002_harness_queue_events``.
        """
        import importlib.util

        spec = importlib.util.find_spec("lh_harness.pg_queue")
        if spec is None or spec.origin is None:
            raise OperationalError("could not locate lh_harness.pg_queue for migrations")
        module_dir = os.path.dirname(spec.origin)
        repo_root = os.path.dirname(os.path.dirname(module_dir))
        candidates = (
            os.path.join(repo_root, "migrations"),
            os.path.join(module_dir, "..", "migrations"),
        )
        migrations_dir = next((dir for dir in candidates if os.path.isdir(dir)), None)
        if migrations_dir is None:
            raise OperationalError(
                "migrations directory not found under the repo root or next to lh_harness.pg_queue"
            )
        entries = sorted(
            name for name in os.listdir(migrations_dir) if name.endswith(".sql")
        )
        sqls: list[str] = []
        for name in entries:
            path = os.path.join(migrations_dir, name)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    sqls.append(fh.read())
            except OSError as exc:
                raise OperationalError(f"could not read migration {name}: {exc}") from exc
        return sqls

    def _row_to_entry(self, row: tuple[Any, ...], *, for_resume: bool = False) -> QueueEntry | None:
        """Build a QueueEntry from a fetched row, rejecting anything malformed."""
        from .queue import QueueEntry, _VALID_STATUS  # lazy: see TYPE_CHECKING note

        try:
            cols = self._cols
            values = [self._cast(row[i], c) for i, c in enumerate(cols)]
            entry = QueueEntry.from_dict(dict(zip(cols, values)))
            if entry.status not in _VALID_STATUS:
                raise ValueError("unknown queue entry status")
        except (IndexError, TypeError, ValueError) as exc:
            if for_resume:
                raise ValueError("unreadable queue entry row") from exc
            return None
        return entry

    # -- create ---------------------------------------------------------------

    def create(
        self,
        body: dict[str, Any],
        *,
        observed_addr: str | None = None,
        verified_caller: str | None = None,
        requested_by_claimed: str = "",
        model_fetch: Any = None,
        settings_runtime: Any = None,
    ) -> QueueEntry:
        """Create a queue entry, de-duplicating by ``dedup_key`` when supplied.

        Idempotent-enqueue semantics mirror the file store exactly.

        Task 300: the requester block is validated (strict/legacy) and stamped
        exactly like the file store, and returned on the entry.  It is NOT yet
        persisted: ``harness.queue`` has no requester column, so a re-read loads
        ``requester=None``.  Adding the column is a schema migration tracked as
        follow-up work; the file store (CT110's backend) persists it fully.

        LHH-QUEUE-HOTRELOAD (R6 enqueues, R9 persistence): the per-task
        ``model``/``roles`` overrides go through the exact file-store
        preflight -- live-list validation for ``model`` and the
        all-or-nothing settings-audit requirement, both BEFORE the dedup
        lookup and the insert, so an unvalidated or unaudited override never
        persists and never resolves to an existing entry -- and one settings
        audit row lands after the insert.  ``model_fetch``/``settings_runtime``
        are the file-store create's own injectable seams (the MCP dispatcher
        passes both), so the two stores now take identical create calls; the
        override columns themselves (see _MIGRATION_TASK_OVERRIDES_SQL) make
        the overrides survive a re-read exactly as the file store's JSON does.
        """
        from .queue import (  # lazy: see TYPE_CHECKING note
            _AUDIT_STORE_UNAVAILABLE,
            _audit_enqueue_overrides,
            _enqueue_audit_store,
            _normalize_request,
            _service_unavailable,
            _stamp_requester,
            _validate_model_live,
            compute_arg_digest,
        )

        params = _normalize_request(body, requested_by_claimed=requested_by_claimed)
        if params.get("requester") is not None:
            params["requester"] = _stamp_requester(
                params["requester"], observed_addr=observed_addr, verified_caller=verified_caller
            )
        # R6 preflight, copied 1:1 from the file store's create: live-list
        # membership for the model override, and a settings store able to
        # record the audit row -- both before the dedup lookup.
        model = params.get("model")
        roles = params.get("roles")
        if model is not None:
            _validate_model_live(model, model_fetch)
        audit_store = None
        if model is not None or roles is not None:
            audit_store, store_error = _enqueue_audit_store(settings_runtime)
            if audit_store is None:
                raise _service_unavailable(store_error or _AUDIT_STORE_UNAVAILABLE)
        dedup_key = params.get("dedup_key")
        now = time.time()
        queue_id = f"q-{uuid.uuid4().hex[:16]}"
        from .queue import QueueEntry  # lazy: see TYPE_CHECKING note

        arg_digest = compute_arg_digest(params)  # easybutt0n-176: as the file store
        entry = QueueEntry.from_dict(
            {
                "queue_id": queue_id,
                "created_at": now,
                "updated_at": now,
                "status": "pending",
                **params,
                "skip_reasons": [],
                "arg_digest": arg_digest,
            }
        )
        if _COLUMN_ARG_DIGEST not in self._cols:  # easybutt0n-176: without the column
            entry.arg_digest = None  # the entry is created WITHOUT a digest
        values = self._values(entry)
        # Form-like intake (2026-10-11): refuse a second non-terminal entry
        # with the same normalized task name (see the file store's note).
        from .queue import DuplicateQueueEntryError, normalize_task_name  # lazy: TYPE_CHECKING note

        try:
            # easybutt0n-176: the lookup, the name check and the INSERT are ONE
            # unit under ONE transaction-wide advisory lock, so two equal enqueues
            # at the same moment give ONE entry.  The server frees the lock at
            # commit, rollback or connection loss; the wait is bounded.
            with self._txn() as txn:
                self._lock_enqueue(txn)
                if dedup_key:
                    found = self._find_non_terminal_by_dedup(dedup_key, txn)
                    if found is not None:
                        # The early return ends the transaction too, so the second
                        # equal request gets the FIRST entry back.
                        return found

                if entry.name and not dedup_key:
                    wanted = normalize_task_name(entry.name)
                    if wanted:
                        txn.execute(
                            f"SELECT {_comma_select(self._cols)} FROM harness.queue WHERE "
                            "status IN ('pending', 'launched', 'blocked') ORDER BY created_at ASC"
                        )
                        for row in txn.fetchall():
                            other = self._row_to_entry(row)
                            if other is not None and normalize_task_name(other.name) == wanted:
                                raise DuplicateQueueEntryError(other)
                txn.execute(
                    "INSERT INTO harness.queue (" + ", ".join(self._cols) + ") VALUES (" + ", ".join(["%s"] * len(self._cols)) + ")",
                    values,
                )
        except Exception as exc:
            # A refused duplicate is the caller's answer, not a failure: 409.
            if isinstance(exc, DuplicateQueueEntryError):
                raise
            raise OperationalError(f"could not create queue entry: {exc}") from exc
        if audit_store is not None:
            _audit_enqueue_overrides(
                audit_store,
                actor=verified_caller or entry.requested_by or "enqueue",
                queue_id=queue_id,
                model=model,
                roles=roles,
            )
        return entry

    @staticmethod
    def _lock_enqueue(txn: Any) -> None:
        """Take the one enqueue lock for the rest of this transaction; the wait is bounded."""
        txn.execute(f"SET LOCAL lock_timeout = '{_ENQUEUE_LOCK_TIMEOUT_SECONDS:g}s'")
        txn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (_ENQUEUE_LOCK_NAME,))

    def _lock_run_creation(self, txn: Any, queue_id: str) -> None:
        """Take the creation lock of ONE queue entry for this transaction.

        Same shape as :meth:`_lock_enqueue`: a bounded wait, then the
        ``pg_advisory_xact_lock`` on the entry's own text, so two callers that
        mirror the same creation at once write ONE row (easybutt0n-176).

        easybutt0n-176 (C3b FIX 2): the mirror runs on the supervisor's ONE
        worker thread, so the transaction bounds ITSELF -- both the statement
        and the lock timeout are 5 seconds -- and a hanging call frees the
        worker instead of holding it for ever.  The lock is taken BEFORE the
        presence select: two mirrors of one receipt would otherwise both see
        no row and both insert.
        """
        txn.execute(f"SET LOCAL statement_timeout = '{int(_MIRROR_STATEMENT_TIMEOUT_SECONDS * 1000):d}ms'")
        txn.execute(f"SET LOCAL lock_timeout = '{_MIRROR_LOCK_TIMEOUT_SECONDS:g}s'")
        txn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"{_MIRROR_LOCK_PREFIX}.{queue_id}",))

    def mirror_run_creation(self, record: dict[str, Any]) -> str:
        """Mirror one durable run-creation receipt into ``harness.queue_events``.

        The file record ``create_run`` wrote stays the source; this stores a
        row next to it for every creation that belongs to a queue entry
        (easybutt0n-176, C3 letter a):

        * ``"no_queue_entry"`` -- the record has no ``queue_id``, or
          ``harness.queue`` has no row for it.  ``queue_events.queue_id`` is
          NOT NULL and references ``harness.queue``, so such a run can have
          NO row; the repair counts it and moves on.
        * ``"present"`` -- the row is already there (same event, same queue
          id, same payload run id and state); a crash that lost nothing is a
          no-op.
        * ``"written"`` -- the row was inserted.

        The whole check-and-write runs in ONE transaction under the per-entry
        advisory lock, so the answer is stable for concurrent callers.
        """
        queue_id = record.get("queue_id")
        if not isinstance(queue_id, str) or not queue_id:
            return "no_queue_entry"
        run_id = record.get("run_id")
        state = record.get("state")
        created_at = record.get("created_at")
        completed_at = record.get("completed_at")
        # ts is created_at for "creating" and completed_at for "completed";
        # the payload carries timestamps, so the row needs no separate read.
        ts = completed_at if state == "completed" else created_at
        key = record.get("key")
        payload = {
            "run_id": run_id,
            "state": state,
            "fingerprint": record.get("fingerprint"),
            # The receipt's idempotency key itself is caller data; only its
            # digest leaves the store.
            "key_sha256": hashlib.sha256(str(key).encode("utf-8")).hexdigest() if key is not None else None,
            "created_at": created_at,
            "completed_at": completed_at,
        }
        try:
            host = socket.gethostname()
        except Exception:
            host = ""
        try:
            with self._mirror_txn() as txn:
                self._lock_run_creation(txn, queue_id)
                txn.execute("SELECT 1 FROM harness.queue WHERE queue_id = %s", (queue_id,))
                if not txn.fetchall():
                    return "no_queue_entry"
                txn.execute(
                    "SELECT 1 FROM harness.queue_events "
                    "WHERE event = %s AND queue_id = %s "
                    "AND payload->>'run_id' = %s AND payload->>'state' = %s",
                    ("run_creation", queue_id, run_id, state),
                )
                if txn.fetchall():
                    return "present"
                txn.execute(
                    "INSERT INTO harness.queue_events (host, queue_id, ts, event, actor, rationale, payload) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (host, queue_id, ts, "run_creation", "", "", json.dumps(payload)),
                )
                txn.commit()
        except Exception as exc:
            raise OperationalError(f"could not mirror run creation: {exc}") from exc
        return "written"

    def _find_non_terminal_by_dedup(self, dedup_key: str, txn: Any = None) -> QueueEntry | None:
        """Return the non-terminal entry currently holding ``dedup_key``, if any.

        A non-terminal entry is one whose dedup key stays "in use" -- pending,
        launched, or blocked (see ``_NON_TERMINAL_STATUS`` in queue.py).  The
        whole row is read, so the caller gets the same complete entry the file
        store returns (a partial ``QueueEntry`` cannot even be constructed).
        """
        from .queue import _NON_TERMINAL_STATUS  # lazy: see TYPE_CHECKING note

        try:
            # easybutt0n-176: with a ``txn`` the lookup runs in the CALLER's
            # transaction, which is how the enqueue holds the lookup, the name
            # check and the insert in ONE unit.
            with (nullcontext(txn) if txn is not None else self._txn()) as txn:
                txn.execute(
                    f"SELECT {_comma_select(self._cols)} FROM harness.queue "
                    "WHERE dedup_key = %s AND status IN (%s, %s, %s) "
                    "ORDER BY created_at",
                    (dedup_key, "pending", "launched", "blocked"),
                )
                rows = txn.fetchall()
        except Exception as exc:
            raise OperationalError(f"could not look up dedup entry: {exc}") from exc
        for row in rows:
            entry = self._row_to_entry(row)
            if entry is not None and entry.status in _NON_TERMINAL_STATUS:
                return entry
        return None

    # -- list / get -----------------------------------------------------------

    def list(self) -> list[QueueEntry]:
        entries: list[QueueEntry] = []
        try:
            with self._txn() as txn:
                txn.execute(f"SELECT {_comma_select(self._cols)} FROM harness.queue")
                rows = txn.fetchall()
        except Exception as exc:
            raise OperationalError(f"could not list queue entries: {exc}") from exc
        for row in rows:
            entry = self._row_to_entry(row)
            if entry is not None:
                entry._project_arg_digest = False  # easybutt0n-176: the LIST
                entries.append(entry)
        entries.sort(key=lambda item: (-item.priority, item.created_at))
        return entries

    def get(self, queue_id: str) -> QueueEntry | None:
        try:
            with self._txn() as txn:
                txn.execute(
                    f"SELECT {_comma_select(self._cols)} FROM harness.queue WHERE queue_id = %s",
                    (queue_id,),
                )
                row = txn.fetchone()
        except Exception as exc:
            raise OperationalError(f"could not read queue entry: {exc}") from exc
        if row is None:
            return None
        return self._row_to_entry(row)

    def get_for_resume(self, queue_id: str) -> QueueEntry | None:
        """A malformed persisted row is unreadable, never an absent profile."""
        try:
            with self._txn() as txn:
                txn.execute(
                    f"SELECT {_comma_select(self._cols)} FROM harness.queue WHERE queue_id = %s",
                    (queue_id,),
                )
                row = txn.fetchone()
        except Exception as exc:
            raise OperationalError(f"could not read queue entry: {exc}") from exc
        if row is None:
            return None
        try:
            return self._row_to_entry(row, for_resume=True)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"unreadable queue entry {queue_id!r}") from exc

    @staticmethod
    def _cast(value: Any, column: str) -> Any:
        """Coerce a Postgres row value to the type QueueEntry expects.

        ``None`` (SQL NULL) round-trips to the dataclass default: ``None`` for
        the optional columns, ``launched_at`` and ``last_checked_at`` included
        (not launched is not "launched at 0"), and ``0.0`` for the columns every
        entry has.
        """
        if column == "roles":
            # R9: the JSONB pin set -- psycopg decodes it to a dict itself;
            # a raw string is decoded explicitly.  Anything that is not a
            # dict round-trips to None, the same "entry carries no pins"
            # state NULL models.
            if value is None:
                return None
            if isinstance(value, dict):
                return value
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                except (json.JSONDecodeError, TypeError):
                    return None
                return parsed if isinstance(parsed, dict) else None
            return None
        if column == "work_origin":
            # easybutt0n-17: the record-only work-origin block.  psycopg
            # decodes JSONB itself; a raw string is decoded explicitly.
            # Anything that is not a dict round-trips to None -- the same
            # "entry carries no work origin" state a NULL column models.
            if value is None:
                return None
            if isinstance(value, dict):
                return value
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                except (json.JSONDecodeError, TypeError):
                    return None
                return parsed if isinstance(parsed, dict) else None
            return None
        if column == "result_files":
            # easybutt0n-440: the result files a run with on_finish='end' must
            # produce.  psycopg decodes JSONB itself; a raw string is decoded
            # explicitly.  Anything that is not a list of strings round-trips
            # to an empty list -- the same "entry carries no result files"
            # state a NULL column models.
            if value is None:
                return []
            if isinstance(value, list):
                return [str(item) for item in value]
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                except (json.JSONDecodeError, TypeError):
                    return []
                if isinstance(parsed, list):
                    return [str(item) for item in parsed]
            return []
        if column == "skip_reasons":
            if value is None:
                return []
            if isinstance(value, list):  # psycopg decodes JSONB itself
                return value
            try:
                parsed = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                return []
            return parsed if isinstance(parsed, list) else []
        if column in {"max_rounds", "priority", "created_at", "updated_at"}:
            return value if value is not None else 0.0
        if column == "attempt":
            return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else 1
        return value

    def _write(self, entry: QueueEntry) -> None:
        values = self._values(entry)
        try:
            with self._txn() as txn:
                txn.execute(
                    f"UPDATE harness.queue SET " + ", ".join(f"{column} = %s" for column in self._cols)
                    + " WHERE queue_id = %s",
                    values + [entry.queue_id],
                )
                txn.commit()
        except Exception as exc:
            raise OperationalError(f"could not update queue entry: {exc}") from exc

    def update(self, entry: QueueEntry) -> QueueEntry:
        entry.updated_at = time.time()
        self._write(entry)
        return entry

    def delete(self, queue_id: str) -> QueueEntry | None:
        entry = self.get(queue_id)
        if entry is None:
            return None
        try:
            with self._txn() as txn:
                txn.execute("DELETE FROM harness.queue WHERE queue_id = %s", (queue_id,))
                txn.commit()
        except Exception as exc:
            raise OperationalError(f"could not delete queue entry: {exc}") from exc
        return entry

    def set_priority(self, queue_id: str, priority: int) -> QueueEntry | None:
        entry = self.get(queue_id)
        if entry is None:
            return None
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValueError("priority must be an integer")
        entry.priority = priority
        return self.update(entry)

    def mark_launched(self, queue_id: str, run_id: str) -> QueueEntry | None:
        entry = self.get(queue_id)
        if entry is None:
            return None
        if entry.status != "pending":
            raise ValueError("entry is not pending")
        entry.status = "launched"
        entry.run_id = run_id
        entry.launched_at = time.time()
        return self.update(entry)

    def mark_done(self, queue_id: str, *, reason: str | None = None) -> QueueEntry | None:
        from .queue import _MAX_QUEUE_REASON_CHARS  # lazy: see TYPE_CHECKING note

        entry = self.get(queue_id)
        if entry is None:
            return None
        entry.status = "done"
        if reason is not None:
            entry.reason = reason[:_MAX_QUEUE_REASON_CHARS]
        return self.update(entry)

    def mark_failed(self, queue_id: str, reason: str, *, owed: str | None = None) -> QueueEntry | None:
        from .queue import _MAX_QUEUE_REASON_CHARS  # lazy: see TYPE_CHECKING note

        entry = self.get(queue_id)
        if entry is None:
            return None
        entry.status = "failed"
        entry.reason = reason[:_MAX_QUEUE_REASON_CHARS]
        if owed:
            entry.skip_reasons.append(owed)
        return self.update(entry)

    def record_skip(self, queue_id: str, reason: str) -> QueueEntry | None:
        from .queue import _MAX_QUEUE_REASON_CHARS  # lazy: see TYPE_CHECKING note

        entry = self.get(queue_id)
        if entry is None:
            return None
        # Pending and failed entries, as in the file store.
        if entry.status not in ("pending", "failed"):
            return None
        entry.skip_reasons.append(str(reason)[:_MAX_QUEUE_REASON_CHARS])
        return self.update(entry)

    def record_block(self, queue_id: str) -> QueueEntry | None:
        """Transition an entry from pending to blocked.

        Args:
            queue_id: The ID of the entry to block

        Returns:
            The updated QueueEntry, or None if the entry not found
            or if the transition is invalid
        """
        entry = self.get(queue_id)
        if entry is None:
            return None
        from .queue import _valid_transition  # lazy: see TYPE_CHECKING note

        if not _valid_transition(entry.status, "blocked"):
            return None
        entry.status = "blocked"
        return self.update(entry)

    def record_unblock(self, queue_id: str) -> QueueEntry | None:
        """Transition an entry from blocked to pending.

        Args:
            queue_id: The ID of the entry to unblock

        Returns:
            The updated QueueEntry, or None if the entry not found
            or if the transition is invalid
        """
        entry = self.get(queue_id)
        if entry is None:
            return None
        from .queue import _valid_transition  # lazy: see TYPE_CHECKING note

        if not _valid_transition(entry.status, "pending"):
            return None
        entry.status = "pending"
        return self.update(entry)

    def requeue(
        self,
        queue_id: str,
        cause: str,
        *,
        not_before: float | None = None,
        wait_reason: str | None = None,
        fallback_trio: str | None = None,
        name_suffix: str = "",
        interrupted_run: str | None = None,
        continue_branch: bool | None = None,
    ) -> QueueEntry | None:
        """Create a successor pending entry for a failed entry.

        Args:
            queue_id: The ID of the failed entry to retry
            cause: The failure cause that triggered the retry
            not_before: Optional epoch seconds before which the launcher must
                not launch the successor (provider-quota backoff); persisted
                in the ``not_before`` column (migration 005)
            wait_reason: Optional label for the wait (``wait_reason`` column,
                at most 64 characters, kept only together with ``not_before``)
            name_suffix: Optional suffix appended to the successor's name, so
                a retry that must be distinguishable from the original task
                (the restart second chance's ``-r1``) is visible in the queue
            interrupted_run: The run id whose worker died with the service, so
                the successor records the lineage of what it continues (task
                easybutt0n-17); persisted in the ``interrupted_run`` column
                (migration 009)
            continue_branch: Force the successor's continuation opt-in on (or
                leave it carrying the original's) -- the restart second
                chance sets it when the interrupted run left a pushed branch
                or an open PR behind (task easybutt0n-17)

        Returns:
            The new successor QueueEntry, or None if the original entry not found

        Raises:
            ValueError: If the original entry is not failed, or if attempt would exceed max_retries
        """
        entry = self.get(queue_id)
        if entry is None:
            return None

        # Load config to get max_retries. `queue_config_from_config` (and
        # `_flatten_queue_table` in config.py) both normalize [queue.capacity]
        # into a dict that always carries `max_retries`, so the default only
        # applies when the store was built with no config at all.
        max_retries = 2  # default
        # Note: PgQueueStore doesn't have direct access to project config like QueueStore does
        # For now, we'll use the default max_retries=2, matching the file store's default
        # In a full implementation, this would need to be passed in or retrieved from somewhere

        # An entry's own attempt counts toward the cap: original=attempt 1,
        # first retry=attempt 2, ... so the highest allowed attempt is
        # max_retries + 1.  Refuse when the successor would exceed that cap.
        # Checked before the status guard so a retry loop that keeps asking
        # after exhaustion learns it hit the cap, not just that the successor
        # is (still) pending.
        if entry.attempt > max_retries:
            raise ValueError(f"exceeded max_retries ({max_retries})")

        if entry.status != "failed":
            raise ValueError("can only requeue failed entries")

        # easybutt0n-440: a run that ended WITHOUT asking (on_finish="end")
        # and did not succeed is never retried.  The same refusal the file
        # store makes, on the same rule: the end reason is looked for in EACH
        # pipe-separated part of the reason text, and only the LEADING word
        # of a part counts, so a file name that looks like a provider rate
        # limit ("result_missing: rate_limit_429.json") cannot make this end
        # look retryable.
        word = _pg_end_reason_word(cause)

        if word:
            raise ValueError(
                f"not retryable: the run ended without asking ({word})"
            )

        # Create successor entry
        from .queue import QueueEntry  # lazy: see TYPE_CHECKING note

        successor = QueueEntry(
            queue_id=f"q-{uuid.uuid4().hex[:16]}",
            name=f"{entry.name}{name_suffix}" if name_suffix else entry.name,
            task=entry.task,
            workspace=entry.workspace,
            max_rounds=entry.max_rounds,
            trio=fallback_trio or entry.trio,
            priority=entry.priority,
            requested_by=entry.requested_by,
            # easybutt0n-440 (finding 4): the client's own claimed text
            # carries over like the verified name it sits beside.
            requested_by_claimed=getattr(entry, "requested_by_claimed", "") or "",
            # Like the file store (task 233): a retried continuation task
            # stays a continuation task.
            branch=entry.branch,
            continue_branch=(
                entry.continue_branch if continue_branch is None else bool(continue_branch)
            ),
            base_check=entry.base_check,
            status="pending",
            retry_of=entry.queue_id,
            attempt=entry.attempt + 1,
            failure_cause=cause,
            interrupted_run=interrupted_run,
            created_at=time.time(),
            updated_at=time.time(),
            dedup_key=None,  # retries must not collide with original dedup_key
            time_limit_minutes=entry.time_limit_minutes,
            # The manager carries over: a retry of a task owned by
            # ``overseer1-op`` must not silently fall back to the default
            # manager (GTM-MANAGER-G1-a).
            gtm_manager=entry.gtm_manager,
            # The work-origin block carries over, exactly like the file
            # store's requeue: a retry of ticket work is still that
            # ticket's work (task easybutt0n-17).  Copied, not shared, so a
            # later edit of one never mutates the other.
            work_origin=copy.deepcopy(entry.work_origin),
            arg_digest=entry.arg_digest,  # easybutt0n-176: a retry is the SAME work
            # The finish policy carries over (easybutt0n-440), exactly like
            # the file store's requeue: a retry must not fall back to the
            # approval-and-wait behavior and must not lose its result files.
            on_finish=entry.on_finish,
            result_files=list(entry.result_files),
            # The lost-executor option carries over (easybutt0n-493, slice
            # B2), exactly like the file store's requeue: a retry of an
            # "ask" entry must not silently fall back to "continue".
            on_lost_executor=entry.on_lost_executor,
            not_before=float(not_before) if not_before is not None else None,
            wait_reason=(
                str(wait_reason)[:_MAX_WAIT_REASON_CHARS]
                if (not_before is not None and wait_reason)
                else None
            ),
        )

        # Insert the successor entry and an audit event
        try:
            with self._txn() as txn:
                # easybutt0n-176: one failed entry has at most ONE live
                # successor; look and insert share the enqueue lock.
                self._lock_enqueue(txn)
                txn.execute(
                    f"SELECT {_comma_select(self._cols)} FROM harness.queue WHERE retry_of = %s "
                    "AND status IN ('pending', 'launched', 'blocked') ORDER BY created_at ASC",
                    (entry.queue_id,),
                )
                for row in txn.fetchall():
                    earlier = self._row_to_entry(row)
                    if earlier is not None:
                        return earlier
                values = self._values(successor)
                txn.execute(
                    "INSERT INTO harness.queue (" + ", ".join(self._cols) + ") VALUES (" + ", ".join(["%s"] * len(self._cols)) + ")",
                    values,
                )
                # Insert queue_events row for the enqueue event
                try:
                    host = socket.gethostname()
                except Exception:
                    host = ''
                # Prepare payload: successor entry data without queue_id and created_at (to avoid duplication with columns)
                succ_data = successor.to_dict()
                succ_data.pop('queue_id', None)
                succ_data.pop('created_at', None)
                payload_json = json.dumps(succ_data)
                txn.execute(
                    "INSERT INTO harness.queue_events (host, queue_id, ts, event, actor, rationale, payload) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (host, successor.queue_id, successor.created_at, "enqueue", "", cause, payload_json),
                )
                txn.commit()
        except Exception as exc:
            raise OperationalError(f"could not create queue entry: {exc}") from exc

        return successor

    def counts(self) -> dict[str, int]:
        from .queue import _VALID_STATUS  # lazy: see TYPE_CHECKING note

        counts: dict[str, int] = {status: 0 for status in _VALID_STATUS}
        for entry in self.list():
            counts[entry.status] = counts.get(entry.status, 0) + 1
        return counts


def _comma_select(columns: tuple[str, ...]) -> str:
    return ", ".join(columns)
