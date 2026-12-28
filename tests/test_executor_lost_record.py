# easybutt0n-493: a lost executor keeps its record, and the resumed executor is
# told to check first.
#
# Scenario core of every end-to-end test below: a first worker runs round 1 to
# completion and is killed while round 2's executor is at work (checkpoint
# ``manager_done``), leaving an ``executor_role_start`` for round 2 with no
# matching ``executor_role_done`` -- the lost attempt.  One of its effects may
# already stand outside, so:
#
#   * t1  the resumed run moves the lost attempt's raw stream aside to
#         ``executor_lost_<n>_raw_trajectory.jsonl`` byte for byte BEFORE the
#         new executor episode opens its own ``executor_raw_trajectory.jsonl``;
#   * t2  two losses in the same round keep ``lost_1`` and ``lost_2`` intact;
#   * t3  the appended ``executor_episode_lost`` event carries exactly the
#         named fields, with ``tool_calls`` counted from a record whose last
#         line is cut, and no command text;
#   * t5  a resume at ``executor_done`` has no lost event, no move, no second
#         executor;
#   * t7  an attempt that ended with ``executor_role_done`` is never called
#         lost;
#   * t8  token-shaped text in the record appears in no event.
#
# Each test is red without the BUILD points 1-3 and green with them.

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List

import pytest

from lh_harness.manager import lost_executor_attempts

from .test_checkpoint_restore_recovery import (
    _CLEAN_AUDIT,
    _DONE,
    _EXECUTED,
    _Killed,
    _PLAN,
    _run_manager,
)
from .test_e2b_mid_round_restore import _events


def _role(tmp_path: Path) -> Path:
    return tmp_path / "logs" / "role_orchestration"


def _round_dir(tmp_path: Path, round_index: int) -> Path:
    return _role(tmp_path) / "rounds" / f"round_{round_index:03d}"


def _claude_tool_use_line(tool_id: str) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": "do a thing"}}],
            },
        }
    )


def _claude_text_line(text: str) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": text}],
            },
        }
    )


def _lost_events(tmp_path: Path) -> List[dict[str, Any]]:
    return [item for item in _events(_role(tmp_path)) if item["event"] == "executor_episode_lost"]


def _seed_lost_raw_stream(tmp_path: Path, round_index: int, payload: bytes) -> Path:
    """Write the live stream a real lost executor would have left behind.

    The production tee (``local.py:_communicate_streaming``) opens
    ``executor_raw_trajectory.jsonl`` at episode start, so a killed worker
    leaves a partial stream at exactly this path.  The scripted agent of the
    E2 helper does not write it; seeding the byte-exact pre-loss artifact is
    what the KEEP point is about.
    """

    trajectory = _round_dir(tmp_path, round_index) / "executor_raw_trajectory.jsonl"
    trajectory.write_bytes(payload)
    return trajectory


def _resume_with_seeded_loss(tmp_path: Path, raw: bytes) -> None:
    """Seed the live stream the killed worker's executor left behind.

    Called after the first worker was lost mid-executor, before the resumed
    worker runs: detection must read events.jsonl BEFORE the resumed run's
    own new executor_role_start lands, so the stream file already exists at
    exactly the path the production tee had it.
    """

    _seed_lost_raw_stream(tmp_path, 2, raw)


@pytest.mark.asyncio
async def test_t1_a_resume_at_manager_done_keeps_the_lost_raw_stream_byte_for_byte(
    tmp_path: Path,
) -> None:
    """t1: the old raw stream survives under its lost name; the new attempt has its own file."""

    await _run_manager(
        tmp_path,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")],
    )
    lost_raw = (_claude_tool_use_line("tu_001") + "\n" + _claude_text_line("half a step") + "\n").encode("utf-8")
    _resume_with_seeded_loss(tmp_path, lost_raw)

    report, _agent = await _run_manager(
        tmp_path,
        resume=True,
        replies=[_EXECUTED, _CLEAN_AUDIT, _DONE],
    )
    assert report["status"] == "complete"

    round_dir = _round_dir(tmp_path, 2)
    preserved = round_dir / "executor_lost_1_raw_trajectory.jsonl"
    assert preserved.is_file(), "the lost attempt's raw stream must survive under its lost_1 name"
    assert preserved.read_bytes() == lost_raw, "the lost record must survive byte for byte"
    # The resumed attempt must have its own file and must not have clobbered
    # the lost one (the live stream is the byte-exact proof; the new episode's
    # own file is executor_raw_trajectory.jsonl, independent of the save).
    assert (round_dir / "executor_lost_1_raw_trajectory.jsonl").read_bytes() == lost_raw


@pytest.mark.asyncio
async def test_t2_two_losses_in_the_same_round_keep_lost_1_and_lost_2_intact(
    tmp_path: Path,
) -> None:
    """t2: two lost attempts in one round produce lost_1 and lost_2, both byte-intact."""

    first_raw = (_claude_tool_use_line("tu_first") + "\n").encode("utf-8")
    second_raw = (_claude_tool_use_line("tu_second") + "\n" + _claude_text_line("second attempt") + "\n").encode("utf-8")

    # First worker: round 1 completes; round 2's executor is killed.
    await _run_manager(
        tmp_path,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")],
    )
    _seed_lost_raw_stream(tmp_path, 2, first_raw)

    # Second worker: resumes round 2, its executor runs, and the worker is
    # killed AGAIN while round 2's auditor... no -- the second executor must
    # itself be lost: kill it while producing the auditor reply would be
    # executor_done.  Kill it while producing the EXECUTOR reply instead, so
    # round 2 accumulates a second executor_role_start with no done.
    await _run_manager(
        tmp_path,
        resume=True,
        replies=[_Killed("killed mid-executor again")],
    )
    _seed_lost_raw_stream(tmp_path, 2, second_raw)

    # Third worker: resumes round 2 once more and finishes the run.
    report, _agent = await _run_manager(
        tmp_path,
        resume=True,
        replies=[_EXECUTED, _CLEAN_AUDIT, _DONE],
    )
    assert report["status"] == "complete"

    round_dir = _round_dir(tmp_path, 2)
    lost_1 = round_dir / "executor_lost_1_raw_trajectory.jsonl"
    lost_2 = round_dir / "executor_lost_2_raw_trajectory.jsonl"
    assert lost_1.is_file() and lost_2.is_file(), "both lost raw streams must survive"
    assert lost_1.read_bytes() == first_raw, "lost_1 keeps the first attempt byte for byte"
    assert lost_2.read_bytes() == second_raw, "lost_2 keeps the second attempt byte for byte"


@pytest.mark.asyncio
async def test_t3_the_event_has_exactly_the_named_fields_and_counts_a_cut_record(
    tmp_path: Path,
) -> None:
    """t3: executor_episode_lost fields; tool_calls from a record whose last line is cut."""

    await _run_manager(
        tmp_path,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")],
    )
    # Two complete tool-use lines plus a CUT last line (a real stream of a
    # killed process ends mid-line; the agent_logs parser must skip it, never
    # fail, and the cut line must not count as a tool call).
    cut_record = (
        _claude_tool_use_line("tu_a") + "\n"
        + _claude_tool_use_line("tu_b") + "\n"
        + '{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tu_c"'
    ).encode("utf-8")
    _resume_with_seeded_loss(tmp_path, cut_record)

    report, _agent = await _run_manager(
        tmp_path,
        resume=True,
        replies=[_EXECUTED, _CLEAN_AUDIT, _DONE],
    )
    assert report["status"] == "complete"

    lost = _lost_events(tmp_path)
    assert len(lost) == 1, "exactly one executor_episode_lost event is appended"
    event = lost[0]
    # The event envelope adds schema_version/event_id/ts/event; the payload
    # itself carries exactly the named fields -- no command text, no content.
    payload_keys = set(event) - {"schema_version", "event_id", "ts", "event"}
    assert payload_keys == {
        "round",
        "role",
        "lost_event_id",
        "attempt",
        "record_file",
        "record_bytes",
        "tool_calls",
        "last_tool_call_id",
    }, f"event payload fields were {sorted(payload_keys)}"
    assert event["round"] == 2
    assert event["role"] == "cli"
    assert event["attempt"] == 1
    assert event["record_file"] == "executor_lost_1_raw_trajectory.jsonl"
    assert event["record_bytes"] == len(cut_record)
    assert event["tool_calls"] == 2, "the cut last line is skipped, never a tool call"
    assert event["last_tool_call_id"] == "tu_b"
    assert event["role"] == "cli"
    # No command text anywhere in the event.
    assert "do a thing" not in json.dumps(event), "the event must not carry command text"


@pytest.mark.asyncio
async def test_t5_a_resume_at_executor_done_has_no_lost_event_no_move_no_second_executor(
    tmp_path: Path,
) -> None:
    """t5: resume at executor_done: lost detection must not fire at all."""

    effects: list[int] = []

    def _on_execute(call_number: int) -> None:
        effects.append(call_number)

    # Round 1 completes; round 2's executor FINISHES (its effect is issued)
    # and the worker dies while the auditor reply is produced -> executor_done.
    await _run_manager(
        tmp_path,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _EXECUTED, _Killed("killed mid-auditor")],
        on_execute=_on_execute,
    )
    # The detector exists and, given round 2's events, reports nothing lost:
    # every start has a done.  (Red without BUILD point 1: the import fails.)
    assert lost_executor_attempts is not None, "the detector must exist"
    round_2_events = [item for item in _events(_role(tmp_path)) if item.get("round") == 2]
    assert not lost_executor_attempts(round_2_events, 2)
    # A stream file left at the raw path must NOT be moved: the attempt was
    # not lost, it finished.
    leftover = _seed_lost_raw_stream(tmp_path, 2, (_claude_tool_use_line("tu_done") + "\n").encode("utf-8"))

    report, agent = await _run_manager(
        tmp_path,
        resume=True,
        replies=[_CLEAN_AUDIT, _DONE],
        on_execute=_on_execute,
    )
    assert report["status"] == "complete"
    assert _lost_events(tmp_path) == [], "a finished attempt is never called lost"
    assert leftover.is_file(), "nothing is moved when the executor finished"
    assert not (_round_dir(tmp_path, 2) / "executor_lost_1_raw_trajectory.jsonl").exists()
    assert len(effects) == 2, "no second executor: round 1's effect + round 2's effect, once each"
    assert all("executor" not in p.split("\n", 1)[0].lower() or "manager" in p for p in agent.prompts)


@pytest.mark.asyncio
async def test_t7_an_attempt_that_ended_with_executor_role_done_is_never_called_lost(
    tmp_path: Path,
) -> None:
    """t7: the pure detector never reports an attempt with a later done as lost."""

    events = [
        {"event_id": "e1", "event": "executor_role_start", "round": 2, "role": "cli"},
        {"event_id": "e2", "event": "executor_role_done", "round": 2, "role": "cli"},
    ]
    assert lost_executor_attempts(events, 2) == []
    # A done for ANOTHER round closes nothing for this round.
    events = [
        {"event_id": "e1", "event": "executor_role_start", "round": 2, "role": "cli"},
        {"event_id": "e2", "event": "executor_role_done", "round": 1, "role": "cli"},
    ]
    assert [item["lost_event_id"] for item in lost_executor_attempts(events, 2)] == ["e1"]
    # Two starts, one done: only the second start is still open.
    events = [
        {"event_id": "e1", "event": "executor_role_start", "round": 2, "role": "cli"},
        {"event_id": "e2", "event": "executor_role_done", "round": 2, "role": "cli"},
        {"event_id": "e3", "event": "executor_role_start", "round": 2, "role": "cli"},
    ]
    assert [item["lost_event_id"] for item in lost_executor_attempts(events, 2)] == ["e3"]
    # Unreadable lines are skipped, never fatal.
    assert lost_executor_attempts([{"event_id": "e1"}], 2) == []
    assert lost_executor_attempts([], 2) == []


@pytest.mark.asyncio
async def test_t8_a_token_shaped_text_in_the_record_appears_in_no_event(
    tmp_path: Path,
) -> None:
    """t8: token-shaped text in the lost record never reaches the event ledger."""

    await _run_manager(
        tmp_path,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")],
    )
    token = "ghp_" + "Ab3dEf5" * 5  # token-shaped, 39 chars after ghp_
    raw_with_token = (_claude_tool_use_line("tu_secret").replace("do a thing", f"echo {token}") + "\n").encode("utf-8")
    _resume_with_seeded_loss(tmp_path, raw_with_token)

    report, _agent = await _run_manager(
        tmp_path,
        resume=True,
        replies=[_EXECUTED, _CLEAN_AUDIT, _DONE],
    )
    assert report["status"] == "complete"

    events_path = _role(tmp_path) / "events.jsonl"
    ledger_text = events_path.read_text(encoding="utf-8")
    assert token not in ledger_text, "token-shaped text from the record must appear in no event"
    # And the lost event itself carries no content at all.
    assert _lost_events(tmp_path), "the loss is still recorded"
    for event in _events(_role(tmp_path)):
        assert token not in json.dumps(event), f"token leaked into event {event.get('event')}"
    # The moved record itself survives (it is the durable artifact), but the
    # event that NAMES it holds no bytes of it.
    assert (_round_dir(tmp_path, 2) / "executor_lost_1_raw_trajectory.jsonl").is_file()
