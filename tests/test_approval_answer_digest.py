"""easybutt0n-176 (decision C4, letter a): bind the server digest to the action.

The answer to an approval gate carries a sha256 digest the SERVER computes
over exactly what was answered -- the six values after the normalisation
``resolve_approval`` already performs -- and the server checks it again
before it applies the answer in ``_apply_pending_resolutions``.  A caller can
never supply a digest: there is no REST or MCP request field for one.

Cases a)--f) from the task:

a) the digest is stable over key order and over ``None`` against a missing
   ``extra_rounds``;
b) it changes when ``run_id``, ``approval_id``, ``action``, ``reason``,
   ``user_input`` or ``extra_rounds`` changes (one case each);
c) an exact repeat is accepted and a repeat with another action is refused,
   both when the first command was written WITHOUT a digest -- the rule-2
   trap: the digest must stay OUT of the idempotency comparison, so a repeat
   of a pre-upgrade, digest-less command is still the same answer;
d) a stored command whose ``user_input`` was edited afterwards is rejected
   with "answer digest mismatch" and the approval stays pending;
e) a legacy command without a digest is applied as today;
f) the applied record and the ``approval_resolved`` event carry
   ``answer_digest`` (absent on a legacy one, reading back as ``None``) and
   the event holds no ``reason`` / ``user_input``.

No network: every test runs against a temp-run control bus on disk.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import lh_harness.dashboard.state as state_module
from lh_harness.dashboard.state import ApprovalOption, DashboardState

try:
    from lh_harness.dashboard.state import compute_answer_digest
except ImportError:  # the pre-change source has no such function
    compute_answer_digest = None

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _manual_digest(values: dict) -> str:
    """The ``queue.py::compute_arg_digest`` form, applied by hand."""

    blob = json.dumps(values, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _make_state(tmp_path: Path, run: str = "run-1") -> DashboardState:
    """One run with a control bus; no fleet reporter is configured."""

    logs = tmp_path / "runs" / run / "logs"
    (tmp_path / "runs" / run / "control").mkdir(parents=True, exist_ok=True)
    (logs / "role_management").mkdir(parents=True, exist_ok=True)
    return DashboardState(log_dir=logs, control_enabled=True)


def _gate(state: DashboardState) -> object:
    return state.create_approval(
        title="Continue?",
        options=[
            ApprovalOption(value="continue", label="Continue"),
            ApprovalOption(value="stop", label="Stop"),
        ],
        allow_input=True,
    )


def _commands(state: DashboardState) -> list:
    return state.control_bus.commands()


def _rewrite_command(state: DashboardState, command_id: str, mutate) -> None:
    """Rewrite one command line in commands.jsonl (simulates tampering)."""

    path = state.control_bus.commands_path
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        record = json.loads(line)
        if record.get("command_id") == command_id:
            mutate(record)
        out.append(json.dumps(record, ensure_ascii=False, sort_keys=True))
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _latest_approval_record(state: DashboardState, approval_id: str) -> dict | None:
    path = state.role_dir / "approvals.jsonl"
    if not path.is_file():
        return None
    latest = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        record = json.loads(line)
        if record.get("approval_id") == approval_id:
            latest = record
    return latest


def _resolved_events(state: DashboardState) -> list:
    path = state.role_dir / "events.jsonl"
    if not path.is_file():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        record = json.loads(line)
        if record.get("event") == "approval_resolved":
            events.append(record)
    return events


def _write_legacy_command(state: DashboardState, approval_id: str) -> str:
    """Append a pre-upgrade command: the same payload, minus ``answer_digest``."""

    command = state.control_bus.append(
        "resolve_approval",
        {
            "approval_id": approval_id,
            "action": "continue",
            "reason": "",
            "user_input": "go",
            "idempotency_key": "",
        },
        created_by="operator",
        command_id=f"approval:{approval_id}:resolve",
    )
    return command["command_id"]


def _require_digest() -> None:
    assert compute_answer_digest is not None, "compute_answer_digest is missing from the source"


# --- a) digest stability -----------------------------------------------------


def test_a1_digest_is_stable_over_key_order_and_missing_extra_rounds() -> None:
    _require_digest()
    base = {
        "run_id": "run-1",
        "approval_id": "abc",
        "action": "continue",
        "reason": "",
        "user_input": "go",
        "extra_rounds": None,
    }
    # Key order: the same six values in two insertion orders give one digest.
    assert _manual_digest(base) == _manual_digest(dict(reversed(list(base.items()))))
    # Missing extra_rounds and None give the same digest.
    assert compute_answer_digest("run-1", "abc", "continue", "", "go") == compute_answer_digest(
        "run-1", "abc", "continue", "", "go", None
    )
    # Deterministic, a 64-hex sha256, and the hand-built form agrees with it.
    first = compute_answer_digest("run-1", "abc", "continue", "", "go")
    assert first == compute_answer_digest("run-1", "abc", "continue", "", "go")
    assert _HEX64.match(first)
    assert first == _manual_digest(base)


# --- b) per-field sensitivity -------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"run_id": "run-2"},
        {"approval_id": "zzz"},
        {"action": "stop"},
        {"reason": "different"},
        {"user_input": "changed"},
        {"extra_rounds": 2},
    ],
    ids=["run_id", "approval_id", "action", "reason", "user_input", "extra_rounds"],
)
def test_b1_digest_changes_when_one_value_changes(overrides: dict) -> None:
    _require_digest()
    base = {"run_id": "run-1", "approval_id": "abc", "action": "continue", "reason": "why not", "user_input": "go", "extra_rounds": None}
    assert compute_answer_digest(**{**base, **overrides}) != compute_answer_digest(**base)


# --- c) idempotency with and without a stored digest ---------------------------


def test_c1_exact_repeat_is_accepted_and_payload_carries_the_digest(tmp_path: Path) -> None:
    _require_digest()
    state = _make_state(tmp_path)
    approval = _gate(state)
    assert state.resolve_approval(approval.approval_id, action="continue", user_input="go")
    # A browser retry of the same answer is idempotently accepted.
    assert state.resolve_approval(approval.approval_id, action="continue", user_input="go")
    commands = _commands(state)
    assert len(commands) == 1
    assert commands[0]["command_id"] == f"approval:{approval.approval_id}:resolve"
    assert commands[0]["payload"]["answer_digest"] == compute_answer_digest(
        "run-1", approval.approval_id, "continue", "", "go", None
    )


def test_c2_repeat_with_another_action_is_refused(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    approval = _gate(state)
    assert state.resolve_approval(approval.approval_id, action="continue", user_input="go")
    assert state.resolve_approval(approval.approval_id, action="stop") is False
    assert len(_commands(state)) == 1


def test_c3_exact_repeat_of_a_digest_less_command_is_accepted(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    approval = _gate(state)
    command_id = _write_legacy_command(state, approval.approval_id)
    # The rule-2 trap: a repeat of a command written BEFORE this change,
    # without a digest, must still be accepted as the same answer.
    assert state.resolve_approval(approval.approval_id, action="continue", user_input="go")
    commands = _commands(state)
    assert len(commands) == 1
    assert commands[0]["command_id"] == command_id
    assert commands[0]["payload"].get("answer_digest") is None


def test_c4_repeat_with_another_action_after_a_digest_less_command_is_refused(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    approval = _gate(state)
    _write_legacy_command(state, approval.approval_id)
    assert state.resolve_approval(approval.approval_id, action="stop") is False
    assert len(_commands(state)) == 1


# --- d) tampered stored command -----------------------------------------------


def test_d1_tampered_user_input_is_rejected_and_the_gate_stays_pending(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    approval = _gate(state)
    assert state.resolve_approval(approval.approval_id, action="continue", user_input="go")
    command_id = f"approval:{approval.approval_id}:resolve"
    _rewrite_command(
        state, command_id, lambda record: record["payload"].__setitem__("user_input", "tampered")
    )
    refreshed = state.get_approval(approval.approval_id)
    assert refreshed is not None
    assert refreshed.status == "pending"
    assert refreshed.answer_digest is None
    receipt = state.control_bus.receipt_for(command_id)
    assert receipt is not None
    assert receipt["status"] == "rejected"
    assert receipt["message"] == "answer digest mismatch"


def test_d2_retry_after_a_mismatch_is_forbidden_by_the_canonical_command_id(tmp_path: Path) -> None:
    """A new correct answer is NOT possible once the digest mismatch is recorded.

    The canonical command id ``approval:{approval_id}:resolve`` keeps the
    edited command as the ONLY record for that approval: ``resolve_approval``
    compares any new answer against the edited values (so the correct answer
    is refused, as is any other), and a second append under the same canonical
    id with a different payload would collide in the control bus.  The gate
    therefore stays pending until the operator intervenes in the run itself.
    """

    state = _make_state(tmp_path)
    approval = _gate(state)
    assert state.resolve_approval(approval.approval_id, action="continue", user_input="go")
    command_id = f"approval:{approval.approval_id}:resolve"
    _rewrite_command(
        state, command_id, lambda record: record["payload"].__setitem__("user_input", "tampered")
    )
    state.get_approval(approval.approval_id)  # writes the mismatch receipt
    # The correct answer now: refused, the stored command no longer matches it.
    assert state.resolve_approval(approval.approval_id, action="continue", user_input="go") is False
    # So is any other answer.
    assert state.resolve_approval(approval.approval_id, action="stop") is False
    # No second command was ever enqueued.
    assert len(_commands(state)) == 1
    refreshed = state.get_approval(approval.approval_id)
    assert refreshed is not None
    assert refreshed.status == "pending"
    receipt = state.control_bus.receipt_for(command_id)
    assert receipt["status"] == "rejected"
    assert receipt["message"] == "answer digest mismatch"


# --- e) legacy command ---------------------------------------------------------


def test_e1_legacy_command_without_a_digest_is_applied(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    approval = _gate(state)
    command_id = _write_legacy_command(state, approval.approval_id)
    refreshed = state.get_approval(approval.approval_id)
    assert refreshed is not None
    assert refreshed.status == "resolved"
    assert refreshed.action == "continue"
    assert refreshed.user_input == "go"
    assert refreshed.answer_digest is None
    receipt = state.control_bus.receipt_for(command_id)
    assert receipt is not None
    assert receipt["status"] == "applied"
    record = _latest_approval_record(state, approval.approval_id)
    assert record is not None
    assert record["status"] == "resolved"
    assert record["answer_digest"] is None
    # A fresh reader (a new dashboard process) reads the record back as None.
    again = _make_state(tmp_path)
    loaded = again.get_approval(approval.approval_id)
    assert loaded is not None
    assert loaded.status == "resolved"
    assert loaded.answer_digest is None


# --- f) record and event -------------------------------------------------------


def test_f1_record_and_event_carry_the_digest_and_the_event_has_no_user_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_digest()
    monkeypatch.setattr(state_module, "get_reporter", lambda: SimpleNamespace(enabled=True))
    state = _make_state(tmp_path)
    approval = _gate(state)
    assert state.resolve_approval(approval.approval_id, action="continue", user_input="go")
    state.get_approval(approval.approval_id)
    expected = compute_answer_digest("run-1", approval.approval_id, "continue", "", "go", None)
    record = _latest_approval_record(state, approval.approval_id)
    assert record is not None
    assert record["status"] == "resolved"
    assert record["answer_digest"] == expected
    events = _resolved_events(state)
    assert len(events) == 1
    event = events[0]
    assert event["answer_digest"] == expected
    assert event["action"] == "continue"
    assert "user_input" not in event
    assert "reason" not in event


# --- rule 3: no new request field ----------------------------------------------


def test_rule3_resolve_approval_gains_no_request_field() -> None:
    params = set(inspect.signature(DashboardState.resolve_approval).parameters) - {"self"}
    assert params == {
        "approval_id",
        "action",
        "reason",
        "user_input",
        "extra_rounds",
        "command_id",
        "expected_revision",
    }
