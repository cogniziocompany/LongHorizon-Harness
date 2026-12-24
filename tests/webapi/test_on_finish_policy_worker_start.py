"""easybutt0n-440 (finding 3): an UNREADABLE finish policy is caught at START.

The fault: the finish policy of the queue entry a run was launched from was
read ONCE, at worker start, and the ERROR it carried only acted at the
GATE -- after the paid rounds.  A run whose policy could not be read
therefore did all of its work first and only then discovered that it had to
fail.  That is the expensive way to find out: the money was already spent,
and (with finding 1 unfixed) the free-text failure was requeued as a second
paid run.

The fix, in three steps, all of them at WORKER START:

1.  The policy read is retried up to 3 times with a short pause between the
    attempts, so a store that is briefly unavailable does not cost the run
    its policy.
2.  If the entry still cannot be read, the policy is taken off the run's
    OWN owner record -- the durable copy the supervisor wrote with
    ``on_finish`` and ``result_files`` before it spawned the worker.
3.  Only if BOTH fail does the run END, and it ends BEFORE the first round:
    ``rounds_run`` is 0, so nothing was paid for it, and the reason is the
    fixed word ``policy_unreadable``.

A run with NO queue id is untouched: it has no policy, it asks, byte for
byte as before.

Every fixture lives in a temporary directory.  The live harness's own runs
folder is never touched.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from lh_harness.on_finish import POLICY_UNREADABLE

# easybutt0n-440, fix B: these names exist only on the FIXED source.  On the
# pre-fix source the import fails, and every test in this file fails on its
# own assertion instead of on a collection error -- so the red-before
# evidence says what is missing, not just that something is.
try:
    from lh_harness.cli import (
        FINISH_POLICY_READ_ATTEMPTS,
        _end_run_before_first_round,
        _resolve_finish_policy_at_worker_start,
    )
except ImportError:  # pragma: no cover - the pre-fix source
    FINISH_POLICY_READ_ATTEMPTS = 0
    _end_run_before_first_round = None
    _resolve_finish_policy_at_worker_start = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


def _write_owner_record(run_dir: Path, **fields: Any) -> Path:
    """Write the owner record the supervisor writes for a queued launch.

    ``supervisor/service.py`` stamps the reservation with the queue entry's
    ``on_finish`` and ``result_files`` BEFORE it spawns the worker, so the
    record on disk is the durable copy of the promise.
    """
    control = run_dir / "control"
    control.mkdir(parents=True, exist_ok=True)
    path = control / "owner.json"
    payload = {"run_id": run_dir.name, "pid": 0, "state": "starting"}
    payload.update(fields)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class _CountingStore:
    """A store that fails a fixed number of times, then answers."""

    def __init__(self, failures: int, entry: Any = None) -> None:
        self.failures = failures
        self.entry = entry
        self.calls = 0

    def get(self, queue_id: str) -> Any:
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError(f"the store is down (attempt {self.calls})")
        return self.entry


def _patch_configured_store(store: Any):
    """Patch the CONFIGURED store the worker reads the policy from."""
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


def _entry(on_finish: str = "end", result_files: Any = None) -> Any:
    """A queue entry carrying a finish policy."""

    class _Entry:
        def __init__(self) -> None:
            self.on_finish = on_finish
            self.result_files = list(
                result_files if result_files is not None else ["out/report.json"]
            )

    return _Entry()


@pytest.fixture(autouse=True)
def _the_worker_start_api_exists() -> None:
    """Fail every test with a clear message on the PRE-FIX source.

    On the pre-fix source these three names do not exist, so the import
    above left them at their placeholder values.  The tests then fail on
    this assertion -- which says exactly what is missing -- instead of
    dying on a ``TypeError`` in the middle of the test body.
    """
    assert _resolve_finish_policy_at_worker_start is not None, (
        "cli.py must expose _resolve_finish_policy_at_worker_start: the "
        "finish policy is read (and retried) at worker start"
    )
    assert _end_run_before_first_round is not None, (
        "cli.py must expose _end_run_before_first_round: a run whose policy "
        "cannot be read ends BEFORE its first round, so nothing is paid"
    )
    assert FINISH_POLICY_READ_ATTEMPTS == 3, (
        "the policy read must be retried up to 3 times"
    )


# ---------------------------------------------------------------------------
# 1. The read is retried
# ---------------------------------------------------------------------------


def test_a_transient_store_failure_is_retried_and_the_policy_is_found(
    tmp_path: Path,
) -> None:
    """A store that fails once is read again, and the policy comes back."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    store = _CountingStore(failures=1, entry=_entry())

    with _patch_configured_store(store):
        policy = _resolve_finish_policy_at_worker_start(
            _args(runs_root=str(runs_root), queue_id="q-x"), tmp_path
        )

    assert store.calls == 2, "the read must be retried once before it gives up"
    assert policy.read_error == ""
    assert policy.mode == "end"
    assert policy.result_files == ("out/report.json",)


def test_the_read_is_attempted_at_most_three_times(tmp_path: Path) -> None:
    """A store that never answers is read three times, not once."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    store = _CountingStore(failures=99)

    with _patch_configured_store(store):
        policy = _resolve_finish_policy_at_worker_start(
            _args(runs_root=str(runs_root), queue_id="q-x"), tmp_path
        )

    assert store.calls == FINISH_POLICY_READ_ATTEMPTS == 3
    assert policy.read_error


def test_the_retry_pause_is_short(tmp_path: Path) -> None:
    """The pause between the attempts is short: the worker is about to spend.

    The worker is about to run paid rounds, so it must not sit in a long
    backoff.  The pause is a fraction of a second, not seconds.
    """
    try:
        from lh_harness.cli import FINISH_POLICY_RETRY_PAUSE_SECONDS
    except ImportError:  # pragma: no cover - the pre-fix source
        pytest.fail(
            "cli.py must expose FINISH_POLICY_RETRY_PAUSE_SECONDS: the pause "
            "between two policy reads has to be a short one"
        )

    assert 0 < FINISH_POLICY_RETRY_PAUSE_SECONDS <= 1.0


# ---------------------------------------------------------------------------
# 2. The owner record is the fallback
# ---------------------------------------------------------------------------


def test_the_owner_record_is_used_when_the_entry_cannot_be_read(
    tmp_path: Path,
) -> None:
    """The entry is unreadable, but the owner record still has the policy."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    run_dir = runs_root / "run-1"
    _write_owner_record(
        run_dir, on_finish="end", result_files=["out/report.json"]
    )
    store = _CountingStore(failures=99)

    with _patch_configured_store(store):
        policy = _resolve_finish_policy_at_worker_start(
            _args(runs_root=str(runs_root), queue_id="q-x"),
            tmp_path,
            run_dir=run_dir,
        )

    assert policy.read_error == "", (
        "the owner record holds the policy, so the run must not be told that "
        "it could not be read"
    )
    assert policy.mode == "end"
    assert policy.result_files == ("out/report.json",)


def test_the_owner_record_fallback_needs_no_queue_store_at_all(
    tmp_path: Path,
) -> None:
    """Even a store that raises on every call is survived by the owner record."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    run_dir = runs_root / "run-1"
    _write_owner_record(
        run_dir, on_finish="end", result_files=["out/report.json"]
    )

    class _ExplodingStore:
        def get(self, queue_id: str) -> Any:
            raise RuntimeError("the store is down")

    with _patch_configured_store(_ExplodingStore()):
        policy = _resolve_finish_policy_at_worker_start(
            _args(runs_root=str(runs_root), queue_id="q-x"),
            tmp_path,
            run_dir=run_dir,
        )

    assert policy.read_error == ""
    assert policy.mode == "end"


def test_a_damaged_owner_record_does_not_crash_the_worker(tmp_path: Path) -> None:
    """A broken owner record is not a crash: the run ends with the reason."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    run_dir = runs_root / "run-1"
    control = run_dir / "control"
    control.mkdir(parents=True, exist_ok=True)
    (control / "owner.json").write_text("{not json", encoding="utf-8")

    with _patch_configured_store(_CountingStore(failures=99)):
        policy = _resolve_finish_policy_at_worker_start(
            _args(runs_root=str(runs_root), queue_id="q-x"),
            tmp_path,
            run_dir=run_dir,
        )

    assert policy.read_error
    assert policy.read_error.startswith(f"{POLICY_UNREADABLE}:")


# ---------------------------------------------------------------------------
# 3. Both fail: the run ends BEFORE the first round
# ---------------------------------------------------------------------------


def test_both_sources_failing_ends_the_run_with_the_fixed_reason(
    tmp_path: Path,
) -> None:
    """No entry and no owner record: the run ends with ``policy_unreadable``."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    run_dir = runs_root / "run-1"
    run_dir.mkdir(parents=True, exist_ok=True)

    with _patch_configured_store(_CountingStore(failures=99)):
        policy = _resolve_finish_policy_at_worker_start(
            _args(runs_root=str(runs_root), queue_id="q-x"),
            tmp_path,
            run_dir=run_dir,
        )

    assert policy.read_error
    assert policy.read_error.startswith(f"{POLICY_UNREADABLE}:")


def test_the_run_that_ends_before_the_first_round_ran_no_round(
    tmp_path: Path,
) -> None:
    """The report of a stopped run says ``rounds_run`` 0: nothing was paid."""
    log_dir = tmp_path / "lh_harness"
    log_dir.mkdir(parents=True, exist_ok=True)
    reason = f"{POLICY_UNREADABLE}: the finish policy of queue entry q-x could not be read"

    _end_run_before_first_round(log_dir, "the task", reason, max_rounds=5)

    report = json.loads((log_dir / "report.json").read_text(encoding="utf-8"))
    assert report["status"] == "failed"
    assert report["rounds_run"] == 0
    assert report["abort_reason"] == reason
    assert report["failure_reason"] == reason
    assert report["completion_satisfied"] is False


def test_the_stopped_run_leaves_no_round_directory(tmp_path: Path) -> None:
    """No round was run, so there is no round directory to find."""
    log_dir = tmp_path / "lh_harness"
    log_dir.mkdir(parents=True, exist_ok=True)

    _end_run_before_first_round(
        log_dir,
        "the task",
        f"{POLICY_UNREADABLE}: unreadable",
        max_rounds=5,
    )

    role_dir = log_dir / "role_orchestration"
    rounds = list(role_dir.glob("round_*")) if role_dir.is_dir() else []
    assert not rounds


def test_the_stopped_run_writes_one_terminal_event(tmp_path: Path) -> None:
    """Exactly one run-log event, so the run reads like any failed worker."""
    log_dir = tmp_path / "lh_harness"
    log_dir.mkdir(parents=True, exist_ok=True)

    _end_run_before_first_round(
        log_dir,
        "the task",
        f"{POLICY_UNREADABLE}: unreadable",
        max_rounds=5,
    )

    events_path = log_dir / "role_orchestration" / "events.jsonl"
    events = [
        json.loads(line)
        for line in events_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    failed = [e for e in events if e.get("event") == "role_harness_failed"]
    assert len(failed) == 1
    assert failed[0]["rounds_run"] == 0
    assert failed[0]["reason"].startswith(f"{POLICY_UNREADABLE}:")


# ---------------------------------------------------------------------------
# The reason of a stopped run is never retryable
# ---------------------------------------------------------------------------


def test_a_run_stopped_before_its_first_round_is_never_requeued(
    tmp_path: Path,
) -> None:
    """The reason of a stopped run is NOT-retryable, whatever it carries."""
    from lh_harness.launcher import _classify_failure_cause

    for detail in (
        "connection timeout expired",
        "canceling statement due to statement timeout",
        "q-31fe4294b694e42c",
        "NO_OUTPUT_STALL",
    ):
        reason = f"{POLICY_UNREADABLE}: {detail}"
        assert _classify_failure_cause(reason) is None, (
            f"{reason!r} must not be classified as a retryable provider fault"
        )


# ---------------------------------------------------------------------------
# A run with no queue id is untouched
# ---------------------------------------------------------------------------


def test_a_run_without_a_queue_id_still_asks(tmp_path: Path) -> None:
    """No queue id: no policy, and the run asks, exactly as before."""
    policy = _resolve_finish_policy_at_worker_start(
        _args(runs_root=str(tmp_path / "runs"), queue_id=None), tmp_path
    )

    assert policy.mode == "ask"
    assert policy.result_files == ()
    assert policy.read_error == ""
    assert policy.is_unreadable is False


def test_a_run_without_a_queue_id_never_reads_the_store(tmp_path: Path) -> None:
    """No queue id means no store read at all -- no retries, no owner record."""
    store = _CountingStore(failures=99)

    with _patch_configured_store(store):
        policy = _resolve_finish_policy_at_worker_start(
            _args(runs_root=str(tmp_path / "runs"), queue_id=None), tmp_path
        )

    assert store.calls == 0
    assert policy.read_error == ""
    assert policy.mode == "ask"


# ---------------------------------------------------------------------------
# The ordinary run: an entry that is KNOWN to have no on_finish
# ---------------------------------------------------------------------------


def test_an_entry_without_a_finish_policy_still_asks(tmp_path: Path) -> None:
    """An entry that carries "ask" is read as "ask": nothing is unreadable."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    store = _CountingStore(failures=0, entry=_entry(on_finish="ask", result_files=[]))

    with _patch_configured_store(store):
        policy = _resolve_finish_policy_at_worker_start(
            _args(runs_root=str(runs_root), queue_id="q-x"), tmp_path
        )

    assert policy.mode == "ask"
    assert policy.read_error == ""
    assert policy.is_unreadable is False


def test_an_owner_record_without_a_finish_policy_leaves_the_policy_unreadable(
    tmp_path: Path,
) -> None:
    """An owner record with no finish policy says nothing: it cannot be read.

    The name of this test used to say the opposite of what it asserts: it
    said the run "still asks", while the body asserted that the policy was
    UNREADABLE.  It is renamed to say what it really checks.

    Why the body is right: the entry could not be read, so the run cannot
    know whether it was told to close itself.  The owner record carries no
    policy either, so there is nothing to fall back to.  The run therefore
    ends BEFORE its first round with the fixed reason
    ``policy_unreadable`` -- see ``test_an_ordinary_run_with_a_damaged_entry
    _file_ends_before_its_first_round`` for the full decision.
    """
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    run_dir = runs_root / "run-1"
    _write_owner_record(run_dir)

    with _patch_configured_store(_CountingStore(failures=99)):
        policy = _resolve_finish_policy_at_worker_start(
            _args(runs_root=str(runs_root), queue_id="q-x"),
            tmp_path,
            run_dir=run_dir,
        )

    assert policy.read_error
    assert policy.read_error.startswith(f"{POLICY_UNREADABLE}:")


# ---------------------------------------------------------------------------
# easybutt0n-440, fix C: the ordinary run, and the two cases that are NOT the
# same thing.
#
# There are two cases, and the difference between them is the WHOLE decision:
#
# * the entry was READ and it is KNOWN to carry no ``on_finish``.  Nothing
#   was lost: the entry answered.  The run has no policy, so it asks, byte
#   for byte as before a1784e0e.  This is the ordinary run.
# * the entry could NOT be read: it is damaged, or it is gone.  The file
#   store answers ``None`` for both (see ``queue.py::QueueStore._read_path``),
#   so the store cannot tell them apart -- and neither can we.  The entry
#   may well have carried ``on_finish="end"``; we simply cannot prove it.
#
# The DECISION for the second case: STOP BEFORE ROUND ONE.
#
# Why not ask, as before a1784e0e: asking is only safe when the run really
# has no policy.  A run that WAS told to close itself and cannot prove it
# would open the approval and wait for a person forever -- the exact silent
# downgrade a1784e0e was written to remove.  The cost of asking when we do
# not know is a run that hangs; the cost of stopping when we do not know is
# a run that ends without having spent anything.
#
# Why it is never FAILED after paid rounds: the run ends AT WORKER START,
# so ``rounds_run`` is 0.  Nothing was paid, and the reason is the FIXED
# WORD ``policy_unreadable``, so the classifier never reads the detail
# behind the colon and never requeues the run as a second paid attempt.
# ---------------------------------------------------------------------------


def test_a_known_no_policy_entry_keeps_asking_byte_for_byte(
    tmp_path: Path,
) -> None:
    """An entry that was READ and carries no policy asks, byte for byte.

    This is the ordinary run, and it is compared FIELD FOR FIELD with the
    policy the pre-a1784e0e code produced for it -- the plain default.  The
    contract says "ask" is byte for byte today's behaviour, and today the
    policy of an entry without a policy was the default ``FinishPolicy()``.
    """
    from lh_harness.on_finish import FinishPolicy

    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    store = _CountingStore(failures=0, entry=_entry(on_finish="ask", result_files=[]))

    with _patch_configured_store(store):
        policy = _resolve_finish_policy_at_worker_start(
            _args(runs_root=str(runs_root), queue_id="q-x"), tmp_path
        )

    # The plain default policy: every field, exactly as before a1784e0e.
    assert policy == FinishPolicy()
    assert policy.mode == "ask"
    assert policy.result_files == ()
    assert policy.workspace == ""
    assert policy.read_error == ""
    assert policy.is_unreadable is False
    assert policy.summary() == "on_finish=ask"


def test_a_known_no_policy_entry_is_not_retried_as_unreadable(
    tmp_path: Path,
) -> None:
    """A readable entry without a policy is read ONCE and kept.

    The read is not retried either: the entry answered, so there is nothing
    to retry, and a retry would look like the entry was broken.
    """
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    store = _CountingStore(failures=0, entry=_entry(on_finish="ask", result_files=[]))

    with _patch_configured_store(store):
        policy = _resolve_finish_policy_at_worker_start(
            _args(runs_root=str(runs_root), queue_id="q-x"), tmp_path
        )

    assert store.calls == 1
    assert policy.read_error == ""


def test_an_ordinary_run_with_a_damaged_entry_file_ends_before_its_first_round(
    tmp_path: Path,
) -> None:
    """A DAMAGED entry file: the run ends before it spends anything.

    The decision of fix C.  The entry file is damaged, so the file store
    answers ``None`` for it, so the run cannot prove it was told to close
    itself.  It ends BEFORE the first round with the fixed reason.
    """
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    run_dir = runs_root / "run-1"
    run_dir.mkdir(parents=True, exist_ok=True)
    queue_dir = runs_root / "queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    (queue_dir / "q-x.json").write_text("{not json", encoding="utf-8")

    policy = _resolve_finish_policy_at_worker_start(
        _args(runs_root=str(runs_root), queue_id="q-x"),
        tmp_path,
        run_dir=run_dir,
    )

    assert policy.is_unreadable is True
    assert policy.read_error.startswith(f"{POLICY_UNREADABLE}:")


def test_an_ordinary_run_with_a_missing_entry_file_ends_before_its_first_round(
    tmp_path: Path,
) -> None:
    """A MISSING entry file: the same decision as the damaged one.

    The file store answers ``None`` for a missing file and for a damaged
    one, so the two cases are the SAME case and get the same answer.
    """
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    run_dir = runs_root / "run-1"
    run_dir.mkdir(parents=True, exist_ok=True)

    policy = _resolve_finish_policy_at_worker_start(
        _args(runs_root=str(runs_root), queue_id="q-x"),
        tmp_path,
        run_dir=run_dir,
    )

    assert policy.is_unreadable is True
    assert policy.read_error.startswith(f"{POLICY_UNREADABLE}:")


def test_a_damaged_entry_never_ends_failed_after_paid_rounds(
    tmp_path: Path,
) -> None:
    """The stopped run reports ZERO rounds: nothing was paid for it.

    This is the invariant of the whole task: an UNREADABLE finish policy
    must never cost a second paid run.  The run stops at worker start, so
    the report says ``rounds_run`` 0 and the reason is the fixed word.
    """
    log_dir = tmp_path / "lh_harness"
    log_dir.mkdir(parents=True, exist_ok=True)
    reason = f"{POLICY_UNREADABLE}: queue entry q-x was not found in the configured queue store"

    _end_run_before_first_round(log_dir, "the task", reason, max_rounds=5)

    report = json.loads((log_dir / "report.json").read_text(encoding="utf-8"))
    assert report["rounds_run"] == 0
    assert report["status"] == "failed"
    assert report["failure_reason"] == reason


def test_the_unreadable_reason_is_not_prefixed_twice(tmp_path: Path) -> None:
    """The detail behind the colon must not repeat the fixed word.

    The reason is the FIXED WORD followed by the detail after a colon.  The
    detail is itself a reason built by ``policy_unreadable_reason``, so it
    used to arrive with the word already on it, and the run said
    ``policy_unreadable: ... : policy_unreadable: ...``.  The classifier
    only ever reads the word in front of the FIRST colon, so this was never
    a correctness bug -- but it is a confusing message, and a reader who
    greps for the word finds it twice.
    """
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    run_dir = runs_root / "run-1"
    run_dir.mkdir(parents=True, exist_ok=True)

    policy = _resolve_finish_policy_at_worker_start(
        _args(runs_root=str(runs_root), queue_id="q-x"),
        tmp_path,
        run_dir=run_dir,
    )

    assert policy.read_error.count(POLICY_UNREADABLE) == 1, (
        f"the fixed word must appear once: {policy.read_error!r}"
    )


def test_the_stopped_ordinary_run_is_never_requeued(tmp_path: Path) -> None:
    """The reason of the stopped ordinary run is NOT-retryable.

    Whatever the detail behind the colon says -- and the detail of a
    damaged or missing entry names the queue id -- the run is never queued
    again.
    """
    from lh_harness.launcher import _classify_failure_cause

    for detail in (
        "connection timeout expired",
        "canceling statement due to statement timeout",
        "q-31fe4294b694e42c",
        "NO_OUTPUT_STALL",
    ):
        reason = f"{POLICY_UNREADABLE}: {detail}"
        assert _classify_failure_cause(reason) is None, (
            f"{reason!r} must not be classified as a retryable provider fault"
        )


def test_the_decision_for_an_unreadable_entry_is_stated_in_the_code() -> None:
    """The DECISION of fix C is a stated thing in the source, not a default.

    The request asks for an explicit decision between "ask" and "stop
    before round one", and for the decision to be readable as a decision.
    So it lives in a named constant, next to the branch that carries it
    out, and it says which way the decision went.
    """
    try:
        from lh_harness.cli import (
            FINISH_POLICY_KNOWN_ABSENT_DECISION,
            FINISH_POLICY_UNREADABLE_DECISION,
        )
    except ImportError:  # pragma: no cover - the pre-fix-C source
        pytest.fail(
            "cli.py must expose FINISH_POLICY_UNREADABLE_DECISION and "
            "FINISH_POLICY_KNOWN_ABSENT_DECISION: the decision for an entry "
            "that cannot be read has to be stated, not implied"
        )

    assert FINISH_POLICY_UNREADABLE_DECISION == "stop_before_first_round"
    assert FINISH_POLICY_KNOWN_ABSENT_DECISION == "ask"
