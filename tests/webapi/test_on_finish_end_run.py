"""easybutt0n-440: the ``on_finish = "end"`` RUN-side contract.

The enqueue side (the two fields, their validation, and the signed
authorization) is covered in ``test_on_finish_end.py``.  This file covers what
happens AFTER the run starts:

* the gate: with "end" no approval is EVER created; ``completed`` ends the
  run DONE when its result files check out and FAILED with
  ``result_missing``/``result_invalid`` (plus the file name) when they do
  not; the other four triggers end the run FAILED with the trigger as the
  reason, with no extra round and no invented answer;
* the result-file check: missing, empty, broken JSON, a symlink, a path
  outside the workspace, and a file that is too large;
* a crash of the check itself: the run ends FAILED, never DONE, and never
  hangs;
* the retry rule: each of the six end reasons creates NO successor entry --
  including when the reason embeds a file name that looks like a provider
  rate limit -- while a real provider limit still does;
* the persistence: the values survive a requeue, the harness's own retry and
  a restart of the harness between the enqueue and the launch, and an old
  queue entry without the fields behaves exactly as before;
* the visibility: one ``finished_without_asking`` run-log event carrying the
  trigger, the outcome and the reason, and the one short line that says why
  the run did not ask;
* that the queue entry and the run report agree.

Every fixture lives in a temporary directory.  The live harness's own runs
folder is never touched.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from lh_harness.dashboard.gate import (
    FINISHED_WITHOUT_ASKING_EVENT,
    make_human_hook,
)
from lh_harness.dashboard.state import DashboardState
from lh_harness.launcher import _classify_failure_cause, _is_retryable_cause
from lh_harness.on_finish import (
    END_REASONS,
    FinishPolicy,
    check_result_files,
    finish_policy_from_entry,
)
from lh_harness.queue import (
    ON_FINISH_END_REASONS,
    QueueEntry,
    QueueStore,
    _is_end_reason,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _policy(tmp_path: Path, *files: str, mode: str = "end") -> FinishPolicy:
    """A finish policy over a temporary workspace."""
    return FinishPolicy(mode=mode, result_files=tuple(files), workspace=str(tmp_path))


def _hook(tmp_path: Path, policy: FinishPolicy | None):
    state = DashboardState(log_dir=tmp_path / "logs", control_enabled=True)
    hook = make_human_hook(state, poll_interval=0.01, finish_policy=policy)
    return state, hook


def _run_hook(hook, context: dict[str, Any]) -> dict[str, Any]:
    """Run the hook to completion; it never blocks on "end"."""
    return asyncio.run(hook(context))


def _events(state: DashboardState) -> list[dict[str, Any]]:
    """The run-log events the dashboard wrote."""
    path = state.role_dir / "events.jsonl"
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def _end_events(state: DashboardState) -> list[dict[str, Any]]:
    return [
        record
        for record in _events(state)
        if record.get("event") == FINISHED_WITHOUT_ASKING_EVENT
        or record.get("type") == FINISHED_WITHOUT_ASKING_EVENT
    ]


def _trigger_context(trigger: str) -> dict[str, Any]:
    """The manager context that produces each of the five gate triggers."""
    base: dict[str, Any] = {
        "outcome": "progress",
        "reached_max": False,
        "round_index": 3,
        "rounds": [],
    }
    if trigger == "completed":
        base["outcome"] = "completed"
    elif trigger == "max_rounds":
        base["reached_max"] = True
    elif trigger == "needs_input":
        base["outcome"] = "ask"
        base["question"] = "Which environment should I use?"
    elif trigger == "needs_human":
        base["outcome"] = "blocked"
    elif trigger == "repeated_failure":
        # A streak of failing rounds is what the rules classify as
        # ``repeated_failure``: three consecutive rounds whose executor
        # errored.
        base["rounds"] = [
            {"round": index, "executor_status": {"status": "error"}}
            for index in (1, 2, 3)
        ]
    return base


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


def _write_file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# The end reasons
# ---------------------------------------------------------------------------


def test_the_two_end_reason_lists_agree() -> None:
    """``queue`` and ``on_finish`` must name the same reasons.

    easybutt0n-440: the seventh reason is ``policy_unreadable`` -- the fixed
    word of a finish policy that could not be read.  It has to be in BOTH
    lists: a list that does not name it classifies the reason by its free
    text, which is what made an unreadable policy look retryable and cost a
    second paid run.
    """
    assert tuple(END_REASONS) == tuple(ON_FINISH_END_REASONS)
    assert set(END_REASONS) == {
        "result_missing",
        "result_invalid",
        "max_rounds",
        "needs_input",
        "needs_human",
        "repeated_failure",
        "policy_unreadable",
    }


# ---------------------------------------------------------------------------
# The result-file check
# ---------------------------------------------------------------------------


def test_a_valid_result_file_checks_out(tmp_path: Path) -> None:
    _write_file(tmp_path / "out" / "report.txt", "done")
    check = check_result_files(tmp_path, ["out/report.txt"])
    assert check.ok is True
    assert check.reason == ""


def test_a_valid_json_result_file_checks_out(tmp_path: Path) -> None:
    _write_file(tmp_path / "out" / "report.json", '{"ok": true}')
    check = check_result_files(tmp_path, ["out/report.json"])
    assert check.ok is True


def test_a_missing_result_file_is_result_missing(tmp_path: Path) -> None:
    check = check_result_files(tmp_path, ["out/report.txt"])
    assert check.ok is False
    assert check.reason == "result_missing"
    assert check.filename == "out/report.txt"


def test_an_empty_result_file_is_result_invalid(tmp_path: Path) -> None:
    _write_file(tmp_path / "out" / "report.txt", "")
    check = check_result_files(tmp_path, ["out/report.txt"])
    assert check.ok is False
    assert check.reason == "result_invalid"
    assert check.filename == "out/report.txt"


def test_a_broken_json_result_file_is_result_invalid(tmp_path: Path) -> None:
    _write_file(tmp_path / "out" / "report.json", "{not json")
    check = check_result_files(tmp_path, ["out/report.json"])
    assert check.ok is False
    assert check.reason == "result_invalid"
    assert check.filename == "out/report.json"


def test_a_symlinked_result_file_is_result_invalid(tmp_path: Path) -> None:
    target = _write_file(tmp_path / "real.txt", "payload")
    link = tmp_path / "out" / "link.txt"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    check = check_result_files(tmp_path, ["out/link.txt"])
    assert check.ok is False
    assert check.reason == "result_invalid"
    assert check.filename == "out/link.txt"


def test_a_symlinked_directory_in_the_path_is_result_invalid(tmp_path: Path) -> None:
    """A symlink ANYWHERE in the path is refused, not only a symlinked leaf."""
    real = tmp_path / "real"
    _write_file(real / "report.txt", "payload")
    link = tmp_path / "out"
    link.symlink_to(real)
    check = check_result_files(tmp_path, ["out/report.txt"])
    assert check.ok is False
    assert check.reason == "result_invalid"


def test_a_result_file_outside_the_workspace_is_refused(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = _write_file(tmp_path / "outside.txt", "payload")
    check = check_result_files(workspace, ["../outside.txt"])
    assert check.ok is False
    assert check.reason in ("result_missing", "result_invalid")
    assert outside.exists()


def test_an_absolute_result_file_is_refused(tmp_path: Path) -> None:
    target = _write_file(tmp_path / "outside.txt", "payload")
    check = check_result_files(tmp_path, [str(target)])
    assert check.ok is False
    assert check.reason in ("result_missing", "result_invalid")


def test_a_too_large_result_file_is_result_invalid(tmp_path: Path) -> None:
    from lh_harness.on_finish import RESULT_FILE_MAX_BYTES

    path = tmp_path / "big.bin"
    path.parent.mkdir(parents=True, exist_ok=True)
    # A sparse file: it costs no disk but its size is what the check reads.
    with path.open("wb") as fh:
        fh.truncate(RESULT_FILE_MAX_BYTES + 1)
    check = check_result_files(tmp_path, ["big.bin"])
    assert check.ok is False
    assert check.reason == "result_invalid"
    assert check.filename == "big.bin"


def test_a_crash_in_the_check_ends_failed_and_never_hangs(tmp_path: Path) -> None:
    """A broken check must end the run as failed, never as done.

    The check is made to crash from the inside (the monkeypatch raises in
    the middle of it), which is the shape a real defect in the check has.
    """
    import lh_harness.on_finish as on_finish_module

    original = on_finish_module._resolve_inside

    def _exploding(workspace: Path, name: str):
        raise RuntimeError("boom")

    on_finish_module._resolve_inside = _exploding  # type: ignore[assignment]
    try:
        check = check_result_files(tmp_path, ["out/report.txt"])
    finally:
        on_finish_module._resolve_inside = original  # type: ignore[assignment]
    assert check.ok is False
    assert check.reason == "result_invalid"
    assert "RuntimeError" in check.filename


def test_a_crash_in_the_check_still_lets_the_gate_end_the_run(tmp_path: Path) -> None:
    """The gate survives a broken check: it ends failed, it does not hang."""
    import lh_harness.on_finish as on_finish_module

    original = on_finish_module._resolve_inside

    def _exploding(workspace: Path, name: str):
        raise RuntimeError("boom")

    on_finish_module._resolve_inside = _exploding  # type: ignore[assignment]
    try:
        policy = FinishPolicy(
            mode="end", result_files=("out/report.txt",), workspace=str(tmp_path)
        )
        state, hook = _hook(tmp_path, policy)
        decision = _run_hook(hook, _trigger_context("completed"))
    finally:
        on_finish_module._resolve_inside = original  # type: ignore[assignment]
    assert decision["action"] == "stop"
    assert decision["end_outcome"] == "failed"
    assert decision["end_reason"]


# ---------------------------------------------------------------------------
# The gate: no approval is ever created with "end"
# ---------------------------------------------------------------------------


def test_end_creates_no_approval_for_completed(tmp_path: Path) -> None:
    _write_file(tmp_path / "report.txt", "done")
    state, hook = _hook(tmp_path, _policy(tmp_path, "report.txt"))
    decision = _run_hook(hook, _trigger_context("completed"))
    assert decision["action"] == "stop"
    assert state.list_approvals() == []


@pytest.mark.parametrize(
    "trigger", ["completed", "max_rounds", "needs_input", "needs_human", "repeated_failure"]
)
def test_end_creates_no_approval_for_any_trigger(tmp_path: Path, trigger: str) -> None:
    _write_file(tmp_path / "report.txt", "done")
    state, hook = _hook(tmp_path, _policy(tmp_path, "report.txt"))
    _run_hook(hook, _trigger_context(trigger))
    assert state.list_approvals() == []


def test_end_with_valid_result_files_ends_done(tmp_path: Path) -> None:
    _write_file(tmp_path / "report.txt", "done")
    state, hook = _hook(tmp_path, _policy(tmp_path, "report.txt"))
    decision = _run_hook(hook, _trigger_context("completed"))
    assert decision["action"] == "stop"
    assert decision["end_outcome"] == "done"
    assert decision["end_reason"] == ""
    assert decision.get("failure_reason", "") == ""


def test_end_with_a_missing_result_file_ends_failed_with_the_file_name(tmp_path: Path) -> None:
    state, hook = _hook(tmp_path, _policy(tmp_path, "out/report.txt"))
    decision = _run_hook(hook, _trigger_context("completed"))
    assert decision["action"] == "stop"
    assert decision["end_outcome"] == "failed"
    assert decision["end_reason"].startswith("result_missing")
    assert "out/report.txt" in decision["end_reason"]


def test_end_with_an_invalid_result_file_ends_failed_with_the_file_name(tmp_path: Path) -> None:
    _write_file(tmp_path / "out" / "report.json", "{not json")
    state, hook = _hook(tmp_path, _policy(tmp_path, "out/report.json"))
    decision = _run_hook(hook, _trigger_context("completed"))
    assert decision["end_outcome"] == "failed"
    assert decision["end_reason"].startswith("result_invalid")
    assert "out/report.json" in decision["end_reason"]


@pytest.mark.parametrize(
    "trigger,reason",
    [
        ("max_rounds", "max_rounds"),
        ("needs_input", "needs_input"),
        ("needs_human", "needs_human"),
        ("repeated_failure", "repeated_failure"),
    ],
)
def test_end_with_another_trigger_ends_failed_with_the_trigger_as_the_reason(
    tmp_path: Path, trigger: str, reason: str
) -> None:
    _write_file(tmp_path / "report.txt", "done")
    state, hook = _hook(tmp_path, _policy(tmp_path, "report.txt"))
    decision = _run_hook(hook, _trigger_context(trigger))
    assert decision["action"] == "stop"
    assert decision["end_outcome"] == "failed"
    assert decision["end_reason"] == reason


def test_end_grants_no_extra_round_and_invents_no_answer(tmp_path: Path) -> None:
    """A self-closing run gets no extra round and no invented answer."""
    _write_file(tmp_path / "report.txt", "done")
    state, hook = _hook(tmp_path, _policy(tmp_path, "report.txt"))
    decision = _run_hook(hook, _trigger_context("needs_input"))
    assert decision["extra_rounds"] == 0
    assert decision["instructions"] == ""


# ---------------------------------------------------------------------------
# The five triggers with "ask" are unchanged
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "trigger", ["completed", "max_rounds", "needs_input", "needs_human", "repeated_failure"]
)
def test_ask_still_opens_the_approval_for_every_trigger(tmp_path: Path, trigger: str) -> None:
    """With "ask" the gate behaves exactly as before: it asks a person."""
    state, hook = _hook(tmp_path, FinishPolicy(mode="ask"))
    assert asyncio.run(_expect_an_approval(state, hook, _trigger_context(trigger)))


async def _async_call(hook, context: dict[str, Any]) -> dict[str, Any]:
    return await hook(context)


async def _expect_an_approval(
    state: DashboardState,
    hook,
    context: dict[str, Any],
) -> bool:
    """Wait for the gate to open its approval, then resolve it.

    Returns True when an approval was opened (the "ask" behavior), False
    otherwise.  The awaiting task is always cancelled and awaited, so the
    test leaves no child process or pending task behind.
    """
    task = asyncio.create_task(_async_call(hook, context))
    try:
        for _ in range(500):
            pending = [
                item for item in state.list_approvals() if item.get("status") == "pending"
            ]
            if pending:
                state.resolve_approval(pending[0]["approval_id"], action="stop", user_input="")
                return True
            await asyncio.sleep(0.01)
        return False
    finally:
        task.cancel()
        try:
            task.result()
        except BaseException:
            pass


def test_a_missing_policy_asks(tmp_path: Path) -> None:
    """No policy at all is "ask": today's behavior."""
    state, hook = _hook(tmp_path, None)
    assert asyncio.run(_expect_an_approval(state, hook, _trigger_context("completed")))


# ---------------------------------------------------------------------------
# The finished_without_asking event
# ---------------------------------------------------------------------------


def test_end_writes_exactly_one_finished_without_asking_event(tmp_path: Path) -> None:
    _write_file(tmp_path / "report.txt", "done")
    state, hook = _hook(tmp_path, _policy(tmp_path, "report.txt"))
    _run_hook(hook, _trigger_context("completed"))
    events = _end_events(state)
    assert len(events) == 1
    payload = events[0].get("payload") or events[0]
    assert payload["trigger"] == "completed"
    assert payload["outcome"] == "done"
    assert payload["reason"] == ""
    assert payload["on_finish"] == "end"
    assert payload["result_files"] == ["report.txt"]


def test_the_event_carries_the_reason_of_a_failed_end(tmp_path: Path) -> None:
    state, hook = _hook(tmp_path, _policy(tmp_path, "out/report.txt"))
    _run_hook(hook, _trigger_context("completed"))
    events = _end_events(state)
    assert len(events) == 1
    payload = events[0].get("payload") or events[0]
    assert payload["trigger"] == "completed"
    assert payload["outcome"] == "failed"
    assert payload["reason"].startswith("result_missing")


def test_the_event_carries_the_trigger_of_a_failed_end(tmp_path: Path) -> None:
    _write_file(tmp_path / "report.txt", "done")
    state, hook = _hook(tmp_path, _policy(tmp_path, "report.txt"))
    _run_hook(hook, _trigger_context("needs_human"))
    events = _end_events(state)
    assert len(events) == 1
    payload = events[0].get("payload") or events[0]
    assert payload["trigger"] == "needs_human"
    assert payload["outcome"] == "failed"
    assert payload["reason"] == "needs_human"


def test_ask_writes_no_finished_without_asking_event(tmp_path: Path) -> None:
    """A run that asks a person is not a run that finished without asking."""
    state, hook = _hook(tmp_path, FinishPolicy(mode="ask"))
    assert asyncio.run(_expect_an_approval(state, hook, _trigger_context("completed")))
    assert _end_events(state) == []


# ---------------------------------------------------------------------------
# The retry rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reason", list(END_REASONS))
def test_an_end_reason_is_never_retryable(reason: str) -> None:
    assert _classify_failure_cause(reason) is None
    assert _is_retryable_cause(reason) is False


@pytest.mark.parametrize("reason", list(END_REASONS))
def test_an_end_reason_with_a_file_name_is_never_retryable(reason: str) -> None:
    """A file name that LOOKS like a provider rate limit must not retry."""
    text = f"{reason}: rate_limit_429.json"
    assert _classify_failure_cause(text) is None
    assert _is_retryable_cause(text) is False
    assert _is_end_reason(text) is True


def test_a_provider_limit_is_still_retryable() -> None:
    """A real provider limit keeps its retry: nothing about it changed."""
    assert _classify_failure_cause("provider_rate_limit") is not None
    assert _is_retryable_cause("provider_rate_limit") is True
    assert _classify_failure_cause("429 rate limit") is not None


def test_a_rate_limited_end_reason_is_not_quota() -> None:
    """The end reason wins over the quota patterns, like every other check."""
    assert _classify_failure_cause("result_missing: rate_limit_429.json") is None


def test_the_queue_store_refuses_to_requeue_an_end_reason(tmp_path: Path) -> None:
    """No successor entry is created for an end reason."""
    store = QueueStore(tmp_path / "runs")
    entry = store.create(_body(tmp_path))
    store.mark_failed(entry.queue_id, "result_missing: rate_limit_429.json")
    with pytest.raises(ValueError):
        store.requeue(entry.queue_id, "result_missing: rate_limit_429.json")
    # No successor exists: the entry is still the only one.
    assert len(store.list()) == 1


def test_the_queue_store_still_requeues_a_provider_limit(tmp_path: Path) -> None:
    """A real provider limit still gets its successor."""
    store = QueueStore(tmp_path / "runs")
    entry = store.create(_body(tmp_path))
    store.mark_failed(entry.queue_id, "provider_rate_limit")
    successor = store.requeue(entry.queue_id, "provider_rate_limit")
    assert successor is not None
    assert len(store.list()) == 2


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def test_the_values_survive_a_requeue(tmp_path: Path) -> None:
    store = QueueStore(tmp_path / "runs")
    entry = store.create(_body(tmp_path, on_finish="end", result_files=["out/report.json"]))
    store.mark_failed(entry.queue_id, "provider_rate_limit")
    successor = store.requeue(entry.queue_id, "provider_rate_limit")
    assert successor is not None
    assert successor.on_finish == "end"
    assert list(successor.result_files) == ["out/report.json"]


def test_the_values_survive_a_restart_between_enqueue_and_launch(tmp_path: Path) -> None:
    """A fresh store over the same runs root reads the same values.

    This is what a restart of the harness between the enqueue and the launch
    looks like: a new process reads the durable queue entry.
    """
    runs_root = tmp_path / "runs"
    store = QueueStore(runs_root)
    entry = store.create(_body(tmp_path, on_finish="end", result_files=["out/report.json"]))
    # A brand new store object over the same root: the harness restarted.
    restarted = QueueStore(runs_root)
    reloaded = restarted.get(entry.queue_id)
    assert reloaded is not None
    assert reloaded.on_finish == "end"
    assert list(reloaded.result_files) == ["out/report.json"]
    policy = finish_policy_from_entry(reloaded)
    assert policy.is_end is True
    assert policy.result_files == ("out/report.json",)


def test_an_old_queue_entry_without_the_fields_behaves_as_before(tmp_path: Path) -> None:
    """An entry written before the fields existed reads back as "ask"."""
    runs_root = tmp_path / "runs"
    store = QueueStore(runs_root)
    entry = store.create(_body(tmp_path))
    # Rewrite the stored entry the way an OLD harness would have: no
    # on_finish, no result_files.
    path = runs_root / "queue" / f"{entry.queue_id}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("on_finish", None)
    data.pop("result_files", None)
    path.write_text(json.dumps(data), encoding="utf-8")

    reloaded = QueueStore(runs_root).get(entry.queue_id)
    assert reloaded is not None
    assert reloaded.on_finish == "ask"
    assert list(reloaded.result_files) == []
    policy = finish_policy_from_entry(reloaded)
    assert policy.is_end is False
    assert policy.summary() == "on_finish=ask"


def test_an_old_entry_does_not_end_without_asking(tmp_path: Path) -> None:
    """An old entry never produces the end behavior."""
    state, hook = _hook(tmp_path, finish_policy_from_entry(_OldEntry()))
    assert asyncio.run(_expect_an_approval(state, hook, _trigger_context("completed")))
    assert _end_events(state) == []


class _OldEntry:
    """An entry written before the fields existed."""

    on_finish = "ask"
    result_files: list[str] = []


# ---------------------------------------------------------------------------
# The one short line
# ---------------------------------------------------------------------------


def test_the_queue_entry_shows_the_finish_policy(tmp_path: Path) -> None:
    store = QueueStore(tmp_path / "runs")
    entry = store.create(_body(tmp_path, on_finish="end", result_files=["out/report.json"]))
    data = entry.to_dict()
    assert data["finish_policy"] == "on_finish=end result_files=out/report.json"


def test_the_queue_entry_shows_ask_for_an_ordinary_entry(tmp_path: Path) -> None:
    store = QueueStore(tmp_path / "runs")
    entry = store.create(_body(tmp_path))
    assert entry.to_dict()["finish_policy"] == "on_finish=ask"


def test_the_run_row_and_the_snapshot_show_the_same_line() -> None:
    """The owner record is a PLAIN DICT, not a dataclass.

    The queue entry is a ``QueueEntry`` dataclass, but the durable owner
    record and the run snapshot source are dicts.  A reader that only knew
    about dataclasses would read every dict as "ask", and the run row and
    the web run view would silently say "ask" for a run that was told to
    end.  All three surfaces must say the SAME line.
    """
    from lh_harness.supervisor.service import _finish_policy_line
    from lh_harness.webapi.snapshot import _safe_finish_policy

    owner = {"on_finish": "end", "result_files": ["out/report.json"]}
    expected = "on_finish=end result_files=out/report.json"
    assert _finish_policy_line(owner) == expected
    assert _safe_finish_policy(owner) == expected
    # The queue entry says the same thing.
    assert QueueEntry(
        queue_id="q-1",
        name="n",
        task="t",
        workspace="w",
        trio="kimi",
        requested_by="r",
        max_rounds=25,
        priority=0,
        on_finish="end",
        result_files=["out/report.json"],
    ).to_dict()["finish_policy"] == expected


def test_a_run_record_without_the_fields_shows_no_line() -> None:
    """A run written before the fields existed carries no line at all."""
    from lh_harness.supervisor.service import _finish_policy_line
    from lh_harness.webapi.snapshot import _safe_finish_policy

    owner = {"agent": "codex", "run_id": "r-1"}
    assert _finish_policy_line(owner) is None
    assert _safe_finish_policy(owner) is None


def test_the_run_snapshot_projects_the_line_from_the_owner_record() -> None:
    """The snapshot BUILDS the line from the owner record's own fields.

    The durable owner record carries ``on_finish``/``result_files``, not a
    pre-built line, so the snapshot has to build it.  A projection that
    looked for a ``finish_policy`` key in the owner record would find
    nothing and the web run view would silently say nothing at all.
    """
    from lh_harness.webapi.snapshot import _provenance

    owner = {"on_finish": "end", "result_files": ["out/report.json"]}
    provenance = _provenance(owner)
    assert provenance["finish_policy"] == "on_finish=end result_files=out/report.json"
    # A run written before the fields existed carries no line.
    assert "finish_policy" not in _provenance({"agent": "codex"})


def test_an_unreadable_policy_reads_back_as_ask() -> None:
    """A promise that cannot be read must not end a run without asking.

    A malformed ``on_finish`` value reads back as the default "ask" policy --
    the safe direction.  A malformed ``result_files`` list keeps the mode
    (the mode is what was promised) but yields NO files, which the result
    check then rejects as ``result_missing``; the run never ends "done"
    on a promise it could not read.
    """
    from lh_harness.on_finish import finish_policy_from_entry

    assert finish_policy_from_entry({"on_finish": "END", "result_files": ["a"]}).is_end is False
    assert finish_policy_from_entry({"on_finish": "end", "result_files": "a"}).result_files == ()
    assert finish_policy_from_entry({}).is_end is False


# ---------------------------------------------------------------------------
# The queue entry and the run report agree
# ---------------------------------------------------------------------------


def test_the_report_and_the_queue_entry_agree_on_a_failed_end(tmp_path: Path) -> None:
    """The run report's reason is the queue entry's reason."""
    from lh_harness.manager import _end_reason_word, _final_report

    report = _final_report(
        task="do the thing",
        rounds=[],
        completion_satisfied=False,
        abort_reason="result_missing: out/report.txt",
        last_plan="",
        task_state="",
        task_contract="",
        max_rounds=3,
        elapsed_seconds=1.0,
        failure_reason="result_missing: out/report.txt",
    )
    assert report["status"] == "failed"
    assert report["abort_reason"] == "result_missing: out/report.txt"
    assert _end_reason_word(report["abort_reason"]) == "result_missing"


@pytest.mark.parametrize("reason", list(END_REASONS))
def test_every_end_reason_makes_the_report_failed(reason: str) -> None:
    from lh_harness.manager import _final_report

    report = _final_report(
        task="do the thing",
        rounds=[],
        completion_satisfied=False,
        abort_reason=reason,
        last_plan="",
        task_state="",
        task_contract="",
        max_rounds=3,
        elapsed_seconds=1.0,
        failure_reason=reason,
    )
    assert report["status"] == "failed"


def test_a_successful_end_makes_the_report_complete() -> None:
    from lh_harness.manager import _final_report

    report = _final_report(
        task="do the thing",
        rounds=[],
        completion_satisfied=True,
        abort_reason="",
        last_plan="",
        task_state="",
        task_contract="",
        max_rounds=3,
        elapsed_seconds=1.0,
    )
    assert report["status"] == "complete"


def test_an_ordinary_failure_still_reports_incomplete() -> None:
    """Nothing outside the six end reasons changed its status."""
    from lh_harness.manager import _final_report

    report = _final_report(
        task="do the thing",
        rounds=[],
        completion_satisfied=False,
        abort_reason="human_abort",
        last_plan="",
        task_state="",
        task_contract="",
        max_rounds=3,
        elapsed_seconds=1.0,
    )
    assert report["status"] == "incomplete"


# ---------------------------------------------------------------------------
# The manager consumes the gate's end decision
# ---------------------------------------------------------------------------


def test_the_manager_turns_a_failed_end_decision_into_a_failure(tmp_path: Path) -> None:
    """The gate's decision reaches the manager's abort/failure reason."""
    from lh_harness.manager import _GateContext, _human_gate

    decision = {
        "action": "stop",
        "instructions": "",
        "extra_rounds": 0,
        "reason": "result_missing: out/report.txt",
        "finished_without_asking": True,
        "end_outcome": "failed",
        "end_reason": "result_missing: out/report.txt",
        "failure_reason": "result_missing: out/report.txt",
    }

    async def _hook(_context: dict[str, Any]) -> dict[str, Any]:
        return decision

    ctx = _GateContext(
        human_hook=_hook,
        task="do the thing",
        rounds=[],
        log_dir=tmp_path / "logs",
        config=_Config(),
        events_path=tmp_path / "logs" / "events.jsonl",
        round_budget=3,
    )
    result = asyncio.run(_human_gate(ctx, "completed", 1, "state"))
    assert result is True
    assert ctx.abort_reason == "result_missing: out/report.txt"
    assert ctx.failure_reason == "result_missing: out/report.txt"
    assert ctx.completion_satisfied is False


def test_the_manager_turns_a_successful_end_decision_into_a_done(tmp_path: Path) -> None:
    """A successful end leaves the run complete, not failed."""
    from lh_harness.manager import _GateContext, _human_gate

    decision = {
        "action": "stop",
        "instructions": "",
        "extra_rounds": 0,
        "reason": "",
        "finished_without_asking": True,
        "end_outcome": "done",
        "end_reason": "",
    }

    async def _hook(_context: dict[str, Any]) -> dict[str, Any]:
        return decision

    ctx = _GateContext(
        human_hook=_hook,
        task="do the thing",
        rounds=[],
        log_dir=tmp_path / "logs",
        config=_Config(),
        events_path=tmp_path / "logs" / "events.jsonl",
        round_budget=3,
        completion_satisfied=True,
    )
    result = asyncio.run(_human_gate(ctx, "completed", 1, "state"))
    assert result is True
    assert ctx.abort_reason == ""
    assert ctx.failure_reason == ""
    assert ctx.completion_satisfied is True


class _Config:
    """The few config fields the gate reads."""

    max_total_episodes = 1
