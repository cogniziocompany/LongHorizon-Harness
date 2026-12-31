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
# The counter rises for EVERY process in the worker's group, also for a test
# command the agent started.  So ``out_of_memory`` needs BOTH: the counter
# rose AND the AGENT's own process ended by SIGKILL (exit code -9 or 137, or
# the shell's line "Killed" as the END of the agent's output).  A rise without
# that changes neither kind nor abort_reason; the message gains ONE sentence.

_LIMIT_BYTES = 2 * 1024 * 1024 * 1024  # 2048 MB
_PEAK_BYTES = 3 * 1024 * 1024 * 1024  # 3072 MB
_FAULT_TEXT = "unrecognized_model minimax-m3:minimax (generate_session_title) Killed"
_RATE_LIMIT = "429 too many requests"


def _memory_kill(kills=2, agent_killed=False):
    """The metadata the adapter records when the oom_kill counter rose."""
    return {"kills": kills, "limit_bytes": _LIMIT_BYTES, "peak_bytes": _PEAK_BYTES,
            "agent_killed": agent_killed}


def _classify(status, error, metadata):
    """Classify one episode and fail loudly when there is no failure."""
    result = EpisodeResult(status=status, error=error, metadata=metadata)
    failure = classify_agent_runtime_failure(result)
    assert failure is not None, f"no failure for {metadata!r}"
    return failure


def _alive(kills=2):
    """A rise whose agent ended BY ITSELF: the counter alone proves nothing."""
    return {"memory_kill": _memory_kill(kills), "exit_code": 0}


def _killed(exit_code=-9, stderr_tail=None):
    """The metadata of an agent killed by SIGKILL; ``stderr_tail`` is where
    the agent's own output lands, not the actions log.
    """
    metadata = {"memory_kill": _memory_kill(agent_killed=True), "exit_code": exit_code}
    if stderr_tail is not None:
        metadata["stderr_tail"] = stderr_tail
    return metadata


@pytest.mark.parametrize(
    "label,metadata", [
        ("exit -9", _killed()),
        ("exit 137", _killed(137)),
        ("killed line", _killed(1, stderr_tail="working\nKilled")),
    ],
)
def test_a_rise_with_a_killed_agent_is_out_of_memory(label, metadata):
    """(b), (c), (d) A rise AND the agent's own SIGKILL: the memory limit."""
    failure = _classify("error", _RATE_LIMIT, metadata)
    assert failure.kind == "out_of_memory", label
    assert failure.abort_reason == "out_of_memory", label
    assert "2048" in failure.message, label  # the limit in MB
    assert "3072" in failure.user_message, label  # the peak in MB
    assert "2 OOM kill(s)" in failure.message, label  # the kill count
    # The same rise WITHOUT the agent's own death is NOT a memory kill.
    sibling = _classify("error", _RATE_LIMIT, _alive())
    assert sibling.kind == "rate_limit", label
    assert sibling.abort_reason == "provider_rate_limit", label


@pytest.mark.parametrize(
    "label,status,error,metadata,kind,kills", [
        ("rise, agent alive", "error", _RATE_LIMIT, _alive(1), "rate_limit", 1),
        ("killed in the middle", "error", _RATE_LIMIT,
         {**_alive(), "stderr_tail": "Killed\nstill working\nthe end"}, "rate_limit", 2),
        ("not said who died", "error", _RATE_LIMIT,
         {"memory_kill": {"kills": 2}, "exit_code": -9}, "rate_limit", 2),
        # (e) The harness kills the agent at the time limit with the SAME
        # signal, so only the status tells the two apart: it stays a timeout.
        ("timeout", "timeout", "Episode timed out after 1800s.", _killed(-9),
         "timeout", 2),
        ("no rise", "error", _RATE_LIMIT, {"exit_code": -9}, "rate_limit", 0),
        ("killed word only", "error", _FAULT_TEXT, {}, "provider_error", 0),
        ("no evidence", "error", _RATE_LIMIT, {}, "rate_limit", 0),
        ("unreadable", "error", _RATE_LIMIT, {"memory_kill": None}, "rate_limit", 0),
        ("zero kills", "error", _RATE_LIMIT,
         {"memory_kill": {"kills": 0, "limit_bytes": None, "peak_bytes": None}},
         "rate_limit", 0),
    ],
)
def test_without_the_agents_own_death_the_answer_is_unchanged(
    label, status, error, metadata, kind, kills):
    """(a), (d), (e), (f) No SIGKILL of the agent: today's answer, unchanged."""
    failure = _classify(status, error, metadata)
    assert failure.kind == kind, label
    assert failure.abort_reason == f"provider_{kind}", label
    if kills:
        assert (f"{kills} process(es) of this run were killed for lack of memory"
                in failure.message), label


def test_a_successful_episode_with_a_rise_stays_successful():
    """(g) A tool command killed on purpose does not fail a healthy episode."""
    result = EpisodeResult(status="done", error=None, actions_log="",
                            metadata={"memory_kill": _memory_kill(1)})
    assert classify_agent_runtime_failure(result) is None


def test_out_of_memory_is_not_requeued_by_the_launcher():
    """(h) The same job would hit the same limit, so it is never requeued."""
    from lh_harness.launcher import (_NON_RETRYABLE_CAUSE_SIGNATURES,
                                     _classify_failure_cause, _is_retryable_cause)

    assert "out_of_memory" in _NON_RETRYABLE_CAUSE_SIGNATURES
    assert _classify_failure_cause("out_of_memory") is None
    assert not _is_retryable_cause("out_of_memory")
    assert _classify_failure_cause("provider_rate_limit") == "provider_rate_limit"
    assert _is_retryable_cause("provider_rate_limit")
