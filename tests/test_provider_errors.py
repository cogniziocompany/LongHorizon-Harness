"""Classification boundaries for terminal agent-CLI failures."""

import pytest

from lh_harness.provider_errors import classify_agent_runtime_failure
from lh_harness.types import EpisodeResult


def test_guard_snapshot_failure_is_not_a_runtime_failure():
    """A read-only-guard snapshot failure must fail the round, not the run.

    The guard rejects the audit fail-closed when it cannot inspect every
    workspace path (e.g. a build directory changing underneath the walk).
    That is a local audit-validity problem: the episode itself ran to
    completion, so classifying it as a provider failure — and aborting the
    whole run — turns a transient filesystem race into a fatal outcome.
    """

    result = EpisodeResult(
        status="error",
        error=(
            "Auditor workspace read-only guard could not inspect every path; "
            "the audit was rejected fail-closed."
        ),
        metadata={
            "verifier_workspace_snapshot_errors": [
                "target/debug/incremental/x.o: OSError: [Errno 9] Bad file descriptor"
            ]
        },
    )

    assert classify_agent_runtime_failure(result) is None


def test_plain_provider_error_is_still_terminal():
    """Genuine runtime failures keep their terminal classification."""

    result = EpisodeResult(status="error", error="connection reset by peer")

    failure = classify_agent_runtime_failure(result)
    assert failure is not None
    assert failure.abort_reason == "provider_network"


def _guard_rejected_result(**overrides):
    """An episode whose audit the guard rejected fail-closed."""

    from lh_harness.provider_errors import GUARD_REJECTION_MESSAGE

    fields = {
        "status": "error",
        "error": GUARD_REJECTION_MESSAGE,
        "metadata": {
            "verifier_workspace_snapshot_errors": [
                "target/debug/incremental/x.o: OSError: [Errno 9] Bad file descriptor"
            ]
        },
    }
    metadata_overrides = overrides.pop("metadata", {})
    fields.update(overrides)
    fields["metadata"] = {**fields["metadata"], **metadata_overrides}
    return EpisodeResult(**fields)


def test_guard_rejection_with_stderr_noise_is_still_round_level():
    """Harmless stderr from a healthy episode must not resurrect the abort."""

    result = _guard_rejected_result(
        metadata={"stderr_tail": "warning: unused variable `x`"}
    )

    assert classify_agent_runtime_failure(result) is None


def test_guard_rejection_does_not_hide_authentication_failure():
    """A terminal provider failure coexisting with snapshot errors stays terminal.

    Hiding it would make the manager retry until the round budget is
    exhausted instead of surfacing the real authentication problem.
    """

    from lh_harness.provider_errors import GUARD_REJECTION_MESSAGE

    result = _guard_rejected_result(
        error=f"401 Unauthorized: invalid api key\n{GUARD_REJECTION_MESSAGE}",
    )

    failure = classify_agent_runtime_failure(result)
    assert failure is not None
    assert failure.abort_reason == "provider_authentication"


def test_guard_rejection_does_not_hide_network_failure_in_stderr():
    result = _guard_rejected_result(
        metadata={"stderr_tail": "connection reset by peer"}
    )

    failure = classify_agent_runtime_failure(result)
    assert failure is not None
    assert failure.abort_reason == "provider_network"


def test_guard_rejection_does_not_hide_hard_runtime_signal():
    result = _guard_rejected_result(
        metadata={
            "runtime_signals": [
                {"signal": "AGENT_EXIT=1", "evidence": "AGENT_EXIT=1"}
            ]
        },
    )

    failure = classify_agent_runtime_failure(result)
    assert failure is not None
    assert failure.abort_reason == "provider_provider_error"


def test_guard_rejection_does_not_hide_episode_timeout():
    """A timed-out audited episode stays a timeout for manager recovery."""

    result = _guard_rejected_result(
        status="timeout",
        error="Episode timed out after 1800s",
    )

    failure = classify_agent_runtime_failure(result)
    assert failure is not None
    assert failure.abort_reason == "provider_timeout"


def test_guard_rejection_does_not_hide_agent_error_records():
    """Failure records in the actions log count as real evidence."""

    import json as _json

    result = _guard_rejected_result(
        actions_log=_json.dumps(
            {"type": "turn.failed", "error": {"message": "AGENT_TURN_FAILED"}}
        ),
    )

    failure = classify_agent_runtime_failure(result)
    assert failure is not None
    assert failure.abort_reason == "provider_provider_error"


def test_499_no_body_is_a_first_byte_timeout():
    """A 499 with no body means no first byte from the router in 60 s.

    Nothing failed upstream: the caller hung up while the request was still
    queued behind a busy lane or waiting on a slow first token. It must not
    be reported as a generic provider error.
    """

    result = EpisodeResult(
        status="error",
        error="Agent provider API Error: 499 status code (no body)",
    )

    failure = classify_agent_runtime_failure(result)
    assert failure is not None
    assert failure.kind == "first_byte_timeout"
    assert failure.abort_reason == "provider_first_byte_timeout"
    assert "No first byte from router in 60 s" in failure.user_message


def test_first_byte_timeout_is_requeued_by_the_launcher():
    """The launcher treats provider_first_byte_timeout as retryable."""

    from lh_harness.launcher import _classify_failure_cause

    cause = _classify_failure_cause(
        "provider_first_byte_timeout | Agent provider API Error: 499 status code (no body)"
    )
    assert cause == "episode_timeout"


def test_rate_limit_keeps_precedence_over_499():
    """A message carrying both 429 and 499 stays a rate limit."""

    result = EpisodeResult(status="error", error="429 too many requests (after 499)")

    failure = classify_agent_runtime_failure(result)
    assert failure is not None
    assert failure.abort_reason == "provider_rate_limit"


# --- easybutt0n-516: a cgroup OOM kill is not a provider error -------------
#
# Run 20261230T095939Z_be0f64a6 reported "Stopped: provider_provider_error"
# because the kernel killed the command line agent at the 2 GB run limit.  The
# ONLY evidence is the worker cgroup's own oom_kill counter rising; "Killed",
# exit 137 and signal 9 are NOT evidence.

_TWO_GIB = 2 * 1024 * 1024 * 1024
_FAULT_TEXT = "unrecognized_model minimax-m3:minimax (generate_session_title) Killed"


def _memory_kill(kills: int = 2) -> dict:
    """The metadata the adapter records when the oom_kill counter rose."""
    return {"kills": kills, "limit_bytes": _TWO_GIB, "peak_bytes": _TWO_GIB}


@pytest.mark.parametrize(
    "label,status,error,kills", [
        ("plain", "error", "agent process died", 2),  # (a)
        ("fault text", "error", _FAULT_TEXT, 2),  # (b)
        ("rate limit text", "error", "429 too many requests", 1),  # (e)
        # A timeout with a risen counter is a memory kill, not a timeout.
        ("timed out", "timeout", "Episode timed out after 1800s.", 2),
    ],
)
def test_a_risen_counter_is_reported_as_out_of_memory(label, status, error, kills):
    """(a), (b), (e), timeout A risen oom_kill counter names the memory limit."""
    result = EpisodeResult(
        status=status, error=error, metadata={"memory_kill": _memory_kill(kills)})
    failure = classify_agent_runtime_failure(result)
    assert failure is not None, label
    assert failure.kind == "out_of_memory", label
    assert failure.abort_reason == "out_of_memory", label
    assert "2048" in failure.message, label  # the limit in MB
    assert "2048" in failure.user_message, label  # the peak in MB
    assert str(kills) in failure.message, label  # the kill count
    assert "provider" not in failure.abort_reason, label  # no provider blame


@pytest.mark.parametrize(
    "label,error,metadata,kind", [
        # (c) The word "Killed" alone is NOT evidence: a user abort looks the
        # same, so today's generic kind stands.
        ("killed", _FAULT_TEXT, {}, "provider_error"),
        # (d) A real 429 with no memory evidence keeps its provider kind.
        ("rate limit", "429 too many requests", {}, "rate_limit"),
        # (f) A counter that can not be read leaves the classification as today.
        ("unreadable", "429 too many requests", {"memory_kill": None}, "rate_limit"),
        ("zero kills", "429 too many requests",
         {"memory_kill": {"kills": 0, "limit_bytes": None, "peak_bytes": None}},
         "rate_limit"),
    ],
)
def test_without_memory_evidence_the_classification_is_unchanged(
    label, error, metadata, kind
):
    """(c), (d), (f) No memory evidence means today's answer, unchanged."""
    result = EpisodeResult(status="error", error=error, metadata=metadata)
    failure = classify_agent_runtime_failure(result)
    assert failure is not None, label
    assert failure.kind == kind, label
    assert failure.abort_reason == f"provider_{kind}", label


def test_a_successful_episode_with_a_rise_stays_successful():
    """(g) A tool command killed on purpose does not fail a healthy episode."""
    result = EpisodeResult(
        status="done", actions_log="", error=None, metadata={"memory_kill": _memory_kill(1)})
    assert classify_agent_runtime_failure(result) is None


def test_out_of_memory_is_not_requeued_by_the_launcher():
    """(h) The same job would hit the same limit, so it is never requeued."""
    from lh_harness.launcher import (
        _NON_RETRYABLE_CAUSE_SIGNATURES, _classify_failure_cause, _is_retryable_cause)

    assert "out_of_memory" in _NON_RETRYABLE_CAUSE_SIGNATURES
    assert _classify_failure_cause("out_of_memory") is None
    assert not _is_retryable_cause("out_of_memory")
    assert _classify_failure_cause("provider_rate_limit") == "provider_rate_limit"
    assert _is_retryable_cause("provider_rate_limit")  # a rate limit stays retryable
