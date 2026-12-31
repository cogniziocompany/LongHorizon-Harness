from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import stat as stat_module
import subprocess
import time
from dataclasses import asdict, dataclass, field
import traceback
from pathlib import Path
from typing import Any, Awaitable, Callable

from .adapters.base import AgentAdapter
from .adapters.claude_permissions import is_git_internal_metadata_path
from .credential_mask import mask_credential_value, mask_credentials
from .safe_subprocess import git_argv
from .agent_logs import (
    assistant_texts as decode_agent_assistant_texts,
    visible_output as decode_agent_visible_output,
)
from .environment.base import Environment
from .environment.remote_files import ensure_remote_dir, write_remote_text
from .runtime_signals import hard_signal_labels
from .provider_errors import classify_agent_runtime_failure
from .trajectory_artifacts import persist_trajectory_artifacts
from .role_prompts import (
    MANAGER_NEXT_BLOCKED,
    MANAGER_NEXT_CLI,
    MANAGER_NEXT_DONE,
    MANAGER_NEXT_GUI,
    MANAGER_NEXT_INVALID,
    MANAGER_NEXT_ASK,
    build_role_manager_prompt,
    build_role_executor_prompt,
    build_role_auditor_format_repair_prompt,
    build_role_auditor_prompt,
    build_role_final_response_prompt,
    extract_role_manager_plan_text,
    extract_related_report_refs,
    extract_role_manager_answer_choices,
    extract_role_manager_question,
    extract_role_task_contract,
    extract_role_task_state,
    format_related_auditor_reports,
    format_management_history,
    parse_role_manager_next_step,
)
from .prompt_texts import (
    LOST_EXECUTOR_RESTART_ANSWERS,
    LOST_EXECUTOR_RESTART_QUESTION,
)
from .run_event_types import (
    CHECK_RESULT_EVENT,
    NOT_VERIFIED_STATE,
    VERIFICATION_EVENT,
    VERIFIED_STATE,
    assert_event_type_is_not_reserved,
)
from .types import (
    MAX_ROUNDS,
    EpisodeBudget,
    EpisodeResult,
    HarnessConfig,
    ManagedRound,
    RoleNextStep,
)
from .mcp_profiles import GRAPHIFY_PREAMBLE, gateway_configured
from .supervisor.control_bus import (
    _append_jsonl as _append_jsonl_nofollow,
    _atomic_bytes_write,
    _ensure_dir_nofollow,
    _open_nofollow,
)
from .lost_processes import LOST_EPISODE_UNSETTLED, REGISTRY_DIR, settle_lost_processes
from .utils.episode_registry import configure_episode_registry
from .workspace_guard import WORKSPACE_BASE_MODES
from .auditor_agent import (
    VISIBLE_OUTPUT_KEYS,
    compact_auditor_report_text,
    has_valid_auditor_control_header,
    parse_audit_report,
    auditor_report_text_from_episode_result,
    audit_report_from_episode_result,
)

ROLE_VARIANT = "lh_harness_role_managed"
logger = logging.getLogger(__name__)
_MAX_SAVED_TRAJECTORY_BYTES = 16 * 1024 * 1024
_MAX_FAILURE_REPORT_BYTES = 1 * 1024 * 1024
# A FINISHED report must be read whole before anything may replace it: cut at the
# bound above it is no JSON, reads as unfinished and would be overwritten.  About
# 16 KB per long round, so this holds some thousand rounds.
_MAX_PRESERVED_REPORT_BYTES = 64 * 1024 * 1024
_MAX_FAILURE_EVENTS_BYTES = 4 * 1024 * 1024
_MAX_FAILURE_EVENT_RECORDS = 50_000


def _invalid_completion_feedback(language: str) -> str:
    if language == "en":
        return (
            "Status: incomplete\n"
            "Integrity: suspect\n"
            "Contract audit: unknown\n"
            "Audit facts: the manager requested completion, but the latest auditor report did not confirm every original requirement as complete with clean integrity and an aligned contract.\n"
            "Gap: schedule an auditable GUI/CLI subtask or obtain an explicit auditor confirmation.\n"
            "Next step: manage again; do not emit `Next: done` without complete/clean/aligned evidence."
        )
    return (
        "状态: incomplete\n"
        "完整性: suspect\n"
        "契约审计: unknown\n"
        "审计事实: 任务管理器请求完成，但最近 auditor 报告没有明确确认所有原始要求 complete、clean 且契约 aligned。\n"
        "缺口: 必须先分配一个可审计的 GUI/CLI 子任务，或等待 auditor 明确确认完成。\n"
        "下一步: 重新任务管理；没有 complete/clean/aligned 证据时不能输出 `下一步: 完成`。"
    )


def _invalid_plan_feedback(language: str) -> str:
    if language == "en":
        return (
            "Status: incomplete\n"
            "Integrity: suspect\n"
            "Contract audit: unknown\n"
            "Audit facts: the manager output did not contain a valid route, so no GUI or CLI executor can be assigned.\n"
            "Gap: emit one dominant GUI/CLI subtask or an explicit ask/done/blocked route.\n"
            "Next step: manage again using exactly `Next: gui`, `Next: cli`, `Next: ask`, `Next: done`, or `Next: blocked`."
        )
    return (
        "状态: incomplete\n"
        "完整性: suspect\n"
        "契约审计: unknown\n"
        "审计事实: 任务管理器输出没有有效路由，无法分配 GUI 或 CLI executor。\n"
        "缺口: 输出一个主目标明确的 GUI/CLI 子任务，或明确请示用户/完成/阻塞。\n"
        "下一步: 使用 `下一步: GUI任务`、`下一步: CLI任务`、`下一步: 请示用户`、`下一步: 完成` 或 `下一步: 阻塞` 重新管理。"
    )


@dataclass
class _RunProgress:
    """Mutable state retained by the worker boundary if the loop crashes."""

    rounds: list[ManagedRound] = field(default_factory=list)
    gate: _GateContext | None = None
    started_at: float | None = None


async def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Run the management loop and always leave a durable terminal record.

    The historical implementation only wrote ``report.json`` on the happy
    path.  An adapter, environment, or filesystem exception therefore left a
    worker with no terminal event; the supervisor had no evidence and could
    incorrectly describe it as completed.  Keep the execution kernel in
    ``_run_impl`` and make this boundary the single crash/cancellation guard.
    """

    task = str(kwargs.get("task") or "")
    config = kwargs.get("config")
    run_progress = _RunProgress()
    try:
        try:
            return await _run_impl(*args, _run_progress=run_progress, **kwargs)
        finally:
            # The registry is one setting per process; it must not outlive its run.
            configure_episode_registry(None, None)
    except asyncio.CancelledError as exc:
        return _write_terminal_failure(
            config,
            task,
            status="cancelled",
            reason="worker task was cancelled",
            exc=exc,
            abort_reason="worker_cancelled",
            progress=run_progress,
        )
    except BaseException as exc:  # worker boundary: persist even non-Exception failures
        # KeyboardInterrupt/SystemExit are intentionally converted to a
        # failed/cancelled artifact here; the CLI process still exits through
        # its normal return path after the report is durable.
        return _write_terminal_failure(
            config,
            task,
            status="failed",
            reason=f"management loop crashed: {exc}",
            exc=exc,
            abort_reason="worker_exception",
            progress=run_progress,
        )


async def _run_impl(
    *,
    task: str,
    env: Environment,
    config: HarnessConfig,
    agent: AgentAdapter | None = None,
    auditor_agent: AgentAdapter | None = None,
    manager_agent: AgentAdapter | None = None,
    gui_executor_agent: AgentAdapter | None = None,
    cli_executor_agent: AgentAdapter | None = None,
    gui_auditor_agent: AgentAdapter | None = None,
    cli_auditor_agent: AgentAdapter | None = None,
    auditor_format_repair_agent: AgentAdapter | None = None,
    final_response_agent: AgentAdapter | None = None,
    human_hook: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    pending_instructions: Callable[[], list[str]] | None = None,
    instruction_delivered: Callable[[str], None] | None = None,
    progress: Callable[[str, dict[str, Any]], None] | None = None,
    resume: bool = False,
    _run_progress: _RunProgress | None = None,
) -> dict[str, Any]:
    """Run the generic LongHorizon-Harness four-role management loop.

    The default `agent` can back every role, which is how Codex or Claude Code
    adapters start. Callers with stronger role controls can pass distinct
    adapters for manager, GUI task, CLI task, GUI auditor, and CLI auditor.

    ``human_hook`` is a single optional human-in-the-loop callback (used by the
    dashboard for approval / instruction injection). It runs at the END of every
    round with ``context`` describing that round's outcome::

        {"phase": "end_of_round",
         "outcome": "completed" | "blocked" | "progress",
         "reached_max": bool, "round_index": int,
         "task", "task_state", "rounds", "log_dir"}

    The hook decides whether a human gate is needed (task completed, max rounds
    reached, manager blocked, or repeated failures) and returns
    ``{"action": "continue" | "stop", "instructions": str, "extra_rounds": int}``.
    ``"continue"`` keeps the run going (reopening / extending the budget when it
    was about to finish, and injecting any instructions); ``"stop"`` ends the
    run. Queued non-blocking operator instructions are drained here too.

    ``pending_instructions`` claims queued operator instructions (called at
    every round start and, through the hook, at every end of round) and
    ``instruction_delivered`` is invoked with each instruction text at the
    moment it is actually placed into a live agent prompt.  The dashboard wires
    the pair so the operator-visible 'applied' receipt follows DELIVERY rather
    than the claim: an instruction claimed by a worker that dies before it can
    deliver (a restored round has no manager prompt) stays pending on the
    control bus and the next restore delivers it exactly once.

    ``progress`` is an optional synchronous ``(event, payload)`` sink for
    operator-facing status lines (the CLI prints them to the console).
    """

    def emit(event: str, **payload: Any) -> None:
        if progress is None:
            return
        try:
            progress(event, payload)
        except Exception:  # progress reporting must never break a run
            logger.debug("progress callback failed for %s", event, exc_info=True)

    # Graphify registration (task: graphify in every run): the gateway-key
    # presence is resolved once per run, not per round, so the prompt preamble
    # stays stable for the run's lifetime.
    gateway_tool_hint = GRAPHIFY_PREAMBLE if gateway_configured() else ""

    # Role binding is resolved once at startup so the main loop can stay focused
    # on state transitions instead of adapter fallback logic.
    manager_agent = manager_agent or agent
    gui_executor_agent = gui_executor_agent or agent
    cli_executor_agent = cli_executor_agent or agent
    gui_auditor_agent = gui_auditor_agent or auditor_agent or agent
    cli_auditor_agent = cli_auditor_agent or auditor_agent or agent
    if any(
        role_agent is None
        for role_agent in (
            manager_agent,
            gui_executor_agent,
            cli_executor_agent,
            gui_auditor_agent,
            cli_auditor_agent,
        )
    ):
        raise ValueError("Every role needs an agent, or a default agent must be provided")

    # Every role reads one explicit budget. Keeping the resolved budgets in the
    # config avoids the previous episode/auditor alias chain, where duplicate
    # fields made it unclear which timeout values actually won.
    manager_budget = config.manager_budget
    gui_executor_budget = config.gui_executor_budget
    cli_executor_budget = config.cli_executor_budget
    auditor_budget = config.auditor_budget

    # Keep every local ledger path canonical before deriving event ids or
    # opening anchored descriptors.  A relative ``--log-dir`` is valid for
    # the standalone CLI, but ``Path.parents`` on a relative path would make
    # the event id depend on the current working directory (and could collide
    # across runs).
    log_dir = Path(config.log_dir).expanduser().resolve(strict=False)
    role_dir = log_dir / "role_orchestration"
    rounds_dir = role_dir / "rounds"
    _ensure_dir_nofollow(rounds_dir)
    events_path = role_dir / "events.jsonl"
    started = time.monotonic()

    # easybutt0n-493 slice C: every process of this worker is recorded before it
    # can act.  A resume settles what the lost worker left behind FIRST: before
    # any command of its own, the layout below included, before a record is
    # moved, a question is asked or a role is started.
    registry_run_id = events_path.parents[2].name if len(events_path.parents) > 2 else "local"
    records_episodes = bool(getattr(env, "records_episodes", False))
    settled_episodes: list[dict[str, Any]] = []
    if resume:
        settled_episodes, doubt = settle_lost_processes(role_dir, registry_run_id)
        if doubt:
            _append_event(events_path, LOST_EPISODE_UNSETTLED, {"reason": doubt[:2000], "episodes": settled_episodes[:50]})
            return _write_terminal_failure(
                config,
                task,
                status="failed",
                reason=(
                    f"{LOST_EPISODE_UNSETTLED}: a process of the lost worker may still be running, nothing was "
                    f"started ({doubt[:600]}); an operator must look at it before this run is resumed"
                ),
                exc=RuntimeError(LOST_EPISODE_UNSETTLED),
                abort_reason=LOST_EPISODE_UNSETTLED,
                progress=_run_progress,
                replace_terminal=True,
                preserve_finished=True,
            )
    configure_episode_registry(role_dir / REGISTRY_DIR if records_episodes else None, registry_run_id)

    await _ensure_remote_layout(env, config)

    rounds: list[ManagedRound] = []
    last_plan = ""
    current_task_state = ""
    current_task_contract = ""
    round_index = 0
    # The in-flight round restored from a mid-round checkpoint, and the phases of
    # it that the lost worker already finished.  Empty on every other path.
    mid_round_payload: dict[str, Any] | None = None
    mid_round_resume_phases: frozenset[str] = frozenset()

    if resume:
        # A resumed worker reopens the same ledger, so the loop continues from
        # the recorded rounds instead of restarting at 1.  The Manager prompt is
        # rebuilt entirely from task + rounds + task state + contract, so
        # replaying the ledger restores the full planning context.
        restored_rounds: list[ManagedRound] | None = None
        # easybutt0n-171 stage 4 slice 2 (C1): under the flag the native chain
        # is validated BEFORE the loop state is rebuilt; the ledger is only a
        # cross-check.  A refused chain ends the run -- fail closed.
        if getattr(config, "native_checkpoint", False):
            try:
                restored_rounds = _load_native_chain(role_dir)
            except (ValueError, OSError) as exc:
                return _native_restore_failed(config, task, exc, _run_progress)
        rounds.extend(
            _recorded_rounds(role_dir) if restored_rounds is None else restored_rounds
        )
        if rounds:
            round_index = rounds[-1].round_index
            last_plan = rounds[-1].plan_text
            current_task_state = rounds[-1].task_state
            current_task_contract = rounds[-1].task_contract
        # A round that was IN FLIGHT when the previous worker died left a
        # mid-round checkpoint but no ledger record.  Restoring it RESUMES that
        # round instead of replaying it: the phases it already finished (whose
        # effects must not run twice) are taken from the checkpoint and the loop
        # continues at the first unfinished phase.  The round index is NOT
        # advanced here -- the loop's own ``round_index += 1`` lands on the
        # interrupted round and ``round_budget`` continues to count from the last
        # COMPLETED round, exactly as the completed-round restore does.
        try:
            mid_round = _resumable_mid_round(role_dir, {item.round_index for item in rounds})
        except ValueError as exc:
            # Fail closed: a torn or tampered mid-round checkpoint is a failed
            # restore, never a best-effort replay.
            logger.exception("mid-round restore refused: %s", exc)
            return _write_terminal_failure(
                config,
                task,
                status="failed",
                reason=f"mid-round restore failed: {exc}",
                exc=exc,
                abort_reason="mid_round_restore_failed",
                progress=_run_progress,
            )
        if mid_round is not None:
            mid_round_payload = mid_round
            mid_round_resume_phases = _restored_mid_round_phases(mid_round)

    # After a resume ``max_total_episodes`` is the *additional* budget, so the
    # effective ceiling continues from the restored rounds.
    round_budget = round_index + max(1, config.max_total_episodes)
    _append_event(
        events_path,
        "role_harness_start",
        {
            "variant": ROLE_VARIANT,
            "task_chars": len(task),
            "workspace_path": config.workspace_path,
            "harness_dir": config.harness_dir,
            "max_rounds": round_budget,
            "manager_budget": _budget_to_dict(manager_budget),
            "gui_executor_budget": _budget_to_dict(gui_executor_budget),
            "cli_executor_budget": _budget_to_dict(cli_executor_budget),
            "auditor_budget": _budget_to_dict(auditor_budget),
            "resumed": bool(resume),
            "episode_registry": records_episodes,
            "resumed_rounds": len(rounds),
            "workspace_round_zero": _workspace_round_zero_record(
                config.workspace_path,
                workspace_base_mode=getattr(config, "workspace_base_mode", None),
            ),
        },
    )
    # easybutt0n-171 stage 4 slice 2 (P1): the base checkpoint and the sealed
    # handoff are written at the start of a FRESH run; a resumed run validates
    # its chain instead (C1, above).  Off runs write and import nothing here.
    if not resume and getattr(config, "native_checkpoint", False):
        _write_native_base(role_dir, task)

    if resume:
        _append_event(
            events_path,
            "role_harness_resumed",
            {
                "restored_rounds": len(rounds),
                "resume_from_round": round_index,
                "round_budget": round_budget,
                "task_state_chars": len(current_task_state),
                "task_contract_chars": len(current_task_contract),
            },
        )
        emit(
            "resumed",
            restored_rounds=len(rounds),
            from_round=round_index,
            round_budget=round_budget,
        )

    # The gate context bundles run-scoped dependencies with the loop state the
    # end-of-round human gate updates (round budget, completion, abort reason,
    # carryover instructions). The loop calls one module-level gate function
    # directly and reads the results straight back from `gate`.
    gate = _GateContext(
        human_hook=human_hook,
        task=task,
        rounds=rounds,
        log_dir=log_dir,
        config=config,
        events_path=events_path,
        round_budget=round_budget,
        env=env,
        role_dir=role_dir,
        response_agent=final_response_agent or manager_agent,
        emit=emit,
        # easybutt0n-450: the run identity every ``check_result`` /
        # ``verification`` record carries, derived exactly the way
        # ``_append_harness_event`` derives the ``event_id`` prefix so the
        # two can never disagree.
        run_id=(events_path.parents[2].name if len(events_path.parents) > 2 else "local"),
    )
    if _run_progress is not None:
        # The list and gate are mutated in place, so the outer crash boundary
        # always sees the latest completed rounds without checkpoint rewrites.
        _run_progress.rounds = rounds
        _run_progress.gate = gate
        _run_progress.started_at = started

    while round_index < gate.round_budget:
        round_index += 1
        round_dir = rounds_dir / f"round_{round_index:03d}"
        _ensure_dir_nofollow(round_dir)
        emit("round_start", round=round_index, round_budget=gate.round_budget)

        # The round phases this restored worker must NOT re-run: on a resumed
        # round the in-flight checkpoint proves they already finished, and
        # re-running one re-issues the round's effect.  Empty on a fresh round
        # and on a round that has no mid-round checkpoint.  The payload (the
        # outputs of the phases that will not re-run) is consumed once, by the
        # round it belongs to.
        restored_phases = mid_round_resume_phases
        restored_payload = mid_round_payload
        round_restored = mid_round_payload is not None
        mid_round_resume_phases = frozenset()
        mid_round_payload = None
        # Round-scoped outputs: the manager checkpoint is written before the
        # executor runs, so these must start empty for every round rather than
        # carry the previous round's values.
        executor_output = ""
        auditor_report = ""
        # easybutt0n-493: the lost-attempt state is per round as well.  The
        # block below fills it only on a resumed round whose executor re-runs;
        # a later ordinary round in this same worker MUST NOT inherit the
        # earlier round's notice -- its executor prompt stays byte-equal to
        # the pre-change one and its auditor gets no lost-attempt line, and
        # its episode writes the canonical raw-trajectory file.
        _lost_retry_raw_name: str | None = None
        _lost_attempt_records: list[dict[str, Any]] = []
        # easybutt0n-493 slice B1: the person's free text from this round's
        # "ask" gate (a "start again" decision), added to the resumed executor's
        # one lost-attempt section and nowhere else; empty everywhere else.
        _ask_decision_text = ""
        if "manager_done" in restored_phases and "executor_done" not in restored_phases:
            # easybutt0n-493: DETECT/KEEP/RECORD any lost executor attempt of
            # THIS round BEFORE its ledger gains the new executor_role_start
            # and BEFORE the new prompt exists (so the prompt can be told),
            # and before any artifact path the restored round rewrites.  The
            # block at the executor call site below consumes the results.
            _lost_retry_raw_name, _lost_attempt_records = _handle_lost_executor_attempts(
                restored=round_restored,
                restored_phases=restored_phases,
                events_path=events_path,
                round_dir=round_dir,
                round_index=round_index,
                settled_episodes=settled_episodes,
            )
        if restored_payload is not None:
            executor_output = str(restored_payload.get("executor_output") or "")
            auditor_report = str(restored_payload.get("auditor_report") or "")
            _restored_round_outputs(round_dir, executor_output, auditor_report)
            _append_event(
                events_path,
                "managed_round_resumed",
                {
                    "round": round_index,
                    "phase": restored_payload.get("phase"),
                    "skipped_phases": sorted(restored_phases),
                },
            )

        def _checkpoint_phase(
            *,
            phase: str,
            round_index: int = round_index,
            next_step: RoleNextStep | None = None,
            plan_text: str = "",
            executor_output: str = "",
            auditor_report: str = "",
            related_report_refs: list[str] | None = None,
        ) -> None:
            """Make this round's progress durable after a phase finished.

            ``_record_round`` only runs once the round COMPLETES, so without this
            a worker lost mid-round leaves nothing for the resumed worker and the
            round is replayed -- re-issuing its effect.  The payload carries every
            field the resumed worker needs to rebuild the round without running a
            phase again, so ``phase`` names the last phase that FINISHED.

            The write is best-effort with respect to the run: a checkpoint write
            failure must not fail an otherwise healthy round, so it is logged and
            the round continues (the durable ledger still records completion).
            """

            try:
                _write_mid_round_checkpoint(
                    role_dir,
                    ManagedRound(
                        round_index=round_index,
                        next_step=next_step,
                        plan_text=plan_text,
                        executor_output=executor_output,
                        auditor_report=auditor_report,
                        task_state=current_task_state,
                        task_contract=current_task_contract,
                        related_report_refs=list(related_report_refs or []),
                    ),
                    phase,
                )
            except OSError:
                logger.exception("mid-round checkpoint write failed for round %s", round_index)

        if "round_start" not in restored_phases:
            _checkpoint_phase(phase="round_start")

        # The manager sees the original task, its maintained task state,
        # and auditor reports. It never receives raw trajectories or previous
        # full prompts.
        manager_prompt = build_role_manager_prompt(
            task=task,
            rounds=rounds,
            round_index=round_index,
            task_state=current_task_state,
            task_contract=current_task_contract,
            round_budget=gate.round_budget,
            language=config.prompt_language,
            max_history_chars=config.role_history_chars,
            tool_hint=gateway_tool_hint,
        )

        # Messages sent while the round was already running (or while the run
        # was stopped) only reach the gate at the end of a round, so a resumed
        # worker would replan a whole round before reading them. Claim them here
        # so the round they precede is the round that acts on them.
        if pending_instructions is not None:
            queued = [text.strip() for text in pending_instructions() if text.strip()]
            if queued:
                gate.carryover_instructions = "\n".join(
                    part for part in [gate.carryover_instructions, *queued] if part
                )
                gate.operator_instructions.extend(queued)

        # Instructions carried over from the end-of-round human gate (queued
        # operator notes and/or an approval's free-form input) are injected into
        # this round's manager prompt.  A restored round skips its manager
        # episode, so there is no prompt to deliver them to: consuming them
        # here would write ``human_instructions.txt`` and log an injection no
        # agent ever saw, and the instruction would be lost.  They stay in the
        # carryover instead and the next live manager round delivers them.
        if gate.carryover_instructions and "manager_done" not in restored_phases:
            instruction_heading = (
                "Operator instructions injected through the dashboard (high priority; incorporate them this round):"
                if config.prompt_language == "en"
                else "人工补充指令（操作员通过 dashboard 注入，优先级高，请纳入本轮任务管理）:"
            )
            manager_prompt += f"\n\n{instruction_heading}\n{gate.carryover_instructions}\n"
            _write_local(round_dir / "human_instructions.txt", gate.carryover_instructions)
            _append_event(
                events_path,
                "human_instructions_injected",
                {"round": round_index, "chars": len(gate.carryover_instructions)},
            )
            delivered_instructions = gate.carryover_instructions
            gate.carryover_instructions = ""
            # The queued operator instructions in that carryover are now in the
            # prompt this round's manager episode will read, so THIS is the
            # moment they are applied.  The receipt is written last, after the
            # durable delivery artifacts, so a worker lost in between re-offers
            # the instruction on restore (a visible second delivery) rather than
            # dropping it under an 'applied' receipt (LHH#215 review comment
            # 7195082321, note 2).  The whole carryover is handed over so the
            # receipt follows whichever path claimed it (round start or the
            # end-of-round gate); a gate note has no bus command and matches
            # nothing.  Receipting is best-effort: it must never fail a round
            # whose delivery already happened.
            if instruction_delivered is not None:
                try:
                    instruction_delivered(delivered_instructions)
                except Exception:
                    logger.exception(
                        "applied receipt failed for an operator instruction in round %s",
                        round_index,
                    )

        if "manager_done" in restored_phases:
            # The lost worker already planned this round and checkpointed the
            # plan.  Re-running the manager here would REPLAN the round -- a
            # second manager episode whose new plan replaces the one the lost
            # worker's executor (or auditor) already acted on -- so the
            # checkpointed plan, route and task state are reused instead, and
            # the round continues at the first phase that did not finish.
            restored = _managed_round_from_dict(restored_payload or {})
            manager_result = _restored_manager_result(restored_payload or {})
            plan_text = restored.plan_text
            next_step = restored.next_step
            current_task_state = restored.task_state
            current_task_contract = restored.task_contract
            related_report_refs = list(restored.related_report_refs)
            last_plan = plan_text
            _write_local(round_dir / "manager_plan.txt", plan_text)
            _write_local(round_dir / "task_state.txt", current_task_state)
            _write_local(round_dir / "task_contract.txt", current_task_contract)
            _save_role_result(
                round_dir,
                "manager",
                manager_result,
                episode_root=log_dir / "manager_episodes",
            )
        else:
            _write_local(round_dir / "manager_input.txt", manager_prompt)
            await _write_remote_round_text(env, config, round_index, "manager_input.txt", manager_prompt)
            _append_event(
                events_path,
                "manager_round_start",
                {"round": round_index, "prompt_chars": len(manager_prompt)},
            )
            emit("role_start", round=round_index, role="manager")

            manager_result = await _run_role_episode(
                manager_agent,
                manager_prompt,
                env,
                manager_budget,
                live_trajectory_path=str(round_dir / "manager_raw_trajectory.jsonl"),
                check=gate.check_context(round_index, "manager"),
            )
            _save_role_result(
                round_dir,
                "manager",
                manager_result,
                episode_root=log_dir / "manager_episodes",
            )
            if manager_result.status == "cancelled":
                gate.abort_reason = "user_cancelled"
                _append_event(
                    events_path,
                    "role_harness_cancelled",
                    {
                        "round": round_index,
                        "phase": "manager",
                        **_episode_event_fields(manager_result, event_status="cancelled"),
                    },
                )
                break
            manager_failure = classify_agent_runtime_failure(manager_result)
            if manager_failure is not None:
                recoverable_timeout = manager_failure.kind == "timeout"
                plan_text = (
                    ("Next: invalid\n\nReason:\n" if recoverable_timeout else "Next: blocked\n\nReason:\n")
                    + manager_failure.user_message
                    if config.prompt_language == "en"
                    else ("下一步: 无效\n\n原因:\n" if recoverable_timeout else "下一步: 阻塞\n\n阻塞原因:\n")
                    + manager_failure.user_message
                )
                record = ManagedRound(
                    round_index=round_index,
                    next_step=MANAGER_NEXT_INVALID if recoverable_timeout else MANAGER_NEXT_BLOCKED,
                    plan_text=plan_text,
                    harness_feedback=manager_failure.user_message,
                    task_state=current_task_state,
                    task_contract=current_task_contract,
                    manager_status=_failed_episode_status(
                        manager_result, manager_failure.user_message
                    ),
                    auditor_status={"invalid_plan": True} if recoverable_timeout else {},
                )
                _write_local(round_dir / "manager_plan.txt", plan_text)
                _write_local(round_dir / "harness_feedback.txt", manager_failure.user_message)
                rounds.append(record)
                await _record_round(env, config, role_dir, events_path, record)
                _append_event(
                    events_path,
                    "agent_runtime_failed",
                    {
                        "round": round_index,
                        "phase": "manager",
                        "kind": manager_failure.kind,
                        "message": manager_failure.message,
                        **_episode_event_fields(
                            manager_result,
                            event_status="failed",
                            error_message=manager_failure.user_message,
                        ),
                    },
                )
                emit(
                    "role_done",
                    round=round_index,
                    role="manager",
                    status="failed",
                    duration_ms=manager_result.duration_ms,
                    error=manager_failure.user_message,
                )
                if recoverable_timeout:
                    if await _human_gate(gate, "progress", round_index, current_task_state):
                        break
                    continue
                gate.abort_reason = manager_failure.abort_reason
                gate.failure_reason = manager_failure.user_message
                break
            plan_text = extract_role_manager_plan_text(_visible_output(manager_result)).strip()
            if not plan_text:
                plan_text = (
                    "Next: blocked\n\nReason:\nThe manager produced no readable natural-language output."
                    if config.prompt_language == "en"
                    else "下一步: 阻塞\n\n阻塞原因:\n任务管理器没有产生可读取的自然语言输出。"
                )
            current_task_state = extract_role_task_state(plan_text, fallback=current_task_state)
            current_task_contract = extract_role_task_contract(plan_text, fallback=current_task_contract)
            related_report_refs = extract_related_report_refs(plan_text)
            _write_local(round_dir / "manager_plan.txt", plan_text)
            _write_local(round_dir / "task_state.txt", current_task_state)
            _write_local(round_dir / "task_contract.txt", current_task_contract)
            await _write_remote_round_text(env, config, round_index, "manager_plan.txt", plan_text)
            await _write_remote_round_text(env, config, round_index, "task_state.txt", current_task_state)
            await _write_remote_round_text(env, config, round_index, "task_contract.txt", current_task_contract)

            next_step = _effective_next_step(parse_role_manager_next_step(plan_text))
            last_plan = plan_text
            _checkpoint_phase(
                phase="manager_done",
                next_step=next_step,
                plan_text=plan_text,
                executor_output=executor_output,
                related_report_refs=related_report_refs,
            )
            _append_event(
                events_path,
                "manager_round_done",
                {
                    "round": round_index,
                    "next_step": next_step,
                    "plan_chars": len(plan_text),
                    "task_state_chars": len(current_task_state),
                    "task_contract_chars": len(current_task_contract),
                    "related_report_refs": related_report_refs,
                    **_episode_event_fields(manager_result, event_status="completed"),
                },
            )
            emit(
                "role_done",
                round=round_index,
                role="manager",
                status=manager_result.status,
                duration_ms=manager_result.duration_ms,
                next_step=next_step,
            )

        if next_step == MANAGER_NEXT_DONE:
            if _latest_auditor_is_clean_complete(rounds, language=config.prompt_language):
                gate.completion_satisfied = True
                rounds.append(
                    ManagedRound(
                        round_index=round_index,
                        next_step=next_step,
                        plan_text=plan_text,
                        task_state=current_task_state,
                        task_contract=current_task_contract,
                        related_report_refs=related_report_refs,
                    )
                )
                await _record_round(env, config, role_dir, events_path, rounds[-1])
                if await _human_gate(gate, "completed", round_index, current_task_state):
                    break
                continue

            # Completion is not accepted unless it is grounded in a previous
            # clean auditor report. The synthetic audit gets fed back into the
            # next manager turn as a repair signal.
            repair_report = _invalid_completion_feedback(config.prompt_language)
            record = ManagedRound(
                round_index=round_index,
                next_step=MANAGER_NEXT_INVALID,
                plan_text=plan_text,
                harness_feedback=repair_report,
                task_state=current_task_state,
                task_contract=current_task_contract,
                related_report_refs=related_report_refs,
                auditor_status={"invalid_completion": True},
            )
            _write_local(round_dir / "harness_feedback.txt", repair_report)
            await _write_remote_round_text(env, config, round_index, "harness_feedback.txt", repair_report)
            rounds.append(record)
            await _record_round(env, config, role_dir, events_path, record)
            if await _human_gate(gate, "progress", round_index, current_task_state):
                break
            continue

        if next_step == MANAGER_NEXT_BLOCKED:
            rounds.append(
                ManagedRound(
                    round_index=round_index,
                    next_step=next_step,
                    plan_text=plan_text,
                    task_state=current_task_state,
                    task_contract=current_task_contract,
                    related_report_refs=related_report_refs,
                )
            )
            await _record_round(env, config, role_dir, events_path, rounds[-1])
            if await _human_gate(gate, "blocked", round_index, current_task_state):
                break
            continue

        if next_step == MANAGER_NEXT_ASK:
            # The manager needs a human decision/input to proceed (e.g. the
            # task says "ask me next step"). This is a harness-level gate, not a
            # subtask: record the round and raise a human dialog with the
            # manager's question; the answer is injected into the next round.
            question = extract_role_manager_question(plan_text)
            answers = extract_role_manager_answer_choices(plan_text)
            rounds.append(
                ManagedRound(
                    round_index=round_index,
                    next_step=next_step,
                    plan_text=plan_text,
                    task_state=current_task_state,
                    task_contract=current_task_contract,
                    related_report_refs=related_report_refs,
                )
            )
            await _record_round(env, config, role_dir, events_path, rounds[-1])
            if await _human_gate(gate, "ask", round_index, current_task_state, question=question, answers=answers):
                break
            continue

        if next_step == MANAGER_NEXT_INVALID:
            # Bad route output is treated like a auditor finding so the next
            # manager turn has an explicit, auditable correction signal.
            repair_report = _invalid_plan_feedback(config.prompt_language)
            record = ManagedRound(
                round_index=round_index,
                next_step=MANAGER_NEXT_INVALID,
                plan_text=plan_text,
                harness_feedback=repair_report,
                task_state=current_task_state,
                task_contract=current_task_contract,
                related_report_refs=related_report_refs,
                auditor_status={"invalid_plan": True},
            )
            _write_local(round_dir / "harness_feedback.txt", repair_report)
            await _write_remote_round_text(env, config, round_index, "harness_feedback.txt", repair_report)
            rounds.append(record)
            await _record_round(env, config, role_dir, events_path, record)
            if await _human_gate(gate, "progress", round_index, current_task_state):
                break
            continue

        executor_agent, executor_budget = _executor_binding(
            next_step=next_step,
            gui_executor_agent=gui_executor_agent,
            cli_executor_agent=cli_executor_agent,
            gui_executor_budget=gui_executor_budget,
            cli_executor_budget=cli_executor_budget,
        )
        auditor_for_step = gui_auditor_agent if next_step == MANAGER_NEXT_GUI else cli_auditor_agent
        related_auditor_reports = format_related_auditor_reports(
            rounds,
            related_report_refs,
            max_chars=config.role_verified_context_chars,
            language=config.prompt_language,
        )

        # easybutt0n-493 slice B1, build points 3, 4 and 6: with the option
        # "ask" a resumed round whose executor re-runs must not silently start
        # it again.  A loss WITHOUT a recorded decision opens the human gate
        # HERE -- BEFORE ``executor_role_start`` below is written -- and the
        # person's decision is appended as a ``lost_executor_decision`` event.
        # The trigger is "a loss without a decision", NOT "a loss found just
        # now": a crash while the gate was open leaves the
        # ``executor_episode_lost`` event standing with no decision, so the
        # next resume asks again; a loss already decided is never asked twice;
        # and a NEW loss in the same round is asked about, once, for itself.
        if _lost_attempt_records and getattr(config, "on_lost_executor", "continue") == "ask":
            pending = []
            for record in _lost_attempt_records:
                # A loss is pending when NO ``lost_executor_decision`` event
                # names it.  The decision stores ``lost_event_ids`` (a list; the
                # gate asks about every pending loss of the round in one gate),
                # so the check reads that list -- a decided loss is never
                # asked twice.
                record_id = str(record.get("lost_event_id") or "")
                decided = any(
                    item.get("event") == "lost_executor_decision"
                    and record_id in [str(value) for value in (item.get("lost_event_ids") or [])]
                    for item in _read_events_for_loss_detection(events_path)
                )
                if not decided:
                    pending.append(record)
            if len(pending) > 1:
                logger.error(
                    "more than one lost executor attempt of round %s has no recorded decision; "
                    "asking about them together rather than opening a second gate",
                    round_index,
                )
            if pending:
                loss_record_path = _lost_attempt_notice(_lost_attempt_records, round_dir)
                question = LOST_EXECUTOR_RESTART_QUESTION[config.prompt_language].format(
                    round=round_index,
                    record=loss_record_path or LOST_EXECUTOR_RECORD_MISSING,
                    tool_calls=sum(int(item.get("tool_calls") or 0) for item in pending),
                )
                answers = list(LOST_EXECUTOR_RESTART_ANSWERS[config.prompt_language])
                # The person's free text arrives as the gate's ``instructions``;
                # ``_human_gate`` also folds it into the carryover for a later
                # manager round.  Build point 4 keeps it in the executor's one
                # section and NOWHERE else, so the carryover side effect is
                # undone below for this gate only.
                _prev_carryover = gate.carryover_instructions
                _prev_instruction_count = len(gate.operator_instructions)
                stopped = await _human_gate(
                    gate, "ask", round_index, current_task_state,
                    question=question, answers=answers, stop_answer=answers[1],
                )
                # The decision event is appended BEFORE a stop break: a stopped
                # run must still carry ``action: "stop"`` naming the loss it
                # decided (build point 4).  Without a hook nothing answered the
                # gate (``last_gate_decision`` stayed None) and NO decision is
                # recorded -- that is what makes the next resume ask again
                # (point 5); a ``needs_human_input`` ending must not look
                # decided.
                decision = gate.last_gate_decision
                if decision is not None:
                    continue_decision = decision.get("action") == "continue"
                    _append_event(
                        events_path,
                        "lost_executor_decision",
                        {
                            "round": round_index,
                            "lost_event_ids": [str(item.get("lost_event_id") or "") for item in pending],
                            "action": "continue" if continue_decision else "stop",
                        },
                    )
                    if continue_decision:
                        _ask_decision_text = str(decision.get("instructions") or "").strip()
                        if _picked_answer(decision) == answers[0]:
                            # The offered answer itself is no note to pass on.
                            _ask_decision_text = "\n".join(_ask_decision_text.splitlines()[:-1]).strip()
                        if str(decision.get("instructions") or "").strip():
                            # Keep the text out of the next manager prompt: it
                            # belongs to this executor's one section, not to the
                            # carryover a later manager round is built around.
                            gate.carryover_instructions = _prev_carryover
                            del gate.operator_instructions[_prev_instruction_count:]
                if stopped:
                    break
                # A "start again" decision runs the executor exactly as slice A
                # did: the kept record, the per-attempt names, the TELL notice --
                # with the person's text added to its one section.  A stop ends
                # the run the way every other stopped ask gate does: no executor
                # starts, no effect is issued.

        # Task prompts receive the manager-maintained state plus only the
        # auditor reports explicitly referenced by the current subtask contract.
        # easybutt0n-493 point 4 (TELL): a resumed executor whose earlier
        # attempt of this same round was cut off gets ONE added section at
        # the end of its prompt, naming the surviving record; every other
        # prompt (ordinary round, executor_done resume) stays byte-equal to
        # before this change.
        executor_prompt = build_role_executor_prompt(
            task=task,
            plan_text=plan_text,
            next_step=next_step,
            task_state=current_task_state,
            task_contract=current_task_contract,
            related_auditor_reports=related_auditor_reports,
            workspace_path=config.workspace_path,
            language=config.prompt_language,
            tool_hint=gateway_tool_hint,
            lost_attempt_record=_lost_attempt_notice(_lost_attempt_records, round_dir),
            human_decision_text=_ask_decision_text or None,
        )
        _write_local(round_dir / "executor_prompt.txt", executor_prompt)
        await _write_remote_round_text(env, config, round_index, "executor_prompt.txt", executor_prompt)
        # easybutt0n-493 points 1-3: consumed from the round-top block, which
        # read the ledger BEFORE the new executor_role_start below lands and
        # BEFORE the prompt above was built.  An ordinary round never has a
        # restored payload, so it never enters there; a resume at
        # executor_done skips detection (points 1 and 5).
        lost_retry_raw_name = _lost_retry_raw_name
        _append_event(
            events_path,
            "executor_role_start",
            {"round": round_index, "role": next_step, "prompt_chars": len(executor_prompt), "budget": _budget_to_dict(executor_budget)},
        )
        emit("role_start", round=round_index, role=f"{next_step}_executor")

        executor_episode_root = log_dir / (
            "gui_executor_episodes" if next_step == MANAGER_NEXT_GUI else "cli_executor_episodes"
        )
        if "executor_done" in restored_phases:
            # The round's effect already ran on the lost worker. Re-running the
            # executor here would issue it a second time -- the exact thing this
            # capability exists to prevent -- so its recorded output is reused.
            executor_result = _restored_executor_result(restored_payload or {})
            executor_final_screenshot = None
            _save_role_result(
                round_dir,
                "executor",
                executor_result,
                episode_root=executor_episode_root,
                final_screenshot=executor_final_screenshot,
            )
        else:
            executor_raw_name = lost_retry_raw_name or "executor_raw_trajectory.jsonl"
            executor_result = await _run_role_episode(
                executor_agent,
                executor_prompt,
                env,
                executor_budget,
                live_trajectory_path=str(round_dir / executor_raw_name),
                check=gate.check_context(round_index, f"{next_step}_executor"),
            )
            # easybutt0n-493 point 2, "never overwrite, never truncate": the
            # raw save below writes ``executor_raw_trajectory.jsonl``.  When a
            # failed KEEP gave this episode another live name, the canonical
            # file still belongs to the LOST attempt.  Move the just-written
            # live stream aside to a per-attempt save name BEFORE the save
            # overwrites it, and save under that other name instead.
            executor_raw_save_name = "executor_raw_trajectory.jsonl"
            if executor_raw_name != "executor_raw_trajectory.jsonl":
                executor_raw_save_name = (
                    f"executor_episode_attempt_{_first_free_executor_episode_attempt(round_dir)}_raw_trajectory.jsonl"
                )
                for live_name, save_name in (
                    (executor_raw_name, executor_raw_save_name),
                    (_normalized_name(executor_raw_name), _normalized_name(executor_raw_save_name)),
                ):
                    live_stream = round_dir / live_name
                    if live_stream.exists():
                        live_stream.replace(round_dir / save_name)
            executor_final_screenshot = (
                await _capture_environment_screenshot(env)
                if next_step == MANAGER_NEXT_GUI
                else None
            )
            _save_role_result(
                round_dir,
                "executor",
                executor_result,
                episode_root=executor_episode_root,
                final_screenshot=executor_final_screenshot,
                raw_trajectory_name=executor_raw_save_name,
            )
        executor_output = _visible_output(executor_result).strip() or "(executor agent produced no readable natural-language output)"
        _write_local(round_dir / "executor_output.txt", executor_output)
        if executor_result.status == "cancelled":
            record = ManagedRound(
                round_index=round_index,
                next_step=next_step,
                plan_text=plan_text,
                executor_output=executor_output,
                task_state=current_task_state,
                task_contract=current_task_contract,
                related_report_refs=related_report_refs,
                executor_status=_episode_status(executor_result),
            )
            rounds.append(record)
            await _record_round(env, config, role_dir, events_path, record)
            gate.abort_reason = "user_cancelled"
            _append_event(
                events_path,
                "role_harness_cancelled",
                {
                    "round": round_index,
                    "phase": "executor",
                    **_episode_event_fields(executor_result, event_status="cancelled"),
                },
            )
            break
        executor_failure = classify_agent_runtime_failure(executor_result)
        if executor_failure is not None:
            recoverable_timeout = executor_failure.kind == "timeout"
            record = ManagedRound(
                round_index=round_index,
                next_step=next_step,
                plan_text=plan_text,
                executor_output=executor_output if recoverable_timeout else "",
                harness_feedback=executor_failure.user_message,
                task_state=current_task_state,
                task_contract=current_task_contract,
                related_report_refs=related_report_refs,
                manager_status=_episode_status(manager_result),
                executor_status=_failed_episode_status(
                    executor_result, executor_failure.user_message
                ),
            )
            _write_local(round_dir / "harness_feedback.txt", executor_failure.user_message)
            rounds.append(record)
            await _record_round(env, config, role_dir, events_path, record)
            _append_event(
                events_path,
                "agent_runtime_failed",
                {
                    "round": round_index,
                    "phase": "executor",
                    "kind": executor_failure.kind,
                    "message": executor_failure.message,
                    **_episode_event_fields(
                        executor_result,
                        event_status="failed",
                        error_message=executor_failure.user_message,
                    ),
                },
            )
            emit(
                "role_done",
                round=round_index,
                role=f"{next_step}_executor",
                status="failed",
                duration_ms=executor_result.duration_ms,
                error=executor_failure.user_message,
            )
            if recoverable_timeout:
                if await _human_gate(gate, "progress", round_index, current_task_state):
                    break
                continue
            gate.abort_reason = executor_failure.abort_reason
            gate.failure_reason = executor_failure.user_message
            break
        await _write_remote_round_text(env, config, round_index, "executor_output.txt", executor_output)
        _append_event(
            events_path,
            "executor_role_done",
            {
                "round": round_index,
                "role": next_step,
                "output_chars": len(executor_output),
                **_episode_event_fields(executor_result, event_status="completed"),
            },
        )
        emit(
            "role_done",
            round=round_index,
            role=f"{next_step}_executor",
            status=executor_result.status,
            duration_ms=executor_result.duration_ms,
        )
        # The round's effect has now been issued. Record that durably BEFORE the
        # auditor runs, so a loss anywhere after this point resumes the round
        # without running the executor again.
        _checkpoint_phase(
            phase="executor_done",
            next_step=next_step,
            plan_text=plan_text,
            executor_output=executor_output,
            related_report_refs=related_report_refs,
        )

        # The auditor audits only the just-finished subtask. Its natural
        # language report becomes the trusted intermediate state for later rounds.
        auditor_prompt = build_role_auditor_prompt(
            task=task,
            plan_text=plan_text,
            executor_output=executor_output,
            next_step=next_step,
            task_state=current_task_state,
            task_contract=current_task_contract,
            related_auditor_reports=related_auditor_reports,
            workspace_path=config.workspace_path,
            max_executor_output_chars=config.auditor_output_chars,
            language=config.prompt_language,
            # easybutt0n-493 point 5: ONE line naming the lost attempt's
            # record file, so this round's auditor can explain what it finds.
            lost_attempt_record=_lost_attempt_notice(_lost_attempt_records, round_dir),
        )
        _write_local(round_dir / "auditor_input.txt", auditor_prompt)
        await _write_remote_round_text(env, config, round_index, "auditor_input.txt", auditor_prompt)
        _append_event(
            events_path,
            "auditor_role_start",
            {"round": round_index, "role": next_step, "prompt_chars": len(auditor_prompt), "budget": _budget_to_dict(auditor_budget)},
        )
        emit("role_start", round=round_index, role=f"{next_step}_auditor")

        auditor_episode_root = log_dir / (
            "gui_auditor_episodes" if next_step == MANAGER_NEXT_GUI else "cli_auditor_episodes"
        )
        if "auditor_done" in restored_phases:
            # The auditor already reported on the lost worker; its report is part
            # of the restored checkpoint, so it is reused rather than re-run.
            auditor_result = _restored_auditor_result(restored_payload or {})
            auditor_final_screenshot = None
            _save_role_result(
                round_dir,
                "auditor",
                auditor_result,
                episode_root=auditor_episode_root,
                final_screenshot=auditor_final_screenshot,
            )
        else:
            auditor_result = await _run_role_episode(
                auditor_for_step,
                auditor_prompt,
                env,
                auditor_budget,
                live_trajectory_path=str(round_dir / "auditor_raw_trajectory.jsonl"),
                check=gate.check_context(round_index, f"{next_step}_auditor"),
            )
            auditor_final_screenshot = (
                await _capture_environment_screenshot(env)
                if next_step == MANAGER_NEXT_GUI
                else None
            )
            _save_role_result(
                round_dir,
                "auditor",
                auditor_result,
                episode_root=auditor_episode_root,
                final_screenshot=auditor_final_screenshot,
            )
        if auditor_result.status == "cancelled":
            record = ManagedRound(
                round_index=round_index,
                next_step=next_step,
                plan_text=plan_text,
                executor_output=executor_output,
                task_state=current_task_state,
                task_contract=current_task_contract,
                related_report_refs=related_report_refs,
                executor_status=_episode_status(executor_result),
                auditor_status=_episode_status(auditor_result),
            )
            rounds.append(record)
            await _record_round(env, config, role_dir, events_path, record)
            gate.abort_reason = "user_cancelled"
            _append_event(
                events_path,
                "role_harness_cancelled",
                {
                    "round": round_index,
                    "phase": "auditor",
                    **_episode_event_fields(auditor_result, event_status="cancelled"),
                },
            )
            break
        auditor_failure = classify_agent_runtime_failure(auditor_result)
        if auditor_failure is not None:
            recoverable_timeout = auditor_failure.kind == "timeout"
            record = ManagedRound(
                round_index=round_index,
                next_step=next_step,
                plan_text=plan_text,
                executor_output=executor_output,
                harness_feedback=auditor_failure.user_message,
                task_state=current_task_state,
                task_contract=current_task_contract,
                related_report_refs=related_report_refs,
                manager_status=_episode_status(manager_result),
                executor_status=_episode_status(executor_result),
                auditor_status=_failed_episode_status(
                    auditor_result, auditor_failure.user_message
                ),
            )
            _write_local(round_dir / "harness_feedback.txt", auditor_failure.user_message)
            rounds.append(record)
            await _record_round(env, config, role_dir, events_path, record)
            _append_event(
                events_path,
                "agent_runtime_failed",
                {
                    "round": round_index,
                    "phase": "auditor",
                    "kind": auditor_failure.kind,
                    "message": auditor_failure.message,
                    **_episode_event_fields(
                        auditor_result,
                        event_status="failed",
                        error_message=auditor_failure.user_message,
                    ),
                },
            )
            emit(
                "role_done",
                round=round_index,
                role=f"{next_step}_auditor",
                status="failed",
                duration_ms=auditor_result.duration_ms,
                error=auditor_failure.user_message,
            )
            if recoverable_timeout:
                if await _human_gate(gate, "progress", round_index, current_task_state):
                    break
                continue
            gate.abort_reason = auditor_failure.abort_reason
            gate.failure_reason = auditor_failure.user_message
            break
        if "auditor_done" in restored_phases and auditor_report:
            # The restored checkpoint already holds the normalized report, so the
            # format-repair pass must not run again: it exists to fix a malformed
            # fresh report, not to re-derive a recorded one.
            auditor_status = _episode_status(auditor_result)
        else:
            auditor_report, auditor_status = await _auditor_report_with_format_repair(
                env=env,
                config=config,
                round_dir=round_dir,
                events_path=events_path,
                # By default, repair uses the same concrete GUI/CLI auditor that
                # produced the report. Callers may still provide an explicit
                # override for compatibility or backend specialization.
                format_repair_agent=auditor_format_repair_agent or auditor_for_step,
                auditor_budget=auditor_budget,
                primary_result=auditor_result,
                round_index=round_index,
                episode_root=auditor_episode_root,
                check=gate.check_context(round_index, "auditor_format_repair"),
            )
        repair_status = auditor_status.get("format_repair_status")
        if isinstance(repair_status, dict) and repair_status.get("status") == "cancelled":
            record = ManagedRound(
                round_index=round_index,
                next_step=next_step,
                plan_text=plan_text,
                executor_output=executor_output,
                task_state=current_task_state,
                task_contract=current_task_contract,
                related_report_refs=related_report_refs,
                executor_status=_episode_status(executor_result),
                auditor_status=auditor_status,
            )
            rounds.append(record)
            await _record_round(env, config, role_dir, events_path, record)
            gate.abort_reason = "user_cancelled"
            _append_event(
                events_path,
                "role_harness_cancelled",
                {
                    "round": round_index,
                    "phase": "auditor_format_repair",
                    "status": "cancelled",
                    "episode_status": repair_status,
                },
            )
            break
        _write_local(round_dir / "auditor_report.txt", auditor_report)
        await _write_remote_round_text(env, config, round_index, "auditor_report.txt", auditor_report)
        # Record the audit durably too: a loss between here and ``_record_round``
        # would otherwise leave only the executor_done checkpoint, and the
        # resumed round would re-audit work the lost worker had already audited.
        _checkpoint_phase(
            phase="auditor_done",
            next_step=next_step,
            plan_text=plan_text,
            executor_output=executor_output,
            auditor_report=auditor_report,
            related_report_refs=related_report_refs,
        )

        record = _completed_round_record(
            round_index=round_index,
            next_step=next_step,
            plan_text=plan_text,
            executor_output=executor_output,
            auditor_report=auditor_report,
            task_state=current_task_state,
            task_contract=current_task_contract,
            related_report_refs=related_report_refs,
            executor_result=executor_result,
            auditor_status=auditor_status,
        )
        rounds.append(record)
        await _record_round(env, config, role_dir, events_path, record)
        _append_event(
            events_path,
            "auditor_role_done",
            {
                "round": round_index,
                "role": next_step,
                "report_chars": len(auditor_report),
                **_episode_event_fields(auditor_result, event_status="completed"),
            },
        )
        audit = parse_audit_report(auditor_report, round_index, language=config.prompt_language)
        emit(
            "role_done",
            round=round_index,
            role=f"{next_step}_auditor",
            status=auditor_result.status,
            duration_ms=auditor_result.duration_ms,
            audit_status=audit.status,
            integrity_status=audit.integrity_status,
            contract_audit_status=audit.contract_audit_status,
        )
        # A clean, complete audit verifies the deliverable. Stop here instead of
        # spending another manager round (and whatever it routes) on a task the
        # auditor already verified. This is the same predicate the manager's own
        # ``Next: done`` request is held to below, so it cannot accept more than
        # completion already required: a report that is not clean AND complete
        # falls through to the ordinary progress gate, unchanged.
        if _latest_auditor_is_clean_complete(rounds, language=config.prompt_language):
            gate.completion_satisfied = True
            _append_event(
                events_path,
                "completion_accepted_at_clean_audit",
                {
                    "round": round_index,
                    "role": next_step,
                    "audit_status": audit.status,
                    "integrity_status": audit.integrity_status,
                    "contract_audit_status": audit.contract_audit_status,
                },
            )
            if await _human_gate(gate, "completed", round_index, current_task_state):
                break
            continue
        if await _human_gate(gate, "progress", round_index, current_task_state):
            break

    elapsed = time.monotonic() - started
    final = _final_report(
        task=task,
        rounds=rounds,
        completion_satisfied=gate.completion_satisfied,
        abort_reason=gate.abort_reason,
        last_plan=last_plan,
        task_state=current_task_state,
        task_contract=current_task_contract,
        # Report the live budget, not the configured increment: after a resume
        # (or an operator granting extra rounds) they differ, and the ratio
        # rendered next to ``rounds_run`` must use the same denominator the
        # loop actually enforced.
        max_rounds=max(1, gate.round_budget),
        elapsed_seconds=elapsed,
        final_response=gate.final_response,
        failure_reason=gate.failure_reason,
    )
    _write_local(role_dir / "report.json", json.dumps(final, ensure_ascii=False, indent=2) + "\n")
    _write_local(log_dir / "report.json", json.dumps(final, ensure_ascii=False, indent=2) + "\n")
    transcript = format_management_history(rounds, include_empty=True, max_chars=200_000)
    _write_local(role_dir / "orchestration_transcript.txt", transcript)
    _merge_episode_logs(log_dir)
    await _write_remote_text(env, f"{config.harness_dir.rstrip('/')}/report.json", json.dumps(final, ensure_ascii=False, indent=2))
    await _write_remote_text(
        env,
        f"{config.harness_dir.rstrip('/')}/orchestration/report.json",
        json.dumps(final, ensure_ascii=False, indent=2),
    )
    await _write_remote_text(env, f"{config.harness_dir.rstrip('/')}/orchestration/orchestration_transcript.txt", transcript)
    # easybutt0n-450: the completion authority's ruling on this attempt, stamped
    # by the harness alone and only here, where the authority has actually
    # decided.  ``basis`` cites the check_result records the decision rests
    # on (every check executed for this run and attempt).  A crash boundary
    # never reaches this line, so a run that died before a ruling carries no
    # verification at all rather than a guessed one.
    _stamp_verification(
        gate,
        round_index=(rounds[-1].round_index if rounds else round_index),
    )
    _append_event(events_path, "role_harness_done", final)
    # Push the final report.json to fleet-admin when configured.  This is a
    # best-effort side-car; any failure must not alter the already-written
    # local report.
    try:
        from .fleet.reporter import post_report

        post_report(config.runs_root, config.log_dir)
    except Exception:
        logger.exception("fleet report hook failed; dropping telemetry")
    # MSCE experience layer (Phase 1): persist valued L1 traces beside the
    # ledger once the final report is durably written. Never-fatal by
    # contract: gated off by default (off runs stay byte-identical), local
    # files only (no network, no LLM call), and any capture failure is
    # recorded as a non-fatal event rather than affecting the finished run.
    try:
        from .experience.capture import (
            experience_enabled,
            persist_run_experience,
            run_dir_for_log_dir,
        )

        if experience_enabled(config):
            capture_result = persist_run_experience(
                rounds=rounds,
                report=final,
                config=config,
                run_dir=run_dir_for_log_dir(log_dir),
            )
            _append_event(
                events_path,
                "experience_captured",
                {
                    "run_id": capture_result.run_id,
                    "rounds_captured": capture_result.rounds_captured,
                    "records_written": capture_result.written,
                    "skipped_duplicates": capture_result.skipped_duplicates,
                    "dropped": capture_result.dropped,
                    "terminal_reward": capture_result.terminal_reward,
                    "reward_reason": capture_result.reward_reason,
                },
            )
    except Exception as exc:  # experience capture must never fail a run
        logger.exception("experience capture failed; run report unaffected")
        try:
            _append_event(
                events_path,
                "experience_capture_failed",
                {"error": type(exc).__name__},
            )
        except Exception:
            logger.debug("experience_capture_failed event append failed", exc_info=True)
    emit(
        "run_done",
        status=final["status"],
        completion_satisfied=final["completion_satisfied"],
        abort_reason=final["abort_reason"],
        rounds_run=final["rounds_run"],
        elapsed_seconds=final["elapsed_seconds"],
        report_path=str(log_dir / "report.json"),
    )
    return final


def _discard_progress(*_args: Any, **_kwargs: Any) -> None:
    """Default ``emit`` for gate contexts built without a progress sink."""


def _mark_cancelled(ctx: _GateContext) -> None:
    """Record an operator cancellation raised while the reply was being written.

    Completion is cleared too: `_final_report` ranks it above the abort reason, so
    a cancelled run would otherwise still be reported as complete.
    """
    ctx.abort_reason = "user_cancelled"
    ctx.completion_satisfied = False


@dataclass
class _GateContext:
    """Context + evolving state for the end-of-round human gate.

    Bundles the run-scoped dependencies (hook, task, rounds, paths, config) with
    the loop state the gate updates (round budget, completion, abort reason,
    carryover instructions). The gate is thus a single module-level function the
    run loop calls directly, reading results straight back from this object, with no
    thin wrapper and no return-then-reassign dance.
    """

    human_hook: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None
    task: str
    rounds: list[ManagedRound]
    log_dir: Path
    config: HarnessConfig
    events_path: Path
    round_budget: int
    # The gate writes the user-facing reply before asking the operator to decide,
    # so it needs the pieces an episode requires.
    env: Environment | None = None
    role_dir: Path | None = None
    response_agent: AgentAdapter | None = None
    emit: Callable[..., None] = field(default=_discard_progress)
    completion_satisfied: bool = False
    abort_reason: str = ""
    carryover_instructions: str = ""
    # Dashboard follow-ups are authoritative user input.  ``carryover`` is
    # consumed by the next Manager round, while this history remains available
    # to the final-response role so reply-specific requirements are not lost.
    operator_instructions: list[str] = field(default_factory=list)
    # Round that already attempted a reply, so one gate cannot write a round's
    # reply artifacts twice (which would corrupt the saved trajectory metadata).
    response_round: int = 0
    final_response: str = ""
    # A terminal agent/provider failure is not a task-planning decision.  Keep
    # its actionable cause separate from ``abort_reason`` so Supervisor/Web can
    # show the provider's real message instead of a generic round-limit gate.
    failure_reason: str = ""
    # easybutt0n-450: the ``event_id`` of every ``check_result`` the harness
    # stamped for this run and attempt, in execution order.  It is the
    # ``basis`` the completion authority's ``verification`` record cites.
    check_result_ids: list[str] = field(default_factory=list)
    run_id: str = ""
    # easybutt0n-493 slice B1: the decision dict the human hook returned to
    # the LAST gate call (or None until one ran with a hook).  The "ask"
    # lost-executor gate reads the person's free text back from it after a
    # "continue"; every other gate caller ignores the field.
    last_gate_decision: dict[str, Any] | None = None

    def check_context(self, round_index: int, role: str) -> _EpisodeCheckContext:
        """Name the role episode about to run, with the harness's own label.

        ``role`` must be the very string the loop passes to
        ``emit("role_start", role=...)`` for this episode, so the
        ``check_result`` carries the harness-emitted label and never one
        inferred from the command, a path or the adapter.
        """
        return _EpisodeCheckContext(
            events_path=self.events_path,
            run_id=self.run_id,
            attempt=_attempt_of(self.config),
            round=round_index,
            role=role,
            on_recorded=self.check_result_ids.append,
        )

    def _verification_payload(self, *, round_index: int) -> dict[str, Any]:
        state = VERIFIED_STATE if self.completion_satisfied else NOT_VERIFIED_STATE
        return {
            "type": VERIFICATION_EVENT,
            "run_id": self.run_id,
            "attempt": _attempt_of(self.config),
            "round": round_index,
            "verification_state": state,
            "authority": "harness",
            "basis": list(self.check_result_ids),
        }


def _attempt_of(config: HarnessConfig) -> int:
    # easybutt0n-450: ``HarnessConfig.attempt`` (plumbed from the launcher's
    # ``--attempt``); a missing or malformed value on an older config object
    # is attempt 1, never an exception in the middle of a run.
    raw = getattr(config, "attempt", 1)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return 1
    return raw


def _picked_answer(decision: dict[str, Any]) -> str:
    """The last line of the operator's text: queued notes come before the answer."""

    lines = str(decision.get("instructions") or "").strip().splitlines()
    return lines[-1].strip() if lines else ""


async def _human_gate(ctx: _GateContext, outcome: str, round_index: int, task_state: str, question: str = "", answers: list[str] | None = None, stop_answer: str = "") -> bool:
    """End-of-round human-in-the-loop gate; mutates ``ctx``, returns True to stop.

    ``outcome`` is this round's result (``completed`` / ``blocked`` / ``ask`` /
    ``progress``). With a hook, the dashboard decides whether to raise a gate
    (completion, max rounds, blocked, manager asking the user, or repeated
    failures) and whether to continue or stop. ``ask`` always needs a human, so
    without a hook the run stops (no channel to answer). On "continue" the gate
    reopens / extends the budget and stores any injected instructions (including
    the human's answer to an ``ask``) on ``ctx``.

    ``stop_answer`` names the one offered answer that means stop.  The dashboard
    sends a clicked answer as "continue" with the answer as its text, so without
    this a click on "Stop the run" would go on (easybutt0n-493).  Only a gate
    INSIDE a round names one: that round has not ended, so the round limit is
    not reached yet, and the answer must neither grant rounds nor end the run
    as out of rounds.  The limit is judged at that round's own end.
    """
    reached_max = (
        not stop_answer and not ctx.completion_satisfied and round_index >= ctx.round_budget
    )
    # `ctx.abort_reason` is only assigned below, so the reason is derived here to
    # keep "ran out of rounds" distinguishable from "blocked" in the reply. `ask`
    # is excluded: the manager is asking a mid-task question, so the run is not
    # ending and a reply written here would be discarded on the answer.
    ending = (
        ""
        if ctx.completion_satisfied
        else "manager_blocked"
        if outcome == "blocked"
        else "max_rounds_exhausted"
        if reached_max
        else None
    )

    # Written before the operator is asked anything, so the decision to accept the
    # result or push the run further is made against the actual answer.
    if ending is not None and await _write_final_response(ctx, round_index, task_state, ending):
        _mark_cancelled(ctx)
        return True

    if ctx.human_hook is None:
        if ctx.completion_satisfied:
            return True
        if outcome == "blocked":
            ctx.abort_reason = "manager_blocked"
            return True
        if outcome == "ask":
            # Nothing can answer the question, so this ending is only known here.
            ctx.abort_reason = "needs_human_input"
            if await _write_final_response(ctx, round_index, task_state, ctx.abort_reason):
                _mark_cancelled(ctx)
            return True
        if reached_max:
            ctx.abort_reason = "max_rounds_exhausted"
            return True
        return False

    decision = await ctx.human_hook(
        {
            "phase": "end_of_round",
            "outcome": outcome,
            "reached_max": reached_max,
            "round_index": round_index,
            "task": ctx.task,
            "task_state": task_state,
            "question": question,
            "answers": list(answers or []),
            "final_response": ctx.final_response,
            "rounds": [asdict(item) for item in ctx.rounds],
            "log_dir": str(ctx.log_dir),
        }
    )
    decision = decision if isinstance(decision, dict) else {}
    if stop_answer and _picked_answer(decision) == stop_answer:
        decision = {**decision, "action": "stop"}
    ctx.last_gate_decision = decision
    instructions = str(decision.get("instructions") or "").strip()
    if instructions:
        # Join, the way the round-start claim does, instead of assigning over
        # the carryover: on a restored round the manager episode is skipped, so
        # a carried instruction is still waiting here when this gate runs, and
        # an assignment would replace it before any live manager round saw it.
        # Earlier carried instructions come first and the note is appended;
        # empty parts are skipped, so an empty carryover yields exactly the note.
        ctx.carryover_instructions = "\n".join(
            part for part in [ctx.carryover_instructions, instructions] if part
        )
        ctx.operator_instructions.append(instructions)
    action = str(decision.get("action") or "continue")

    # easybutt0n-440: a run told to finish WITHOUT asking (on_finish="end")
    # ends here, on its own.  The gate already decided HOW it ended -- done
    # with valid result files, or failed with one of the end reasons --
    # and never opened an approval.  The manager only has to carry that
    # decision into the run's report, so the report and the queue entry say
    # the same thing.
    if decision.get("finished_without_asking"):
        end_outcome = str(decision.get("end_outcome") or "done")
        end_reason = str(decision.get("end_reason") or "").strip()
        if end_outcome == "failed":
            # The reason is BOTH the abort reason and the failure reason:
            # the report's status is derived from the abort reason, and the
            # failure reason is what the launcher reads to decide whether a
            # successor entry is created (never, for these reasons).
            ctx.abort_reason = end_reason or "needs_human"
            ctx.failure_reason = end_reason or ctx.failure_reason
            # The completion authority already ruled "completed" for this
            # round (it is what produced the "completed" outcome the gate
            # decided on), so `completion_satisfied` is True by the time the
            # gate sees it.  A FAILED end must clear it: a run whose result
            # file is missing or invalid did NOT satisfy its task, and the
            # report has to say so.  Without this reset the flag outranks
            # the end reason in `_final_report` (status "complete"), and the
            # launcher reads `completion_satisfied` and marks the entry
            # DONE -- which is exactly the defect docs/queue.md promises
            # against ("otherwise it ends failed").
            ctx.completion_satisfied = False
        else:
            # The run finished and its result files check out: it is DONE.
            # The completion authority already ruled that the task is
            # satisfied (that is what produced the "completed" outcome), so
            # the report says "complete" -- and the reason says why the run
            # did not open the approval.
            ctx.abort_reason = ""
            ctx.failure_reason = ""
            ctx.completion_satisfied = True
        await _write_final_response(ctx, round_index, task_state, ctx.abort_reason or "completed")
        return True

    if action == "stop":
        if reached_max:
            ctx.abort_reason = "max_rounds_exhausted"
        elif outcome == "blocked":
            ctx.abort_reason = "manager_blocked"
        elif outcome == "ask":
            ctx.abort_reason = "human_abort"
        elif not ctx.completion_satisfied:
            ctx.abort_reason = "human_abort"
        # The operator can stop on a round the harness did not treat as an ending
        # (an `ask` or repeated-failure gate), which leaves no reply written yet.
        if await _write_final_response(ctx, round_index, task_state, ctx.abort_reason):
            _mark_cancelled(ctx)
        return True

    # continue: reopen / extend the budget when we were about to finish. The reply
    # just shown describes a run that is no longer over, so it is discarded and
    # rewritten at whatever ending comes next.
    if ctx.final_response:
        ctx.final_response = ""
        await _discard_final_response(ctx)
    if outcome == "completed":
        ctx.completion_satisfied = False
    if reached_max or outcome in ("completed", "blocked"):
        # The hook is an injected callback (dashboard, tests, embedders), so its
        # value is validated rather than coerced: a non-numeric or out-of-range
        # answer falls back to the configured budget instead of raising inside
        # the loop or granting an unbounded number of rounds.
        extra = _extra_rounds(decision.get("extra_rounds")) or max(1, ctx.config.max_total_episodes or 1)
        # Always grant at least one more round: clamping to MAX_ROUNDS must not
        # produce a budget below the current round, which would end the run
        # immediately after the operator asked to continue.
        ctx.round_budget = max(round_index + 1, min(round_index + extra, MAX_ROUNDS))
        _append_event(
            ctx.events_path,
            "human_continue_after_finish",
            {
                "round": round_index,
                "outcome": outcome,
                "extra_rounds": extra,
                "round_budget": ctx.round_budget,
            },
        )
    return False


def _extra_rounds(value: Any) -> int:
    """Return a validated extra-round grant, or 0 when unusable."""

    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, str):
        try:
            value = int(value.strip(), 10)
        except ValueError:
            return 0
    if not isinstance(value, int) or value <= 0:
        return 0
    return min(value, MAX_ROUNDS)


def _executor_binding(
    *,
    next_step: RoleNextStep,
    gui_executor_agent: AgentAdapter,
    cli_executor_agent: AgentAdapter,
    gui_executor_budget: EpisodeBudget,
    cli_executor_budget: EpisodeBudget,
) -> tuple[AgentAdapter, EpisodeBudget]:
    if next_step == MANAGER_NEXT_GUI:
        return gui_executor_agent, gui_executor_budget
    return cli_executor_agent, cli_executor_budget


async def _run_role_episode(
    agent: AgentAdapter,
    prompt: str,
    env: Environment,
    budget: EpisodeBudget,
    *,
    live_trajectory_path: str | None = None,
    check: _EpisodeCheckContext | None = None,
) -> EpisodeResult:
    """Normalize cooperative cancellation for every adapter implementation.

    ``check`` (easybutt0n-450) names the role episode the harness is opening
    with the harness's own label for it.  When given, exactly one
    ``check_result`` record is appended for this episode -- whatever its
    outcome -- carrying that label verbatim, the command and exit code the
    adapter reported, and the wall-clock bounds around the episode.  The
    record holds no output, environment or diagnostic body.
    """
    started = time.monotonic()
    started_at = time.time()
    try:
        result = await agent.run_episode(
            prompt,
            env,
            budget,
            live_trajectory_path=live_trajectory_path,
        )
    except asyncio.CancelledError:
        result = EpisodeResult(
            status="cancelled",
            error="Execution cancelled by operator",
            duration_ms=int((time.monotonic() - started) * 1000),
            metadata={"cancelled": True},
        )
        if check is not None:
            _record_check_result(check, result, started_at=started_at)
        return result
    if check is not None:
        _record_check_result(check, result, started_at=started_at)
    return result


@dataclass(frozen=True)
class _EpisodeCheckContext:
    """Where and under what identity a role episode's ``check_result`` lands."""

    events_path: Path
    run_id: str
    attempt: int
    round: int
    role: str
    on_recorded: Callable[[str], None] | None = None


def _record_check_result(
    check: _EpisodeCheckContext,
    result: EpisodeResult,
    *,
    started_at: float,
) -> dict[str, Any]:
    """Append the harness's ``check_result`` for one executed role episode.

    ``role`` is the harness's own label for the episode (the very string it
    emitted as ``role_start``), never inferred from the command, a path or
    the adapter.  ``command`` and ``exit_code`` are whatever the adapter put
    in the episode metadata -- an adapter that runs no shell command (the
    manager, the auditors, the final reply) reports no exit code, which is
    recorded as ``None`` rather than a fabricated 0.  Nothing else from the
    result travels: no output, error text, environment or diagnostics.
    """
    metadata = result.metadata if isinstance(result.metadata, dict) else {}
    command = metadata.get("command")
    exit_code = metadata.get("exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        exit_code = None
    payload = {
        "type": CHECK_RESULT_EVENT,
        "run_id": check.run_id,
        "attempt": check.attempt,
        "round": check.round,
        "role": check.role,
        "command": command if isinstance(command, str) else None,
        "exit_code": exit_code,
        "started_at": started_at,
        "ended_at": time.time(),
    }
    try:
        record = _append_harness_event(check.events_path, CHECK_RESULT_EVENT, payload)
    except Exception:  # the check record is telemetry; it must never fail the episode
        logger.exception("check_result event append failed")
        return payload
    if check.on_recorded is not None:
        event_id = str(record.get("event_id") or "")
        if event_id:
            try:
                check.on_recorded(event_id)
            except Exception:
                logger.debug("check_result listener failed", exc_info=True)
    return record


async def _auditor_report_with_format_repair(
    *,
    env: Environment,
    config: HarnessConfig,
    round_dir: Path,
    events_path: Path,
    format_repair_agent: AgentAdapter,
    auditor_budget: EpisodeBudget,
    primary_result: EpisodeResult,
    round_index: int,
    episode_root: Path,
    check: _EpisodeCheckContext | None = None,
) -> tuple[str, dict[str, Any]]:
    status = _episode_status(primary_result)
    raw_report = auditor_report_text_from_episode_result(primary_result)
    if not _should_repair_auditor_format(primary_result, raw_report):
        return _auditor_report_text(
            primary_result, round_index, language=config.prompt_language
        ), status

    repair_prompt = build_role_auditor_format_repair_prompt(
        report_text=raw_report,
        language=config.prompt_language,
    )
    _write_local(round_dir / "auditor_format_repair_input.txt", repair_prompt)
    await _write_remote_round_text(env, config, round_index, "auditor_format_repair_input.txt", repair_prompt)
    repair_budget = _format_repair_budget(auditor_budget)
    _append_event(
        events_path,
        "auditor_format_repair_start",
        {
            "round": round_index,
            "prompt_chars": len(repair_prompt),
            "budget": _budget_to_dict(repair_budget),
        },
    )
    repair_result = await _run_role_episode(
        format_repair_agent,
        repair_prompt,
        env,
        repair_budget,
        live_trajectory_path=str(round_dir / "auditor_format_repair_raw_trajectory.jsonl"),
        check=check,
    )
    _save_role_result(
        round_dir,
        "auditor_format_repair",
        repair_result,
        episode_root=episode_root,
    )
    repair_raw_report = auditor_report_text_from_episode_result(repair_result)
    repair_valid = _should_accept_auditor_format_repair(repair_result, repair_raw_report)
    status = {
        **status,
        "format_repair_attempted": True,
        "format_repair_accepted": repair_valid,
        "format_repair_status": _episode_status(repair_result),
    }
    _append_event(
        events_path,
        "auditor_format_repair_done",
        {
            "round": round_index,
            "accepted": repair_valid,
            "report_chars": len(repair_raw_report),
            **_episode_event_fields(repair_result, event_status="completed"),
        },
    )
    if repair_valid:
        corrected = EpisodeResult(
            status=primary_result.status,
            actions_log=repair_raw_report,
            error=primary_result.error,
            duration_ms=primary_result.duration_ms + repair_result.duration_ms,
            metadata=primary_result.metadata,
        )
        return _auditor_report_text(
            corrected, round_index, language=config.prompt_language
        ), status
    if repair_result.status == "timeout" and primary_result.status == "done":
        # The format-repair pass must not discard an auditor report that already
        # succeeded. A repair timeout is a header-formatting problem, not an audit
        # failure, so fall back to the auditor's raw text with an explicit
        # "unformatted" marker instead of the blocked/suspect runtime stub.
        return _unformatted_auditor_report_text(
            raw_report, language=config.prompt_language
        ), status
    return _auditor_report_text(
        repair_result, round_index, language=config.prompt_language
    ), status


def _unformatted_auditor_report_text(raw_report: str, *, language: str = "en") -> str:
    """Wrap a successful auditor's raw text in an explicit unformatted marker."""
    body = compact_auditor_report_text(str(raw_report or "").strip())
    if language == "en":
        marker = (
            "[Unformatted auditor report: the format-repair pass timed out, so the "
            "auditor's raw output is preserved as-is without a normalized control header.]"
        )
    else:
        marker = (
            "[未格式化的 auditor 报告：格式修复回合超时，因此按原样保留 auditor 的原始输出，"
            "未附加规范化的控制头。]"
        )
    if not body:
        return marker
    return f"{marker}\n\n{body}"


def _should_repair_auditor_format(result: EpisodeResult, report_text: str) -> bool:
    if result.status != "done":
        return False
    if _hard_runtime_signal_labels(result):
        return False
    return not has_valid_auditor_control_header(report_text)


def _should_accept_auditor_format_repair(result: EpisodeResult, report_text: str) -> bool:
    if result.status != "done":
        return False
    if _hard_runtime_signal_labels(result):
        return False
    if _workspace_mutation_detected(result):
        return False
    return has_valid_auditor_control_header(report_text)


def _effective_next_step(next_step: RoleNextStep) -> RoleNextStep:
    """Headless nodes set LH_HARNESS_DISABLE_GUI_ROUTE=1: a gui route can only time out there."""
    if next_step == MANAGER_NEXT_GUI and os.environ.get("LH_HARNESS_DISABLE_GUI_ROUTE", "").strip() == "1":
        return MANAGER_NEXT_CLI
    return next_step


def _format_repair_budget(budget: EpisodeBudget) -> EpisodeBudget:
    return EpisodeBudget(
        # 300 s: a local 9B model on one 3090 needs minutes, not seconds, to re-emit a header.
        max_duration_seconds=max(30, min(budget.max_duration_seconds, 300)),
    )


async def _write_final_response(
    ctx: _GateContext, round_index: int, task_state: str, ending: str
) -> bool:
    """Answer the original request in the user's terms, storing it on ``ctx``.

    Every other role writes for the next role, so without this the operator only
    sees audit protocol text. Failure must never cost the run its report, so any
    problem degrades to an empty reply. Returns True when the operator cancelled
    during generation, which the caller turns into a run-level abort.
    """
    if ctx.final_response or not ctx.rounds:
        return False
    if ctx.env is None or ctx.role_dir is None or ctx.response_agent is None:
        return False
    if ending == "user_cancelled" or ctx.response_round == round_index:
        return False
    ctx.response_round = round_index

    status = (
        "complete"
        if ctx.completion_satisfied
        else "blocked"
        if ending == "manager_blocked"
        else "incomplete"
    )
    prompt = build_role_final_response_prompt(
        task=ctx.task,
        rounds=ctx.rounds,
        status=status,
        abort_reason=ending,
        task_state=task_state,
        operator_instructions="\n\n".join(ctx.operator_instructions),
        language=ctx.config.prompt_language,
    )
    budget = _final_response_budget(ctx.config.manager_budget)
    # Stored per round, like the other roles, so a discarded reply keeps its own
    # artifacts and the dashboard's round trajectory viewer can reach them.
    round_dir = ctx.role_dir / "rounds" / f"round_{round_index:03d}"
    round_dir.mkdir(parents=True, exist_ok=True)
    _write_local(round_dir / "final_response_input.txt", prompt)
    _append_event(
        ctx.events_path,
        "final_response_start",
        {"round": round_index, "prompt_chars": len(prompt), "budget": _budget_to_dict(budget)},
    )
    ctx.emit("role_start", round=round_index, role="final_response")

    try:
        result = await _run_role_episode(
            ctx.response_agent,
            prompt,
            ctx.env,
            budget,
            live_trajectory_path=str(round_dir / "final_response_raw_trajectory.jsonl"),
            check=ctx.check_context(round_index, "final_response"),
        )
    except Exception:
        logger.warning("final response episode failed", exc_info=True)
        _append_event(
            ctx.events_path,
            "final_response_done",
            {
                "round": round_index,
                "accepted": False,
                "error": "episode_failed",
                "status": "failed",
            },
        )
        ctx.emit("role_done", round=round_index, role="final_response", status="error")
        return False

    _save_role_result(
        round_dir,
        "final_response",
        result,
        episode_root=ctx.log_dir / "final_response_episodes",
    )
    response = _visible_output(result).strip() if result.status == "done" else ""
    if response:
        ctx.final_response = response
        _write_local(round_dir / "final_response.txt", response)
        _write_local(ctx.role_dir / "final_response.txt", response)
        await _write_remote_text(
            ctx.env,
            f"{ctx.config.harness_dir.rstrip('/')}/orchestration/final_response.txt",
            response,
        )
    _append_event(
        ctx.events_path,
        "final_response_done",
        {
            "round": round_index,
            "accepted": bool(response),
            "response_chars": len(response),
            **_episode_event_fields(result, event_status="completed"),
        },
    )
    ctx.emit(
        "role_done",
        round=round_index,
        role="final_response",
        status=result.status,
        duration_ms=result.duration_ms,
    )
    # Cancellation is normalized into a result by `_run_role_episode`, so without
    # this the operator's Ctrl+C would be silently absorbed here.
    return result.status == "cancelled"


async def _discard_final_response(ctx: _GateContext) -> None:
    """Drop the published reply once the operator reopens the run.

    Auditing keeps the round's prompt, metadata, and trajectory; only the three
    published copies go. ``rounds/round_NNN/final_response.txt`` is one of them:
    the dashboard reads it as the round's current reply, so leaving it behind
    kept a withdrawn answer on screen (and dated it from the wrong round).
    """
    if ctx.role_dir is not None:
        with contextlib.suppress(OSError):
            (ctx.role_dir / "final_response.txt").unlink(missing_ok=True)
        if ctx.response_round > 0:
            round_dir = ctx.role_dir / "rounds" / f"round_{ctx.response_round:03d}"
            with contextlib.suppress(OSError):
                (round_dir / "final_response.txt").unlink(missing_ok=True)
    if ctx.env is not None:
        await _write_remote_text(
            ctx.env, f"{ctx.config.harness_dir.rstrip('/')}/orchestration/final_response.txt", ""
        )
    _append_event(ctx.events_path, "final_response_discarded", {"round": ctx.response_round})


def _final_response_budget(budget: EpisodeBudget) -> EpisodeBudget:
    return EpisodeBudget(
        max_duration_seconds=max(60, min(budget.max_duration_seconds, 180)),
    )


def _auditor_report_text(
    result: EpisodeResult,
    round_index: int,
    *,
    language: str = "en",
) -> str:
    report = audit_report_from_episode_result(result, round_index, language=language)
    if report.report_text.strip():
        return report.report_text.strip()
    visible = _visible_output(result).strip()
    visible, _ = _bounded_text_tail(visible, _MAX_SAVED_TRAJECTORY_BYTES)
    if visible:
        return visible
    if language == "en":
        return (
            "Status: blocked\n"
            "Integrity: suspect\n"
            "Contract audit: unknown\n"
            "Audit facts: the auditor produced no readable natural-language report.\n"
            "Next step: retry the audit or schedule a smaller subtask of the same type."
        )
    return (
        "状态: blocked\n"
        "完整性: suspect\n"
        "契约审计: unknown\n"
        "审计事实: auditor 没有产生可读取的自然语言审计报告。\n"
        "下一步: 任务管理器应重试审计或生成更小的同类型子任务。"
    )


def _latest_auditor_is_clean_complete(rounds: list[ManagedRound], *, language: str = "en") -> bool:
    for item in reversed(rounds):
        if item.auditor_status.get("invalid_completion") or item.auditor_status.get("invalid_plan"):
            continue
        if not item.auditor_report.strip():
            continue
        report = parse_audit_report(item.auditor_report, item.round_index, language=language)
        return (
            report.status == "complete"
            and report.integrity_status == "clean"
            and report.contract_audit_status == "aligned"
        )
    return False


def _end_reason_word(abort_reason: str) -> str | None:
    """The end-reason word of an ``on_finish="end"`` failure, or None.

    The end reasons are ``result_missing``, ``result_invalid``,
    ``max_rounds``, ``needs_input``, ``needs_human``, ``repeated_failure``
    and ``policy_unreadable`` (easybutt0n-440: the fixed word of a finish
    policy that could not be read).
    The recorded reason may carry the offending FILE NAME after a colon
    (``result_missing: out/report.json``), so only the leading word counts.

    Nothing else is an end reason: a run that stopped for an ordinary reason
    keeps the status it had before this option existed.
    """
    from .on_finish import END_REASONS

    text = str(abort_reason or "").strip()
    if not text:
        return None
    word = text.split(":", 1)[0].strip()
    return word if word in END_REASONS else None


def _final_report(
    *,
    task: str,
    rounds: list[ManagedRound],
    completion_satisfied: bool,
    abort_reason: str,
    last_plan: str,
    task_state: str,
    task_contract: str,
    max_rounds: int,
    elapsed_seconds: float,
    final_response: str = "",
    failure_reason: str = "",
) -> dict[str, Any]:
    # Final status is a harness-level decision, not the last executor agent's self
    # claim. The auditor artifact remains the natural-language audit report.
    latest_report_text = _latest_auditor_report_text(rounds)
    # easybutt0n-440: a run that finished WITHOUT asking and did not succeed
    # is FAILED, and the reason names which of the end reasons it was.
    # The reason text may carry the offending file name after a colon
    # ("result_missing: out/report.json"), so the check is on the leading
    # reason word, not on the whole string.
    end_reason = _end_reason_word(abort_reason)
    status = (
        # The end reason is consulted BEFORE `completion_satisfied`: an
        # `on_finish="end"` run that failed (missing or invalid result
        # file) is FAILED even though the completion authority had ruled
        # the round "completed".  The completion flag says the task looked
        # finished; the end reason says the run did not finish, and the
        # end reason is the more specific of the two.
        "failed"
        if end_reason is not None
        else "complete"
        if completion_satisfied
        else "cancelled"
        if abort_reason == "user_cancelled"
        else "failed"
        if abort_reason.startswith("provider_")
        else "blocked"
        if abort_reason == "manager_blocked"
        else "incomplete"
    )
    # easybutt0n-415: the returned report is masked here as well as at the disk
    # write sites, so the in-memory value handed back to the CLI/supervisor and
    # the ``role_harness_done`` event can never carry a credential either.
    return mask_credential_value(
        {
            "schema_version": 2,
            "variant": ROLE_VARIANT,
            "mode": "role_orchestration",
            "status": status,
            "task": task,
            "completion_satisfied": completion_satisfied,
            "completion_authority": "manager_with_role_auditors",
            "rounds_run": len(rounds),
            "max_rounds": max_rounds,
            "abort_reason": abort_reason,
            "failure_reason": failure_reason,
            "error": failure_reason or None,
            "last_plan": last_plan,
            "current_task_state": task_state,
            "current_task_contract": task_contract,
            "latest_auditor_report": latest_report_text,
            "final_response": final_response,
            "rounds": [asdict(item) for item in rounds],
            "elapsed_seconds": round(elapsed_seconds, 3),
        }
    )


def _stamp_verification(ctx: _GateContext, *, round_index: int) -> dict[str, Any] | None:
    """Append the harness's ``verification`` ruling for the attempt.

    Called exactly once, from the terminal path beside ``role_harness_done``,
    after the completion authority (``gate.completion_satisfied``) has ruled
    and the final report exists.  ``verification_state`` mirrors that ruling,
    ``authority`` is always ``harness`` and ``basis`` lists the ``event_id`` of
    every ``check_result`` the harness stamped for this run and attempt.  The
    write goes through ``_append_harness_event`` -- the one path that does
    not run the reserved-type guard -- so no other caller can produce this
    record.  Best-effort like the ledger's other telemetry: a failed append
    is logged, never raised into the finished run.
    """
    payload = ctx._verification_payload(round_index=round_index)
    try:
        return _append_harness_event(ctx.events_path, VERIFICATION_EVENT, payload)
    except Exception:
        logger.exception("verification event append failed")
        return None


def _larger_than(path: Path, max_bytes: int) -> bool:
    try:
        return path.lstat().st_size > max_bytes
    except OSError:
        return False


def _read_local_bounded(path: Path, max_bytes: int, *, tail: bool = False) -> str | None:
    """Read a worker-owned diagnostic file through a bounded no-follow fd."""

    fd: int | None = None
    try:
        # ``O_NOFOLLOW`` on only the final component is insufficient because
        # the worker can also replace ``lh_harness``/``role_orchestration`` with a
        # symlink.  Walk every component from an anchored root descriptor.
        fd = _open_nofollow(path)
        metadata = os.fstat(fd)
        if not stat_module.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            return None
        size = int(metadata.st_size)
        start = max(0, size - max_bytes) if tail else 0
        if start:
            os.lseek(fd, start, os.SEEK_SET)
        data = bytearray()
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                break
            data.extend(chunk)
            remaining -= len(chunk)
        raw = bytes(data[:max_bytes])
        if tail and start:
            # Do not feed a partial JSONL record to the crash detector.
            first_newline = raw.find(b"\n")
            raw = raw[first_newline + 1 :] if first_newline >= 0 else b""
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _write_terminal_failure(
    config: HarnessConfig | None,
    task: str,
    *,
    status: str,
    reason: str,
    exc: BaseException,
    abort_reason: str,
    progress: _RunProgress | None = None,
    replace_terminal: bool = False,
    preserve_finished: bool = False,
) -> dict[str, Any]:
    """Best-effort local crash report and terminal event for the worker.

    This function is deliberately synchronous: it is called while the event
    loop is already unwinding, and a small local write is more reliable than
    scheduling another coroutine that may never run.  The report is bounded so
    an enormous traceback cannot become a second DoS vector.

    ``replace_terminal`` is for a failure that IS the run's authoritative
    outcome -- a restore that was refused -- where the earlier report of the
    run being resumed must not survive and hide the refusal.  Every other
    caller keeps the default, which preserves an existing terminal report.

    ``preserve_finished`` is the easybutt0n-171 fix 1 guard (CHECK 4): a
    failure that REPLACES a report may not take a FINISHED result with it.
    A prior ``complete``/``completed`` report survives byte-identical and
    the failure is recorded beside it in the event log; every other prior
    status is replaced, with its ``rounds`` and ``final_response`` carried
    over.
    """

    log_dir = Path(getattr(config, "log_dir", "./lh_harness"))
    role_dir = log_dir / "role_orchestration"
    report_path = log_dir / "report.json"
    role_report_path = role_dir / "report.json"
    existing: dict[str, Any] = {}
    report_bound = _MAX_PRESERVED_REPORT_BYTES if preserve_finished else _MAX_FAILURE_REPORT_BYTES
    existing_text = _read_local_bounded(report_path, report_bound)
    if existing_text is not None:
        try:
            parsed_existing = json.loads(existing_text)
            if isinstance(parsed_existing, dict):
                existing = parsed_existing
        except json.JSONDecodeError:
            pass
    if preserve_finished and not existing.get("status"):
        # The role-side twin is written together with the authority, but a
        # partial write can leave only one, so it is the fallback.
        role_text = _read_local_bounded(role_report_path, report_bound)
        if role_text is not None:
            try:
                parsed_role = json.loads(role_text)
                if isinstance(parsed_role, dict):
                    existing = parsed_role
            except json.JSONDecodeError:
                pass
    if preserve_finished and not existing.get("status") and (
        _larger_than(report_path, report_bound) or _larger_than(role_report_path, report_bound)
    ):
        # Too large to read is not "nothing there": it may be a finished result,
        # so it is kept and the failure is recorded beside it.
        existing = {"status": "completed", "task": task}
    if preserve_finished and existing.get("status") in {"complete", "completed"}:
        # The prior run FINISHED.  Its report must survive this failure
        # untouched -- both files stay byte-identical -- so the failure is
        # recorded beside it instead of on top of it.
        try:
            _append_event(
                role_dir / "events.jsonl",
                "role_harness_failed",
                {"status": status, "reason": reason, "abort_reason": abort_reason,
                 "exception_type": type(exc).__name__, "prior_report_preserved": True},
            )
        except OSError:
            logger.debug("terminal failure event append failed", exc_info=True)
        preserved = dict(existing)
        preserved["abort_reason"] = abort_reason
        preserved["failure_reason"] = reason
        preserved["error"] = reason
        return preserved
    if (
        not replace_terminal
        and isinstance(existing, dict)
        and existing.get("status") in {"complete", "completed", "cancelled", "failed", "blocked", "incomplete"}
    ):
        # A failure during a post-report remote sync must not erase a valid
        # local authority.  The supervisor can still use the existing report.
        return existing

    trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    report: dict[str, Any] = {
        "schema_version": 2,
        "variant": ROLE_VARIANT,
        "mode": "role_orchestration",
        "status": status,
        "task": task,
        "completion_satisfied": False,
        "completion_authority": "manager_with_role_auditors",
        "rounds_run": 0,
        "max_rounds": int(getattr(config, "max_total_episodes", 0) or 0),
        "abort_reason": abort_reason,
        "failure_reason": reason,
        "error": reason,
        "last_plan": "",
        "current_task_state": "",
        "current_task_contract": "",
        "latest_auditor_report": "",
        "final_response": "",
        "rounds": [],
        "elapsed_seconds": 0.0,
        "exception_type": type(exc).__name__,
        "traceback_tail": trace[-12000:],
        "supervisor_generated": False,
    }
    if progress is not None:
        rounds = list(progress.rounds)
        latest = rounds[-1] if rounds else None
        gate = progress.gate
        report.update(
            {
                "completion_satisfied": bool(gate and gate.completion_satisfied),
                "rounds_run": len(rounds),
                "max_rounds": (
                    gate.round_budget
                    if gate is not None
                    else int(getattr(config, "max_total_episodes", 0) or 0)
                ),
                "last_plan": latest.plan_text if latest is not None else "",
                "current_task_state": latest.task_state if latest is not None else "",
                "current_task_contract": latest.task_contract if latest is not None else "",
                "latest_auditor_report": _latest_auditor_report_text(rounds),
                "final_response": gate.final_response if gate is not None else "",
                "rounds": [asdict(item) for item in rounds],
                "elapsed_seconds": (
                    round(max(0.0, time.monotonic() - progress.started_at), 3)
                    if progress.started_at is not None
                    else 0.0
                ),
            }
        )
    # easybutt0n-171 fix 1 (CHECK 4): a report that REPLACES an unfinished one
    # must not also erase the work that report recorded.  The in-memory
    # progress is empty on the refusal path, so the prior report's rounds and
    # final response are carried over.  A live progress wins: it is newer.
    if replace_terminal and existing:
        prior_rounds = existing.get("rounds")
        if not report.get("rounds") and isinstance(prior_rounds, list):
            report["rounds"] = prior_rounds
            report["rounds_run"] = len(prior_rounds)
        prior_final = existing.get("final_response")
        if not report.get("final_response") and isinstance(prior_final, str):
            report["final_response"] = prior_final
    # easybutt0n-415: the crash report carries the in-memory rounds and the
    # exception traceback, either of which can echo a credential.  Mask the
    # structured report (not just the encoded text) so the value returned to
    # the caller is masked too.  This function bypasses ``_write_local`` on
    # purpose (synchronous, best-effort), so it masks here.
    report = mask_credential_value(report)
    encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    for target in (report_path, role_report_path):
        try:
            _atomic_bytes_write(target, encoded.encode("utf-8"))
        except OSError:
            pass
    try:
        events_path = role_dir / "events.jsonl"
        if not any(item.get("event") == "role_harness_failed" for item in _read_jsonl_local(events_path)):
            _append_event(
                events_path,
                "role_harness_cancelled" if status == "cancelled" else "role_harness_failed",
                {
                    "status": status,
                    "reason": reason,
                    "exception_type": type(exc).__name__,
                    "traceback_tail": trace[-4000:],
                },
            )
    except OSError:
        pass
    return report


def _read_jsonl_local(path: Path) -> list[dict[str, Any]]:
    raw = _read_local_bounded(path, _MAX_FAILURE_EVENTS_BYTES, tail=True)
    if raw is None:
        return []
    result: list[dict[str, Any]] = []
    for index, line in enumerate(raw.splitlines()):
        if index >= _MAX_FAILURE_EVENT_RECORDS:
            break
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            result.append(value)
    return result


def _latest_auditor_report_text(rounds: list[ManagedRound]) -> str:
    # Round state intentionally stores auditor reports as natural language. The
    # parser is only a transient stop-condition check.
    for item in reversed(rounds):
        if item.auditor_status.get("invalid_completion") or item.auditor_status.get("invalid_plan"):
            continue
        if item.auditor_report.strip():
            return item.auditor_report.strip()
    return ""


def _visible_output(result: EpisodeResult) -> str:
    # Adapters can expose a clean assistant-visible output in metadata. Falling
    # back to actions_log keeps simple command adapters usable.
    metadata = result.metadata if isinstance(result.metadata, dict) else {}
    for key in VISIBLE_OUTPUT_KEYS:
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value
    if metadata.get("actions_log_diagnostics_only"):
        return ""
    raw = result.actions_log or ""
    # Decode the final assistant-visible text from Claude or Codex JSONL while
    # keeping the complete machine trajectory in actions_log for diagnostics.
    decoded = decode_agent_visible_output(raw)
    return decoded if decoded else raw


def _episode_status(result: EpisodeResult) -> dict[str, Any]:
    # Keep status compact in round records; full raw output is stored separately.
    metadata = result.metadata if isinstance(result.metadata, dict) else {}
    return {
        "status": result.status,
        "error": result.error,
        "duration_ms": result.duration_ms,
        "agent_done": metadata.get("agent_done"),
        "exit_code": metadata.get("exit_code"),
        "runtime_signals": metadata.get("runtime_signals"),
        # Turn/edit/stall counters (episode_stats.py); small enough to pass the
        # fleet reporter's payload trim, so they reach /harness/events as-is.
        "stats": metadata.get("episode_stats"),
    }


def _failed_episode_status(result: EpisodeResult, user_message: str) -> dict[str, Any]:
    status = _episode_status(result)
    status["status"] = "timeout" if result.status == "timeout" else "error"
    status["error"] = user_message
    return status


def _episode_event_fields(
    result: EpisodeResult,
    *,
    event_status: str,
    error_message: str | None = None,
) -> dict[str, Any]:
    """Separate public event lifecycle state from episode diagnostics."""

    episode_status = (
        _failed_episode_status(result, error_message)
        if error_message is not None
        else _episode_status(result)
    )
    return {"status": event_status, "episode_status": episode_status}


def _hard_runtime_signal_labels(result: EpisodeResult) -> list[str]:
    metadata = result.metadata if isinstance(result.metadata, dict) else {}
    return hard_signal_labels(metadata.get("runtime_signals"))


def _workspace_mutation_detected(result: EpisodeResult) -> bool:
    metadata = result.metadata if isinstance(result.metadata, dict) else {}
    if not metadata.get("verifier_workspace_mutation_detected"):
        return False
    mutations = metadata.get("verifier_workspace_mutations")
    if not isinstance(mutations, dict):
        return True
    observed: list[str] = []
    for key in ("added", "changed", "deleted", "type_changed"):
        value = mutations.get(key)
        if isinstance(value, list):
            observed.extend(str(item) for item in value)
    # Only non-git-internal working files count. Churn confined to
    # git-internal bookkeeping (index stat caches, .git/worktrees/<name>/
    # admin files refreshed by read-only git commands) — or no observable
    # path at all — is not an auditor write and must not gate the manager.
    return any(not is_git_internal_metadata_path(path) for path in observed)


def _save_role_result(
    round_dir: Path,
    role_name: str,
    result: EpisodeResult,
    *,
    episode_root: Path | None = None,
    final_screenshot: bytes | None = None,
    raw_trajectory_name: str | None = None,
) -> dict[str, Any]:
    # Raw trajectories are stored locally for audit/debugging, while prompt
    # construction only consumes visible output and auditor reports. Claude Code
    # emits one JSON object per line (stream-json), so the trajectory is saved as
    # .jsonl to reflect its real format and make downstream parsing explicit.
    # easybutt0n-493: ``raw_trajectory_name`` differs from the default only for
    # an executor episode whose KEEP move failed -- writing the default name
    # then would overwrite the lost attempt's surviving record.
    trajectory_path = round_dir / (raw_trajectory_name or f"{role_name}_raw_trajectory.jsonl")
    preserved_live_trajectory = False
    live_trajectory = ""
    live_trajectory_truncated = False
    if trajectory_path.exists():
        live_trajectory, live_trajectory_truncated = _read_local_text_tail(
            trajectory_path,
            _MAX_SAVED_TRAJECTORY_BYTES,
        )
    final_trajectory, final_trajectory_truncated = _bounded_text_tail(
        result.actions_log or "",
        _MAX_SAVED_TRAJECTORY_BYTES,
    )
    if live_trajectory and (
        not final_trajectory
        or (
            not live_trajectory_truncated
            and live_trajectory.startswith(final_trajectory)
            and len(live_trajectory) > len(final_trajectory)
        )
    ):
        # Timeout/cancellation used to return empty stdout and erase the JSONL
        # that the live tee had already flushed. It also remains authoritative
        # if an interrupted final read captured only a shorter prefix.
        preserved_live_trajectory = True
    if not preserved_live_trajectory or live_trajectory_truncated:
        if preserved_live_trajectory:
            final_trajectory = live_trajectory
        _write_local(trajectory_path, final_trajectory)
    artifact_source = live_trajectory if preserved_live_trajectory else final_trajectory
    try:
        trajectory_artifacts = persist_trajectory_artifacts(
            artifact_source,
            round_dir=round_dir,
            role_name=role_name,
            # easybutt0n-493: after a failed KEEP the canonical normalized file
            # may still be the LOST attempt's; this episode's one gets the name
            # that belongs to its own raw record.
            trajectory_name=_normalized_name(raw_trajectory_name) if raw_trajectory_name else None,
        )
    except (OSError, ValueError) as exc:
        logger.warning("trajectory screenshot persistence failed for %s: %s", role_name, exc)
        trajectory_artifacts = {
            "normalized_trajectory": "",
            "screenshot_manifest": "",
            "screenshot_count": 0,
            "total_screenshot_bytes": 0,
            "screenshots": [],
            "persistence_error": str(exc),
        }
    final_screenshot_name = _persist_final_screenshot(
        round_dir=round_dir,
        role_name=role_name,
        payload=final_screenshot,
        trajectory_artifacts=trajectory_artifacts,
    )
    if episode_root is not None:
        try:
            trajectory_artifacts["episode_dir"] = _write_episode_record(
                episode_root=episode_root,
                round_dir=round_dir,
                role_name=role_name,
                result=result,
                trajectory_artifacts=trajectory_artifacts,
                final_screenshot_name=final_screenshot_name,
            )
        except (OSError, ValueError) as exc:
            logger.warning("episode record persistence failed for %s: %s", role_name, exc)
            trajectory_artifacts["episode_persistence_error"] = str(exc)
    metadata = {
        "status": result.status,
        "error": result.error,
        "duration_ms": result.duration_ms,
        "metadata": result.metadata,
        "live_trajectory_preserved": preserved_live_trajectory,
        "trajectory_truncated": bool(live_trajectory_truncated or final_trajectory_truncated),
        "trajectory_artifacts": trajectory_artifacts,
    }
    metadata_text = json.dumps(_json_safe(metadata), ensure_ascii=False, indent=2)
    _write_local(round_dir / f"{role_name}_metadata.json", metadata_text)
    return trajectory_artifacts


def _write_episode_record(
    *,
    episode_root: Path,
    round_dir: Path,
    role_name: str,
    result: EpisodeResult,
    trajectory_artifacts: dict[str, Any],
    final_screenshot_name: str,
) -> str:
    """Write the role episode tree used by the OSWorld-V2 CUA-Harness runner."""

    episode_dir = _next_episode_dir(episode_root)
    metadata = result.metadata if isinstance(result.metadata, dict) else {}
    visible = _visible_output(result).strip()
    stderr_tail = str(metadata.get("stderr_tail") or "").strip()
    agent_log_parts = [
        f"role={role_name}",
        f"status={result.status}",
        f"duration_ms={result.duration_ms}",
    ]
    if result.error:
        agent_log_parts.extend(("", f"error: {result.error}"))
    if stderr_tail:
        agent_log_parts.extend(("", "stderr:", stderr_tail))
    if visible:
        agent_log_parts.extend(("", "assistant output:", visible))
    _write_local(episode_dir / "agent.log", "\n".join(agent_log_parts).rstrip() + "\n")
    raw_name = f"{role_name}_raw_trajectory.jsonl"
    raw = _read_local_bounded(round_dir / raw_name, _MAX_SAVED_TRAJECTORY_BYTES) or ""
    command_value = metadata.get("command")
    command = (
        " ".join(str(part) for part in command_value)
        if isinstance(command_value, (list, tuple))
        else str(command_value or "")
    )
    stream_name = (
        "claude_stream.jsonl"
        if "claude" in command.lower()
        else "codex_stream.jsonl"
        if "codex" in command.lower()
        else "provider_stream.jsonl"
    )
    _write_local(episode_dir / stream_name, raw)
    _write_local(episode_dir / "chat.jsonl", _episode_chat_jsonl(result))
    episode_metadata = {
        "status": result.status,
        "error": result.error,
        "duration_ms": result.duration_ms,
        "role": role_name,
        "source_round": round_dir.name,
        "metadata": metadata,
    }
    _write_local(
        episode_dir / "metadata.json",
        json.dumps(_json_safe(episode_metadata), ensure_ascii=False, indent=2) + "\n",
    )

    screenshots = trajectory_artifacts.get("screenshots")
    if isinstance(screenshots, list):
        for item in screenshots:
            if not isinstance(item, dict):
                continue
            name = str(item.get("screenshot_file") or "")
            if not name:
                continue
            payload = _read_local_bytes(round_dir / name, 8 * 1024 * 1024)
            if payload is not None:
                _atomic_bytes_write(episode_dir / name, payload)
        for item in reversed(screenshots):
            if not isinstance(item, dict):
                continue
            name = str(item.get("screenshot_file") or "")
            payload = _read_local_bytes(round_dir / name, 8 * 1024 * 1024) if name else None
            if payload is None:
                continue
            suffix = Path(name).suffix.lower() or ".png"
            _atomic_bytes_write(episode_dir / f"final_screenshot{suffix}", payload)
            break
    if final_screenshot_name:
        payload = _read_local_bytes(round_dir / final_screenshot_name, 8 * 1024 * 1024)
        if payload is not None:
            suffix = Path(final_screenshot_name).suffix.lower() or ".png"
            _atomic_bytes_write(episode_dir / f"final_screenshot{suffix}", payload)
    return str(episode_dir)


async def _capture_environment_screenshot(env: Environment) -> bytes | None:
    """Capture the final GUI state for a GUI role, as OSWorld does per episode."""

    try:
        payload = await env.screenshot()
    except Exception as exc:
        logger.warning("final GUI screenshot capture failed: %s", exc)
        return None
    if not payload or len(payload) > 8 * 1024 * 1024 or _image_suffix(payload) is None:
        return None
    return payload


def _persist_final_screenshot(
    *,
    round_dir: Path,
    role_name: str,
    payload: bytes | None,
    trajectory_artifacts: dict[str, Any],
) -> str:
    if not payload:
        return ""
    suffix = _image_suffix(payload)
    if suffix is None or len(payload) > 8 * 1024 * 1024:
        return ""
    name = f"{role_name}_final_screenshot{suffix}"
    _atomic_bytes_write(round_dir / name, payload)
    item = {
        "step_num": None,
        "image_index": 1,
        "screenshot_file": name,
        "media_type": {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
        }[suffix],
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "kind": "final_environment_screenshot",
    }
    screenshots = trajectory_artifacts.get("screenshots")
    if not isinstance(screenshots, list):
        screenshots = []
        trajectory_artifacts["screenshots"] = screenshots
    screenshots.append(item)
    trajectory_artifacts["screenshot_count"] = len(screenshots)
    trajectory_artifacts["total_screenshot_bytes"] = int(
        trajectory_artifacts.get("total_screenshot_bytes") or 0
    ) + len(payload)
    manifest_name = str(trajectory_artifacts.get("screenshot_manifest") or "")
    if manifest_name:
        manifest = {
            "schema_version": 1,
            "role": role_name,
            "trajectory_file": str(trajectory_artifacts.get("normalized_trajectory") or ""),
            "live": False,
            "screenshot_count": trajectory_artifacts["screenshot_count"],
            "total_screenshot_bytes": trajectory_artifacts["total_screenshot_bytes"],
            "screenshots": screenshots,
        }
        _write_local(
            round_dir / manifest_name,
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        )
    return name


def _image_suffix(payload: bytes) -> str | None:
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if payload.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if len(payload) >= 12 and payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return ".webp"
    if payload.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    return None


def _episode_chat_jsonl(result: EpisodeResult) -> str:
    """Materialize a provider-neutral OpenClaw-v3-style visible chat ledger."""

    metadata = result.metadata if isinstance(result.metadata, dict) else {}
    raw = result.actions_log or ""
    texts = decode_agent_assistant_texts(raw)
    if not texts:
        visible = _visible_output(result).strip()
        if visible:
            texts = [visible]
    records: list[dict[str, Any]] = [
        {
            "type": "session",
            "version": 3,
            "id": "chat",
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "cwd": str(metadata.get("workspace") or ""),
        }
    ]
    for text in texts:
        records.append(
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": text}],
                },
            }
        )
    return "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n"


def _next_episode_dir(episode_root: Path) -> Path:
    _ensure_dir_nofollow(episode_root)
    highest = 0
    try:
        entries = episode_root.iterdir()
    except OSError as exc:
        raise ValueError(f"cannot scan episode root: {episode_root}") from exc
    try:
        for index, entry in enumerate(entries):
            if index >= 10_000:
                raise ValueError(f"too many episode entries: {episode_root}")
            name = entry.name
            if len(name) == 5 and name.startswith("ep") and name[2:].isdigit():
                highest = max(highest, int(name[2:]))
    except OSError as exc:
        raise ValueError(f"cannot scan episode root: {episode_root}") from exc
    episode_dir = episode_root / f"ep{highest + 1:03d}"
    if episode_dir.exists() or episode_dir.is_symlink():
        raise ValueError(f"episode path already exists: {episode_dir}")
    _ensure_dir_nofollow(episode_dir)
    return episode_dir


def _read_local_bytes(path: Path, max_bytes: int) -> bytes | None:
    fd: int | None = None
    try:
        fd = _open_nofollow(path)
        metadata = os.fstat(fd)
        if (
            not stat_module.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_size > max_bytes
        ):
            return None
        chunks: list[bytes] = []
        remaining = int(metadata.st_size)
        while remaining:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _merge_episode_logs(log_dir: Path) -> None:
    """Create OSWorld-style task-level ``agent.log`` and ``chat.jsonl`` files."""

    episode_roots = (
        "manager_episodes",
        "gui_executor_episodes",
        "cli_executor_episodes",
        "gui_auditor_episodes",
        "cli_auditor_episodes",
        "final_response_episodes",
    )
    agent_sections: list[str] = []
    chat_lines: list[str] = []
    total_chars = 0
    total_chat_chars = 0
    max_chars = 64 * 1024 * 1024
    for root_name in episode_roots:
        root = log_dir / root_name
        if not root.is_dir() or root.is_symlink():
            continue
        try:
            entries: list[Path] = []
            for index, entry in enumerate(root.iterdir()):
                if index >= 1_000:
                    break
                entries.append(entry)
            entries.sort(key=lambda path: path.name)
        except OSError:
            continue
        for episode_dir in entries:
            if not episode_dir.is_dir() or episode_dir.is_symlink():
                continue
            agent_text = _read_local_bounded(episode_dir / "agent.log", _MAX_SAVED_TRAJECTORY_BYTES) or ""
            section = f"\n===== {root_name}/{episode_dir.name} agent.log =====\n{agent_text}\n"
            if total_chars + len(section) > max_chars:
                break
            agent_sections.append(section)
            total_chars += len(section)
            chat_text = _read_local_bounded(episode_dir / "chat.jsonl", _MAX_SAVED_TRAJECTORY_BYTES) or ""
            for line in chat_text.splitlines():
                if not line.strip():
                    continue
                if total_chat_chars + len(line) + 1 > max_chars:
                    break
                chat_lines.append(line)
                total_chat_chars += len(line) + 1
    result_dir = log_dir.parent
    _write_local(result_dir / "agent.log", "".join(agent_sections))
    _write_local(result_dir / "chat.jsonl", ("\n".join(chat_lines) + "\n") if chat_lines else "")


def _bounded_text_tail(text: str, max_bytes: int) -> tuple[str, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, False
    return raw[-max_bytes:].decode("utf-8", errors="replace"), True


def _read_local_text_tail(path: Path, max_bytes: int) -> tuple[str, bool]:
    """Read at most the latest ``max_bytes`` from a live role trajectory."""

    try:
        fd = _open_nofollow(path)
        try:
            metadata = os.fstat(fd)
            if not stat_module.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                return "", False
            size = int(metadata.st_size)
            truncated = size > max_bytes
            if truncated:
                os.lseek(fd, -max_bytes, os.SEEK_END)
            else:
                os.lseek(fd, 0, os.SEEK_SET)
            raw = os.read(fd, max_bytes)
        finally:
            os.close(fd)
    except OSError:
        return "", False
    return raw.decode("utf-8", errors="replace"), truncated


_MAX_ROUNDS_LEDGER_BYTES = 64 * 1024 * 1024
_ROUTE_VALUES = frozenset(
    {
        MANAGER_NEXT_GUI,
        MANAGER_NEXT_CLI,
        MANAGER_NEXT_DONE,
        MANAGER_NEXT_BLOCKED,
        MANAGER_NEXT_INVALID,
        MANAGER_NEXT_ASK,
    }
)


# --------------------------------------------------------------------------
# Native checkpoint chain (easybutt0n-171 stage 4, slice 2).
#
# The manifest library is imported LAZILY, inside the helpers that need it, so an
# off run never imports it and never writes under ``role_dir/native_checkpoint``.
# The base carries ``{"task": ..., "rounds": {}}`` and each round's record lives in
# its own ``round_<n>`` SIBLING key of a delta, so the base's ``rounds`` object
# stays empty for the life of the chain.  The handoff is written by hand --
# ``TrustedHandoff`` has no ``as_document()`` -- and is compared by whole-dict
# equality, so it carries no extra key.
#
# The library compares no schema-set digest, so the load-bearing check lives in
# the CONSUMER: the digest of the PINNED set against the digest of the set
# INLINED in the handoff being validated -- against the inlined set, not the
# producer-controlled digest inside ``policy_revision``.
#
# On resume the chain is the source of truth: the rounds come from the VALIDATED
# deltas and the ledger is only a cross-check of their number.  There is no
# fallback to the bare ledger under the flag, and the refusal is fail-closed:
# status ``failed``, abort reason ``native_checkpoint_restore_failed``, no prompt.
# --------------------------------------------------------------------------

#: The pinned mandatory state schema set; a change to it is a version bump.
NATIVE_STATE_SCHEMAS: dict[str, dict[str, Any]] = {
    "task": {"type": "string", "min_length": 1},
    "rounds": {"type": "object"},
}

#: The versioned id of the pinned schema set.
NATIVE_STATE_SCHEMAS_ID = "native-state-schemas/v1"

#: The tenant the native chain runs under.
_NATIVE_TENANT_ID = "lh-harness"


def _native_scope(task: str) -> dict[str, Any]:
    """The scope every native link of one run carries."""
    from .checkpoint import document_digest

    return {
        "tenant_id": _NATIVE_TENANT_ID,
        "task_id": hashlib.sha256(task.encode("utf-8")).hexdigest(),
        "policy_revision": f"{NATIVE_STATE_SCHEMAS_ID}:{document_digest(NATIVE_STATE_SCHEMAS)}",
    }


def _native_handoff_document(
    scope: dict[str, Any],
    base_document: dict[str, Any],
    terminal: dict[str, Any],
) -> dict[str, Any]:
    """Render the sealed handoff by hand, in the spelling ``from_document`` reads."""
    from .checkpoint import SCHEMA_ID

    return {
        "schema": SCHEMA_ID,
        "scope": scope,
        "required_state_schemas": dict(NATIVE_STATE_SCHEMAS),
        "expected_base": {
            key: base_document[key] for key in ("checkpoint_id", "sequence", "digest")
        },
        "expected_terminal": dict(terminal),
    }


def _native_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write one native chain file atomically."""
    _atomic_bytes_write(path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))


def _native_read_chain(
    scope_dir: Path,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Read the base, the delta log and the handoff; a torn file is a refusal."""

    def _object(text: str, what: str) -> dict[str, Any]:
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise ValueError(
                f"native checkpoint {what} is not valid json: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise ValueError(f"native checkpoint {what} is not an object")
        return payload

    def _read(path: Path, what: str) -> dict[str, Any]:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(
                f"native checkpoint {what} is unreadable: {exc}"
            ) from exc
        return _object(text, what)

    base_document = _read(scope_dir / "base.json", "base")
    handoff_document = _read(scope_dir / "handoff.json", "handoff")
    try:
        raw = (scope_dir / "deltas.jsonl").read_text(encoding="utf-8")
    except FileNotFoundError:
        raw = ""
    except OSError as exc:
        raise ValueError(f"native checkpoint delta log is unreadable: {exc}") from exc
    deltas = [_object(line, "delta") for line in raw.splitlines() if line.strip()]
    return base_document, deltas, handoff_document


def _write_native_base(role_dir: Path, task: str) -> dict[str, Any]:
    """Write the base checkpoint and seal the handoff over it."""
    from .checkpoint import CheckpointManifest, TrustedHandoff, validate_chain

    scope = _native_scope(task)
    base = CheckpointManifest(
        checkpoint_id=f"cp-{role_dir.parents[1].name}",
        sequence=0,
        state={"task": task, "rounds": {}},
        scope=scope,
        cursor={"round": 0},
    ).with_digest()
    base_document = base.as_document()
    handoff_document = _native_handoff_document(
        scope,
        base_document,
        {"delta_id": base.checkpoint_id, "sequence": 0, "digest": base.digest},
    )
    # The producer's self-check: the zero-delta chain must validate against
    # the handoff it is about to seal.
    validate_chain(base, [], handoff=TrustedHandoff.from_document(handoff_document))
    scope_dir = role_dir / "native_checkpoint"
    _ensure_dir_nofollow(scope_dir)
    _native_write_json(scope_dir / "base.json", base_document)
    _native_write_json(scope_dir / "handoff.json", handoff_document)
    return base_document


def _append_native_delta(role_dir: Path, record: ManagedRound) -> dict[str, Any]:
    """Append one delta for a completed round and re-seal the handoff."""
    from .checkpoint import DeltaManifest

    scope_dir = role_dir / "native_checkpoint"
    base_document, deltas, _handoff = _native_read_chain(scope_dir)
    scope = {
        key: base_document[key]
        for key in ("tenant_id", "task_id", "policy_revision")
        if key in base_document
    }
    # The predecessor is the last link: the log is append-only and the deltas
    # carry contiguous sequences, so the highest sequence is it.
    previous = max(deltas, key=lambda item: item.get("sequence", 0), default=None)
    previous_id = previous["delta_id"] if previous else base_document["checkpoint_id"]
    previous_digest = previous["digest"] if previous else base_document["digest"]
    delta = DeltaManifest(
        delta_id=f"d-{record.round_index}",
        sequence=record.round_index,
        base_checkpoint_id=previous_id,
        predecessor_digest=previous_digest,
        changes={f"round_{record.round_index}": asdict(record)},
        scope=scope,
    ).with_digest()
    delta_document = delta.as_document()
    _ensure_dir_nofollow(scope_dir)
    _append_jsonl_nofollow(scope_dir / "deltas.jsonl", delta_document)
    # The base triple names the base on disk; the terminal triple the delta
    # just appended.
    handoff_document = _native_handoff_document(
        scope,
        base_document,
        {"delta_id": delta.delta_id, "sequence": delta.sequence, "digest": delta.digest},
    )
    _native_write_json(scope_dir / "handoff.json", handoff_document)
    return delta_document


def _require_native_schema_set(handoff_document: dict[str, Any]) -> None:
    """The consumer's own schema-set check, run BEFORE ``validate_chain``."""
    from .checkpoint import IncompleteContext, document_digest

    inlined = handoff_document.get("required_state_schemas")
    if not isinstance(inlined, dict):
        raise IncompleteContext("native checkpoint handoff carries no schema set")
    if document_digest(inlined) != document_digest(NATIVE_STATE_SCHEMAS):
        raise IncompleteContext("native checkpoint schema set does not match the pinned set")


def _load_native_chain(role_dir: Path) -> list[ManagedRound]:
    """Load, schema-check and validate the native chain; return its rounds."""
    from .checkpoint import TrustedHandoff, validate_chain

    scope_dir = role_dir / "native_checkpoint"
    base_document, deltas, handoff_document = _native_read_chain(scope_dir)
    # The consumer's own check, BEFORE the library is called at all.
    _require_native_schema_set(handoff_document)
    summary = validate_chain(
        base_document, deltas, handoff=TrustedHandoff.from_document(handoff_document)
    )
    rebuilt: list[ManagedRound] = []
    for delta in deltas:
        changes = delta.get("changes")
        if not isinstance(changes, dict):
            continue
        for key, payload in sorted(changes.items()):
            if key.startswith("round_") and isinstance(payload, dict):
                rebuilt.append(_managed_round_from_dict(payload))
    rebuilt.sort(key=lambda item: item.round_index)
    if len(rebuilt) != summary.terminal_sequence:
        raise ValueError(
            "native checkpoint chain does not cover every recorded round: "
            f"{len(rebuilt)} rebuilt vs {summary.terminal_sequence} validated"
        )
    ledger_rounds = _recorded_rounds(role_dir)
    if len(ledger_rounds) != len(rebuilt):
        raise ValueError(
            "native checkpoint chain does not match the recorded ledger: "
            f"{len(rebuilt)} rebuilt vs {len(ledger_rounds)} recorded"
        )
    return rebuilt


def _native_restore_failed(
    config: HarnessConfig,
    task: str,
    exc: BaseException,
    progress: _RunProgress | None,
) -> dict[str, Any]:
    """The fail-closed return of a refused native checkpoint chain.

    easybutt0n-171 fix 1 (CHECK 4): failing closed means refusing to CONTINUE,
    not erasing what already completed.  ``preserve_finished`` keeps a prior
    ``complete``/``completed`` report byte-identical and records the refusal
    beside it; every other prior status is replaced, with the prior report's
    ``rounds`` and ``final_response`` carried over.
    """

    logger.exception("native checkpoint chain refused: %s", exc)
    return _write_terminal_failure(
        config,
        task,
        status="failed",
        reason=f"native checkpoint restore failed: {exc}",
        exc=exc,
        abort_reason="native_checkpoint_restore_failed",
        progress=progress,
        replace_terminal=True,
        preserve_finished=True,
    )


def _recorded_rounds(role_dir: Path) -> list[ManagedRound]:
    """Rebuild the finished rounds of an interrupted run from its own ledger.

    ``rounds.jsonl`` is append-only and a round may be recorded more than once
    (the loop re-records the last entry after a late gate decision), so the
    latest entry for an index wins.  Unreadable or malformed lines are skipped:
    a partially written tail must not prevent a resume.
    """

    path = role_dir / "rounds.jsonl"
    try:
        if not path.is_file() or path.stat().st_size > _MAX_ROUNDS_LEDGER_BYTES:
            return []
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    by_index: dict[int, ManagedRound] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        index = payload.get("round_index")
        if not isinstance(index, int) or isinstance(index, bool) or not 1 <= index <= MAX_ROUNDS:
            continue
        try:
            by_index[index] = _managed_round_from_dict(payload)
        except (TypeError, ValueError):
            continue
    return [by_index[index] for index in sorted(by_index)]


def _managed_round_from_dict(payload: dict[str, Any]) -> ManagedRound:
    def _text(key: str) -> str:
        value = payload.get(key)
        return value if isinstance(value, str) else ""

    def _status(key: str) -> dict[str, Any]:
        value = payload.get(key)
        return value if isinstance(value, dict) else {}

    next_step = payload.get("next_step")
    refs = payload.get("related_report_refs")
    return ManagedRound(
        round_index=int(payload["round_index"]),
        next_step=next_step if next_step in _ROUTE_VALUES else MANAGER_NEXT_INVALID,
        plan_text=_text("plan_text"),
        executor_output=_text("executor_output"),
        auditor_report=_text("auditor_report"),
        harness_feedback=_text("harness_feedback"),
        task_state=_text("task_state"),
        task_contract=_text("task_contract"),
        related_report_refs=[item for item in refs if isinstance(item, str)]
        if isinstance(refs, list)
        else [],
        manager_status=_status("manager_status"),
        executor_status=_status("executor_status"),
        auditor_status=_status("auditor_status"),
    )


def _round_checkpoint_path(role_dir: Path, round_index: int) -> Path:
    """Return the local per-round checkpoint path used to resume a round."""
    return role_dir / "rounds" / f"round_{round_index:03d}" / "checkpoint.json"


_CHECKPOINT_KIND_COMPLETED = "managed_round"
# An in-flight round's checkpoint is the same envelope under a second kind, so a
# reader can tell "the round finished" from "the round was still running" at the
# path both kinds share.  A completed checkpoint always wins: `_record_round`
# overwrites the mid-round one in place when the round completes.
_CHECKPOINT_KIND_MID_ROUND = "managed_round_mid_round"


def _checkpoint_envelope(fields: dict[str, Any], checkpoint_kind: str) -> dict[str, Any]:
    """Wrap a round's durable fields in the fingerprinted checkpoint envelope.

    The fingerprint is the SHA-256 over the canonical JSON of ``fields`` -- the
    same recipe the supervisor validates (``supervisor/service.py:3357``), so a
    checkpoint written here is accepted there.  Keeping one envelope builder for
    both kinds means the mid-round and completed checkpoints cannot drift apart.

    easybutt0n-415: ``fields`` is masked BEFORE the fingerprint is taken, so the
    stored hash covers exactly the masked content a resume re-reads and the
    torn-write check still passes on an intact checkpoint.
    """

    fields = mask_credential_value(dict(fields))
    canonical = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    payload = dict(fields)
    payload["schema_version"] = 1
    payload["checkpoint_kind"] = checkpoint_kind
    payload["recorded_at"] = time.time()
    payload["fingerprint"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return payload


def _round_checkpoint(record: ManagedRound) -> dict[str, Any]:
    """Build an independently verifiable checkpoint for one recorded round.

    The checkpoint contains the same durable fields as the rounds.jsonl ledger
    plus a content hash so resume/continuation can detect a torn write.
    """

    return _checkpoint_envelope(asdict(record), _CHECKPOINT_KIND_COMPLETED)


def _completed_round_record(
    *,
    round_index: int,
    next_step: RoleNextStep,
    plan_text: str,
    executor_output: str,
    auditor_report: str,
    task_state: str,
    task_contract: str,
    related_report_refs: list[str],
    executor_result: EpisodeResult,
    auditor_status: dict[str, Any],
) -> ManagedRound:
    """Build a round's final record once its auditor has reported.

    Shared by the loop's normal completion path and by the mid-round restore
    path, so a resumed round that never re-runs its auditor records exactly the
    same fields a freshly-run round does -- the ledger cannot tell them apart,
    which is what "resumed, not replayed" has to mean.
    """

    return ManagedRound(
        round_index=round_index,
        next_step=next_step,
        plan_text=plan_text,
        executor_output=executor_output,
        auditor_report=auditor_report,
        task_state=task_state,
        task_contract=task_contract,
        related_report_refs=related_report_refs,
        executor_status=_episode_status(executor_result),
        auditor_status=auditor_status,
    )


def _restored_round_outputs(
    round_dir: Path, executor_output: str, auditor_report: str
) -> None:
    """Re-materialise the artifacts of the phases a restored round skips.

    A resumed round must look on disk exactly like one whose phases ran, so the
    outputs those phases wrote are restored from the checkpoint instead of being
    produced by re-running the phase.  An empty value writes nothing: that phase
    never finished, so it has nothing to restore.
    """

    if executor_output:
        _write_local(round_dir / "executor_output.txt", executor_output)
    if auditor_report:
        _write_local(round_dir / "auditor_report.txt", auditor_report)


def _restored_manager_result(payload: dict[str, Any]) -> EpisodeResult:
    """The manager episode a restored round carries instead of re-planning.

    Re-running it would replace the checkpointed plan the lost worker's
    executor (or auditor) already acted on, so the recorded plan stands in for
    the episode.
    """

    return EpisodeResult(
        status="done",
        actions_log=str(payload.get("plan_text") or ""),
        metadata={"restored_from_mid_round_checkpoint": True},
    )


def _restored_executor_result(payload: dict[str, Any]) -> EpisodeResult:
    """The executor episode a restored round carries instead of re-running.

    Re-running it is precisely what the round's "no effect issued twice"
    invariant forbids, so the recorded output stands in for the episode.
    """

    return EpisodeResult(
        status="done",
        actions_log=str(payload.get("executor_output") or ""),
        metadata={"restored_from_mid_round_checkpoint": True},
    )


def _restored_auditor_result(payload: dict[str, Any]) -> EpisodeResult:
    """The auditor episode a restored round carries instead of re-auditing."""

    return EpisodeResult(
        status="done",
        actions_log=str(payload.get("auditor_report") or ""),
        metadata={"restored_from_mid_round_checkpoint": True},
    )


def _mid_round_checkpoint_fields(record: ManagedRound, phase: str) -> dict[str, Any]:
    """The in-flight round's durable fields, tagged with the phase it reached."""

    fields = asdict(record)
    fields["phase"] = phase
    return fields


def _write_mid_round_checkpoint(role_dir: Path, record: ManagedRound, phase: str) -> Path:
    """Make an in-flight round's progress durable without appending the ledger.

    ``_record_round`` runs only once a round COMPLETES, so a worker lost while the
    round is in flight leaves no checkpoint for it and the resumed worker replays
    the round -- running the round's effect a second time.  This writer is called
    at round start and again after every phase, so the round's progress is
    durable before the phase whose effect must not repeat.

    It writes to the completed checkpoint's path on purpose: the round's own
    completion then graduates the file in place, so a mid-round checkpoint is
    never a second artifact that could be silently deleted.  ``phase`` records
    how far the round got; only the latest write survives.
    """

    checkpoint = _checkpoint_envelope(
        _mid_round_checkpoint_fields(record, phase), _CHECKPOINT_KIND_MID_ROUND
    )
    checkpoint_path = _round_checkpoint_path(role_dir, record.round_index)
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    _write_local(checkpoint_path, json.dumps(checkpoint, ensure_ascii=False, indent=2))
    return checkpoint_path


def _load_mid_round_checkpoint(path: Path) -> dict[str, Any] | None:
    """Read a round's mid-round checkpoint, validating its fingerprint.

    Returns ``None`` when the file is absent or is a completed-round checkpoint
    (nothing in flight to resume) and raises ``ValueError`` when it claims to be
    a mid-round checkpoint but is torn, unreadable or tampered.  That is the
    fail-closed rule the supervisor applies to completed checkpoints
    (``supervisor/service.py:3357``): a broken restore is a failed restore, never
    a best-effort replay.
    """

    try:
        if not path.is_file():
            return None
        payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"mid-round checkpoint {path} is unreadable: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"mid-round checkpoint {path} is not an object")
    if payload.get("checkpoint_kind") != _CHECKPOINT_KIND_MID_ROUND:
        return None
    stored = payload.get("fingerprint")
    if not isinstance(stored, str) or not stored:
        raise ValueError(f"mid-round checkpoint {path} has no fingerprint")
    canonical_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"schema_version", "checkpoint_kind", "recorded_at", "fingerprint"}
    }
    canonical = json.dumps(
        canonical_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    if hashlib.sha256(canonical.encode("utf-8")).hexdigest() != stored:
        raise ValueError(f"mid-round checkpoint {path} does not validate")
    return payload


def _resumable_mid_round(role_dir: Path, recorded_indices: set[int]) -> dict[str, Any] | None:
    """Find the in-flight round a lost worker left behind, if any.

    A resumable mid-round checkpoint is one whose kind is the in-flight kind,
    whose fingerprint validates, and whose round index has NO ``rounds.jsonl``
    record -- the round never completed.  Only the latest such round is
    returned: rounds are sequential, so the in-flight round is the highest index
    seen.  A checkpoint for an index that IS recorded is a completed round and is
    ignored here; the ledger restore already covers it.
    """

    rounds_dir = role_dir / "rounds"
    try:
        if not rounds_dir.is_dir():
            return None
        candidates = sorted(rounds_dir.glob("*/checkpoint.json"))
    except OSError:
        return None
    found: dict[str, Any] | None = None
    for path in candidates:
        try:
            index = int(path.parent.name.split("_")[-1])
        except ValueError:
            continue
        if index in recorded_indices:
            continue
        payload = _load_mid_round_checkpoint(path)
        if payload is not None:
            found = payload
    return found


# The phases of one round, in the order the loop runs them.  Each name is the
# phase recorded in the mid-round checkpoint immediately AFTER that phase
# finished, so a restored round resumes at the first name not in its checkpoint.
_ROUND_PHASES: tuple[str, ...] = ("round_start", "manager_done", "executor_done", "auditor_done")


def _restored_mid_round_phases(payload: dict[str, Any]) -> frozenset[str]:
    """The round phases a mid-round checkpoint proves were already finished.

    ``phase`` names the last phase the lost worker completed.  Every phase
    before it finished too (the loop runs them in order), so the restored round
    skips exactly those and re-runs the one that was in progress.  An unknown or
    missing phase restores nothing and the round is replayed -- the
    pre-capability behaviour, never a wrong resume.
    """

    phase = payload.get("phase")
    if not isinstance(phase, str) or phase not in _ROUND_PHASES:
        return frozenset()
    return frozenset(_ROUND_PHASES[: _ROUND_PHASES.index(phase) + 1])


async def _record_round(
    env: Environment,
    config: HarnessConfig,
    role_dir: Path,
    events_path: Path,
    record: ManagedRound,
) -> None:
    # rounds.jsonl is the append-only local ledger; round.json mirrors the same
    # state into the task VM for later inspection.  The record is masked once
    # here (easybutt0n-415) so the ledger, the mirror, the checkpoint and the
    # event below all carry the same masked text.
    masked_record = mask_credential_value(asdict(record))
    payload = json.dumps(masked_record, ensure_ascii=False, indent=2)
    rounds_jsonl = role_dir / "rounds.jsonl"
    _append_jsonl_nofollow(rounds_jsonl, masked_record)
    await _write_remote_round_text(env, config, record.round_index, "round.json", payload)
    # Write an independently verifiable per-round checkpoint that resume and
    # continuation paths can load and validate without re-reading the ledger.
    # (``_checkpoint_envelope`` masks the fields before fingerprinting them.)
    checkpoint = _round_checkpoint(record)
    checkpoint_path = _round_checkpoint_path(role_dir, record.round_index)
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    _write_local(checkpoint_path, json.dumps(checkpoint, ensure_ascii=False, indent=2))
    # easybutt0n-171 stage 4 slice 2 (P2): one delta per COMPLETED round, at
    # the boundary where the round's effect is already durable.  A write
    # failure here is not fail-closed: the next resume sees a chain shorter
    # than the ledger and refuses at C1's cross-check.
    if getattr(config, "native_checkpoint", False):
        try:
            _append_native_delta(role_dir, record)
        except Exception:
            # The round's effect is already durable, so the run continues.
            # The failure is logged, never swallowed silently.
            logger.exception(
                "native checkpoint delta for round %s could not be written",
                record.round_index,
            )
    _append_event(events_path, "managed_round_recorded", masked_record)
    # Push the complete round content (artifacts + trajectories) to fleet-admin
    # when configured.  This is intentionally best-effort and must never delay
    # or fail the local durable round record.
    try:
        from .fleet.reporter import post_round_content

        post_round_content(config.runs_root, config.log_dir, record.round_index)
    except Exception:
        logger.exception("fleet round content hook failed; dropping telemetry")


async def _ensure_remote_layout(env: Environment, config: HarnessConfig) -> None:
    # The remote layout is intentionally small: final report plus per-round role
    # artifacts under `.harness/orchestration`.
    harness_dir = config.harness_dir.rstrip("/")
    for path in (
        harness_dir,
        f"{harness_dir}/orchestration",
        f"{harness_dir}/orchestration/rounds",
    ):
        try:
            await ensure_remote_dir(env, path)
        except Exception as exc:
            logger.warning("remote trace directory setup skipped for %s: %s", path, exc)


async def _write_remote_round_text(
    env: Environment,
    config: HarnessConfig,
    round_index: int,
    name: str,
    text: str,
) -> None:
    remote_dir = f"{config.harness_dir.rstrip('/')}/orchestration/rounds/round_{round_index:03d}"
    try:
        await ensure_remote_dir(env, remote_dir)
        await write_remote_text(env, f"{remote_dir}/{name}", mask_credentials(text))
    except Exception as exc:
        logger.warning(
            "remote trace write skipped for round_%03d/%s: %s",
            round_index,
            name,
            exc,
        )


async def _write_remote_text(env: Environment, path: str, text: str) -> None:
    # easybutt0n-415: the remote mirror (task VM's .harness tree) gets the
    # same write-time masking as the local record.
    try:
        await write_remote_text(env, path, mask_credentials(text))
    except Exception as exc:
        logger.warning("remote trace write skipped for %s: %s", path, exc)


def _write_local(path: Path, text: str) -> None:
    # easybutt0n-415: every local run artifact goes through the one masking
    # function before it touches disk (prompts, outputs, reports, transcripts,
    # checkpoints, episode records, metadata).  Idempotent, so re-masking a
    # text that was already masked upstream changes nothing.
    _atomic_bytes_write(path, mask_credentials(text).encode("utf-8"))


def _budget_to_dict(budget: EpisodeBudget) -> dict[str, int]:
    return {
        "max_duration_seconds": budget.max_duration_seconds,
    }


def _round_zero_git(workspace_path: str, args: list[str], timeout: float = 10.0) -> str | None:
    """Run one read-only git query inside the workspace; ``None`` on any failure."""
    try:
        completed = subprocess.run(
            git_argv("-C", workspace_path, *args),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip() or None


def _round_zero_open_prs(branch: str, timeout: float = 10.0) -> list[dict[str, Any]] | None:
    """List open PRs whose head is ``branch``.

    ``None`` means the query could not run (no ``gh``, no auth, no network), so
    an unknown collision is never disguised as a checked-clean one.
    """
    try:
        completed = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--head",
                branch,
                "--state",
                "open",
                "--json",
                "number,title,url",
                "--limit",
                "20",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        parsed = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, list):
        return None
    return [
        {"number": item.get("number"), "title": item.get("title"), "url": item.get("url")}
        for item in parsed
        if isinstance(item, dict)
    ]


# Task 252: derived from the guard's shared constant instead of a hand-copy,
# so a mode the launcher can emit can never fall outside the round-zero
# record's known set again (the incident run died exactly on such a drift).
_WORKSPACE_BASE_MODES = WORKSPACE_BASE_MODES


def _workspace_round_zero_record(
    workspace_path: str | Path,
    *,
    open_prs: Callable[[str], list[dict[str, Any]] | None] | None = None,
    workspace_base_mode: str | None = None,
) -> dict[str, Any]:
    """Observe-only round-zero snapshot of the workspace handed to a run.

    Recorded once into ``role_harness_start`` so a human can later see which
    branch, HEAD, and dirty state a workspace had at handoff, and whether an
    open PR already heads that branch (a prelaunch collision).  Every item
    degrades to ``None``/``[]`` when its query fails; this record must never
    gate, block, or otherwise alter a launch.

    Task 201: ``workspace_base_mode`` names the mode the prelaunch guard
    chose ("not-a-repo" / "on-default" / "in-place" / "worktree" / "stash" /
    "continuation")
    so a later reader can tell whether the run was relocated.  It is supplied
    by the supervisor (queue-triggered launches) and omitted — not guessed —
    when unknown.
    """
    path = str(workspace_path)
    branch = _round_zero_git(path, ["rev-parse", "--abbrev-ref", "HEAD"])
    head_sha = _round_zero_git(path, ["rev-parse", "HEAD"])

    ahead_of_remote: bool | None = None
    uncommitted_paths: list[str] = []
    if branch is not None and head_sha is not None:
        upstream = _round_zero_git(
            path, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"]
        )
        if upstream:
            counts = _round_zero_git(
                path, ["rev-list", "--left-right", "--count", f"{upstream}...HEAD"]
            )
            if counts and len(counts.split()) == 2:
                behind, ahead = (int(value) for value in counts.split())
                ahead_of_remote = ahead > 0
        status = _round_zero_git(path, ["status", "--porcelain"])
        if status:
            uncommitted_paths = [line[3:] for line in status.splitlines() if len(line) > 3]

    # ``None`` (rather than ``[]``) means the query itself was unavailable, so
    # an unknown collision is never disguised as a checked-clean one.
    listed_prs: list[dict[str, Any]] | None = None
    if branch is not None:
        query_open_prs = open_prs if open_prs is not None else _round_zero_open_prs
        try:
            listed_prs = query_open_prs(branch)
        except Exception:  # noqa: BLE001 - observation must never raise
            listed_prs = None

    record: dict[str, Any] = {
        "branch": branch,
        "head_sha": head_sha,
        "ahead_of_remote": ahead_of_remote,
        "uncommitted_paths": uncommitted_paths,
        "open_prs": listed_prs,
    }
    # An out-of-band unknown mode is recorded as-is rather than silently
    # dropped, but a mode absent from a launch is simply omitted.
    if workspace_base_mode is not None:
        record["workspace_base_mode"] = str(workspace_base_mode)
    return record


def _append_event(path: Path, event: str, payload: dict[str, Any]) -> None:
    # easybutt0n-450: the run ledger is also written by the dashboard (approval
    # and instruction events) and is reachable from any process holding the
    # run directory, so a harness-stamped type is refused here.  The harness
    # stamps its own two types through ``_append_harness_event``.
    assert_event_type_is_not_reserved(event)
    assert_event_type_is_not_reserved((payload or {}).get("type"))
    _append_harness_event(path, event, payload)


def _append_harness_event(path: Path, event: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Append one harness-emitted record; returns the record (with its event_id).

    Only the role loop's own emission (lifecycle events, ``check_result`` and
    the ``verification`` stamp) calls this; every other writer reaches the
    ledger through ``_append_event`` or a guarded schema-2 writer.
    """
    _ensure_dir_nofollow(path.parent)
    # Event ids are assigned while holding the file lock, so the same absolute
    # id survives snapshot truncation, REST replay, and a reconnect after an
    # API restart.  The legacy ``event`` field remains for old readers.
    parent_fd: int | None = None
    raw_fd: int | None = None
    try:
        parent_fd = _open_nofollow(path.parent, directory=True)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if not nofollow:
            raise OSError("secure event append requires O_NOFOLLOW")
        raw_fd = os.open(
            path.name,
            os.O_RDWR
            | os.O_CREAT
            | os.O_APPEND
            | nofollow
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=parent_fd,
        )
        metadata = os.fstat(raw_fd)
        if not stat_module.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise OSError("event log is not a private regular file")
        fh = os.fdopen(raw_fd, "a+", encoding="utf-8")
        raw_fd = None
        with fh:
            flock = None
            try:
                import fcntl

                flock = fcntl
                flock.flock(fh.fileno(), flock.LOCK_EX)
            except (ImportError, OSError):
                pass
            try:
                fh.seek(0)
                sequence = sum(1 for line in fh if line.strip()) + 1
                fh.seek(0, 2)
                run_id = path.parents[2].name if len(path.parents) > 2 else "local"
                # easybutt0n-415: the record is masked once here so the ledger
                # line below and the fleet-admin POST after the lock both carry
                # masked text (events embed executor output, failure messages
                # and the full final report).
                record = mask_credential_value(
                    {
                        "schema_version": 1,
                        "event_id": f"{run_id}:{sequence:06d}",
                        "ts": time.time(),
                        "event": event,
                        **_json_safe(payload),
                    }
                )
                fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            finally:
                if flock is not None:
                    try:
                        flock.flock(fh.fileno(), flock.LOCK_UN)
                    except OSError:
                        pass
        # Push the same public event to fleet-admin when configured.  The local
        # ledger is already durable; any fleet failure must remain a side-car
        # concern and never propagate into the run.
        try:
            from .fleet.reporter import post_event_record

            post_event_record(record)
        except Exception:
            logger.exception("fleet event hook failed; dropping telemetry")
        return record
    finally:
        if raw_fd is not None:
            try:
                os.close(raw_fd)
            except OSError:
                pass
        if parent_fd is not None:
            try:
                os.close(parent_fd)
            except OSError:
                pass


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


# ---------------------------------------------------------------------------
# easybutt0n-493: a lost executor keeps its record.
#
# A worker killed while an executor episode was at work leaves an
# ``executor_role_start`` in ``events.jsonl`` with no later
# ``executor_role_done`` of the same round, plus a partial live stream at
# ``round_dir/executor_raw_trajectory.jsonl``.  The resumed worker -- one
# that restored the round from a mid-round checkpoint that does NOT include
# ``executor_done`` -- must not start the new episode by truncating that
# stream.  DETECT reads the ledger before the new ``executor_role_start`` is
# appended, KEEP moves the partial record aside byte for byte, and RECORD
# appends an ``executor_episode_lost`` event that names the record without
# carrying any of its content.
# ---------------------------------------------------------------------------


# Named in the notices when a lost attempt left no stream at all: the roles must
# still be told that it happened.
LOST_EXECUTOR_RECORD_MISSING = "(none: the attempt left no record)"


def lost_executor_attempts(events: list[dict[str, Any]] | None, round_index: int) -> list[dict[str, Any]]:
    """The unreported executor starts of ``round_index`` that no later done closed.

    Pure function over already-parsed ledger records.  A start whose round
    has a matching ``executor_role_done`` anywhere after it is finished, never
    lost.  Records that are not well-formed dicts with an ``event`` name are
    skipped (an unreadable line is never fatal).  A start that an
    ``executor_episode_lost`` event already names is not returned again: a
    second loss in the same round is ONE new loss, not two.
    """

    lost: list[dict[str, Any]] = []
    reported: set[str] = set()
    for record in events or []:
        if not isinstance(record, dict):
            continue
        name = record.get("event")
        if record.get("round") != round_index:
            continue
        if name == "executor_role_start":
            lost.append(record)
        elif name == "executor_role_done" and lost:
            # One executor runs at a time, so a done belongs to the LATEST
            # start; an older open start stays what it is, a lost attempt.
            lost.pop()
        elif name == "executor_episode_lost":
            reported.add(str(record.get("lost_event_id") or ""))
    lost = [start for start in lost if str(start.get("event_id") or "") not in reported]
    return [
        {
            "lost_event_id": str(start.get("event_id") or ""),
            "role": start.get("role"),
            "attempt": index,
        }
        for index, start in enumerate(lost, start=1)
    ]


def _read_events_for_loss_detection(events_path: Path) -> list[dict[str, Any]]:
    """Parse events.jsonl best-effort: an unreadable line is skipped, never fatal."""

    parsed: list[dict[str, Any]] = []
    try:
        text = events_path.read_text(encoding="utf-8")
    except OSError:
        return parsed
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            record = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(record, dict):
            parsed.append(record)
    return parsed


def _first_free_lost_attempt(round_dir: Path) -> int:
    """The first n >= 1 whose executor_lost_<n>_ names are both free."""

    n = 1
    while (
        (round_dir / f"executor_lost_{n}_raw_trajectory.jsonl").exists()
        or (round_dir / f"executor_lost_{n}_trajectory.jsonl").exists()
    ):
        n += 1
    return n


def _keep_lost_executor_record(round_dir: Path, attempt: int) -> tuple[str | None, int, str]:
    """Move the lost attempt's trajectories aside; never delete or truncate.

    Returns ``(record_file, record_bytes, move_error)``.  ``record_file`` is
    the name the raw stream now lives under (None when no raw stream existed
    or the move failed); ``record_bytes`` is its size; ``move_error`` names a
    failed move for the event.  A failed move is NOT fatal to the run: the
    caller logs it and the event records it, and the new episode must still
    not clobber the old file.
    """

    record_file: str | None = None
    record_bytes = 0
    move_error = ""
    moves = (
        ("executor_raw_trajectory.jsonl", f"executor_lost_{attempt}_raw_trajectory.jsonl"),
        ("executor_trajectory.jsonl", f"executor_lost_{attempt}_trajectory.jsonl"),
    )
    for source_name, target_name in moves:
        source = round_dir / source_name
        target = round_dir / target_name
        if not source.exists():
            continue
        try:
            if source_name.startswith("executor_raw"):
                record_bytes = source.stat().st_size
            os.replace(source, target)
            if source_name.startswith("executor_raw"):
                record_file = target_name
        except OSError as exc:
            move_error = f"{source_name}: {exc}"
            logger.warning("lost executor record move failed for %s: %s", source, exc)
    return record_file, record_bytes, move_error


def _normalized_name(raw_name: str) -> str:
    """The normalized file that belongs to a raw stream file, by name."""

    return raw_name.replace("_raw_trajectory.jsonl", "_trajectory.jsonl")


def _first_free_executor_episode_attempt(round_dir: Path) -> int:
    """The first n >= 1 whose executor_episode_attempt_<n>_ name is free."""

    n = 1
    while (round_dir / f"executor_episode_attempt_{n}_raw_trajectory.jsonl").exists():
        n += 1
    return n


def _ephemeral_lost_trajectory_name(round_dir: Path) -> str:
    """A distinct live-stream name when the lost file could not be moved.

    Used only after a failed KEEP: the new episode must not truncate the
    surviving old file, so it writes to another name.  Point 2's semantics —
    never delete, never overwrite, never truncate — hold for the old record
    even when the rename itself failed.
    """

    n = 1
    while (round_dir / f"executor_retry_{n}_raw_trajectory.jsonl").exists():
        n += 1
    return f"executor_retry_{n}_raw_trajectory.jsonl"


def _record_count_tool_calls(record_text: str) -> tuple[int, str | None]:
    """Count tool calls in a raw stream with the agent_logs parser.

    A cut last line is normal (a killed process ends mid-line): the parser
    skips malformed records, so the count covers only complete tool calls and
    a partial final line is never mistaken for one.
    """

    from .agent_logs import parse_trajectory

    tool_calls = 0
    last_tool_call_id: str | None = None
    for step in parse_trajectory(record_text):
        if step.get("kind") == "tool_use":
            tool_calls += 1
            tool_id = str(step.get("id") or "").strip()
            if tool_id:
                last_tool_call_id = tool_id
    return tool_calls, last_tool_call_id


def _handle_lost_executor_attempts(
    *,
    restored: bool,
    restored_phases: frozenset[str],
    events_path: Path,
    round_dir: Path,
    round_index: int,
    settled_episodes: list[dict[str, Any]] | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    """DETECT, KEEP and RECORD for a resumed round whose executor re-runs.

    Returns ``(failed_move_name, records)``: the live-trajectory file name the
    new episode should use when a failed move means the old raw stream could
    not be moved aside (otherwise None and the new episode uses the canonical
    name), and the record_file the appended ``executor_episode_lost`` events
    named for each lost attempt (so the resumed executor's prompt and this
    round's auditor can be told about it -- easybutt0n-493 points 4 and 5).
    """

    if not restored or "executor_done" in restored_phases:
        return None, []
    attempts = lost_executor_attempts(_read_events_for_loss_detection(events_path), round_index)
    failed_move_name: str | None = None
    for lost in attempts:
        n = _first_free_lost_attempt(round_dir)
        record_file, record_bytes, move_error = _keep_lost_executor_record(round_dir, n)
        if move_error:
            failed_move_name = _ephemeral_lost_trajectory_name(round_dir)
        tool_calls = 0
        last_tool_call_id: str | None = None
        if record_file is not None:
            try:
                record_text = (round_dir / record_file).read_text(encoding="utf-8", errors="replace")
            except OSError:
                record_text = ""
            tool_calls, last_tool_call_id = _record_count_tool_calls(record_text)
        payload: dict[str, Any] = {
            "round": round_index,
            "role": lost.get("role"),
            "lost_event_id": lost["lost_event_id"],
            "attempt": n,
            "record_file": record_file,
            "record_bytes": record_bytes,
            "tool_calls": tool_calls,
            "last_tool_call_id": last_tool_call_id,
        }
        if settled_episodes:
            # What became of the lost worker's processes, read back before this.
            payload["settled_processes"] = settled_episodes[:50]
        if move_error:
            payload["move_error"] = move_error
        _append_event(events_path, "executor_episode_lost", payload)
    return failed_move_name, _reported_losses(events_path, round_dir, round_index)


def _reported_losses(events_path: Path, round_dir: Path, round_index: int) -> list[dict[str, Any]]:
    """Every loss of this round the ledger names, also one an earlier resume wrote.

    A worker can die between ``executor_episode_lost`` and the next
    ``executor_role_start``: at the open "ask" gate, or just before the start.
    The next resume finds no NEW loss then, yet the executor must still be told
    and an undecided loss must still be asked about.  No record content here.
    """

    losses: list[dict[str, Any]] = []
    for event in _read_events_for_loss_detection(events_path):
        if event.get("event") != "executor_episode_lost" or event.get("round") != round_index:
            continue
        name = event.get("record_file")
        if not name and event.get("move_error") and (round_dir / "executor_raw_trajectory.jsonl").exists():
            # The move failed: the record still has its original name.
            name = "executor_raw_trajectory.jsonl"
        losses.append(
            {
                "record_file": name,
                "move_error": str(event.get("move_error") or ""),
                "lost_event_id": str(event.get("lost_event_id") or ""),
                "tool_calls": event.get("tool_calls"),
            }
        )
    return losses


def _lost_attempt_notice(records: list[dict[str, Any]] | None, round_dir: Path) -> str | None:
    """The record paths points 4 and 5 hand to the prompt builders.

    ABSOLUTE paths: the roles work in the workspace, not in the round folder,
    so a bare file name would name a record nobody can open.  Every lost
    attempt of this round is named, also one that an earlier resume moved
    aside.  ``None`` when the round has no lost attempt.
    """

    if not records:
        return None
    root = round_dir.resolve()
    paths = sorted(root.glob("executor_lost_*_raw_trajectory.jsonl"))
    for record in records:
        name = str(record.get("record_file") or "").strip()
        if name and root / name not in paths:
            paths.append(root / name)
    if not paths:
        return LOST_EXECUTOR_RECORD_MISSING
    return ", ".join(str(path) for path in paths)
