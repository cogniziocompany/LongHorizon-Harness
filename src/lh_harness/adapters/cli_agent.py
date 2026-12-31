from __future__ import annotations

import asyncio
import inspect
import os
import posixpath
import re
import shlex
import time
import uuid
from collections.abc import Callable
from pathlib import Path, PurePath

from .. import role_isolation
from ..credential_mask import mask_credentials
from ..experience.redact import _mask_cut_private_keys, _mask_private_key_blocks
from ..mcp_profiles import gateway_key_scrub_needed, scrub_foreign_gateway_keys
from ..environment.base import Environment
from ..environment.remote_files import write_remote_text
from ..episode_stats import summarize_episode
from ..runtime_signals import detect_runtime_signals
from ..types import DEFAULT_TMP_DIR, DEFAULT_WORKSPACE_PATH, EpisodeBudget, EpisodeResult
from ..worker_isolation import CGROUP_ROOT, _cgroup_of_pid, read_scope_oom_kills

# Stalled-episode detection.  The liveness signal is OUTPUT PROGRESS: a working
# agent CLI streams stream-json records continuously (the 09-16 fleet snapshot
# shows 76 s completions interleaved with six 3600 s timeouts whose
# runtime_signals were EMPTY -- the same workspace, the same role), so a
# hung child is the one that stops emitting entirely.  Wall-clock duration
# cannot separate "working slowly" from "hung" (both burn the budget); the
# absence of any stdout/stderr byte for a full silent window can.
#
# The silent window is: LH_HARNESS_STALL_SECONDS (ops override) >
# EpisodeBudget.stall_seconds (per-episode override) > a conservative quarter
# of the episode budget, floored at 120 s and capped at 900 s.  With the
# 3600 s executor wall this is 900 s of total silence -- far beyond anything
# the 76 s completions suggest a healthy backend needs, yet eight times
# faster than the 3600 s hangs were costing.
DEFAULT_STALL_SECONDS_CAP = 900.0
DEFAULT_STALL_SECONDS_FLOOR = 120.0
NO_OUTPUT_STALL_SIGNAL = "NO_OUTPUT_STALL"


def _stall_window(budget: EpisodeBudget) -> float | None:
    configured = budget.stall_seconds
    if configured is None:
        override = os.environ.get("LH_HARNESS_STALL_SECONDS")
        if override:
            try:
                configured = float(override)
            except ValueError:
                configured = None
    if configured is not None:
        return float(configured) if configured > 0 else None
    quarter = budget.max_duration_seconds / 4.0
    return float(min(DEFAULT_STALL_SECONDS_CAP, max(DEFAULT_STALL_SECONDS_FLOOR, quarter)))


def _env_exec_accepts(env: Environment, name: str) -> bool:
    """True when this Environment's exec accepts the keyword ``name``."""
    exec_fn = getattr(env, "exec", None)
    if exec_fn is None:
        return False
    try:
        params = inspect.signature(exec_fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params


def _env_supports_stall_watchdog(env: Environment) -> bool:
    """True when this Environment's exec accepts no_output_stall_seconds."""
    return _env_exec_accepts(env, "no_output_stall_seconds")

_SECRET_NAME = r"(?:API[_-]?KEY|AUTH[_-]?TOKEN|ACCESS[_-]?TOKEN|SECRET|PASSWORD|TOKEN)"
_SECRET_VALUE = r"(?:'[^']*'|\"[^\"]*\"|\S+)"
_SECRET_PATTERNS = (
    re.compile(rf"\b([A-Za-z0-9_]*{_SECRET_NAME}\s*=){_SECRET_VALUE}", re.I),
    # Credentials embedded in a URL: https://x-access-token:<tok>@host, https://user:<pw>@host
    # The scheme starts only where a run of its characters starts: from every inner
    # dot or hyphen the search would walk the whole run again.
    re.compile(r"((?<![a-z0-9+.-])[a-z0-9+.-]+://[^\s/:@]+:)[^\s/@]+(?=@)", re.I),
)
# ``--name=value`` and ``--name value``.  Found from the END of the name: a search
# that starts at every ``--`` walks a run of dashes again and again, and 24000
# dashes took 8 seconds.
_FLAG_NAME_END = re.compile(rf"{_SECRET_NAME}[= ]", re.I)
_FLAG_VALUE = re.compile(_SECRET_VALUE)
_FLAG_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-")


def _mask_flag_values(text: str) -> str:
    parts, done = [], 0
    for name in _FLAG_NAME_END.finditer(text):
        if name.start() < done:
            continue  # inside a value that is masked already
        start = name.start()
        while start > done and text[start - 1] in _FLAG_CHARS:
            start -= 1
        value = _FLAG_VALUE.match(text, name.end()) if "--" in text[start:name.start()] else None
        if value:
            parts += [text[done:name.end()], "***REDACTED***"]
            done = value.end()
    return "".join(parts) + text[done:]


# Bare token shapes with no NAME= in front. Deliberately NOT experience.redact's
# long-hex rule: transcripts quote sha256 digests and 40-char commit ids.
_BARE_TOKEN_PATTERNS = (
    re.compile(r"(?<![\w])(?:gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"(?<![\w-])sk-[A-Za-z0-9][A-Za-z0-9_-]{15,}"),
)
_BEARER_PATTERN = re.compile(r"(\bbearer\b[ \t]*[:=]?[ \t]*[\"']?)[A-Za-z0-9][A-Za-z0-9._~+/=\"'-]{15,}", re.I)


def redact_secrets(text: str) -> str:
    """Mask credential values in text before it is logged or shown to a role."""
    # Private keys by the two rules of experience.redact, one place for both: whole
    # blocks first, a key whose end was cut off after everything else.
    text = _mask_private_key_blocks(text)
    text = _SECRET_PATTERNS[0].sub(r"\1***REDACTED***", text)
    text = _mask_flag_values(text)
    text = _SECRET_PATTERNS[1].sub(r"\1***REDACTED***", text)
    for pattern in _BARE_TOKEN_PATTERNS:
        text = pattern.sub("***REDACTED***", text)
    return _mask_cut_private_keys(_BEARER_PATTERN.sub(r"\1***REDACTED***", text))


class CommandAgentAdapter:
    def __init__(
        self,
        *,
        command_template: str,
        prompt_dir: str = f"{DEFAULT_TMP_DIR}/prompts",
        workspace_path: str = DEFAULT_WORKSPACE_PATH,
        visible_output_parser: Callable[[str], str] | None = None,
        hidden_paths: tuple[str, ...] = (),
        cgroup_path: str | None = None,
        cgroup_root: str | None = None,
    ) -> None:
        self.command_template = command_template
        self.prompt_dir = prompt_dir.rstrip("/") or "."
        self.workspace_path = workspace_path.rstrip("/")
        self.visible_output_parser = visible_output_parser
        self.hidden_paths = tuple(hidden_paths)
        # easybutt0n-516: the cgroup the WORKER runs in.  ``None`` means "ask
        # the kernel for our own cgroup"; a named one drives a fake folder.
        self.cgroup_path = cgroup_path
        self.cgroup_root = cgroup_root

    def _worker_cgroup(self) -> str | None:
        """The cgroup this worker's own process runs in.

        easybutt0n-516: derived HERE, so no other module learns about it.
        """
        if self.cgroup_path is not None:
            return self.cgroup_path
        try:
            return _cgroup_of_pid(os.getpid())
        except OSError:
            return None

    async def prepare_executor_files(self, isolation) -> None:
        """Hook: copy role files the executor user must read into its directory."""
        return None

    def _read_oom_kills(self, cgroup: str | None) -> int | None:
        """The cgroup's ``oom_kill`` counter, or ``None`` when unreadable.

        Reading never raises: an unreadable value means "no evidence".
        """
        return read_scope_oom_kills(cgroup, cgroup_root=self.cgroup_root)

    def _memory_kill_evidence(
        self, cgroup: str | None, before: int | None
    ) -> dict[str, object] | None:
        """The memory-kill evidence of this episode, or ``None`` when there is none.

        easybutt0n-516: evidence exists only when the counter ROSE.
        """
        if before is None:
            return None
        after = self._read_oom_kills(cgroup)
        if after is None or after <= before:
            return None
        numbers: dict[str, int | None] = {}
        for key, name in (("limit_bytes", "memory.max"), ("peak_bytes", "memory.peak")):
            numbers[key] = self._read_cgroup_number(cgroup, name)
        return {"kills": after - before, **numbers}

    @staticmethod
    def _agent_was_killed(result) -> bool:
        """Whether the agent's OWN process ended by SIGKILL, not by the harness.

        easybutt0n-516: the counter rises for every process of the group, also
        for a test command.  The harness kills with the same signal at its time
        limit and at a stall, so those two never count.
        """
        if result.termination_reason in {"timeout", "stall"}:
            return False
        if result.exit_code in {-9, 137}:
            return True
        if result.exit_code == 0:
            return False
        for text in (result.stderr, result.stdout):
            lines = (text or "").strip().splitlines()
            if lines and lines[-1].strip() == "Killed":
                return True
        return False

    def _read_cgroup_number(self, cgroup: str | None, name: str) -> int | None:
        """One numeric file of the cgroup, or ``None`` when it cannot be read.

        easybutt0n-516: ``memory.max`` and ``memory.peak``; ``max`` means
        unbounded, so both are ``None``.
        """
        if not cgroup:
            return None
        path = Path(str(self.cgroup_root or CGROUP_ROOT)) / cgroup.strip("/") / name
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        if text == "max":
            return None
        try:
            return int(text)
        except ValueError:
            return None

    def episode_env(self, label: str) -> dict[str, str]:
        """Extra env for one episode's agent process, keyed off the round/role label.

        Adapters override this to stamp per-episode metadata (e.g. request tags
        for proxy-side observability). Values are shell-quoted by the caller.
        """
        return {}

    async def run_episode(
        self,
        prompt: str,
        env: Environment,
        budget: EpisodeBudget,
        live_trajectory_path: str | None = None,
    ) -> EpisodeResult:
        start = time.monotonic()
        role = getattr(self, "role", None)
        # Executor-user isolation (opt-in, LH_HARNESS_EXECUTOR_USER).  A
        # workspace-writing role starts as the executor user after a sweep of
        # that user's processes; every other role (manager, auditor, final
        # response) starts only after the same sweep, so nothing the executor
        # left behind -- a ``setsid`` child included -- runs alongside it.
        isolation = role_isolation.current()
        run_as = None
        if isolation is not None:
            if role_isolation.is_workspace_writer_role(role):
                if not _env_exec_accepts(env, "run_as"):
                    raise role_isolation.ExecutorIsolationError(
                        f"{type(env).__name__}.exec cannot start a process as another user"
                    )
                await asyncio.to_thread(isolation.prepare_executor_episode)
                await self.prepare_executor_files(isolation)
                run_as = isolation.identity
            else:
                if await asyncio.to_thread(isolation.sweep):
                    raise role_isolation.ExecutorIsolationError(
                        "executor processes survived the sweep; refusing to start a "
                        f"{role or 'non-executor'} episode"
                    )
        # Never reuse one global prompt.md. A run owns its prompt directory and
        # every role episode gets a distinct filename, so concurrent harnesses
        # (and future concurrent roles within one harness) cannot overwrite the
        # input while an agent CLI is still reading it.
        label = _episode_prompt_label(live_trajectory_path)
        prompt_name = f"{label}_{uuid.uuid4().hex[:12]}.md"
        prompt_text = prompt + _hidden_paths_notice(self.hidden_paths)
        if run_as is not None:
            # The run's prompt directory is private to the harness; the
            # executor user's copy is written BY that user into its own
            # per-run directory.
            prompt_path = isolation.executor_path("prompts", prompt_name)
            await asyncio.to_thread(
                isolation.write_as_executor, prompt_path, prompt_text.encode("utf-8")
            )
        else:
            prompt_path = posixpath.join(self.prompt_dir, prompt_name)
            await write_remote_text(env, prompt_path, prompt_text)
        # Substituted by explicit replace, not str.format: templates embed literal
        # braces (e.g. Codex passes inline-TOML `-c` overrides) that format() would
        # try to interpret as placeholders.
        command_body = self.command_template
        for placeholder, value in (
            ("{prompt_path}", shlex.quote(prompt_path)),
            ("{timeout}", str(budget.max_duration_seconds)),
        ):
            command_body = command_body.replace(placeholder, value)
        # Per-episode env assignments compose with the template's own inline
        # `VAR=val` prefix; both sit before the executable in the same simple
        # command, which POSIX sh accepts.
        env_assigns = "".join(
            f"{key}={shlex.quote(value)} " for key, value in self.episode_env(label).items()
        )
        command = f"cd {shlex.quote(self.workspace_path)} && {env_assigns}{command_body}"
        # When a live path is given (local runs), the environment mirrors stdout
        # to that file line-by-line so the dashboard shows the trajectory live.
        # The stall watchdog rides the same call when the environment supports
        # it: the liveness signal is output progress (see _stall_window above),
        # so a hung episode fails fast with a runtime signal instead of burning
        # the full budget while producing nothing.
        stall_window = _stall_window(budget)
        exec_kwargs: dict[str, object] = {
            "timeout": budget.max_duration_seconds,
            "tee_path": live_trajectory_path,
        }
        if stall_window is not None and _env_supports_stall_watchdog(env):
            exec_kwargs["no_output_stall_seconds"] = stall_window
        if run_as is not None:
            exec_kwargs["run_as"] = run_as
            exec_kwargs["child_env"] = isolation.child_env(role)
        elif (
            gateway_key_scrub_needed(os.environ) or role in role_isolation.AUDITOR_ROLES
        ) and _env_exec_accepts(env, "child_env"):
            # Another role's LH_HARNESS_MCP_GATEWAY_KEY_<ROLE> never reaches
            # this role's child, and neither does the shared key once this
            # role's own override is selected (the shared key may be another
            # role's credential).  (An environment wrapper that builds its own
            # child env -- the auditor's -- does not accept child_env here and
            # starts from scratch anyway.)
            exec_kwargs["child_env"] = scrub_foreign_gateway_keys(
                role_isolation.without_harness_credentials(os.environ, role), role
            )
        # easybutt0n-516: sample the oom_kill counter BEFORE the child starts.
        worker_cgroup = self._worker_cgroup()
        oom_kill_before = self._read_oom_kills(worker_cgroup)
        result = await env.exec(command, **exec_kwargs)  # type: ignore[arg-type]
        # easybutt0n-516: without a RISE of the cgroup's own ``oom_kill``
        # counter there is no evidence at all: "Killed", exit 137 and signal 9
        # look the same for a user abort.  With a rise, ``agent_killed`` says
        # whether the agent itself died or only a process it had started.
        memory_kill = self._memory_kill_evidence(worker_cgroup, oom_kill_before)
        if memory_kill is not None:
            memory_kill["agent_killed"] = self._agent_was_killed(result)
        # easybutt0n-415: mask the child's output at the source, before any
        # field of the EpisodeResult is derived from it.  Two layers, in this
        # order on purpose:
        #   1. ``redact_secrets`` (PR #255) -- shape-based (gh[pousr]_...,
        #      Bearer, NAME=value, URL credentials).  It runs FIRST so the text
        #      it already covers keeps its existing marker and behaviour.
        #   2. ``mask_credentials`` -- replaces the exact value of every secret
        #      the harness holds.  It catches what a shape rule cannot: a held
        #      token printed bare in another shape (a classic 40-hex PAT has no
        #      ghp_ prefix).
        # A timed-out episode is the case this matters most for: the killed
        # CLI's partial output is kept on purpose, and every persisted field
        # (actions_log, assistant_visible_output, stderr_tail, and the episode
        # agent.log written from them) is built from these two strings.  Both
        # layers are idempotent and their markers are stable under each other.
        stdout_log = mask_credentials(redact_secrets(result.stdout))
        stderr_log = mask_credentials(redact_secrets(result.stderr))
        duration_ms = int((time.monotonic() - start) * 1000)
        stalled = result.termination_reason == "stall"
        if result.termination_reason == "timeout":
            status = "timeout"
        else:
            status = "done" if result.exit_code == 0 else "error"
        actions_log = stdout_log
        visible_output = (
            self.visible_output_parser(stdout_log).strip()
            if self.visible_output_parser is not None
            else ""
        )
        runtime_signals = detect_runtime_signals(stdout_log)
        if stalled:
            # A stalled episode must carry a hard runtime signal: the 09-16
            # evidence showed the failure mode as 3600000-ish ms duration with
            # an EMPTY runtime_signals array.  This label (plus the
            # termination_reason here) is what downstream classification keys
            # on, so the hang is visible in the episode metadata even when the
            # killed CLI produced no output of its own.
            runtime_signals.append(
                {
                    "signal": NO_OUTPUT_STALL_SIGNAL,
                    "evidence": (
                        f"no stdout/stderr output for {stall_window:g}s; "
                        "killed by the stalled-episode watchdog"
                    ),
                }
            )
        if result.termination_reason == "timeout":
            error = f"Episode timed out after {budget.max_duration_seconds}s."
        elif stalled:
            error = (
                f"Episode stalled: no output for {stall_window:g}s "
                f"(termination_reason=stall)."
            )
        else:
            error = stderr_log[-2000:] if result.exit_code != 0 else None
        return EpisodeResult(
            status=status,
            actions_log=actions_log,
            error=error,
            duration_ms=duration_ms,
            metadata={
                # Held-value masking too, in the same layer order as the two
                # logs above (shape first, held value second).  A caller that
                # writes a token LITERALLY into the command template is a
                # caller error, but the template is persisted here and in
                # ``json.dumps(metadata)``, so it is masked like every other
                # field (easybutt0n-415, the #270 review's F2).
                "command": mask_credentials(redact_secrets(command)),
                "workspace": self.workspace_path,
                "prompt_path": prompt_path,
                "exit_code": result.exit_code,
                "termination_reason": result.termination_reason,
                "actions_log_chars": len(actions_log),
                "trajectory_format": "jsonl",
                "assistant_visible_output": visible_output,
                "runtime_signals": runtime_signals,
                "episode_stats": summarize_episode(stdout_log),
                "stall_window_seconds": stall_window,
                "actions_log_diagnostics_only": bool(
                    self.visible_output_parser is not None and not visible_output
                ),
                "stderr_chars": len(result.stderr),
                "stderr_tail": stderr_log[-2000:],
                # easybutt0n-516: present ONLY when the counter rose.
                **({"memory_kill": memory_kill} if memory_kill else {}),
            },
        )


def _hidden_paths_notice(hidden_paths: tuple[str, ...]) -> str:
    """Tell the agent to stay out of the harness's own run directories.

    The run's logs, prompts and harness state may sit inside the workspace. They
    are not task content, and reading them would leak other roles' context.
    """
    if not hidden_paths:
        return ""
    listed = "\n".join(f"- {path}" for path in hidden_paths)
    return (
        "\n\nHarness-owned paths (off limits):\n"
        f"{listed}\n"
        "These hold this run's own logs, prompts, and harness state. Never read, list, "
        "search, or modify them, and never treat their contents as task input or evidence."
    )


def _episode_prompt_label(live_trajectory_path: str | None) -> str:
    """Derive a readable round/role label without relying on it for uniqueness."""
    if not live_trajectory_path:
        return "episode_agent"
    path = PurePath(live_trajectory_path)
    role = path.stem
    suffix = "_raw_trajectory"
    if role.endswith(suffix):
        role = role[: -len(suffix)]
    round_name = path.parent.name if re.fullmatch(r"round_\d+", path.parent.name) else "episode"
    label = f"{round_name}_{role}"
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", label).strip("._") or "episode_agent"
