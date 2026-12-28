# easybutt0n-493 slice B1: a run marked "ask" stops at a gate instead of
# starting a lost executor again (worker side).
#
# This file is written per round of the build.  Round 1 covers build points
# 1 and 2:
#
#   * point 1  ``HarnessConfig.on_lost_executor`` exists, defaults to
#              ``"continue"``, and accepts ONLY ``"continue"`` and ``"ask"``;
#              the ``run`` command gains ``--on-lost-executor`` with exactly
#              those two values, and any other value is refused at the start,
#              before any episode;
#   * point 2  with ``"continue"`` (the default) everything is byte-equal to
#              slice A: the lost attempt is still detected, kept and told,
#              and nothing new happens -- no gate, no second executor.
#   * point 3  with ``"ask"`` a resumed round whose executor re-runs because
#              an earlier attempt of it was LOST opens the human gate BEFORE
#              ``executor_role_start`` is written -- never more than one such
#              gate per loss -- offering exactly "Start again, check first"
#              and "Stop the run";
#   * point 4  the person's answer is appended as a ``lost_executor_decision``
#              event (round / lost_event_ids / action); "continue" starts the
#              executor as slice A did, adding the person's given text to its
#              one section and nowhere else; "stop" ends the run like any
#              other stopped ask gate -- no executor, no effect;
#   * point 6  without a human hook the run ends ``needs_human_input``, like
#              every other ask; it never starts the executor.
#
# The gate's trigger is "a loss WITHOUT a recorded decision", not "a loss
# found just now", so a crash while the gate is open (point 5, t3/t4, a later
# round) is asked again on the next resume, and a loss that was already
# decided is never asked twice.
#
# t5 and t8 cover points 1 and 2 and are red without those points (the option
# does not exist yet) and green with them.  t1, t2, t6 and t7 (below) cover
# the "ask" behavior of points 3, 4 and 6: they are red without those points
# and green with them.  The crash/resume pair t3 and t4 land with point 5 in
# a later round.

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from lh_harness.environment.local import LocalEnvironment
from lh_harness.manager import run
from lh_harness.types import HarnessConfig

from .test_checkpoint_restore_recovery import (
    _CLEAN_AUDIT,
    _DONE,
    _EXECUTED,
    _Killed,
    _PLAN,
    _ScriptedAgent,
)
from .test_e2b_mid_round_restore import _events
from .test_executor_lost_record import (
    _claude_tool_use_line,
    _seed_lost_raw_stream,
)

# The per-round prompt files the loop writes durably, in the order the roles
# run; a round skips a file when its phase was checkpointed.
_PROMPT_FILES = ("manager_input.txt", "executor_prompt.txt", "auditor_input.txt", "final_response_input.txt")


def _config_for(root: Path, on_lost_executor: str | None = None) -> HarnessConfig:
    """The offline test config with ``on_lost_executor`` set when asked."""

    kwargs: dict[str, Any] = dict(
        max_total_episodes=5,
        workspace_path=str(root / "workspace"),
        harness_dir=str(root / "harness"),
        log_dir=str(root / "logs"),
    )
    if on_lost_executor is not None:
        kwargs["on_lost_executor"] = on_lost_executor
    return HarnessConfig(**kwargs)


async def _run_worker(
    root: Path,
    *,
    resume: bool,
    replies: list[Any],
    on_lost_executor: str | None = None,
    human_hook=None,
    max_rounds: int | None = None,
    language: str = "en",
):
    """One worker of the loss scenario on ``root``; returns (report, agent)."""

    agent = _ScriptedAgent(replies)
    config = _config_for(root, on_lost_executor)
    config.prompt_language = language
    if max_rounds is not None:
        config.max_total_episodes = max_rounds
    report = await run(
        task="finish the refactor",
        env=LocalEnvironment(str(root / "tmp")),
        config=config,
        agent=agent,
        resume=resume,
        human_hook=human_hook,
    )
    return report, agent


async def _run_loss_scenario(root: Path, on_lost_executor: str | None = None):
    """The full loss scenario on ``root``: one worker lost mid-executor, one resumes.

    Round 1 completes; round 2's executor is killed (leaving its
    ``executor_role_start`` open); the seeded partial stream is what the
    production tee would have left behind; the resumed worker finishes.
    """

    report1, _agent1 = await _run_worker(
        root,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")],
        on_lost_executor=on_lost_executor,
    )
    _seed_lost_raw_stream(root, 2, (_claude_tool_use_line("tu_t5") + "\n").encode("utf-8"))
    report2, agent2 = await _run_worker(
        root,
        resume=True,
        replies=[_EXECUTED, _CLEAN_AUDIT, _DONE],
        on_lost_executor=on_lost_executor,
    )
    return report1, report2, agent2


def _normalized_ledger(roots: tuple[Path, Path]) -> tuple[str, str]:
    """Each run's event ledger, normalized for cross-run comparison.

    Two runs of the SAME scenario differ in exactly these kinds of bytes:
    wall clocks (``ts``, ``started_at``, ``ended_at``, ``elapsed_seconds``),
    the per-run event-id prefix (the run's own directory name), and absolute
    location.  ``prompt_chars`` is derived from the prompt's bytes, which
    embed each run's own directory name (different lengths): the prompts
    themselves are compared byte for byte by ``_normalized_prompts``, so the
    derived counter is stripped here.
    """

    outputs = []
    for root in roots:
        out = ""
        for item in _events(root / "logs" / "role_orchestration"):
            item = dict(item)
            for volatile in (
                "ts",
                "event_id",
                "started_at",
                "ended_at",
                "run_id",
                "elapsed_seconds",
                "prompt_chars",
            ):
                item.pop(volatile, None)
            line = json.dumps(item, ensure_ascii=False, sort_keys=True)
            # event ids quoted inside other events (e.g. verification basis)
            # carry the run's directory name as prefix.
            line = line.replace(f'"{root.name}"', '"<RUN>"').replace(f"{root.name}:", "<RUN>:")
            out += line.replace(str(root), "<ROOT>") + "\n"
        outputs.append(out)
    return outputs[0], outputs[1]


def _normalized_prompts(root: Path) -> str:
    """Every durable role prompt of the run, in (round, role) order."""

    out = ""
    rounds = sorted((root / "logs" / "role_orchestration" / "rounds").glob("round_*"))
    for round_dir in rounds:
        for name in _PROMPT_FILES:
            path = round_dir / name
            if path.is_file():
                out += (name + "\n" + path.read_text(encoding="utf-8")).replace(str(root), "<ROOT>") + "\0"
    return out


def _lost_events(root: Path) -> list[dict[str, Any]]:
    return [item for item in _events(root / "logs" / "role_orchestration") if item["event"] == "executor_episode_lost"]


def _executor_start_events(root: Path) -> list[dict[str, Any]]:
    return [item for item in _events(root / "logs" / "role_orchestration") if item["event"] == "executor_role_start"]


def _decision_events(root: Path) -> list[dict[str, Any]]:
    return [item for item in _events(root / "logs" / "role_orchestration") if item["event"] == "lost_executor_decision"]


def _recording_hook():
    """A human hook that records every gate it is offered and never answers.

    Returns ``(hook, calls)``: the hook to pass to ``_run_worker`` and the list
    of gate contexts it saw, so a test can count the gates and inspect what each
    one asked and offered.  An unanswered (``{}``) decision defaults to
    ``continue`` inside the gate -- a "start again" with no note.
    """

    calls: list[dict[str, Any]] = []

    async def _hook(context: dict[str, Any]) -> dict[str, Any]:
        calls.append(context)
        return {}

    return _hook, calls


def _deciding_hook(answers: dict[str, dict[str, Any]]):
    """A human hook whose reply per gate depends on the gate's outcome.

    ``answers`` maps an outcome string (e.g. ``"ask"``) to the decision dict the
    hook returns when THAT outcome is offered.  Every OTHER outcome is answered
    the way a real dashboard ends a satisfied run: ``completed`` with an
    explicit stop.  That matters -- a plain ``continue`` on a ``completed`` gate
    reopens the finished run (clears completion, grants another round), so such
    a hook would loop forever and the run never reports complete.  Returns
    ``(hook, calls)`` like ``_recording_hook``.
    """

    calls: list[dict[str, Any]] = []

    async def _hook(context: dict[str, Any]) -> dict[str, Any]:
        calls.append(context)
        outcome = str(context.get("outcome") or "")
        if outcome in answers:
            return dict(answers[outcome])
        if outcome == "completed":
            return {"action": "stop"}
        return {"action": "continue"}

    return _hook, calls


def _ask_gates(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only the gates of this change: outcome ``"ask"``.

    A hook sees EVERY human gate the run opens -- the ordinary
    end-of-round ``progress`` gate after each audited round and the
    ``completed`` gate at the end -- and the tests' hooks answer those the way
    a dashboard does.  The lost-executor behavior lives in exactly the gates
    offered with outcome ``"ask"``, so the counts below are over that subset.
    """

    return [item for item in calls if item.get("outcome") == "ask"]


@pytest.mark.asyncio
async def test_t5_default_continue_is_byte_equal_to_slice_a(tmp_path: Path) -> None:
    """t5: the DEFAULT option keeps the loss scenario byte-equal to slice A.

    The same scenario runs on two roots -- one config left at the default,
    one with ``on_lost_executor="continue"`` spelled out.  Prompts, events
    and gates come out byte-equal between the two runs (modulo the per-run
    bytes a different clock and location always produce), and each run shows
    slice A's shape: the loss detected, kept and told; NO gate opened.
    Red without point 1 (the option does not exist).
    """

    default_root, explicit_root = tmp_path / "default", tmp_path / "explicit"
    default_root.mkdir(parents=True)
    explicit_root.mkdir(parents=True)
    _report1, report2, _agent = await _run_loss_scenario(default_root)
    _report1e, report2e, _agente = await _run_loss_scenario(explicit_root, on_lost_executor="continue")

    for root, report in ((default_root, report2), (explicit_root, report2e)):
        assert report["status"] == "complete"
        # Slice A's shape: exactly ONE loss recorded, no gate of any kind
        # stopped the run -- nothing new happens.
        assert len(_lost_events(root)) == 1, "slice A records the loss exactly once"
        assert report["abort_reason"] != "needs_human_input", "no gate opened on continue"
        # The resumed executor was told exactly once (slice A, point 4).
        resumed_prompt = (root / "logs" / "role_orchestration" / "rounds" / "round_002" / "executor_prompt.txt").read_text(encoding="utf-8")
        assert resumed_prompt.count("Earlier attempt of this very round was cut off:") == 1
        assert "executor_lost_1_raw_trajectory.jsonl" in resumed_prompt

    # The byte-equality itself: same prompts, same events, same ending.
    assert _normalized_prompts(default_root) == _normalized_prompts(explicit_root), (
        "prompts are byte-equal between the default run and explicit 'continue'"
    )
    default_ledger, explicit_ledger = _normalized_ledger((default_root, explicit_root))
    assert default_ledger == explicit_ledger, (
        "the event ledgers are byte-equal between the default run and explicit 'continue'"
    )
    for key in ("status", "abort_reason", "rounds_run", "completion_satisfied"):
        assert report2.get(key) == report2e.get(key), f"the gates behaved identically ({key})"


def test_t8_a_wrong_value_of_the_option_is_refused_before_any_episode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """t8: a wrong value is refused at the start, before any episode.

    Three entry routes are refused: a value typed on the command line
    (argparse, exit 2, the run command never runs), a value handed to
    ``HarnessConfig`` directly (ValueError at construction), and a value that
    arrives as the project-config default (refused before run-state setup is
    touched).  The two real values still pass the same gates.
    Red without point 1 (the option does not exist).
    """

    from lh_harness import cli

    # (1) a typed value: argparse refuses it; the run command must not run.
    captured: list[Any] = []
    monkeypatch.setattr(cli, "load_run_defaults", lambda: {})
    monkeypatch.setattr(cli, "_run_command", lambda args: captured.append(args) or 0)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["run", "--task=demo", "--on-lost-executor=queue"])
    assert excinfo.value.code == 2, "a wrong value is refused with exit 2"
    assert "must be one of: continue, ask" in capsys.readouterr().err
    assert captured == [], "the run command never ran: no episode could start"

    # (2) config construction: a third value is refused at the start of a run.
    with pytest.raises(ValueError):
        HarnessConfig(
            on_lost_executor="queue",
            workspace_path="/tmp/w",
            harness_dir="/tmp/h",
            log_dir="/tmp/l",
        )

    # (3) a value that arrives as the project-config DEFAULT: argparse applies
    # the type function to the default too, so it is refused at parse time,
    # before any run state exists; and the dataclass refuses it as well, so a
    # value that somehow bypasses the parser still cannot start a run.
    monkeypatch.setattr(cli, "load_run_defaults", lambda: {"on_lost_executor": "queue"})
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["run", "--task=demo"])
    assert excinfo.value.code == 2, "a config-provided wrong value is refused at parse"
    assert "must be one of: continue, ask" in capsys.readouterr().err

    # The two real values still pass the same gate: they parse into the
    # namespace, and the absent flag defaults to "continue".
    monkeypatch.setattr(cli, "load_run_defaults", lambda: {})
    monkeypatch.setattr(cli, "_run_command", lambda args: captured.append(args) or 0)
    for good in ("continue", "ask"):
        captured.clear()
        assert cli.main(["run", "--task=demo", f"--on-lost-executor={good}"]) == 0
        assert [args.on_lost_executor for args in captured] == [good]
    captured.clear()
    assert cli.main(["run", "--task=demo"]) == 0
    assert [args.on_lost_executor for args in captured] == ["continue"], "absent flag defaults to continue"


# ---------------------------------------------------------------------------
# Round 2: the "ask" behavior of build points 3, 4 and 6 (t1, t2, t6, t7).
# Each is red without those points (the gate never opens, no decision event)
# and green with them.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_t1_ask_a_loss_continue_opens_one_gate_then_one_executor(
    tmp_path: Path,
) -> None:
    """t1: "ask" + a loss + a "continue" decision.

    Exactly ONE human gate opens -- BEFORE ``executor_role_start`` is written,
    with outcome ``"ask"`` and the cut-off question offering exactly the two
    answers -- and THEN one executor runs.  That executor's prompt holds the
    lost-attempt section AND the person's given text.  The decision is appended
    as a ``lost_executor_decision`` event (round / lost_event_ids / action).
    """

    root = tmp_path / "ask"
    root.mkdir(parents=True)

    # First worker: round 1 completes, round 2's executor is killed mid-work
    # (leaving its ``executor_role_start`` open) -- the lost attempt.
    await _run_worker(
        root,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")],
        on_lost_executor="ask",
    )
    _seed_lost_raw_stream(root, 2, (_claude_tool_use_line("tu_t1") + "\n").encode("utf-8"))

    # The person says "start again" and gives a note.
    person_text = "check the partial migration before you re-run it"
    hook, calls = _deciding_hook({"ask": {"action": "continue", "instructions": person_text}})
    _report2, agent2 = await _run_worker(
        root,
        resume=True,
        replies=[_EXECUTED, _CLEAN_AUDIT, _DONE],
        on_lost_executor="ask",
        human_hook=hook,
    )
    assert _report2["status"] == "complete"

    # Exactly ONE human gate of OUTCOME "ask" opened -- the lost-executor gate.
    # (The hook also sees the ordinary end-of-round progress/completed gates;
    # those are every run's business, not this change's.)
    ask_gates = _ask_gates(calls)
    assert len(ask_gates) == 1, "exactly one such gate per loss"
    gate_ctx = ask_gates[0]
    assert gate_ctx["outcome"] == "ask"
    assert "The executor of round 2 was cut off" in gate_ctx["question"]
    assert "its actions may already have happened" in gate_ctx["question"]
    assert "start it again?" in gate_ctx["question"]
    assert "executor_lost_1_raw_trajectory.jsonl" in gate_ctx["question"], "the question names the record"
    assert gate_ctx["answers"] == ["Start again, check first", "Stop the run"]

    # The decision was recorded as an event with the named fields.
    decisions = _decision_events(root)
    assert len(decisions) == 1, "one lost_executor_decision event"
    dec = decisions[0]
    assert dec["round"] == 2
    assert dec["action"] == "continue"
    assert isinstance(dec["lost_event_ids"], list) and len(dec["lost_event_ids"]) == 1
    lost = _lost_events(root)
    assert dec["lost_event_ids"] == [lost[0]["lost_event_id"]], (
        "the decision names the exact lost start it decided"
    )

    # Exactly ONE new ``executor_role_start`` for the resumed round: the gate
    # opens BEFORE it is written, so the loss event (recorded before the gate)
    # precedes the decision, which precedes the single new executor start.
    starts = [start for start in _executor_start_events(root) if start["round"] == 2]
    assert len(starts) == 2, "the lost start stands, and the resumed round starts exactly one more"

    # The resumed executor's prompt holds the section AND the person's text.
    resumed_prompt = (root / "logs" / "role_orchestration" / "rounds" / "round_002" / "executor_prompt.txt").read_text(encoding="utf-8")
    assert resumed_prompt.count("Earlier attempt of this very round was cut off:") == 1
    assert "executor_lost_1_raw_trajectory.jsonl" in resumed_prompt
    assert person_text in resumed_prompt, "the person's text rides in the section"
    # And nowhere else: it is NOT injected as a separate human-instruction block.
    assert "Operator instructions injected through the dashboard" not in resumed_prompt


@pytest.mark.asyncio
async def test_t2_ask_a_loss_stop_ends_the_run_without_a_second_executor(
    tmp_path: Path,
) -> None:
    """t2: "ask" + a loss + a "stop" decision.

    The gate opens; the person stops the run.  No SECOND ``executor_role_start``
    is written, the run ends stopped (like any other stopped ask gate), no
    effect is issued, and the decision event records ``action: "stop"``.
    """

    root = tmp_path / "ask"
    root.mkdir(parents=True)

    await _run_worker(
        root,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")],
        on_lost_executor="ask",
    )
    _seed_lost_raw_stream(root, 2, (_claude_tool_use_line("tu_t2") + "\n").encode("utf-8"))

    hook, calls = _deciding_hook({"ask": {"action": "stop"}})
    report2, agent2 = await _run_worker(
        root,
        resume=True,
        replies=[_EXECUTED, _CLEAN_AUDIT, _DONE],
        on_lost_executor="ask",
        human_hook=hook,
    )

    # Exactly one human gate of outcome "ask" opened (the lost-executor gate),
    # and it was answered stop.
    ask_gates = _ask_gates(calls)
    assert len(ask_gates) == 1
    assert ask_gates[0]["outcome"] == "ask"
    assert ask_gates[0]["answers"] == ["Start again, check first", "Stop the run"]

    # The run ended stopped -- not complete, and not the needs_human_input of a
    # hook-less ask (there WAS a hook here; the person chose to stop).
    assert report2["status"] == "incomplete"
    assert report2["abort_reason"] == "human_abort"

    # No second executor started: round 1's start stands, round 2 got none new.
    starts = _executor_start_events(root)
    assert [start["round"] for start in starts] == [1, 2], (
        "round 2 has only the start that was lost: a stop never writes a second one"
    )
    # The effect was not issued: no round-2 executor episode ran this worker.
    # ``rounds_run`` counts every ManagedRound in the ledger -- round 1 plus,
    # at most, a failed round-2 record if the loop got as far as one before the
    # gate stopped it; either way the round never COMPLETED (slice A's own
    # mid-round-abort shape: the interrupted round leaves a failed record).
    assert report2["rounds_run"] <= 2, "round 2 never completed: the stop ends the run"
    # (``agent2.executor_calls`` is no witness here: the closing reply of a
    # stopped run takes the next scripted text, whatever it says.)
    # The decision was recorded as stop, naming the loss it decided.
    decisions = _decision_events(root)
    assert len(decisions) == 1
    assert decisions[0]["round"] == 2
    assert decisions[0]["action"] == "stop"
    lost = _lost_events(root)
    assert decisions[0]["lost_event_ids"] == [lost[0]["lost_event_id"]]
    # The prompt of round 2 is still the lost attempt's own: none was built anew.
    assert "Earlier attempt of this very round was cut off:" not in _prompt_of_round_two(root)


@pytest.mark.asyncio
async def test_t6_ask_without_a_hook_ends_needs_human_input_and_never_starts_the_executor(
    tmp_path: Path,
) -> None:
    """t6: "ask" with NO human hook.

    Like every other ask, the run ends ``needs_human_input`` and the executor is
    never started: no second ``executor_role_start``, no effect, but the loss is
    still detected/kept/recorded and (critically) NO ``lost_executor_decision``
    is appended because nobody answered.
    """

    root = tmp_path / "ask"
    root.mkdir(parents=True)

    await _run_worker(
        root,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")],
        on_lost_executor="ask",
    )
    _seed_lost_raw_stream(root, 2, (_claude_tool_use_line("tu_t6") + "\n").encode("utf-8"))

    report2, _agent2 = await _run_worker(
        root,
        resume=True,
        replies=[_EXECUTED, _CLEAN_AUDIT, _DONE],
        on_lost_executor="ask",
        human_hook=None,
    )

    assert report2["abort_reason"] == "needs_human_input", "ends like every other hook-less ask"
    # No executor started for the resumed round and no effect issued: the
    # ledger holds the lost start of round 2 and no second one.
    starts = [start for start in _executor_start_events(root) if start["round"] == 2]
    assert len(starts) == 1, "the executor is never started again without a human to answer"
    assert "Earlier attempt of this very round was cut off:" not in _prompt_of_round_two(root)
    # The loss still stands (detected, kept, recorded) ...
    lost = _lost_events(root)
    assert len(lost) == 1
    assert (root / "logs" / "role_orchestration" / "rounds" / "round_002" / "executor_lost_1_raw_trajectory.jsonl").is_file()
    # ... but there is NO decision, because no one answered the gate.  This is
    # what makes the NEXT resume ask again (point 5, t3/t4).
    assert _decision_events(root) == [], "no decision is recorded when no human answers"


@pytest.mark.asyncio
async def test_t7_ask_at_an_executor_done_resume_or_an_ordinary_round_opens_no_gate(
    tmp_path: Path,
) -> None:
    """t7: "ask" opens NO gate when there is no loss without a decision.

    Two shapes: (a) a resume at ``executor_done`` (the executor already finished,
    so nothing was lost), and (b) an ordinary round.  In neither does the
    lost-executor gate open and no ``lost_executor_decision`` is appended.
    """

    # (a) Resume at executor_done: round 2's executor FINISHED, so there is no
    #     loss and no gate -- even though the option is "ask".
    root = tmp_path / "ask"
    root.mkdir(parents=True)

    async def _done_hook(context: dict[str, Any]) -> dict[str, Any]:
        # Record every gate so we can prove the lost-executor ask never fired.
        # A plain ``continue`` on a ``completed`` gate would reopen the finished
        # run and loop forever; a real dashboard ends a satisfied run.
        _done_hook.calls.append(context)
        if context.get("outcome") == "completed":
            return {"action": "stop"}
        return {"action": "continue"}

    _done_hook.calls = []
    await _run_worker(
        root,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _EXECUTED, _Killed("killed mid-auditor")],
        on_lost_executor="ask",
        human_hook=_done_hook,
    )
    report2, _agent2 = await _run_worker(
        root,
        resume=True,
        replies=[_CLEAN_AUDIT, _DONE],
        on_lost_executor="ask",
        human_hook=_done_hook,
    )
    assert report2["status"] == "complete"
    # No lost attempt exists (executor finished), so no ask gate and no decision.
    assert _lost_events(root) == [], "a finished attempt is never lost"
    assert _decision_events(root) == [], "no decision without a loss"
    assert _ask_gates(_done_hook.calls) == [], "a resume at executor_done opens no lost-executor gate"

    # (b) An ordinary round in a fresh "ask" run: no loss, so no gate either.
    root_b = tmp_path / "ask-ordinary"
    root_b.mkdir(parents=True)

    async def _ordinary_hook(context: dict[str, Any]) -> dict[str, Any]:
        _ordinary_hook.calls.append(context)
        return {"action": "stop" if context.get("outcome") == "completed" else "continue"}

    _ordinary_hook.calls = []
    report, _agent = await _run_worker(
        root_b,
        resume=False,
        replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _DONE],
        on_lost_executor="ask",
        human_hook=_ordinary_hook,
    )
    assert report["status"] == "complete"
    assert _lost_events(root_b) == []
    assert _decision_events(root_b) == []
    assert _ask_gates(_ordinary_hook.calls) == [], "an ordinary round under 'ask' opens no lost-executor gate"


async def _lose_round_two(root: Path, tool_id: str = "tu_x", **kwargs: Any) -> None:
    root.mkdir(parents=True, exist_ok=True)
    await _run_worker(
        root, resume=False, replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _Killed("killed mid-executor")], **kwargs
    )
    _seed_lost_raw_stream(root, 2, (_claude_tool_use_line(tool_id) + "\n").encode("utf-8"))


def _prompt_of_round_two(root: Path) -> str:
    return (root / "logs" / "role_orchestration" / "rounds" / "round_002" / "executor_prompt.txt").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_click_on_stop_the_run_stops_and_never_starts_the_executor(tmp_path: Path) -> None:
    """The dashboard sends a clicked answer as "continue" with the answer's text."""

    root = tmp_path / "ask"
    await _lose_round_two(root, on_lost_executor="ask")
    hook, _calls = _deciding_hook({"ask": {"action": "continue", "instructions": "an older note\nStop the run"}})
    report, _agent = await _run_worker(
        root, resume=True, replies=[_EXECUTED, _CLEAN_AUDIT, _DONE], on_lost_executor="ask", human_hook=hook
    )
    assert report["abort_reason"] == "human_abort"
    assert len([start for start in _executor_start_events(root) if start["round"] == 2]) == 1, "only the lost start"
    assert [event["action"] for event in _decision_events(root)] == ["stop"]


@pytest.mark.asyncio
async def test_a_click_on_start_again_is_no_note_to_the_executor(tmp_path: Path) -> None:
    root = tmp_path / "ask"
    await _lose_round_two(root, on_lost_executor="ask")
    hook, _calls = _deciding_hook({"ask": {"action": "continue", "instructions": "Start again, check first"}})
    report, _agent = await _run_worker(
        root, resume=True, replies=[_EXECUTED, _CLEAN_AUDIT, _DONE], on_lost_executor="ask", human_hook=hook
    )
    assert report["status"] == "complete"
    assert "their note to you is" not in _prompt_of_round_two(root)
    assert "Earlier attempt of this very round was cut off:" in _prompt_of_round_two(root)


@pytest.mark.asyncio
async def test_t3_a_crash_while_the_gate_is_open_asks_again(tmp_path: Path) -> None:
    root = tmp_path / "ask"
    await _lose_round_two(root, on_lost_executor="ask")

    async def _dies(context: dict[str, Any]) -> dict[str, Any]:
        if context["outcome"] == "ask":
            raise _Killed("killed while the gate was open")
        return {"action": "continue"}

    await _run_worker(
        root, resume=True, replies=[_EXECUTED, _CLEAN_AUDIT, _DONE], on_lost_executor="ask", human_hook=_dies
    )
    assert len([start for start in _executor_start_events(root) if start["round"] == 2]) == 1, "no start before the answer"
    assert _decision_events(root) == []

    hook, calls = _deciding_hook({"ask": {"action": "continue", "instructions": "go"}})
    report, _agent = await _run_worker(
        root, resume=True, replies=[_EXECUTED, _CLEAN_AUDIT, _DONE], on_lost_executor="ask", human_hook=hook
    )
    assert report["status"] == "complete"
    assert len(_ask_gates(calls)) == 1, "asked again after the crash"
    assert len(_lost_events(root)) == 1, "still one loss"
    assert [event["action"] for event in _decision_events(root)] == ["continue"]
    assert "executor_lost_1_raw_trajectory.jsonl" in _prompt_of_round_two(root)


@pytest.mark.asyncio
async def test_t4_a_second_loss_after_a_decision_is_asked_for_alone(tmp_path: Path) -> None:
    root = tmp_path / "ask"
    await _lose_round_two(root, "tu_one", on_lost_executor="ask")
    hook, calls = _deciding_hook({"ask": {"action": "continue", "instructions": "go"}})
    await _run_worker(
        root, resume=True, replies=[_Killed("killed again")], on_lost_executor="ask", human_hook=hook
    )
    _seed_lost_raw_stream(root, 2, (_claude_tool_use_line("tu_two") + "\n").encode("utf-8"))
    hook2, calls2 = _deciding_hook({"ask": {"action": "continue", "instructions": "go"}})
    report, _agent = await _run_worker(
        root, resume=True, replies=[_EXECUTED, _CLEAN_AUDIT, _DONE], on_lost_executor="ask", human_hook=hook2
    )
    assert report["status"] == "complete"
    assert len(_ask_gates(calls)) == 1 and len(_ask_gates(calls2)) == 1
    lost = [event["lost_event_id"] for event in _lost_events(root)]
    assert len(set(lost)) == 2
    assert [event["lost_event_ids"] for event in _decision_events(root)] == [[lost[0]], [lost[1]]]


@pytest.mark.asyncio
async def test_a_loss_reported_by_a_dead_resume_is_still_told_without_the_option(tmp_path: Path) -> None:
    """A worker dies after the loss was recorded and before its executor started."""

    from lh_harness import manager as manager_module

    root = tmp_path / "continue"
    await _lose_round_two(root)
    real = manager_module.build_role_executor_prompt

    def _dies(**_kwargs: Any) -> str:
        raise _Killed("killed before the start")

    manager_module.build_role_executor_prompt = _dies
    try:
        await _run_worker(root, resume=True, replies=[_EXECUTED, _CLEAN_AUDIT, _DONE])
    finally:
        manager_module.build_role_executor_prompt = real
    assert len(_lost_events(root)) == 1
    report, _agent = await _run_worker(root, resume=True, replies=[_EXECUTED, _CLEAN_AUDIT, _DONE])
    assert report["status"] == "complete"
    assert "executor_lost_1_raw_trajectory.jsonl" in _prompt_of_round_two(root)


def _granted_rounds(root: Path) -> list[dict[str, Any]]:
    return [event for event in _events(root) if event.get("event") == "human_continue_after_finish"]


@pytest.mark.asyncio
async def test_start_again_at_the_round_limit_grants_no_round(tmp_path: Path) -> None:
    root = tmp_path / "ask"
    await _lose_round_two(root, on_lost_executor="ask", max_rounds=2)
    # On a resume the budget counts from the last completed round: 1 more is round 2.
    hook, calls = _deciding_hook(
        {"ask": {"action": "continue", "instructions": "Start again, check first"}, "progress": {"action": "stop"}}
    )
    report, _agent = await _run_worker(
        root, resume=True, replies=[_EXECUTED, _CLEAN_AUDIT], on_lost_executor="ask", human_hook=hook, max_rounds=1
    )
    assert _ask_gates(calls)[0]["reached_max"] is False, "round 2 has not ended yet"
    assert _granted_rounds(root) == [], "the answer grants no round"
    assert [call["reached_max"] for call in calls if call["outcome"] == "progress"] == [True], "judged at its end"
    assert report["abort_reason"] == "max_rounds_exhausted"


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["en", "zh"])
async def test_stop_at_the_round_limit_is_the_persons_stop(tmp_path: Path, language: str) -> None:
    from lh_harness.prompt_texts import LOST_EXECUTOR_RESTART_ANSWERS

    root = tmp_path / "ask"
    await _lose_round_two(root, on_lost_executor="ask", max_rounds=2, language=language)
    stop = LOST_EXECUTOR_RESTART_ANSWERS[language][1]
    hook, _calls = _deciding_hook({"ask": {"action": "continue", "instructions": stop}})
    report, _agent = await _run_worker(
        root, resume=True, replies=[_EXECUTED], on_lost_executor="ask", human_hook=hook, max_rounds=1, language=language
    )
    assert report["abort_reason"] == "human_abort"
    assert _granted_rounds(root) == []
    assert [event["action"] for event in _decision_events(root)] == ["stop"]
