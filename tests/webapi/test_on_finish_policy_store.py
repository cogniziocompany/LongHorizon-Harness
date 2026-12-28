"""easybutt0n-440 (blocker 2): the worker reads the finish policy from the
CONFIGURED queue store, and never silently degrades it to "ask".

The worker resolved the finish policy of the queue entry it was launched
from by building a ``QueueStore(runs_root)`` BY NAME
(``on_finish.py::finish_policy_for_queue_entry``).  On a deployment whose
queue lives in Postgres there is no ``<runs_root>/queue/<id>.json``, so the
read found nothing, the policy silently became the default "ask", and a run
that was told to close ITSELF opened the approval and waited for a person --
the exact silent downgrade the contract forbids.

The fix reads the entry through the CONFIGURED store -- the same selection
the supervisor makes with ``queue._select_queue_store`` -- and turns an
unreadable policy into a FAILED run with a clear reason instead of a silent
"ask".

What this file pins down:

* the FILE store: the policy of a queue entry is read from the file store;
* the POSTGRES store: the policy is read from the CONFIGURED store, over a
  fake connection (no live Postgres, no psycopg driver);
* the DURABLE OWNER RECORD: the supervisor's own record of the policy, the
  one ``supervisor/service.py`` writes next to the run;
* the store is NOT REACHABLE: the run ends FAILED with a clear reason;
* the entry is MISSING although a queue id was given: the run ends FAILED
  with a clear reason;
* NO QUEUE ID: the run asks, byte for byte as today;
* ``cli.py::_resolve_finish_policy``: the worker's own entry point.

Every fixture lives in a temporary directory.  The live harness's own runs
folder is never touched.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from lh_harness.cli import _resolve_finish_policy
from lh_harness.dashboard.gate import (
    FINISHED_WITHOUT_ASKING_EVENT,
    make_human_hook,
)
from lh_harness.dashboard.state import DashboardState
from lh_harness.on_finish import (
    FinishPolicy,
    finish_policy_for_queue_entry,
)
from lh_harness.queue import QueueEntry, QueueStore


def _configured_store(runs_root: Path, project: Any = None) -> Any:
    """The CONFIGURED queue store -- the one the supervisor selects.

    Imported lazily so this module COLLECTS on the unfixed source: a test
    that cannot find the new helper fails on its own assertion instead of
    breaking the collection of every other test in the file.
    """
    from lh_harness.on_finish import select_configured_queue_store

    return select_configured_queue_store(runs_root, project)


def _patch_configured_store(store: Any):
    """Patch the CONFIGURED store the worker reads the policy from.

    Returns a context manager that restores the original.  On the unfixed
    source there is nothing to patch, so the helper is a no-op and the test
    fails on its own assertion -- not on an AttributeError.
    """
    import contextlib

    import lh_harness.on_finish as on_finish_module

    name = "select_configured_queue_store"
    original = getattr(on_finish_module, name, None)
    if original is None:
        return contextlib.nullcontext()

    @contextlib.contextmanager
    def _patched():
        setattr(on_finish_module, name, lambda *a, **k: store)
        try:
            yield
        finally:
            setattr(on_finish_module, name, original)

    return _patched()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _body(tmp_path: Path, **extra: Any) -> dict[str, Any]:
    """A queue-enqueue body over a temporary workspace."""
    body: dict[str, Any] = {
        "name": "t",
        "task": "do the thing",
        "workspace": str(tmp_path / "ws"),
        "trio": "kimi",
        "requested_by": "test-caller",
    }
    body.update(extra)
    return body


def _args(**overrides: Any) -> Any:
    """The worker's parsed arguments, as ``cli.py`` sees them."""

    class _Args:
        def __init__(self) -> None:
            self.runs_root = None
            self.queue_id = None

    args = _Args()
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def _file_store_entry(tmp_path: Path, **extra: Any) -> QueueEntry:
    """A queue entry in the FILE store, carrying a finish policy."""
    store = QueueStore(tmp_path / "runs")
    entry = store.create(
        _body(tmp_path, on_finish="end", result_files=["out/report.json"], **extra)
    )
    found = store.get(entry.queue_id)
    assert found is not None
    return found


def _write_config(runs_root: Path, text: str) -> Path:
    """Write a project config next to the runs root."""
    path = runs_root / ".lh-harness" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _pg_config(runs_root: Path) -> Path:
    """A project config that selects the Postgres queue backend."""
    return _write_config(
        runs_root,
        '[queue]\nbackend = "postgres"\ndatabase_url = "postgresql://u:p@localhost/db"\n',
    )


# ---------------------------------------------------------------------------
# The fake Postgres connection
# ---------------------------------------------------------------------------


class _FakeCursor:
    """A cursor that answers ONE SELECT and swallows everything else."""

    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self._row = row
        self.statements: list[str] = []

    def execute(self, sql: str, params: Any = None) -> None:
        self.statements.append(str(sql))

    def fetchone(self) -> Any:
        return self._row

    def fetchall(self) -> list[Any]:
        return []

    def close(self) -> None:
        return None


class _FakePgConn:
    """The smallest stand-in for a psycopg connection.

    It answers the SELECT of ``PgQueueStore.get`` with one row and swallows
    everything else, so the code under test runs for real without a live
    Postgres server and without the psycopg driver.
    """

    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self.row = row
        self.cursors: list[_FakeCursor] = []

    def cursor(self) -> _FakeCursor:
        cur = _FakeCursor(self.row)
        self.cursors.append(cur)
        return cur

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


def _row_for(entry: QueueEntry) -> tuple[Any, ...]:
    """A Postgres-shaped row for ``entry``, in ``_QUEUE_COLUMNS`` order."""
    from lh_harness.pg_queue import _QUEUE_COLUMNS

    values: dict[str, Any] = {
        "queue_id": entry.queue_id,
        "name": entry.name,
        "task": entry.task,
        "workspace": entry.workspace,
        "max_rounds": entry.max_rounds,
        "trio": entry.trio,
        "priority": entry.priority,
        "requested_by": entry.requested_by,
        "branch": entry.branch,
        "continue_branch": entry.continue_branch,
        "base_check": entry.base_check,
        "status": entry.status,
        "run_id": entry.run_id,
        "reason": entry.reason,
        "skip_reasons": entry.skip_reasons,
        "created_at": entry.created_at,
        "updated_at": entry.updated_at,
        "launched_at": entry.launched_at,
        "last_checked_at": entry.last_checked_at,
        "dedup_key": entry.dedup_key,
        "retry_of": entry.retry_of,
        "attempt": entry.attempt,
        "failure_cause": entry.failure_cause,
        "not_before": entry.not_before,
        "wait_reason": entry.wait_reason,
        "time_limit_minutes": entry.time_limit_minutes,
        "model": entry.model,
        "roles": entry.roles,
        "gtm_manager": entry.gtm_manager,
        "interrupted_run": entry.interrupted_run,
        "successor": entry.successor,
        "needs_review": entry.needs_review,
        "work_origin": entry.work_origin,
        "on_finish": entry.on_finish,
        "result_files": entry.result_files,
        # easybutt0n-493 (slice B2): the lost-executor option, persisted
        # exactly like on_finish two lines up.
        "on_lost_executor": entry.on_lost_executor,
        # easybutt0n-440 (finding 4): the CLIENT's own claimed ``requested_by``
        # text.  Empty on every entry that did not claim one.
        "requested_by_claimed": entry.requested_by_claimed,
        "arg_digest": entry.arg_digest,  # easybutt0n-176
    }
    return tuple(values[column] for column in _QUEUE_COLUMNS)


def _pg_store(row: tuple[Any, ...] | None):
    """A ``PgQueueStore`` over a fake connection."""
    from lh_harness.pg_queue import PgQueueStore

    conn = _FakePgConn(row)
    store = PgQueueStore.__new__(PgQueueStore)
    store._conn = conn
    store.database_url = ""
    return store, conn


def _configured_pg_store(runs_root: Path, row: tuple[Any, ...] | None):
    """The CONFIGURED store, built over a fake connection.

    ``PgQueueStore.__init__`` connects and migrates, so the store is built
    over the fake connection AFTER the selection.  This keeps the test
    hermetic: no live Postgres, no psycopg driver, no network.
    """
    import lh_harness.pg_queue as pg_queue_module
    from lh_harness.pg_queue import PgQueueStore

    original = pg_queue_module._pg_connect

    def _fake_connect(database_url: str) -> Any:
        return _FakePgConn(row)

    pg_queue_module._pg_connect = _fake_connect  # type: ignore[assignment]
    try:
        selected = _configured_store(runs_root)
    finally:
        pg_queue_module._pg_connect = original  # type: ignore[assignment]

    assert isinstance(selected, PgQueueStore)
    return selected


# ---------------------------------------------------------------------------
# The FILE store
# ---------------------------------------------------------------------------


def test_the_file_store_policy_is_read_from_the_file_store(tmp_path: Path) -> None:
    """A queue entry in the file store carries its policy to the worker."""
    entry = _file_store_entry(tmp_path)
    runs_root = tmp_path / "runs"

    policy = finish_policy_for_queue_entry(runs_root, entry.queue_id)

    assert policy.mode == "end"
    assert policy.result_files == ("out/report.json",)
    # A policy that WAS read has no reason attached.
    assert getattr(policy, "read_error", "") == ""


def test_the_file_store_entry_without_a_policy_reads_as_ask(tmp_path: Path) -> None:
    """An old entry without the fields reads back as "ask", as before."""
    store = QueueStore(tmp_path / "runs")
    entry = store.create(_body(tmp_path))
    found = store.get(entry.queue_id)
    assert found is not None

    policy = finish_policy_for_queue_entry(tmp_path / "runs", entry.queue_id)

    assert policy.mode == "ask"
    assert policy.result_files == ()
    assert getattr(policy, "read_error", "") == ""


# ---------------------------------------------------------------------------
# The CONFIGURED store (Postgres) -- the blocker itself
# ---------------------------------------------------------------------------


def test_the_configured_postgres_store_is_selected_over_the_file_store(
    tmp_path: Path,
) -> None:
    """The store selection follows the CONFIGURED backend, not the file store."""
    from lh_harness.pg_queue import PgQueueStore

    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    _pg_config(runs_root)

    selected = _configured_pg_store(runs_root, None)

    assert isinstance(selected, PgQueueStore)


def test_the_policy_is_read_from_the_configured_postgres_store(tmp_path: Path) -> None:
    """With a Postgres backend the policy comes from the Postgres entry.

    This is the blocker: the file store has no such entry, so the old
    hard-coded read found nothing and the policy silently became "ask".
    """
    entry = _file_store_entry(tmp_path)
    runs_root = tmp_path / "runs"
    _pg_config(runs_root)
    pg, _conn = _pg_store(_row_for(entry))

    policy = finish_policy_for_queue_entry(runs_root, entry.queue_id, store=pg)

    assert policy.mode == "end"
    assert policy.result_files == ("out/report.json",)
    assert policy.read_error == ""


def test_the_policy_read_reaches_the_postgres_store_over_the_fake_connection(
    tmp_path: Path,
) -> None:
    """The control: the real SELECT of the Postgres store really happens."""
    entry = _file_store_entry(tmp_path)
    runs_root = tmp_path / "runs"
    _pg_config(runs_root)
    pg, conn = _pg_store(_row_for(entry))

    finish_policy_for_queue_entry(runs_root, entry.queue_id, store=pg)

    statements = [sql for cur in conn.cursors for sql in cur.statements]
    assert any("SELECT" in sql.upper() for sql in statements)


# ---------------------------------------------------------------------------
# The DURABLE OWNER RECORD
# ---------------------------------------------------------------------------


def test_the_durable_owner_record_carries_the_policy(tmp_path: Path) -> None:
    """The supervisor's own owner record holds the policy, as it writes it.

    ``supervisor/service.py`` copies ``on_finish`` and ``result_files`` from
    the queue entry into the durable owner record next to the run.  The
    record is therefore a second carrier of the same promise, and it is
    readable as a plain dict.
    """
    from lh_harness.on_finish import finish_policy_from_entry

    owner = {
        "on_finish": "end",
        "result_files": ["out/report.json"],
        "queue_id": "q-abc",
    }

    policy = finish_policy_from_entry(owner)

    assert policy.mode == "end"
    assert policy.result_files == ("out/report.json",)
    assert getattr(policy, "read_error", "") == ""


def test_the_owner_record_is_written_with_the_policy_next_to_the_run(
    tmp_path: Path,
) -> None:
    """The supervisor really writes the policy into the owner record."""
    from lh_harness.supervisor.service import RunSupervisor

    runs_root = tmp_path / "runs"
    workspace_root = tmp_path / "workspaces"
    workspace_root.mkdir(parents=True, exist_ok=True)
    supervisor = RunSupervisor(runs_root, workspace_root=workspace_root)
    created = supervisor.create_run(
        task="do the thing",
        agent="codex",
        workspace=str(workspace_root / "ws"),
        on_finish="end",
        result_files=["out/report.json"],
    )
    owner = created.get("owner") or {}
    assert owner.get("on_finish") == "end"
    assert owner.get("result_files") == ["out/report.json"]


# ---------------------------------------------------------------------------
# The RULE: a policy that HAS one but cannot be read ends the run FAILED
# ---------------------------------------------------------------------------


def test_a_store_that_is_not_reachable_ends_the_run_failed(tmp_path: Path) -> None:
    """The store is down: the policy is unreadable, so the run fails loudly.

    The configured store here is the Postgres one, and its connection is
    refused -- the real shape of "the store is down".  The read must not
    raise out of the worker and must not silently become "ask".
    """
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    _pg_config(runs_root)

    class _DownStore:
        def get(self, queue_id: str) -> Any:
            raise RuntimeError("could not connect to server")

    policy = finish_policy_for_queue_entry(
        runs_root, "q-missing", store=_DownStore()
    )

    assert policy.read_error
    assert "could not be read" in policy.read_error
    assert "q-missing" in policy.read_error


def test_a_postgres_store_that_cannot_be_reached_ends_the_run_failed(
    tmp_path: Path,
) -> None:
    """The CONFIGURED Postgres store refuses the connection: the run fails.

    The store is built over a fake connection that raises on every query --
    the shape of a Postgres that is down.  The worker must end the run
    FAILED with the reason, not ask.
    """
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    _pg_config(runs_root)

    class _RefusedCursor:
        def execute(self, sql: str, params: Any = None) -> None:
            raise RuntimeError("could not connect to server")

        def fetchone(self) -> Any:
            raise RuntimeError("could not connect to server")

        def fetchall(self) -> list[Any]:
            return []

        def close(self) -> None:
            return None

    class _RefusedConn:
        def cursor(self) -> _RefusedCursor:
            return _RefusedCursor()

        def commit(self) -> None:
            return None

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            return None

    from lh_harness.pg_queue import PgQueueStore

    pg = PgQueueStore.__new__(PgQueueStore)
    pg._conn = _RefusedConn()
    pg.database_url = ""

    policy = finish_policy_for_queue_entry(runs_root, "q-x", store=pg)

    assert policy.read_error
    assert "could not be read" in policy.read_error


def test_a_missing_entry_ends_the_run_failed(tmp_path: Path) -> None:
    """The entry is gone although a queue id was given: the run fails loudly."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)

    class _EmptyStore:
        def get(self, queue_id: str) -> Any:
            return None

    policy = finish_policy_for_queue_entry(runs_root, "q-gone", store=_EmptyStore())

    assert policy.read_error
    assert "not found" in policy.read_error
    assert "q-gone" in policy.read_error


def test_an_unreadable_policy_never_becomes_a_silent_ask(tmp_path: Path) -> None:
    """The mode stays "ask" but the reason is carried: it is NOT a plain ask."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)

    class _BrokenStore:
        def get(self, queue_id: str) -> Any:
            raise RuntimeError("the store is down")

    policy = finish_policy_for_queue_entry(runs_root, "q-x", store=_BrokenStore())

    assert policy.mode == "ask"
    assert policy.is_unreadable is True


def test_the_gate_ends_the_run_failed_when_the_policy_could_not_be_read(
    tmp_path: Path,
) -> None:
    """An unreadable policy ends the run FAILED -- it never opens an approval."""
    state = DashboardState(log_dir=tmp_path / "logs", control_enabled=True)
    policy = FinishPolicy(
        mode="ask",
        read_error="the finish policy of queue entry q-x could not be read: the store is down",
    )
    hook = make_human_hook(state, poll_interval=0.01, finish_policy=policy)

    decision = asyncio.run(
        hook(
            {
                "outcome": "completed",
                "reached_max": False,
                "round_index": 1,
                "rounds": [],
            }
        )
    )

    assert decision["action"] == "stop"
    assert decision["end_outcome"] == "failed"
    assert "could not be read" in decision["end_reason"]
    assert decision["failure_reason"] == decision["end_reason"]
    # No approval was ever created: the run must not wait for a person.
    assert state.get_approval("") is None
    assert list(state.list_approvals()) == []


def test_the_gate_writes_one_event_for_an_unreadable_policy(tmp_path: Path) -> None:
    """The run log says WHY the run ended, in one event."""
    state = DashboardState(log_dir=tmp_path / "logs", control_enabled=True)
    policy = FinishPolicy(mode="ask", read_error="queue entry q-x was not found")
    hook = make_human_hook(state, poll_interval=0.01, finish_policy=policy)

    asyncio.run(
        hook(
            {
                "outcome": "completed",
                "reached_max": False,
                "round_index": 1,
                "rounds": [],
            }
        )
    )

    path = state.role_dir / "events.jsonl"
    records = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    end_events = [
        record
        for record in records
        if record.get("event") == FINISHED_WITHOUT_ASKING_EVENT
        or record.get("type") == FINISHED_WITHOUT_ASKING_EVENT
    ]
    assert len(end_events) == 1
    assert end_events[0]["outcome"] == "failed"
    assert "not found" in end_events[0]["reason"]


# ---------------------------------------------------------------------------
# NO QUEUE ID: byte for byte as today
# ---------------------------------------------------------------------------


def test_a_run_without_a_queue_id_asks_exactly_as_today(tmp_path: Path) -> None:
    """No queue id: the default "ask" policy, with no reason attached."""
    policy = finish_policy_for_queue_entry(tmp_path / "runs", None)

    assert policy.mode == "ask"
    assert policy.result_files == ()
    assert getattr(policy, "read_error", "") == ""
    assert getattr(policy, "is_unreadable", False) is False
    assert policy.summary() == "on_finish=ask"


def test_the_worker_without_a_queue_id_asks_exactly_as_today(tmp_path: Path) -> None:
    """``cli.py`` hands the plain default policy to a run with no queue id."""
    policy = _resolve_finish_policy(
        _args(runs_root=str(tmp_path / "runs"), queue_id=None), tmp_path
    )

    assert policy.mode == "ask"
    assert policy.result_files == ()
    assert getattr(policy, "read_error", "") == ""
    assert policy.summary() == "on_finish=ask"


def test_the_ask_policy_is_byte_for_byte_the_default(tmp_path: Path) -> None:
    """A plain "ask" policy is the DEFAULT policy, field for field.

    The contract says "ask" is byte for byte today's behaviour.  The policy
    the worker hands to the gate for a run that has no policy must therefore
    be the very same object the gate saw before this change -- same mode,
    same result files, same workspace, same summary -- and nothing else.
    """
    policy = _resolve_finish_policy(
        _args(runs_root=str(tmp_path / "runs"), queue_id=None), tmp_path
    )

    default = FinishPolicy()
    assert policy.mode == default.mode
    assert policy.result_files == default.result_files
    assert policy.workspace == default.workspace
    assert policy.summary() == default.summary()
    assert repr(policy) == repr(default)
    # The one field this change adds is empty for a plain "ask".
    assert getattr(policy, "read_error", "") == ""


def test_the_ask_path_opens_the_approval_exactly_as_today(tmp_path: Path) -> None:
    """A run with no policy still opens the approval and waits.

    The gate is unchanged for "ask": it creates the approval, so an
    operator sees the same thing they always saw.
    """

    async def _run() -> None:
        state = DashboardState(log_dir=tmp_path / "logs", control_enabled=True)
        policy = _resolve_finish_policy(
            _args(runs_root=str(tmp_path / "runs"), queue_id=None), tmp_path
        )
        hook = make_human_hook(state, poll_interval=0.01, finish_policy=policy)

        task = asyncio.ensure_future(
            hook(
                {
                    "outcome": "completed",
                    "reached_max": False,
                    "round_index": 1,
                    "rounds": [],
                }
            )
        )
        # The hook blocks on the approval: it has NOT returned, and an
        # approval exists for a person to answer.
        for _ in range(200):
            await asyncio.sleep(0)
            if state.list_approvals():
                break
        approvals = list(state.list_approvals())
        assert approvals, "an 'ask' run must open the approval, exactly as today"
        task.cancel()
        try:
            await task
        except BaseException:
            pass

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# cli.py::_resolve_finish_policy -- the worker's own entry point
# ---------------------------------------------------------------------------


def test_the_worker_reads_the_policy_from_the_file_store(tmp_path: Path) -> None:
    """A queue-triggered run reads the policy of its entry."""
    entry = _file_store_entry(tmp_path)
    runs_root = tmp_path / "runs"

    policy = _resolve_finish_policy(
        _args(runs_root=runs_root, queue_id=entry.queue_id), tmp_path
    )

    assert policy.mode == "end"
    assert policy.result_files == ("out/report.json",)
    assert policy.read_error == ""


def test_the_worker_reads_the_policy_from_the_configured_postgres_store(
    tmp_path: Path,
) -> None:
    """A Postgres-backed deployment: the worker finds the policy.

    The control for the blocker: the same worker, the same entry, the same
    policy -- but the entry lives in the CONFIGURED store, so the worker
    must find it there.
    """
    entry = _file_store_entry(tmp_path)
    runs_root = tmp_path / "runs"
    _pg_config(runs_root)

    # The file store holds the entry, the Postgres store is configured.  The
    # worker must go through the CONFIGURED store, so the policy is read
    # from the Postgres entry -- which the fake connection answers.
    pg, _conn = _pg_store(_row_for(entry))

    with _patch_configured_store(pg):
        policy = _resolve_finish_policy(
            _args(runs_root=runs_root, queue_id=entry.queue_id), tmp_path
        )

    assert policy.mode == "end"
    assert policy.result_files == ("out/report.json",)
    assert policy.read_error == ""


def test_the_worker_carries_the_reason_when_the_policy_cannot_be_read(
    tmp_path: Path,
) -> None:
    """An unreadable policy reaches the gate WITH its reason."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)

    class _BrokenStore:
        def get(self, queue_id: str) -> Any:
            raise RuntimeError("the store is down")

    with _patch_configured_store(_BrokenStore()):
        policy = _resolve_finish_policy(
            _args(runs_root=runs_root, queue_id="q-x"), tmp_path
        )

    assert policy.read_error
    assert "could not be read" in policy.read_error
    assert policy.mode == "ask"


def test_the_worker_carries_the_reason_when_the_entry_is_missing(
    tmp_path: Path,
) -> None:
    """A missing entry reaches the gate WITH its reason."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)

    class _EmptyStore:
        def get(self, queue_id: str) -> Any:
            return None

    with _patch_configured_store(_EmptyStore()):
        policy = _resolve_finish_policy(
            _args(runs_root=runs_root, queue_id="q-gone"), tmp_path
        )

    assert policy.read_error
    assert "not found" in policy.read_error


# ---------------------------------------------------------------------------
# The chosen source: the CONFIGURED store, and why
# ---------------------------------------------------------------------------


def test_the_configured_store_is_what_the_supervisor_selects(
    tmp_path: Path,
) -> None:
    """The worker and the supervisor pick the SAME store."""
    from lh_harness.queue import _select_queue_store

    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    _pg_config(runs_root)

    from lh_harness.on_finish import project_config_for

    project = project_config_for(runs_root)
    assert project.get("queue", {}).get("backend") == "postgres"
    assert project.get("queue", {}).get("database_url")

    # The supervisor's own selection, over the SAME project config, is the
    # reference the worker must match.  Both selections are made over a fake
    # connection, so the test needs no live Postgres.
    import lh_harness.pg_queue as pg_queue_module

    original_connect = pg_queue_module._pg_connect
    pg_queue_module._pg_connect = lambda database_url: _FakePgConn(None)  # type: ignore[assignment]
    try:
        supervisor_selected = _select_queue_store(runs_root, project)
        selected = _configured_store(runs_root, project)
    finally:
        pg_queue_module._pg_connect = original_connect  # type: ignore[assignment]

    assert type(selected) is type(supervisor_selected)


def test_the_owner_record_is_not_written_in_every_start_path() -> None:
    """Why the CONFIGURED store and not the owner record.

    The supervisor writes ``on_finish``/``result_files`` into the durable
    owner record on the QUEUE path.  The RETRY path (``_resume_once`` ->
    ``_create_run_once``) forwards ``queue_id`` but NOT the policy, so a
    retried run is launched with a ``--queue-id`` and an owner record that
    carries no policy at all.  The owner record is therefore NOT the policy
    carrier in every start path, and the configured store is.
    """
    import inspect

    from lh_harness.supervisor.service import RunSupervisor

    source = inspect.getsource(RunSupervisor._resume_once)
    assert "queue_id=" in source
    assert "on_finish=" not in source
    assert "result_files=" not in source
