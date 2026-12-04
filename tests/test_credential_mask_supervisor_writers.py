"""easybutt0n-415: the ``supervisor/service.py`` run-record writers mask before disk.

``RunSupervisor._persist_failure_report`` writes ``crash_report.json`` and,
when no worker report exists, a supervisor-generated ``report.json`` with
``"error": reason``.  The park writers -- ``_record_park_event`` (the run's
``role_orchestration/events.jsonl``), ``_record_park_service_event`` (the
queue's ``service_events.jsonl``) and ``_record_park_report`` (``park.json``)
-- persist a free-form park payload (workspace path, stash message, a git
error that can embed a clone URL).  Every one of those fields is free text
that originates outside the supervisor, so each record is routed through the
one write-time masking function before it is serialised.

Every value here is SYNTHETIC and built at runtime by concatenation so no
full token-shaped literal appears in this file (the PR gate's gitleaks job is
blocking).  Variables are set and cleared only through ``monkeypatch`` and are
never printed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lh_harness.credential_mask import GH_TOKEN_MARKER
from lh_harness.supervisor.service import RunSupervisor

# Synthetic stand-ins, assembled at runtime; asserted on exactly.
SYN_GH = "ghp_" + "SYNTHETICsupervisor" + "0" * 25
SYN_URL = f"https://x-access-token:{SYN_GH}@github.com/x/y"
# The value echoed inside a JSON blob nested in the free text.
SYN_JSON = json.dumps({"token": SYN_GH, "clone": SYN_URL})

# Spellings a serialiser could produce for the synthetic value.
SYN_SPELLINGS = (SYN_GH, SYN_GH.encode("unicode_escape").decode("ascii"), json.dumps(SYN_GH)[1:-1])


@pytest.fixture
def clean_secret_env(monkeypatch):
    """Remove every listed secret variable so the writers see only the
    variables each test sets (same isolation as the masking unit tests)."""
    from lh_harness.experience.redact import SECRET_ENV_VAR_NAMES
    from lh_harness import caller_auth

    for name in SECRET_ENV_VAR_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(caller_auth, "_CAPTURED_SECRETS", {})
    return monkeypatch


def _walk_text(root: Path) -> str:
    """Concatenate every regular file under ``root`` (the run-dir walk)."""
    chunks = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


def _assert_no_synthetic_anywhere(on_disk: str) -> None:
    for spelling in SYN_SPELLINGS:
        assert spelling not in on_disk, "synthetic value reached disk"


def _new_run(tmp_path: Path, *, task: str) -> tuple[RunSupervisor, str, Path]:
    """Create a real run through the supervisor so ``owner.task`` is populated
    the same way the production call sites see it."""
    supervisor = RunSupervisor(tmp_path / "runs", workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)
    run_id = created["id"]
    logs = tmp_path / "runs" / run_id / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    return supervisor, run_id, logs


def test_failure_report_masks_reason_and_task(tmp_path: Path, clean_secret_env) -> None:
    # ``reason`` arrives from a worker ``failure_reason`` / exit explanation;
    # ``task`` is the caller's prompt as stored in the run's owner record.  Both
    # are echoed plain, inside a URL and inside JSON, and must not survive into
    # either diagnostic.  (The owner record itself is written by ``create_run``
    # -- a separate site outside this file's scope -- so the task is planted
    # here through the control bus the same way ``_persist_failure_report``
    # reads it back.)
    clean_secret_env.setenv("GH_TOKEN", SYN_GH)
    reason = (
        f"worker exited with {SYN_GH}; cloned {SYN_URL}; payload={SYN_JSON}"
    )
    supervisor, run_id, logs = _new_run(tmp_path, task="deploy the thing")
    supervisor._bus(run_id).update_owner(lambda value: {**value, "task": f"deploy using {SYN_URL}"})

    supervisor._persist_failure_report(
        run_id,
        status={"status": "failed", "failure_reason": reason},
        returncode=7,
        reason=reason,
        report={},
    )

    on_disk = _walk_text(logs)
    _assert_no_synthetic_anywhere(on_disk)
    assert GH_TOKEN_MARKER in on_disk

    crash = json.loads((logs / "crash_report.json").read_text(encoding="utf-8"))
    assert crash["status"] == "failed"
    assert crash["exit_code"] == 7
    assert GH_TOKEN_MARKER in crash["reason"]
    assert f"https://x-access-token:{GH_TOKEN_MARKER}@github.com/x/y" in crash["reason"]

    report = json.loads((logs / "report.json").read_text(encoding="utf-8"))
    assert report["supervisor_generated"] is True
    assert report["error"] == crash["reason"]
    assert GH_TOKEN_MARKER in report["error"]
    # The task came from the run's owner record, masked on its own path.
    assert report["task"] == f"deploy using https://x-access-token:{GH_TOKEN_MARKER}@github.com/x/y"


def test_failure_report_keeps_existing_worker_report_untouched(tmp_path: Path, clean_secret_env) -> None:
    # When a worker report exists the supervisor must not overwrite it; the
    # crash record alone is written, still masked.
    clean_secret_env.setenv("GH_TOKEN", SYN_GH)
    supervisor, run_id, logs = _new_run(tmp_path, task="task")

    supervisor._persist_failure_report(
        run_id,
        status={"status": "failed"},
        returncode=1,
        reason=f"protocol failure for {SYN_URL}",
        report={"status": "complete", "completion_satisfied": True},
    )

    assert not (logs / "report.json").exists()
    crash = json.loads((logs / "crash_report.json").read_text(encoding="utf-8"))
    assert crash["report_status"] == "completed"
    assert GH_TOKEN_MARKER in crash["reason"]
    _assert_no_synthetic_anywhere(_walk_text(tmp_path))


def test_park_event_writers_mask_payload(tmp_path: Path, clean_secret_env) -> None:
    # The park payload mirrors ``workspace_park._maybe_emit``: a workspace path,
    # a stash message and a git error that embedded a clone URL.
    clean_secret_env.setenv("GH_TOKEN", SYN_GH)
    supervisor, run_id, logs = _new_run(tmp_path, task="task")
    payload = {
        "run_id": run_id,
        "workspace": str(tmp_path / "workspace"),
        "from_branch": f"task/{SYN_GH}",
        "default_branch": "main",
        "backup_ref": f"refs/lh-harness/park/{run_id}",
        "stash": f"parked {SYN_JSON}",
        "parked": False,
        "error": f"could not detach to origin/main: fatal: {SYN_URL} auth failed for {SYN_GH}",
        "ts": 1.0,
    }
    report_payload = {
        "schema_version": 2,
        "status": "parked",
        "run_id": run_id,
        "parked_at": 1.0,
        "workspace": str(tmp_path / "workspace"),
        "from_branch": f"task/{SYN_GH}",
        "default_branch": "main",
        "backup_ref": "refs/lh-harness/park/x",
        "stash": f"parked {SYN_URL}",
    }

    supervisor._record_park_event(run_id, "workspace.parked", payload)
    supervisor._record_park_service_event("workspace.parked", payload)
    supervisor._record_park_report(run_id, report_payload)

    on_disk = _walk_text(tmp_path)
    _assert_no_synthetic_anywhere(on_disk)
    assert GH_TOKEN_MARKER in on_disk

    events_path = logs / "role_orchestration" / "events.jsonl"
    assert events_path.is_file()
    events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(events) == 1
    assert events[0]["type"] == "workspace.parked"
    assert events[0]["event_id"].startswith(f"{run_id}:park-")
    assert events[0]["payload"]["error"] == (
        f"could not detach to origin/main: fatal: https://x-access-token:{GH_TOKEN_MARKER}@github.com/x/y auth failed for {GH_TOKEN_MARKER}"
    )
    assert events[0]["payload"]["from_branch"] == f"task/{GH_TOKEN_MARKER}"
    assert events[0]["payload"]["stash"] == f"parked {json.dumps({'token': GH_TOKEN_MARKER, 'clone': f'https://x-access-token:{GH_TOKEN_MARKER}@github.com/x/y'})}"
    assert events[0]["payload"]["default_branch"] == "main"
    assert events[0]["payload"]["ts"] == 1.0

    service_events = tmp_path / "runs" / "queue" / "service_events.jsonl"
    assert service_events.is_file()
    queue_events = [json.loads(line) for line in service_events.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(queue_events) == 1
    assert queue_events[0]["payload"] == events[0]["payload"]

    park = json.loads((logs / "park.json").read_text(encoding="utf-8"))
    assert park["status"] == "parked"
    assert park["from_branch"] == f"task/{GH_TOKEN_MARKER}"
    assert park["stash"] == f"parked https://x-access-token:{GH_TOKEN_MARKER}@github.com/x/y"


def test_park_writers_mask_token_shape_without_env(tmp_path: Path, clean_secret_env) -> None:
    # Rule (b) alone: the token shape is masked even when GH_TOKEN is unset,
    # so a leaked token in a park error never reaches disk.
    clean_secret_env.delenv("GH_TOKEN", raising=False)
    supervisor, run_id, _ = _new_run(tmp_path, task="task")

    supervisor._record_park_event(run_id, "workspace.parked", {"error": f"fatal: {SYN_GH}", "ts": 1.0})
    supervisor._record_park_service_event("workspace.parked", {"error": f"fatal: {SYN_GH}", "ts": 1.0})
    supervisor._record_park_report(run_id, {"status": "parked", "stash": f"parked {SYN_GH}"})

    on_disk = _walk_text(tmp_path)
    _assert_no_synthetic_anywhere(on_disk)
    assert GH_TOKEN_MARKER in on_disk


def test_park_writers_leave_non_secret_text_untouched(tmp_path: Path, clean_secret_env) -> None:
    # A payload with no secret and no token shape is written verbatim -- no
    # over-masking of paths, refs or identifiers.
    clean_secret_env.setenv("GH_TOKEN", "short")  # below MIN_SECRET_LENGTH: never masked
    supervisor, run_id, logs = _new_run(tmp_path, task="task")
    payload = {
        "run_id": run_id,
        "workspace": str(tmp_path / "workspace"),
        "default_branch": "main",
        "backup_ref": "refs/lh-harness/park/x",
        "stash": "parked short",
        "parked": True,
        "error": None,
        "ts": 1.0,
    }

    supervisor._record_park_event(run_id, "workspace.parked", payload)
    supervisor._record_park_report(run_id, {"status": "parked", "stash": "parked short"})

    events = [json.loads(line) for line in (logs / "role_orchestration" / "events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert events[0]["payload"] == payload
    park = json.loads((logs / "park.json").read_text(encoding="utf-8"))
    assert park == {"status": "parked", "stash": "parked short"}
    assert GH_TOKEN_MARKER not in _walk_text(tmp_path)
