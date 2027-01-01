from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from lh_harness.interaction.local import InteractionError
from lh_harness.interaction.read_projection import interactive_event_page, interactive_snapshot
from lh_harness.webapi.server import create_app


class ReadOnlyInteractiveService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def recover(self) -> None:
        return None

    def list_runs(self) -> dict:
        self.calls.append(("list_runs", ""))
        return {"runs": [
            {"run_id": "interactive-office-ai-dev03", "attempt_id": "attempt-011"},
            {"run_id": "interactive-office-ai-dev03", "attempt_id": "attempt-010"},
        ]}

    def projection(self, run_id: str) -> dict:
        self.calls.append(("projection", run_id))
        return {
            "run_id": run_id,
            "attempt_id": "attempt-011",
            "attempts": [
                {"attempt_id": "attempt-011", "status": "completed", "revision": 42},
                {"attempt_id": "attempt-010", "status": "superseded", "revision": 41},
            ],
            "events": [
                {"event_id": "evt-old", "event": "stage_exit", "attempt_id": "attempt-010", "ts": 1},
                {"event_id": "evt-new", "event": "role_turn_done", "attempt_id": "attempt-011", "ts": 2, "role": "executor", "turn_id": "turn-reply"},
            ],
            "artifacts": [
                {"artifact_id": "artifact-final", "attempt_id": "attempt-011", "stage": "final_response", "role": "final_response", "sha256": "final", "created_at": 2},
                {"artifact_id": "artifact-plan", "attempt_id": "attempt-011", "stage": "manager.plan", "role": "manager", "sha256": "plan", "created_at": 1},
            ],
            "turns": [
                {"turn_id": "turn-question", "attempt_id": "attempt-011", "role": "executor", "speaker": "customer", "text": "Review the result", "created_at": 1.5, "command_id": "cmd-question"},
                {"turn_id": "turn-reply", "reply_to_turn_id": "turn-question", "attempt_id": "attempt-011", "role": "executor", "speaker": "executor", "text": "Verified response", "created_at": 2},
            ],
            "decisions": [
                {"decision_id": "decision-1", "attempt_id": "attempt-011", "decision": "allowed", "reason": "reviewed", "created_at": 1},
            ],
            "receipts": [{"command_id": "cmd-question", "status": "applied"}],
            "customer": {"done": True, "stars": 5},
        }

    def read_attempt(self, run_id: str, attempt_id: str) -> dict:
        self.calls.append(("read_attempt", attempt_id))
        return {
            "run_id": run_id,
            "attempt_id": attempt_id,
            "task": "Build a text task report with tests",
            "status": "completed" if attempt_id == "attempt-011" else "superseded",
            "revision": 42 if attempt_id == "attempt-011" else 41,
            "round": 1,
            "current_stage": "final_response",
            "selected_stage": "final_response",
            "workspace": f"/workspace/{attempt_id}",
            "created_at": 1,
            "updated_at": 2,
            "approved_criteria": ["text report", "unit tests"],
            "source_commit": "abc123",
            "spec_revision": "spec1",
            "rubric_revision": "rubric1",
        }

    def artifact_content(self, run_id: str, artifact_id: str) -> dict:
        self.calls.append(("artifact_content", artifact_id))
        text = "final answer" if artifact_id == "artifact-final" else "manager plan"
        return {"content": text}


def test_snapshot_binds_attempt_role_and_read_only_controls() -> None:
    service = ReadOnlyInteractiveService()
    snapshot = interactive_snapshot(service, "interactive-office-ai-dev03", attempt_id="attempt-011", role="executor")
    assert snapshot["run"]["status"] == "completed"
    assert snapshot["mission"]["task"] == "Build a text task report with tests"
    assert snapshot["controls"] == {"can_inject": False, "can_abort": False, "can_resume": False}
    assert snapshot["legacy"]["interactive_projection"]["attempt_id"] == "attempt-011"
    assert snapshot["legacy"]["interactive_projection"]["revision"] == 42
    assert snapshot["operator_messages"][0]["text"] == "Review the result"
    assert snapshot["rounds"][-1]["executor_output"] == "Verified response"
    assert snapshot["approvals"][0]["status"] == "resolved"
    assert "evt-new" in [event["event_id"] for event in snapshot["events"]]
    assert "round-2-executor-completed" in [event["event_id"] for event in snapshot["events"]]
    assert next(event for event in snapshot["events"] if event["event_id"] == "round-2-executor-completed")["ts"] == 2
    assert all(call[0] in {"projection", "read_attempt", "artifact_content"} for call in service.calls)


def test_snapshot_rejects_unknown_attempt_and_role() -> None:
    service = ReadOnlyInteractiveService()
    with pytest.raises(InteractionError):
        interactive_snapshot(service, "interactive-office-ai-dev03", attempt_id="attempt-999")
    with pytest.raises(InteractionError):
        interactive_snapshot(service, "interactive-office-ai-dev03", role="owner")


def test_event_page_is_attempt_scoped_and_reports_unknown_cursor() -> None:
    service = ReadOnlyInteractiveService()
    page = interactive_event_page(service, "interactive-office-ai-dev03", after="evt-old", limit=100, attempt_id="attempt-011")
    assert page["events"] == []
    assert page["resync_required"] is True
    page = interactive_event_page(service, "interactive-office-ai-dev03", after="evt-new", limit=100, attempt_id="attempt-011")
    assert "round-2-executor-completed" in [event["event_id"] for event in page["events"]]
    assert page["resync_required"] is False
    assert not any(call[0] == "artifact_content" for call in service.calls)


def test_native_protocol_exposes_interactive_projection_without_native_supervisor() -> None:
    client = TestClient(create_app(auth_token="service-token", interactive_service=ReadOnlyInteractiveService()))
    path = "/api/runs/interactive-office-ai-dev03/snapshot?interactive=1&attempt=attempt-011&role=executor"
    assert client.get(path).status_code == 401
    response = client.get(path, headers={"Authorization": "Bearer service-token"})
    assert response.status_code == 200
    snapshot = response.json()
    assert snapshot["run"]["id"] == "interactive-office-ai-dev03"
    assert snapshot["legacy"]["interactive_projection"]["revision"] == 42
    assert snapshot["controls"]["can_inject"] is False
    assert client.get("/api/runs/interactive-office-ai-dev03/snapshot", headers={"Authorization": "Bearer service-token"}).status_code == 404


def test_interactive_run_list_returns_only_current_attempt_summaries() -> None:
    client = TestClient(create_app(auth_token="service-token", interactive_service=ReadOnlyInteractiveService()))
    response = client.get("/api/runs?interactive=1", headers={"Authorization": "Bearer service-token"})
    assert response.status_code == 200
    runs = response.json()["runs"]
    assert len(runs) == 1
    assert runs[0]["id"] == "interactive-office-ai-dev03"
    assert runs[0]["status"] == "completed"


def test_attempt_query_selects_historical_attempt_and_no_store_snapshot() -> None:
    client = TestClient(create_app(auth_token="service-token", interactive_service=ReadOnlyInteractiveService()))
    response = client.get(
        "/api/runs/interactive-office-ai-dev03/snapshot?interactive=1&attempt=attempt-010&role=executor",
        headers={"Authorization": "Bearer service-token"},
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    snapshot = response.json()
    assert snapshot["legacy"]["interactive_projection"]["attempt_id"] == "attempt-010"
    assert snapshot["legacy"]["interactive_projection"]["revision"] == 41
    assert [event["event_id"] for event in snapshot["events"]] == ["evt-old"]
    assert snapshot["operator_messages"] == []
    assert snapshot["rounds"] == []


def test_unknown_attempt_is_404_and_invalid_role_is_422() -> None:
    client = TestClient(create_app(auth_token="service-token", interactive_service=ReadOnlyInteractiveService()))
    headers = {"Authorization": "Bearer service-token"}
    unknown = client.get("/api/runs/interactive-office-ai-dev03/snapshot?interactive=1&attempt=attempt-999", headers=headers)
    assert unknown.status_code == 404
    invalid = client.get("/api/runs/interactive-office-ai-dev03/snapshot?interactive=1&role=owner", headers=headers)
    assert invalid.status_code == 422


def test_interactive_marked_write_is_rejected_without_mutation() -> None:
    service = ReadOnlyInteractiveService()
    client = TestClient(create_app(auth_token="service-token", interactive_service=service))
    response = client.post(
        "/api/runs/interactive-office-ai-dev03/instructions?interactive=1",
        headers={"Authorization": "Bearer service-token", "Content-Type": "application/json"},
        json={"instructions": "must not execute"},
    )
    assert response.status_code == 405
    assert response.json()["detail"] == "interactive projection is read-only"
    assert service.calls == []


def test_interactive_summary_keeps_reducer_required_arrays() -> None:
    client = TestClient(create_app(auth_token="service-token", interactive_service=ReadOnlyInteractiveService()))
    response = client.get(
        "/api/runs/interactive-office-ai-dev03/snapshot?fields=summary&interactive=1&attempt=attempt-011",
        headers={"Authorization": "Bearer service-token"},
    )
    assert response.status_code == 200
    snapshot = response.json()
    assert snapshot["rounds"] == []
    assert snapshot["events"] == []
    assert snapshot["legacy"] == {}
    assert snapshot["diagnostics"]["warnings"] == []


def test_full_and_lightweight_projection_event_identity_is_identical() -> None:
    service = ReadOnlyInteractiveService()
    full = interactive_snapshot(service, "interactive-office-ai-dev03", attempt_id="attempt-011")
    light = interactive_snapshot(service, "interactive-office-ai-dev03", attempt_id="attempt-011", include_artifacts=False)
    identity = lambda snapshot: {
        (event["event_id"], event["round"], event["ts"], event["role"])
        for event in snapshot["events"]
    }
    assert identity(full) == identity(light)
    assert ("round-2-executor-completed", 2, 2, "executor") in identity(full)
