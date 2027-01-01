from __future__ import annotations

from typing import Any

from .local import INTERACTIVE_STAGES, InteractionError

_STAGE_OUTPUTS = {
    "manager.plan": "plan_text",
    "executor.build": "executor_output",
    "auditor.verify": "auditor_report",
    "final_response": "final_response",
}
_STAGE_ROLES = {
    "manager.plan": "manager",
    "executor.build": "executor",
    "auditor.verify": "auditor",
    "final_response": "final_response",
}
_ROLES = {"manager", "executor", "auditor"}


def interactive_requested(value: str | None) -> bool:
    return value == "1"


def _identifier(value: str, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 128
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
    ):
        raise InteractionError(f"{field} is invalid", 422)
    return value


def _role(value: str) -> str:
    if value not in _ROLES:
        raise InteractionError("role must be manager, executor, or auditor", 422)
    return value


def _attempt(
    service: Any,
    run_id: str,
    attempt_id: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    projection = service.projection(run_id)
    selected = attempt_id or str(projection.get("attempt_id") or "")
    _identifier(selected, "attempt_id")
    attempts = projection.get("attempts") or []
    if selected not in {str(item.get("attempt_id") or "") for item in attempts}:
        raise InteractionError("attempt not found", 404)
    return projection, service.read_attempt(run_id, selected)


def _event(item: dict[str, Any], run_id: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "event_id": str(item.get("event_id") or ""),
        "type": str(item.get("event") or "unknown"),
        "ts": float(item.get("ts") or item.get("created_at") or 0),
        "run_id": run_id,
        "round": item.get("round"),
        "role": item.get("role"),
        "status": item.get("status"),
        "payload": {key: value for key, value in item.items() if key not in {"event_id", "event", "ts", "created_at", "run_id", "round", "role", "status"}},
        "legacy": {"interactive_projection": True},
    }


def _rounds(
    projection: dict[str, Any],
    service: Any,
    run_id: str,
    attempt_id: str,
    status: dict[str, Any],
    *,
    include_artifacts: bool,
) -> list[dict[str, Any]]:
    stage_text: dict[str, str] = {}
    stage_times: dict[str, float] = {}
    stage_present = False
    for artifact in projection.get("artifacts") or []:
        if str(artifact.get("attempt_id") or "") != attempt_id:
            continue
        stage = str(artifact.get("stage") or "")
        if stage not in _STAGE_OUTPUTS:
            continue
        stage_present = True
        stage_times[stage] = float(artifact.get("created_at") or 0)
        if include_artifacts:
            stage_text[stage] = str(service.artifact_content(run_id, str(artifact["artifact_id"]))["content"])

    rounds: list[dict[str, Any]] = []
    if stage_present:
        rounds.append({
            "round_index": int(status.get("round") or 1),
            "next_step": str(status.get("current_stage") or status.get("selected_stage") or ""),
            "task_state": str(status.get("status") or ""),
            "task_contract": "\n".join(status.get("approved_criteria") or []),
            "in_progress": status.get("status") == "running",
            "_source_ts": stage_times,
            **{field: stage_text.get(stage, "") for stage, field in _STAGE_OUTPUTS.items()},
        })

    next_round = max([item["round_index"] for item in rounds] or [0]) + 1
    for turn in projection.get("turns") or []:
        if str(turn.get("attempt_id") or "") != attempt_id or not turn.get("reply_to_turn_id"):
            continue
        role = str(turn.get("role") or "")
        if role not in {"manager", "executor", "auditor", "final_response"}:
            continue
        stage = next(stage for stage, stage_role in _STAGE_ROLES.items() if stage_role == role)
        rounds.append({
            "round_index": next_round,
            "next_step": "conversation_reply",
            "task_state": "role_adapter",
            "task_contract": str(turn.get("conversation_id") or ""),
            "in_progress": False,
            "_source_ts": {stage: float(turn.get("created_at") or 0)},
            _STAGE_OUTPUTS[stage]: str(turn.get("text") or ""),
        })
        next_round += 1
    return rounds


def _round_events(rounds: list[dict[str, Any]], run_id: str) -> list[dict[str, Any]]:
    result = []
    for round_view in rounds:
        for stage, field in _STAGE_OUTPUTS.items():
            if not round_view.get(field) and stage not in (round_view.get("_source_ts") or {}):
                continue
            role = _STAGE_ROLES[stage]
            timestamp = float((round_view.get("_source_ts") or {}).get(stage) or 0)
            if timestamp <= 0:
                continue
            result.append(_event({
                "event_id": f"round-{round_view['round_index']}-{role}-completed",
                "event": "round.final_response.completed" if role == "final_response" else f"round.{role}.completed",
                "ts": timestamp,
                "round": round_view["round_index"],
                "role": role,
                "status": "completed",
            }, run_id))
    return result


def _approvals(projection: dict[str, Any], attempt_id: str) -> list[dict[str, Any]]:
    result = []
    for decision in projection.get("decisions") or []:
        if str(decision.get("attempt_id") or "") != attempt_id:
            continue
        choice = str(decision.get("decision") or "")
        result.append({
            "approval_id": str(decision.get("decision_id") or ""),
            "title": "Estimate decision",
            "message": str(decision.get("request") or "Recorded estimate decision"),
            "options": [
                {"value": "allowed", "label": "Allow"},
                {"value": "denied", "label": "Deny"},
                {"value": "held", "label": "Hold"},
            ],
            "answers": [choice] if choice else [],
            "allow_input": True,
            "input_label": "Reason",
            "context": {"read_only": True},
            "round_index": 1,
            "status": "resolved",
            "action": choice,
            "reason": str(decision.get("reason") or ""),
            "user_input": str(decision.get("reason") or ""),
            "created_at": float(decision.get("created_at") or 0),
            "resolved_at": float(decision.get("created_at") or 0),
        })
    return result


def _operator_messages(projection: dict[str, Any], attempt_id: str, role: str) -> list[dict[str, Any]]:
    receipt_states = {
        str(item.get("command_id") or ""): str(item.get("status") or "")
        for item in projection.get("receipts") or []
    }
    result = []
    for turn in projection.get("turns") or []:
        if str(turn.get("attempt_id") or "") != attempt_id or turn.get("reply_to_turn_id"):
            continue
        if str(turn.get("role") or "") != role:
            continue
        receipt = receipt_states.get(str(turn.get("command_id") or ""), "accepted")
        result.append({
            "id": str(turn.get("turn_id") or ""),
            "text": str(turn.get("text") or ""),
            "created_at": float(turn.get("created_at") or 0),
            "status": "failed" if receipt == "failed" else "applied" if receipt == "applied" else "queued",
        })
    return result


def interactive_snapshot(
    service: Any,
    run_id: str,
    *,
    attempt_id: str | None = None,
    role: str = "executor",
    include_artifacts: bool = True,
) -> dict[str, Any]:
    _identifier(run_id, "run_id")
    role = _role(role)
    projection, status = _attempt(service, run_id, attempt_id)
    selected_attempt = str(status["attempt_id"])
    rounds = _rounds(projection, service, run_id, selected_attempt, status, include_artifacts=include_artifacts)
    source_events = [_event(item, run_id) for item in projection.get("events") or [] if str(item.get("attempt_id") or "") == selected_attempt]
    events = sorted([*source_events, *_round_events(rounds, run_id)], key=lambda item: item["ts"])
    current_stage = str(status.get("current_stage") or status.get("selected_stage") or "")
    return {
        "schema_version": 1,
        "run": {
            "id": run_id,
            "status": str(status.get("status") or "unknown"),
            "started_at": status.get("created_at"),
            "finished_at": status.get("updated_at") if status.get("status") in {"completed", "failed", "cancelled", "superseded"} else None,
            "log_dir": str(status.get("workspace") or ""),
            "failure_reason": status.get("failure_reason"),
            "final_response": next((item.get("final_response") for item in reversed(rounds) if item.get("final_response")), ""),
            "workspace": str(status.get("workspace") or ""),
        },
        "mission": {
            "task": str(status.get("task") or ""),
            "contract_path": "task_contract.txt",
            "plan_path": "manager_plan.txt",
            "verified_state_path": "task_state.txt",
            "report_path": "auditor_report.txt",
        },
        "rounds": rounds,
        "active_round": int(status.get("round") or 1) if status.get("status") == "running" else None,
        "active_role": _STAGE_ROLES.get(current_stage) if status.get("status") == "running" else None,
        "events": events,
        "approvals": _approvals(projection, selected_attempt),
        "operator_messages": _operator_messages(projection, selected_attempt, role),
        "controls": {"can_inject": False, "can_abort": False, "can_resume": False},
        "diagnostics": {
            "last_event_id": events[-1]["event_id"] if events else None,
            "event_count": len(events),
            "warnings": [],
            "cursor_gap": False,
            "resync_required": False,
        },
        "legacy": {
            "interactive_projection": {
                "read_only": True,
                "attempt_id": selected_attempt,
                "role": role,
                "revision": status.get("revision"),
                "source_commit": status.get("source_commit"),
                "spec_revision": status.get("spec_revision"),
                "rubric_revision": status.get("rubric_revision"),
                "customer": projection.get("customer"),
            },
        },
    }


def interactive_event_page(
    service: Any,
    run_id: str,
    *,
    after: str | None,
    limit: int,
    attempt_id: str | None = None,
    role: str = "executor",
) -> dict[str, Any]:
    snapshot = interactive_snapshot(service, run_id, attempt_id=attempt_id, role=role, include_artifacts=False)
    events = snapshot["events"]
    resync_required = False
    if after:
        identities = [item["event_id"] for item in events]
        try:
            events = events[identities.index(after) + 1:]
        except ValueError:
            resync_required = snapshot["diagnostics"]["last_event_id"] != after
            events = []
    return {
        "run_id": run_id,
        "events": events[-limit:],
        "last_event_id": events[-1]["event_id"] if events else after,
        "cursor_gap": resync_required,
        "resync_required": resync_required,
        "diagnostics": {"warnings": []},
    }


def interactive_run_summaries(service: Any) -> list[dict[str, Any]]:
    result = []
    latest_attempts: dict[str, str] = {}
    for item in service.list_runs()["runs"]:
        run_id = str(item.get("run_id") or "")
        attempt_id = str(item.get("attempt_id") or "")
        if run_id and attempt_id:
            latest_attempts[run_id] = max(
                latest_attempts.get(run_id, attempt_id),
                attempt_id,
                key=lambda value: int(value.rsplit("-", 1)[-1]),
            )
    for run_id, attempt_id in latest_attempts.items():
        status = service.read_attempt(run_id, attempt_id)
        result.append({
            "id": run_id,
            "task": str(status.get("task") or ""),
            "status": str(status.get("status") or "unknown"),
            "updated_at": float(status.get("updated_at") or status.get("created_at") or 0),
            "log_dir": str(status.get("workspace") or ""),
            "workspace": str(status.get("workspace") or ""),
        })
    return result
