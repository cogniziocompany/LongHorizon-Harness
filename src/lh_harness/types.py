from __future__ import annotations

import os
import warnings
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Literal


def _launch_directory() -> str:
    """Directory lh-harness was started from, captured once at import.

    Symlinks stay resolved so this agrees with the run paths derived from it,
    which the agent sandbox rules are matched against.
    """
    try:
        return str(Path.cwd())
    except OSError:
        # The directory was deleted. Importing must still succeed so the CLI can
        # report that clearly instead of failing with an opaque ImportError.
        return os.environ.get("PWD") or "."


# Harness bookkeeping is user-scoped; the agents work in the directory
# lh-harness was started from, so a task acts on the caller's real project.
DEFAULT_STATE_ROOT = str(Path.home() / ".lh-harness")
DEFAULT_WORKSPACE_PATH = _launch_directory()
DEFAULT_HARNESS_DIR = f"{DEFAULT_STATE_ROOT}/harness"
DEFAULT_LOG_DIR = f"{DEFAULT_STATE_ROOT}/lh_harness"
DEFAULT_TMP_DIR = f"{DEFAULT_STATE_ROOT}/tmp"

DEFAULT_CLAUDE_MODEL = "claude-opus-5"
DEFAULT_CODEX_MODEL = "gpt-5.6-sol"
DEFAULT_DEEPSEEK_HARNESS_MODEL = "deepseek-v4-flash"
DEFAULT_OPENCODE_MODEL = "opencode/deepseek-v4-flash-free"

# A run is intentionally bounded at every ingress point.  Without a shared
# ceiling, a malformed Web/CLI request can reserve an effectively unbounded
# amount of work and disk/event pressure.  Keep this in the protocol-adjacent
# types module so CLI, config, supervisor, and Web validation use one value.
MAX_ROUNDS = 1000
DEFAULT_MAX_ROUNDS = 25

RoleNextStep = Literal["gui", "cli", "done", "blocked", "invalid", "ask"]
PromptLanguage = Literal["en", "zh"]
# easybutt0n-493 slice B1: the two and ONLY two values of
# ``HarnessConfig.on_lost_executor`` (and of the CLI's
# ``--on-lost-executor``): "continue" keeps today's behavior byte for byte,
# "ask" asks the human before a lost executor is started again.  Named here so
# the dataclass validation and the parser share one source of truth.
ON_LOST_EXECUTOR_CHOICES = ("continue", "ask")


@dataclass
class ExecResult:
    stdout: str
    stderr: str
    exit_code: int
    duration_ms: int
    termination_reason: str | None = None


@dataclass
class EpisodeBudget:
    max_duration_seconds: int = 1800
    # Stalled-episode watchdog: fail the episode after this many seconds of
    # zero stdout/stderr output instead of consuming the full budget.  None
    # derives a conservative quarter of max_duration_seconds (120 s floor,
    # 900 s cap); 0 disables the watchdog.
    stall_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.max_duration_seconds < 1:
            raise ValueError("max_duration_seconds must be at least 1")
        if self.stall_seconds is not None:
            if isinstance(self.stall_seconds, bool) or not isinstance(
                self.stall_seconds, (int, float)
            ):
                raise ValueError("stall_seconds must be a number or None")
            if self.stall_seconds < 0:
                raise ValueError("stall_seconds must be non-negative")


@dataclass
class EpisodeResult:
    status: Literal["done", "timeout", "error", "cancelled"]
    actions_log: str = ""
    error: str | None = None
    duration_ms: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class AuditReport:
    round_id: str
    status: Literal["complete", "incomplete", "blocked"]
    report_text: str = ""
    state_summary: str = ""
    completed: list[dict[str, str]] = field(default_factory=list)
    missing: list[dict[str, Any]] = field(default_factory=list)
    blockers: list[dict[str, str]] = field(default_factory=list)
    action_guidance: str = ""
    raw_commands: list[dict[str, str]] = field(default_factory=list)
    integrity_status: Literal["clean", "suspect", "violation"] = "clean"
    contract_audit_status: Literal["aligned", "unknown", "needs_revision", "invalid"] = "unknown"
    integrity_findings: list[dict[str, Any]] = field(default_factory=list)
    artifact_actions: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ManagedRound:
    round_index: int
    next_step: RoleNextStep
    plan_text: str
    executor_output: str = ""
    auditor_report: str = ""
    harness_feedback: str = ""
    task_state: str = ""
    task_contract: str = ""
    related_report_refs: list[str] = field(default_factory=list)
    manager_status: dict[str, Any] = field(default_factory=dict)
    executor_status: dict[str, Any] = field(default_factory=dict)
    auditor_status: dict[str, Any] = field(default_factory=dict)


@dataclass
class HarnessConfig:
    max_total_episodes: int = 4
    manager_budget: EpisodeBudget = field(
        default_factory=lambda: EpisodeBudget(max_duration_seconds=300)
    )
    gui_executor_budget: EpisodeBudget = field(default_factory=EpisodeBudget)
    cli_executor_budget: EpisodeBudget = field(default_factory=EpisodeBudget)
    auditor_budget: EpisodeBudget = field(
        default_factory=lambda: EpisodeBudget(max_duration_seconds=300)
    )
    workspace_path: str = DEFAULT_WORKSPACE_PATH
    harness_dir: str = DEFAULT_HARNESS_DIR
    log_dir: str = DEFAULT_LOG_DIR
    runs_root: str = DEFAULT_STATE_ROOT
    # easybutt0n-450: which attempt of the run this worker is, stamped on every
    # ``check_result`` and ``verification`` event.  Direct launches are attempt
    # 1; the queue launcher passes the entry's own ``attempt`` (``--attempt``)
    # so a retried entry's events stay distinguishable from the failed try.
    attempt: int = 1
    # Task 201 + 252: the mode the prelaunch workspace guard chose for this
    # run ("not-a-repo" / "on-default" / "in-place" / "worktree" / "stash" /
    # "continuation"), set by the supervisor from the launcher's resolved base
    # and surfaced in the round-zero record.  None means the launch was not
    # queue-triggered (or the running harness predates the guard), and the
    # record omits it.  'not-a-repo' is a legitimate non-git workspace: the
    # worker runs in place with no branch work at all.
    workspace_base_mode: str | None = None
    auditor_output_chars: int = 24_000
    role_verified_context_chars: int = 60_000
    role_history_chars: int = 100_000
    # MSCE experience layer (Phase 1): persist valued L1 traces to the run
    # dir at finalization. OFF by default; [run] experience = true or
    # LH_HARNESS_EXPERIENCE=1 enables it, and off runs stay byte-identical.
    experience: bool = False
    # easybutt0n-171 stage 4 slice 2: the native checkpoint chain. OFF by
    # default; [run] native_checkpoint = true enables it, and off runs stay
    # byte-identical (no file under role_dir/native_checkpoint).
    native_checkpoint: bool = False
    # English is the production default; Chinese remains available for
    # OSWorldv2-compatible role prompts and operator-facing control headers.
    prompt_language: PromptLanguage = "en"
    # easybutt0n-493 slice B1: what a resumed round with a LOST executor
    # attempt does about starting it again.  "continue" is today's behavior,
    # byte for byte; "ask" opens the human gate BEFORE the new
    # ``executor_role_start`` is written and records the person's decision as
    # a ``lost_executor_decision`` event.  Only these two values exist; any
    # other value is refused at run start, before any episode.
    on_lost_executor: str = "continue"

    # Environment overrides for the context-injection ceilings, in
    # (variable, field) order. Kept as a table so a fourth cap cannot be added
    # to the dataclass and forgotten here.
    _ENV_CAP_OVERRIDES: ClassVar[tuple[tuple[str, str], ...]] = (
        ("LH_HARNESS_AUDITOR_OUTPUT_CHARS", "auditor_output_chars"),
        ("LH_HARNESS_ROLE_VERIFIED_CONTEXT_CHARS", "role_verified_context_chars"),
        ("LH_HARNESS_ROLE_HISTORY_CHARS", "role_history_chars"),
    )

    def __post_init__(self) -> None:
        # easybutt0n-493 slice B1: the option has exactly two values.  A
        # third spelling is refused HERE -- at config construction, which
        # happens before any episode of a run -- instead of being accepted
        # and misbehaving mid-run.
        if self.on_lost_executor not in ON_LOST_EXECUTOR_CHOICES:
            raise ValueError(
                f"on_lost_executor must be one of {ON_LOST_EXECUTOR_CHOICES}, "
                f"not {self.on_lost_executor!r}"
            )
        # An unparseable or non-positive override keeps the existing value, but
        # it is WARNED rather than swallowed. A setting that looks like it
        # applied and silently did not is worse than one that rejects the input:
        # the operator sees the number they typed in their shell and believes
        # the run is bounded by it.
        for env_name, field_name in self._ENV_CAP_OVERRIDES:
            raw = os.environ.get(env_name)
            if not raw:
                continue
            current = getattr(self, field_name)
            try:
                value = int(raw)
            except ValueError:
                warnings.warn(
                    f"{env_name}={raw!r} is not an integer; "
                    f"keeping {field_name}={current}",
                    RuntimeWarning,
                    stacklevel=2,
                )
                continue
            if value < 1:
                warnings.warn(
                    f"{env_name}={raw!r} must be a positive integer; "
                    f"keeping {field_name}={current}",
                    RuntimeWarning,
                    stacklevel=2,
                )
                continue
            setattr(self, field_name, value)


def audit_report_to_dict(report: AuditReport) -> dict[str, Any]:
    return asdict(report)


def audit_report_from_dict(data: dict[str, Any]) -> AuditReport:
    status = data.get("status")
    if status not in {"complete", "incomplete", "blocked"}:
        status = "incomplete"
    integrity_status = data.get("integrity_status")
    if integrity_status not in {"clean", "suspect", "violation"}:
        integrity_status = "clean"
    return AuditReport(
        round_id=str(data.get("round_id") or ""),
        status=status,
        report_text=str(data.get("report_text") or data.get("report") or ""),
        state_summary=str(data.get("state_summary") or ""),
        completed=[
            {str(key): str(value) for key, value in item.items()}
            for item in data.get("completed", [])
            if isinstance(item, dict)
        ],
        missing=[
            {str(key): _coerce_missing_value(key, value) for key, value in item.items()}
            for item in data.get("missing", [])
            if isinstance(item, dict)
        ],
        blockers=[
            {str(key): str(value) for key, value in item.items()}
            for item in data.get("blockers", [])
            if isinstance(item, dict)
        ],
        action_guidance=str(data.get("action_guidance") or ""),
        raw_commands=[
            {str(key): str(value) for key, value in item.items()}
            for item in data.get("raw_commands", [])
            if isinstance(item, dict)
        ],
        integrity_status=integrity_status,
        contract_audit_status=(
            data.get("contract_audit_status")
            if data.get("contract_audit_status") in {"aligned", "unknown", "needs_revision", "invalid"}
            else "unknown"
        ),
        integrity_findings=[
            {str(key): _coerce_record_value(value) for key, value in item.items()}
            for item in data.get("integrity_findings", [])
            if isinstance(item, dict)
        ],
        artifact_actions=[
            {str(key): _coerce_record_value(value) for key, value in item.items()}
            for item in data.get("artifact_actions", [])
            if isinstance(item, dict)
        ],
    )


def _coerce_missing_value(key: object, value: Any) -> Any:
    if key == "actionable":
        return bool(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _coerce_record_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _coerce_record_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_coerce_record_value(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)
