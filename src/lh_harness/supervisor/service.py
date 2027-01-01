"""Process supervisor used by the standalone Web API.

This is intentionally a small supervisor around the existing CLI rather than
a second implementation of the Manager loop. The worker remains the normal
``lh-harness run`` process, which keeps the execution kernel and old CLI
compatible while giving the workbench a durable owner and command boundary.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import queue as _queue_module
import re
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

from .control_bus import (
    ControlBus,
    RevisionConflict,
    _append_jsonl,
    _atomic_bytes_write,
    _atomic_exclusive_write,
    _ensure_dir_fd_nofollow,
    _ensure_dir_nofollow,
    _open_nofollow,
    _open_private_regular_at,
    _read_json_file,
    _read_jsonl,
)
from ..run_event_types import assert_event_type_is_not_reserved
from .lifecycle import (
    ACTIVE_STATUSES,
    MAX_RESUME_EPOCH,
    RESUME_EPOCH_KEY,
    TERMINAL_STATUSES,
    canonical_lifecycle_status,
    is_terminal_status,
    resume_epoch,
)
from ..agent_registry import normalise_reasoning_effort, supports_reasoning_effort
from .. import worker_isolation
from ..lost_processes import successor_doubt
from ..workspace_park import (
    WorkspaceUnparkError,
    park_epoch_evidence,
    park_workspace,
    unpark_workspace,
)
from ..run_outcome import OutcomeCache
from ..types import (
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_MODEL,
    DEFAULT_DEEPSEEK_HARNESS_MODEL,
    DEFAULT_OPENCODE_MODEL,
    DEFAULT_MAX_ROUNDS,
    MAX_ROUNDS,
    ON_LOST_EXECUTOR_CHOICES,
)
from ..utils.run_boundary import (
    CANONICAL_LOG_DIR,
    LEGACY_LOG_DIR,
    OSWORLD_COMPAT_LOG_DIR,
    _MAX_RUN_ID_CHARS,
    safe_run_control,
    safe_run_dir,
    safe_run_logs,
    safe_run_role,
    safe_run_rounds,
)


logger = logging.getLogger(__name__)


# Keep a private handle for read-only ``ps`` probes. Tests and embedding code
# often replace ``subprocess.Popen`` to model a worker; process identity
# probes must not accidentally become additional worker launches.
_REAL_POPEN = subprocess.Popen

# ``worker.log`` is a diagnostic stream, not an unbounded data store.  Keep a
# generous tail for post-mortem inspection while preventing an old run from
# consuming all disk space when a supervisor is restarted.  The worker still
# writes directly to the file (rather than through an in-memory buffer), so
# this cap is enforced at launch/recovery time; see ``_open_worker_log``.
_MAX_WORKER_LOG_BYTES = 8 * 1024 * 1024
_WORKER_LOG_KEEP_BYTES = 4 * 1024 * 1024
_MAX_SAVED_TASK_BYTES = 100_000
_MAX_ROUND_DIR_SCAN = 10_000
_MISSING_COMPLETION_EVIDENCE = "worker reported completion without explicit completion evidence"


def _config_worker_memory_max() -> str | None:
    """The project config's ``worker_memory_max`` key, read defensively.

    The supervisor must never fail to launch because a config file is
    unreadable or the key is absent; any problem falls back to the module
    default (or the env override applied by ``resolve_memory_limit``).
    """

    try:
        from ..config import PROJECT_CONFIG_PATH, load_run_defaults

        defaults = load_run_defaults(PROJECT_CONFIG_PATH)
        value = defaults.get("worker_memory_max")
        return str(value) if value else None
    except Exception:
        return None


_ROLE_KEYS = ("manager", "executor", "auditor")
_AGENT_CHOICES = frozenset({"codex", "claude_code", "deepseek_harness", "opencode"})

# The pre-spawn agent check names a worker that is not installed on THIS node.
# The wording is a stable, greppable marker: the launcher's non-retryable
# signature list matches it (so a refusal never spawns a retry successor) and
# the refusal text is what the run record and the queue entry both carry.
LAUNCH_REFUSED_PREFIX = "launch_refused"


def launch_refused_reason(agent: str) -> str:
    """The refusal text for a role whose agent has no worker on this node.

    One builder, one wording: the run record's ``failure_reason``, the queue
    entry's reason and the launcher's skip reason must all read the same, so
    an operator (or a test) can match on the exact string.

    What the refusal MEANS for the operator: the launch was refused, so
    nothing was started and no capacity was reserved -- but the refusal is
    detected inside ``create_run``, so a run record and a run directory
    already exist and are then FAILED.  The failed run directory is
    reclaimed by the disk-retention sweep like any other terminal run.
    """

    return f"{LAUNCH_REFUSED_PREFIX}: agent {agent} has no worker on this node"


def _default_model_for_agent(agent: str) -> str:
    if agent == "claude_code":
        return DEFAULT_CLAUDE_MODEL
    if agent == "deepseek_harness":
        return DEFAULT_DEEPSEEK_HARNESS_MODEL
    if agent == "opencode":
        return DEFAULT_OPENCODE_MODEL
    return DEFAULT_CODEX_MODEL


def _normalise_role_configs(
    value: object,
    *,
    agent: str,
    model: str | None,
    reasoning_effort: str | None = None,
    mcp_profile: str | None = None,
    allow_auditor_write_mcp: bool = False,
) -> dict[str, dict[str, str]]:
    """Validate and resolve the three public role bindings.

    An empty mapping means the legacy global ``agent``/``model`` path.  Once a
    caller supplies any role configuration, every public role is resolved to
    an explicit backend and model so switching one role to Claude can never
    inherit a Codex model id (or vice versa).

    ``mcp_profile`` is accepted and resolved just enough to enforce the
    auditor read-only invariant at the API boundary, and -- easybutt0n-440,
    fail closed -- to refuse a profile name that is not a known profile for
    ANY role (``mcp_profiles.resolve_profile`` raises; no fallback to the
    built-in default/audit).  The worker command still
    carries the explicit overrides so the CLI can perform the full precedence
    resolution against the deployment's gateway key and project config.
    """

    from ..mcp_profiles import parse_profile_value

    # easybutt0n-440 (B1/B2/B3): the run-level profile is parsed ONCE here, at
    # the supervisor boundary, whatever the roles carry -- so a bad run-level
    # value is refused even when every role has its own value, and even when
    # there are no role configs at all.  The parsed name (not the raw value)
    # is what the roles inherit below.
    run_profile_name = (
        parse_profile_value("run", mcp_profile, source="mcp_profile") if mcp_profile is not None else None
    )
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("roles must be an object")
    unknown = set(value) - set(_ROLE_KEYS)
    if unknown:
        raise ValueError(f"unknown role configuration: {sorted(unknown)[0]}")
    result: dict[str, dict[str, str]] = {}
    for role in _ROLE_KEYS:
        raw = value.get(role, {})
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ValueError(f"roles.{role} must be an object")
        extra = set(raw) - {"agent", "model", "reasoning_effort", "mcp_profile"}
        if extra:
            raise ValueError(f"unknown roles.{role} field: {sorted(extra)[0]}")
        role_agent = str(raw.get("agent") or agent).strip()
        if role_agent not in _AGENT_CHOICES:
            raise ValueError(
                f"roles.{role}.agent must be codex, claude_code, deepseek_harness, or opencode"
            )
        raw_model = raw.get("model")
        if raw_model is None or (isinstance(raw_model, str) and not raw_model.strip()):
            role_model = model.strip() if role_agent == agent and isinstance(model, str) and model.strip() else _default_model_for_agent(role_agent)
        elif not isinstance(raw_model, str):
            raise ValueError(f"roles.{role}.model must be a string")
        else:
            role_model = raw_model.strip()
        if not role_model or len(role_model) > 256 or "\x00" in role_model:
            raise ValueError(f"roles.{role}.model must be a non-empty string of at most 256 characters")
        result[role] = {"agent": role_agent, "model": role_model}
        # Effort tiers are backend-specific, so a global value only reaches a
        # role that kept the global backend.
        raw_effort = raw.get("reasoning_effort")
        if raw_effort is None and role_agent == agent:
            raw_effort = reasoning_effort
        try:
            role_effort = normalise_reasoning_effort(raw_effort)
        except ValueError as exc:
            raise ValueError(f"roles.{role}.reasoning_effort {exc}") from exc
        if role_effort:
            if not supports_reasoning_effort(role_agent):
                raise ValueError(
                    f"roles.{role}.agent {role_agent} does not accept a reasoning effort"
                )
            result[role]["reasoning_effort"] = role_effort
        # easybutt0n-440 (PR 286 review, B1/B2): the role's own value, else the
        # run-level one, goes through the ONE parser.  A missing field and null
        # are unset; a padded, blank, list, number or boolean value is a
        # refusal naming the role and the field -- never trimmed, never
        # coerced.  The run-level ``mcp_profile`` is applied per role here
        # exactly as before (a role's own value wins), and it is ALSO kept on
        # the run record (``reservation["mcp_profile"]``) so retry / continue
        # can re-apply it (B3).
        raw_mcp_profile = raw.get("mcp_profile", _UNSET_PROFILE)
        if raw_mcp_profile is _UNSET_PROFILE or raw_mcp_profile is None:
            # absent, or JSON null (also unset): the run-level value decides,
            # exactly the precedence used before (null is not a written name)
            raw_mcp_profile = run_profile_name if run_profile_name is not None else _UNSET_PROFILE
        if raw_mcp_profile is not _UNSET_PROFILE:
            name = parse_profile_value(role, raw_mcp_profile, source=f"roles.{role}.mcp_profile")
            if name is not None:
                result[role]["mcp_profile"] = name
        # Resolve just enough to enforce the auditor read-only rule.  A dummy
        # gateway key keeps non-none profiles from being coerced to "none".
        from ..mcp_profiles import resolve_profile

        resolved_mcp = resolve_profile(
            role,
            role_profile=result[role].get("mcp_profile"),
            gateway_key="validation-only",
            allow_auditor_write_mcp=allow_auditor_write_mcp,
        )
        if resolved_mcp.read_only is False and role in {"auditor"}:
            raise ValueError(
                f"roles.{role}.mcp_profile {resolved_mcp.name!r} is not read-only; "
                "auditor roles require a read-only MCP profile"
            )
    return result


#: Sentinel for "the field is absent" at the supervisor boundary: the parser's
#: own ``mcp_profiles._UNSET`` (one sentinel, one meaning: absent IS unset).
#: Imported lazily like every ``mcp_profiles`` import in the supervisor stack.
def _unset_profile() -> object:
    from ..mcp_profiles import _UNSET

    return _UNSET


_UNSET_PROFILE = _unset_profile()


def role_profile_refusal(
    role_configs: object,
    *,
    agent: str,
    model: str | None,
    mcp_profile: str | None = None,
) -> str | None:
    """Return the fail-closed MCP-profile refusal the launch would raise, or None.

    easybutt0n-440 (PR 286 review, CHANGES): one pre-burn check for the
    launcher, re-running exactly what ``_normalise_role_configs`` (and so
    ``create_run``) enforces, and returning the ``ValueError`` text that
    call would raise.  Two refusals qualify, both about the MCP profile:

    * an auditor bound to a non-read-only profile (the task-234 rule);
    * any profile VALUE the ONE parser refuses (``mcp_profiles.parse_profile_value``):
      a padded name, a blank string, a list / number / boolean, a typo, a
      wrong case, a removed profile -- never renamed to the built-in
      ``default`` / ``audit`` and never trimmed (PR 286 review, B4: before,
      only the unknown-name wording was recognised here, so a padded or
      blank profile refused by the normaliser did not stop the launcher).

    Anything else ``_normalise_role_configs`` raises (a bad agent, a bad
    model) is not a profile refusal and is left to ``create_run`` as before.
    Callers that resolve an entry ahead of the supervisor (the queue
    launcher) use this to refuse before a run is reserved.
    """

    try:
        _normalise_role_configs(
            role_configs,
            agent=agent,
            model=model,
            mcp_profile=mcp_profile,
        )
    except ValueError as exc:
        message = str(exc)
        if is_profile_refusal(message):
            return message
    return None


def _owner_run_profile(owner: dict[str, Any]) -> str | None:
    """The run-level ``mcp_profile`` an owner record carries, or None when unset.

    easybutt0n-440 (PR 286 review, B3).  An old record without the key, and
    a record with JSON null, both read as unset.  Any other value is returned
    RAW -- the parser (``_normalise_role_configs``) decides what it is.
    """
    value = owner.get("mcp_profile")
    if value is None:
        return None
    return value  # type: ignore[return-value]


def _owner_has_no_profile(owner: dict[str, Any]) -> bool:
    """True when an owner record names no MCP profile anywhere.

    easybutt0n-440 (PR 286 review, B-2): the pre-PR record shape -- no
    run-level ``mcp_profile`` (absent or null) AND no per-role
    ``role_configs[role]["mcp_profile"]``.  Only such a record consults the
    queue entry on resume; a record that carries a profile, in either place,
    is authoritative exactly as before.
    """
    if owner.get("mcp_profile") is not None:
        return False
    roles = owner.get("role_configs")
    if isinstance(roles, dict):
        for raw in roles.values():
            if isinstance(raw, dict) and raw.get("mcp_profile") is not None:
                return False
    return True


def _merge_queue_role_profiles(
    role_configs: dict[str, dict[str, str | None]] | None,
    pins: dict[str, Any] | None,
) -> dict[str, dict[str, str | None]] | None:
    """Overlay the queue entry's per-role profile pins onto a record's roles.

    easybutt0n-440 (PR 286 review, B-2).  ``pins`` is what the resolver
    returned: ``{role: {"mcp_profile": <RAW>}}``.  The pin is placed on the
    role as a WRITTEN value -- the same shape a queue launch hands
    ``create_run`` (launcher ``_role_configs``) -- so ``_normalise_role_configs``
    parses it with the ONE parser and the reservation / worker argv carry it
    per role.  A role the record already pins keeps its own value (never
    reached from ``_resume_once``, which calls this only for a record with no
    profile at all; kept correct on its own terms).
    """
    if not pins:
        return role_configs
    merged: dict[str, dict[str, str | None]] = {
        role: dict(raw) for role, raw in (role_configs or {}).items() if isinstance(raw, dict)
    }
    for role, pin in pins.items():
        if not isinstance(pin, dict):
            continue
        value = pin.get("mcp_profile")
        if value is None:
            continue
        spec = merged.setdefault(role, {})
        if spec.get("mcp_profile") is None:
            spec["mcp_profile"] = value  # type: ignore[assignment]
    return merged


def is_profile_refusal(message: str) -> bool:
    """True for every MCP-profile refusal text the parser / normaliser raise.

    easybutt0n-440 (PR 286 review, B4): the launcher's pre-start check used to
    recognise only the unknown-name wording, so a padded, blank or wrongly
    typed profile refused by ``_normalise_role_configs`` was NOT recognised
    as a profile refusal and the launcher fell through to ``create_run``.
    Every profile refusal carries ``mcp_profile``; the auditor read-only rule
    names the auditor.  Both spellings are profile refusals.
    """
    return "mcp_profile" in message or ("is not read-only" in message and "auditor" in message)


def auditor_read_only_violation(
    role_configs: object,
    *,
    agent: str,
    model: str | None,
    mcp_profile: str | None = None,
) -> str | None:
    """Return the refusal reason an auditor profile violation would raise.

    Mirrors the ``_normalise_role_configs`` auditor read-only rule: for the
    given launch arguments it re-resolves the auditor profile the same way
    (with a dummy gateway key and the service default
    ``allow_auditor_write_mcp=False``) and returns the exact ``ValueError``
    text ``create_run`` would raise, or ``None`` when the launch validates.
    Callers that resolve an entry ahead of the supervisor (the queue
    launcher) use this to refuse before an attempt is consumed.
    """

    try:
        _normalise_role_configs(
            role_configs,
            agent=agent,
            model=model,
            mcp_profile=mcp_profile,
        )
    except ValueError as exc:
        message = str(exc)
        if "is not read-only" in message and "auditor" in message:
            return message
    return None


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "worker log write made no progress")
        view = view[written:]


def _open_worker_log(path: Path):
    """Open a run-local worker log without following the final symlink.

    The supervisor passes the returned binary file object to ``Popen``.  The
    parent directory is opened first and the final component is then opened
    relative to that descriptor; this closes the common check-then-open race
    where an attacker swaps ``worker.log`` (or the run directory) for a link
    between validation and launch.  Existing oversized logs are compacted to
    their newest tail before the worker starts.

    Platforms without ``O_NOFOLLOW`` are rejected explicitly.  A best-effort
    ``Path.is_symlink`` check would make the security guarantee depend on a
    timing window, which is worse than refusing to launch the worker.
    """

    path = Path(path)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow:
        raise OSError(errno.ENOTSUP, "worker log requires O_NOFOLLOW")
    cloexec = getattr(os, "O_CLOEXEC", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    # O_NONBLOCK prevents opening an attacker-supplied FIFO from hanging the
    # API before the subsequent regular-file check rejects it.  It is ignored
    # by ordinary regular files and inherited harmlessly by the worker.
    file_flags = os.O_RDWR | os.O_CREAT | cloexec | nofollow | nonblock
    parent_fd: int | None = None
    fd: int | None = None
    try:
        # ``dir_fd`` is available on the POSIX platforms supported by the
        # harness.  Fail closed if a Python build does not expose it.
        if os.open not in getattr(os, "supports_dir_fd", set()):
            raise OSError(errno.ENOTSUP, "worker log requires dir_fd support")
        # Walk every parent component with anchored no-follow opens.  Opening
        # ``path.parent`` as one pathname still follows an intermediate
        # symlink and leaves a run-directory swap window.
        parent_fd = _open_nofollow(path.parent, directory=True)
        fd = os.open(path.name, file_flags, 0o600, dir_fd=parent_fd)
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            error_code = errno.EFTYPE if hasattr(errno, "EFTYPE") else errno.EINVAL
            raise OSError(error_code, "worker log is not a regular file")
        # A hard link is another way for a run-local pathname to alias data
        # owned by a different boundary.  There is no legitimate reason for a
        # supervisor log to have multiple directory entries, so reject it just
        # as we reject a symlink.
        if metadata.st_nlink != 1:
            raise OSError(errno.ELOOP, "worker log has multiple hard links")
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            # Permission tightening is defense in depth; the no-follow and
            # regular-file checks remain mandatory.
            pass

        if metadata.st_size > _MAX_WORKER_LOG_BYTES:
            keep = max(1, min(_WORKER_LOG_KEEP_BYTES, _MAX_WORKER_LOG_BYTES))
            start = max(0, metadata.st_size - keep)
            os.lseek(fd, start, os.SEEK_SET)
            tail = bytearray()
            remaining = keep
            while remaining:
                chunk = os.read(fd, remaining)
                if not chunk:
                    break
                tail.extend(chunk)
                remaining -= len(chunk)
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            _write_all(fd, bytes(tail))
            try:
                os.fsync(fd)
            except OSError:
                # The log is diagnostic; inability to flush it must not turn a
                # successfully opened regular file into a launch deadlock.
                pass

        os.lseek(fd, 0, os.SEEK_END)
        # ``a+b`` keeps the descriptor usable for a future in-process
        # compaction while preserving append semantics for the Popen child.
        output = os.fdopen(fd, "a+b", buffering=0)
        fd = None
        return output
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if parent_fd is not None:
            try:
                os.close(parent_fd)
            except OSError:
                pass


def _saved_task_from_rounds(
    runs_root: Path,
    run_id: str,
    *,
    first_line: bool,
) -> str:
    """Read one saved task contract through a fully anchored no-follow walk.

    Round directories and their files are worker/agent writable.  A lexical
    ``glob`` followed by ``Path.read_text`` can therefore follow either
    ``round_001 -> outside`` or ``task_contract.txt -> secret`` after the run
    boundary was checked.  Walk from the canonical runs root with ``openat``
    and ``O_NOFOLLOW`` for every component, then read a bounded regular file.
    """

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = getattr(os, "O_DIRECTORY", 0)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    if not nofollow or not directory or os.open not in getattr(os, "supports_dir_fd", set()):
        return ""
    directory_flags = os.O_RDONLY | directory | nofollow | cloexec
    file_flags = os.O_RDONLY | nofollow | cloexec | getattr(os, "O_NONBLOCK", 0)
    opened: list[int] = []
    try:
        # The runs root is worker-adjacent state; walk it with no-follow
        # semantics just like the nested components below.
        current = _open_nofollow(runs_root, directory=True)
        opened.append(current)
        run_path = safe_run_dir(runs_root, run_id)
        logs_path = safe_run_logs(runs_root, run_path, allow_missing=False) if run_path is not None else None
        role_path = safe_run_role(runs_root, run_path, allow_missing=False) if run_path is not None else None
        if logs_path is None or role_path is None:
            return ""
        for component in (run_id, logs_path.name, role_path.name, "rounds"):
            next_fd = os.open(component, directory_flags, dir_fd=current)
            opened.append(next_fd)
            current = next_fd
        rounds_fd = current
        candidates: list[tuple[int, str]] = []
        with os.scandir(rounds_fd) as entries:
            for entry_number, entry in enumerate(entries):
                if entry_number >= _MAX_ROUND_DIR_SCAN:
                    break
                name = str(entry.name)
                suffix = name.removeprefix("round_")
                if suffix == name or not suffix.isdecimal():
                    continue
                candidates.append((int(suffix), name))
        for _, name in sorted(candidates):
            round_fd: int | None = None
            contract_fd: int | None = None
            try:
                round_fd = os.open(name, directory_flags, dir_fd=rounds_fd)
                contract_fd = os.open("task_contract.txt", file_flags, dir_fd=round_fd)
                metadata = os.fstat(contract_fd)
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_nlink != 1
                    or metadata.st_size > _MAX_SAVED_TASK_BYTES
                ):
                    continue
                raw = bytearray()
                remaining = _MAX_SAVED_TASK_BYTES + 1
                while remaining:
                    chunk = os.read(contract_fd, min(64 * 1024, remaining))
                    if not chunk:
                        break
                    raw.extend(chunk)
                    remaining -= len(chunk)
                if len(raw) > _MAX_SAVED_TASK_BYTES:
                    continue
                text = bytes(raw).decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                if first_line:
                    return text.splitlines()[0].strip()
                return text
            except (OSError, RuntimeError, ValueError):
                continue
            finally:
                if contract_fd is not None:
                    try:
                        os.close(contract_fd)
                    except OSError:
                        pass
                if round_fd is not None:
                    try:
                        os.close(round_fd)
                    except OSError:
                        pass
        return ""
    except (OSError, RuntimeError, ValueError):
        return ""
    finally:
        for fd in reversed(opened):
            try:
                os.close(fd)
            except OSError:
                pass


def _ps_query(pid: int, field: str) -> str | None:
    try:
        probe = _REAL_POPEN(
            ["ps", "-p", str(pid), "-o", field],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        output, _ = probe.communicate(timeout=2)
        if probe.returncode != 0:
            return None
        return str(output or "").strip()
    except (OSError, subprocess.SubprocessError, TypeError, AttributeError):
        return None


def _reconcile_concurrency_from_env() -> int:
    """Bounded in-flight reconcile cap (default 3, 1..8 via env)."""
    raw = os.environ.get("LH_HARNESS_RECONCILE_CONCURRENCY", "")
    try:
        value = int(raw) if raw else 3
    except ValueError:
        value = 3
    return max(1, min(8, value))


def _task_name(task: Any) -> str:
    """First non-empty line of a run's task text, cut to 120 characters."""

    for line in str(task or "").splitlines():
        if line.strip():
            return line.strip()[:120]
    return ""

class IdempotencyConflict(ValueError):
    """Raised when a key is replayed with a different operation payload."""


def _command_fingerprint(command: list[str] | tuple[str, ...] | None) -> str:
    if not command:
        return ""
    return hashlib.sha256(json.dumps([str(item) for item in command], separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def _bare_worker_command(command: list[str]) -> list[str]:
    """Strip a systemd-run scope wrapper, returning the worker argv itself."""

    separator = "--"
    if separator in command:
        index = command.index(separator)
        return command[index + 1 :]
    return list(command)


def _pid_start_identity(pid: int) -> str | None:
    """Return a stable-enough process start marker on the host platform."""

    if pid <= 0:
        return None
    proc_stat = Path(f"/proc/{pid}/stat")
    try:
        raw = proc_stat.read_text(encoding="utf-8", errors="replace")
        # The executable name may contain spaces/parentheses; the final ')'
        # before the state field is the reliable delimiter.
        closing = raw.rfind(")")
        fields = raw[closing + 2 :].split() if closing >= 0 else []
        # /proc/<pid>/stat field 22 is starttime; after pid/comm it is index 19.
        if len(fields) > 19 and fields[19]:
            return f"proc:{fields[19]}"
    except (OSError, UnicodeError):
        pass
    try:
        started = _ps_query(pid, "lstart=")
    except (OSError, subprocess.SubprocessError, TypeError, AttributeError):
        return None
    return f"ps:{started}" if started else None


def _process_identity(pid: int, command: list[str] | tuple[str, ...] | None = None) -> dict[str, str]:
    identity: dict[str, str] = {}
    start = _pid_start_identity(pid)
    if start:
        identity["pid_start_identity"] = start
    fingerprint = _command_fingerprint(command)
    if fingerprint:
        identity["command_fingerprint"] = fingerprint
    return identity


# easybutt0n-176 (decision C11 b): the launch transaction has exactly one
# ambiguous window, and it is the window BETWEEN the durable "spawning"
# reservation and the durable promotion of the owner.  Inside that window a
# worker MAY be alive, so the files alone cannot say whether the launch
# succeeded.  The state names below are the ONE vocabulary the decision
# helper speaks, and every caller uses that helper -- there is no second
# place that guesses.
LAUNCH_STATE_CREATING = "creating"
LAUNCH_STATE_SPAWNING = "spawning"

# The four decisions.  They are strings, not an enum, because the answer is
# written into a durable status record and read back by a later process.
LAUNCH_BUSY = "busy"
LAUNCH_NOTHING_SPAWNED = "nothing_spawned"
LAUNCH_UNKNOWN = "unknown"
LAUNCH_LEGACY_REFUSE = "legacy_refuse"

# easybutt0n-176, review comment 8131900900 (point N1): the reason a run
# fails when its launcher died BEFORE the spawn.  It is written into the
# durable status by ``_refresh`` and read back by ``decide_launch_state``,
# so the writer and the reader MUST agree on the wording -- hence ONE
# constant, used by both.
#
# This reason is the ONLY failure that means "nothing was started".  Every
# other terminal result (a worker that ran and failed, a cancelled run, a
# missing completion evidence) keeps its replay-as-is behaviour.
LAUNCHER_DIED_FAILURE_REASON = (
    "the launcher died before it spawned a worker; nothing was started"
)

# The refusal text for an UNKNOWN launch.  It keeps the historic
# "request is already being created" sentence, so the launcher's
# non-retryable signature list still classifies it as a refusal that must
# never grow a retry successor, and it adds the two facts an operator needs:
# WHICH run is stuck, and that a human must decide.
def launch_unknown_reason(run_id: str) -> str:
    """The refusal text for a launch whose outcome cannot be known."""

    return (
        "request is already being created: launch state is 'spawning' and the "
        f"launcher is gone, so run {run_id} may or may not have a worker; an "
        "operator must decide whether to keep or kill it (the harness will not "
        "relaunch it)"
    )


def _launcher_is_alive(launcher_pid: int, launcher_start_identity: str) -> bool:
    """Is the recorded launcher still the SAME process?

    A pid alone is not an answer: the pid may have been reused by an
    unrelated process after the launcher died.  The recorded start identity
    is what tells the two apart, so a launcher is alive only when the pid
    exists AND its start identity still matches.  A missing identity means
    "cannot prove it is the same process", which counts as GONE -- the
    caller only ever uses this to decide whether the launch is still in
    flight, and a launch that cannot be proven in flight must not be
    treated as a live launch that blocks the key forever.

    The identity is compared only when BOTH sides could be read.  When the
    recorded identity is empty (an old reservation) the caller refuses by
    default and never reaches this function.
    """

    if launcher_pid <= 0:
        return False
    try:
        os.kill(launcher_pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # The process exists but belongs to another user: it is alive.
        return True
    except OSError:
        return False
    if not launcher_start_identity:
        return False
    current = _pid_start_identity(launcher_pid)
    if not current:
        # The pid exists but its start identity cannot be read.  It cannot be
        # the recorded launcher (whose identity WAS read), so the recorded
        # launcher is gone.
        return False
    return current == launcher_start_identity


def _claim_is_held_by_a_live_claimer(owner: dict[str, Any]) -> bool:
    """Is the launcher-died CLAIM still held by a live process?

    easybutt0n-176, review comment 8133655984 (point N1).  The claim record
    carries the claimer's pid AND its start identity.  A claim is honoured
    only while its claimer is still the SAME live process -- the pid must
    exist AND its start identity must still match, which is exactly the
    answer ``_launcher_is_alive`` gives for a launcher.

    A claim whose claimer is gone releases the key: a claimer that died
    before it promoted the owner must not block the key for ever.

    A claim record with NO identity (written before this rule existed) is
    never treated as live.  The rule is "never guess": a claim that cannot
    be PROVEN live does not block the key, and it is not guessed into
    "live" either.
    """

    if not isinstance(owner, dict):
        return False
    try:
        claimer_pid = int(owner.get("launch_claimed_by_pid", 0) or 0)
    except (TypeError, ValueError):
        return False
    if claimer_pid <= 0:
        return False
    claimer_identity = str(owner.get("launch_claimed_by_start_identity") or "")
    if not claimer_identity:
        # An old claim without the identity: it cannot be proven live, so it
        # does not hold the key.  No guess either way about the process.
        return False
    return _launcher_is_alive(claimer_pid, claimer_identity)


def decide_launch_state(
    owner: dict[str, Any],
    status: dict[str, Any],
    *,
    run_id: str,
) -> tuple[str, str]:
    """Decide, FROM THE FILES ALONE, what may happen to a reserved run.

    Returns ``(decision, reason)`` where ``decision`` is one of
    ``LAUNCH_BUSY``, ``LAUNCH_NOTHING_SPAWNED``, ``LAUNCH_UNKNOWN`` or
    ``LAUNCH_LEGACY_REFUSE``.

    THE RULE (easybutt0n-176, decision C11 b), evaluated in this order:

    * A reservation with a durable worker pid is not this helper's business:
      the caller only asks about a run WITHOUT a durable worker pid.
    * A reservation WITHOUT the launcher fields is an OLD record written
      before this rule existed.  It is refused exactly as it was refused
      before -- no guess, no relaunch.
    * The launcher is alive (same pid AND same start identity): BUSY.  The
      launch is still in flight; refuse as today.
    * The launcher is gone and the reservation state is "creating":
      NOTHING_SPAWNED.  The launcher died before it reached the spawn, so no
      worker exists and the key may be used again for the SAME run id --
      exactly once.
    * The launcher is gone and the reservation state is "spawning": UNKNOWN.
      The launcher died inside the ambiguous window, so a worker may or may
      not exist.  Keep refusing, name the run, demand an operator decision,
      and NEVER relaunch.
    * The launcher is gone, the reservation state is "creating", and a status
      poll has ALREADY made the run terminal because of exactly that death
      (the launcher-died failure reason): STILL NOTHING_SPAWNED.  The poll
      changed nothing about the launch -- it only recorded the death -- so
      the same answer applies and the key may be used again for the SAME
      run id, exactly once.  This is the case the review comment 8131900900
      (point N1) named: without it the retry replayed the failed result with
      pid 0 and started no worker at all.
    """

    if not isinstance(owner, dict):
        owner = {}
    if not isinstance(status, dict):
        status = {}

    try:
        launcher_pid = int(owner.get("launcher_pid", 0) or 0)
    except (TypeError, ValueError):
        launcher_pid = 0
    launcher_start_identity = str(owner.get("launcher_start_identity") or "")

    if launcher_pid <= 0 or not launcher_start_identity:
        # An old reservation without the launcher fields: treat as today.
        return LAUNCH_LEGACY_REFUSE, "request is already being created"

    if _launcher_is_alive(launcher_pid, launcher_start_identity):
        return LAUNCH_BUSY, "request is already being created"

    reservation_state = str(owner.get("state") or "")
    if reservation_state == LAUNCH_STATE_CREATING:
        return (
            LAUNCH_NOTHING_SPAWNED,
            "the launcher died before it spawned a worker, so nothing was started",
        )
    if reservation_state == LAUNCH_STATE_SPAWNING:
        return LAUNCH_UNKNOWN, launch_unknown_reason(run_id)
    # A reservation in some other state with a gone launcher: the files do
    # not say what happened.  Refuse rather than guess.
    return LAUNCH_LEGACY_REFUSE, "request is already being created"


def decide_launch_state_for_terminal_run(
    owner: dict[str, Any],
    status: dict[str, Any],
    *,
    run_id: str,
) -> tuple[str, str]:
    """Decide what a same-key retry may do with a run that is ALREADY terminal.

    This is the SECOND half of the one rule, for the case the review comment
    8131900900 (point N1) found: a status poll between the kill and the retry
    had already made the run terminal, so the retry found a finished run and
    replayed its failed result -- with pid 0 and NO worker -- instead of
    launching one.

    The rule is deliberately narrow.  A terminal run is replayed as it was
    today UNLESS ALL of the following hold:

    * the run FAILED, and its failure reason is EXACTLY the launcher-died
      reason (the one wording ``_refresh`` writes when the launcher died
      before the spawn) -- so a worker that ran and failed is NOT affected;
    * the owner record has NO durable worker pid -- so a run whose worker
      existed is NOT affected;
    * the reservation still names a launcher, and that launcher is gone --
      so a live launch is BUSY and an old reservation without the launcher
      fields is refused (no guess);
    * the reservation state is NOT "spawning" -- easybutt0n-176, review
      comment 8133655984 (point N3).  A run whose owner state is "spawning"
      died INSIDE the ambiguous window: a worker may or may not exist, so
      the answer is UNKNOWN and the run is NEVER relaunched.  This case is
      decided from the OWNER STATE, read here, not from anything the caller
      remembered to pass in.

    easybutt0n-176, review comment 8134414381 (point R1, FIX 2) adds ONE
    more case, checked BEFORE the launcher liveness: a claim that was
    RELEASED (``launch_released_at``).  The claimer released it in the
    owner write that recorded a failure BEFORE any Popen, so nothing was
    started -- and the claimer may well still be alive, because the
    claimer is often the long-lived service itself.  A live launcher whose
    claim was released is therefore NOT BUSY: it is a launcher that already
    failed before it spawned anything, and the key must stay usable.

    In that case the answer is NOTHING_SPAWNED and the SAME run id may be
    launched again, exactly once.  Every other terminal result keeps today's
    behaviour: the retry replays it.
    """

    if not isinstance(owner, dict):
        owner = {}
    if not isinstance(status, dict):
        status = {}

    lifecycle = canonical_lifecycle_status(status.get("status"), default="")
    if lifecycle != "failed":
        # Only a failure can be the launcher-died reason.  A cancelled or
        # completed run keeps its replay-as-is behaviour.
        return LAUNCH_LEGACY_REFUSE, "request is already being created"

    reason = str(status.get("failure_reason") or "")
    if reason != LAUNCHER_DIED_FAILURE_REASON:
        # The failure came from the worker, from a missing completion
        # evidence, or from anywhere else.  Replay it as it was replayed
        # before this rule existed.
        return LAUNCH_LEGACY_REFUSE, "request is already being created"

    try:
        owner_pid = int(owner.get("pid", 0) or 0)
    except (TypeError, ValueError):
        owner_pid = 0
    if owner_pid > 0:
        # A worker DID exist.  Never relaunch: replay the result.
        return LAUNCH_LEGACY_REFUSE, "request is already being created"

    # easybutt0n-176, review comment 8134414381 (point R1, FIX 2): a claim
    # that was RELEASED is not a claim any more.  The claimer released it in
    # the very owner write that recorded a failure BEFORE any Popen -- so
    # the claimer itself may still be alive (it is the long-lived service),
    # and the launcher-died reason says plainly that NOTHING was started.
    #
    # The release is therefore checked BEFORE the launcher liveness: a live
    # launcher whose claim was released is NOT a BUSY launch, it is a
    # launcher that already failed before it spawned anything.  Without this
    # the key would be blocked for ever by the very process that has to
    # serve the next retry.
    #
    # The release is only honoured together with the launcher-died reason
    # (checked above), the state "creating" and the absence of a durable
    # worker pid (checked above) -- so a released claim never turns a run
    # that may have a worker into a relaunch.
    if owner.get("launch_released_at"):
        if str(owner.get("state") or "") != LAUNCH_STATE_CREATING:
            # A released claim in any other state: the files do not say
            # what happened.  Refuse rather than guess.
            return LAUNCH_LEGACY_REFUSE, "request is already being created"
        return (
            LAUNCH_NOTHING_SPAWNED,
            "the launcher released the claim before it spawned a worker, "
            "so nothing was started",
        )

    # The owner still has to name a launcher, and that launcher must be gone.
    # A live launcher is BUSY; a reservation without the launcher fields is
    # an old record and is refused without a guess.
    try:
        launcher_pid = int(owner.get("launcher_pid", 0) or 0)
    except (TypeError, ValueError):
        launcher_pid = 0
    launcher_start_identity = str(owner.get("launcher_start_identity") or "")
    if launcher_pid <= 0 or not launcher_start_identity:
        return LAUNCH_LEGACY_REFUSE, "request is already being created"
    if _launcher_is_alive(launcher_pid, launcher_start_identity):
        return LAUNCH_BUSY, "request is already being created"

    # easybutt0n-176, review comment 8133655984 (point N3): the owner state
    # is read HERE, from the reservation itself.  A reservation in the
    # "spawning" state means the launcher died inside the ambiguous window:
    # a worker may or may not exist, so the answer is UNKNOWN and the run is
    # NEVER relaunched.  The refusal names the run and demands an operator
    # decision, exactly like the ordinary launch rule.
    if str(owner.get("state") or "") == LAUNCH_STATE_SPAWNING:
        return LAUNCH_UNKNOWN, launch_unknown_reason(run_id)

    return (
        LAUNCH_NOTHING_SPAWNED,
        "the launcher died before it spawned a worker, so nothing was started",
    )


def _read_json(path: Path) -> dict[str, Any]:
    return _read_json_file(path, max_bytes=8 * 1024 * 1024)


def _ask_only(on_lost_executor: str | None) -> dict[str, str]:
    """The option as part of a create fingerprint: only when it is "ask".

    One key must not answer an "ask" request with a "continue" run or the other
    way round; every fingerprint written before the option stays equal.
    """

    return {"on_lost_executor": on_lost_executor} if on_lost_executor == "ask" else {}


def _owner_on_lost_executor(run_id: str, owner: dict[str, Any]) -> str | None:
    """What this run does with a lost executor, from its own owner record.

    ``None`` when the record names nothing: today's behaviour.  A value that is
    not one of the two refuses the resume: a run that was told to ask must
    never go on without asking because its record is damaged (easybutt0n-493).
    """

    value = owner.get("on_lost_executor")
    if value is None:
        return None
    if value not in ON_LOST_EXECUTOR_CHOICES:
        raise ValueError(
            f"refusing to resume run {run_id}: its record says on_lost_executor={value!r:.40}, "
            f"not one of {', '.join(ON_LOST_EXECUTOR_CHOICES)}; never the default"
        )
    return str(value)


def _finish_policy_line(owner: dict[str, Any] | None) -> str | None:
    """The one short line that says why a run will not ask when it finishes.

    easybutt0n-440: the line is built by the SAME helper the queue entry
    uses, so the queue entry, the run snapshot and the web run view all show
    exactly the same thing.  ``None`` when the run carries no policy at all
    (a direct launch, or a run record written before the fields existed).
    """
    if not isinstance(owner, dict):
        return None
    if "on_finish" not in owner and "result_files" not in owner:
        return None
    from ..on_finish import finish_policy_from_entry

    return finish_policy_from_entry(owner).summary()


def _run_component_name(value: str) -> str | None:
    """Validate one run-directory component without touching the filesystem.

    Mirrors the lexical half of ``run_boundary.safe_run_dir``; the symlink/
    existence half is already handled by ``os.scandir`` in the caller.
    """

    if (
        not value
        or len(value) > _MAX_RUN_ID_CHARS
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
    ):
        return None
    return value


# Memo for the summary list's outcome fields (report.json is parsed once per
# finished run, not on every poll).
_OUTCOME_CACHE = OutcomeCache()


def _summary_logs_dir(run_dir: Path) -> Path:
    """Best-effort log directory name for a summary row (never deep-validated).

    The full path stays on ``list_run_items``/``state_for``; summaries only
    need a stable pointer for filtering by prefix.
    """

    for name in (CANONICAL_LOG_DIR, OSWORLD_COMPAT_LOG_DIR, LEGACY_LOG_DIR):
        candidate = run_dir / name
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            continue
    return run_dir / CANONICAL_LOG_DIR


def _pending_approval(path: Path) -> bool:
    latest: dict[str, dict[str, Any]] = {}
    try:
        records = _read_jsonl(path)
    except (OSError, ValueError, RuntimeError):
        return False
    for value in records:
        if isinstance(value, dict) and isinstance(value.get("approval_id"), str):
            latest[value["approval_id"]] = value
    return any(item.get("status") == "pending" for item in latest.values())


def _report_status(report: dict[str, Any]) -> str:
    """Read a manager report status while tolerating legacy spellings."""

    return canonical_lifecycle_status(report.get("status"), default="") if report else ""


def _masked_record(record: dict[str, Any]) -> dict[str, Any]:
    """Mask credential values in a run record before it is serialised to disk.

    Routes through :func:`lh_harness.credential_mask.mask_credentials` -- the
    one write-time masking function -- via its ``mask_credential_value``
    helper.  The import is deferred: ``credential_mask`` imports
    ``experience.redact``, and ``lh_harness.experience`` imports this package,
    so a module-level import here would be circular.
    """

    from ..credential_mask import mask_credential_value

    return mask_credential_value(record)


def _missing_completion_evidence(report: dict[str, Any], report_status: str | None = None) -> bool:
    return (
        (report_status if report_status is not None else _report_status(report)) == "completed"
        and report.get("completion_satisfied") is not True
    )


def _terminal_status_for_exit(
    *,
    report: dict[str, Any],
    returncode: int | None,
    requested_action: str = "",
) -> tuple[str, str]:
    """Derive process lifecycle status and preserve the audit/report status.

    A zero exit code is not enough to claim success: the manager must have
    written a successful report.  Conversely, every positive non-zero exit is
    a worker failure even if a partial report happens to say ``complete``.
    Only an explicit operator stop/abort is a cancellation; an unsolicited
    signal is treated as a failure/crash.
    """

    action = str(requested_action or "").strip().lower()
    report_status = _report_status(report)
    if action in {"stop", "abort", "cancel"}:
        return "cancelled", report_status
    if returncode is None:
        return "running", report_status
    if returncode != 0:
        return "failed", report_status
    # ``complete``/``completed`` is a claim about the manager's audit result,
    # not proof by itself.  The worker protocol explicitly carries the
    # boolean completion authority; accepting a missing/false value would let
    # a truncated or hand-written report make a clean process look successful.
    if _missing_completion_evidence(report, report_status):
        return "failed", report_status
    if report_status in TERMINAL_STATUSES:
        return report_status, report_status
    # A clean process exit without a report is a protocol failure, never a
    # successful completion.  The caller persists a crash/protocol report.
    return "failed", report_status


def _merge_lifecycle_status(
    current: dict[str, Any],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    """Merge a process observation without regressing a newer decision.

    Supervisor instances may coexist briefly during a restart, and HTTP
    status polling can race a stop/abort request.  Atomic JSON replacement
    prevents torn reads, but a stale poll could still overwrite ``stopping``
    (or a terminal result) with ``running``.  This merge runs under the
    ControlBus process lock and makes those lifecycle decisions monotonic.
    """

    merged = {**current, **candidate}
    current_lifecycle = canonical_lifecycle_status(current.get("status"), default="")
    candidate_lifecycle = canonical_lifecycle_status(candidate.get("status"), default="")
    current_action = str(current.get("requested_action") or "").strip().lower()

    if resume_epoch(candidate) > resume_epoch(current):
        # A resume is the one legitimate way out of a terminal state.  The
        # monotonic guards below exist to stop *stale* observations from
        # regressing a newer decision; a higher epoch is by definition newer,
        # so it supersedes the previous generation's terminal record and its
        # stop/abort intent (which belonged to the run we just reopened).
        for field in (
            "requested_action",
            "stop_requested_at",
            "abort_requested_at",
            "finished_at",
            "failure_reason",
            "exit_code",
        ):
            merged.pop(field, None)
        merged.update({key: value for key, value in candidate.items() if value is not None})
        return merged

    if current_lifecycle in TERMINAL_STATUSES:
        merged["status"] = current_lifecycle
        merged["alive"] = False
        if current.get("finished_at") is not None:
            merged["finished_at"] = current["finished_at"]
        return merged

    if current_action in {"stop", "abort", "cancel"}:
        merged["requested_action"] = current_action
        for field in ("stop_requested_at", "abort_requested_at"):
            if current.get(field) is not None:
                merged[field] = current[field]

    if current_lifecycle == "stopping" or current_action in {"stop", "abort", "cancel"}:
        if candidate_lifecycle in TERMINAL_STATUSES:
            # The operator action has the same precedence here as it has in
            # _terminal_status_for_exit().  This covers the race where a poll
            # observed the exit just before it saw the persisted stop request.
            merged["status"] = "cancelled"
            merged.pop("failure_reason", None)
        else:
            merged["status"] = "stopping"
        return merged

    # A stale poll can also report ``starting``/``idle`` after another
    # supervisor has observed the first event and advanced the run.  Preserve
    # forward progress for active states while still allowing a real
    # waiting_approval <-> running transition at the same phase.
    active_rank = {"idle": 0, "creating": 0, "starting": 1, "running": 2, "waiting_approval": 2}
    if (
        current_lifecycle in active_rank
        and candidate_lifecycle in active_rank
        and active_rank[candidate_lifecycle] < active_rank[current_lifecycle]
    ):
        merged["status"] = current_lifecycle

    return merged


RESUME_MODES = ("continue", "retry")

# Per-workspace launch reservation. A reservation is a lightweight file that
# proves this supervisor process is about to create a run in a workspace. It is
# deliberately outside the run directory so queue launcher and POST /api/runs
# can race-check a workspace without knowing a run id yet. The file is keyed by
# the supervisor PID and a monotonic timestamp; stale files from crashed
# supervisors are ignored by callers that also verify process liveness.
_WORKSPACE_RESERVATION_DIR = ".workspace-reservations"
_WORKSPACE_RESERVATION_STALE_SECONDS = 60.0

# A reopened run keeps its identity and history but must not inherit the
# previous generation's outcome, live process identity, or one-shot idempotency
# marker.
_RESUME_CLEARED_OWNER_KEYS = frozenset({
    "pid",
    "pgid",
    "command",
    "command_display",
    "exit_code",
    "finished_at",
    "failure_reason",
    "requested_action",
    "stop_requested_at",
    "abort_requested_at",
    "idempotency_fingerprint",
    "process_start_time",
    "process_command",
    "signal_mode",
    "attached",
    # easybutt0n-176: a resume is a NEW launch transaction, so the previous
    # epoch's launcher pid/identity must not survive into it.
    "launcher_pid",
    "launcher_start_identity",
})


def _resume_round_budget(owner: dict[str, Any], extra_rounds: int | None) -> int:
    """Choose the round budget for a resumed run.

    ``max_rounds`` is *additional* rounds for the resumed worker (the manager
    adds it to the rounds it restored), so the saved value is a sensible default
    and an explicit operator value simply replaces it.
    """

    if extra_rounds is not None:
        if isinstance(extra_rounds, bool) or not isinstance(extra_rounds, int):
            raise ValueError("extra_rounds must be an integer")
        if not 1 <= extra_rounds <= MAX_ROUNDS:
            raise ValueError(f"extra_rounds must be an integer from 1 to {MAX_ROUNDS}")
        return extra_rounds
    try:
        saved = int(owner.get("max_rounds") or DEFAULT_MAX_ROUNDS)
    except (TypeError, ValueError):
        return DEFAULT_MAX_ROUNDS
    return saved if 1 <= saved <= MAX_ROUNDS else DEFAULT_MAX_ROUNDS


def _lifecycle_command_id(kind: str, epoch: int) -> str:
    """Scope a lifecycle command id to the run's resume generation.

    Command ids are the idempotency key, so a run reopened by ``resume`` must
    not inherit the previous generation's ``lifecycle-stop`` receipt -- that
    would make the new worker's stop look already-delivered and leave it
    running.  Epoch 0 keeps the historical unsuffixed id so existing run
    directories stay compatible.
    """

    return f"lifecycle-{kind}" if epoch <= 0 else f"lifecycle-{kind}@{epoch}"


def repair_run_creation_mirror(runs_root: str | Path, store: Any) -> dict[str, int]:
    """Re-mirror every durable run-creation receipt into ``harness.queue_events``.

    Rule 5 (easybutt0n-176, C3 letter a): the file stays the source of truth.
    A row lost in a crash is written again at the next start of the service, so
    this re-reads the create-run receipts under ``<runs_root>/.idempotency`` and
    calls ``store.mirror_run_creation`` for each that names a queue entry.  It
    only READS the receipts -- it never writes, renames or deletes a file.

    Returns the counts:

    * ``written``        -- the row was (re)written by the mirror;
    * ``present``        -- the row already stood there (a no-op);
    * ``no_queue_entry`` -- the record names no queue entry to mirror into
      (``queue_events.queue_id`` is NOT NULL and references ``harness.queue``,
      so a direct run has no row);
    * ``unreadable``     -- the receipt could not be read as a JSON object;
    * ``failed``         -- the mirror call raised for that record.

    One unreadable file, or one mirror call that raises, never stops the rest:
    each receipt is handled on its own, and the failure is counted and logged.
    """
    counts = {"written": 0, "present": 0, "no_queue_entry": 0, "unreadable": 0, "failed": 0}
    directory = Path(runs_root) / ".idempotency"
    try:
        # Both kinds of receipt: a keyed creation, and a queue launch, which
        # carries no key (C3b FIX 1).
        paths = sorted([*directory.glob("create-*.json"), *directory.glob("queue-create-*.json")])
    except OSError:
        paths = []
    for path in paths:
        # The same bounded reader ``create_run`` uses for the receipt: a broken
        # or oversized file yields {}, which the repair counts as unreadable.
        record = _read_json(path)
        if not record:
            counts["unreadable"] += 1
            logger.warning(
                "easybutt0n-176: could not read run-creation receipt %s; "
                "the other receipts are still mirrored",
                path,
            )
            continue
        if not record.get("queue_id"):
            # A direct run (no queue entry) cannot stand as a row: the foreign
            # key makes it un-mirrorable, so the repair counts it and moves on.
            counts["no_queue_entry"] += 1
            continue
        try:
            outcome = store.mirror_run_creation(record)
        except Exception as exc:  # noqa: BLE001 - one bad receipt must not stop the rest
            counts["failed"] += 1
            logger.warning(
                "easybutt0n-176: repair could not mirror run creation %s (%s); "
                "the file stays the source and a later start retries it",
                record.get("run_id"),
                type(exc).__name__,
            )
            continue
        if outcome == "no_queue_entry":
            counts["no_queue_entry"] += 1
        elif outcome == "present":
            counts["present"] += 1
        elif outcome == "written":
            counts["written"] += 1
        else:
            # ``mirror_run_creation`` promises exactly the three values above;
            # anything else is a contract break, so treat it as a failure.
            counts["failed"] += 1
            logger.warning(
                "easybutt0n-176: repair got unexpected mirror answer %r for run %s",
                outcome,
                record.get("run_id"),
            )
    return counts


def run_mirror_repair_in_background(runs_root: str | Path, store: Any) -> None:
    """Run the run-creation repair once, in the background, after start.

    The web service calls this after ``launcher.start()`` and only when the
    queue store owns the ``harness.queue_events`` table (a ``PgQueueStore``).
    The repair runs in a daemon thread so it never delays the service coming
    up, and it logs its counts in one line.
    """

    def _work() -> None:
        counts = repair_run_creation_mirror(runs_root, store)
        logger.info(
            "easybutt0n-176: repaired run-creation mirror "
            "(written=%d present=%d no_queue_entry=%d unreadable=%d failed=%d)",
            counts["written"],
            counts["present"],
            counts["no_queue_entry"],
            counts["unreadable"],
            counts["failed"],
        )

    thread = threading.Thread(
        target=_work, name="lh-harness-repair-run-creation-mirror", daemon=True
    )
    thread.start()


# easybutt0n-176 (C3b FIX 2): the sentinel a caller may put on the creation
# mirror's queue to ask the one worker to drain out and exit.  It is a module
# object (identity-checked with ``is``), so a queued record can never be
# mistaken for it.
_mirror_worker_stop = object()

# easybutt0n-515 slice B, correction 1: the group worker's stop item.
_group_worker_stop = object()


def _is_this_run_group(cgroup: str, run_id: str) -> bool:
    """Does this recorded group belong to THIS run, by its own name?

    ``worker_isolation`` names a run's group ``worker-<run id made safe and
    cut to 64>-<8 hex>``, so the run id is IN the name.  A record naming any
    other group is refused: that stops a stale record from ending a live
    run's group.
    """

    name = cgroup.strip("/").split("/")[-1]
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", run_id)[:64]
    return name.startswith(f"worker-{safe}-")


class RunSupervisor:
    """Own worker processes and persist their lifecycle metadata."""

    def __init__(
        self,
        runs_root: str | Path,
        *,
        workspace_root: str | Path | None = None,
        attached_only: bool = False,
        attached_run_id: str | None = None,
        worker_memory_max: str | None = None,
        queue_profile_resolver: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    ) -> None:
        self.runs_root = Path(runs_root).expanduser().resolve()
        self.runs_root.mkdir(parents=True, exist_ok=True)
        self.workspace_root = Path(workspace_root or Path.cwd()).expanduser().resolve()
        self.attached_only = bool(attached_only)
        if attached_run_id is not None:
            self._validate_run_id(attached_run_id)
        self.attached_run_id = attached_run_id
        # easybutt0n-440 (PR 286 review, B-2): the hook that names the queue
        # entry's MCP profile for a resume whose owner record carries none.
        # None (the default: CLI, embedded, a supervisor with no queue) keeps
        # every resume byte-identical to before; the web API, which owns the
        # queue store, installs one.  See ``_queue_entry_role_profiles``.
        self._queue_profile_resolver = queue_profile_resolver
        # easybutt0n-176 (C3 letter a): the hook that mirrors a durable run
        # creation into ``harness.queue_events``.  Called AFTER every file
        # write of ``create_run`` (see ``_mirror_run_creation_receipt``); a
        # failure is logged and never fails or delays the creation.  None is
        # the default for a supervisor with no Postgres queue store (the file
        # store), so nothing happens then; the web API installs
        # ``PgQueueStore.mirror_run_creation``.
        self._mirror_run_creation_hook: Callable[[dict[str, Any]], str] | None = None
        # easybutt0n-176 (C3b FIX 2): the creation mirror drains through ONE
        # daemon worker per supervisor off a bounded queue (size 1000) -- no
        # thread per call.  The queue is created here; the worker itself
        # starts LAZILY (``_ensure_mirror_worker``) the first time a receipt
        # is handed over.  A full queue drops the event, counts it and logs
        # once a minute; the repair writes the row at the next start.
        self._mirror_work_queue: "_queue_module.Queue" = _queue_module.Queue(
            self._MIRROR_QUEUE_SIZE
        )
        self._mirror_worker_thread: threading.Thread | None = None
        self._mirror_worker_lock = threading.Lock()
        self._mirror_drop_count = 0
        self._mirror_drop_log_at = -1.0
        # easybutt0n-515 slice B, correction 1: the end of a terminal run's
        # OWN group happens in ITS OWN worker, so the LISTING never waits.
        self._group_work_queue: "_queue_module.Queue" = _queue_module.Queue(
            self._MIRROR_QUEUE_SIZE
        )
        self._group_worker_thread: threading.Thread | None = None
        self._group_worker_lock = threading.Lock()
        # The keys handed over in THIS supervisor's life, and the tries each
        # key has had.  In memory only: the files are the source.
        self._group_queued: set[tuple[str, int]] = set()
        self._group_tries: dict[tuple[str, int], int] = {}
        # Set by ``shutdown()``: after it, no new worker is started.
        self._group_worker_stopped = False
        # TASK 202 + 208: per-worker memory isolation.  The effective limit is
        # the explicit constructor value (already validated by the caller),
        # the LH_HARNESS_WORKER_MEMORY_MAX env override, the project config
        # key, or the default (2G, an RSS bound sized from CT110's measured
        # 9.27 GiB VmPeak with headroom); see
        # worker_isolation.resolve_memory_limit.
        self.worker_memory_max = worker_isolation.resolve_memory_limit(
            explicit=worker_memory_max,
            env=os.environ.get(worker_isolation.ENV_WORKER_MEMORY_MAX),
            config=_config_worker_memory_max(),
        )
        # TASK 211: relocate this process out of the top-level delegated
        # cgroup *at startup*, while it is still the unambiguous sole
        # resident — cgroup v2 refuses subtree_control on a cgroup holding
        # processes (EBUSY), and doing it lazily at the first worker launch
        # would race the launch's own forked children.  The cgroup the
        # workers are capped under is the one the delegation named; this
        # must be set up before any ``worker-*`` child is created.  A failure
        # is only logged by the isolation module — the supervisor still starts.
        try:
            worker_isolation.ensure_service_relocated()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "worker memory isolation: startup self-relocation failed "
                "unexpectedly (%s: %s); worker cgroups may be unavailable",
                type(exc).__name__,
                exc,
            )
        self._processes: dict[str, subprocess.Popen[bytes]] = {}
        self._commands: dict[str, list[str]] = {}
        self._lifecycle_lock = threading.RLock()
        self._reconcile_slots = threading.BoundedSemaphore(
            _reconcile_concurrency_from_env()
        )
        # easybutt0n-17 (CT110 part B): run-scratch /tmp cleanup inputs.  Both
        # are None until the terminal gate first needs them, which resolves
        # them from the environment / settings DB (see
        # ``_scratch_cleanup_inputs``); tests and embedders may set them
        # directly.  ``_scratch_orphans_swept`` makes the start-up orphan
        # sweep a one-shot per supervisor lifetime.
        self.scratch_root: str | Path | None = None
        self.scratch_config: Any = None
        self._scratch_orphans_swept = False

    @contextmanager
    def _supervisor_locked(self):
        """Serialize launch/resume idempotency transactions across workers."""

        lock_path = self.runs_root / ".supervisor.lock"
        handle = None
        flock = None
        raw_fd: int | None = None
        parent_fd: int | None = None
        try:
            import fcntl  # type: ignore

            flock = fcntl
            # Idempotency is a cross-process protocol. Fail closed if the
            # lock path is a symlink, hard-link alias, or special file.
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            if not nofollow:
                raise OSError("secure supervisor locking is unavailable")
            # Hold the descriptor returned by the anchored directory walk and
            # create/open the lock relative to it.  This removes the prior
            # validate-then-reopen race on ``runs_root``.
            parent_fd = _ensure_dir_fd_nofollow(lock_path.parent)
            raw_fd = _open_private_regular_at(parent_fd, lock_path.name, os.O_RDWR)
            handle = os.fdopen(raw_fd, "a+")
            raw_fd = None
            flock.flock(handle.fileno(), flock.LOCK_EX)
        except (ImportError, OSError) as exc:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
                handle = None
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
            raise RuntimeError("secure supervisor locking is unavailable") from exc
        try:
            yield
        finally:
            if handle is not None:
                try:
                    if flock is not None:
                        flock.flock(handle.fileno(), flock.LOCK_UN)
                finally:
                    handle.close()
            if parent_fd is not None:
                try:
                    os.close(parent_fd)
                except OSError:
                    pass

    @staticmethod
    def _idempotency_key(value: str | None) -> str:
        key = str(value or "").strip()
        if len(key) > 256 or "\x00" in key:
            raise ValueError("Idempotency-Key must be at most 256 characters")
        return key

    def _idempotency_path(self, operation: str, key: str) -> Path:
        digest = hashlib.sha256(f"{operation}\0{key}".encode("utf-8")).hexdigest()
        return self.runs_root / ".idempotency" / f"{operation}-{digest}.json"

    @staticmethod
    def _write_idempotency(path: Path, payload: dict[str, Any]) -> None:
        # easybutt0n-415: the replayed result carries the run's inputs (the
        # task, the owner record).  Mask the record before it is serialised;
        # the fingerprint beside it is a SHA-256 over the caller's verbatim
        # request, so a retry still compares like with like.
        data = (
            json.dumps(_masked_record(payload), ensure_ascii=False, sort_keys=True) + "\n"
        ).encode("utf-8")
        _atomic_bytes_write(path, data)

    @staticmethod
    def _read_idempotency(path: Path) -> dict[str, Any]:
        return _read_json(path)

    # easybutt0n-176 (C3b FIX 2): ONE daemon worker per supervisor drains the
    # creation mirror -- no thread per call, so a slow or hanging store can
    # pile events up behind the bounded queue instead of holding the creation
    # hostage (the old per-call thread waited on the hook for up to five
    # seconds INSIDE the creation).  The queue holds 1000 records; beyond
    # that an event is DROPPED, counted and logged once a minute, and the
    # repair at the next start writes the row from the file (the file stays
    # the source, so a dropped mirror costs nothing).  The store side keeps
    # its own statement and lock timeout of 5 seconds
    # (``_MIRROR_STATEMENT_TIMEOUT_SECONDS``), so one hanging call cannot hold
    # the single worker for ever.
    _MIRROR_QUEUE_SIZE = 1000
    _MIRROR_STATEMENT_TIMEOUT_SECONDS = 5.0
    _MIRROR_DROP_LOG_INTERVAL_SECONDS = 60.0
    # A mirror burst is short (one or a few creations); the worker exits
    # after this long without a queued receipt and the NEXT receipt starts
    # a fresh one lazily -- so an idle supervisor holds no worker thread.
    _MIRROR_IDLE_EXIT_SECONDS = 0.1
    # easybutt0n-515 slice B, correction 1: the end waits at most this long
    # for the group to empty, OUTSIDE the run's lock.
    _END_GROUP_WAIT_SECONDS = 2.0
    # ... and it is tried at most this many times: the first two failures
    # are logged at INFO, the third one ONCE at WARNING, and after that the
    # key is never queued again in this supervisor's life.
    _END_GROUP_TRIES = 3
    # The worker waits for the queue to go QUIET (no new key for this long)
    # before it takes the first key: a listing queues one key per run, so
    # the ends happen after the listing, never inside it.
    _END_GROUP_QUIET_SECONDS = 0.02

    def _mirror_worker_queue(self) -> "_queue_module.Queue":
        """The creation mirror's bounded queue (created with the supervisor)."""
        return self._mirror_work_queue

    def _ensure_mirror_worker(self) -> None:
        """Start the supervisor's ONE mirror worker; a failure is logged.

        The worker starts LAZILY, under its own small lock, which guards
        only the thread creation -- the creation path holds no lock for the
        put itself.  A failure to start (an OS thread-creation error) is
        caught and logged; the next put retries, and the repair at the next
        start still writes the row.
        """
        # Always decided under the small lock: an idle worker leaves under the
        # same lock (``_mirror_worker_loop``), so a receipt put just before
        # this call either finds the worker still draining or starts a new one.
        with self._mirror_worker_lock:
            thread = self._mirror_worker_thread
            if thread is not None and thread.is_alive():
                return
            worker = threading.Thread(
                target=self._mirror_worker_loop,
                name="lh-harness-mirror-run-creation",
                daemon=True,
            )
            try:
                worker.start()
            except (RuntimeError, OSError) as exc:
                # The worker could not start: log and carry on -- the creation
                # is unaffected, and the repair writes the row at the next
                # start.  The next put retries the start.
                logger.warning(
                    "easybutt0n-176: could not start the run-creation mirror worker "
                    "(%s); the creation is unaffected, the repair writes the row "
                    "at the next start",
                    type(exc).__name__,
                )
                return
            self._mirror_worker_thread = worker

    def _mirror_worker_loop(self) -> None:
        """Drain the mirror queue: one hook call per written record.

        Each hook call is bounded by the store's own 5 second statement and
        lock timeout, so one hanging call frees the worker after that.  A
        hook failure is logged with the run id and the error class only and
        swallowed -- the worker keeps draining, and the repair writes the row
        at the next start.  ``_mirror_worker_stop`` marks the loop's exit;
        the queue is left with whatever it still holds (the process is going
        down anyway, and the repair covers the rest).

        An idle worker exits after ``_MIRROR_IDLE_EXIT_SECONDS`` without a
        queued receipt; the NEXT receipt starts a fresh one lazily
        (``_ensure_mirror_worker``), so an idle supervisor holds no mirror
        thread at all.
        """
        work_queue = self._mirror_work_queue
        while True:
            try:
                item = work_queue.get(timeout=self._MIRROR_IDLE_EXIT_SECONDS)
            except _queue_module.Empty:
                # Nothing to mirror for a while: exit, but only if that is
                # still true under the lock.  Without the second look a receipt
                # put between the timeout and the exit would see a live thread,
                # start none, and wait in the queue for the next creation.
                with self._mirror_worker_lock:
                    if not work_queue.empty():
                        continue
                    if self._mirror_worker_thread is threading.current_thread():
                        self._mirror_worker_thread = None
                    return
            try:
                if item is _mirror_worker_stop:
                    return
                record = item
                hook = self._mirror_run_creation_hook
                if hook is None:
                    continue
                run_id = str(record.get("run_id") or "")
                try:
                    hook(record)
                except BaseException as exc:  # noqa: BLE001 - the worker must keep draining
                    logger.warning(
                        "easybutt0n-176: mirror of run creation %s failed (%s); the "
                        "file stays the source and the repair writes the row at the "
                        "next start",
                        run_id,
                        type(exc).__name__,
                    )
            finally:
                work_queue.task_done()

    def _mirror_run_creation_receipt(self, record: dict[str, Any]) -> None:
        """Hand one just-written creation receipt to the mirror worker.

        ``create_run`` calls this AFTER each of its file writes.  The file is
        the source of truth; the row in ``harness.queue_events`` is a mirror
        that a restart can repair.  Rule 4 as FIXED (C3b FIX 2), letter of
        the law:

        * no hook installed (a file-store supervisor) -> nothing happens;
        * the creation does ``put_nowait`` and GOES ON: no wait, no thread
          per call, and no lock is held for the put (only the worker's own
          small lock, and only around the thread start);
        * the record handed over is the one as it was WRITTEN, after
          masking -- never the original in-memory dict (C3b FIX 3):
          ``_write_idempotency`` masked a COPY for the file, so the original
          could still carry a token-shaped string the file does not;
        * a queue-full drop is counted and logged once a minute; the repair
          at the next start writes the row;
        * a hook failure is logged with the run id and the error CLASS only
          and swallowed -- the creation neither fails nor is delayed.
        """
        hook = self._mirror_run_creation_hook
        if hook is None:
            return
        # FIX 3: the hook sees the record as it was WRITTEN, after masking --
        # ``_masked_record`` builds a NEW dict, so this never mutates the
        # record the caller (or the fingerprint) still reads.  For a
        # queue-create record there is no key, so the store's payload carries
        # ``key_sha256: null``; for a keyed receipt the masked key is what
        # was written.  Online and repair read the same bytes back, so they
        # give byte-equal payloads for the same file.
        written_record = _masked_record(record)
        # A put cannot raise here except when the queue is full; it takes no
        # wait and holds no lock of the creation's own.
        try:
            self._mirror_worker_queue().put_nowait(written_record)
        except _queue_module.Full:
            # FIX 2: the queue is full -- DROP the event, count it, and log
            # once a minute.  The file stays the source, so the repair at
            # the next start writes the row; the creation goes on.
            dropped = self._mirror_drop_count + 1
            self._mirror_drop_count = dropped
            now = time.monotonic()
            if now - self._mirror_drop_log_at >= self._MIRROR_DROP_LOG_INTERVAL_SECONDS:
                self._mirror_drop_log_at = now
                logger.warning(
                    "easybutt0n-176: the run-creation mirror queue is full; %d mirror "
                    "event(s) dropped so far (log repeats once a minute). The "
                    "creation is unaffected; the repair writes the row at the next "
                    "start.",
                    dropped,
                )
        self._ensure_mirror_worker()

    @staticmethod
    def _write_task_file(path: Path, task: str) -> None:
        """Persist the worker prompt without putting it in ``ps`` arguments."""

        _atomic_bytes_write(path, (task + "\n").encode("utf-8"))

    def _spawn_isolated(
        self,
        *,
        isolation: Any,
        run_id: str,
        cwd: str,
        env: dict[str, str],
        output_path: Path,
        output: Any,
    ) -> tuple[dict[str, Any], subprocess.Popen[bytes]]:
        """Popen the isolated worker, capturing its launch record.

        Scope launches that never created their cgroup (systemd-run could not
        reach a manager, was refused, or otherwise died before starting the
        wrapped command) retry here: the retry prefers the delegated cgroup
        mechanism (an RSS bound that needs no systemd manager — the only
        mechanism that works on CT110, which has no polkit daemon and no
        user manager) and, when the service's cgroup subtree is not
        delegated either, launches the worker unbounded with a loud log
        (TASK 208: an address-space rlimit cannot bound a Node 22/V8 agent
        worker, so no rlimit fallback exists).  The decision is structural —
        non-zero exit with no scope cgroup — not a stderr phrase match.
        """

        record = isolation.record()
        process = subprocess.Popen(
            isolation.command,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
            preexec_fn=isolation.preexec,
        )
        record["oom_kill_base"] = None
        if isolation.mechanism == worker_isolation.MECHANISM_SCOPE:
            cgroup = worker_isolation.scope_cgroup_for_pid(process.pid, isolation.unit)
            if cgroup is None:
                # The launcher may still be dying: settle its exit code before
                # deciding the launch failed (a live poll() of None is not
                # proof the scope is coming).
                returncode = worker_isolation.await_scope_exit(process)
                tail = self._scope_failure_tail(output_path)
                if worker_isolation.scope_launch_failed(returncode, tail):
                    try:
                        process.kill()
                    except OSError:
                        pass
                    process.wait(timeout=10)
                    fallback = worker_isolation.fallback_plan(
                        isolation.limit,
                        # Re-derive the bare worker command from the scope argv.
                        _bare_worker_command(isolation.command),
                        run_id,
                    )
                    logger.warning(
                        "worker memory isolation: run %s scope %s did not start; retrying with mechanism=%s",
                        run_id,
                        isolation.unit,
                        fallback.mechanism,
                    )
                    process = subprocess.Popen(
                        fallback.command,
                        cwd=cwd,
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                        env=env,
                        preexec_fn=fallback.preexec,
                    )
                    record = fallback.record()
                    if fallback.cgroup and worker_isolation.verify_pid_cgroup(
                        process.pid, fallback.cgroup
                    ):
                        # The preexec moved the child into its cgroup; record
                        # the resolved path and the oom baseline so a later
                        # death can be attributed to the RSS cap.
                        record["cgroup"] = fallback.cgroup
                        record["oom_kill_base"] = worker_isolation.read_scope_oom_kills(
                            fallback.cgroup
                        )
                    elif fallback.cgroup:
                        # Never record a bound the child is not under.
                        logger.warning(
                            "worker memory isolation: run %s child pid %s did not "
                            "land in its prepared cgroup %s; correcting the record",
                            run_id,
                            process.pid,
                            fallback.cgroup,
                        )
                        record["cgroup"] = ""
                    return record, process
            record["cgroup"] = cgroup or ""
            record["oom_kill_base"] = worker_isolation.read_scope_oom_kills(cgroup)
        return record, process

    def _scope_failure_tail(self, output_path: Path) -> bytes:
        """Read the first 8 KiB of the worker log to detect scope bootstraps."""

        try:
            with output_path.open("rb") as handle:
                return handle.read(8 * 1024)
        except OSError:
            return b""

    def _existing_run_result(
        self,
        run_id: str,
        *,
        expected_fingerprint: str | None = None,
    ) -> dict[str, Any] | None:
        run_dir = self._run_dir(run_id)
        logs = self._run_logs_dir(run_id)
        owner = _read_json(run_dir / "control" / "owner.json")
        if not owner or str(owner.get("run_id") or run_id) != run_id:
            return None
        marker = str(owner.get("idempotency_fingerprint") or "")
        if expected_fingerprint and marker != expected_fingerprint:
            # A deterministic idempotency run id must never be used to adopt an
            # unrelated pre-existing worker.
            return None
        status = _read_json(run_dir / "control" / "status.json")
        owner_pid = int(owner.get("pid", 0) or 0)
        lifecycle = canonical_lifecycle_status(status.get("status"), default="")
        # A reservation owner is written before Popen.  It is not a successful
        # create result until a pid is durable, or the run has reached a
        # terminal state after a launch attempt.
        if owner_pid <= 0 and lifecycle not in TERMINAL_STATUSES:
            return None
        return {
            "id": run_id,
            "task": str(owner.get("task") or ""),
            "status": str(status.get("status") or owner.get("state") or "starting"),
            "log_dir": str(logs),
            "owner": owner,
        }

    def _run_dir(self, run_id: str) -> Path:
        self._validate_run_id(run_id)
        path = safe_run_dir(self.runs_root, run_id)
        if path is None:
            raise ValueError("invalid run id")
        return path

    def _claim_launcher_died_run(self, run_id: str) -> bool:
        """Atomically claim a terminal run whose launcher died before the spawn.

        easybutt0n-176, review comment 8131900900 (point N1).  The same-key
        retry of such a run must launch exactly ONE worker, even when two
        retries race.  The winner is therefore decided by a CLAIM in the
        durable owner record, not by a best-effort check that two racers can
        both pass:

        the claim is a read-modify-write of ``control/owner.json`` under the
        run's cross-process control lock (``ControlBus.update_owner``), so
        exactly one racer sees the record still unclaimed and performs the
        transition, and every other racer sees the claim already taken and
        refuses.

        The claim writes the CLAIMING launcher's own pid and start identity
        into the reservation, so a later reader applies the ordinary launch
        rule to it: the claimer is alive -> BUSY -> refuse.  The claim is a
        reservation state, not a new outcome, so the state vocabulary stays
        the one vocabulary.

        easybutt0n-176, review comment 8133655984 (point N1): the claim must
        not outlive its claimer.  A claimer that dies BETWEEN winning the
        claim and promoting the owner (``bus.write_owner(reservation)``)
        would otherwise block its key for ever, because the claim was
        honoured with no liveness check at all.  The claim therefore records
        the claimer's START IDENTITY next to its pid, and is honoured only
        while that claimer is still the SAME live process (pid present AND
        the same start identity -- the existing ``_pid_start_identity``
        helper, the same answer ``_launcher_is_alive`` gives).

        A claim whose claimer is gone counts as UNCLAIMED and may be taken
        over by a new retry.  A claim record that carries NO identity (an
        old record written before this rule existed) is never treated as
        live: a claim that cannot be proven live must not block the key
        for ever, and it must not be guessed into "live" either.

        Returns True when THIS caller won the claim, False when somebody
        else already holds it.
        """

        run_dir = self._run_dir(run_id)
        bus = ControlBus(run_dir)
        claimer_pid = os.getpid()
        claimer_identity = _pid_start_identity(claimer_pid)

        def _update(current: dict[str, Any]) -> dict[str, Any]:
            if not isinstance(current, dict):
                return current
            try:
                owner_pid = int(current.get("pid", 0) or 0)
            except (TypeError, ValueError):
                owner_pid = 0
            if owner_pid > 0:
                # A worker exists: never claim.
                return current
            state = str(current.get("state") or "")
            if state == LAUNCH_STATE_SPAWNING:
                # The ambiguous window: never claim.
                return current
            claimed_by = str(current.get("launch_claimed_by_pid") or "")
            if claimed_by:
                # Somebody else already claimed it.  Keep their claim; the
                # loser refuses -- UNLESS that claimer is gone.  A claim
                # whose claimer died before it promoted the owner blocks the
                # key for ever, so a dead claimer releases the key.
                if _claim_is_held_by_a_live_claimer(current):
                    return current
                # The claimer is gone (or the claim cannot be proven live):
                # the key is free again for the same run id.
                return {
                    **current,
                    "state": LAUNCH_STATE_CREATING,
                    "launcher_pid": claimer_pid,
                    "launcher_start_identity": claimer_identity,
                    "launch_claimed_by_pid": claimer_pid,
                    "launch_claimed_by_start_identity": claimer_identity,
                    "launch_claimed_at": time.time(),
                    # easybutt0n-176, review comment 8134414381 (point R1,
                    # FIX 2): a PREVIOUS release marker is dropped by the
                    # claim that takes over.  The release belonged to the
                    # claim that failed before it spawned; this claim is a
                    # NEW attempt, and it must not look like a released
                    # one.
                    "launch_released_at": None,
                }
            return {
                **current,
                "state": LAUNCH_STATE_CREATING,
                "launcher_pid": claimer_pid,
                "launcher_start_identity": claimer_identity,
                "launch_claimed_by_pid": claimer_pid,
                "launch_claimed_by_start_identity": claimer_identity,
                "launch_claimed_at": time.time(),
                # easybutt0n-176, review comment 8134414381 (point R1,
                # FIX 2): the same here -- a claim that takes over a
                # released record drops the release marker, so the release
                # is read as the history it is and not as a permanent flag.
                "launch_released_at": None,
            }

        updated = bus.update_owner(_update)
        if not isinstance(updated, dict):
            return False
        return str(updated.get("launch_claimed_by_pid") or "") == str(claimer_pid)

    def _run_logs_dir(
        self,
        run_id: str,
        *,
        require_role_management: bool = False,
        allow_missing: bool = True,
    ) -> Path:
        """Return a run-local logs path after rejecting symlinked layouts."""

        run_dir = self._run_dir(run_id)
        logs = safe_run_logs(
            self.runs_root,
            run_dir,
            require_role_management=require_role_management,
            allow_missing=allow_missing,
        )
        if logs is None:
            raise ValueError("run logs path is outside its run boundary")
        return logs

    @staticmethod
    def _validate_run_id(run_id: str) -> None:
        if (
            not isinstance(run_id, str)
            or not run_id
            or len(run_id) > 128
            or run_id in {".", ".."}
            or "/" in run_id
            or "\\" in run_id
            or any(ord(char) < 0x20 or ord(char) == 0x7F for char in run_id)
        ):
            raise ValueError("invalid run id")

    def _assert_run_scope(self, run_id: str, *, for_attach: bool = False) -> None:
        """Keep an embedded/attached supervisor bound to exactly one run."""

        if not self.attached_only or for_attach:
            return
        if not self.attached_run_id:
            raise ValueError("attached supervisor has no attached run")
        if run_id != self.attached_run_id:
            raise ValueError("attached supervisor cannot access another run")

    def _bus(self, run_id: str) -> ControlBus:
        self._assert_run_scope(run_id)
        run_dir = self._run_dir(run_id)
        if safe_run_control(self.runs_root, run_dir, allow_missing=True) is None:
            raise ValueError("run control path is outside its run boundary")
        return ControlBus(run_dir)

    def _is_alive(self, run_id: str) -> bool:
        process = self._processes.get(run_id)
        if process is not None:
            return process.poll() is None
        owner = self._bus(run_id).read_owner()
        pid = int(owner.get("pid", 0) or 0)
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        # An embedded supervisor controls its hosting process directly.  The
        # PID cannot be reused while that same process is executing this code;
        # avoid requiring a command-line match in test runners and wrappers.
        # In particular, ``lh-harness run --dashboard`` generates its run id
        # after the process has started, so that id can never appear in the
        # original argv unless the caller supplied ``--run-id`` explicitly.
        if bool(owner.get("attached")) and pid == os.getpid():
            return True
        # After an API restart the in-memory Popen handle is gone. Confirm the
        # PID still belongs to the same worker instead of trusting a reused PID
        # from an unrelated process.
        expected_start = str(owner.get("pid_start_identity") or "")
        current_start = _pid_start_identity(pid)
        if expected_start:
            if not current_start or current_start != expected_start:
                return False
        elif not process:
            # A restarted API has no Popen handle and no durable identity to
            # distinguish a reused PID. Fail closed rather than signalling it.
            return False
        try:
            current = _ps_query(pid, "command=") or ""
        except (OSError, subprocess.SubprocessError, TypeError, AttributeError):
            return False
        if not current:
            return False
        if "lh-harness" not in current and "lh_harness" not in current:
            return False
        # Require the durable run boundary to be visible in argv as well. A
        # same-named executable alone is not enough protection from PID reuse.
        if run_id not in current:
            return False
        return True

    def can_control(self, run_id: str) -> bool:
        if self.attached_only and run_id != self.attached_run_id:
            return False
        if self.attached_only and not self.attached_run_id:
            return False
        status = self._bus(run_id).read_status()
        if status.get("managed") is False:
            return False
        if canonical_lifecycle_status(status.get("status")) in TERMINAL_STATUSES:
            return False
        if status.get("stop_requested_at") or status.get("abort_requested_at"):
            return False
        if canonical_lifecycle_status(status.get("status")) == "stopping":
            return False
        owner = self._bus(run_id).read_owner()
        if owner.get("managed") is False or owner.get("attached") is False:
            return False
        return self._is_alive(run_id)

    def _persist_failure_report(
        self,
        run_id: str,
        *,
        status: dict[str, Any],
        returncode: int | None,
        reason: str,
        report: dict[str, Any],
    ) -> None:
        """Persist a durable explanation when a worker exits unexpectedly.

        ``reason`` is free text (a worker ``failure_reason``, an exit
        explanation) and ``task`` is the caller's prompt, so both diagnostics
        are masked once here, before serialisation -- the single point where
        the crash record and the supervisor-generated ``report.json`` reach
        disk.
        """

        logs = self._run_logs_dir(run_id)
        _ensure_dir_nofollow(logs)
        crash = _masked_record(
            {
                "schema_version": 1,
                "supervisor_generated": True,
                "status": "failed",
                "run_id": run_id,
                "exit_code": returncode,
                "reason": reason,
                "observed_at": time.time(),
                "report_status": _report_status(report),
            }
        )
        target = logs / "crash_report.json"
        # Use a unique temporary path so an API restart cannot leave a partial
        # report.  This is intentionally local rather than going through the
        # manager's report writer, which may still be diagnosing its own error.
        try:
            self._write_private_atomic_json(target, crash)
            if not report:
                report_path = logs / "report.json"
                report_payload = _masked_record(
                    {
                        "schema_version": 2,
                        "status": "failed",
                        "task": str(self._bus(run_id).read_owner().get("task") or ""),
                        "completion_satisfied": False,
                        "error": reason,
                        "supervisor_generated": True,
                        "exit_code": returncode,
                    }
                )
                self._write_private_atomic_json(report_path, report_payload)
        except OSError:
            # Lifecycle state remains useful even if a read-only filesystem
            # prevents the diagnostic artifact from being written.
            pass

    @staticmethod
    def _write_private_atomic_json(path: Path, value: dict[str, Any]) -> None:
        """Atomically write a bounded supervisor diagnostic without following a link."""

        payload = (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_bytes_write(path, payload)

    def _record_park_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        """Append one ``workspace.parked`` event to the run's role events log.

        ``payload`` carries free text from the park (the stash message, a git
        error that can embed a clone URL), so the whole record is masked once
        before it is appended.
        """

        # easybutt0n-450: the supervisor writes parking provenance only; the
        # harness's ruling is refused here like at every other ledger writer.
        # Checked outside the swallow-all below so a refusal is a real error.
        assert_event_type_is_not_reserved(event_type)
        assert_event_type_is_not_reserved((payload or {}).get("type"))
        try:
            logs = self._run_logs_dir(run_id)
            role_dir = logs / "role_orchestration"
            role_dir.mkdir(parents=True, exist_ok=True)
            record = _masked_record(
                {
                    "schema_version": 2,
                    "event_id": f"{run_id}:park-{time.time():.6f}",
                    "type": event_type,
                    "ts": time.time(),
                    "run_id": run_id,
                    "payload": payload,
                }
            )
            _append_jsonl(role_dir / "events.jsonl", record)
        except (OSError, ValueError, RuntimeError):
            # Parking itself has already happened (or safely not happened);
            # a read-only or replaced run directory must not turn the park
            # into a crash.
            logger.exception("park event recording failed for run %s", run_id)

    def _record_park_report(self, run_id: str, report_payload: dict[str, Any]) -> None:
        """Persist the park summary (backup ref, stash) beside the run report."""

        try:
            logs = self._run_logs_dir(run_id)
            _ensure_dir_nofollow(logs)
            self._write_private_atomic_json(logs / "park.json", _masked_record(report_payload))
        except (OSError, ValueError, RuntimeError):
            logger.exception("park report recording failed for run %s", run_id)

    def _record_park_service_event(self, event_type: str, payload: dict[str, Any]) -> None:
        """Append one ``workspace.parked`` event to the queue service event log.

        Same durable stream and record shape the launcher uses for
        ``queue.launched``/``queue.skipped`` (``<runs_root>/queue/
        service_events.jsonl``), so the overseer and fleet see the park through
        the real queue event mechanism.
        """

        record = _masked_record(
            {
                "schema_version": 2,
                "event_id": f"queue-{time.time():.6f}",
                "type": event_type,
                "ts": time.time(),
                "payload": payload,
            }
        )
        try:
            queue_dir = self.runs_root / "queue"
            queue_dir.mkdir(parents=True, exist_ok=True)
            path = queue_dir / "service_events.jsonl"
            line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
        except OSError:
            logger.exception("park service-event recording failed for run event %s", event_type)

    def _park_workspace(self, run_id: str) -> dict[str, Any] | None:
        """Park once per run and resume epoch, across observer processes.

        The supervisor poller and a Web status request can observe the same
        terminal state concurrently.  ``ControlBus._locked`` is the run's own
        cross-process file lock beside owner.json: marker check, park and
        marker write are ONE transaction.  It is not a supervisor-wide lock,
        so unrelated runs still park in parallel.  Failures are recorded and
        logged, never raised into the poller.
        """

        try:
            bus = self._bus(run_id)
            with bus._locked():
                owner = bus.read_owner()
                status = bus.read_status()
                # The caller's snapshot may be stale: a resumed run is ACTIVE.
                # Terminal lifecycle and epoch are authoritative only HERE,
                # under the same per-run lock used by resume's epoch advance.
                if not owner or not is_terminal_status(status.get("status")):
                    return None
                # Idempotency: a previous epoch's park must not be reused after
                # a resume reopens the run.  Re-checked only after the lock.
                epoch = resume_epoch(status) or resume_epoch(owner)
                park_marker = str(owner.get("parked_epoch") or "")
                if park_marker and int(park_marker or 0) >= epoch:
                    return None
                workspace = str(owner.get("workspace") or "")
                if not workspace:
                    return None
                try:
                    result = park_workspace(
                        run_id,
                        workspace,
                        owner=owner,
                        epoch=epoch,
                        record_event=lambda event_type, payload: (
                            self._record_park_event(run_id, event_type, payload),
                            self._record_park_service_event(event_type, payload),
                        ),
                        record_report=lambda report_payload: self._record_park_report(run_id, report_payload),
                    )
                except Exception:
                    logger.exception("park failed unexpectedly for run %s", run_id)
                    return None
                # Write through the SAME control transaction.  Calling
                # update_owner here would try to flock the file a second time.
                try:
                    current = _read_json_file(bus.owner_path)
                    updated = {**current, "parked_epoch": str(epoch)}
                    bus._atomic_json_write(bus.owner_path, bus._mask_owner(updated))
                except Exception:
                    logger.exception("park marker write failed for run %s", run_id)
        except (ValueError, OSError, RuntimeError):
            logger.exception("park: cannot lock or read run state for %s", run_id)
            return None
        if result.get("parked"):
            logger.info(
                "workspace parked for run %s: from=%s to=origin/%s backup_ref=%s stash=%s",
                run_id,
                result.get("from_branch"),
                result.get("default_branch"),
                result.get("backup_ref") or "-",
                result.get("stash") or "-",
            )
        else:
            logger.warning(
                "workspace park incomplete for run %s: %s",
                run_id,
                result.get("error") or "unknown reason",
            )
        return result

    def _unpark_and_advance_resume(self, run_id: str) -> tuple[dict[str, Any], int]:
        """Atomically restore the terminal epoch and make the next epoch active.

        The caller reaches the ordinary launcher only AFTER this transition.
        A stale terminal observer therefore takes this same lock and sees
        ``creating``; it cannot park the newly restored active workspace.
        Inner writes use the held transaction directly: ``update_owner``,
        ``write_status`` and ``append`` would try to flock a second time.
        """
        bus = self._bus(run_id)
        with bus._locked():
            owner = bus.read_owner()
            status = bus.read_status()
            if bool(status.get("alive")) or not is_terminal_status(status.get("status")):
                raise ValueError("cannot resume an active or non-terminal run")
            old_epoch = resume_epoch(owner) or resume_epoch(status)
            if old_epoch >= MAX_RESUME_EPOCH:
                raise ValueError("run has been resumed too many times")
            epoch = old_epoch + 1
            self._unpark_before_continue(run_id, owner)
            prepared = {**owner, "state": "creating", RESUME_EPOCH_KEY: epoch}
            creating = {
                **status, "run_id": run_id, "status": "creating",
                "alive": False, RESUME_EPOCH_KEY: epoch,
            }
            creating.pop("finished_at", None)
            bus._atomic_json_write(bus.owner_path, bus._mask_owner(prepared))
            bus._atomic_json_write(bus.status_path, creating)
            return prepared, epoch

    def _unpark_before_continue(self, run_id: str, owner: dict[str, Any]) -> None:
        """Put back the parked workspace of ``run_id`` before an in-place continue.

        The park record lives in the run's role events (``workspace.parked``);
        no park -> nothing to do.  A park with no backup ref (clean, pushed
        tree) has nothing to restore either: the resume goes on exactly as
        before easybutt0n-140.  A failed restore raises ValueError so the
        resume is refused with the reason and the run stays terminal; the
        library has put the tree back to its entry state by then.
        """
        workspace = str(owner.get("workspace") or "")
        if not workspace:
            return
        current_epoch = resume_epoch(owner)
        try:
            evidence = park_epoch_evidence(run_id, workspace, current_epoch)
        except WorkspaceUnparkError as exc:
            raise ValueError(f"resume refused: {exc}") from exc
        if evidence.get("read_error"):
            # Only a SUCCESSFUL empty read may go on.  A failed ref or stash
            # list read proves nothing about parked work: refuse with the
            # reason, before the record is consulted or anything is changed.
            raise ValueError(f"resume refused: {evidence['read_error']}")
        # Real ref/stash evidence comes FIRST; the record is only a later hint.
        record = self._last_park_record(run_id)
        if evidence["exists"]:
            # Evidence is authoritative for the ids; the matching record is a
            # hint for from_branch and (when necessary) a stash id to verify.
            hint = record if record and record.get("epoch") == current_epoch else {}
            record = {
                **hint,
                "parked": True,
                "epoch": current_epoch,
                "backup_ref": evidence["backup_ref"],
                "stash": evidence["stash"] or hint.get("stash"),
                "stash_commit": evidence["stash_commit"] or hint.get("stash_commit"),
            }
        elif record is not None and record.get("epoch") is not None:
            # No REF/STASH of this epoch = no current park, regardless of the
            # event being absent, false, an error, or a timeout fragment.
            return
        if record is None or not record.get("parked"):
            return
        record_epoch = record.get("epoch")
        if record_epoch is not None and int(record_epoch) != current_epoch:
            return
        try:
            # The library distinguishes a genuinely clean park from an empty
            # newest record while this run's ref or stash still exists.
            unpark_workspace(
                run_id,
                workspace,
                backup_ref=record.get("backup_ref"),
                stash_commit=record.get("stash_commit"),
                stash_message=record.get("stash"),
                from_branch=record.get("from_branch"),
                epoch=record.get("epoch"),
                record_event=(
                    lambda event_type, payload: self._record_park_event(run_id, event_type, payload)
                ) if record.get("backup_ref") else None,
            )
        except WorkspaceUnparkError as exc:
            ids = f"backup ref {record.get('backup_ref')}"
            if record.get("stash"):
                ids += f", stash {record.get('stash')}"
            raise ValueError(f"resume refused ({ids}): {exc}") from exc

    def _last_park_record(self, run_id: str) -> dict[str, Any] | None:
        """The newest ``workspace.parked`` payload of the run's role events."""
        logs = self._run_logs_dir(run_id)
        events = logs / "role_orchestration" / "events.jsonl"
        latest: dict[str, Any] | None = None
        try:
            with events.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if record.get("type") == "workspace.parked":
                        latest = record.get("payload") or None
        except OSError:
            return None
        return latest

    def _maybe_park_terminal_workspace(self, run_id: str, status: dict[str, Any]) -> None:
        """Park the workspace when ``status`` names a terminal lifecycle.

        The four endings named by TASK 260 — end_of_round stop, cancelled,
        done (``completed``), failed — all canonicalize into
        :data:`TERMINAL_STATUSES`, which this single gate observes.  The
        durable ``parked_epoch`` owner marker inside :meth:`_park_workspace`
        makes a repeated terminal observation of the same run generation a
        no-op, so park fires exactly once per terminal transition.
        """

        if not is_terminal_status(status.get("status")):
            return
        # easybutt0n-515 slice B: first the left-over processes, then the
        # workspace and the scratch they may still be writing to.
        self._end_terminal_run_group(run_id, status)
        try:
            self._park_workspace(run_id)
        except Exception:  # pragma: no cover - defensive
            logger.exception("park gate failed unexpectedly for run %s", run_id)
        # easybutt0n-17 (CT110 part B): the same terminal observation that
        # parks the workspace also releases the run's own /tmp scratch.
        self._cleanup_terminal_run_scratch(run_id, status)
        # easybutt0n-17 PoC: the same terminal observation is also the run's
        # workspace close-out cue.  Called once here, strictly AFTER the
        # terminal status and the final report are written
        # (``_persist_terminal_result`` writes both before reaching this
        # tail), and it must never raise into the run lifecycle.
        self._closeout_terminal_workspace(run_id, status)

    def _closeout_terminal_workspace(self, run_id: str, status: dict[str, Any]) -> None:
        """Run the workspace close-out for a terminal run (easybutt0n-17 PoC).

        A no-op unless ``LH_WORKSPACE_CLOSEOUT`` is set to ``dry-run`` or
        ``on``; the default ``off`` returns before touching anything.  The
        decision is recorded into the run's own owner record as a small
        ``closeout`` object (``action`` / ``reason`` / ``bytes``), so it
        shows in the run snapshot.  Fail-open like the park gate above: the
        close-out must never raise into the poller.
        """

        try:
            from ..disk_retention import closeout_config_from_runtime, closeout_workspace
            from ..settings_store import active_runtime

            cfg = closeout_config_from_runtime(active_runtime())
            if not cfg.enabled:
                return
            owner = self._bus(run_id).read_owner()
            workspace = str(owner.get("workspace") or "") if owner else ""
            # The supervisor does not reach into the queue store; the shared
            # guard here refuses only a workspace another *run* still names as
            # live, and the launcher-side sweep's queue check refuses any
            # retained workspace a pending/launched queue entry names.
            entries = self._closeout_shared_workspace_entries(workspace)
            result = closeout_workspace(
                run_id,
                workspace or None,
                run_status=status,
                work_root=self.workspace_root,
                queue_entries=entries,
                config=cfg,
            )
            logger.info(
                "workspace closeout: run %s action=%s reason=%s bytes=%s workspace=%s",
                run_id,
                result.action,
                result.reason or "-",
                result.bytes,
                result.workspace or "-",
            )
            self._bus(run_id).update_owner(
                lambda value: {**value, "closeout": result.to_dict()}
            )
        except Exception:  # noqa: BLE001 - the close-out must never break the poller
            logger.exception("workspace closeout failed unexpectedly for run %s", run_id)

    def _closeout_shared_workspace_entries(self, workspace: str) -> list[Mapping[str, Any]]:
        """Pseudo queue entries for the close-out's shared-workspace guard.

        Shaped like the mappings ``collect_workspace_refs`` accepts
        (``workspace`` / ``status``).  The supervisor does not read the queue
        store, so this list holds one entry per *other* run that names the
        same workspace with a non-terminal status: the guard treats any
        non-terminal status as "another entry still names it" and keeps.  The
        launcher-side sweep's own queue check (queue_store.list) is the
        backstop for actual pending/launched queue entries.
        """

        if not workspace:
            return []
        import os as _os

        key = _os.path.normpath(workspace)
        out: list[Mapping[str, Any]] = []
        try:
            items = self.list_run_items()
        except Exception:  # noqa: BLE001 - the close-out still works without the run list
            return out
        for item in items:
            item_workspace = str(item.get("workspace") or "")
            if not item_workspace:
                continue
            if _os.path.normpath(item_workspace) != key:
                continue
            item_status = str(item.get("status") or "")
            if item_status and item_status not in TERMINAL_STATUSES:
                out.append({"workspace": item_workspace, "status": item_status})
        return out

    def _end_terminal_run_group(self, run_id: str, status: dict[str, Any]) -> None:
        """QUEUE the end of a terminal run's own group; the worker does the end.

        easybutt0n-515 slice B, correction 1.  This is reached for EVERY old
        run at EVERY listing, so it reads the switch, reads NO file and waits
        for NOTHING: it hands one key -- the run id and the resume epoch the
        caller already holds -- to the group worker, which ends the group
        under the run's OWN lock.  ``LH_HARNESS_END_GROUP_AFTER_RUN``:
        ``off`` (default, and any unknown value) does nothing, ``report``
        counts and logs, ``on`` ends the group.  The key is ``(run id,
        resume epoch)``: a resumed run that ends a second time has another
        group, ended too.
        """

        mode = (os.environ.get("LH_HARNESS_END_GROUP_AFTER_RUN") or "").strip().lower()
        if mode not in {"report", "on"} or status.get("alive") is not False:
            return
        try:
            key = (run_id, resume_epoch(status))
            if self._group_worker_stopped or key in self._group_queued:
                return  # shutting down, or already handed over
            self._group_queued.add(key)
            try:
                self._group_work_queue.put_nowait(key)
            except _queue_module.Full:
                # The run keeps its group; the next listing tries again.
                self._group_queued.discard(key)
                logger.warning(
                    "easybutt0n-515: the terminal-group queue is full; run %s keeps its group",
                    run_id)
                return
            self._ensure_group_worker()
        except Exception:  # noqa: BLE001 - the poller must never break
            logger.exception("ending the group failed unexpectedly for run %s", run_id)

    def _ensure_group_worker(self) -> None:
        """Start the supervisor's ONE terminal-group worker; lazily, like the mirror."""

        with self._group_worker_lock:
            thread = self._group_worker_thread
            if thread is not None and thread.is_alive():
                return
            worker = threading.Thread(
                target=self._group_worker_loop,
                name="lh-harness-end-run-group",
                daemon=True,
            )
            try:
                worker.start()
            except (RuntimeError, OSError) as exc:
                logger.warning(
                    "easybutt0n-515: could not start the terminal-group worker (%s)",
                    type(exc).__name__,
                )
                return
            self._group_worker_thread = worker

    def _stop_group_worker(self) -> None:
        """Stop the terminal-group worker; it must not outlive the supervisor.

        The queue is DROPPED, not drained: a shutdown must be prompt, and a
        queued run keeps its group -- the NEXT supervisor's listing picks it
        up again.
        """

        with self._group_worker_lock:
            self._group_worker_stopped = True
            thread = self._group_worker_thread
            if thread is None:
                return
            while True:
                try:
                    self._group_work_queue.get_nowait()
                except _queue_module.Empty:
                    break
                else:
                    self._group_work_queue.task_done()
            try:
                self._group_work_queue.put_nowait(_group_worker_stop)
            except _queue_module.Full:
                pass
        thread.join(timeout=1.0)
        with self._group_worker_lock:
            if self._group_worker_thread is thread and not thread.is_alive():
                self._group_worker_thread = None

    def _group_worker_loop(self) -> None:
        """Drain the terminal-group queue: ONE run at a time.

        The worker never holds a run's own lock across the wait, so the
        listing is never held up by a hanging group.  Every failure is
        logged with the run id and the error CLASS only and swallowed.
        """

        work_queue = self._group_work_queue
        quiet = self._END_GROUP_QUIET_SECONDS
        waited = False
        while True:
            if not waited:
                # Wait for the queue to go quiet, so the ends happen after
                # the listing that queued the keys, not inside it.
                size = work_queue.qsize()
                while size:
                    time.sleep(quiet)
                    if work_queue.qsize() == size:
                        break
                    size = work_queue.qsize()
                waited = True
            try:
                item = work_queue.get(timeout=self._MIRROR_IDLE_EXIT_SECONDS)
            except _queue_module.Empty:
                with self._group_worker_lock:
                    if not work_queue.empty():
                        continue
                    if self._group_worker_thread is threading.current_thread():
                        self._group_worker_thread = None
                    return
            try:
                if item is _group_worker_stop:
                    return
                run_id, epoch = item
                try:
                    ok, reason = self._end_run_group_now(run_id, epoch)
                except BaseException as exc:  # noqa: BLE001 - the worker keeps draining
                    ok, reason = False, type(exc).__name__
                    logger.warning(
                        "easybutt0n-515: ending the group of run %s failed (%s)",
                        run_id, type(exc).__name__)
                self._group_failed(run_id, epoch, ok, reason)
            finally:
                work_queue.task_done()

    def _group_failed(self, run_id: str, epoch: int, ok: bool, reason: str) -> None:
        """Record ONE attempt of a group's end: three tries, then silence.

        A failed attempt is RETRIED by the NEXT listing (the key leaves the
        handed-over set), up to three tries.  The first two failures are
        logged at INFO; the third one is logged ONCE at WARNING, and after
        that the key is never queued again in this supervisor's life.
        """

        key = (run_id, epoch)
        if ok:
            self._group_tries[key] = max(self._group_tries.get(key, 0), 1)
            return
        tries = self._group_tries.get(key, 0) + 1
        self._group_tries[key] = tries
        if tries >= self._END_GROUP_TRIES:
            self._group_queued.add(key)
            logger.warning(
                "easybutt0n-515: run %s: the group was not ended after %d tries "
                "(%s); it is not tried again",
                run_id, tries, reason,
            )
            return
        self._group_queued.discard(key)
        logger.info(
            "easybutt0n-515: run %s: the group was not ended (try %d of %d, %s)",
            run_id, tries, self._END_GROUP_TRIES, reason,
        )

    def _end_run_group_now(self, run_id: str, epoch: int) -> tuple[bool, str]:
        """End ONE terminal run's own group, under that run's OWN lock.

        The lock is the RUN's own (``ControlBus._locked()``): EVERY write of
        ``owner.json`` and ``status.json`` takes it -- on every path, in
        every process -- so while it is held no launch or resume of THIS run
        can change the record the end is based on.  (``_supervisor_locked`` is
        NOT that lock: the plain resume never takes it.)  The ONE write of
        ``cgroup.kill`` happens under it; the wait happens AFTER it.
        """

        mode = (os.environ.get("LH_HARNESS_END_GROUP_AFTER_RUN") or "").strip().lower()
        if mode not in {"report", "on"}:
            return (True, "off")
        bus = self._bus(run_id)
        group: Path | None = None
        reason = "refused"
        with bus._locked():
            owner = bus.read_owner() or {}
            status = bus.read_status() or {}
            record = owner.get("memory_isolation")
            cgroup = ""
            if isinstance(record, dict) and (
                record.get("mechanism") == worker_isolation.MECHANISM_CGROUP
            ):
                cgroup = str(record.get("cgroup") or "")
            # The refusals, in one place: not this run's own group (the NAME
            # PROOF), a status that is not terminal, a run that is not dead,
            # an owner naming another run, or a newer owner than the status.
            if (
                not cgroup
                or not _is_this_run_group(cgroup, run_id)
                or not is_terminal_status(status.get("status"))
                or status.get("alive") is not False
                or str(owner.get("run_id") or "") != run_id
                or resume_epoch(owner) > resume_epoch(status)
            ):
                return (True, "refused")
            if mode == "report":
                # The count is READ, never written; the kill is not called.
                base = Path(worker_isolation.CGROUP_ROOT) / cgroup.strip("/")
                left = worker_isolation.wait_worker_group_empty(base, timeout=0.0)
                logger.info(
                    "run %s: %d left-over process(es) in its group, report only",
                    run_id, left,
                )
                return (True, "report")
            wrote, reason, group = worker_isolation.end_worker_group_kill(
                cgroup, root=worker_isolation.CGROUP_ROOT)
            if not wrote:
                return (False, reason)
        # The lock is released HERE: the wait must never be held under one.
        if group is None:
            return (True, reason)  # gone or empty
        left = worker_isolation.wait_worker_group_empty(group, timeout=self._END_GROUP_WAIT_SECONDS)
        # The record is read once more, NOT under the lock: a resume that
        # landed meanwhile moved the epoch or the group.
        owner2 = bus.read_owner() or {}
        status2 = bus.read_status() or {}
        if (
            resume_epoch(owner2) != resume_epoch(status2)
            or resume_epoch(owner2) > epoch
            or not is_terminal_status(status2.get("status"))
        ):
            logger.info(
                "run %s: the group was ended but the run moved on (epoch %d -> %d)",
                run_id, epoch, resume_epoch(owner2))
        if left:
            # The group is still there: the try did not succeed, and the
            # worker decides whether to try again (and how loudly).
            return (False, f"{reason} ({left} left)")
        logger.info("run %s: group ended: left=0 reason=%s", run_id, reason)
        return (True, reason)

    def _default_scratch_root(self) -> Path:
        """The fallback root: ``<harness work root>/scratch``.

        The harness work root is the directory holding ``runs`` (the CLI's
        default layout is ``./.lh-harness/runs``), i.e. ``runs_root.parent``.
        Deliberately NOT the system temp directory: the run-scoped
        ``<scratch_root>/<run_id>`` tree is what LHH#228 reclaims, and
        pointing it at ``/tmp`` is how CT110 filled it.
        """

        return Path(os.path.normpath(str(self.runs_root.parent / "scratch")))

    def _resolve_scratch_root(self) -> Path:
        """The root every run's scratch dir is created under (easybutt0n-17).

        Precedence: an explicit ``self.scratch_root`` (constructor / embedder
        / tests), then ``LH_HARNESS_SCRATCH_ROOT``, then the default under the
        harness work root (``_default_scratch_root``).  A root configured as
        exactly ``/tmp`` is NEVER used as-is: the launcher falls back to the
        work-root default and logs an explicit warning naming the fallback and
        how to choose another root.  Nothing is ever created directly under
        ``/tmp`` by the launcher.

        The returned path is normalised (``~`` expanded, made absolute) but
        NOT symlink-resolved: the recorded ``scratch_dir`` must read back
        lexically equal to ``<configured root>/<run_id>`` so #228's
        lexical-root gate accepts it under either spelling of the root.
        """

        raw = getattr(self, "scratch_root", None) or os.environ.get("LH_HARNESS_SCRATCH_ROOT")
        if not raw:
            return self._default_scratch_root()
        root = Path(str(raw)).expanduser()
        if not root.is_absolute():
            root = Path.cwd() / root
        root = Path(os.path.normpath(str(root)))
        if root == Path("/tmp"):
            fallback = self._default_scratch_root()
            logger.warning(
                "scratch_root is /tmp itself; refusing to create run scratch dirs there "
                "(the run-scoped tree is reclaimed per run, LHH#228). Falling back to %s. "
                "Set LH_HARNESS_SCRATCH_ROOT to a dedicated directory to choose another root.",
                fallback,
            )
            return fallback
        return root

    def _create_run_scratch_dir(self, run_id: str) -> Path:
        """Create this run's ``<scratch_root>/<run_id>`` with mode ``0700``.

        Owned by the launching user only: the executor/children put their
        temp files here, and a world- or group-writable scratch dir would let
        another local user read or plant them.  ``mkdir(mode=...)`` is filtered
        by the umask, so the mode is set explicitly afterwards.  ``run_id``
        is already validated (``_run_dir`` rejected separators, ``.``/``..``
        and control characters) before the launch transaction starts.
        Re-created if a previous epoch of the same run was reclaimed by #228.
        """

        self._validate_run_id(run_id)
        scratch_dir = self._resolve_scratch_root() / run_id
        scratch_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(scratch_dir, 0o700)
        return scratch_dir

    def _scratch_cleanup_inputs(self) -> tuple[str | Path | None, Any]:
        """Resolve the scratch root and retention config for scratch cleanup.

        The config comes from the live settings runtime, read fresh on every
        call (no restart to enable or disable), exactly like the launcher's
        terminal-workspace sweep.  ``scratch_root`` is whatever
        ``_resolve_scratch_root`` yields — the same root the launcher creates
        run dirs under (``self.scratch_root``, e.g. ``LH_HARNESS_SCRATCH_ROOT``
        at construction, else the default under the harness work root), so the
        cleanup looks where the launcher actually put the dirs.  A settings
        store that cannot be read yields the default config, whose flag is OFF.
        """

        from ..disk_retention import config_from_runtime

        scratch_root: str | Path | None = self._resolve_scratch_root()
        cfg = getattr(self, "scratch_config", None)
        if cfg is None:
            try:
                from ..settings_store import active_runtime

                cfg = config_from_runtime(active_runtime())
            except Exception:  # noqa: BLE001 - a broken store must yield the OFF default
                cfg = config_from_runtime(None)
        return scratch_root, cfg

    def _cleanup_terminal_run_scratch(self, run_id: str, status: dict[str, Any]) -> None:
        """Remove the run's recorded scratch dir once it is terminal (part B).

        Scoped to the run that just terminated: only the ``scratch_dir`` in
        its own owner record is a candidate, and only after the grace
        window.  Fail-open like the park gate: cleanup must never raise into
        the poller.  A no-op unless ``LH_HARNESS_DISK_SCRATCH_CLEANUP_ENABLED``
        is set; dry-run (the default) only logs.
        """

        try:
            from ..disk_retention import cleanup_run_scratch

            scratch_root, cfg = self._scratch_cleanup_inputs()
            if not getattr(self, "_scratch_orphans_swept", False):
                # "sweeps orphans on start": once per supervisor lifetime,
                # on the first terminal observation (the harness's own start
                # may precede any launch), walk the run records for terminal
                # runs whose scratch outlived the grace.
                self._scratch_orphans_swept = True
                if cfg.scratch_cleanup_enabled:
                    from ..disk_retention import sweep_orphan_scratch

                    sweep_orphan_scratch(runs_root=self.runs_root, scratch_root=scratch_root, config=cfg)
            if not cfg.scratch_cleanup_enabled:
                return
            report = cleanup_run_scratch(
                run_id, runs_root=self.runs_root, scratch_root=scratch_root, config=cfg
            )
            if report.state == "removed":
                logger.info("run-scratch cleanup: %s removed for run %s", report.scratch_dir, run_id)
        except Exception:  # noqa: BLE001 - cleanup must never break the poller
            logger.exception("run-scratch cleanup failed unexpectedly for run %s", run_id)

    def _replay_pending_lifecycle(
        self,
        run_id: str,
        bus: ControlBus,
        status: dict[str, Any],
    ) -> dict[str, Any]:
        """Recover a stop/abort whose sender crashed after appending it.

        A lifecycle command is durable before the signal is sent. If the API
        process dies in that tiny interval, a later status poll must deliver
        the command instead of leaving a worker in ``stopping`` forever. A
        repeated SIGTERM/SIGKILL is harmless, so replay after an uncertain
        crash is safer than treating the command as already delivered.
        """

        action = str(status.get("requested_action") or "").strip().lower()
        if action not in {"stop", "abort"} or canonical_lifecycle_status(status.get("status")) != "stopping":
            return status
        command_id = _lifecycle_command_id(action, resume_epoch(status))
        command = next((item for item in reversed(bus.commands()) if item.get("command_id") == command_id), None)
        if command is None or bus.receipt_for(command_id) is not None:
            return status
        owner = bus.read_owner()
        try:
            pid = int(owner.get("pid") or 0)
            pgid = int(owner.get("pgid") or pid)
        except (TypeError, ValueError):
            return status

        def reconcile_unavailable(reason: str) -> dict[str, Any]:
            """Close a durable stopping intent when its target is gone.

            The command is written before signalling, so a supervisor restart
            can discover an intent after the worker has already exited.  Do
            not leave that run in ``stopping`` with an unreceipted command: a
            later poll would have no safe side effect left to perform and the
            UI would show an indefinite spinner.  A valid report remains the
            authority; without one this is a failed/crashed worker.
            """

            report = _read_json(self._run_logs_dir(run_id) / "report.json")
            lifecycle, report_status = _terminal_status_for_exit(
                report=report,
                returncode=0 if report else 1,
            )
            if lifecycle == "failed" and not report:
                failure_reason = reason
            else:
                failure_reason = ""
            bus.receipt(command, "rejected", message=reason, result={"status": lifecycle})

            def close(value: dict[str, Any]) -> dict[str, Any]:
                updated = {
                    **value,
                    "status": lifecycle,
                    "alive": False,
                    "finished_at": value.get("finished_at") or time.time(),
                    "report_status": report_status or None,
                }
                if failure_reason:
                    updated["failure_reason"] = value.get("failure_reason") or failure_reason
                return updated

            result = bus.update_status(close)
            if lifecycle == "failed" and not report:
                self._persist_failure_report(
                    run_id,
                    status=result,
                    returncode=None,
                    reason=failure_reason or reason,
                    report=report,
                )
            return result

        if pid <= 0 or pgid <= 0:
            return reconcile_unavailable("worker owner has no live process identity")
        if not self._is_alive(run_id):
            # Identity mismatch is intentionally fail-closed: never signal a
            # reused PID merely because the old owner record said it was alive.
            return reconcile_unavailable("worker is no longer running or its identity changed")
        sig = signal.SIGKILL if action == "abort" else signal.SIGTERM
        # Record an attempt for diagnostics under the same lock used by status
        # merges. Do not use it as a once-only gate: a crash after the signal
        # and before the receipt needs one safe retry.
        try:
            bus.update_status(
                lambda value: {
                    **value,
                    "signal_replay_attempted_at": time.time(),
                }
            )
            if str(owner.get("signal_mode") or "pgid") == "pid":
                os.kill(pid, sig)
            else:
                os.killpg(pgid, sig)
            _sweep_executor_user_after_exit(run_id, bus)
        except ProcessLookupError:
            # The worker vanished before the signal landed.  It never ran its
            # own cleanup, so its executor user is swept here, not skipped.
            # ``reconcile_unavailable`` merges into the status, so the sweep
            # record it carries survives the terminal write.
            _sweep_executor_user_after_exit(run_id, bus)
            return reconcile_unavailable("worker is no longer running")
        except PermissionError:
            bus.receipt(command, "failed", message="permission denied")
            return bus.update_status(
                lambda value: {
                    **value,
                    "status": "running",
                    "alive": True,
                    "requested_action": None,
                    "signal_error": "permission denied",
                }
            )
        except OSError as exc:
            # Other signal errors (for example an invalid process-group
            # boundary) are also terminal for this delivery attempt.  Keep the
            # command receipt explicit instead of allowing a durable
            # ``stopping`` spinner with no explanation.
            return reconcile_unavailable(f"could not signal worker: {exc}")
        else:
            bus.receipt(command, "accepted", message=f"replayed {sig.name}")
            return bus.update_status(
                lambda value: {**value, "signal_replayed_at": time.time()}
            )

    def _refresh(self, run_id: str) -> dict[str, Any]:
        bus = self._bus(run_id)
        # easybutt0n-17: probe liveness BEFORE taking the supervisor-wide
        # lifecycle lock.  The probe only reads (/proc stat, owner record,
        # an optional ``ps`` fork for PID-reuse checks); it serializes
        # nothing.  Holding the lock across it made every cold dead-pid
        # reconcile queue every other supervisor request behind a read.
        # Correctness is unchanged: the branches below that need both the
        # probe result and a consistent status re-check under the lock.
        alive = self._is_alive(run_id)
        with self._lifecycle_lock:
            status = bus.read_status()
            status = self._replay_pending_lifecycle(run_id, bus, status)
            # Historical or imported runs can be explicitly unmanaged. Their
            # log/report projection remains readable, but this supervisor must
            # not infer liveness or re-enable process control.
            if status.get("managed") is False:
                report = _read_json(self._run_logs_dir(run_id) / "report.json")
                report_status = _report_status(report)
                lifecycle = canonical_lifecycle_status(status.get("status"), default="idle")
                if lifecycle not in TERMINAL_STATUSES and report_status in TERMINAL_STATUSES:
                    projected, _ = _terminal_status_for_exit(report=report, returncode=0)
                    status = bus.update_status(
                        lambda value: {
                            **value,
                            "status": projected,
                            "report_status": report_status,
                            "alive": False,
                            "managed": False,
                            "finished_at": value.get("finished_at") or time.time(),
                            **(
                                {"failure_reason": _MISSING_COMPLETION_EVIDENCE}
                                if _missing_completion_evidence(report, report_status)
                                else {}
                            ),
                        }
                    )
                else:
                    status = {**status, "alive": False, "managed": False}
                return status
            process = self._processes.get(run_id)
            returncode = process.poll() if process is not None else None
            if process is not None and returncode is not None:
                # The worker is gone.  A worker that died abruptly never swept
                # its executor user, so the sweep is started here and its
                # record folded into the terminal transition below (one write).
                sweep_record = _sweep_executor_user_after_exit(run_id, bus, defer_record=True)
                reported = bus.read_status().get("executor_sweep")
                if reported is not None:
                    # The sweep thread already reported; keep its outcome.
                    sweep_record = reported
                report = _read_json(self._run_logs_dir(run_id) / "report.json")
                requested_action = str(status.get("requested_action") or "")
                lifecycle, report_status = _terminal_status_for_exit(
                    report=report,
                    returncode=returncode,
                    requested_action=requested_action,
                )
                existing_lifecycle = canonical_lifecycle_status(status.get("status"), default="")
                if existing_lifecycle in TERMINAL_STATUSES:
                    # Durable terminal decisions are monotonic.  A late/stale
                    # process poll must not reopen a completed/cancelled run.
                    lifecycle = existing_lifecycle
                next_status = {
                    **status,
                    **({"executor_sweep": sweep_record} if sweep_record is not None else {}),
                    "status": lifecycle,
                    "report_status": report_status or None,
                    "exit_code": returncode,
                    "finished_at": status.get("finished_at") or time.time(),
                    "alive": False,
                }
                protocol_failure = _missing_completion_evidence(report, report_status)
                if lifecycle == "failed" and (returncode != 0 or not report or protocol_failure):
                    report_reason = str(report.get("failure_reason") or report.get("error") or "").strip()
                    reason = (
                        report_reason
                        if report_reason
                        else f"worker exited with status {returncode}"
                        if returncode != 0
                        else _MISSING_COMPLETION_EVIDENCE
                        if protocol_failure
                        else "worker exited without a valid final report"
                    )
                    next_status["failure_reason"] = reason
                next_status = bus.update_status(
                    lambda current: _merge_lifecycle_status(current, next_status)
                )
                if next_status.get("status") == "failed" and (returncode != 0 or not report or protocol_failure):
                    self._persist_failure_report(
                        run_id,
                        status=next_status,
                        returncode=returncode,
                        reason=reason,
                        report=report,
                    )
                return next_status

            old_status = canonical_lifecycle_status(status.get("status"), default="idle")
            next_status = old_status
            if alive:
                role_dir = safe_run_role(self.runs_root, self._run_dir(run_id), allow_missing=True)
                if role_dir is None:
                    raise ValueError("run role path is outside its run boundary")
                if old_status == "stopping" or old_status in TERMINAL_STATUSES:
                    next_status = old_status
                elif _pending_approval(role_dir / "approvals.jsonl"):
                    next_status = "waiting_approval"
                elif (role_dir / "events.jsonl").is_file():
                    # ``starting`` is only the pre-worker state.  The first
                    # durable role event proves that the harness is doing real
                    # work, so promote it instead of leaving the UI stuck on
                    # "starting" until an approval or terminal report appears.
                    next_status = "running"
                elif old_status in {"running", "waiting_approval"}:
                    next_status = "running"
            elif old_status in ACTIVE_STATUSES:
                # easybutt0n-176 (decision C11 b): a run that is active but
                # has NO durable worker pid is the ambiguous launch window.
                # The SAME helper the retry checks use decides, from the
                # files alone, whether the launcher is still in flight
                # (BUSY), died before the spawn (NOTHING_SPAWNED) or died
                # inside the spawn window (UNKNOWN).
                #
                # UNKNOWN: the status is left EXACTLY as it is and "failed"
                # is NOT written -- a worker may still be alive, so failing
                # the run would be a guess.  The run is marked
                # ``launch_unknown`` so an operator can see it, and the log
                # carries ONE warning (not one per refresh).
                #
                # NOTHING_SPAWNED: the launcher died before it spawned, so no
                # worker exists.  The run may be written failed, with a
                # reason of its own.
                owner = bus.read_owner()
                if int(owner.get("pid", 0) or 0) <= 0:
                    decision, reason = decide_launch_state(
                        owner,
                        status,
                        run_id=run_id,
                    )
                    if decision == LAUNCH_UNKNOWN:
                        # ONE warning, not one per refresh: the durable
                        # status carries the marker, so only the first
                        # refresh of an unknown launch warns.
                        if not status.get("launch_unknown"):
                            logger.warning(
                                "easybutt0n-176: run %s has an unknown launch outcome "
                                "(state 'spawning', the launcher is gone); an operator must "
                                "decide whether a worker is running -- the harness will not "
                                "relaunch it",
                                run_id,
                            )
                        unknown_status = {
                            **status,
                            "status": old_status,
                            "alive": False,
                            "launch_unknown": True,
                            "launch_unknown_reason": reason,
                        }
                        return bus.update_status(
                            lambda current: _merge_lifecycle_status(current, unknown_status)
                        )
                    if decision == LAUNCH_NOTHING_SPAWNED:
                        status = {
                            **status,
                            "alive": False,
                            # The ONE wording of the launcher-died failure.
                            # ``decide_launch_state_for_terminal_run`` reads
                            # it back to recognise that this failure means
                            # "nothing was started".
                            "failure_reason": LAUNCHER_DIED_FAILURE_REASON,
                        }
                        next_status = "failed"
                        bus.write_status({
                            **status,
                            "status": "failed",
                            "finished_at": time.time(),
                        })
                        return bus.update_status(
                            lambda current: _merge_lifecycle_status(current, status)
                        )
                # The API may have restarted and therefore have no Popen handle.
                # Reconcile an exited worker from its durable report.  Without a
                # process handle we cannot obtain an exit code, so a missing
                # report is still a failure (never an implicit completion).
                # The worker is gone and never swept its executor user: start
                # the sweep here and fold its record into the reconciliation.
                sweep_record = _sweep_executor_user_after_exit(run_id, bus, defer_record=True)
                reported = bus.read_status().get("executor_sweep")
                if reported is not None:
                    sweep_record = reported
                report = _read_json(self._run_logs_dir(run_id) / "report.json")
                requested_action = str(status.get("requested_action") or "")
                lifecycle, report_status = _terminal_status_for_exit(
                    report=report,
                    returncode=0 if report else 1,
                    requested_action=requested_action,
                )
                next_status = lifecycle
                status = {
                    **status,
                    **({"executor_sweep": sweep_record} if sweep_record is not None else {}),
                    "report_status": report_status or None,
                    "exit_code": status.get("exit_code"),
                    "finished_at": status.get("finished_at") or time.time(),
                }
                report_reason = str(report.get("failure_reason") or report.get("error") or "").strip()
                if lifecycle == "failed" and (
                    report_reason or not report or _missing_completion_evidence(report, report_status)
                ):
                    if report_reason:
                        reason = report_reason
                    elif report and _missing_completion_evidence(report, report_status):
                        reason = _MISSING_COMPLETION_EVIDENCE
                    else:
                        # No report and no report_reason: try to attribute the
                        # death to the memory limit.  The worker log is the
                        # run-local stream the launch itself opened (see
                        # ``_launch_worker``), not a file under the result-log
                        # directory.
                        worker_log = self._run_dir(run_id) / "worker.log"
                        owner = bus.read_owner()
                        isolation_record = owner.get("memory_isolation") if owner else None
                        memory_reason = worker_isolation.classify_memory_death(
                            isolation_record,
                            worker_log=worker_log,
                            returncode=None
                        )
                        if memory_reason is not None:
                            reason = memory_reason
                        else:
                            reason = "worker disappeared without a final report"
                    status["failure_reason"] = reason
            elif old_status not in TERMINAL_STATUSES:
                # Historical/non-supervised runs have no owner status file.
                # Their final manager report is still authoritative for the
                # audit outcome, but a missing report remains ``idle`` rather
                # than being guessed as successful.
                report = _read_json(self._run_logs_dir(run_id) / "report.json")
                lifecycle, report_status = _terminal_status_for_exit(
                    report=report,
                    returncode=0 if report else 1,
                )
                if report_status in TERMINAL_STATUSES:
                    next_status = lifecycle
                    status = {**status, "report_status": report_status, "finished_at": status.get("finished_at") or time.time()}
                    if _missing_completion_evidence(report, report_status):
                        status["failure_reason"] = _MISSING_COMPLETION_EVIDENCE
            status = {**status, "status": next_status, "alive": alive}
            if (
                next_status == old_status
                and not status.get("failure_reason")
                and "exit_code" not in status
                and "finished_at" not in status
                and "report_status" not in status
            ):
                # easybutt0n-17: the candidate carries nothing the read did
                # not - same lifecycle status, no new failure reason, no
                # exit/finish/report fields - so the rewrite below would
                # re-serialize identical content and make a LIVE unchanged
                # row pay one fsync per poll (measured 14 ms/row).  Prove
                # the no-op instead of assuming it: re-read the durable
                # record under the lock and merge the candidate into it
                # exactly as the write path would.  Only a merge that
                # reproduces the record byte for byte (which is also when
                # ``update_status`` itself would perform no write) allows
                # the skip, and the record is then returned as the answer -
                # the same value the transaction would have returned.
                durable = bus.read_status()
                if _merge_lifecycle_status(durable, status) == durable:
                    return durable
            status = bus.update_status(
                lambda current: _merge_lifecycle_status(current, status)
            )
            # Persist the supervisor crash report for the two death kinds this
            # reconciliation attributes itself: a disappearance with no report
            # at all, and a memory kill (whose reason is produced by
            # ``worker_isolation.classify_memory_death`` — recognized here via
            # ``is_memory_kill_reason`` rather than a second literal compare).
            # Other failure reasons keep the main-only behavior: the durable
            # report.json, when one exists, is the artifact of record and must
            # not be overwritten by a synthesized one.
            if status.get("status") == "failed" and (
                status.get("failure_reason") == "worker disappeared without a final report"
                or worker_isolation.is_memory_kill_reason(status.get("failure_reason"))
            ):
                self._persist_failure_report(
                    run_id,
                    status=status,
                    returncode=None,
                    reason=str(status["failure_reason"]),
                    report={},
                )
            return status

    def _refresh_bounded(self, run_id: str) -> dict[str, Any]:
        """One `_refresh`, holding one of the bounded reconcile slots.

        The cap exists for the POST-RESTART WAVE, not for steady state:
        after a restart no Popen handles exist, so the first full listing
        reconciles every active run at once.  Without a cap, overlapping
        pollers multiply the wave (measured 3 pollers -> 96 refreshes,
        5.0 s wall on 24 rows); with it the excess pollers block on the
        semaphore and reuse each other's results instead of stacking.
        """
        with self._reconcile_slots:
            return self._refresh(run_id)

    def list_run_summaries(self, statuses: set[str] | None = None) -> list[dict[str, Any]]:
        """Enumerate runs cheaply, without per-run deep boundary validation.

        ``GET /api/runs?fields=summary`` answers gate detection (overseer
        sweeps poll ``waiting_approval``/``running``/``starting``) and must
        stay O(runs) with a couple of small bounded reads per run — never the
        full ``safe_run_*`` boundary walk that ``list_run_items`` performs for
        every run on every request.  Status is the durable ``status.json``
        projection; the lifecycle-reconciliation replay stays on the full
        path.  See the list-endpoint staleness note in ``webapi/server.py``.
        """

        items: list[dict[str, Any]] = []
        try:
            if not self.runs_root.is_dir():
                return items
        except OSError:
            return items
        try:
            entries = list(os.scandir(self.runs_root))
        except OSError:
            return items
        if self.attached_only:
            if not self.attached_run_id:
                return items
            entries = [entry for entry in entries if entry.name == self.attached_run_id]
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir():
                continue
            run_id = entry.name
            if _run_component_name(run_id) is None:
                continue
            try:
                mtime = float(entry.stat().st_mtime)
            except OSError:
                continue
            control_dir = Path(entry.path) / "control"
            status = _read_json_file(control_dir / "status.json")
            owner = _read_json_file(control_dir / "owner.json")
            if not status and not owner:
                # No durable control metadata at all: not a managed run this
                # API has ever seen.  Cheap enumeration is a supervisor
                # surface, so skip unmanaged/historical directories the same
                # way ``list_run_items`` skips boundary failures.
                continue
            status_name = str(status.get("status") or owner.get("status") or "idle")
            if statuses is not None and status_name not in statuses:
                continue
            logs_dir = _summary_logs_dir(Path(entry.path))
            # Terminal runs only: how the run ended (report.json abort_reason /
            # failure_reason, the supervisor's failure_reason, or the worker's
            # "Stopped:" line), memoized per report so a poll stays cheap.
            # Live rows keep their old shape.
            outcome: dict[str, Any] = {}
            if canonical_lifecycle_status(status_name) in TERMINAL_STATUSES:
                try:
                    outcome = _OUTCOME_CACHE.get(
                        Path(entry.path), logs_dir, status_name, status, _read_json,
                        include_report_fields=True,
                    )
                except Exception:  # never let a bad report break the list
                    outcome = {}
            items.append(
                {
                    **outcome,
                    "id": run_id,
                    "status": status_name,
                    "mtime": mtime,
                    "workspace": str(owner.get("workspace") or ""),
                    "max_rounds": owner.get("max_rounds"),
                    "agent": owner.get("agent"),
                    "model": owner.get("model"),
                    "log_dir": str(logs_dir),
                    # First non-empty task line (<=120 chars) so cheap callers
                    # (Hydra's fleet list, fields=summary) keep a run label
                    # without downloading the full task text.
                    "task_name": _task_name(owner.get("task")),
                }
            )
        items.sort(key=lambda item: item["mtime"], reverse=True)
        return items

    def list_run_items(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        try:
            if not self.runs_root.is_dir():
                return items
        except OSError:
            return items
        def _safe_entry(entry: Path) -> bool:
            try:
                resolved = safe_run_dir(self.runs_root, entry.name)
                return resolved is not None and resolved == entry and resolved.is_dir()
            except (OSError, RuntimeError, ValueError):
                return False

        try:
            entries = list(self.runs_root.iterdir())
        except OSError:
            return items
        run_dirs = [entry for entry in entries if _safe_entry(entry)]

        def _mtime(entry: Path) -> float:
            # Directory deletion/replacement is normal while a run is being
            # cleaned up.  Sorting must be best-effort and never turn one
            # disappearing entry into a 500 for the whole /api/runs request.
            if not _safe_entry(entry):
                return 0.0
            try:
                return float(entry.stat().st_mtime)
            except (OSError, RuntimeError):
                return 0.0

        run_dirs.sort(key=_mtime, reverse=True)
        if self.attached_only:
            if not self.attached_run_id:
                return items
            attached = self.runs_root / self.attached_run_id
            run_dirs = [attached] if _safe_entry(attached) else []
        for run_dir in run_dirs:
            if not _safe_entry(run_dir):
                continue
            logs = safe_run_logs(self.runs_root, run_dir, allow_missing=True)
            control = safe_run_control(self.runs_root, run_dir, allow_missing=True)
            role = safe_run_role(self.runs_root, run_dir, allow_missing=True)
            rounds = safe_run_rounds(self.runs_root, run_dir, allow_missing=True)
            if logs is None or control is None or role is None or rounds is None:
                continue
            if not (role.is_dir() or control.is_dir()):
                continue
            try:
                # LHH-FULL-RUNS-TERMINAL-FAST-PATH: a run whose durable status
                # is already terminal never needs the ``_refresh`` walk.  That
                # walk takes the supervisor-wide ``_lifecycle_lock`` and, for
                # every run it refreshes (terminal or not), re-reads the owner
                # record and may fork ``ps`` for PID-reuse checks.  On a node
                # with hundreds of finished runs (CT111: 372 of 374 terminal
                # on 2026-11-10) every full ``GET /api/runs`` held the lock
                # for minutes, wedging the whole web API (only the
                # ``fields=summary`` path, which never calls this method,
                # kept answering).  Terminal lifecycle statuses are monotonic
                # (``_refresh`` itself preserves an existing terminal status
                # over a newer observation), and ``build_run_summary`` only
                # needs the durable status text for a finished run, so the
                # bounded ``status.json`` read is both cheaper and
                # sufficient.  Live runs keep the full reconciliation.
                durable_status = _read_json(control / "status.json")
                status_name = canonical_lifecycle_status(
                    durable_status.get("status"), default=""
                )
                if status_name in TERMINAL_STATUSES:
                    status = {**durable_status, "status": status_name, "alive": False}
                else:
                    status = self._refresh_bounded(run_dir.name)
                report = _read_json(logs / "report.json")
                owner = _read_json(run_dir / "control" / "owner.json")
                mtime = run_dir.stat().st_mtime
            except (OSError, RuntimeError, ValueError):
                # A concurrently removed/replaced run is simply absent from
                # this poll; it must not turn the entire /api/runs response
                # into a 500.
                continue
            task = str(owner.get("task") or report.get("task") or "")
            if not task:
                task = _saved_task_from_rounds(self.runs_root, run_dir.name, first_line=True)
            item = {
                "id": run_dir.name,
                "task": task,
                "status": str(status.get("status") or report.get("status") or "unknown"),
                "mtime": mtime,
                "log_dir": str(logs),
            }
            # Keep the actual launch provenance beside the run summary source
            # so the Web API can expose it even if the corresponding dashboard
            # state is evicted/rejected during a concurrent filesystem change.
            for field in ("agent", "model", "role_configs", "workspace", "max_rounds", "prompt_language"):
                if field in owner:
                    item[field] = owner[field]
            # easybutt0n-17 (workspace retention): the run's own terminal
            # timestamp, carried so a reader can tell how long a workspace
            # has been idle without opening status.json again.  Nothing in
            # this method consults it.
            if status.get("finished_at") is not None:
                item["finished_at"] = status.get("finished_at")
            # easybutt0n-17: the record-only work-origin block travels with the
            # run row so the read-only duplicate-work view can group the live
            # runs that claim the same ticket (or branch).  RECORD-ONLY: it is
            # carried, never consulted to decide anything.
            if "work_origin" in owner:
                item["work_origin"] = owner["work_origin"]
            # easybutt0n-440: the finish policy travels with the run row, so
            # the run snapshot and the web run view can show WHY the run did
            # not ask when it finished.  The one short line is built by the
            # same helper the queue entry uses, so all three surfaces say
            # exactly the same thing.
            finish_line = _finish_policy_line(owner)
            if finish_line is not None:
                item["finish_policy"] = finish_line
            items.append(item)
            # TASK 260: parking is triggered by the same poll that observes
            # the terminal lifecycle, so a run whose workspace must be parked
            # does not wait for someone to request its status explicitly.
            self._maybe_park_terminal_workspace(run_dir.name, status)
        return items

    def status(self, run_id: str) -> dict[str, Any]:
        self._assert_run_scope(run_id)
        status = self._refresh(run_id)
        self._maybe_park_terminal_workspace(run_id, status)
        return status

    def owner(self, run_id: str) -> dict[str, Any]:
        self._assert_run_scope(run_id)
        return self._bus(run_id).read_owner()

    def _worker_command(
        self,
        *,
        run_id: str,
        task: str,
        agent: str,
        model: str | None,
        role_configs: dict[str, dict[str, str]] | None,
        workspace: str,
        max_rounds: int,
        prompt_language: str,
        reasoning_effort: str | None = None,
        mcp_profile: str | None = None,
        base_check: str | None = None,
        workspace_base_mode: str | None = None,
        resume: bool = False,
        queue_id: str | None = None,
        trio: str | None = None,
        attempt: int = 1,
        on_lost_executor: str | None = None,
    ) -> list[str]:
        # Always launch through the interpreter that owns this supervisor.
        # A PATH lookup can select an older globally installed console script
        # when the Web workbench is running from a source checkout; that old
        # process may not understand the private ``--supervised`` protocol.
        # The module form also keeps an installed wheel and its dependencies
        # in the same environment as the API process.
        command = [sys.executable, "-m", "lh_harness"]
        command.extend([
            "run",
            # Values originate at the HTTP boundary.  The equals spelling
            # keeps a value beginning with '-' attached to its option instead
            # of allowing argparse to reinterpret it as another flag.
            f"--task={task}",
            f"--agent={agent}",
            f"--runs-root={self.runs_root}",
            f"--run-id={run_id}",
            f"--workspace={workspace}",
            f"--max-rounds={max_rounds}",
            f"--prompt-language={prompt_language}",
            "--no-dashboard",
            "--supervised",
        ])
        if resume:
            command.append("--resume")
        if model:
            command.append(f"--model={model}")
        if reasoning_effort and not role_configs:
            command.append(f"--reasoning-effort={reasoning_effort}")
        if mcp_profile:
            command.append(f"--mcp-profile={mcp_profile}")
        if base_check:
            command.append(f"--base-check={base_check}")
        if workspace_base_mode:
            command.append(f"--workspace-base-mode={workspace_base_mode}")
        # Reporting slice B: queue provenance for the worker's LLM request
        # metadata. The equals spelling keeps values attached to their option,
        # matching the flags above.
        if queue_id:
            command.append(f"--queue-id={queue_id}")
        if trio:
            command.append(f"--trio={trio}")
        # easybutt0n-493: only "ask" is passed; "continue" keeps the command
        # line equal to one built before the option existed.
        if on_lost_executor == "ask":
            command.append("--on-lost-executor=ask")
        # easybutt0n-450: the queue entry's attempt, so the worker stamps it on
        # every check_result and verification event.  Only passed when the
        # launcher supplied a real counter; a direct launch keeps the default.
        if attempt and int(attempt) > 1:
            command.append(f"--attempt={int(attempt)}")
        for role in _ROLE_KEYS:
            spec = (role_configs or {}).get(role)
            if not spec:
                continue
            command.append(f"--{role}-agent={spec['agent']}")
            if spec.get("model"):
                command.append(f"--{role}-model={spec['model']}")
            if spec.get("reasoning_effort"):
                command.append(f"--{role}-reasoning-effort={spec['reasoning_effort']}")
            if spec.get("mcp_profile"):
                command.append(f"--{role}-mcp-profile={spec['mcp_profile']}")
        return command

    @staticmethod
    def _owner_attempt(owner: dict[str, Any]) -> int:
        # easybutt0n-450: the owner record's attempt counter, falling back to
        # 1 for records written before the field existed (or by a corrupt
        # value) so a resume never stamps a bogus attempt.
        try:
            value = int((owner or {}).get("attempt") or 1)
        except (TypeError, ValueError):
            return 1
        return value if value > 0 else 1

    def create_run(
        self,
        *,
        task: str,
        agent: str = "codex",
        model: str | None = None,
        role_configs: dict[str, dict[str, str | None]] | None = None,
        workspace: str | None = None,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        prompt_language: str = "en",
        run_id: str | None = None,
        reasoning_effort: str | None = None,
        mcp_profile: str | None = None,
        allow_auditor_write_mcp: bool = False,
        youtrack_issue_id: str | None = None,
        base_check: str | None = None,
        workspace_base_mode: str | None = None,
        workspace_base_summary: str | None = None,
        _recover_reservation: bool = False,
        idempotency_key: str | None = None,
        # Reporting slice B: queue provenance stamped onto every LLM request
        # the launched worker makes (LiteLLM metadata run_id/queue_id/trio/
        # role/round). Only queue-triggered launches supply these; other call
        # sites default to None.
        queue_id: str | None = None,
        trio: str | None = None,
        work_origin: dict[str, Any] | None = None,
        # easybutt0n-450: the queue entry's attempt, forwarded to the worker
        # as ``--attempt``.  Direct launches leave it at 1.
        attempt: int = 1,
        # easybutt0n-440: the queue entry's finish policy.  ``on_finish`` is
        # "ask" (today's behaviour) or "end"; ``result_files`` names the
        # artifacts the run must leave behind when it ends without asking.
        # Both are recorded in the durable owner record so a later launch,
        # retry or restart sees the same values.
        on_finish: str | None = None,
        # easybutt0n-493: what a resume does with a lost executor, "ask" or None.
        on_lost_executor: str | None = None,
        result_files: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create one worker, replaying a durable result for request retries."""

        key = self._idempotency_key(idempotency_key)
        if not key:
            if queue_id:
                # easybutt0n-176, C3b FIX 1: a REAL queue launch carries a
                # queue_id but NO idempotency key -- the only queue caller is
                # the launcher, which supplies ``queue_id`` without a key -- so
                # before this change the durable receipt path was bypassed for
                # every real queued creation (review finding 1).  The launch
                # therefore gets its own durable receipt, RECORD ONLY:
                #
                # * written "creating" BEFORE the launch and "completed" after
                #   it returned, through the same atomic, masking writer as
                #   the keyed path (``_write_idempotency``);
                # * the run id must be known before the FIRST write: use
                #   ``run_id`` when given, otherwise derive it EXACTLY the way
                #   ``_create_run_once`` would (``run_id or "<ts>_<uuid8>"``)
                #   and pass that value in -- the id's form is unchanged;
                # * the record carries no key, no result, no task; its
                #   fingerprint covers the SAME request fields as the keyed
                #   path, so both receipt kinds agree for equal requests;
                # * NOTHING ever reads this file to replay, refuse or block a
                #   launch -- it exists so the mirror (and its repair at the
                #   next start) can see what a queued creation did;
                # * a failed write of the receipt is logged with the run id
                #   and the error class and the launch goes on anyway;
                # * a launch that RAISES leaves the record at "creating".
                #   That is right, not a bug: the launch never completed, so
                #   no "completed" receipt exists, and the repair mirrors the
                #   "creating" row instead.  Nothing is cleaned up here.
                # The call shape below stays exactly what it was before:
                # same keyword arguments, same return value, same exceptions.
                queue_receipt_run_id = run_id or (
                    f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{uuid.uuid4().hex[:8]}"
                )
                queue_request = {
                    "task": task,
                    "agent": agent,
                    "model": model,
                    "role_configs": role_configs,
                    "workspace": workspace,
                    "max_rounds": max_rounds,
                    "prompt_language": prompt_language,
                    "run_id": run_id,
                    "reasoning_effort": reasoning_effort,
                    "mcp_profile": mcp_profile,
                    "allow_auditor_write_mcp": allow_auditor_write_mcp,
                    "youtrack_issue_id": youtrack_issue_id,
                    "base_check": base_check,
                    **_ask_only(on_lost_executor),
                }
                queue_fingerprint = hashlib.sha256(
                    json.dumps(queue_request, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest()
                receipt_path = self.runs_root / ".idempotency" / (
                    "queue-create-"
                    + hashlib.sha256(
                        f"{queue_id}\0{attempt}\0{queue_receipt_run_id}".encode("utf-8")
                    ).hexdigest()
                    + ".json"
                )
                created_at = time.time()

                def _write_queue_receipt(state: str, completed_at: float | None) -> None:
                    record = {
                        "schema_version": 1,
                        "operation": "queue-create",
                        "queue_id": queue_id,
                        "attempt": attempt,
                        "run_id": queue_receipt_run_id,
                        "state": state,
                        "created_at": created_at,
                        "fingerprint": queue_fingerprint,
                    }
                    if state == "completed":
                        record["completed_at"] = completed_at
                    try:
                        self._write_idempotency(receipt_path, record)
                        # Mirror the just-written receipt (rule 4), the same
                        # way the keyed path does after EACH of its writes:
                        # the "creating" write and the "completed" write each
                        # stand as a row, so the repair sees both states of
                        # one creation.
                        self._mirror_run_creation_receipt(record)
                    except Exception as exc:  # noqa: BLE001 - record-only: never fail the launch
                        logger.warning(
                            "easybutt0n-176: queue-create receipt for run %s could not be "
                            "written (%s); the launch is unaffected, the record is record-only",
                            queue_receipt_run_id,
                            type(exc).__name__,
                        )

                _write_queue_receipt("creating", None)
                created = self._create_run_once(
                    task=task,
                    agent=agent,
                    model=model,
                    role_configs=role_configs,
                    workspace=workspace,
                    max_rounds=max_rounds,
                    prompt_language=prompt_language,
                    run_id=queue_receipt_run_id,
                    reasoning_effort=reasoning_effort,
                    mcp_profile=mcp_profile,
                    allow_auditor_write_mcp=allow_auditor_write_mcp,
                    youtrack_issue_id=youtrack_issue_id,
                    base_check=base_check,
                    workspace_base_mode=workspace_base_mode,
                    workspace_base_summary=workspace_base_summary,
                    queue_id=queue_id,
                    trio=trio,
                    work_origin=work_origin,
                    attempt=attempt,
                    on_finish=on_finish,
                    on_lost_executor=on_lost_executor,
                    result_files=result_files,
                )
                _write_queue_receipt("completed", time.time())
                return created
            return self._create_run_once(
                task=task,
                agent=agent,
                model=model,
                role_configs=role_configs,
                workspace=workspace,
                max_rounds=max_rounds,
                prompt_language=prompt_language,
                run_id=run_id,
                reasoning_effort=reasoning_effort,
                mcp_profile=mcp_profile,
                allow_auditor_write_mcp=allow_auditor_write_mcp,
                youtrack_issue_id=youtrack_issue_id,
                base_check=base_check,
                workspace_base_mode=workspace_base_mode,
                workspace_base_summary=workspace_base_summary,
                queue_id=queue_id,
                trio=trio,
                work_origin=work_origin,
                attempt=attempt,
                on_finish=on_finish,
                on_lost_executor=on_lost_executor,
                result_files=result_files,
            )
        request = {
            "task": task,
            "agent": agent,
            "model": model,
            "role_configs": role_configs,
            "workspace": workspace,
            "max_rounds": max_rounds,
            "prompt_language": prompt_language,
            "run_id": run_id,
            "reasoning_effort": reasoning_effort,
            "mcp_profile": mcp_profile,
            "allow_auditor_write_mcp": allow_auditor_write_mcp,
            "youtrack_issue_id": youtrack_issue_id,
            "base_check": base_check,
            **_ask_only(on_lost_executor),
        }
        fingerprint = hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        path = self._idempotency_path("create", key)
        with self._supervisor_locked():
            existing = self._read_idempotency(path)
            if existing:
                if existing.get("fingerprint") != fingerprint:
                    raise IdempotencyConflict("Idempotency-Key was already used for a different create request")
                result = existing.get("result")
                if isinstance(result, dict):
                    return {**result, "idempotent": True}
                reserved_run_id = str(existing.get("run_id") or "")
                if reserved_run_id:
                    # easybutt0n-176, review comment 8131900900 (point N1).
                    # The launch rule is consulted BEFORE the replay of a
                    # durable result, because a status poll between the kill
                    # and the retry may have made the run TERMINAL.  The
                    # replay path would then hand back that failed result --
                    # with pid 0 and NO worker -- and the key would be spent
                    # without ever starting anything.
                    #
                    # A run that is terminal ONLY because its launcher died
                    # before the spawn is therefore CLAIMED here: the winner
                    # launches exactly one worker for the SAME run id, and
                    # every other terminal result keeps the replay-as-is
                    # behaviour of before.
                    reservation_dir = self._run_dir(reserved_run_id)
                    if reservation_dir.exists():
                        owner = _read_json(reservation_dir / "control" / "owner.json")
                        status = _read_json(reservation_dir / "control" / "status.json")
                        terminal_decision, terminal_reason = (
                            decide_launch_state_for_terminal_run(
                                owner,
                                status,
                                run_id=reserved_run_id,
                            )
                        )
                        if terminal_decision == LAUNCH_NOTHING_SPAWNED:
                            # The claim is atomic: exactly one racer wins it.
                            if not self._claim_launcher_died_run(reserved_run_id):
                                # Somebody else holds the claim: the launch
                                # is in flight, so this retry refuses.
                                raise IdempotencyConflict(
                                    "request is already being created: run "
                                    f"{reserved_run_id} is being launched again under this key"
                                )
                            logger.warning(
                                "easybutt0n-176: run %s failed only because its launcher "
                                "died before it spawned a worker; the same-key retry "
                                "launches it again under the same run id",
                                reserved_run_id,
                            )
                            # Fall through to the launch transaction below:
                            # the SAME run id, launched exactly once.
                        elif terminal_decision == LAUNCH_UNKNOWN:
                            # easybutt0n-176, review comment 8133655984
                            # (point N3): the owner state is "spawning", so
                            # a worker may or may not exist.  The outcome is
                            # UNKNOWN: refuse with the operator sentence and
                            # NEVER relaunch.  The terminal result is not
                            # replayed either -- replaying it would hand back
                            # a run that may still be alive.
                            raise IdempotencyConflict(terminal_reason)
                        elif terminal_decision == LAUNCH_BUSY:
                            # easybutt0n-176, review comment 8134414381
                            # (point R1, FIX 1): the launch is STILL IN
                            # FLIGHT -- a live launcher holds the claim and
                            # is about to spawn a worker.  The retry refuses.
                            #
                            # It must NOT fall through to the replay below:
                            # replaying the failed result would hand back a
                            # run that is being launched RIGHT NOW, and
                            # writing the replay as "completed" would spend
                            # the key for ever -- the key would be spent even
                            # though the in-flight launch may still fail and
                            # the key would then be needed again.
                            raise IdempotencyConflict(
                                "request is already being created: run "
                                f"{reserved_run_id} is being launched again under this key"
                            )
                        else:
                            recovered = self._existing_run_result(
                                reserved_run_id,
                                expected_fingerprint=fingerprint,
                            )
                            if recovered is not None:
                                recovered_record = {
                                    **existing,
                                    "state": "completed",
                                    "result": recovered,
                                    # easybutt0n-176 (C3 letter a): the receipt
                                    # names the queue entry of the run it
                                    # belongs to, so the repair and the mirror
                                    # can find it again after a restart.  An
                                    # old record without the key still reads
                                    # as today (``.get``).
                                    "queue_id": queue_id,
                                    "completed_at": time.time(),
                                }
                                self._write_idempotency(path, recovered_record)
                                # Mirror the just-written receipt (rule 4): the
                                # file stays the source, the row is a copy.
                                self._mirror_run_creation_receipt(recovered_record)
                                return {**recovered, "idempotent": True}
                            # A crashed caller may have persisted the reservation
                            # before it created the run directory.  Reuse that stable
                            # id and complete the launch transaction on retry.
                            if int(owner.get("pid", 0) or 0) > 0 or canonical_lifecycle_status(status.get("status"), default="") in ACTIVE_STATUSES:
                                # easybutt0n-176: a run WITHOUT a durable worker
                                # pid is the one the launch rule decides.  The
                                # rule reads the files alone and has exactly four
                                # answers; only NOTHING_SPAWNED lets the key be
                                # used again, and only for the SAME run id.
                                decision, reason = decide_launch_state(
                                    owner,
                                    status,
                                    run_id=reserved_run_id,
                                )
                                if decision == LAUNCH_NOTHING_SPAWNED:
                                    # The launcher died before it spawned: no
                                    # worker exists, so the SAME run id may be
                                    # launched once more under the SAME key.
                                    logger.warning(
                                        "easybutt0n-176: run %s was reserved by a launcher that died "
                                        "before spawning a worker; the key is free to be used again "
                                        "for the same run id",
                                        reserved_run_id,
                                    )
                                elif decision == LAUNCH_UNKNOWN:
                                    raise IdempotencyConflict(reason)
                                elif decision == LAUNCH_BUSY:
                                    # easybutt0n-176, review comment 8134414381
                                    # (point R1, FIX 1): the launch is STILL IN
                                    # FLIGHT, so the retry refuses -- and it
                                    # refuses with the sentence that says the
                                    # run is being launched again under this
                                    # key, not with the generic "already being
                                    # created".  The failed result is NOT
                                    # replayed and nothing is written as
                                    # "completed": the key must stay usable
                                    # when the in-flight launch fails.
                                    raise IdempotencyConflict(
                                        "request is already being created: run "
                                        f"{reserved_run_id} is being launched again under this key"
                                    )
                                else:
                                    raise IdempotencyConflict(reason)
                else:
                    reserved_run_id = str(run_id or "") or f"idem-{fingerprint[:24]}"
            else:
                reserved_run_id = str(run_id or "") or f"idem-{fingerprint[:24]}"
                # A fresh idempotency key is not allowed to "recover" an
                # explicit run directory that predates the request.  Recovery
                # is only valid after the reservation record itself exists.
                if self._run_dir(reserved_run_id).exists():
                    raise ValueError(f"run already exists: {reserved_run_id}") from None
            # Record the reservation before spawning the worker.  A crash or
            # client disconnect after launch can therefore be reconciled by a
            # retry instead of starting a second process.
            reservation_record = {
                "schema_version": 1,
                "operation": "create",
                "key": key,
                "fingerprint": fingerprint,
                "run_id": reserved_run_id,
                "state": "creating",
                # easybutt0n-176 (C3 letter a): the queue entry the run
                # belongs to, or null for a direct run.  The fingerprint
                # above is a SHA-256 over the request and does NOT cover
                # queue_id, so this key changes neither the fingerprint nor
                # how an old record (without the key) reads.
                "queue_id": queue_id,
                "created_at": time.time(),
            }
            self._write_idempotency(path, reservation_record)
            # Mirror the just-written receipt (rule 4): the file stays the
            # source, the row is a copy a restart can repair.
            self._mirror_run_creation_receipt(reservation_record)
            created = self._create_run_once(
                task=task,
                agent=agent,
                model=model,
                role_configs=role_configs,
                workspace=workspace,
                max_rounds=max_rounds,
                prompt_language=prompt_language,
                run_id=reserved_run_id,
                reasoning_effort=reasoning_effort,
                youtrack_issue_id=youtrack_issue_id,
                base_check=base_check,
                workspace_base_mode=workspace_base_mode,
                workspace_base_summary=workspace_base_summary,
                _recover_reservation=bool(existing),
                _idempotency_fingerprint=fingerprint,
                queue_id=queue_id,
                trio=trio,
                attempt=attempt,
                on_finish=on_finish,
                on_lost_executor=on_lost_executor,
                result_files=result_files,
            )
            # What is RETURNED is final for this key and is replayed whole: a
            # started worker, or a launch refused on purpose because an agent
            # has no worker on this node.  The refusal is final on a relaunch
            # exactly as on a first launch: it names its reason, nothing runs,
            # and once the node has the agent the caller uses a new key.
            # A relaunch that FAILS before any Popen (no scratch directory)
            # raises instead, never reaches this write, and stays retryable.
            completed_record = {
                "schema_version": 1,
                "operation": "create",
                "key": key,
                "fingerprint": fingerprint,
                "run_id": reserved_run_id,
                "state": "completed",
                # easybutt0n-176 (C3 letter a): same queue_id as the
                # reservation receipt above, so the repair sees both rows of
                # one creation (creating + completed).
                "queue_id": queue_id,
                "result": created,
                "created_at": time.time(),
                "completed_at": time.time(),
            }
            self._write_idempotency(path, completed_record)
            # Mirror the just-written receipt (rule 4): the file stays the
            # source, the row is a copy a restart can repair.
            self._mirror_run_creation_receipt(completed_record)
            return created

    def _create_run_once(
        self,
        *,
        task: str,
        agent: str = "codex",
        model: str | None = None,
        role_configs: dict[str, dict[str, str | None]] | None = None,
        workspace: str | None = None,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        prompt_language: str = "en",
        run_id: str | None = None,
        reasoning_effort: str | None = None,
        mcp_profile: str | None = None,
        allow_auditor_write_mcp: bool = False,
        youtrack_issue_id: str | None = None,
        base_check: str | None = None,
        # Task 201 + 252: the launcher records which mode the workspace guard
        # chose (WORKSPACE_BASE_MODES in workspace_guard — the shared tuple
        # the run parser's choices are validated against).  Only create_run
        # (queue-triggered launches) supplies these; other call sites default
        # to None and the record simply omits them.
        workspace_base_mode: str | None = None,
        workspace_base_summary: str | None = None,
        _recover_reservation: bool = False,
        _idempotency_fingerprint: str | None = None,
        queue_id: str | None = None,
        trio: str | None = None,
        work_origin: dict[str, Any] | None = None,
        attempt: int = 1,
        on_finish: str | None = None,
        # easybutt0n-493: what a resume does with a lost executor, "ask" or None.
        on_lost_executor: str | None = None,
        result_files: list[str] | None = None,
    ) -> dict[str, Any]:
        if self.attached_only:
            raise ValueError("this API is attached to an existing worker and cannot create runs")
        if on_lost_executor is not None and on_lost_executor not in ON_LOST_EXECUTOR_CHOICES:
            # A damaged queue entry must not start as "continue" (easybutt0n-493).
            raise ValueError("on_lost_executor must be one of: " + ", ".join(ON_LOST_EXECUTOR_CHOICES))
        if not isinstance(task, str):
            raise ValueError("task must be a string")
        task = task.strip()
        if not task:
            raise ValueError("task is required")
        if len(task) > 100_000 or "\x00" in task:
            raise ValueError("task is too large or contains a NUL byte")
        if agent not in _AGENT_CHOICES:
            raise ValueError("agent must be codex, claude_code, deepseek_harness, or opencode")
        if isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or not 1 <= max_rounds <= MAX_ROUNDS:
            raise ValueError(f"max_rounds must be an integer from 1 to {MAX_ROUNDS}")
        if prompt_language not in {"en", "zh"}:
            raise ValueError("prompt_language must be en or zh")
        if model is not None:
            if not isinstance(model, str) or not model.strip() or len(model.strip()) > 256 or "\x00" in model:
                raise ValueError("model must be a non-empty string of at most 256 characters")
            model = model.strip()
        reasoning_effort = normalise_reasoning_effort(reasoning_effort) or None
        if reasoning_effort and not supports_reasoning_effort(agent):
            raise ValueError(f"agent {agent} does not accept a reasoning effort")
        resolved_role_configs = _normalise_role_configs(
            role_configs,
            agent=agent,
            model=model,
            reasoning_effort=reasoning_effort,
            mcp_profile=mcp_profile,
            allow_auditor_write_mcp=allow_auditor_write_mcp,
        )
        run_id = run_id or f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{uuid.uuid4().hex[:8]}"
        run_dir = self._run_dir(run_id)
        with self.reserve_workspace(workspace) as workspace_path:
            return self._create_run_once_reserved(
                task=task,
                agent=agent,
                model=model,
                role_configs=role_configs,
                resolved_role_configs=resolved_role_configs,
                workspace_path=workspace_path,
                max_rounds=max_rounds,
                prompt_language=prompt_language,
                run_id=run_id,
                run_dir=run_dir,
                reasoning_effort=reasoning_effort,
                mcp_profile=mcp_profile,
                base_check=base_check,
                workspace_base_mode=workspace_base_mode,
                workspace_base_summary=workspace_base_summary,
                youtrack_issue_id=youtrack_issue_id,
                _recover_reservation=_recover_reservation,
                _idempotency_fingerprint=_idempotency_fingerprint,
                queue_id=queue_id,
                trio=trio,
                work_origin=work_origin,
                attempt=attempt,
                on_finish=on_finish,
                on_lost_executor=on_lost_executor,
                result_files=result_files,
            )

    def _create_run_once_reserved(
        self,
        *,
        task: str,
        agent: str,
        model: str | None,
        role_configs: dict[str, dict[str, str | None]] | None,
        resolved_role_configs: dict[str, dict[str, str]],
        workspace_path: Path,
        max_rounds: int,
        prompt_language: str,
        run_id: str,
        run_dir: Path,
        reasoning_effort: str | None,
        mcp_profile: str | None,
        base_check: str | None,
        # Task 201: the launcher records which mode the workspace guard chose
        # ("on-default" / "in-place" / "worktree" / "stash" / "continuation").
        # Only create_run (queue-triggered launches) supplies these; other
        # call sites default to None and the record simply omits them.
        workspace_base_mode: str | None = None,
        workspace_base_summary: str | None = None,
        youtrack_issue_id: str | None = None,
        _recover_reservation: bool,
        _idempotency_fingerprint: str | None,
        queue_id: str | None = None,
        trio: str | None = None,
        work_origin: dict[str, Any] | None = None,
        attempt: int = 1,
        on_finish: str | None = None,
        # easybutt0n-493: what a resume does with a lost executor, "ask" or None.
        on_lost_executor: str | None = None,
        result_files: list[str] | None = None,
    ) -> dict[str, Any]:
        # easybutt0n-176, review comment 8133655984 (point N2): set when this
        # launch is a RELAUNCH of a run whose launcher died before the spawn.
        # A relaunch that fails before any Popen started nothing, so the
        # failure is recorded with the launcher-died reason and the same key
        # stays retryable.
        _launcher_died_relaunch = False
        workspace_path.mkdir(parents=True, exist_ok=True)
        # Re-resolve after mkdir: a pre-existing symlink or a concurrently
        # introduced symlink must not redirect the worker outside the boundary.
        workspace_path = self._resolve_workspace(str(workspace_path))
        # Atomic directory creation prevents two API processes from accepting
        # the same explicit run id and overwriting each other's owner/worker.
        #
        # easybutt0n-176, review comment 8134414381 (point R1, FIX 2): the
        # owner of an EXISTING run dir is read here, before the mkdir, so
        # the reservation can carry the CLAIM it is answering.  For a FRESH
        # run dir there is no claim and these stay empty.
        existing_owner: dict[str, Any] = {}
        existing_status: dict[str, Any] = {}
        try:
            run_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            if not _recover_reservation:
                raise ValueError(f"run already exists: {run_id}") from None
            if (
                safe_run_logs(self.runs_root, run_dir, allow_missing=True) is None
                or safe_run_control(self.runs_root, run_dir, allow_missing=True) is None
            ):
                raise ValueError("run reservation path is outside its run boundary") from None
            existing_owner = _read_json(run_dir / "control" / "owner.json")
            existing_status = _read_json(run_dir / "control" / "status.json")
            # easybutt0n-176, review comment 8133655984 (point N2): a run
            # that is being relaunched because its launcher died before the
            # spawn is a RELAUNCH, and a relaunch that fails BEFORE any Popen
            # has started nothing.  The flag travels with the reservation so
            # the launch transaction can record the launcher-died reason
            # (the ONE wording that means "nothing was started") and leave
            # the same key retryable.  A failure AFTER a Popen is a different
            # case and is not affected.
            _launcher_died_relaunch = bool(
                existing_owner.get("launch_claimed_by_pid")
                and str(existing_status.get("failure_reason") or "")
                == LAUNCHER_DIED_FAILURE_REASON
            )
            if _idempotency_fingerprint and existing_owner:
                marker = str(existing_owner.get("idempotency_fingerprint") or "")
                if marker != _idempotency_fingerprint:
                    raise IdempotencyConflict(
                        "idempotency reservation belongs to a different run request"
                    ) from None
            if int(existing_owner.get("pid", 0) or 0) > 0 or canonical_lifecycle_status(existing_status.get("status"), default="") in ACTIVE_STATUSES:
                # easybutt0n-176: the SAME launch rule as the idempotency
                # retry check, from the SAME helper.  A run without a durable
                # worker pid may be re-launched under the same run id only
                # when the rule says NOTHING_SPAWNED; an UNKNOWN launch is
                # refused and never relaunched.
                decision, reason = decide_launch_state(
                    existing_owner,
                    existing_status,
                    run_id=run_id,
                )
                if decision == LAUNCH_NOTHING_SPAWNED:
                    logger.warning(
                        "easybutt0n-176: run %s was reserved by a launcher that died "
                        "before spawning a worker; the same run id is launched again",
                        run_id,
                    )
                elif decision == LAUNCH_UNKNOWN:
                    raise ValueError(reason) from None
                elif decision == LAUNCH_BUSY:
                    # easybutt0n-176, review comment 8134414381 (point R1,
                    # FIX 1): the launch is STILL IN FLIGHT -- a live
                    # launcher holds the claim and is about to spawn a
                    # worker.  The caller must be told the run is being
                    # LAUNCHED AGAIN UNDER THIS KEY, so it refuses as a
                    # conflict rather than as "the run already exists".
                    #
                    # The generic ValueError used to be raised here told
                    # the caller nothing about WHY the run was not
                    # started, and it did not name the key.  Worse, the
                    # caller could treat it as a plain "already exists"
                    # and give up on the key for good.
                    raise IdempotencyConflict(
                        "request is already being created: run "
                        f"{run_id} is being launched again under this key"
                    ) from None
                else:
                    raise ValueError(f"run already exists: {run_id}") from None
        # A recovered reservation is still untrusted filesystem state.  Do not
        # launch a worker when its logs path was replaced with a sibling/outside
        # symlink while the original API process was unavailable.
        self._run_logs_dir(run_id)
        if safe_run_control(self.runs_root, run_dir, allow_missing=True) is None:
            raise ValueError("run control path is outside its run boundary")
        task_path = run_dir / "tmp" / "task.md"
        self._write_task_file(task_path, task)
        bus = ControlBus(run_dir)
        command = self._worker_command(
            run_id=run_id,
            # Keep the full task out of the process table and durable
            # ``command_display``; the owner record remains the resumable
            # source of truth.
            task=f"@{task_path}",
            agent=agent,
            model=model,
            role_configs=resolved_role_configs,
            workspace=str(workspace_path),
            max_rounds=max_rounds,
            prompt_language=prompt_language,
            reasoning_effort=reasoning_effort,
            mcp_profile=mcp_profile,
            base_check=base_check,
            workspace_base_mode=workspace_base_mode,
            queue_id=queue_id,
            trio=trio,
            attempt=attempt,
            on_lost_executor=on_lost_executor,
        )
        started_at = time.time()
        # Reserve the run before launching a process.  This closes the orphan
        # window where a fast-crashing worker existed without durable owner or
        # lifecycle metadata.
        reservation = {
            "run_id": run_id,
            "state": "creating",
            "supervisor_pid": os.getpid(),
            # easybutt0n-176: the reservation names WHO launches, so a later
            # process can tell "the launch is still in flight" from "the
            # launcher died".  The pid alone is not enough -- a reused pid
            # would read as a live launcher -- so the launcher's own start
            # identity travels with it.
            "launcher_pid": os.getpid(),
            "launcher_start_identity": _pid_start_identity(os.getpid()),
            # easybutt0n-176, review comment 8133655984 (point N2): marks a
            # RELAUNCH of a run whose launcher died before the spawn.  A
            # failure before any Popen then records the launcher-died
            # reason, so the same key may try again.
            "launcher_died_relaunch": bool(_launcher_died_relaunch),
            "started_at": started_at,
            "task": task,
            "agent": agent,
            "model": model,
            "role_configs": resolved_role_configs,
            "max_rounds": max_rounds,
            "prompt_language": prompt_language,
            "workspace": str(workspace_path),
        }
        if reasoning_effort:
            reservation["reasoning_effort"] = reasoning_effort
        # Always record mcp_profile (even None) so provenance and worker argv are
        # stable across requests with and without an explicit profile.
        reservation["mcp_profile"] = mcp_profile
        if base_check:
            reservation["base_check"] = base_check
        # Task 201: durable provenance for the workspace guard's chosen mode;
        # read by the worker so the round-zero record can name it.
        if workspace_base_mode:
            reservation["workspace_base_mode"] = str(workspace_base_mode)
        if workspace_base_summary:
            reservation["workspace_base_summary"] = str(workspace_base_summary)[:4_000]
        if _idempotency_fingerprint:
            reservation["idempotency_fingerprint"] = _idempotency_fingerprint
        # Carried through to the owner record and heartbeat summary; ignored if
        # unset.  Validation is lenient so integrations can pass any ticket id.
        if youtrack_issue_id:
            reservation["youtrack_issue_id"] = str(youtrack_issue_id)[:64]
        # Reporting slice B: durable queue provenance, so a run's LLM request
        # metadata (queue_id/trio) can be reconciled against the queue entry
        # after the fact.  Omitted when unset (direct launches).
        if queue_id:
            reservation["queue_id"] = str(queue_id)[:100]
        if trio:
            reservation["trio"] = str(trio)[:100]
        # easybutt0n-450: durable attempt counter, so an in-place resume keeps
        # stamping the same attempt on its events as the original launch.
        try:
            attempt_value = int(attempt or 1)
        except (TypeError, ValueError):
            attempt_value = 1
        reservation["attempt"] = attempt_value if attempt_value > 0 else 1
        # easybutt0n-17: the optional, record-only work-origin block, copied
        # from the queue entry onto the run.  It records WHERE the work came
        # from (a YouTrack ticket, a goal-board item, an ops chore) so a
        # recovering agent can confirm its own origin.  RECORD-ONLY: the run
        # never reads it to decide anything.  Omitted when unset (direct
        # launches); the block is stored verbatim so the run's owner record
        # holds the same shape the queue entry does.
        if isinstance(work_origin, dict) and work_origin:
            reservation["work_origin"] = dict(work_origin)
        # easybutt0n-440: the finish policy of the queue entry travels onto the
        # run record, so the run snapshot and the web run view can show WHY
        # the run did not ask when it finished.  It is copied from the durable
        # queue entry, so it survives a requeue, a retry and a restart of the
        # harness between the enqueue and the launch.  Omitted when unset (a
        # direct launch).
        if isinstance(on_finish, str) and on_finish.strip():
            reservation["on_finish"] = on_finish.strip()
        if isinstance(result_files, (list, tuple)) and result_files:
            reservation["result_files"] = [str(item) for item in result_files]
        # easybutt0n-493: the owner record is what every resume reads, so an
        # "ask" run stays an "ask" run.  Omitted for "continue".
        if on_lost_executor == "ask":
            reservation["on_lost_executor"] = on_lost_executor
        # easybutt0n-176, review comment 8134414381 (point R1, FIX 2): the
        # CLAIM this launch is answering travels with the reservation, so
        # the owner write that records a failure BEFORE any Popen can
        # RELEASE it in the SAME atomic write: the three claim fields go
        # and ``launch_released_at`` comes.  The fields are carried only
        # when the run really had a claim, so a fresh launch's owner record
        # is unchanged.
        if existing_owner.get("launch_claimed_by_pid"):
            reservation["launch_claimed_by_pid"] = existing_owner.get("launch_claimed_by_pid")
            reservation["launch_claimed_by_start_identity"] = existing_owner.get(
                "launch_claimed_by_start_identity"
            )
            reservation["launch_claimed_at"] = existing_owner.get("launch_claimed_at")
        # Pre-spawn agent check (easybutt0n-238 B): a role whose agent has no
        # worker installed on THIS node cannot be driven here at all.  The
        # worker used to start anyway, fail to spawn the agent, and die with a
        # bare "worker exited with status 2" that named nothing.
        #
        # WHERE the refusal happens, stated plainly for the operator: it is
        # detected INSIDE ``create_run``, which means a run record and a run
        # directory ALREADY EXIST by the time the refusal is decided.  The
        # run directory (``runs/<id>/``) holds the run's own ``control/owner.json``
        # and ``control/status.json`` and the ``lh_harness/crash_report.json``
        # diagnostic; the refusal then FAILS that run record (status
        # ``failed``, ``failure_reason`` set).  NOTHING is launched: no
        # worker process is spawned, no agent CLI is invoked, and no capacity
        # slot is reserved.  The run directory is left behind on purpose --
        # the refusal must be visible in the run record, not only on the
        # queue entry -- and the disk-retention sweep reclaims it like any
        # other terminal (``failed``) run once it is older than the
        # configured run_max_age_days.
        refusal = self._refuse_launch_without_worker(
            run_id=run_id,
            run_dir=run_dir,
            bus=bus,
            reservation=reservation,
            role_configs=resolved_role_configs,
        )
        if refusal is not None:
            return refusal
        return self._launch_worker(
            run_id=run_id,
            run_dir=run_dir,
            bus=bus,
            command=command,
            reservation=reservation,
            workspace_path=workspace_path,
            task=task,
        )

    def _refuse_launch_without_worker(
        self,
        *,
        run_id: str,
        run_dir: Path,
        bus: ControlBus,
        reservation: dict[str, Any],
        role_configs: dict[str, dict[str, str]] | None,
    ) -> dict[str, Any] | None:
        """Refuse a launch whose agent has no worker on this node.

        Returns ``None`` when every role's agent is installed here (the launch
        proceeds), or the created run dict carrying the refusal when it is
        not.

        The refusal is detected INSIDE ``create_run``, so a run record and a
        run directory ALREADY EXIST when it is decided: the run directory
        ``runs/<id>/`` was created by ``create_run`` before this check runs.
        The refusal then FAILS that run -- the owner record and the terminal
        status are written exactly as a real launch's would be, plus the
        ``lh_harness/crash_report.json`` diagnostic -- so the refusal is
        visible in the run record instead of leaving a directory with no
        explanation.  NOTHING is launched: no worker process is spawned, no
        agent CLI is invoked, and no capacity slot is reserved.  The run
        directory is left behind deliberately, and the disk-retention sweep
        reclaims it like any other terminal (``failed``) run once it is older
        than the configured ``run_max_age_days``.

        The agent resolution reuses the harness's own registry
        (``agent_registry.agent_spec`` -> ``resolve_agent_binary``), the same
        PATH lookup the adapters and ``lh-harness doctor`` use, so "installed
        on this node" means one thing everywhere.
        """

        from ..agent_registry import agents_without_worker

        agents = [
            str(spec.get("agent") or "").strip()
            for spec in (role_configs or {}).values()
            if isinstance(spec, dict)
        ]
        missing = agents_without_worker(agents)
        if not missing:
            return None
        reason = launch_refused_reason(missing[0])
        # The owner record is the run's provenance; it stays, and it names the
        # refusal so a reader of the run directory sees WHY there is no worker.
        refused_owner = {**reservation, "state": "failed", "failure_reason": reason}
        try:
            bus.write_owner(refused_owner)
            bus.write_status(
                {
                    "run_id": run_id,
                    "status": "failed",
                    "alive": False,
                    "started_at": float(reservation.get("started_at") or time.time()),
                    "finished_at": time.time(),
                    "failure_reason": reason,
                }
            )
        except Exception:  # noqa: BLE001 - the refusal must still be reported
            logger.exception("could not persist the refused launch record for run %s", run_id)
        # A durable diagnostic next to the run, matching the shape
        # ``_persist_failure_report`` writes for a worker that died.
        self._persist_failure_report(
            run_id,
            status={"status": "failed", "failure_reason": reason},
            returncode=None,
            reason=reason,
            report={},
        )
        logger.warning("launch refused for run %s: %s", run_id, reason)
        return {
            "id": run_id,
            "task": str(reservation.get("task") or ""),
            "status": "failed",
            "failure_reason": reason,
            "owner": refused_owner,
            "launch_refused": True,
        }

    def _launch_worker(
        self,
        *,
        run_id: str,
        run_dir: Path,
        bus: ControlBus,
        command: list[str],
        reservation: dict[str, Any],
        workspace_path: Path,
        task: str,
    ) -> dict[str, Any]:
        """Persist the reservation, spawn the worker, and promote the owner.

        Shared by run creation and in-place resume so both paths get the same
        launch transaction: no worker is ever left running without a durable
        owner, and a failed launch always leaves a terminal status.
        """

        started_at = float(reservation.get("started_at") or time.time())
        epoch = resume_epoch(reservation)
        # easybutt0n-17: the run's own scratch dir, created and recorded as
        # part of the launch transaction so it is durable before any worker
        # exists — the same orphan-window rule the reservation follows.  It is
        # recorded on the reservation AND the promoted owner (a resume copies
        # the previous owner's keys, so the stale value is overwritten with
        # the dir this epoch actually uses), and #228 reclaims it from the
        # owner record once the run is terminal.  Failure to create it is a
        # failed launch: never a worker whose temp files land in the shared
        # system /tmp, and never a recorded dir that does not exist.
        try:
            scratch_dir = self._create_run_scratch_dir(run_id)
        except Exception as exc:
            # easybutt0n-176, review comment 8133655984 (point N2): this
            # failure happens BEFORE any Popen, so NOTHING was started.  A
            # relaunch of a launcher-died run that fails here must therefore
            # record the launcher-died reason -- the ONE wording that means
            # "nothing was started" -- so the SAME key may try again for the
            # SAME run id.  With any other wording the run looks like a
            # failure of a worker that ran, and the key is spent for ever.
            #
            # A launch that got as far as a Popen is a DIFFERENT case: a
            # worker may exist, and nothing about it is changed here.
            failure_reason = (
                LAUNCHER_DIED_FAILURE_REASON
                if bool(reservation.get("launcher_died_relaunch"))
                else f"worker could not be launched: no run scratch directory ({exc})"
            )
            # easybutt0n-176, review comment 8134414381 (point R1, FIX 2):
            # this failure is BEFORE any Popen, so NOTHING was started, and
            # the CLAIM this launch was answering must be RELEASED here.  A
            # claim that is not released keeps the key for ever: the
            # claimer is often the long-lived service, so the claim stays
            # "held by a live process" and every later retry is refused as
            # BUSY -- the key is spent even though nothing ever ran.
            #
            # The release is ONE atomic owner write: the three claim fields
            # go, ``launch_released_at`` comes.  The claim fields are
            # removed (not blanked) so a reader cannot mistake a released
            # claim for a live one.
            released_owner = {
                **bus.read_owner(),
                **reservation,
                "state": LAUNCH_STATE_CREATING,
            }
            released_owner.pop("launch_claimed_by_pid", None)
            released_owner.pop("launch_claimed_by_start_identity", None)
            released_owner.pop("launch_claimed_at", None)
            released_owner["launch_released_at"] = time.time()
            try:
                bus.write_owner(released_owner)
            except Exception:  # noqa: BLE001 - the failure must still be reported
                logger.exception(
                    "could not release the launch claim of run %s after a pre-spawn failure",
                    run_id,
                )
            bus.write_status({
                **bus.read_status(),
                "run_id": run_id,
                "status": "failed",
                "alive": False,
                "finished_at": time.time(),
                "failure_reason": failure_reason,
            })
            raise
        reservation = {**reservation, "scratch_dir": str(scratch_dir)}
        bus.write_owner(reservation)
        creating_status: dict[str, Any] = {
            "run_id": run_id,
            "status": "creating",
            "started_at": started_at,
            "workspace": str(workspace_path),
            "alive": False,
        }
        if epoch:
            creating_status[RESUME_EPOCH_KEY] = epoch
        bus.write_status(creating_status)
        output_path = run_dir / "worker.log"
        # Open the final log component with no-follow semantics and compact an
        # old retained tail before handing the descriptor to the child.  A
        # symlink or special file is a failed launch, never a reason to write
        # worker output outside this run.
        try:
            output = _open_worker_log(output_path)
        except Exception:
            try:
                bus.write_status({
                    **bus.read_status(),
                    "status": "failed",
                    "alive": False,
                    "finished_at": time.time(),
                    "failure_reason": "worker log is not a safe regular file",
                })
            except Exception:
                pass
            raise
        # The Web API bearer token is a control-plane credential.  It is often
        # supplied through ``LH_HARNESS_WEB_TOKEN`` and must not be inherited by
        # the worker/agent, whose prompt/tool environment is deliberately less
        # trusted.  The worker is launched with ``--no-dashboard`` and has no
        # legitimate need for this variable; retaining the rest of the
        # environment preserves provider/API-key compatibility.
        # Task A3d (review H1): the harness caller HMAC secrets
        # (LH_HARNESS_CALLER_*) and the ask-store settings (LH_HARNESS_ASK_*)
        # are control-plane credentials too; scrub_worker_env drops them with
        # the web token.
        from ..ask_store import scrub_worker_env

        worker_env = scrub_worker_env(dict(os.environ))
        # easybutt0n-17: point every temp-dir variable the worker and its
        # children (the agent, its tools, anything that calls tempfile or
        # honours TMPDIR/TMP/TEMP) at THIS run's scratch dir, so their temp
        # files land inside ``<scratch_root>/<run_id>`` — where #228 can
        # reclaim them per run — instead of the shared system /tmp.  All three
        # names are set because tools disagree on which they read (Python's
        # tempfile and most POSIX tools: TMPDIR; older/BSD tools: TMP; some
        # Windows-origin tools: TEMP).  Set on the per-run env dict only; the
        # supervisor's own environment is left alone.
        for _var in ("TMPDIR", "TMP", "TEMP"):
            worker_env[_var] = str(scratch_dir)
        # The worker changes cwd to its requested workspace.  Make the
        # supervisor's own package location absolute and first in PYTHONPATH
        # so a source-checkout launch does not lose a relative ``PYTHONPATH``
        # entry (or accidentally import a stale installed distribution).
        package_root = str(Path(__file__).resolve().parents[2])
        inherited_pythonpath = worker_env.get("PYTHONPATH", "")
        worker_env["PYTHONPATH"] = package_root + (
            os.pathsep + inherited_pythonpath if inherited_pythonpath else ""
        )
        # TASK 202 + 208: give the worker its own memory boundary so one run's
        # blowup cannot OOM-kill the shared service cgroup (and every other
        # live run with it).  The boundary is an RSS cap — a per-episode
        # child cgroup under the service's delegated subtree (see the
        # mechanism note in worker_isolation) or a systemd scope — never an
        # address-space rlimit, which cannot bound a Node 22/V8 agent worker.
        # The launch record is persisted in the owner so a later death can be
        # attributed to the limit; see worker_isolation.classify_memory_death.
        try:
            isolation = worker_isolation.prepare_launch(
                command=command,
                run_id=run_id,
                memory_max=self.worker_memory_max,
            )
        except Exception as exc:
            output.close()
            bus.write_status({
                **bus.read_status(),
                "status": "failed",
                "alive": False,
                "finished_at": time.time(),
                "failure_reason": f"worker could not be launched: invalid memory limit ({exc})",
            })
            raise
        logger.info(
            "worker memory isolation: run %s mechanism=%s limit=%s unit=%s cgroup=%s",
            run_id,
            isolation.mechanism,
            isolation.limit,
            isolation.unit or "-",
            isolation.cgroup or "-",
        )
        # easybutt0n-176 (decision C11 b): the LAST durable act before the
        # spawn.  The reservation state becomes "spawning" so that a reader
        # can tell three situations apart from the files alone:
        #   "creating"  -- the launcher died BEFORE the spawn: no worker
        #                   exists, and the key may be used again for the
        #                   SAME run id.
        #   "spawning"  -- the launcher died AT OR AFTER the spawn: a worker
        #                   may or may not exist, so the outcome is UNKNOWN
        #                   and the harness refuses to guess.
        #   a durable worker pid -- the launch succeeded.
        # The write goes through the same control-bus atomic write (temp
        # sibling + fsync of file and parent) as every other control record,
        # so it survives a SIGKILL of this process.
        try:
            bus.write_owner({**reservation, "state": LAUNCH_STATE_SPAWNING})
        except Exception:
            # Without the durable "spawning" mark a kill inside the spawn
            # window would look exactly like a kill before it, and the key
            # would be reusable while a worker might be alive.  Fail the
            # launch instead of opening that window.
            output.close()
            bus.write_status({
                **bus.read_status(),
                "status": "failed",
                "alive": False,
                "finished_at": time.time(),
                "failure_reason": "worker could not be launched: the spawning reservation could not be persisted",
            })
            raise
        try:
            record, process = self._spawn_isolated(
                isolation=isolation,
                run_id=run_id,
                cwd=str(workspace_path),
                env=worker_env,
                output_path=output_path,
                output=output,
            )
        except Exception:
            output.close()
            bus.write_status({
                **bus.read_status(),
                "status": "failed",
                "alive": False,
                "finished_at": time.time(),
                "failure_reason": "worker could not be launched",
            })
            raise
        finally:
            output.close()
        owner = {
            **reservation,
            "state": "running",
            "run_id": run_id,
            "pid": process.pid,
            "pgid": process.pid,
            "command": command,
            "command_display": shlex.join(command),
            "memory_isolation": record,
            **_process_identity(process.pid, command),
        }
        starting_status: dict[str, Any] = {
            "run_id": run_id,
            "status": "starting",
            "pid": process.pid,
            "started_at": owner["started_at"],
            "workspace": str(workspace_path),
            "alive": True,
        }
        if epoch:
            starting_status[RESUME_EPOCH_KEY] = epoch
        try:
            bus.write_owner(owner)
            bus.write_status(starting_status)
        except Exception:
            # Metadata is part of the launch transaction.  Do not leave an
            # unowned worker running if the durable reservation cannot be
            # promoted to a live owner.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
            raise
        self._processes[run_id] = process
        self._commands[run_id] = command
        return {"id": run_id, "task": task, "status": "starting", "log_dir": str(self._run_logs_dir(run_id)), "owner": owner}

    def attach_run(
        self,
        *,
        run_id: str,
        pid: int,
        task: str = "",
        agent: str = "",
        model: str | None = None,
        role_configs: dict[str, dict[str, str | None]] | None = None,
        workspace: str | Path | None = None,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        prompt_language: str = "en",
        command: list[str] | None = None,
    ) -> dict[str, Any]:
        """Register a worker that was launched outside this supervisor.

        ``lh-harness run --dashboard`` owns its own process, so there is no
        ``Popen`` handle for the embedded API to use.  Persisting an attached
        owner gives the same API a safe PID control path while retaining the
        supervisor as the single lifecycle projection authority.
        """

        if not isinstance(pid, int) or pid <= 0:
            raise ValueError("attached worker pid must be a positive integer")
        if self.attached_only and pid != os.getpid():
            raise ValueError("attached-only supervisor may attach only its current worker process")
        self._validate_run_id(run_id)
        if self.attached_only and self.attached_run_id and self.attached_run_id != run_id:
            raise ValueError("attached supervisor cannot attach another run")
        run_dir = self._run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        if (
            safe_run_logs(self.runs_root, run_dir, allow_missing=True) is None
            or safe_run_control(self.runs_root, run_dir, allow_missing=True) is None
        ):
            raise ValueError("attached run path is outside its run boundary")
        workspace_path = self._resolve_workspace(workspace)
        # Bypass the scope guard only for the initial attach transaction; the
        # guard becomes active immediately after the owner is durable.
        bus = ControlBus(run_dir)
        existing = bus.read_owner()
        existing_pid = int(existing.get("pid", 0) or 0)
        if existing_pid > 0 and existing_pid != pid:
            raise ValueError("run is already owned by another worker")
        owner = {
            **existing,
            "run_id": run_id,
            "pid": pid,
            "pgid": pid,
            "signal_mode": "pid",
            "attached": True,
            "managed": True,
            "started_at": existing.get("started_at") or time.time(),
            "task": task or existing.get("task", ""),
            "agent": agent or existing.get("agent", ""),
            "model": model if model is not None else existing.get("model"),
            "role_configs": (
                _normalise_role_configs(
                    role_configs,
                    agent=agent or str(existing.get("agent") or "codex"),
                    model=model if model is not None else (
                        str(existing["model"]) if existing.get("model") else None
                    ),
                )
                if role_configs is not None
                else existing.get("role_configs", {})
            ),
            "max_rounds": max_rounds,
            "prompt_language": prompt_language if prompt_language in {"en", "zh"} else "en",
            "workspace": str(workspace_path),
            "command": command or existing.get("command") or [sys.executable, *sys.argv],
            "command_display": shlex.join(command or existing.get("command") or [sys.executable, *sys.argv]),
            **_process_identity(pid, command or existing.get("command") or [sys.executable, *sys.argv]),
        }
        bus.write_owner(owner)
        # Set the in-memory scope only after the durable owner write succeeds;
        # a failed attach must not leave the API pointing at a half-registered run.
        if self.attached_only:
            self.attached_run_id = run_id
        current = bus.read_status()
        if canonical_lifecycle_status(current.get("status"), default="") not in TERMINAL_STATUSES:
            bus.write_status({
                **current,
                "run_id": run_id,
                "status": "running",
                "pid": pid,
                "started_at": owner["started_at"],
                "workspace": str(workspace_path),
                "alive": True,
                "managed": True,
                "attached": True,
            })
        return owner

    def finalize_attached_run(
        self,
        run_id: str,
        *,
        report: dict[str, Any] | None = None,
        returncode: int | None = 0,
        reason: str = "",
    ) -> dict[str, Any]:
        """Persist the terminal result before an embedded process exits.

        ``attach_run`` records the hosting CLI PID, not a child ``Popen``
        handle.  Therefore normal ``status()`` polling cannot observe the
        worker's completion while ``--keep-dashboard`` keeps that PID alive.
        This method derives the lifecycle from the final report, preserves a
        concurrently persisted stop/abort intent, and then clears the PID so
        future API processes cannot signal a reused process.
        """

        self._assert_run_scope(run_id)
        bus = self._bus(run_id)
        run_report = report if isinstance(report, dict) else _read_json(self._run_logs_dir(run_id) / "report.json")
        with self._lifecycle_lock:
            current = bus.read_status()
            requested_action = str(current.get("requested_action") or "")
            candidate, report_status = _terminal_status_for_exit(
                report=run_report,
                returncode=returncode,
                requested_action=requested_action,
            )
            if reason and candidate == "failed":
                failure_reason = reason
            elif candidate == "failed" and _missing_completion_evidence(run_report, report_status):
                failure_reason = _MISSING_COMPLETION_EVIDENCE
            else:
                failure_reason = str(current.get("failure_reason") or "")

            def apply_terminal(value: dict[str, Any]) -> dict[str, Any]:
                existing = canonical_lifecycle_status(value.get("status"), default="")
                lifecycle = existing if existing in TERMINAL_STATUSES else candidate
                updated = {
                    **value,
                    "status": lifecycle,
                    "report_status": report_status or value.get("report_status") or None,
                    "exit_code": returncode,
                    "finished_at": value.get("finished_at") or time.time(),
                    "alive": False,
                    "managed": True,
                }
                if failure_reason and lifecycle == "failed":
                    updated["failure_reason"] = failure_reason
                return updated

            status = bus.update_status(apply_terminal)
            owner = bus.read_owner()
            if owner:
                owner = {
                    **owner,
                    "state": status.get("status") or candidate,
                    "managed": False,
                    "attached": False,
                    "pid": 0,
                    "pgid": 0,
                    "signal_mode": "none",
                    "finished_at": status.get("finished_at") or time.time(),
                }
                bus.write_owner(owner)
        # Park after the lock block: the git operations below must not hold the
        # supervisor's shared lifecycle lock (TASK 260).
        self._maybe_park_terminal_workspace(run_id, status)
        return status

    def _resolve_workspace(self, workspace: str | Path | None) -> Path:
        """Resolve and enforce the supervisor workspace boundary."""

        root = self.workspace_root
        root.mkdir(parents=True, exist_ok=True)
        candidate = Path(workspace or root).expanduser()
        if not candidate.is_absolute():
            # Relative workspace values are interpreted relative to the
            # configured root, making the boundary explicit and predictable.
            candidate = root / candidate
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"invalid workspace path: {candidate}") from exc
        try:
            resolved.relative_to(root)
        except ValueError:
            raise ValueError(f"workspace must be inside configured workspace root: {root}") from None
        return resolved

    def _workspace_reservation_path(self, workspace_path: Path) -> Path:
        """Return the per-workspace reservation marker path under the runs root."""

        workspace_path = Path(workspace_path)
        # Reservations are stored under the runs root. The workspace itself lives
        # under workspace_root, which may be a sibling of runs_root. Hash the
        # absolute workspace path so the marker is unique and stable regardless of
        # whether workspace_root overlaps runs_root.
        try:
            relative = workspace_path.resolve(strict=False).relative_to(self.workspace_root)
        except (OSError, RuntimeError, ValueError):
            relative = workspace_path.resolve(strict=False)
        workspace_hash = hashlib.sha256(str(relative).encode("utf-8")).hexdigest()[:32]
        return self.runs_root / _WORKSPACE_RESERVATION_DIR / f"{workspace_hash}.reservation.json"

    @contextmanager
    def reserve_workspace(self, workspace: str | Path | None = None):
        """Atomically reserve a workspace for a single launch transaction.

        The reservation file is written with an exclusive tempfile/rename under
        the anchored no-follow helpers used by the control bus. It records the
        supervisor PID and a timestamp. Callers (queue launcher eligibility,
        POST /api/runs) must hold this reservation before launching a worker so
        two launch paths cannot claim the same workspace.

        Raises ValueError if the workspace is already reserved by a live process.
        """

        workspace_path = self._resolve_workspace(workspace)
        reservation_path = self._workspace_reservation_path(workspace_path)
        _ensure_dir_nofollow(reservation_path.parent)
        now = time.time()
        self_pid = os.getpid()

        def _is_stale(payload: dict[str, Any]) -> bool:
            try:
                pid = int(payload.get("pid", 0) or 0)
                ts = float(payload.get("ts", 0) or 0)
            except (TypeError, ValueError):
                return True
            if pid <= 0 or pid == self_pid:
                return True
            if now - ts > _WORKSPACE_RESERVATION_STALE_SECONDS:
                return True
            # A crashed supervisor's PID may be reused; the start identity makes
            # the reservation durable enough for launch races without requiring
            # a cross-process lease.
            identity = str(payload.get("pid_start_identity") or "")
            current_identity = _pid_start_identity(pid)
            if current_identity and identity and current_identity != identity:
                return True
            return False

        # Create the reservation exclusively.  We first attempt an atomic
        # exclusive-create; if another live supervisor holds the reservation we
        # fail closed.  A stale reservation is overwritten so crashed launchers
        # do not block a workspace forever.
        payload = {
            "pid": self_pid,
            "ts": now,
            "workspace": str(workspace_path),
            "pid_start_identity": _pid_start_identity(self_pid),
        }
        data = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        try:
            _atomic_exclusive_write(reservation_path, data)
        except FileExistsError:
            existing = _read_json(reservation_path)
            if not _is_stale(existing):
                other_pid = int(existing.get("pid", 0) or 0)
                raise ValueError(f"workspace is reserved by another launch: {workspace_path} (pid {other_pid})")
            # Stale reservation: overwrite it. We still use atomic write to
            # avoid tearing the file for concurrent readers of this supervisor.
            _atomic_bytes_write(reservation_path, data)
        try:
            yield workspace_path
        finally:
            try:
                reservation_path.unlink()
            except (OSError, FileNotFoundError):
                pass

    def workspace_is_reserved(self, workspace: str | Path | None = None) -> bool:
        """Return True if the workspace is currently reserved by another live supervisor."""

        workspace_path = self._resolve_workspace(workspace)
        reservation_path = self._workspace_reservation_path(workspace_path)
        try:
            payload = _read_json(reservation_path)
        except (OSError, ValueError):
            return False
        self_pid = os.getpid()
        try:
            pid = int(payload.get("pid", 0) or 0)
            ts = float(payload.get("ts", 0) or 0)
        except (TypeError, ValueError):
            return False
        if pid <= 0 or pid == self_pid:
            return False
        if time.time() - ts > _WORKSPACE_RESERVATION_STALE_SECONDS:
            return False
        identity = str(payload.get("pid_start_identity") or "")
        current_identity = _pid_start_identity(pid)
        if current_identity and identity and current_identity != identity:
            return False
        return True

    def _signal(self, run_id: str, sig: signal.Signals, *, kind: str) -> dict[str, Any]:
        if self.attached_only and run_id != self.attached_run_id:
            raise ValueError("attached supervisor cannot control this run")
        self._assert_run_scope(run_id)
        bus = self._bus(run_id)
        with self._lifecycle_lock:
            current = self._refresh(run_id)
            # A stable command id gives stop/abort true idempotency even when
            # two API processes race.  Replaying the request returns the first
            # durable receipt and never sends a second signal.  The id is
            # scoped by resume generation so reopening a run does not inherit
            # the previous generation's already-delivered stop.
            epoch = resume_epoch(current)
            command_id = _lifecycle_command_id(kind, epoch)
            existing = next(
                (item for item in reversed(bus.commands()) if item.get("command_id") == command_id),
                None,
            )
            if existing is not None:
                receipt = bus.receipt_for(command_id)
                return {
                    "command_id": command_id,
                    "status": str((receipt or {}).get("status") or "accepted"),
                    "signal": str((existing.get("payload") or {}).get("signal") or sig.name),
                    "idempotent": True,
                }
            current_status = canonical_lifecycle_status(current.get("status"))
            requested_action = str(current.get("requested_action") or "").strip().lower()
            if current_status == "stopping" or requested_action in {"stop", "abort"}:
                # Repeated lifecycle clicks are normal while the UI waits for
                # process reconciliation. Treat them as idempotent instead of
                # surfacing a conflict. The one meaningful transition is an
                # explicit Abort after Stop, which escalates SIGTERM to
                # SIGKILL and updates the durable requested action below.
                if not (kind == "abort" and requested_action == "stop"):
                    active_kind = requested_action if requested_action in {"stop", "abort"} else kind
                    active_command_id = _lifecycle_command_id(active_kind, epoch)
                    active_command = next(
                        (item for item in reversed(bus.commands()) if item.get("command_id") == active_command_id),
                        None,
                    )
                    receipt = bus.receipt_for(active_command_id)
                    active_signal = signal.SIGKILL.name if active_kind == "abort" else signal.SIGTERM.name
                    return {
                        "command_id": active_command_id,
                        "status": str((receipt or {}).get("status") or "accepted"),
                        "signal": str(((active_command or {}).get("payload") or {}).get("signal") or active_signal),
                        "idempotent": True,
                    }
            if not bool(current.get("alive")):
                raise ValueError("worker is no longer running")
            owner = bus.read_owner()
            if not owner:
                raise ValueError("run has no owner")
            pgid = int(owner.get("pgid") or owner.get("pid") or 0)
            if pgid <= 0:
                raise ValueError("run owner has no process group")
            try:
                command = bus.append(
                    kind,
                    {"signal": sig.name},
                    created_by="web",
                    expected_revision=bus.revision(),
                    command_id=command_id,
                    _return_replay=True,
                )
            except RevisionConflict:
                # Another supervisor won the race; return its command rather
                # than issuing a duplicate signal.
                command = next(
                    (item for item in reversed(bus.commands()) if item.get("command_id") == command_id),
                    None,
                )
                if command is None:
                    raise ValueError("could not persist lifecycle command") from None
                receipt = bus.receipt_for(command_id)
                return {
                    "command_id": command_id,
                    "status": str((receipt or {}).get("status") or "accepted"),
                    "signal": str((command.get("payload") or {}).get("signal") or sig.name),
                    "idempotent": True,
                }
            if command.get("_idempotent_replay"):
                receipt = bus.receipt_for(command_id)
                return {
                    "command_id": command_id,
                    "status": str((receipt or {}).get("status") or "accepted"),
                    "signal": str((command.get("payload") or {}).get("signal") or sig.name),
                    "idempotent": True,
                }
            now = time.time()
            previous_status = dict(current)

            def mark_stopping(previous_status: dict[str, Any]) -> dict[str, Any]:
                # A concurrent poll may have already observed the worker's
                # exit.  Preserve that terminal decision; otherwise persist
                # the operator intent together with ``stopping`` atomically.
                previous_lifecycle = canonical_lifecycle_status(previous_status.get("status"))
                if previous_lifecycle in TERMINAL_STATUSES:
                    return previous_status
                return {
                    **previous_status,
                    "status": "stopping",
                    "requested_action": kind,
                    "stop_requested_at": now if kind == "stop" else previous_status.get("stop_requested_at"),
                    "abort_requested_at": now if kind == "abort" else previous_status.get("abort_requested_at"),
                }

            intent_status = bus.update_status(mark_stopping)
            intent_lifecycle = canonical_lifecycle_status(intent_status.get("status"))
            intent_action = str(intent_status.get("requested_action") or "").strip().lower()
            if intent_lifecycle in TERMINAL_STATUSES or (intent_lifecycle == "stopping" and intent_action != kind):
                bus.receipt(command, "cancelled", message="run was already stopping or terminal")
                return {"command_id": command["command_id"], "status": "cancelled", "signal": sig.name, "idempotent": True}

            owner_pid = int(owner.get("pid") or pgid)
            if bool(owner.get("attached")) and owner_pid == os.getpid():
                # The embedded dashboard and Manager share this process.  An
                # OS signal here would kill the API thread and Manager before
                # either can flush a terminal report.  The hosting CLI watches
                # this durable intent and cancels its Manager task inside the
                # event loop, which also lets LocalEnvironment reap the active
                # agent process group.
                bus.receipt(command, "accepted", message="queued cooperative embedded cancellation")
                return {"command_id": command["command_id"], "status": "accepted", "signal": sig.name}
            try:
                if str(owner.get("signal_mode") or "pgid") == "pid":
                    os.kill(owner_pid, sig)
                else:
                    os.killpg(pgid, sig)
                _sweep_executor_user_after_exit(run_id, bus)
            except ProcessLookupError:
                # The signal raced with process exit.  Do not leave a durable
                # ``stopping`` state behind: reconcile from the final report,
                # or record a crash when the worker vanished without one.
                # The worker never ran its own cleanup, so its executor user
                # is swept here too; the outcome rides along in the status.
                report = _read_json(self._run_logs_dir(run_id) / "report.json")
                lifecycle, report_status = _terminal_status_for_exit(
                    report=report,
                    returncode=0 if report else 1,
                )
                reason = "worker is no longer running"
                reconciled = bus.update_status(
                    lambda value: {
                        **value,
                        "status": lifecycle,
                        "alive": False,
                        "finished_at": value.get("finished_at") or time.time(),
                        "report_status": report_status or None,
                        **({"failure_reason": reason} if lifecycle == "failed" else {}),
                    }
                )
                sweep = _sweep_executor_user_after_exit(run_id, bus)
                if lifecycle == "failed" and not report:
                    self._persist_failure_report(
                        run_id,
                        status=reconciled,
                        returncode=None,
                        reason=reason,
                        report=report,
                    )
                bus.receipt(
                    command,
                    "rejected",
                    message=reason if executor_cleanup_verified(bus.read_status()) else f"{reason}; executor cleanup not verified",
                    result={"status": lifecycle, "executor_sweep": sweep.get("state")},
                )
                raise ValueError("worker is no longer running") from None
            except PermissionError:
                # Permission failures mean the worker may still be active.  A
                # failed control request must therefore roll back only the
                # operator intent, preserving the pre-request active state.
                def restore_active(value: dict[str, Any]) -> dict[str, Any]:
                    restored = {**value}
                    previous_lifecycle = canonical_lifecycle_status(previous_status.get("status"), default="running")
                    if previous_lifecycle not in ACTIVE_STATUSES:
                        previous_lifecycle = "running"
                    restored["status"] = previous_lifecycle
                    restored["alive"] = bool(previous_status.get("alive", True))
                    restored.pop("requested_action", None)
                    restored.pop("stop_requested_at", None)
                    restored.pop("abort_requested_at", None)
                    restored["signal_error"] = "permission denied"
                    return restored

                bus.update_status(restore_active)
                bus.receipt(command, "failed", message="permission denied", result={"status": previous_status.get("status", "running")})
                raise ValueError("permission denied while signalling worker") from None
            bus.receipt(command, "accepted", message=f"sent {sig.name}")
            return {"command_id": command["command_id"], "status": "accepted", "signal": sig.name}

    def stop(self, run_id: str) -> dict[str, Any]:
        return self._signal(run_id, signal.SIGTERM, kind="stop")

    def abort(self, run_id: str) -> dict[str, Any]:
        return self._signal(run_id, signal.SIGKILL, kind="abort")

    def shutdown(self, *, grace_seconds: float = 5.0) -> None:
        """Stop workers launched by this supervisor before its API exits.

        Only entries with an in-memory ``Popen`` handle are owned by this
        process. Historical/adopted workers are deliberately excluded so one
        Web instance can never kill a task started by another instance merely
        because both can read the same runs directory.
        """

        # easybutt0n-515 slice B, correction 1: the terminal-group worker is
        # stopped FIRST and ALWAYS -- it is this supervisor's own thread, it
        # holds no process, and it must not outlive the supervisor.
        self._stop_group_worker()
        owned = {
            run_id: process
            for run_id, process in list(self._processes.items())
            if process.poll() is None
        }
        if not owned:
            return
        for run_id in owned:
            try:
                self.stop(run_id)
            except (OSError, RuntimeError, ValueError):
                # The worker may have exited between the ownership snapshot
                # and signal delivery. The poll/reconciliation below remains
                # the lifecycle authority.
                pass
        deadline = time.monotonic() + max(0.0, float(grace_seconds))
        while any(process.poll() is None for process in owned.values()) and time.monotonic() < deadline:
            time.sleep(0.05)
        for process in owned.values():
            if process.poll() is not None:
                continue
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                # These are still verified in-memory children; fall back to
                # Popen's direct signal when a platform denies killpg.
                try:
                    process.kill()
                except OSError:
                    pass
        settle_deadline = time.monotonic() + 1.0
        while any(process.poll() is None for process in owned.values()) and time.monotonic() < settle_deadline:
            time.sleep(0.02)
        for run_id in owned:
            try:
                self.status(run_id)
            except (OSError, RuntimeError, ValueError):
                pass

    def resume(
        self,
        run_id: str,
        *,
        mode: str = "continue",
        extra_rounds: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Restart an interrupted run.

        ``continue`` (the default) reopens the same run directory so the worker
        picks up its recorded rounds.  ``retry`` keeps the historical behaviour
        of starting a fresh run from the saved task and configuration.
        """

        if mode not in RESUME_MODES:
            raise ValueError("mode must be continue or retry")
        if extra_rounds is not None and (
            isinstance(extra_rounds, bool)
            or not isinstance(extra_rounds, int)
            or not 1 <= extra_rounds <= MAX_ROUNDS
        ):
            raise ValueError(f"extra_rounds must be an integer from 1 to {MAX_ROUNDS}")
        key = self._idempotency_key(idempotency_key)
        if not key:
            return self._resume_once(run_id, mode=mode, extra_rounds=extra_rounds)
        if mode == "continue":
            # An in-place resume reuses the run id, so there is no new
            # reservation to recover.  The epoch in the owner record already
            # makes a replayed request observable; guard it with the durable
            # idempotency file only to return the first result.
            path = self._idempotency_path("resume", key)
            request = {"run_id": run_id, "mode": mode, "extra_rounds": extra_rounds}
            fingerprint = hashlib.sha256(json.dumps(request, sort_keys=True).encode("utf-8")).hexdigest()
            with self._supervisor_locked():
                existing = self._read_idempotency(path)
                if existing:
                    if existing.get("fingerprint") != fingerprint:
                        raise IdempotencyConflict(
                            "Idempotency-Key was already used for a different resume request"
                        )
                    result = existing.get("result")
                    if isinstance(result, dict):
                        return {**result, "idempotent": True}
                created = self._resume_once(run_id, mode=mode, extra_rounds=extra_rounds)
                self._write_idempotency(
                    path,
                    {
                        "schema_version": 1,
                        "operation": "resume",
                        "key": key,
                        "fingerprint": fingerprint,
                        "run_id": run_id,
                        "state": "completed",
                        "result": created,
                        "created_at": time.time(),
                        "completed_at": time.time(),
                    },
                )
                return created
        # Keep the historical fingerprint for a plain retry so an Idempotency-Key
        # issued before this option existed still replays instead of conflicting.
        request: dict[str, Any] = {"run_id": run_id}
        if extra_rounds is not None:
            request["extra_rounds"] = extra_rounds
        fingerprint = hashlib.sha256(json.dumps(request, sort_keys=True).encode("utf-8")).hexdigest()
        path = self._idempotency_path("resume", key)
        with self._supervisor_locked():
            existing = self._read_idempotency(path)
            if existing:
                if existing.get("fingerprint") != fingerprint:
                    raise IdempotencyConflict("Idempotency-Key was already used for a different resume request")
                result = existing.get("result")
                if isinstance(result, dict):
                    return {**result, "idempotent": True}
            target_run_id = f"{run_id}-resume-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:6]}"
            if not existing and self._run_dir(target_run_id).exists():
                raise ValueError(f"run already exists: {target_run_id}") from None
            self._write_idempotency(
                path,
                {
                    "schema_version": 1,
                    "operation": "resume",
                    "key": key,
                    "fingerprint": fingerprint,
                    "run_id": target_run_id,
                    "state": "creating",
                    "created_at": time.time(),
                },
            )
            recovered = self._existing_run_result(
                target_run_id,
                expected_fingerprint=fingerprint,
            )
            if recovered is not None:
                completed = {
                    "schema_version": 1,
                    "operation": "resume",
                    "key": key,
                    "fingerprint": fingerprint,
                    "run_id": target_run_id,
                    "state": "completed",
                    "result": recovered,
                    "created_at": existing.get("created_at") or time.time(),
                    "completed_at": time.time(),
                }
                self._write_idempotency(path, completed)
                return {**recovered, "idempotent": True}
            created = self._resume_once(
                run_id,
                mode=mode,
                extra_rounds=extra_rounds,
                target_run_id=target_run_id,
                recover_reservation=bool(existing),
                idempotency_fingerprint=fingerprint,
            )
            self._write_idempotency(
                path,
                {
                    "schema_version": 1,
                    "operation": "resume",
                    "key": key,
                    "fingerprint": fingerprint,
                    "run_id": target_run_id,
                    "state": "completed",
                    "result": created,
                    "created_at": time.time(),
                    "completed_at": time.time(),
                },
            )
            return created

    def _queue_entry_role_profiles(self, run_id: str, owner: dict[str, Any]) -> dict[str, Any] | None:
        """The queue entry's per-role MCP profile pins for a record with none.

        easybutt0n-440 (PR 286 review, B-2).  Called by resume ONLY when the
        owner record names no profile anywhere (``_owner_has_no_profile``) --
        the pre-PR record of the review's g2, resumed from an entry that pins
        ``none`` and re-launched on the default with tools.  The record is
        read first; the entry is consulted second; the default is never the
        answer when the entry names a profile.

        The resolver (``queue_profile_resolver``, installed by the web API,
        which owns the queue store) returns ``{role: {"mcp_profile": <RAW>}}``
        for the entry the record came from (``queue_id`` / ``trio``), or None
        when the entry names none (an old entry, a null trio profile, no
        entry).  Every value it returns is a WRITTEN value and goes through
        the ONE parser (``mcp_profiles.parse_profile_value``) HERE, before
        anything is reserved: an unknown, padded, blank or wrongly typed name
        is refused with the parser's reason -- never the default.

        Returns the pins with the parsed (known) names, or None when the
        entry names none.  Raises ``ValueError`` on a refusal.
        """
        resolver = self._queue_profile_resolver
        if resolver is None:
            return None
        queue_id = str(owner.get("queue_id") or "")
        trio = str(owner.get("trio") or "")
        try:
            pins = resolver(owner)
        except ValueError as exc:
            # The resolver reads the entry's trio through the ONE parser too
            # (launcher ``_profile_set``); its refusal gets the same context.
            raise ValueError(
                f"refusing to resume run {run_id}: the owner record carries no mcp_profile "
                f"and queue entry {queue_id!r} (trio {trio!r}) names one that cannot be used -- "
                f"{exc}; never the default"
            ) from exc
        if not pins:
            return None
        from ..mcp_profiles import parse_profile_value

        resolved: dict[str, Any] = {}
        for role in sorted(pins):
            pin = pins[role]
            raw = pin.get("mcp_profile") if isinstance(pin, dict) else pin
            if raw is None:
                continue
            try:
                name = parse_profile_value(
                    role,
                    raw,
                    source=f"resume of run {run_id!r}: queue entry {queue_id!r} (trio {trio!r}) mcp_profile",
                )
            except ValueError as exc:
                raise ValueError(
                    f"refusing to resume run {run_id}: the owner record carries no mcp_profile "
                    f"and queue entry {queue_id!r} (trio {trio!r}) names one that cannot be used -- "
                    f"{exc}; never the default"
                ) from exc
            if name is not None:
                resolved[role] = {"mcp_profile": name}
        return resolved or None

    def _resume_once(
        self,
        run_id: str,
        *,
        mode: str = "continue",
        extra_rounds: int | None = None,
        target_run_id: str | None = None,
        recover_reservation: bool = False,
        idempotency_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        with self._lifecycle_lock:
            logs = self._run_logs_dir(run_id)
            run_dir = self._run_dir(run_id)
            rounds = safe_run_rounds(self.runs_root, run_dir, allow_missing=True)
            if rounds is None:
                raise ValueError("run rounds path is outside its run boundary")
            current = self._refresh(run_id)
            # easybutt0n-176 (decision C11 b): the in-place resume is a launch
            # transaction too, so it consults the SAME launch rule.  A run
            # whose previous launch is UNKNOWN (state "spawning", the launcher
            # gone) may or may not still have a worker; the resume refuses it
            # with the operator message and NEVER relaunches.  A run whose
            # previous launch produced NOTHING may be resumed: no worker
            # exists, so there is nothing to double up.
            resume_owner = self._bus(run_id).read_owner()
            if int(resume_owner.get("pid", 0) or 0) <= 0:
                decision, reason = decide_launch_state(
                    resume_owner,
                    current,
                    run_id=run_id,
                )
                if decision == LAUNCH_UNKNOWN:
                    raise ValueError(reason) from None
                if decision == LAUNCH_NOTHING_SPAWNED:
                    logger.warning(
                        "easybutt0n-176: run %s was reserved by a launcher that died "
                        "before spawning a worker; nothing was started, so the resume "
                        "may proceed",
                        run_id,
                    )
            if bool(current.get("alive")) or canonical_lifecycle_status(current.get("status")) in ACTIVE_STATUSES:
                raise ValueError("cannot resume an active run")
            if not is_terminal_status(current.get("status")):
                raise ValueError(f"run is not resumable from status {current.get('status') or 'unknown'}")
            # Migration/successor creation must wait until the predecessor run has
            # reached a terminal lifecycle status.  ``report.json`` is the audit
            # outcome and can be satisfied before the supervisor has observed the
            # process exit, so require the supervisor's own status decision too.
            supervisor_status = canonical_lifecycle_status(current.get("status"), default="unknown")
            report_status = canonical_lifecycle_status(
                (_read_json(logs / "report.json") or {}).get("status"), default=""
            )
            if supervisor_status not in TERMINAL_STATUSES:
                raise ValueError(
                    f"predecessor worker has not reached a terminal status: {supervisor_status}"
                )
            owner = self.owner(run_id)
            # Before anything is unparked or written: an unreadable choice
            # refuses the resume, it never becomes "continue" (easybutt0n-493).
            on_lost_executor = _owner_on_lost_executor(run_id, owner)
            report = _read_json(logs / "report.json")
            # The owner record is written before the worker starts and is
            # therefore the most reliable source even when a run is stopped
            # mid-round.
            task = str(owner.get("task") or report.get("task") or "")
            if not task:
                task = _saved_task_from_rounds(self.runs_root, run_id, first_line=False)
            if not task.strip():
                raise ValueError("cannot resume a run without a saved task")
            workspace = str(owner.get("workspace") or self.workspace_root)
            # easybutt0n-440 (PR 286 review, B-2): a record that names no
            # profile anywhere consults the queue entry it came from.  The
            # entry's profile, when it names one, is applied per role -- the
            # same per-role shape a queue launch hands ``create_run`` -- so the
            # reservation AND the worker argv carry it; an entry naming a
            # nonexistent profile refuses HERE, before any reservation, never
            # the default.  A record with no queue entry, or an entry that
            # names none, yields no pins and every path below is byte-identical
            # to before.
            entry_role_profiles = (
                self._queue_entry_role_profiles(run_id, owner) if _owner_has_no_profile(owner) else None
            )
            owner_role_configs = (
                owner.get("role_configs") if isinstance(owner.get("role_configs"), dict) else None
            )
            # Before continuing in place, validate the latest round checkpoint.
            # A missing or tampered checkpoint is a fail-closed condition: the
            # worker would otherwise rebuild its state from an untrusted ledger.
            if mode == "continue":
                self._validate_latest_round_checkpoint(run_id, run_dir)
                # easybutt0n-140: the terminal observation that made this run
                # resumable also PARKED its workspace (TASK 260). Continuing in
                # place without putting that state back starts the worker on an
                # empty base (run A, 20261227T201106Z_7880fdc9). Restore it, or
                # refuse the resume with a reason; never a silent start.
                prepared_owner, prepared_epoch = self._unpark_and_advance_resume(run_id)
                return self._continue_run_in_place(
                    run_id,
                    run_dir=run_dir,
                    owner=prepared_owner,
                    status=current,
                    task=task,
                    workspace=workspace,
                    extra_rounds=extra_rounds,
                    role_profiles=entry_role_profiles,
                    prepared_epoch=prepared_epoch,
                )
            # easybutt0n-493 slice C: ``retry`` is a NEW run in the same
            # workspace, so its worker never sees the old registry.  Ask here;
            # that the old worker is gone was decided above.
            doubt = successor_doubt(self.runs_root, run_id)
            if doubt:
                raise ValueError(doubt)
            created = self._create_run_once(
                task=task,
                agent=str(owner.get("agent") or "codex"),
                model=str(owner["model"]) if owner.get("model") else None,
                role_configs=_merge_queue_role_profiles(owner_role_configs, entry_role_profiles),
                # easybutt0n-440 (PR 286 review, B3): the run-level profile
                # recorded on the owner record reaches the new run exactly as
                # it reached the first one -- also when no per-role flag was
                # given.  Parsed by ``_normalise_role_configs`` like any
                # other value.
                mcp_profile=_owner_run_profile(owner),
                workspace=workspace,
                max_rounds=_resume_round_budget(owner, extra_rounds),
                prompt_language=(
                    str(owner.get("prompt_language"))
                    if owner.get("prompt_language") in {"en", "zh"}
                    else "en"
                ),
                run_id=target_run_id or f"{run_id}-resume-{uuid.uuid4().hex[:6]}",
                reasoning_effort=(
                    str(owner.get("reasoning_effort"))
                    if isinstance(owner.get("reasoning_effort"), str)
                    else None
                ),
                _recover_reservation=recover_reservation,
                _idempotency_fingerprint=idempotency_fingerprint,
                # Reporting slice B: a retried run keeps its queue provenance
                # (from the owner record) so its LLM request metadata stays
                # attributable to the same queue entry and trio.
                queue_id=(
                    str(owner.get("queue_id")) if owner.get("queue_id") else None
                ),
                trio=str(owner.get("trio")) if owner.get("trio") else None,
                on_lost_executor=on_lost_executor,
            )
            # ``retry`` deliberately starts a fresh run directory from the
            # saved task/config; it does not carry over round state.
            created_owner = {**created.get("owner", {}), "resumed_from": run_id, "resume_kind": "retry"}
            self._bus(created["id"]).write_owner(created_owner)
            created["owner"] = created_owner
            return created

    def _continue_run_in_place(
        self,
        run_id: str,
        *,
        run_dir: Path,
        owner: dict[str, Any],
        status: dict[str, Any],
        task: str,
        workspace: str,
        extra_rounds: int | None,
        role_profiles: dict[str, Any] | None = None,
        prepared_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Reopen a terminal run and continue its own round ledger.

        The worker rebuilds the Manager prompt from ``rounds.jsonl``, so the new
        process picks up the finished rounds instead of replanning from scratch.
        The run directory, logs, and control bus are reused; only the resume
        generation is incremented so lifecycle idempotency keys stay distinct.

        ``role_profiles`` (easybutt0n-440, PR 286 review, B-2) is the queue
        entry's per-role profile for a record that names none; applied onto
        the record's roles below so the normaliser, the worker argv and the
        reservation all carry it.  None -- a record with a profile, or an
        entry that names none -- leaves every byte as before.
        """

        if self.attached_only:
            raise ValueError("this API is attached to an existing worker and cannot resume runs")
        epoch = prepared_epoch
        if epoch is None:
            epoch = resume_epoch(owner) or resume_epoch(status)
            if epoch >= MAX_RESUME_EPOCH:
                raise ValueError("run has been resumed too many times")
            epoch += 1
        agent = str(owner.get("agent") or "codex")
        if agent not in _AGENT_CHOICES:
            raise ValueError(f"run cannot be continued: unknown agent {agent!r}")
        model = str(owner["model"]) if owner.get("model") else None
        role_configs = owner.get("role_configs") if isinstance(owner.get("role_configs"), dict) else None
        role_configs = _merge_queue_role_profiles(role_configs, role_profiles)
        reasoning_effort = (
            str(owner.get("reasoning_effort")) if isinstance(owner.get("reasoning_effort"), str) else None
        )
        reasoning_effort = normalise_reasoning_effort(reasoning_effort) or None
        # easybutt0n-440 (PR 286 review, B3): the run-level profile from the
        # owner record is re-applied here -- also when no per-role flag was
        # given -- so the continued run's worker argv carries it again.
        run_profile = _owner_run_profile(owner)
        resolved_role_configs = _normalise_role_configs(
            role_configs,
            agent=agent,
            model=model,
            reasoning_effort=reasoning_effort,
            mcp_profile=run_profile,
        )
        max_rounds = _resume_round_budget(owner, extra_rounds)
        workspace_path = self._resolve_workspace(workspace)
        # In-place resume reuses the same workspace; another launch cannot be
        # using it because the run is terminal. Still take a brief reservation
        # so the launcher does not race to create a successor in the same
        # directory before this resume transaction completes.
        with self.reserve_workspace(workspace_path):
            workspace_path.mkdir(parents=True, exist_ok=True)
            workspace_path = self._resolve_workspace(str(workspace_path))
            if (
                safe_run_logs(self.runs_root, run_dir, allow_missing=True) is None
                or safe_run_control(self.runs_root, run_dir, allow_missing=True) is None
            ):
                raise ValueError("run reservation path is outside its run boundary")
            self._run_logs_dir(run_id)
            task_path = run_dir / "tmp" / "task.md"
        self._write_task_file(task_path, task)
        bus = ControlBus(run_dir)
        command = self._worker_command(
            run_id=run_id,
            task=f"@{task_path}",
            agent=agent,
            model=model,
            role_configs=resolved_role_configs,
            workspace=str(workspace_path),
            max_rounds=max_rounds,
            prompt_language=(
                str(owner.get("prompt_language")) if owner.get("prompt_language") in {"en", "zh"} else "en"
            ),
            reasoning_effort=reasoning_effort,
            mcp_profile=run_profile,
            # Task 201: a resumed run keeps the mode the guard chose at its
            # original launch (carried in the owner record), so a later
            # reader can still tell whether the round-zero workspace was
            # relocated.
            workspace_base_mode=(
                str(owner.get("workspace_base_mode"))
                if owner.get("workspace_base_mode")
                else None
            ),
            # Reporting slice B: keep queue provenance across an in-place
            # continue, exactly like the workspace-base mode above.
            queue_id=str(owner.get("queue_id")) if owner.get("queue_id") else None,
            trio=str(owner.get("trio")) if owner.get("trio") else None,
            # easybutt0n-450: keep the attempt counter across an in-place
            # continue, exactly like the queue provenance above.
            attempt=self._owner_attempt(owner),
            on_lost_executor=_owner_on_lost_executor(run_id, owner),
            resume=True,
        )
        reservation = {
            **{key: value for key, value in owner.items() if key not in _RESUME_CLEARED_OWNER_KEYS},
            "run_id": run_id,
            "state": "creating",
            "supervisor_pid": os.getpid(),
            # easybutt0n-176: the in-place resume is a launch transaction too,
            # so it names its launcher the same way the create path does.
            "launcher_pid": os.getpid(),
            "launcher_start_identity": _pid_start_identity(os.getpid()),
            "started_at": time.time(),
            "task": task,
            "agent": agent,
            "model": model,
            "role_configs": resolved_role_configs,
            "max_rounds": max_rounds,
            "workspace": str(workspace_path),
            "resumed_from": run_id,
            "resume_kind": "continue",
            RESUME_EPOCH_KEY: epoch,
        }
        if reasoning_effort:
            reservation["reasoning_effort"] = reasoning_effort
        else:
            reservation.pop("reasoning_effort", None)
        bus.append(
            "resume",
            {"mode": "continue", "epoch": epoch, "max_rounds": max_rounds},
            created_by="web",
            command_id=f"resume@{epoch}",
        )
        return self._launch_worker(
            run_id=run_id,
            run_dir=run_dir,
            bus=bus,
            command=command,
            reservation=reservation,
            workspace_path=workspace_path,
            task=task,
        )

    def _validate_latest_round_checkpoint(self, run_id: str, run_dir: Path) -> None:
        """Load the latest round checkpoint and verify its fingerprint.

        The checkpoint is written by ``_record_round`` with a SHA-256 fingerprint
        over the canonical round record.  On resume/continuation we recompute the
        hash over the same canonical fields and fail closed if the file is missing,
        malformed, or tampered.
        """

        logs = self._run_logs_dir(run_id)
        role_dir = safe_run_role(self.runs_root, run_dir, allow_missing=True)
        if role_dir is None:
            raise ValueError("run role path is outside its run boundary")
        rounds_dir = role_dir / "rounds"
        if not rounds_dir.is_dir():
            # A run with no recorded rounds has nothing to validate; the worker
            # will start from the saved task.
            return
        candidates: list[tuple[int, Path]] = []
        try:
            for entry in rounds_dir.iterdir():
                if not entry.is_dir():
                    continue
                suffix = entry.name.removeprefix("round_")
                if suffix == entry.name or not suffix.isdecimal():
                    continue
                checkpoint_path = entry / "checkpoint.json"
                if checkpoint_path.is_file():
                    candidates.append((int(suffix), checkpoint_path))
        except OSError as exc:
            raise ValueError(f"cannot read rounds directory for checkpoint validation: {exc}") from exc
        if not candidates:
            return
        candidates.sort(key=lambda item: item[0])
        _, latest_path = candidates[-1]
        try:
            checkpoint = _read_json(latest_path)
        except (OSError, ValueError) as exc:
            raise ValueError(f"latest round checkpoint is unreadable: {exc}") from exc
        if not isinstance(checkpoint, dict):
            raise ValueError("latest round checkpoint is malformed")
        stored_fingerprint = str(checkpoint.get("fingerprint") or "")
        if not stored_fingerprint:
            raise ValueError("latest round checkpoint has no fingerprint")
        # Recompute the fingerprint over the canonical round record fields.
        canonical_record = {
            key: value
            for key, value in checkpoint.items()
            if key not in {"schema_version", "checkpoint_kind", "recorded_at", "fingerprint"}
        }
        canonical = json.dumps(
            canonical_record,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        computed = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if computed != stored_fingerprint:
            raise ValueError(
                "latest round checkpoint fingerprint mismatch: checkpoint may be tampered or torn"
            )

    def command_receipt(self, run_id: str, command_id: str) -> dict[str, Any] | None:
        return self._bus(run_id).receipt_for(command_id)


def executor_cleanup_verified(status: dict[str, Any]) -> bool:
    """True only when the executor-user sweep after a worker exit proved zero.

    Every other recorded state -- ``pending``, ``survivors``, ``unknown``,
    ``failed``, ``timeout``, ``unavailable``, ``not_configured`` -- or no
    record at all means the cleanup is not verified.
    """
    sweep = status.get("executor_sweep")
    return isinstance(sweep, dict) and sweep.get("state") == "clean"


def _sweep_executor_user_after_exit(run_id: str, bus: ControlBus, *, defer_record: bool = False) -> dict[str, Any]:
    """Sweep the executor user once a worker's disappearance is detected.

    A worker killed with SIGKILL cannot sweep for itself, a process its
    executor detached with ``setsid`` is outside the signalled group, and a
    worker that was already dead never ran its own cleanup.  The sweep waits
    until no worker holds the executor-user lock, so it never touches the
    executor of a worker that is still running.

    The outcome is recorded under ``executor_sweep`` in the run status rather
    than swallowed: ``pending`` until the sweep thread reports, then
    ``clean`` / ``survivors`` / ``unknown`` / ``failed`` / ``timeout`` /
    ``unavailable``; ``not_configured`` when there is no executor user to
    sweep; ``failed`` when the sweep could not even be started.  Only
    ``clean`` is a completed cleanup (:func:`executor_cleanup_verified`).
    A sweep already recorded for this run is not started again.

    The record is returned for the caller to fold into a status write it is
    about to make anyway; with ``defer_record`` the caller MUST write it
    (``_refresh`` folds it into its single terminal transition so a dead
    reconcile stays one durable write).  The sweep thread's own outcome is
    always written by ``record_outcome``.
    """
    recorded = bus.read_status().get("executor_sweep")
    if recorded is not None:
        return recorded

    def record_outcome(state: str, remaining: int | None = None) -> None:
        outcome: dict[str, Any] = {"state": state, "finished_at": time.time()}
        if remaining is not None:
            outcome["remaining"] = remaining
        if state == "survivors":
            logger.error(
                "executor sweep for run %s left %d process(es) of the executor user",
                run_id,
                remaining or 0,
            )
        elif state != "clean":
            logger.error("executor sweep for run %s ended %s (cleanup not verified)", run_id, state)
        bus.update_status(
            lambda value: {**value, "executor_sweep": {**value.get("executor_sweep", {}), **outcome}}
        )

    def write(record: dict[str, Any]) -> None:
        bus.update_status(lambda value: {**value, "executor_sweep": record})

    # ``pending`` goes down first so a sweep whose thread reports before this
    # function returns never has its outcome overwritten by a later write.
    record: dict[str, Any] = {"state": "pending", "started_at": time.time()}
    if not defer_record:
        write(record)
    try:
        from ..role_isolation import sweep_after_worker_exit

        thread = sweep_after_worker_exit(on_result=record_outcome)
    except Exception as exc:  # noqa: BLE001 - recorded, not raised into lifecycle reconciliation
        logger.error("executor sweep for run %s could not be started: %s", run_id, type(exc).__name__)
        record = {"state": "failed", "error": type(exc).__name__, "started_at": time.time()}
    else:
        if thread is None:
            record = {"state": "not_configured", "started_at": time.time()}
    if not defer_record and record["state"] != "pending":
        write(record)
    return record
