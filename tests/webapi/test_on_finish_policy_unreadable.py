"""easybutt0n-440 (finding 1): an UNREADABLE finish policy is never retryable.

The fault: the reason a finish policy could not be read was FREE TEXT, and
it became the end reason of the run.  The classifier reads the WORDS of a
failure text, so an unreadable policy that happened to say "timeout" was
classified as ``episode_timeout``, a queue id that contains "429" was
classified as ``provider_rate_limit``, and a run that carried an earlier
``NO_OUTPUT_STALL`` was classified as ``provider_stall``.  All three are
RETRYABLE, so finished work ended FAILED and was queued again -- a SECOND PAID
RUN for a run that had already spent its rounds.

The fix, in three parts:

1.  A fixed reason word ``policy_unreadable`` exists in EVERY end-reasons
    list, and the underlying store/error text is kept AFTER a colon
    (``policy_unreadable: connection timeout expired``), never mixed into
    the word.
2.  The classifier returns NOT-retryable for ``policy_unreadable`` whatever
    the text behind the colon says -- the four texts the reviewer named are
    pinned below.
3.  The store's own requeue guard refuses a successor for the same reason,
    so the refusal does not depend on the launcher asking first.

The reason the word has to be FIXED is the whole point: a free-text reason
cannot be classified safely, because any word in it can be mistaken for a
provider fault.  The fixed word is the only part the classifier reads.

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
from lh_harness.on_finish import END_REASONS, FinishPolicy, finish_policy_for_queue_entry
from lh_harness.pg_queue import _pg_end_reason_word
from lh_harness.queue import (
    ON_FINISH_END_REASONS,
    QueueEntry,
    QueueStore,
    _end_reason_word,
    _is_end_reason as queue_is_end_reason,
)


# ---------------------------------------------------------------------------
# The fixed word
# ---------------------------------------------------------------------------

#: The fixed reason word of an unreadable finish policy.
POLICY_UNREADABLE = "policy_unreadable"

#: The exact texts the reviewer named.  Each one used to be read as a
#: RETRYABLE provider fault, which queued a second paid run.
#:
#:  * "connection timeout expired"          -> episode_timeout
#:  * "canceling statement due to statement timeout" -> episode_timeout
#:  * a queue id that contains "429"         -> provider_rate_limit
#:  * an earlier NO_OUTPUT_STALL             -> provider_stall
REVIEWER_TEXTS = (
    "connection timeout expired",
    "canceling statement due to statement timeout",
    "q-31fe4294b694e42c",
    "NO_OUTPUT_STALL",
)


def test_the_fixed_word_is_in_every_end_reasons_list() -> None:
    """Every end-reasons list names ``policy_unreadable``.

    There are several copies of the list in the tree (the module that owns
    the contract and the copies the stores keep so they cannot disagree).
    A list that does not name the word is a list that classifies the reason
    by its free text -- and that is the fault.
    """
    assert POLICY_UNREADABLE in END_REASONS
    assert POLICY_UNREADABLE in ON_FINISH_END_REASONS
    # The two lists must agree, or the launcher and the store disagree
    # about the same text.
    assert tuple(END_REASONS) == tuple(ON_FINISH_END_REASONS)


def test_the_two_end_reason_lists_still_agree() -> None:
    """The two lists hold the same reasons, word for word."""
    assert tuple(END_REASONS) == tuple(ON_FINISH_END_REASONS)


def test_the_store_copies_name_the_word_too() -> None:
    """The Postgres store's own copy of the rule names the word.

    The store keeps its own list so it can refuse a successor without an
    import cycle; a copy that does not name the word would requeue.
    """
    assert _pg_end_reason_word(POLICY_UNREADABLE) == POLICY_UNREADABLE


# ---------------------------------------------------------------------------
# The four exact texts: NEVER retryable
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", REVIEWER_TEXTS)
def test_the_text_behind_the_colon_never_makes_the_reason_retryable(text: str) -> None:
    """A ``policy_unreadable`` reason is not retryable, whatever it carries.

    The text after the colon is DETAIL.  It must never be read as the
    reason, so a timeout, a 429 or a stall signal in the detail cannot
    turn an unreadable policy into a retry.
    """
    reason = f"{POLICY_UNREADABLE}: {text}"

    assert _classify_failure_cause(reason) is None
    assert _is_retryable_cause(reason) is False
    assert launcher_is_end_reason(reason) is True
    assert queue_is_end_reason(reason) is True


@pytest.mark.parametrize("text", REVIEWER_TEXTS)
def test_the_reviewer_texts_are_retryable_on_their_own(text: str) -> None:
    """The bare texts ARE retryable -- so the fix is the WORD, not the text.

    This is the red-before evidence, kept green: a bare "timeout" or "429"
    must stay retryable, otherwise the fix would have changed the retry
    rules for every other kind of failure.
    """
    classified = _classify_failure_cause(text)

    assert classified is not None, f"{text!r} must stay retryable on its own"


def test_the_reason_word_is_the_part_before_the_colon() -> None:
    """The word is read from the first segment, the detail from the rest."""
    reason = f"{POLICY_UNREADABLE}: connection timeout expired"

    assert _end_reason_word(reason) == POLICY_UNREADABLE
    assert _end_reason_word(reason.lower()) == POLICY_UNREADABLE


def test_the_reason_is_found_in_every_pipe_separated_part() -> None:
    """The joined launcher text carries the reason in one of its parts.

    The launcher joins ``abort_reason | failure_reason | <signals> | run
    <status>``, so the reason is not necessarily in the first part.
    """
    joined = (
        f"{POLICY_UNREADABLE}: connection timeout expired | run failed"
    )
    assert _classify_failure_cause(joined) is None
    assert _end_reason_word(joined) == POLICY_UNREADABLE

    joined_with_stall = (
        f"{POLICY_UNREADABLE} | max_rounds | NO_OUTPUT_STALL | run failed"
    )
    assert _classify_failure_cause(joined_with_stall) is None


def test_a_run_with_an_earlier_no_output_stall_is_not_retryable() -> None:
    """The stall signal does not win over the unreadable policy."""
    reason = f"{POLICY_UNREADABLE}: q-31fe4294b694e42c"

    assert _classify_failure_cause(reason) is None
    assert _classify_failure_cause(f"{reason} | NO_OUTPUT_STALL | run failed") is None


# ---------------------------------------------------------------------------
# The reason is STORED with the fixed word
# ---------------------------------------------------------------------------


def test_the_unreadable_policy_carries_the_fixed_word(tmp_path: Path) -> None:
    """The policy that could not be read says so with the fixed word.

    The text behind the colon is the detail of the store error; the word
    in front of the colon is what the classifier reads.
    """

    class _DownStore:
        def get(self, queue_id: str) -> Any:
            raise RuntimeError("could not connect to server")

    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)

    policy = finish_policy_for_queue_entry(runs_root, "q-x", store=_DownStore())

    assert policy.is_unreadable is True
    assert policy.read_error.startswith(f"{POLICY_UNREADABLE}:")
    # The detail is kept, after the colon.
    assert "could not connect to server" in policy.read_error


def test_a_missing_entry_carries_the_fixed_word(tmp_path: Path) -> None:
    """An entry that is gone says so with the fixed word too."""

    class _EmptyStore:
        def get(self, queue_id: str) -> Any:
            return None

    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)

    policy = finish_policy_for_queue_entry(runs_root, "q-gone", store=_EmptyStore())

    assert policy.is_unreadable is True
    assert policy.read_error.startswith(f"{POLICY_UNREADABLE}:")
    assert "q-gone" in policy.read_error


def test_a_policy_that_was_read_carries_no_reason(tmp_path: Path) -> None:
    """A readable policy is NOT an unreadable policy: no word at all."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)

    policy = finish_policy_for_queue_entry(runs_root, None)

    assert policy.read_error == ""
    assert policy.is_unreadable is False
    assert policy.mode == "ask"


def test_the_finish_policy_of_an_unreadable_entry_is_not_retryable() -> None:
    """The policy object itself, read through the classifier, is safe.

    The reason the run ends with is the policy's own text, so the
    classifier must read the word, not the free text.
    """
    policy = FinishPolicy(
        mode="ask",
        read_error=f"{POLICY_UNREADABLE}: canceling statement due to statement timeout",
    )

    assert _classify_failure_cause(policy.read_error) is None


# ---------------------------------------------------------------------------
# The store refuses the successor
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


def test_the_store_refuses_to_requeue_an_unreadable_policy(tmp_path: Path) -> None:
    """No successor entry is created for a run whose policy was unreadable.

    The refusal lives in the store, so it holds no matter who asks for the
    successor.
    """
    store = QueueStore(tmp_path / "runs")
    entry = store.create(_body(tmp_path))
    store.mark_failed(entry.queue_id, "provider_quota | run failed")

    reason = f"{POLICY_UNREADABLE}: connection timeout expired"
    with pytest.raises(ValueError) as excinfo:
        store.requeue(entry.queue_id, reason)

    assert "not retryable" in str(excinfo.value)
    assert len(store.list()) == 1


def test_the_launcher_refuses_to_retry_an_unreadable_policy() -> None:
    """The launcher's own retry rule says the same thing."""
    reason = f"{POLICY_UNREADABLE}: q-31fe4294b694e42c"

    assert _is_retryable_cause(reason) is False
    assert _classify_failure_cause(reason) is None


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def test_the_gate_ends_the_run_failed_with_the_fixed_word(tmp_path: Path) -> None:
    """The gate ends the run FAILED and the reason names the fixed word."""
    import asyncio

    from lh_harness.dashboard.gate import make_human_hook
    from lh_harness.dashboard.state import DashboardState

    state = DashboardState(log_dir=tmp_path / "logs", control_enabled=True)
    policy = FinishPolicy(
        mode="ask",
        read_error=f"{POLICY_UNREADABLE}: the finish policy of queue entry q-x could not be read: connection timeout expired",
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
    assert decision["end_reason"].startswith(f"{POLICY_UNREADABLE}:")
    assert decision["failure_reason"] == decision["end_reason"]
    # No approval was ever created: the run must not wait for a person.
    assert state.get_approval("") is None
    assert list(state.list_approvals()) == []


def test_the_gate_reason_is_not_retryable(tmp_path: Path) -> None:
    """The reason the gate records is safe to classify.

    This is the join between the gate and the launcher: the gate writes the
    reason, the launcher classifies it, and the two must agree.
    """
    import asyncio

    from lh_harness.dashboard.gate import make_human_hook
    from lh_harness.dashboard.state import DashboardState

    state = DashboardState(log_dir=tmp_path / "logs", control_enabled=True)
    policy = FinishPolicy(
        mode="ask",
        read_error=f"{POLICY_UNREADABLE}: q-31fe4294b694e42c",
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

    assert _classify_failure_cause(decision["end_reason"]) is None
    assert _is_retryable_cause(decision["end_reason"]) is False
