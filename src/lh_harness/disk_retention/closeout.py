"""Workspace removal at run close-out (easybutt0n-17 PoC).

One terminal run closes out its own workspace: the supervisor's single
terminal-observation seam calls :func:`closeout_workspace` once, after the
terminal status and the final report are already written, and only when
``LH_WORKSPACE_CLOSEOUT`` is set.  This module is a PoC — it is OFF by
default (``off | dry-run | on``), never raises into the run lifecycle, and
reuses existing retention seams rather than adding a second scheduler:

- The git probes (is-a-repo, clean porcelain, no unpushed commits) reuse
  :func:`lh_harness.disk_retention.workspaces.inspect_clone_git_state` —
  the same deny-by-default guard the launcher sweep already trusts
  (``workspaces.py:539``).
- The retained-workspace expiry pass runs only off the same trigger seam
  (a run's close-out) and mirrors the existing launcher sweep's guards and
  deletion call (``launcher.py:1766``, ``workspaces.py:722``).  No new
  scheduler, thread, timer or daemon is created.

Delete — never keep-quiet — requires ALL of:

1. the run status is terminal (caller-checked, re-checked here);
2. the workspace is a git repository;
3. ``git status --porcelain`` is empty (via the proven guard above);
4. no local commit is missing from every remote ref
   (``git log --branches --not --remotes`` prints nothing — the guard's
   unpushed-count probe);
5. the resolved real path is strictly inside the configured work root
   (default ``/home/harness/work``), is not the work root itself and is
   not a symlink;
6. no other pending or launched queue entry names the same workspace
   (enforced by the shared-workspace check on refs collected by the
   caller).

Anything else KEPT gets a reason: ``dirty`` / ``unpushed`` /
``not-a-repo`` / ``failed-run`` / ``shared`` / ``non-terminal`` /
``outside-root`` / ``symlink`` / ``self`` / ``error``.

A small marker file is written inside the workspace at close-out so a
later close-out on this node can expire kept workspaces older than the
retention window (default 7 days) — except a workspace whose marker says
``unpushed``, which is never auto-removed, only listed in the log.

The per-run closeout object (``action``, ``reason``, ``bytes``) is
written into the run's own owner record by the service seam, so it shows
in the run snapshot.
"""

from __future__ import annotations

import json
import logging
import os
import stat as stat_module
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..supervisor.lifecycle import TERMINAL_STATUSES, canonical_lifecycle_status
from .workspaces import (
    _dir_size_bytes,
    _run_git,
    collect_workspace_refs,
    human_size,
    inspect_clone_git_state,
)

logger = logging.getLogger(__name__)

# The one setting that opens the close-out path.  ``off`` (default) means
# the function returns immediately without touching anything; ``dry-run``
# logs exactly what it would delete and deletes nothing; ``on`` deletes.
SETTING_WORKSPACE_CLOSEOUT = "LH_WORKSPACE_CLOSEOUT"

# Marker file written inside the workspace at close-out, so the next
# close-out on this node can expire kept workspaces older than the window.
CLOSEOUT_MARKER = ".lh-closeout.json"

# Kept workspaces older than this (by the marker, not the dir mtime) are
# eligible for removal by a later close-out pass on the same node.
DEFAULT_RETENTION_DAYS = 7

# Reasons a workspace is kept rather than removed.  These exact tokens are
# the per-run closeout record's ``reason`` field and the dry-run listing.
REASON_UNPUSHED = "unpushed"
REASON_DIRTY = "dirty"
REASON_NOT_A_REPO = "not-a-repo"
REASON_FAILED_RUN = "failed-run"
REASON_SHARED = "shared"
REASON_NON_TERMINAL = "non-terminal"
REASON_OUTSIDE_ROOT = "outside-root"
REASON_SELF_ROOT = "self-root"
REASON_SYMLINK = "symlink"
REASON_ERROR = "error"

_ACTION_DELETED = "deleted"
_ACTION_KEPT = "kept"
_ACTION_WOULD_DELETE = "would-delete"
_ACTION_DISABLED = "disabled"

_NON_TERMINAL_QUEUE = frozenset({"pending", "launched", "blocked"})


@dataclass(frozen=True)
class CloseoutConfig:
    """Resolved close-out settings with no I/O."""

    mode: str = "off"  # off | dry-run | on (anything unrecognised is off)
    retention_days: int = DEFAULT_RETENTION_DAYS

    @property
    def enabled(self) -> bool:
        return self.mode in ("dry-run", "on")

    @property
    def dry_run(self) -> bool:
        return self.mode != "on"


def _coerce_mode(value: Any) -> str:
    if value is None:
        return "off"
    text = str(value).strip().lower()
    if text not in ("off", "dry-run", "on"):
        if text:
            logger.warning("workspace closeout: ignoring unrecognised mode %r; using off", value)
        return "off"
    return text


def closeout_config_from_values(values: Mapping[str, Any] | None) -> CloseoutConfig:
    """Build a config from a name→string map (the settings-DB ``values()`` output)."""

    values = values or {}
    return CloseoutConfig(
        mode=_coerce_mode(values.get(SETTING_WORKSPACE_CLOSEOUT)),
        retention_days=_coerce_int(values.get(f"{SETTING_WORKSPACE_CLOSEOUT}_RETENTION_DAYS"), DEFAULT_RETENTION_DAYS),
    )


def _coerce_int(value: Any, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        logger.warning("workspace closeout: ignoring non-integer value %r; using %d", value, default)
        return default


def closeout_config_from_runtime(runtime: Any) -> CloseoutConfig:
    """Build a config from a live ``SettingsRuntime`` (or anything quacking like one)."""

    store = getattr(runtime, "store", None)
    if store is None:
        return CloseoutConfig()
    try:
        values = store.values()
    except Exception:  # noqa: BLE001 - a broken store must yield the OFF default
        logger.warning("workspace closeout: settings store unreadable; using defaults")
        return CloseoutConfig()
    return closeout_config_from_values(values)


@dataclass(frozen=True)
class CloseoutResult:
    """One close-out decision, recorded per run.

    ``action`` is ``deleted`` / ``kept`` / ``would-delete`` / ``disabled``;
    ``reason`` is one of the ``REASON_*`` tokens (empty on a delete);
    ``bytes`` is the workspace size measured before any deletion.
    """

    action: str
    reason: str = ""
    bytes: int = 0
    workspace: str = ""
    retention_expire: int = 0  # workspaces the retention pass removed

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "reason": self.reason,
            "bytes": self.bytes,
            "workspace": self.workspace,
            "retention_expire": self.retention_expire,
        }


def _resolved_containment_strict(candidate: Path, root: Path) -> tuple[bool, str]:
    """True + "" only when the resolved candidate is strictly inside the resolved root.

    Rejects the root itself and anything outside it; the caller's symlink
    check runs on the lexical path before this is trusted.
    """

    try:
        resolved = Path(os.path.realpath(str(candidate)))
        root_resolved = Path(os.path.realpath(str(root)))
    except (OSError, TypeError, ValueError):
        return False, REASON_ERROR
    if resolved == root_resolved:
        return False, REASON_SELF_ROOT
    if root_resolved not in resolved.parents:
        return False, REASON_OUTSIDE_ROOT
    return True, ""


def _first_symlink_component(candidate: Path, root: Path, root_resolved: Path) -> Path | None:
    """The first component from ``root`` down to ``candidate`` that is a symlink."""

    try:
        parts = candidate.absolute().relative_to(root.absolute()).parts
    except ValueError:
        return candidate
    current = root_resolved
    for part in parts:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return None
        except OSError:
            return current
        if stat_module.S_ISLNK(st.st_mode):
            return current
    return None


def _has_pending_or_launched_queue_ref(candidate: Path, queue_entries: Iterable[Any] | None) -> bool:
    """True when any non-terminal queue entry names ``candidate`` (normed compare)."""

    refs = collect_workspace_refs(None, queue_entries)
    key = os.path.normpath(str(candidate))
    ref = refs.get(key) or refs.get(os.path.normpath(os.path.realpath(str(candidate))))
    if ref is None:
        return False
    for tagged in ref.states:
        _, _, status = tagged.partition(":")
        if status.strip().lower() not in ("done", "failed"):
            return True
    return False


def _classify_git_reason(ws: Path) -> tuple[str, str]:
    """Map the shared dirty-guard verdict to this PoC's keep-reason tokens.

    Returns ``(reason, detail)``; ``reason`` is empty when the guard proves
    the clone clean and pushed (the only case the close-out may delete).
    ``not-a-repo`` / ``failed-run`` / ``dirty`` / ``unpushed`` are separated
    out so the per-run record reads in the task's vocabulary while the git
    probes themselves stay the proven ones.
    """

    try:
        is_repo = (ws / ".git").exists()
    except OSError as exc:
        return REASON_ERROR, f".git check failed: {exc}"
    if not is_repo:
        return REASON_NOT_A_REPO, "workspace is not a git repository"

    # Dirty content is the primary keep-reason: uncommitted work (tracked,
    # untracked or ignored) means the workspace is dirty even when it also
    # has unpushed commits.  Only a clean tree can move on to the unpushed /
    # upstream checks, so the reason tokens stay distinct.  ``rev-parse``
    # fails on a fresh repo with no HEAD, so that outcome reads as dirty,
    # not as an error.
    try:
        status = _run_git(ws, "status", "--porcelain", "--ignored=matching")
    except Exception as exc:  # noqa: BLE001
        return REASON_ERROR, f"git status probe failed: {exc}"
    if status.returncode != 0:
        return REASON_ERROR, f"git status exited {status.returncode}: {status.stderr.strip()[:200]}"
    dirty_lines = [line for line in status.stdout.splitlines() if line.strip()]
    if dirty_lines:
        return REASON_DIRTY, "uncommitted changes (tracked, untracked or ignored)"

    state = inspect_clone_git_state(ws)
    if state.disposable:
        return "", ""
    detail = state.detail or "git guard kept the clone"
    if "not on any remote branch" in detail or "no upstream" in detail:
        return REASON_UNPUSHED, detail
    if "not a git repository" in detail:
        return REASON_NOT_A_REPO, detail
    return REASON_DIRTY, detail


def _write_marker(ws: Path, reason: str, now: float) -> None:
    """Write the close-out marker inside ``ws``; a marker write failure is logged, never raised.

    The marker is what makes a kept workspace removable *later*: it carries
    the close-out time and the keep reason so a subsequent close-out pass on
    this node can expire it past the retention window — unless the reason is
    ``unpushed``, in which case the workspace is never auto-removed.
    """

    marker = ws / CLOSEOUT_MARKER
    payload = {
        "closed_at": now,
        "reason": reason,
        "pid": os.getpid(),
    }
    try:
        tmp = marker.with_name(marker.name + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, marker)
    except OSError as exc:
        logger.warning("workspace closeout: marker write failed for %s: %s", ws, exc)


def _read_marker(ws: Path) -> dict[str, Any] | None:
    try:
        text = (ws / CLOSEOUT_MARKER).read_text(encoding="utf-8")
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _sweep_expired_markers(
    work_root: Path,
    *,
    queue_entries: Iterable[Any] | None,
    config: CloseoutConfig,
    now: float,
) -> int:
    """Remove kept workspaces whose marker is older than the retention window.

    Runs on any close-out when the mode is not off — in ``dry-run`` it only
    logs what it would remove.  A workspace whose marker says ``unpushed`` is
    never removed here, only listed in the log.  Every expired candidate
    re-passes the same path guards as a fresh close-out (strictly inside the
    resolved root, no symlink component, not named by another live entry)
    before the single deletion call mirrors ``workspaces._delete_workspace``.

    Trigger seam ONLY: this pass runs because a run just closed out — the
    same terminal observation that drives parking — exactly like the
    launcher's existing terminal-workspace sweep runs at the end of its
    scheduling pass (``launcher.py:1766``).  No new scheduler, thread, timer
    or daemon is created.
    """

    retention_seconds = float(config.retention_days) * 86400.0
    root_real = Path(os.path.realpath(str(work_root)))
    expired: list[Path] = []
    unpushed_listed: list[Path] = []
    try:
        children = sorted(work_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return 0
    for child in children:
        try:
            if not child.is_dir() or child.is_symlink():
                continue
        except OSError:
            continue
        marker = _read_marker(child)
        if marker is None:
            continue
        reason = str(marker.get("reason") or "")
        try:
            closed_at = float(marker.get("closed_at") or 0.0)
        except (TypeError, ValueError):
            continue
        if reason == REASON_UNPUSHED:
            unpushed_listed.append(child)
            continue
        if closed_at > 0 and (now - closed_at) > retention_seconds:
            expired.append(child)
    if unpushed_listed:
        logger.info(
            "workspace closeout retention: %d workspace(s) kept forever (unpushed): %s",
            len(unpushed_listed),
            [str(p) for p in unpushed_listed],
        )
    if not expired:
        return 0
    logger.info(
        "workspace closeout retention: %d workspace(s) past the %d-day window (mode=%s): %s",
        len(expired),
        config.retention_days,
        config.mode,
        [str(p) for p in expired],
    )
    if config.dry_run:
        return 0
    removed = 0
    for child in expired:
        contained, _ = _resolved_containment_strict(child, work_root)
        if not contained or _first_symlink_component(child, work_root, root_real) is not None:
            logger.warning("workspace closeout retention: refusing path-escape candidate %s", child)
            continue
        if _has_pending_or_launched_queue_ref(child, queue_entries):
            logger.info("workspace closeout retention: %s kept (shared with a live entry)", child)
            continue
        try:
            _delete_workspace(child)
        except OSError as exc:
            logger.warning("workspace closeout retention: failed to remove %s: %s", child, exc)
            continue
        removed += 1
    return removed


def closeout_workspace(
    run_id: str,
    workspace: str | Path | None,
    *,
    run_status: Mapping[str, Any],
    work_root: str | Path | None,
    queue_entries: Iterable[Any] | None = None,
    config: CloseoutConfig | None = None,
    now: float | None = None,
) -> CloseoutResult:
    """Close out the run's workspace once, at run close-out.

    Called from the supervisor's single terminal-observation seam, strictly
    AFTER the terminal status and the final report are written.  Never raises:
    every unexpected failure is caught as ``(REASON_ERROR)`` so the run
    lifecycle is unchanged.  ``run_status`` must already be terminal; the
    caller checks and this function re-checks, both before doing anything.
    """

    cfg = config if config is not None else CloseoutConfig()
    now_ts = float(now) if now is not None else time.time()

    lifecycle = canonical_lifecycle_status(run_status.get("status"), default="")
    if not lifecycle or lifecycle not in TERMINAL_STATUSES:
        return CloseoutResult(action=_ACTION_KEPT, reason=REASON_NON_TERMINAL)
    if not cfg.enabled:
        return CloseoutResult(action=_ACTION_DISABLED, reason="closeout setting off")
    if not workspace:
        return CloseoutResult(action=_ACTION_KEPT, reason=REASON_NOT_A_REPO, workspace="")
    if not work_root:
        return CloseoutResult(action=_ACTION_KEPT, reason=REASON_ERROR, workspace=str(workspace))

    root = Path(work_root).expanduser()
    ws = Path(str(workspace)).expanduser()
    result = _decide_and_maybe_delete(
        run_id,
        ws,
        root=root,
        run_status=run_status,
        queue_entries=queue_entries,
        cfg=cfg,
        now=now_ts,
    )
    if cfg.enabled:
        try:
            result = CloseoutResult(
                action=result.action,
                reason=result.reason,
                bytes=result.bytes,
                workspace=result.workspace,
                retention_expire=_sweep_expired_markers(root, queue_entries=queue_entries, config=cfg, now=now_ts),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("workspace closeout: retention sweep failed; continuing: %s", exc)
    return result


def _decide_and_maybe_delete(
    run_id: str,
    ws: Path,
    *,
    root: Path,
    run_status: Mapping[str, Any],
    queue_entries: Iterable[Any] | None,
    cfg: CloseoutConfig,
    now: float,
) -> CloseoutResult:
    """Apply the five keep/delete preconditions, then the mode gate."""

    ws_real = Path(os.path.realpath(str(ws)))
    root_real = Path(os.path.realpath(str(root)))

    # 5a/5b/5c: path escapes first — the work root itself, anything outside
    # the resolved root, or a symlinked workspace is never deleted.  Strict
    # containment runs before the symlink walk because a symlinked *leaf*
    # inside the root is a symlink keep, while a path that resolves outside
    # the root is an outside-root keep (not a symlink problem).
    if not ws_real.exists() and not ws.exists():
        return CloseoutResult(action=_ACTION_KEPT, reason=REASON_NOT_A_REPO, workspace=str(ws))
    contained, why = _resolved_containment_strict(ws, root)
    if not contained:
        return CloseoutResult(action=_ACTION_KEPT, reason=why, workspace=str(ws))
    link = _first_symlink_component(ws, root, root_real)
    if link is not None:
        return CloseoutResult(action=_ACTION_KEPT, reason=REASON_SYMLINK, workspace=str(ws))

    # Failed runs keep their workspace for the audit (removed only after
    # retention), not at close-out.
    lifecycle = canonical_lifecycle_status(run_status.get("status"), default="")
    if lifecycle != "completed":
        _write_marker(ws, REASON_FAILED_RUN, now)
        return CloseoutResult(
            action=_ACTION_KEPT,
            reason=REASON_FAILED_RUN,
            bytes=_dir_size_bytes(ws),
            workspace=str(ws),
        )

    # 6: a pending or launched queue entry naming this workspace keeps it.
    if _has_pending_or_launched_queue_ref(ws, queue_entries):
        _write_marker(ws, REASON_SHARED, now)
        return CloseoutResult(
            action=_ACTION_KEPT,
            reason=REASON_SHARED,
            bytes=_dir_size_bytes(ws),
            workspace=str(ws),
        )

    # 2/3/4: the proven git guard.
    reason, detail = _classify_git_reason(ws)
    if reason:
        _write_marker(ws, reason, now)
        logger.info("workspace closeout: run %s kept (%s): %s", run_id, reason, detail)
        return CloseoutResult(
            action=_ACTION_KEPT,
            reason=reason,
            bytes=_dir_size_bytes(ws),
            workspace=str(ws),
        )

    size = _dir_size_bytes(ws)
    if cfg.dry_run:
        logger.info(
            "workspace closeout [dry-run]: would delete %s (%s) for terminal run %s",
            ws,
            human_size(size),
            run_id,
        )
        return CloseoutResult(action=_ACTION_WOULD_DELETE, bytes=size, workspace=str(ws))

    try:
        _delete_workspace(ws)
    except OSError as exc:
        logger.warning("workspace closeout: delete failed for %s: %s", ws, exc)
        _write_marker(ws, REASON_ERROR, now)
        return CloseoutResult(action=_ACTION_KEPT, reason=REASON_ERROR, bytes=size, workspace=str(ws))
    logger.info("workspace closeout: deleted %s (%s) for terminal run %s", ws, human_size(size), run_id)
    return CloseoutResult(action=_ACTION_DELETED, bytes=size, workspace=str(ws))


def _delete_workspace(ws: Path) -> None:
    """Remove the workspace tree; the single deletion call in this module.

    Mirrors ``disk_retention.workspaces._delete_workspace`` — the symlink
    attack resistance of ``shutil.rmtree`` on platforms that support it —
    reached only after every keep precondition above has been denied and the
    mode gate has passed.
    """

    import shutil

    shutil.rmtree(ws, ignore_errors=False)


__all__ = [
    "CLOSEOUT_MARKER",
    "DEFAULT_RETENTION_DAYS",
    "REASON_DIRTY",
    "REASON_ERROR",
    "REASON_FAILED_RUN",
    "REASON_NON_TERMINAL",
    "REASON_NOT_A_REPO",
    "REASON_OUTSIDE_ROOT",
    "REASON_SELF_ROOT",
    "REASON_SHARED",
    "REASON_SYMLINK",
    "REASON_UNPUSHED",
    "SETTING_WORKSPACE_CLOSEOUT",
    "CloseoutConfig",
    "CloseoutResult",
    "closeout_config_from_runtime",
    "closeout_config_from_values",
    "closeout_workspace",
]
