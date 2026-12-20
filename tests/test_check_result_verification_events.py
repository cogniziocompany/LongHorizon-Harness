"""easybutt0n-450: harness-emitted ``check_result`` and ``verification`` run events.

Two event types the role harness itself appends to the run record
(``<log_dir>/role_orchestration/events.jsonl``) and therefore to the existing
per-run, per-attempt event stream:

* ``check_result`` -- one per check the harness executes (a role episode run
  through ``_run_role_episode``), with the exit code the environment reported
  and the role label the harness itself emits for that episode.
* ``verification`` -- stamped once, when the existing completion-authority
  path (``_final_report`` / ``gate.completion_satisfied``) rules on the
  attempt.  ``authority`` is always ``"harness"`` and ``basis`` lists the
  ``event_id`` of every ``check_result`` from the same run and attempt.

The harness-driven tests drive the harness's own emission
(``lh_harness.manager.run`` with a sequenced fake agent) rather than inferring
roles from names or paths.  The stream tests seed the canonical run layout
with both shapes and read them back through the same REST/WS relay and
``EventTailer`` the web UI uses.

Design points pinned here (flagged for the implementer):
* ``basis`` uses ``event_id`` -- the field the stream cursor is built on.
* The record carries ``type`` explicitly so ``normalize_event`` passes
  ``check_result``/``verification`` through instead of deriving
  ``check.result`` from the legacy ``event`` name.
* ``role`` is the harness's own ``emit()`` label for the episode
  (``manager`` / ``cli_executor`` / ``cli_auditor`` / ...), carried on the
  record so the stream never infers it from the event type.
* ``attempt`` defaults to 1 (matching ``QueueEntry.attempt``) and is plumbed
  through ``HarnessConfig`` (option A: ``--attempt`` from the launcher).
* The request's shape is the payload; the ledger envelope
  (``schema_version``/``event_id``/``ts``) is additive and nothing else is.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from lh_harness.environment.local import LocalEnvironment
from lh_harness.manager import run
from lh_harness.run_event_types import ReservedEventTypeError
from lh_harness.types import EpisodeResult, HarnessConfig
from lh_harness.webapi.events import EventTailer

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from lh_harness.dashboard.state import DashboardState  # noqa: E402
from lh_harness.webapi.server import create_app  # noqa: E402

CHECK_RESULT_KEYS = {
    "type",
    "run_id",
    "attempt",
    "round",
    "role",
    "command",
    "exit_code",
    "started_at",
    "ended_at",
}
VERIFICATION_KEYS = {
    "type",
    "run_id",
    "attempt",
    "round",
    "verification_state",
    "authority",
    "basis",
}
# Every manager-ledger record carries these (manager._append_event); ``event``
# is the legacy mirror of ``type`` and is allowed but not required.
ENVELOPE_KEYS = {"schema_version", "event_id", "ts"}
LEGACY_KEYS = {"event"}

# Role label the harness emits  ->  lifecycle event that opens that episode.
ROLE_START_EVENT = {
    "manager": "manager_round_start",
    "cli_executor": "executor_role_start",
    "gui_executor": "executor_role_start",
    "cli_auditor": "auditor_role_start",
    "gui_auditor": "auditor_role_start",
    "auditor_format_repair": "auditor_format_repair_start",
    "final_response": "final_response_start",
}
EPISODE_START_EVENTS = set(ROLE_START_EVENT.values())

_PLAN_CLI = "Next: cli\n\nCurrent Task State:\nstill working\n\nPlan:\nrun the check"
_PLAN_DONE = "Next: done\n\nCurrent Task State:\nall finished"
_EXECUTED = "executor ran the command"

_RUN_ID = "run-eb450"
_SECRET_MARKER = "gh" + "p_" + "secretprefix0123456789abcdefghij"


def _clean_audit(summary: str) -> str:
    return (
        "Status: complete\n"
        "Integrity: clean\n"
        "Contract audit: aligned\n\n"
        f"Summary:\n{summary}"
    )


def _log_dir(tmp_path: Path) -> Path:
    # Canonical on-disk layout: runs/<run_id>/lh_harness/role_orchestration.
    # ``_append_event`` derives run_id from the third parent of events.jsonl,
    # and the API registry resolves the same directory for the stream tests.
    return tmp_path / "runs" / _RUN_ID / "lh_harness"


def _role_dir(tmp_path: Path) -> Path:
    return _log_dir(tmp_path) / "role_orchestration"


def _events_path(tmp_path: Path) -> Path:
    return _role_dir(tmp_path) / "events.jsonl"


def _read_ledger(tmp_path: Path) -> list[dict[str, Any]]:
    path = _events_path(tmp_path)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _name(record: dict[str, Any]) -> str | None:
    return record.get("type") or record.get("event")


def _ledger_names(tmp_path: Path) -> list[str]:
    return [str(name) for name in (_name(item) for item in _read_ledger(tmp_path)) if name]


def _typed(tmp_path: Path, event_type: str) -> list[dict[str, Any]]:
    return [item for item in _read_ledger(tmp_path) if _name(item) == event_type]


def _check_results(tmp_path: Path) -> list[dict[str, Any]]:
    return _typed(tmp_path, "check_result")


def _verifications(tmp_path: Path) -> list[dict[str, Any]]:
    return _typed(tmp_path, "verification")


class SequencedAgent:
    """Replays one reply per role call and records every prompt it received."""

    def __init__(self, replies: list[dict[str, Any]], *, default: dict[str, Any]) -> None:
        self._replies = list(replies)
        self._default = default
        self.prompts: list[str] = []

    async def run_episode(self, prompt, _env, _budget, live_trajectory_path=None):
        self.prompts.append(str(prompt))
        reply = self._replies.pop(0) if self._replies else dict(self._default)
        return EpisodeResult(**reply)


class CrashingAgent:
    """Raises inside the first episode so the worker boundary writes the crash report."""

    async def run_episode(self, prompt, _env, _budget, live_trajectory_path=None):
        raise RuntimeError("agent exploded before any decision")


def _manager_reply(text: str) -> dict[str, Any]:
    return {"status": "done", "actions_log": text, "duration_ms": 5}


def _check_reply(*, exit_code: int, command: str, status: str = "done") -> dict[str, Any]:
    # The shape the CLI adapter produces for one role episode
    # (adapters/cli_agent.py): command and exit code travel in metadata.
    return {
        "status": status,
        "actions_log": _EXECUTED,
        "duration_ms": 11,
        "metadata": {"command": command, "exit_code": exit_code},
    }


def _audit_reply(summary: str = "the change is verified") -> dict[str, Any]:
    return {"status": "done", "actions_log": _clean_audit(summary), "duration_ms": 9}


# Round 1: manager plans a CLI check, the executor runs it, the auditor
# approves.  Round 2: the manager claims completion, which the round-1 audit
# grounds, so the completion authority is satisfied; the final-response role
# then writes the operator reply.  Five episodes open, in this order.
_VERIFIED_SEQUENCE = [
    _manager_reply(_PLAN_CLI),
    _check_reply(exit_code=0, command="pytest -q"),
    _audit_reply(),
    _manager_reply(_PLAN_DONE),
]
_VERIFIED_ROLES = ["manager", "cli_executor", "cli_auditor", "manager", "final_response"]


async def _run_harness(
    tmp_path: Path,
    replies: list[dict[str, Any]],
    *,
    default: dict[str, Any] | None = None,
    attempt: int | None = None,
    agent: Any | None = None,
) -> dict[str, Any]:
    if agent is None:
        agent = SequencedAgent(replies, default=default or _manager_reply(_PLAN_DONE))
    config_kwargs: dict[str, Any] = {
        "max_total_episodes": 3,
        "workspace_path": str(tmp_path / "workspace"),
        "harness_dir": str(tmp_path / "harness"),
        "log_dir": str(_log_dir(tmp_path)),
        "runs_root": str(tmp_path / "runs"),
    }
    if attempt is not None:
        config_kwargs["attempt"] = attempt
    return await run(
        task="finish the check",
        env=LocalEnvironment(str(tmp_path / "tmp")),
        config=HarnessConfig(**config_kwargs),
        agent=agent,
    )


def _payload(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key not in ENVELOPE_KEYS | LEGACY_KEYS}


def _assert_exact_shape(record: dict[str, Any], keys: set[str]) -> None:
    assert ENVELOPE_KEYS <= set(record), "the ledger envelope (schema_version/event_id/ts) must be present"
    assert set(record) - LEGACY_KEYS == ENVELOPE_KEYS | keys, (
        f"unexpected keys: {sorted(set(record) - LEGACY_KEYS - ENVELOPE_KEYS - keys)}"
    )


def _assert_each_check_follows_its_own_episode(ledger: list[dict[str, Any]], checks: list[dict[str, Any]]) -> None:
    """Every check_result sits directly after the role episode it describes.

    The nearest preceding lifecycle ``*_start`` event must be the one that
    opens the role the check claims, in the same round.  That pins execution
    order and role attribution together without dictating whether the stamp
    lands before or after the role's ``*_done`` event.
    """

    names = [_name(item) for item in ledger]
    for check in checks:
        index = ledger.index(check)
        start_index = max(i for i in range(index) if names[i] in EPISODE_START_EVENTS)
        start = ledger[start_index]
        assert names[start_index] == ROLE_START_EVENT[check["role"]], (
            f"{check['role']} check must follow its own {ROLE_START_EVENT[check['role']]}"
        )
        assert check["round"] == start.get("round"), "the check belongs to the round its episode ran in"


# --------------------------------------------------------------------------
# check_result
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_result_exact_shape_and_one_per_executed_check(tmp_path: Path) -> None:
    report = await _run_harness(tmp_path, _VERIFIED_SEQUENCE)
    assert report["completion_satisfied"] is True

    ledger = _read_ledger(tmp_path)
    checks = _check_results(tmp_path)
    # Every role episode the loop opened produced exactly one check_result.
    opened = [item for item in ledger if _name(item) in EPISODE_START_EVENTS]
    assert len(opened) == len(_VERIFIED_ROLES), "fixture must open every episode of the verified path"
    assert len(checks) == len(opened)

    executor_check = next(item for item in checks if item["command"] == "pytest -q")
    assert executor_check["type"] == "check_result"
    _assert_exact_shape(executor_check, CHECK_RESULT_KEYS)
    assert executor_check["run_id"] == _RUN_ID
    assert executor_check["attempt"] == 1
    assert executor_check["round"] == 1
    assert executor_check["exit_code"] == 0
    assert isinstance(executor_check["started_at"], (int, float)) and not isinstance(executor_check["started_at"], bool)
    assert isinstance(executor_check["ended_at"], (int, float)) and not isinstance(executor_check["ended_at"], bool)
    assert executor_check["ended_at"] >= executor_check["started_at"]
    assert executor_check["event_id"].startswith(f"{_RUN_ID}:")
    for check in checks:
        _assert_exact_shape(check, CHECK_RESULT_KEYS)
        assert check["type"] == "check_result"
        assert check["run_id"] == _RUN_ID
        assert check["attempt"] == 1
        assert isinstance(check["round"], int)


@pytest.mark.asyncio
async def test_check_result_role_is_the_harness_emitted_label(tmp_path: Path) -> None:
    # Capture the harness's own ``emit("role_start", role=...)`` labels as the
    # ground truth: the check_result role must equal what the harness emitted
    # for that very episode, in order, with nothing inferred from name/path.
    emitted: list[tuple[str, Any]] = []

    def progress(event: str, payload: dict[str, Any]) -> None:
        emitted.append((event, payload.get("role")))

    await run(
        task="finish the check",
        env=LocalEnvironment(str(tmp_path / "tmp")),
        config=HarnessConfig(
            max_total_episodes=3,
            workspace_path=str(tmp_path / "workspace"),
            harness_dir=str(tmp_path / "harness"),
            log_dir=str(_log_dir(tmp_path)),
            runs_root=str(tmp_path / "runs"),
        ),
        agent=SequencedAgent(list(_VERIFIED_SEQUENCE), default=_manager_reply(_PLAN_DONE)),
        progress=progress,
    )

    emitted_starts = [role for event, role in emitted if event == "role_start"]
    checks = _check_results(tmp_path)
    assert emitted_starts == _VERIFIED_ROLES
    assert [item["role"] for item in checks] == emitted_starts
    # The harness emits ``f"{next_step}_executor"`` for the executor episode
    # and ``f"{next_step}_auditor"`` for the auditor (manager.py), never the
    # bare plan step the ledger's executor_role_start carries.
    by_command = {item["command"]: item["role"] for item in checks}
    assert by_command["pytest -q"] == "cli_executor"
    # The stream reads the role straight off the record: no inference from the
    # event type (normalize_event only infers when the record has no role).
    tailer = EventTailer(_events_path(tmp_path), run_id=_RUN_ID)
    streamed = [item for item in tailer.read(limit=5000) if item.type == "check_result"]
    assert [item.role for item in streamed] == emitted_starts
    assert [item.type for item in streamed] == ["check_result"] * len(_VERIFIED_ROLES)


@pytest.mark.asyncio
async def test_check_result_ordering_matches_execution_order(tmp_path: Path) -> None:
    await _run_harness(tmp_path, _VERIFIED_SEQUENCE)

    ledger = _read_ledger(tmp_path)
    checks = _check_results(tmp_path)
    # Manager plan -> executor -> auditor (round 1), then the closing manager
    # turn and the final-response reply (round 2): the ledger order is the
    # execution order.
    assert [(item["round"], item["role"]) for item in checks] == [
        (1, "manager"),
        (1, "cli_executor"),
        (1, "cli_auditor"),
        (2, "manager"),
        (2, "final_response"),
    ]
    _assert_each_check_follows_its_own_episode(ledger, checks)


@pytest.mark.asyncio
async def test_check_result_records_nonzero_exit_code(tmp_path: Path) -> None:
    await _run_harness(
        tmp_path,
        [
            _manager_reply(_PLAN_CLI),
            _check_reply(exit_code=3, command="false", status="error"),
            _audit_reply(),
            _manager_reply(_PLAN_DONE),
        ],
    )

    failed = [item for item in _check_results(tmp_path) if item["command"] == "false"]
    assert failed and failed[0]["exit_code"] == 3


@pytest.mark.asyncio
async def test_check_result_carries_no_output_env_or_secret(tmp_path: Path) -> None:
    noisy = {
        "status": "done",
        "actions_log": f"stdout line\n{_SECRET_MARKER}\nmore output",
        "error": None,
        "duration_ms": 7,
        "metadata": {
            "command": f"run --token={_SECRET_MARKER}",
            "exit_code": 0,
            "env": {"GH_TOKEN": _SECRET_MARKER},
            "stdout": "should not travel",
            "stderr": "should not travel",
            "stderr_tail": "should not travel",
            "assistant_visible_output": "should not travel",
            "workspace": "/w",
        },
    }
    await _run_harness(
        tmp_path,
        [_manager_reply(_PLAN_CLI), noisy, _audit_reply(), _manager_reply(_PLAN_DONE)],
    )

    checks = _check_results(tmp_path)
    assert checks
    for check in checks:
        _assert_exact_shape(check, CHECK_RESULT_KEYS)
        payload = _payload(check)
        serialized = json.dumps(check)
        assert _SECRET_MARKER not in serialized
        for forbidden in ("stdout", "stderr", "output", "env", "token", "GH_TOKEN", "actions_log"):
            assert forbidden not in payload
        assert "should not travel" not in serialized


@pytest.mark.asyncio
async def test_check_result_attempt_is_plumbed_from_the_launcher(tmp_path: Path) -> None:
    await _run_harness(tmp_path, _VERIFIED_SEQUENCE, attempt=4)

    checks = _check_results(tmp_path)
    assert checks
    assert {item["attempt"] for item in checks} == {4}
    verifications = _verifications(tmp_path)
    assert verifications and verifications[0]["attempt"] == 4


# --------------------------------------------------------------------------
# verification
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verification_is_stamped_when_the_completion_authority_verifies(tmp_path: Path) -> None:
    report = await _run_harness(tmp_path, _VERIFIED_SEQUENCE)
    assert report["completion_satisfied"] is True

    verifications = _verifications(tmp_path)
    assert len(verifications) == 1
    event = verifications[0]
    assert event["type"] == "verification"
    _assert_exact_shape(event, VERIFICATION_KEYS)
    assert event["run_id"] == _RUN_ID
    assert event["attempt"] == 1
    assert event["verification_state"] == "VERIFIED"
    assert event["authority"] == "harness"
    assert event["round"] == report["rounds"][-1]["round_index"]
    check_ids = [item["event_id"] for item in _check_results(tmp_path)]
    assert check_ids, "a verified attempt must have executed checks"
    assert event["basis"] == check_ids
    for event_id in event["basis"]:
        assert event_id.startswith(f"{_RUN_ID}:")


@pytest.mark.asyncio
async def test_verification_is_not_verified_when_completion_is_not_satisfied(tmp_path: Path) -> None:
    # Every role replies ``Next: done``: no clean audit grounds the claim, so
    # the harness rejects completion each round and runs out of budget.
    report = await _run_harness(tmp_path, [_manager_reply(_PLAN_DONE)])
    assert report["completion_satisfied"] is False

    verifications = _verifications(tmp_path)
    assert len(verifications) == 1
    event = verifications[0]
    assert event["type"] == "verification"
    _assert_exact_shape(event, VERIFICATION_KEYS)
    assert event["verification_state"] == "NOT_VERIFIED"
    assert event["authority"] == "harness"
    assert event["basis"] == [item["event_id"] for item in _check_results(tmp_path)]


@pytest.mark.asyncio
async def test_verification_is_emitted_once_at_the_terminal_decision(tmp_path: Path) -> None:
    await _run_harness(tmp_path, _VERIFIED_SEQUENCE)

    names = _ledger_names(tmp_path)
    assert names.count("verification") == 1
    # Stamped at the completion-authority decision: adjacent to the terminal
    # ``role_harness_done`` record, and nothing but the stamp follows it.
    assert abs(names.index("verification") - names.index("role_harness_done")) == 1
    verification = _verifications(tmp_path)[0]
    assert verification["event_id"].startswith(f"{_RUN_ID}:")
    assert verification["schema_version"] == 1


@pytest.mark.asyncio
async def test_verification_is_not_written_when_no_decision_is_reached(tmp_path: Path) -> None:
    # The worker crashes inside its first episode: the crash boundary writes
    # ``role_harness_failed``, but the completion authority never rules.
    report = await _run_harness(tmp_path, [], agent=CrashingAgent())

    assert report["status"] == "failed"
    names = _ledger_names(tmp_path)
    assert "role_harness_failed" in names, "the fixture must take the crash path"
    assert "verification" not in names


# --------------------------------------------------------------------------
# negative: only the harness can stamp a verification
# --------------------------------------------------------------------------


_RESERVED_EVENT_TYPES = ["verification", "check_result"]


def _verification_payload(**overrides: Any) -> dict[str, Any]:
    payload = {
        "type": "verification",
        "run_id": _RUN_ID,
        "attempt": 1,
        "round": 1,
        "verification_state": "VERIFIED",
        "authority": "harness",
        "basis": [],
    }
    payload.update(overrides)
    return payload


def _check_result_payload(**overrides: Any) -> dict[str, Any]:
    payload = {
        "type": "check_result",
        "run_id": _RUN_ID,
        "attempt": 1,
        "round": 1,
        "role": "cli_executor",
        "command": "true",
        "exit_code": 0,
        "started_at": 1.0,
        "ended_at": 2.0,
    }
    payload.update(overrides)
    return payload


def _reserved_payload(reserved_type: str, **overrides: Any) -> dict[str, Any]:
    if reserved_type == "verification":
        return _verification_payload(**overrides)
    return _check_result_payload(**overrides)


def _attempt_and_assert_refused(
    writer,
    control_name: str,
    control_payload: dict[str, Any],
    tmp_path: Path,
    reserved_type: str = "verification",
) -> None:
    """Prove the writer works, then prove it refuses a harness-stamped record.

    A rejected write (raised) or a silently dropped one both satisfy the
    contract; the control write proves the writer itself is functional, so a
    pass can never come from a broken fixture.
    """

    try:
        writer(control_name, control_payload)
    except Exception as exc:  # pragma: no cover - the control must succeed
        raise AssertionError(f"control write of {control_name!r} failed: {exc!r}") from exc
    assert control_name in _ledger_names(tmp_path), "the control write must land in the ledger"

    refused = False
    try:
        writer(reserved_type, _reserved_payload(reserved_type))
    except Exception:
        refused = True
    assert refused or reserved_type not in _ledger_names(tmp_path), (
        f"a non-harness caller must not be able to stamp a {reserved_type}"
    )
    assert _typed(tmp_path, reserved_type) == []


@pytest.mark.parametrize("reserved_type", _RESERVED_EVENT_TYPES)
def test_non_harness_caller_cannot_write_reserved_type_via_manager_append_event(
    tmp_path: Path, reserved_type: str
) -> None:
    from lh_harness.manager import _append_event

    path = _events_path(tmp_path)
    writer = lambda name, payload: _append_event(path, name, payload)  # noqa: E731
    _attempt_and_assert_refused(writer, "role_harness_start", {"variant": "test"}, tmp_path, reserved_type)


@pytest.mark.parametrize("reserved_type", _RESERVED_EVENT_TYPES)
def test_non_harness_caller_cannot_write_reserved_type_via_launcher_emit_run_event(
    tmp_path: Path, reserved_type: str
) -> None:
    from lh_harness.launcher import Launcher

    launcher = Launcher.__new__(Launcher)
    launcher.supervisor = _FakeSupervisor(tmp_path)
    writer = lambda name, payload: launcher._emit_run_event(_RUN_ID, name, payload)  # noqa: E731
    _attempt_and_assert_refused(writer, "queue.launched", {"queue_id": "q-1"}, tmp_path, reserved_type)


class _FakeSupervisor:
    def __init__(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def _run_logs_dir(self, run_id: str) -> Path:
        return self._tmp_path / "runs" / run_id / "lh_harness"


@pytest.mark.parametrize("reserved_type", _RESERVED_EVENT_TYPES)
def test_non_harness_caller_cannot_write_reserved_type_via_supervisor_park_event(
    tmp_path: Path, reserved_type: str
) -> None:
    from lh_harness.supervisor.service import RunSupervisor

    supervisor = RunSupervisor.__new__(RunSupervisor)
    supervisor._run_logs_dir = _FakeSupervisor(tmp_path)._run_logs_dir  # type: ignore[method-assign]
    writer = lambda name, payload: supervisor._record_park_event(_RUN_ID, name, payload)  # noqa: E731
    _attempt_and_assert_refused(writer, "workspace.parked", {"stash": "ref"}, tmp_path, reserved_type)


def test_non_harness_caller_cannot_write_verification_via_webapi_run_created_event(tmp_path: Path) -> None:
    from lh_harness.webapi.server import _emit_run_created_event

    _emit_run_created_event(_FakeSupervisor(tmp_path), _RUN_ID, _FakeWorkspaceBase(), "workspace-x")
    # The run-created writer is structurally typed: it always writes
    # ``run.created`` and takes no event type from its caller.
    assert "run.created" in _ledger_names(tmp_path)
    assert _verifications(tmp_path) == []


class _FakeWorkspaceBase:
    def summary(self) -> dict[str, Any]:
        return {"mode": "in-place"}


# --------------------------------------------------------------------------
# negative: the nested-type guard, per ledger writer
#
# The name guard above is exercised with the reserved word as the event name
# AND as the payload ``type`` at once, so it never proves the nested check on
# its own.  Each writer below is given a benign event name it legitimately
# handles -- the name guard accepts it -- with a payload whose ``type`` is the
# reserved word.  The writer must raise ``ReservedEventTypeError`` naming that
# word and its real sink must be byte-for-byte unchanged.
# --------------------------------------------------------------------------


def _snapshot(path: Path) -> tuple[int, str]:
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    return (len([line for line in text.splitlines() if line.strip()]), text)


def _assert_nested_reserved_type_refused(
    writer,
    benign_name: str,
    benign_payload: dict[str, Any],
    reserved_type: str,
    sink: Path,
) -> None:
    """Seed the sink through the real writer, then refuse a nested stamp."""

    # Control: the writer is functional and the benign name is accepted.
    try:
        writer(benign_name, dict(benign_payload))
    except Exception as exc:  # pragma: no cover - the control must succeed
        raise AssertionError(f"control write of {benign_name!r} failed: {exc!r}") from exc
    before_count, before_text = _snapshot(sink)
    assert before_count >= 1, "the control write must land in the writer's sink"
    assert benign_name in before_text, "the control write must carry the benign event name"

    smuggled = dict(benign_payload)
    smuggled["type"] = reserved_type
    with pytest.raises(ReservedEventTypeError) as excinfo:
        writer(benign_name, smuggled)
    assert reserved_type in str(excinfo.value), (
        "the refusal must name the reserved type that was smuggled in the payload"
    )
    assert _snapshot(sink) == (before_count, before_text), (
        "a refused write must leave the writer's sink unchanged"
    )


@pytest.mark.parametrize("reserved_type", _RESERVED_EVENT_TYPES)
def test_nested_reserved_payload_type_is_refused_by_manager_append_event(
    tmp_path: Path, reserved_type: str
) -> None:
    from lh_harness.manager import _append_event

    path = _events_path(tmp_path)
    writer = lambda name, payload: _append_event(path, name, payload)  # noqa: E731
    _assert_nested_reserved_type_refused(
        writer, "role_harness_start", {"variant": "test"}, reserved_type, path
    )


@pytest.mark.parametrize("reserved_type", _RESERVED_EVENT_TYPES)
def test_nested_reserved_payload_type_is_refused_by_launcher_emit_run_event(
    tmp_path: Path, reserved_type: str
) -> None:
    from lh_harness.launcher import Launcher

    launcher = Launcher.__new__(Launcher)
    launcher.supervisor = _FakeSupervisor(tmp_path)
    writer = lambda name, payload: launcher._emit_run_event(_RUN_ID, name, payload)  # noqa: E731
    _assert_nested_reserved_type_refused(
        writer, "queue.launched", {"queue_id": "q-1", "trio": "t", "workspace": "w"}, reserved_type, _events_path(tmp_path)
    )


@pytest.mark.parametrize("reserved_type", _RESERVED_EVENT_TYPES)
def test_nested_reserved_payload_type_is_refused_by_supervisor_park_event(
    tmp_path: Path, reserved_type: str
) -> None:
    from lh_harness.supervisor.service import RunSupervisor

    supervisor = RunSupervisor.__new__(RunSupervisor)
    supervisor._run_logs_dir = _FakeSupervisor(tmp_path)._run_logs_dir  # type: ignore[method-assign]
    writer = lambda name, payload: supervisor._record_park_event(_RUN_ID, name, payload)  # noqa: E731
    _assert_nested_reserved_type_refused(
        writer, "workspace.parked", {"stash": "ref"}, reserved_type, _events_path(tmp_path)
    )


@pytest.mark.parametrize("reserved_type", _RESERVED_EVENT_TYPES)
def test_nested_reserved_payload_type_is_refused_by_control_bus_jsonl_writer(
    tmp_path: Path, reserved_type: str
) -> None:
    # The supervisor control_bus helper is the shared append path for every
    # schema-2 run-ledger writer; drive the real function with the record
    # envelope it is handed in production (``run.created`` from the web API).
    from lh_harness.supervisor.control_bus import _append_jsonl

    path = _events_path(tmp_path)

    def writer(name: str, payload: dict[str, Any]) -> None:
        _append_jsonl(
            path,
            {
                "schema_version": 2,
                "event_id": f"{_RUN_ID}:run-created-{time.time():.6f}",
                "type": name,
                "ts": time.time(),
                "run_id": _RUN_ID,
                "payload": payload,
            },
        )

    _assert_nested_reserved_type_refused(
        writer, "run.created", {"workspace": "workspace-x", "workspace_base": {"mode": "in-place"}}, reserved_type, path
    )


# --------------------------------------------------------------------------
# stream: both event types with the same cursor and replay-flag semantics
# --------------------------------------------------------------------------


def _api_client(tmp_path: Path) -> TestClient:
    root = tmp_path / "runs"
    state = DashboardState(_log_dir(tmp_path), runs_root=root, control_enabled=False)
    app = create_app(state=state, runs_root=root, run_id=_RUN_ID, probe_open_pr=None)
    return TestClient(app)


def _check_record(sequence: int, *, round_index: int, role: str, command: str, exit_code: int, attempt: int = 1) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "event_id": f"{_RUN_ID}:{sequence:06d}",
        "ts": float(sequence),
        "event": "check_result",
        "type": "check_result",
        "run_id": _RUN_ID,
        "attempt": attempt,
        "round": round_index,
        "role": role,
        "command": command,
        "exit_code": exit_code,
        "started_at": sequence - 0.5,
        "ended_at": sequence - 0.1,
    }


def _verification_record(sequence: int, *, round_index: int, state: str, basis: list[str], attempt: int = 1) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "event_id": f"{_RUN_ID}:{sequence:06d}",
        "ts": float(sequence),
        "event": "verification",
        "type": "verification",
        "run_id": _RUN_ID,
        "attempt": attempt,
        "round": round_index,
        "verification_state": state,
        "authority": "harness",
        "basis": basis,
    }


def _write_stream_fixture(tmp_path: Path) -> None:
    """Seed a canonical run directory whose ledger carries both new event types.

    The records mirror what the harness writes (manager ``_append_event``
    envelope: ``schema_version`` 1, ``event_id`` ``<run>:<seq>``, ``event`` and
    ``type`` both present) beside the lifecycle events a real run emits.
    """

    logs = _log_dir(tmp_path)
    role_dir = logs / "role_orchestration"
    role_dir.mkdir(parents=True)
    (logs / "report.json").write_text(json.dumps({"task": "fixture"}), encoding="utf-8")
    (role_dir / "rounds" / "round_001").mkdir(parents=True)
    (role_dir / "rounds" / "round_001" / "manager_plan.txt").write_text("next_step: execute", encoding="utf-8")
    records = [
        {"schema_version": 1, "event_id": f"{_RUN_ID}:000001", "ts": 1, "event": "role_harness_start", "type": "run.started"},
        {"schema_version": 1, "event_id": f"{_RUN_ID}:000002", "ts": 2, "event": "executor_role_start", "type": "round.executor.started", "round": 1, "role": "cli"},
        _check_record(3, round_index=1, role="cli_executor", command="pytest -q", exit_code=0),
        _verification_record(4, round_index=1, state="VERIFIED", basis=[f"{_RUN_ID}:000003"]),
        {"schema_version": 1, "event_id": f"{_RUN_ID}:000005", "ts": 5, "event": "role_harness_done", "type": "run.completed"},
    ]
    (role_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(item) for item in records) + "\n",
        encoding="utf-8",
    )


def test_stream_relays_both_event_types_in_order_with_cursor(tmp_path: Path) -> None:
    _write_stream_fixture(tmp_path)
    client = _api_client(tmp_path)

    page = client.get(f"/api/runs/{_RUN_ID}/events?limit=20").json()
    assert [item["type"] for item in page["events"]] == [
        "run.started",
        "round.executor.started",
        "check_result",
        "verification",
        "run.completed",
    ]
    assert page["cursor_gap"] is False
    assert page["resync_required"] is False
    check = page["events"][2]
    assert check["event_id"] == f"{_RUN_ID}:000003"
    assert check["type"] == "check_result"
    assert check["role"] == "cli_executor"  # as emitted, never inferred
    assert check["round"] == 1
    assert check["run_id"] == _RUN_ID
    assert check["payload"] == {
        "attempt": 1,
        "command": "pytest -q",
        "exit_code": 0,
        "started_at": 2.5,
        "ended_at": 2.9,
    }
    verification = page["events"][3]
    assert verification["event_id"] == f"{_RUN_ID}:000004"
    assert verification["type"] == "verification"
    assert verification["payload"] == {
        "attempt": 1,
        "verification_state": "VERIFIED",
        "authority": "harness",
        "basis": [f"{_RUN_ID}:000003"],
    }

    # Replay from a cursor returns exactly the events after it, same as today.
    replay = client.get(f"/api/runs/{_RUN_ID}/events?after={_RUN_ID}:000002").json()
    assert [item["event_id"] for item in replay["events"]] == [
        f"{_RUN_ID}:000003",
        f"{_RUN_ID}:000004",
        f"{_RUN_ID}:000005",
    ]
    assert replay["last_event_id"] == f"{_RUN_ID}:000005"
    assert replay["cursor_gap"] is False
    # A cursor that points at a new event type works like any other.
    after_check = client.get(f"/api/runs/{_RUN_ID}/events?after={_RUN_ID}:000003").json()
    assert [item["type"] for item in after_check["events"]] == ["verification", "run.completed"]
    after_verification = client.get(f"/api/runs/{_RUN_ID}/events?after={_RUN_ID}:000004").json()
    assert [item["type"] for item in after_verification["events"]] == ["run.completed"]
    # An unknown cursor is still reported as a gap.
    gap = client.get(f"/api/runs/{_RUN_ID}/events?after={_RUN_ID}:009999").json()
    assert gap["cursor_gap"] is True
    assert gap["resync_required"] is True


def test_stream_replay_flag_replays_both_event_types_and_live_tail_follows(tmp_path: Path) -> None:
    _write_stream_fixture(tmp_path)
    client = _api_client(tmp_path)

    with client.websocket_connect(f"/api/runs/{_RUN_ID}/stream?replay=5") as websocket:
        assert websocket.receive_json()["kind"] == "snapshot"
        replayed = [websocket.receive_json() for _ in range(5)]
        assert all(item["kind"] == "event" for item in replayed)
        assert [item["data"]["type"] for item in replayed] == [
            "run.started",
            "round.executor.started",
            "check_result",
            "verification",
            "run.completed",
        ]
        assert replayed[2]["data"]["role"] == "cli_executor"
        assert replayed[3]["data"]["payload"]["basis"] == [f"{_RUN_ID}:000003"]

        events_path = _events_path(tmp_path)
        late_check = _check_record(6, round_index=2, role="gui_executor", command="npm test", exit_code=1, attempt=2)
        late_verification = _verification_record(
            7, round_index=2, state="NOT_VERIFIED", basis=[f"{_RUN_ID}:000006"], attempt=2
        )
        threading.Timer(
            0.1,
            lambda: events_path.open("a", encoding="utf-8").write(
                json.dumps(late_check) + "\n" + json.dumps(late_verification) + "\n"
            ),
        ).start()
        live_check = websocket.receive_json()
        live_verification = websocket.receive_json()
        assert live_check["kind"] == "event"
        assert live_verification["kind"] == "event"
        assert live_check["data"]["type"] == "check_result"
        assert live_check["data"]["role"] == "gui_executor"
        assert live_check["data"]["payload"]["attempt"] == 2
        assert live_check["data"]["payload"]["exit_code"] == 1
        assert live_verification["data"]["type"] == "verification"
        assert live_verification["data"]["payload"]["verification_state"] == "NOT_VERIFIED"
        assert live_verification["data"]["payload"]["basis"] == [f"{_RUN_ID}:000006"]
        assert websocket.receive_json()["kind"] == "snapshot"

    # ``replay=0`` with a cursor resumes the live tail from that cursor: the
    # two new event types honour the flag exactly as the lifecycle events do.
    with client.websocket_connect(f"/api/runs/{_RUN_ID}/stream?replay=0&after={_RUN_ID}:000005") as websocket:
        assert websocket.receive_json()["kind"] == "snapshot"
        resumed = [websocket.receive_json(), websocket.receive_json()]
        assert all(item["kind"] == "event" for item in resumed)
        assert [item["data"]["type"] for item in resumed] == ["check_result", "verification"]
