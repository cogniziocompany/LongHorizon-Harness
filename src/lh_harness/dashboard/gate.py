"""Single human-in-the-loop hook, evaluated at the END of every round.

The manager calls one hook per round with the round's ``outcome`` and
``reached_max``. The hook classifies whether a human gate is needed and, if so,
raises a blocking approval dialog. Trigger conditions (see ``_TRIGGERS``):

1. ``completed`` / ``max_rounds``: the run finished or hit the round budget.
2. ``needs_human``: the round's output explicitly requires human intervention
   (manager reported blocked).
3. ``repeated_failure``, a special condition: too many failing rounds in a row.

Adding a new trigger = add one ``_Trigger`` to ``_TRIGGERS`` and one clause in
``_classify``; nothing else changes.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .rules import ApprovalRules
from .state import ApprovalOption, DashboardState

HumanHook = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]

# Dialog text is authored in English and persisted that way in approvals.jsonl.
# The dashboard localizes each dialog from its `trigger` key, so these strings
# are the fallback for clients that do not (older records, API consumers).
_CONTINUE = ApprovalOption("continue", "Continue run", "primary")
_STOP_FINISH = ApprovalOption("stop", "End run", "danger")
_STOP_ABORT = ApprovalOption("stop", "Stop run", "danger")


@dataclass(frozen=True)
class _Trigger:
    """A dialog template for one gate condition (data-driven, easy to extend)."""

    title: str
    message: str
    options: list[ApprovalOption]
    input_label: str = "Optional: add instructions for the next manager round"
    # Gates raised because the run ran out of budget (or is looping) let the
    # operator say how many more rounds to grant before continuing.
    allow_extra_rounds: bool = False


_TRIGGERS: dict[str, _Trigger] = {
    "completed": _Trigger(
        "Task complete. Continue the run?",
        "The manager confirmed task completion. Continue to add rounds and inject instructions, or end this run.",
        [_CONTINUE, _STOP_FINISH],
        allow_extra_rounds=True,
    ),
    "max_rounds": _Trigger(
        "Round limit reached. Continue the run?",
        "The configured round budget is exhausted before completion. Continue to add rounds, or end this run.",
        [_CONTINUE, _STOP_FINISH],
        allow_extra_rounds=True,
    ),
    "needs_input": _Trigger(
        "Manager needs your decision",
        "The manager needs your decision or input before it can continue. Answer below and continue, or stop this run.",
        [_CONTINUE, _STOP_ABORT],
        input_label="Your answer, injected into the next manager round",
    ),
    "needs_human": _Trigger(
        "Task blocked; operator input required",
        "The manager reported that it cannot proceed automatically. Add instructions and continue, or stop this run.",
        [_CONTINUE, _STOP_ABORT],
    ),
    "repeated_failure": _Trigger(
        "Repeated failures require operator input",
        "The manager produced invalid routes or rejected completions over several rounds and may be looping. Add instructions and continue, or stop this run.",
        [_CONTINUE, _STOP_ABORT],
        allow_extra_rounds=True,
    ),
}


def _classify(
    outcome: str,
    reached_max: bool,
    round_index: int,
    rounds: list[dict[str, Any]],
    rules: ApprovalRules,
) -> tuple[str, str] | None:
    """Return ``(trigger_kind, extra_message)`` when a gate is needed, else None."""
    if outcome == "completed":
        return "completed", ""
    if outcome == "ask":
        return "needs_input", ""  # extra_message filled from the manager question
    # The hard round limit takes precedence over a generic blocked/failure
    # outcome on the same final round, so the operator is explicitly told that
    # the configured budget was exhausted and can decide whether to extend it.
    if reached_max:
        return "max_rounds", ""
    if outcome == "blocked":
        return "needs_human", ""
    reason = rules.evaluate(round_index, rounds)  # repeated-failure streak, etc.
    if reason:
        return "repeated_failure", reason
    return None


# The one run-log event a self-closing run writes (easybutt0n-440).  It says
# which trigger ended the run, how the run ended, and why -- so a person
# reading the log learns that the run did not ask, and what it did instead.
FINISHED_WITHOUT_ASKING_EVENT = "finished_without_asking"


def _policy_is_end(policy: Any) -> bool:
    """True when the policy says the run finishes WITHOUT asking a person.

    A missing policy and the default "ask" policy both answer False -- the
    run asks, exactly as before.  A policy that could NOT be read answers
    False too, but it is handled BEFORE this check (see
    ``_policy_read_error``): the run ends FAILED with the reason instead of
    opening an approval it can never get an answer to.
    """
    if policy is None:
        return False
    is_end = getattr(policy, "is_end", None)
    if isinstance(is_end, bool):
        return is_end
    mode = getattr(policy, "mode", None)
    return isinstance(mode, str) and mode.strip() == "end"


def _policy_read_error(policy: Any) -> str:
    """The reason the policy could not be read, or "" when it could.

    A policy that carries a reason is one the queue entry HAS but the worker
    could not read: the store was down, the record was broken, or the entry
    was gone although a queue id was given.  Such a run must end FAILED with
    that reason -- it must never fall back to "ask", which is what silently
    hangs a run that was told to close itself.
    """
    if policy is None:
        return ""
    reason = getattr(policy, "read_error", None)
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    return ""


def _policy_result_files(policy: Any) -> tuple[str, ...]:
    """The result files a self-closing run promised to produce."""
    files = getattr(policy, "result_files", ()) or ()
    if isinstance(files, (list, tuple)):
        return tuple(str(item) for item in files if str(item).strip())
    return ()


def _policy_workspace(policy: Any, context: dict[str, Any]) -> str:
    """The workspace the result files are resolved against."""
    workspace = getattr(policy, "workspace", None)
    if isinstance(workspace, str) and workspace.strip():
        return workspace
    candidate = context.get("workspace")
    if isinstance(candidate, str) and candidate.strip():
        return candidate
    return ""


def _end_unreadable_policy(
    state: DashboardState,
    *,
    reason: str,
    trigger: str,
    outcome: str,
    context: dict[str, Any],
) -> dict[str, Any]:
    """End a run whose finish policy could NOT be read (easybutt0n-440).

    The queue entry HAS a finish policy, but reading it failed: the store
    was down, the record was broken, or the entry was gone although a queue
    id was given.  The run ends FAILED with the reason -- it does NOT open
    an approval, and it does NOT fall back to "ask".

    Why that matters: "ask" opens an approval and waits for a person.  On a
    deployment with nobody watching, the run hangs until its time limit
    turns finished work into a failure -- and the reason it hung is
    invisible.  Ending FAILED with the real reason is the honest answer: the
    run could not prove it was told to end, so it says so instead of waiting
    for a person who may never come.

    Exactly ONE run-log event is written: ``finished_without_asking`` with
    the trigger, the outcome "failed" and the reason.
    """
    payload = {
        "trigger": trigger,
        "outcome": "failed",
        "reason": reason,
        "on_finish": "unreadable",
        "result_files": [],
    }
    _emit_finished_without_asking(state, payload)

    decision: dict[str, Any] = {
        # "stop" ends the run here: no extra round, no question, no approval.
        "action": "stop",
        "instructions": "",
        "extra_rounds": 0,
        "reason": reason,
        # The two facts the manager needs to write the run's report: the run
        # FAILED with this reason.
        "finished_without_asking": True,
        "end_outcome": "failed",
        "end_reason": reason,
        "failure_reason": reason,
    }
    return decision


def _end_without_asking(
    state: DashboardState,
    *,
    policy: Any,
    trigger: str,
    outcome: str,
    context: dict[str, Any],
    extra_message: str = "",
    note: str = "",
) -> dict[str, Any]:
    """End a run that was told to finish without asking (easybutt0n-440).

    NO approval is created -- not for a completed run, not for a blocked one,
    not for a question nobody is there to answer.  The run ends:

    * ``completed`` -- the result files are checked.  All of them check out,
      so the run ends DONE.  One of them does not, so the run ends FAILED
      with ``result_missing`` or ``result_invalid`` and the file that failed.
    * every other trigger (``max_rounds``, ``needs_input``, ``needs_human``,
      ``repeated_failure``) -- the run ends FAILED with the TRIGGER as the
      reason.  No extra round is granted and no answer is invented.

    Exactly ONE run-log event is written: ``finished_without_asking`` with
    the trigger, the outcome and the reason.

    ``note`` is the operator note the hook drained at its top.  The hook
    drains the notes before it knows which way the run will end, so on this
    path the note used to be taken off the bus and delivered to NOBODY: the
    decision carried a literal empty ``instructions`` and the event carried
    nothing about it (review round 3, comment 8045791959, finding 9).  The
    note now reaches the decision's instructions and the event.
    """
    from ..on_finish import check_result_files

    result_files = _policy_result_files(policy)
    reason = ""
    outcome_label = "done"

    if trigger == "completed":
        workspace = _policy_workspace(policy, context)
        check = check_result_files(workspace, result_files)
        if not check.ok:
            reason = check.as_reason_text()
            outcome_label = "failed"
        else:
            reason = ""
            outcome_label = "done"
    else:
        # The trigger IS the reason.  The run did not finish; it stopped, and
        # nobody was there to unstop it.
        reason = trigger
        outcome_label = "failed"

    payload = {
        "trigger": trigger,
        "outcome": outcome_label,
        "reason": reason,
        "on_finish": "end",
        "result_files": list(result_files),
        # The operator note the hook drained: it is not delivered to a
        # person here, so the run log is where it is kept.
        "note": note,
    }
    _emit_finished_without_asking(state, payload)

    decision: dict[str, Any] = {
        # "stop" ends the run here: no extra round, no question, no approval.
        "action": "stop",
        # The drained operator note reaches the decision instead of being
        # dropped on the floor (review round 3, finding 9).  It is empty
        # when no note was pending, exactly as before.
        "instructions": note,
        "extra_rounds": 0,
        "reason": reason,
        # The two facts the manager needs to write the run's report: the run
        # FAILED with this reason, or it finished successfully.
        "finished_without_asking": True,
        "end_outcome": outcome_label,
        "end_reason": reason,
    }
    if outcome_label == "failed":
        decision["failure_reason"] = reason
    return decision


def _emit_finished_without_asking(
    state: DashboardState,
    payload: dict[str, Any],
) -> None:
    """Write the ONE ``finished_without_asking`` event into the run log.

    Best-effort: a run log that cannot be written must not keep the run from
    ending.  The event goes to the same ``events.jsonl`` the dashboard writes
    its approval and instruction events to, so the run log holds the whole
    story of the run.
    """
    try:
        events_path = state.role_dir / "events.jsonl"
        from ..manager import _append_event

        _append_event(events_path, FINISHED_WITHOUT_ASKING_EVENT, dict(payload))
    except Exception:
        # The run log is telemetry; the run's own outcome never depends on it.
        pass


def make_human_hook(
    state: DashboardState,
    *,
    rules: ApprovalRules | None = None,
    poll_interval: float = 0.5,
    default_extra_rounds: int = 0,
    finish_policy: Any = None,
) -> HumanHook:
    """Build the unified end-of-round human-in-the-loop hook for the dashboard.

    ``finish_policy`` is the run's ``on_finish`` policy (easybutt0n-440).  It
    is optional: without one -- and with the default policy -- the hook
    behaves exactly as before and opens the approval for a person.  With the
    "end" policy the hook NEVER opens an approval: the run closes itself,
    and says in one run-log event why it did not ask.
    """
    rules = rules or ApprovalRules()

    async def _wait_resolved(approval_id: str):
        while True:
            current = state.get_approval(approval_id)
            if current is not None and current.status == "resolved":
                return current
            await asyncio.sleep(poll_interval)

    async def _hook(context: dict[str, Any]) -> dict[str, Any]:
        # Free-form operator notes queued from the UI are always carried forward.
        injections = [text for text in state.drain_injections() if text.strip()]

        outcome = str(context.get("outcome") or "progress")
        reached_max = bool(context.get("reached_max"))
        round_index = int(context.get("round_index", 0))
        rounds = context.get("rounds") or []

        classified = _classify(outcome, reached_max, round_index, rounds, rules)
        if classified is None:
            # No blocking gate this round; just pass queued injections forward.
            return {"action": "continue", "instructions": "\n".join(injections)}

        kind, extra_message = classified

        # easybutt0n-440: a run whose finish policy could NOT be read ends
        # FAILED with the reason.  It never opens an approval: the policy
        # says the run may close itself, and asking a person instead would
        # hang a deployment with nobody watching.
        read_error = _policy_read_error(finish_policy)
        if read_error:
            return _end_unreadable_policy(
                state,
                reason=read_error,
                trigger=kind,
                outcome=outcome,
                context=context,
            )

        # easybutt0n-440: a run told to finish without asking never opens the
        # approval.  It ends here, on its own, and records ONE event that says
        # which trigger ended it, how it ended, and why.
        if _policy_is_end(finish_policy):
            return _end_without_asking(
                state,
                policy=finish_policy,
                trigger=kind,
                outcome=outcome,
                context=context,
                extra_message=extra_message,
                # The operator notes this hook drained at its top are handed
                # to the decision and to the event: on this path there is no
                # approval for a person to read them in, so dropping them
                # would lose what the operator typed (review round 3,
                # comment 8045791959, finding 9).
                note="\n".join(injections),
            )

        spec = _TRIGGERS[kind]
        # For an "ask" gate, show the manager's actual question prominently
        # and offer its quick-answer choices (e.g. 是/否) as one-click buttons.
        question = str(context.get("question") or "").strip()
        answers = context.get("answers") if kind == "needs_input" else None
        answers = [str(a) for a in answers] if isinstance(answers, list) else []
        if kind == "needs_input" and question:
            message = spec.message + "\n\nManager question:\n" + question
        else:
            message = extra_message or spec.message
        approval = state.create_approval(
            title=spec.title,
            message=message,
            options=list(spec.options),
            answers=answers,
            input_label=spec.input_label,
            allow_extra_rounds=spec.allow_extra_rounds,
            context={
                "phase": "end_of_round",
                "trigger": kind,
                "outcome": outcome,
                "round_index": round_index,
                "question": question,
                # Kept separate from `message`: clients localize the dialog from
                # `trigger`, which would otherwise discard this rule detail.
                "detail": extra_message,
                "task": context.get("task", ""),
                "task_state": context.get("task_state", ""),
                # The reply is written before this gate so the operator decides
                # against the actual answer; report.json does not exist yet.
                "final_response": context.get("final_response", ""),
                "round_count": len(rounds),
            },
        )
        resolved = await _wait_resolved(approval.approval_id)
        parts = list(injections)
        if resolved.user_input.strip():
            parts.append(resolved.user_input.strip())
        return {
            "action": resolved.action,  # "continue" | "stop"
            "instructions": "\n".join(parts),
            # The operator's own choice wins; 0 falls back to the caller's
            # default, which in turn falls back to the manager's configured
            # budget.  Without this the dialog's round input was ignored.
            "extra_rounds": resolved.extra_rounds or default_extra_rounds,
            "reason": resolved.reason,
        }

    return _hook
