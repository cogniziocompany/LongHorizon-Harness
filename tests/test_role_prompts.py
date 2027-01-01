from __future__ import annotations

import pytest

from lh_harness.prompt_texts import AUDITOR_CONTRACT_BACKCHECK, TASK_CONTRACT_RULES
from lh_harness.role_prompts import (
    MANAGER_NEXT_CLI,
    MANAGER_NEXT_DONE,
    MANAGER_NEXT_INVALID,
    build_role_auditor_prompt,
    build_role_executor_prompt,
    build_role_final_response_prompt,
    build_role_manager_prompt,
    extract_role_manager_plan_text,
    parse_role_manager_next_step,
)
from lh_harness.types import ManagedRound


@pytest.mark.parametrize("language", ["en", "zh"])
def test_auditor_prompt_does_not_turn_unobservable_history_into_a_blocker(language: str) -> None:
    contract_rules = TASK_CONTRACT_RULES[language]
    audit_rules = AUDITOR_CONTRACT_BACKCHECK[language]

    if language == "en":
        assert "does not silently become a historical guarantee" in contract_rules
        assert "missing full executor transcript is not by itself evidence" in audit_rules
        assert "unobservable historical negative is non-blocking residual risk" in audit_rules
        assert "Do not request a repeat solely" in audit_rules
    else:
        assert "不能被静默加强" in contract_rules
        assert "缺少执行器完整命令记录本身不是篡改证据" in audit_rules
        assert "事后不可观察的历史否定事实默认只是非阻断残余风险" in audit_rules
        assert "不得仅为证明已经不可观察" in audit_rules


@pytest.mark.parametrize("language", ["en", "zh"])
def test_final_response_prompt_preserves_operator_follow_up(language: str) -> None:
    prompt = build_role_final_response_prompt(
        task="Create the requested file.",
        rounds=[],
        status="complete",
        abort_reason="",
        task_state="The file was independently verified.",
        operator_instructions="The final reply must contain OPERATOR_MARKER.",
        language=language,
    )

    assert "OPERATOR_MARKER" in prompt
    if language == "en":
        assert "Authoritative operator follow-up instructions" in prompt
    else:
        assert "操作员后续补充的权威指令" in prompt


@pytest.mark.parametrize("language", ["en", "zh"])
def test_final_response_prompt_includes_verified_executor_deliverable(language: str) -> None:
    marker = "https://example.test/source METRIC=405K"
    prompt = build_role_final_response_prompt(
        task="Return the researched report with its citations.",
        rounds=[
            ManagedRound(
                round_index=1,
                next_step=MANAGER_NEXT_CLI,
                plan_text="research",
                executor_output=marker,
                auditor_report="Status: complete\nIntegrity: clean\nContract audit: aligned",
            )
        ],
        status="complete",
        abort_reason="",
        task_state="The report was verified.",
        language=language,
    )

    assert marker in prompt
    if language == "en":
        assert "preserve every source, citation, figure" in prompt
    else:
        assert "必须保留用户要求的全部来源、引用、数字" in prompt


@pytest.mark.parametrize(
    "line",
    [
        "Next: done — all constraints passed",
        "Next: done -- all constraints passed",
        "下一步: 完成（全部约束已满足）",
    ],
)
def test_manager_route_accepts_delimited_rationale(line: str) -> None:
    assert parse_role_manager_next_step(line) == MANAGER_NEXT_DONE


def test_manager_route_rejects_undelimited_suffix() -> None:
    assert parse_role_manager_next_step("Next: done later") != MANAGER_NEXT_DONE


@pytest.mark.parametrize("language", ["en", "zh"])
def test_manager_prompt_exposes_total_and_remaining_round_budget(language: str) -> None:
    prompt = build_role_manager_prompt(
        task="Research and compare the sources.",
        rounds=[],
        round_index=3,
        round_budget=10,
        language=language,
    )

    if language == "en":
        assert "Configured round limit: 10" in prompt
        assert "Rounds remaining, including this one: 8" in prompt
        assert "do not schedule a prerequisite-only subtask" in prompt
    else:
        assert "配置的轮次上限: 10" in prompt
        assert "包含本轮在内的剩余轮次: 8" in prompt
        assert "不得安排一个明确推迟核心要求的纯前置子任务" in prompt


def test_role_prompts_distinguish_workspace_from_run_records() -> None:
    executor = build_role_executor_prompt(
        task="create a report",
        plan_text="write report.md",
        next_step=MANAGER_NEXT_CLI,
        workspace_path="/tmp/workspace",
    )
    auditor = build_role_auditor_prompt(
        task="create a report",
        plan_text="write report.md",
        executor_output="done",
        next_step=MANAGER_NEXT_CLI,
        workspace_path="/tmp/workspace",
    )

    assert "Workspace root: /tmp/workspace" in executor
    assert "run-record directory" in executor
    assert "Real workspace root: /tmp/workspace" in auditor
    assert "Executor text is only a claim" in auditor
    assert "not require every subtask to create a file" in auditor
    assert "Private Dashboard trajectory images" in auditor
    assert ".longhorizon-evidence" not in auditor


@pytest.mark.parametrize("language", ["en", "zh"])
def test_manager_prompt_history_sections_share_one_budget(language: str) -> None:
    """Auditor reports and harness feedback must not each spend the full budget."""
    from lh_harness.role_prompts import (
        format_harness_feedback_context,
        format_verified_intermediate_context,
    )

    max_history_chars = 12_000
    rounds = [
        ManagedRound(
            round_index=i,
            next_step=MANAGER_NEXT_CLI,
            plan_text=f"plan {i} " + ("p" * 400),
            auditor_report=f"AUDIT-{i:02d}-START " + (f"a{i}" * 2000) + f" AUDIT-{i:02d}-END",
            harness_feedback=f"FEEDBACK-{i:02d} " + (f"f{i}" * 1500),
        )
        for i in range(1, 11)
    ]
    prompt = build_role_manager_prompt(
        task="do the thing",
        rounds=rounds,
        round_index=11,
        round_budget=20,
        language=language,
        max_history_chars=max_history_chars,
    )

    # Recompute the sections with the same split the builder uses and confirm
    # they are what landed in the prompt, then bound their combined size.
    feedback_share = max_history_chars // 4
    auditor_section = format_verified_intermediate_context(
        rounds, max_chars=max_history_chars - feedback_share, language=language
    )
    feedback_section = format_harness_feedback_context(rounds, max_chars=feedback_share)
    assert auditor_section in prompt
    assert feedback_section in prompt
    # _clip_preserve inserts a short "...[truncated N chars...]..." marker per
    # section; allow that as formatting slack.
    slack = 2 * 80
    assert len(auditor_section) + len(feedback_section) <= max_history_chars + slack
    # The old behaviour handed the full budget to both sections.
    assert len(auditor_section) + len(feedback_section) < 2 * max_history_chars - slack
    # Feedback is the minor share; auditor rejection reasons get the majority.
    assert len(feedback_section) <= feedback_share + 80
    assert len(auditor_section) > len(feedback_section)
    # The newest auditor report survives truncation (tail is preserved).
    # (Only the report body is asserted: the section header sits in the
    # head+tail truncation gap when the newest section exceeds the tail share.)
    assert "AUDIT-10-END" in prompt


@pytest.mark.parametrize(
    "line", ["`Next: cli`", "**Next: cli**", "**`Next: cli`**", "`Next:` cli", "Next: `cli`", "**Next:** cli", "**Next**: cli", "`下一步：CLI任务`"]
)
def test_next_step_accepts_markdown_around_the_route(line):
    plan = f"`Current task state:`\nCompleted: none\n\n`Task contract:`\nBuild it.\n\n{line}\n\n`Task:`\nWrite answer.py."
    assert parse_role_manager_next_step(extract_role_manager_plan_text(plan)) == MANAGER_NEXT_CLI


@pytest.mark.parametrize(
    "line",
    [
        "`Next: cli later`",
        "Use `Next: cli` when ready",
        "`Next: maybe`",
        "`Next: cli` — but only tomorrow",
        "**Next: done** -- nothing really passed",
        "`Next: cli` (ignore this)",
        "**Next: ask** # just kidding",
        "- `Next: cli`",
        "Ne**xt: cl*i",
        "Ne`xt: cli",
        "Next: c`li",
        "`Next: done`\n`Next: cli`",
    ],
)
def test_next_step_still_rejects_prose_in_markdown(line):
    assert parse_role_manager_next_step(line) == MANAGER_NEXT_INVALID


@pytest.mark.parametrize(
    "quoted",
    ["**Next: done** -- nothing passed yet", "**Next: done** — means all tests pass", "`Next: done`", "`Next: done` (not yet)"],
)
@pytest.mark.parametrize("quote_first", [True, False])
def test_a_quoted_route_never_outranks_the_plain_route(quoted, quote_first):
    before, after = (quoted, "") if quote_first else ("", quoted)
    plan = f"Current task state:\n{before}\n\nTask contract:\nBuild it.\n\nNext: cli\n\nTask:\nWrite answer.py.\n{after}"
    assert parse_role_manager_next_step(extract_role_manager_plan_text(plan)) == MANAGER_NEXT_CLI
