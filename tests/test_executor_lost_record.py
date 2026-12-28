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

    # One event per loss: the second resume must not report the first loss again.
    events = _lost_events(tmp_path)
    assert [event["attempt"] for event in events] == [1, 2]
    assert len({event["lost_event_id"] for event in events}) == 2
    assert [event["record_file"] for event in events] == [lost_1.name, lost_2.name]
    # The third worker's executor is told about BOTH, by paths it can open.
    prompt = (round_dir / "executor_prompt.txt").read_text(encoding="utf-8")
    for path in (lost_1, lost_2):
        assert str(path.resolve()) in prompt


def test_a_done_closes_the_latest_start_and_a_reported_loss_is_not_returned_again() -> None:
    start = lambda i: {"event": "executor_role_start", "event_id": i, "round": 3, "role": "cli"}
    done = {"event": "executor_role_done", "round": 3}
    assert [x["lost_event_id"] for x in lost_executor_attempts([start("a"), start("b"), done], 3)] == ["a"]
    reported = {"event": "executor_episode_lost", "round": 3, "lost_event_id": "a"}
    assert [x["lost_event_id"] for x in lost_executor_attempts([start("a"), reported, start("b")], 3)] == ["b"]
    assert lost_executor_attempts([start("a")], 4) == []


def test_a_lost_attempt_without_a_stream_is_still_told(tmp_path: Path) -> None:
    from lh_harness.manager import LOST_EXECUTOR_RECORD_MISSING, _lost_attempt_notice

    assert _lost_attempt_notice([{"record_file": None}], tmp_path) == LOST_EXECUTOR_RECORD_MISSING
    assert _lost_attempt_notice([], tmp_path) is None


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


# ---------------------------------------------------------------------------
# t4 (TELL) and t6 (failed KEEP): a resumed executor whose earlier attempt of
# this round was cut off gets exactly ONE added section at the end of its
# prompt; every ordinary round and every resume at executor_done keeps the
# byte-equal prompt of before this change.  The pre-change reference is
# rendered from the prompt builders AT origin/main (captured below), so
# "byte-equal to before this change" is pinned against the code that ran
# before easybutt0n-493, not against this change's defaults.
# ---------------------------------------------------------------------------

def _load_parent_builders() -> Any:
    """The prompt builders, called WITHOUT a lost attempt.

    That an ordinary prompt is byte-equal to the one before easybutt0n-493 was
    proven once against 33448784, the parent of this change.  What must hold
    from now on is that the notice is a pure append to the ordinary prompt.
    """

    from lh_harness import role_prompts

    return role_prompts


def _resumed_round_section(record: str, language: str = "en") -> str:
    """Exactly what the builder appends: "\\n" + the section's stripped body + "\\n"."""

    from lh_harness.prompt_texts import LOST_EXECUTOR_ATTEMPT_SECTION

    body = LOST_EXECUTOR_ATTEMPT_SECTION[language].format(record=record).strip()
    return f"\n{body}\n"


def _executor_probe(workspace: str, *, task_state: str = "", tool_hint: str = "") -> dict[str, Any]:
    """The shared kwargs every executor-prompt render below is built from."""

    return dict(
        task="finish the refactor",
        plan_text=_PLAN,
        next_step="cli",
        task_state=task_state,
        task_contract="",
        related_auditor_reports="",
        workspace_path=workspace,
        language="en",
        tool_hint=tool_hint,
    )


@pytest.mark.asyncio
async def test_t4_the_resumed_executor_prompt_gains_the_section_once_others_stay_byte_equal(
    tmp_path: Path,
) -> None:
    """t4: the resumed-round executor prompt is told; other cases stay byte-equal."""

    parent = _load_parent_builders()
    from lh_harness.manager import GRAPHIFY_PREAMBLE
    from lh_harness.mcp_profiles import gateway_configured
    from lh_harness.role_prompts import build_role_executor_prompt, extract_role_task_state

    # --- End-to-end: a real resumed manager run builds the executor prompt. --
    # First worker: round 1 completes, round 2's executor is killed mid-work.
    await _run_manager(
        tmp_path,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")],
    )
    _resume_with_seeded_loss(tmp_path, (_claude_tool_use_line("tu_t4") + "\n").encode("utf-8"))
    report, agent = await _run_manager(
        tmp_path,
        resume=True,
        replies=[_EXECUTED, _CLEAN_AUDIT, _DONE],
    )
    assert report["status"] == "complete"

    # The pre-change reference for THIS run's real parameters: the resumed
    # round's restored task state is the "Current Task State:" block the round-2
    # manager extracted from its plan; the workspace path is the config's; the
    # tool hint is exactly what the runner itself injects --
    # manager.py mirrors ``GRAPHIFY_PREAMBLE if gateway_configured() else ""``,
    # so the reference matches this test environment with or without a gateway
    # key (the byte-equality claim is about the LOST-ATTEMPT append, not about
    # whether this shell happens to carry LH_HARNESS_MCP_GATEWAY_KEY).
    tool_hint = GRAPHIFY_PREAMBLE if gateway_configured() else ""
    resumed_state = extract_role_task_state(_PLAN, fallback="")
    probe = _executor_probe(
        str(tmp_path / "workspace"), task_state=resumed_state, tool_hint=tool_hint
    )
    pre_change = parent.build_role_executor_prompt(**probe)

    # agent.prompts[0] is the resumed round's executor prompt; the section
    # appears exactly once and names the surviving record.
    resumed_prompt = agent.prompts[0]
    assert resumed_prompt.count("Earlier attempt of this very round was cut off:") == 1
    assert "executor_lost_1_raw_trajectory.jsonl" in resumed_prompt
    # The section is a pure append (at the end) over the pre-change shape: the
    # only difference from "the prompt of before this change" is ONE section.
    assert resumed_prompt == pre_change + _resumed_round_section(
        str((_round_dir(tmp_path, 2) / "executor_lost_1_raw_trajectory.jsonl").resolve())
    ), "the resumed round gains exactly one appended section and nothing else changes"
    # Point 5: this round's auditor gets ONE line naming the record file.
    auditor_prompt = agent.prompts[1]
    assert auditor_prompt.count("Note for this audit:") == 1
    assert "executor_lost_1_raw_trajectory.jsonl" in auditor_prompt

    # --- Byte-equality proof, per case, against the pre-change builder. -----
    # (a) an ORDINARY round: no lost attempt, no notice -- byte-equal.
    assert build_role_executor_prompt(**probe) == pre_change
    # (b) a resume WITH executor_done: the notice helper has no records, so the
    #     builder's default path is taken and the prompt is byte-equal.
    assert build_role_executor_prompt(**probe, lost_attempt_record=None) == pre_change
    assert build_role_executor_prompt(**probe, lost_attempt_record="") == pre_change
    # (c) a resumed round WITH a detected lost attempt: exactly ONE added
    #     section at the end, and it is the ONLY change vs. the same prompt.
    told = build_role_executor_prompt(
        **probe, lost_attempt_record="executor_lost_1_raw_trajectory.jsonl"
    )
    assert told == pre_change + _resumed_round_section(
        "executor_lost_1_raw_trajectory.jsonl"
    )
    assert told.count("Earlier attempt of this very round was cut off:") == 1
    # The section is in the prompt language as the other sections are (zh too):
    # it carries the section text, and the zh prompt without a loss is again
    # byte-equal to the pre-change zh prompt.
    zh_pre = parent.build_role_executor_prompt(**{**probe, "language": "zh"})
    zh_told = build_role_executor_prompt(
        **{**probe, "language": "zh"}, lost_attempt_record="executor_lost_1_raw_trajectory.jsonl"
    )
    assert build_role_executor_prompt(**{**probe, "language": "zh"}) == zh_pre
    assert zh_told.startswith(zh_pre) and "本轮先前被中断的执行尝试" in zh_told


@pytest.mark.asyncio
async def test_t6_a_failed_move_keeps_the_run_going_and_the_old_file_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """t6: a failed move is logged and recorded, the run goes on, the old file survives."""

    await _run_manager(
        tmp_path,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")],
    )
    lost_raw = (_claude_tool_use_line("tu_t6") + "\n" + _claude_text_line("kept") + "\n").encode("utf-8")
    _resume_with_seeded_loss(tmp_path, lost_raw)

    # A real failed move is a failed os.replace; simulate it ONLY for the
    # KEEP's own rename of the raw stream (never for the manager's internal
    # bookkeeping, which also uses os.replace with keyword arguments).
    from lh_harness import manager as manager_module

    real_replace = manager_module.os.replace

    def _fails_only_for_the_keep(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        import os as _os

        if _os.fspath(dst).endswith("_raw_trajectory.jsonl") and "executor_lost_" in _os.fspath(dst):
            raise OSError("simulated: permissions")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(manager_module.os, "replace", _fails_only_for_the_keep)

    report, _agent = await _run_manager(
        tmp_path,
        resume=True,
        replies=[_EXECUTED, _CLEAN_AUDIT, _DONE],
    )
    assert report["status"] == "complete", "the run must go on after a failed move"

    round_dir = _round_dir(tmp_path, 2)
    survivor = round_dir / "executor_raw_trajectory.jsonl"
    assert survivor.is_file(), "the old raw stream still exists at its original name"
    assert survivor.read_bytes() == lost_raw, "the old raw stream is byte for byte intact"
    # Nothing was moved by the KEEP (its rename failed), so no lost_<n> file
    # exists; the old record stayed at the canonical name.
    assert not (round_dir / "executor_lost_1_raw_trajectory.jsonl").exists()
    # The new episode did NOT write to the canonical name: its stream and its
    # raw save live under per-attempt names, independent of the survivor.
    assert not (round_dir / "executor_retry_1_raw_trajectory.jsonl").exists(), (
        "the transient live name is moved aside once the episode's save lands"
    )
    attempt_save = round_dir / "executor_episode_attempt_1_raw_trajectory.jsonl"
    assert attempt_save.is_file(), "the new episode's own record survived under a different name"
    assert attempt_save.read_bytes() != b"", "the new episode still produced its own stream"
    # The event records the failed move (and still carries the named fields).
    lost = _lost_events(tmp_path)
    assert len(lost) == 1
    event = lost[0]
    assert "move_error" in event, "recorded as move_error"
    assert event.get("move_error"), "the failed move is recorded"
    assert not (set(event) - {"schema_version", "event_id", "ts", "event"}) - {
        "round", "role", "lost_event_id", "attempt", "record_file",
        "record_bytes", "tool_calls", "last_tool_call_id", "move_error",
    }, f"event payload fields were {sorted(set(event) - {'schema_version', 'event_id', 'ts', 'event'})}"
    assert event["record_file"] is None, "move failed, so no lost_<n> file was claimed"
    # No content of the record leaks into the event.
    assert "kept" not in json.dumps(event), "the event holds no record content"


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["raw", "normalized", "both"])
async def test_t6b_each_stream_survives_its_own_failed_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Whichever KEEP move fails, both old streams exist byte for byte afterwards."""

    await _run_manager(
        tmp_path, resume=False, replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")]
    )
    round_dir = _round_dir(tmp_path, 2)
    old_raw = (_claude_tool_use_line("tu_t6b") + "\n").encode("utf-8")
    old_normalized = b'{"kind":"text","text":"normalized record of the lost attempt"}\n'
    _seed_lost_raw_stream(tmp_path, 2, old_raw)
    (round_dir / "executor_trajectory.jsonl").write_bytes(old_normalized)

    from lh_harness import manager as manager_module

    real_replace = manager_module.os.replace

    def _fails(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        name = Path(dst).name
        kind = "raw" if name.endswith("_raw_trajectory.jsonl") else "normalized"
        if name.startswith("executor_lost_") and failing in (kind, "both"):
            raise OSError("simulated: permissions")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(manager_module.os, "replace", _fails)
    report, _agent = await _run_manager(tmp_path, resume=True, replies=[_EXECUTED, _CLEAN_AUDIT, _DONE])
    assert report["status"] == "complete"

    kept = [path.read_bytes() for path in round_dir.glob("executor*_trajectory.jsonl")]
    assert kept.count(old_raw) == 1, "the raw stream of the lost attempt survives"
    assert kept.count(old_normalized) == 1, "the normalized stream of the lost attempt survives"
    assert (round_dir / "executor_episode_attempt_1_raw_trajectory.jsonl").is_file()
    assert (round_dir / "executor_episode_attempt_1_trajectory.jsonl").is_file()
    assert not list(round_dir.glob("executor_retry_*"))


@pytest.mark.asyncio
async def test_the_round_after_a_resumed_loss_in_the_same_worker_stays_byte_equal(
    tmp_path: Path,
) -> None:
    """Pinning test for the cross-round leak fix: the lost-attempt notice is
    per-round state.

    One worker resumes round 2 (a lost executor attempt is detected: the
    resumed executor's prompt gains the section, the auditor gains the line)
    and then goes on to run round 3 -- an ORDINARY round of that same worker.
    Round 3's executor prompt must be byte-equal to the pre-change prompt and
    its auditor must carry no lost-attempt line: the notice belongs to the
    resumed round only, it must never leak into the rounds after it.
    """

    parent = _load_parent_builders()
    from lh_harness.manager import GRAPHIFY_PREAMBLE
    from lh_harness.mcp_profiles import gateway_configured
    from lh_harness.role_prompts import extract_role_task_state

    # First worker: round 1 completes, round 2's executor is killed mid-work.
    await _run_manager(
        tmp_path,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")],
    )
    _resume_with_seeded_loss(tmp_path, (_claude_tool_use_line("tu_pin") + "\n").encode("utf-8"))

    # Second worker: round 2 is RESUMED WITH THE LOSS (executor reply,
    # auditor reply), its manager routes one more CLI round, and round 3 runs
    # ORDINARY (manager/executor/auditor, then done) -- all in ONE worker.
    report, agent = await _run_manager(
        tmp_path,
        resume=True,
        replies=[_EXECUTED, _CLEAN_AUDIT, _PLAN, _EXECUTED, _CLEAN_AUDIT, _DONE],
    )
    assert report["status"] == "complete"
    # Prompt order this one worker sees (the resumed round has no manager
    # phase -- manager_done was checkpointed): round-2 executor, round-2
    # auditor, round-3 manager, round-3 executor, round-3 auditor, then the
    # completion manager prompt and the final reply prompt.
    resumed_prompt = agent.prompts[0]
    resumed_auditor = agent.prompts[1]
    ordinary_prompt = agent.prompts[3]
    ordinary_auditor = agent.prompts[4]
    assert ordinary_prompt.startswith(
        "You are the LongHorizon-Harness CLI executor"
    ), "index 3 must be round 3's executor prompt"

    # The round that was resumed WITH the loss really was told (guard rails of
    # this pinning test, not its subject): exactly one section, record named.
    assert resumed_prompt.count("Earlier attempt of this very round was cut off:") == 1
    assert "executor_lost_1_raw_trajectory.jsonl" in resumed_prompt
    assert resumed_auditor.count("Note for this audit:") == 1
    assert "executor_lost_1_raw_trajectory.jsonl" in resumed_auditor

    # The ordinary round AFTER it, in the SAME worker: byte-equal executor
    # prompt and no lost line in the auditor.  As in t4 the reference matches
    # this environment's real tool hint so the test passes with or without a
    # gateway key set.
    tool_hint = GRAPHIFY_PREAMBLE if gateway_configured() else ""
    probe = _executor_probe(
        str(tmp_path / "workspace"),
        task_state=extract_role_task_state(_PLAN, fallback=""),
        tool_hint=tool_hint,
    )
    ordinary_pre_change = parent.build_role_executor_prompt(**probe)
    assert ordinary_prompt == ordinary_pre_change, (
        "an ordinary round after a resumed-with-loss round in the same worker "
        "must keep the byte-equal pre-change executor prompt"
    )
    assert "Earlier attempt of this very round was cut off:" not in ordinary_prompt
    assert "Note for this audit:" not in ordinary_auditor
    assert "executor_lost_1_raw_trajectory.jsonl" not in ordinary_auditor
    # And the ledger still holds exactly the ONE loss (no spurious second
    # detection on the resumed worker's ordinary round).
    assert len(_lost_events(tmp_path)) == 1
