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
#
# t5 and t8 below are red without those points (the option does not exist
# yet) and green with them.  The later rounds add the ``"ask"`` behavior
# tests (t1-t4, t6, t7) to this file.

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


async def _run_worker(root: Path, *, resume: bool, replies: list[Any], on_lost_executor: str | None = None):
    """One worker of the loss scenario on ``root``; returns (report, agent)."""

    agent = _ScriptedAgent(replies)
    report = await run(
        task="finish the refactor",
        env=LocalEnvironment(str(root / "tmp")),
        config=_config_for(root, on_lost_executor),
        agent=agent,
        resume=resume,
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
