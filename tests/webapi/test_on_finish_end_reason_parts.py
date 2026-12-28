"""easybutt0n-440 (finding 6): the end reason is found in EACH pipe-separated part.

The launcher joins the reasons a failed run carries into ONE text
(``abort_reason | failure_reason | <runtime signals> | run <status>``,
``launcher.py::_reconcile_failure_cause``).  The retry guard used to read only
the LEADING word of that whole text, so any prefix defeated it: a run that
stalled once and then ran out of rounds ended with

    ``max_rounds | max_rounds | NO_OUTPUT_STALL | run failed``

which the guard did not recognise as an end reason.  It was classified as a
provider stall and therefore RETRIED -- a successor entry was created for a
run that had already said it could not do anything more.  The contract says a
run that ended without asking is never retried.

The same joined text reached the two stores' requeue guards
(``queue.py::QueueStore.requeue`` and ``pg_queue.py::PgQueueStore.requeue``),
so the refusal to create a successor was lost in exactly the same way.

The fix: the end reason is looked for in EACH part separated by the pipe
sign, in all three places -- ``launcher.py``, ``queue.py`` and ``pg_queue.py``.

Every fixture lives in a temporary directory.  The live harness's own runs
folder is never touched.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from lh_harness.launcher import (
    _classify_failure_cause,
    _is_end_reason as launcher_is_end_reason,
    _is_retryable_cause,
)
from lh_harness.queue import (
    QueueEntry,
    QueueStore,
    _end_reason_word,
    _is_end_reason as queue_is_end_reason,
)


# ---------------------------------------------------------------------------
# The exact texts the reviewer reported
# ---------------------------------------------------------------------------

#: A run that stalled once (the watchdog killed a silent child) and then ran
#: out of rounds.  ``NO_OUTPUT_STALL`` is a HARD runtime signal, so it lands in
#: the report of any failed run that stalled.
STALLED_MAX_ROUNDS = "max_rounds | max_rounds | NO_OUTPUT_STALL | run failed"

#: The same run without the stall -- but a recovered 429 is still in the text.
RATE_LIMIT_MAX_ROUNDS = "max_rounds | max_rounds | provider_rate_limit | run failed"

#: The reason behind a ``"run failed: <reason>"`` prefix.
RESULT_MISSING_429 = "run failed: result_missing: rate_limit_429.json"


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


# ---------------------------------------------------------------------------
# launcher.py -- the classification of the joined text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [STALLED_MAX_ROUNDS, RATE_LIMIT_MAX_ROUNDS, RESULT_MISSING_429],
)
def test_the_launcher_finds_the_end_reason_in_each_pipe_separated_part(
    text: str,
) -> None:
    """The end reason is in one of the parts, so the whole text is an end."""

    assert launcher_is_end_reason(text) is True


@pytest.mark.parametrize(
    "text",
    [STALLED_MAX_ROUNDS, RATE_LIMIT_MAX_ROUNDS, RESULT_MISSING_429],
)
def test_a_joined_end_reason_is_never_retryable(text: str) -> None:
    """A run that ended without asking gets NO successor."""

    assert _classify_failure_cause(text) is None
    assert _is_retryable_cause(text) is False


def test_a_stalled_max_rounds_run_is_not_classified_as_a_provider_stall() -> None:
    """The stall must not win over the end reason."""

    assert _classify_failure_cause(STALLED_MAX_ROUNDS) is None
    assert _classify_failure_cause(STALLED_MAX_ROUNDS) != "provider_stall"


def test_a_joined_rate_limit_end_reason_is_not_classified_as_a_rate_limit() -> None:
    """The end reason wins over the rate-limit patterns, like every other check."""

    assert _classify_failure_cause(RATE_LIMIT_MAX_ROUNDS) is None
    assert _classify_failure_cause(RATE_LIMIT_MAX_ROUNDS) != "provider_rate_limit"


def test_a_real_provider_limit_is_still_retryable() -> None:
    """Nothing about the ordinary provider limit changed."""

    assert _classify_failure_cause("provider_rate_limit") == "provider_rate_limit"
    assert _is_retryable_cause("provider_rate_limit") is True
    assert _classify_failure_cause("provider_quota | run failed") == "provider_quota"


def test_an_ordinary_failure_is_still_retryable() -> None:
    """A joined text WITHOUT an end reason keeps its retry."""

    assert _classify_failure_cause("provider_rate_limit | run failed") == (
        "provider_rate_limit"
    )
    assert _classify_failure_cause("NO_OUTPUT_STALL | run failed") == "provider_stall"
    assert _is_retryable_cause("NO_OUTPUT_STALL | run failed") is True


# ---------------------------------------------------------------------------
# queue.py -- the file store's requeue guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [STALLED_MAX_ROUNDS, RATE_LIMIT_MAX_ROUNDS, RESULT_MISSING_429],
)
def test_the_queue_store_finds_the_end_reason_in_each_part(text: str) -> None:
    """``queue.py`` looks in each part too, not only in the leading one."""

    assert queue_is_end_reason(text) is True
    assert _end_reason_word(text) != ""


@pytest.mark.parametrize(
    "text",
    [STALLED_MAX_ROUNDS, RATE_LIMIT_MAX_ROUNDS, RESULT_MISSING_429],
)
def test_the_queue_store_creates_no_successor_for_a_joined_end_reason(
    tmp_path: Path, text: str
) -> None:
    """No successor entry is created, and the entry stays the only one."""

    store = QueueStore(tmp_path / "runs")
    entry = store.create(_body(tmp_path, on_finish="end", result_files=["out/report.json"]))
    store.mark_failed(entry.queue_id, text)
    with pytest.raises(ValueError):
        store.requeue(entry.queue_id, text)
    assert len(store.list()) == 1


def test_the_queue_store_still_requeues_a_real_provider_limit(tmp_path: Path) -> None:
    """A joined text with NO end reason keeps its successor."""

    store = QueueStore(tmp_path / "runs")
    entry = store.create(_body(tmp_path))
    store.mark_failed(entry.queue_id, "provider_rate_limit | run failed")
    successor = store.requeue(entry.queue_id, "provider_rate_limit | run failed")
    assert successor is not None
    assert len(store.list()) == 2


# ---------------------------------------------------------------------------
# pg_queue.py -- the Postgres store's requeue guard
# ---------------------------------------------------------------------------


class _FakeCursor:
    """A cursor that answers ONE SELECT and swallows everything else."""

    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self._row = row
        self._cursor = None
        self.statements: list[str] = []

    def execute(self, sql: str, params: Any = None) -> None:
        self.statements.append(str(sql))
        self._cursor = self._row

    def fetchone(self) -> Any:
        return self._cursor

    def fetchall(self) -> list[Any]:
        return []

    def close(self) -> None:
        return None


class _FakePgConn:
    """The smallest stand-in for a psycopg connection.

    ``PgQueueStore.requeue`` reads the failed entry through ``get()`` and
    then writes the successor.  This fake answers the read with one row and
    swallows the writes, so the GUARD in ``requeue`` -- the code under test
    -- runs for real without a live Postgres server and without the psycopg
    driver.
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


def _pg_store_with_entry(tmp_path: Path):
    """A ``PgQueueStore`` over a fake connection holding one failed entry.

    Returns ``(store, conn, entry)``.  The connection is built by hand so
    the test needs no Postgres server and no psycopg driver.
    """

    from lh_harness.pg_queue import PgQueueStore

    store = QueueStore(tmp_path / "runs")
    entry = store.create(
        _body(tmp_path, on_finish="end", result_files=["out/report.json"])
    )
    store.mark_failed(entry.queue_id, STALLED_MAX_ROUNDS)
    failed = store.get(entry.queue_id)
    assert failed is not None

    conn = _FakePgConn(_row_for(failed))
    pg = PgQueueStore.__new__(PgQueueStore)
    pg._conn = conn
    pg.database_url = ""
    return pg, conn, failed


@pytest.mark.parametrize(
    "text",
    [STALLED_MAX_ROUNDS, RATE_LIMIT_MAX_ROUNDS, RESULT_MISSING_429],
)
def test_the_pg_store_finds_the_end_reason_in_each_part(
    tmp_path: Path, text: str
) -> None:
    """``pg_queue.py`` refuses the successor for a joined end reason."""

    pg, _conn, failed = _pg_store_with_entry(tmp_path)
    with pytest.raises(ValueError) as excinfo:
        pg.requeue(failed.queue_id, text)
    assert "not retryable" in str(excinfo.value)


@pytest.mark.parametrize(
    "text",
    [STALLED_MAX_ROUNDS, RATE_LIMIT_MAX_ROUNDS, RESULT_MISSING_429],
)
def test_the_pg_store_writes_no_successor_for_a_joined_end_reason(
    tmp_path: Path, text: str
) -> None:
    """No INSERT of a successor entry happens for a joined end reason.

    ALL THREE of the reviewer's texts: the Postgres store's requeue guard
    refuses the successor for each of them, so the store creates NO successor
    row.  The third one names a file that reads like a provider rate limit
    (``rate_limit_429.json``), which must not make the end look retryable.
    """

    pg, conn, failed = _pg_store_with_entry(tmp_path)
    with pytest.raises(ValueError):
        pg.requeue(failed.queue_id, text)
    statements = [sql for cur in conn.cursors for sql in cur.statements]
    assert not any("INSERT" in sql.upper() for sql in statements)


def test_the_fake_pg_connection_really_reaches_the_requeue_body(tmp_path: Path) -> None:
    """The control: the fake connection reaches the real requeue body.

    Without this, the guard tests above could pass because the fake never
    got far enough to run the code under test.  Here the same fake is used
    with a cause that is NOT an end reason: the guard must NOT fire and the
    successor INSERT must actually be issued.
    """

    pg, conn, failed = _pg_store_with_entry(tmp_path)
    pg.requeue(failed.queue_id, "provider_rate_limit")
    statements = [sql for cur in conn.cursors for sql in cur.statements]
    assert any("INSERT INTO harness.queue " in sql for sql in statements), (
        "the fake connection must reach the successor write"
    )


# ---------------------------------------------------------------------------
# The unchanged behaviour
# ---------------------------------------------------------------------------


def test_ask_is_unchanged() -> None:
    """``ask`` behaves byte for byte as today: it is not an end reason."""

    assert queue_is_end_reason("ask") is False
    assert launcher_is_end_reason("ask") is False
    assert _end_reason_word("ask") == ""


# ---------------------------------------------------------------------------
# The whole chain: a real launcher marks the entry failed and creates NO
# successor for a joined end reason
# ---------------------------------------------------------------------------


class _FakeSupervisor:
    """In-memory supervisor stand-in, as the launcher tests use."""

    def __init__(self, runs_root: Path) -> None:
        self.runs_root = runs_root
        self._runs: dict[str, dict[str, Any]] = {}
        self._owners: dict[str, dict[str, Any]] = {}
        self._statuses: dict[str, dict[str, Any]] = {}

    def add_run(
        self,
        run_id: str,
        workspace: str | Path,
        *,
        status: str = "running",
        trio: str | None = None,
    ) -> None:
        self._runs[run_id] = {"id": run_id, "workspace": str(workspace), "trio": trio}
        self._owners[run_id] = {
            "run_id": run_id,
            "workspace": str(workspace),
            "task": "existing task",
            "agent": "codex",
        }
        self._statuses[run_id] = {"status": status, "run_id": run_id}

    def list_run_items(self) -> list[dict[str, Any]]:
        return list(self._runs.values())

    def owner(self, run_id: str) -> dict[str, Any]:
        return self._owners.get(run_id, {})

    def status(self, run_id: str) -> dict[str, Any]:
        return self._statuses.get(run_id, {"status": "idle", "run_id": run_id})

    def _run_logs_dir(self, run_id: str) -> Path:
        return self.runs_root / run_id / "lh_harness"

    def create_run(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("this test never launches a run")


def _launched_entry(store: QueueStore, tmp_path: Path, run_id: str):
    """One entry, already launched, pointing at ``run_id``."""

    entry = store.create(_body(tmp_path, on_finish="end", result_files=["out/report.json"]))
    updated = store.update(
        type(entry)(**{**entry.__dict__, "status": "launched", "run_id": run_id})
    )
    assert updated is not None
    return updated


def _write_report(root: Path, run_id: str, report: dict[str, Any]) -> None:
    path = root / run_id / "lh_harness" / "report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report), encoding="utf-8")


#: The report the launcher reads for each of the three texts.  The launcher
#: BUILDS the joined cause out of the report's own fields
#: (``abort_reason | failure_reason | <runtime signals> | run <status>``),
#: so these are the reports whose joined cause is the reviewer's text.
_LAUNCHER_REPORTS: dict[str, dict[str, Any]] = {
    STALLED_MAX_ROUNDS: {
        "abort_reason": "max_rounds",
        "failure_reason": "max_rounds",
        "runtime_signals": [{"signal": "NO_OUTPUT_STALL"}],
    },
    RATE_LIMIT_MAX_ROUNDS: {
        "abort_reason": "max_rounds",
        "failure_reason": "max_rounds",
        "runtime_signals": [{"signal": "provider_rate_limit"}],
    },
    RESULT_MISSING_429: {
        "abort_reason": RESULT_MISSING_429,
        "failure_reason": "",
        "runtime_signals": [],
    },
}


@pytest.mark.parametrize("text", list(_LAUNCHER_REPORTS))
def test_the_launcher_creates_no_successor_for_a_joined_end_reason(
    tmp_path: Path, text: str
) -> None:
    """The whole chain: a joined end reason gets NO successor.

    The report carries the joined cause the launcher builds
    (``abort_reason | failure_reason | <runtime signals> | run <status>``),
    with the hard ``NO_OUTPUT_STALL`` signal in it.  The launcher must
    classify the run as an end reason, mark the entry failed and create NO
    successor -- the contract says a run that ended without asking is never
    retried.

    ALL THREE of the reviewer's texts go through this chain, not only the
    stalled one: the second one carries a provider rate limit and the third
    one names a file that reads like a rate limit, and each of them must be
    recognised as an end reason or the launcher would create a successor for
    a run that already said it could not do anything more.
    """

    from lh_harness.launcher import Launcher
    from lh_harness.queue import default_queue_config

    root = tmp_path / "runs"
    root.mkdir(parents=True)
    store = QueueStore(root)
    supervisor = _FakeSupervisor(root)
    launcher = Launcher(supervisor, store, queue_config=default_queue_config())

    run_id = "run-" + text[:16].replace(" ", "_").replace("|", "_").replace(":", "_")
    supervisor.add_run(run_id, "./workspace", status="failed")
    entry = _launched_entry(store, tmp_path, run_id)

    report = {"status": "failed", "completion_satisfied": False}
    report.update(_LAUNCHER_REPORTS[text])
    _write_report(root, run_id, report)

    launcher._update_launched_entries({})

    marked = store.get(entry.queue_id)
    assert marked is not None
    assert marked.status == "failed", (
        f"the entry must be FAILED, not {marked.status!r}"
    )
    # No successor entry exists: the failed entry is still the only one.
    assert len(store.list()) == 1, (
        "a run that ended without asking must not get a successor"
    )
    # The durable entry carries the end reason, not the joined text.
    assert marked.failure_cause == _end_reason_word(text)


def test_the_launcher_still_retries_a_plain_provider_stall(tmp_path: Path) -> None:
    """The control: a stall WITHOUT an end reason still gets its retry."""

    from lh_harness.launcher import Launcher
    from lh_harness.queue import default_queue_config

    root = tmp_path / "runs"
    root.mkdir(parents=True)
    store = QueueStore(root)
    supervisor = _FakeSupervisor(root)
    launcher = Launcher(supervisor, store, queue_config=default_queue_config())

    run_id = "run-plain-stall"
    supervisor.add_run(run_id, "./workspace", status="failed")
    entry = _launched_entry(store, tmp_path, run_id)

    _write_report(
        root,
        run_id,
        {
            "status": "failed",
            "completion_satisfied": False,
            "abort_reason": "",
            "failure_reason": "",
            "runtime_signals": [{"signal": "NO_OUTPUT_STALL"}],
        },
    )

    launcher._update_launched_entries({})

    marked = store.get(entry.queue_id)
    assert marked is not None
    assert marked.status == "failed"
    # The successor exists: this failure is retryable, as it always was.
    assert len(store.list()) == 2, (
        "a plain provider stall must still get its successor"
    )
