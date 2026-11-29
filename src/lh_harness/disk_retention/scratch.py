"""Run-scratch ``/tmp`` cleanup at a run's terminal state (CT110 part B).

CT110's rootfs filled to 90 % three times in 24 h with the same root cause:
harness run scratch under ``/tmp`` was never cleaned by its owner (33 GB,
7,474 entries in about a day).  Part A of the plan is a daily mop; this
module is part B, the root-cause fix: the harness that creates a run's
scratch directory removes it once the run is terminal.

The rules, same family as the terminal-run clone-workspace retention in
``workspaces.py`` (LHH#222-224):

* **Owned paths only.**  A run's scratch directory is the one the harness
  recorded for it at launch (``scratch_dir`` in the run's owner record),
  always ``<scratch_root>/<run_id>``.  Nothing here globs, lists or scans
  the temp directory: a path is a candidate only because the run record
  names it, and it is acted on only while it sits inside the configured
  scratch root.  Every other entry under ``/tmp`` is invisible to this
  module.
* **Opt-in, default OFF.**  ``LH_HARNESS_DISK_SCRATCH_CLEANUP_ENABLED``
  defaults to ``false`` and only an explicit truthy spelling turns it on.
  With the flag off no entry point reaches a deletion call.
* **Dry-run first.**  ``LH_HARNESS_DISK_SCRATCH_CLEANUP_DRY_RUN`` defaults
  to ``true``: the candidate set is computed and one ``INFO`` line per
  candidate names the path that *would* be removed; nothing is removed.
* **Live runs are never touched.**  Removal requires the run's durable
  lifecycle to be TERMINAL *and* a ``finished_at`` older than the grace
  window (``LH_HARNESS_DISK_SCRATCH_GRACE_HOURS``, default 4 h, so an
  audit can still read the scratch right after a run ends).
* **Symlinks are never followed.**  The recorded path is ``lstat``-ed: a
  scratch directory that is itself a symlink is skipped with a warning
  (it could point anywhere).  The tree is removed with ``rmtree`` on an
  ``lstat``-opened descriptor, which unlinks nested symlinks without
  descending into their targets.

Entry points:

* :func:`cleanup_run_scratch` — one run, called from the supervisor's
  terminal gate (``_maybe_park_terminal_workspace``) so it fires on the
  same poll that observes the terminal lifecycle.
* :func:`sweep_orphan_scratch` — the start-up sweep over the run records
  (not the temp directory), for terminal runs whose grace has lapsed
  without a terminal observation.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .config import DEFAULT_CONFIG, DiskRetentionConfig
from ..supervisor.lifecycle import TERMINAL_STATUSES, canonical_lifecycle_status

logger = logging.getLogger(__name__)

# Report states.
STATE_DISABLED = "disabled"
STATE_NO_SCRATCH_DIR = "no_scratch_dir"
STATE_KEPT_LIVE = "kept_live"
STATE_DEFERRED_GRACE = "deferred_grace"
STATE_SKIPPED_SYMLINK = "skipped_symlink"
STATE_OUTSIDE_ROOT = "outside_root"
STATE_WOULD_REMOVE = "would_remove"
STATE_REMOVED = "removed"
STATE_ERROR = "error"

DEFAULT_SCRATCH_CLEANUP_ENABLED = False
DEFAULT_SCRATCH_CLEANUP_DRY_RUN = True
DEFAULT_SCRATCH_GRACE_HOURS = 4


@dataclass
class ScratchCleanupReport:
    """What one run's scratch cleanup decided and did.

    ``state`` is one of the ``STATE_*`` constants; ``reason`` is a short
    human-readable explanation suitable for a log line.
    """

    run_id: str
    state: str
    reason: str = ""
    scratch_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "state": self.state, "reason": self.reason, "scratch_dir": self.scratch_dir}


def _validate_run_id(run_id: str) -> str:
    """Accept only the harness's run-id shape so a record cannot escape the root."""

    text = str(run_id or "").strip()
    if not text or "/" in text or "\\" in text or text in {".", ".."} or text.startswith("."):
        raise ValueError(f"invalid run id: {run_id!r}")
    return text


def scratch_dir_for(scratch_root: str | Path | None, run_id: str) -> Path:
    """The scratch directory the harness owns for ``run_id``: ``<root>/<run_id>``."""

    if not scratch_root:
        raise ValueError("scratch root is not configured")
    return Path(scratch_root) / _validate_run_id(run_id)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _recorded_scratch_dir(owner: Mapping[str, Any]) -> str:
    return str(owner.get("scratch_dir") or "").strip()


def _is_within_root(path: Path, root: Path) -> bool:
    """Containment check on the *literal* path (no symlink resolution).

    The check uses the normalised text of both paths, so a recorded path
    like ``/tmp/root/../elsewhere/x`` is refused rather than resolved into
    something that merely looks contained.
    """

    try:
        path_abs = Path(os.path.normpath(str(path))).absolute()
        root_abs = Path(os.path.normpath(str(root))).absolute()
    except (TypeError, ValueError):
        return False
    return path_abs != root_abs and root_abs in path_abs.parents


def _terminal_and_expired(status: Mapping[str, Any], grace_seconds: float, now: float) -> tuple[bool, bool, float | None]:
    lifecycle = canonical_lifecycle_status(status.get("status"), default="")
    terminal = bool(lifecycle) and lifecycle in TERMINAL_STATUSES
    finished_at = status.get("finished_at")
    try:
        finished_ts = float(finished_at) if finished_at is not None else None
    except (TypeError, ValueError):
        finished_ts = None
    if not terminal:
        return False, False, finished_ts
    # A terminal run without a usable finished_at is never expired: the
    # grace cannot be measured, so the safe direction is to keep it.
    if finished_ts is None or finished_ts > now:
        return True, False, finished_ts
    return True, (now - finished_ts) >= grace_seconds, finished_ts


def _would_remove(run_id: str, scratch_dir: Path) -> None:
    logger.info("run-scratch cleanup: would remove %s for run %s (dry-run)", scratch_dir, run_id)


def _remove_scratch_tree(scratch_dir: Path) -> None:
    """Remove the scratch tree without following links out of it.

    ``shutil.rmtree`` is symlink-attack resistant on Linux: it opens each
    directory with ``O_NOFOLLOW`` relative to a directory ``fd`` and unlinks
    a nested symlink as a link, never descending into its target.  The top
    path itself was already ``lstat``-checked by the caller.
    """

    shutil.rmtree(scratch_dir, ignore_errors=False)


def cleanup_run_scratch(
    run_id: str,
    *,
    runs_root: str | Path,
    scratch_root: str | Path | None,
    config: DiskRetentionConfig | None = None,
    now: float | None = None,
) -> ScratchCleanupReport:
    """Decide and (if enabled, live and past grace) remove ``run_id``'s scratch.

    The decision inputs are the run's own durable records under
    ``runs_root/<run_id>/control/``: ``status.json`` for the lifecycle and
    ``finished_at``, ``owner.json`` for the recorded ``scratch_dir``.  This
    function never enumerates the scratch root or the temp directory.
    """

    cfg = config or DEFAULT_CONFIG
    now_ts = float(now) if now is not None else time.time()
    run_id = _validate_run_id(run_id)
    if not cfg.scratch_cleanup_enabled:
        return ScratchCleanupReport(run_id, STATE_DISABLED, "scratch cleanup is not enabled")
    if not scratch_root:
        return ScratchCleanupReport(run_id, STATE_DISABLED, "scratch root is not configured")
    root = Path(scratch_root)
    run_dir = Path(runs_root) / run_id
    status = _read_json(run_dir / "control" / "status.json")
    owner = _read_json(run_dir / "control" / "owner.json")

    recorded = _recorded_scratch_dir(owner)
    if not recorded:
        return ScratchCleanupReport(run_id, STATE_NO_SCRATCH_DIR, "run recorded no scratch directory")

    # Containment is checked against the recorded path's text before any
    # filesystem lookup, so a path that merely normalises into the root is
    # still refused and nothing outside the root is ever stat-ed.
    scratch_dir = Path(recorded)
    if not _is_within_root(scratch_dir, root):
        logger.warning("run-scratch cleanup: %s for run %s is outside the scratch root %s; refusing", scratch_dir, run_id, root)
        return ScratchCleanupReport(run_id, STATE_OUTSIDE_ROOT, "recorded scratch dir is outside the scratch root", str(scratch_dir))

    terminal, expired, finished_ts = _terminal_and_expired(status, cfg.scratch_grace_hours * 3600.0, now_ts)
    if not terminal:
        return ScratchCleanupReport(run_id, STATE_KEPT_LIVE, "run is not terminal", str(scratch_dir))
    if not expired:
        logger.info(
            "run-scratch cleanup: %s for run %s is inside the grace window (%.1f h of %d h); deferred",
            scratch_dir,
            run_id,
            (now_ts - finished_ts) / 3600.0 if finished_ts is not None else 0.0,
            cfg.scratch_grace_hours,
        )
        return ScratchCleanupReport(run_id, STATE_DEFERRED_GRACE, "terminal but inside the grace window", str(scratch_dir))

    try:
        st = os.lstat(scratch_dir)
    except FileNotFoundError:
        return ScratchCleanupReport(run_id, STATE_NO_SCRATCH_DIR, "scratch directory is already gone", str(scratch_dir))
    except OSError as exc:
        logger.warning("run-scratch cleanup: cannot stat %s for run %s: %s", scratch_dir, run_id, exc)
        return ScratchCleanupReport(run_id, STATE_ERROR, f"cannot stat scratch dir: {exc}", str(scratch_dir))
    if stat.S_ISLNK(st.st_mode):
        logger.warning("run-scratch cleanup: %s for run %s is a symlink; skipping", scratch_dir, run_id)
        return ScratchCleanupReport(run_id, STATE_SKIPPED_SYMLINK, "scratch dir is a symlink; not followed", str(scratch_dir))
    if not stat.S_ISDIR(st.st_mode):
        return ScratchCleanupReport(run_id, STATE_ERROR, "scratch dir is not a directory", str(scratch_dir))

    if cfg.scratch_cleanup_dry_run:
        _would_remove(run_id, scratch_dir)
        return ScratchCleanupReport(run_id, STATE_WOULD_REMOVE, "dry-run: nothing removed", str(scratch_dir))

    try:
        _remove_scratch_tree(scratch_dir)
    except OSError as exc:
        logger.warning("run-scratch cleanup: failed to remove %s for run %s: %s", scratch_dir, run_id, exc)
        return ScratchCleanupReport(run_id, STATE_ERROR, f"failed to remove scratch dir: {exc}", str(scratch_dir))
    logger.info("run-scratch cleanup: removed %s for run %s", scratch_dir, run_id)
    return ScratchCleanupReport(run_id, STATE_REMOVED, "removed", str(scratch_dir))


def sweep_orphan_scratch(
    *,
    runs_root: str | Path,
    scratch_root: str | Path | None,
    config: DiskRetentionConfig | None = None,
    now: float | None = None,
) -> list[ScratchCleanupReport]:
    """Start-up sweep: every run record under ``runs_root`` through the same gate.

    The sweep walks the *runs* tree (the harness's own records), never the
    scratch root or the temp directory: an orphan is a terminal run whose
    scratch outlived it, and the only way to find one safely is by its
    record.  Live runs are kept by :func:`cleanup_run_scratch` as always.
    With the flag off every run yields a ``disabled`` report — nothing is
    stat-ed or removed, and the caller can prove the sweep was a no-op.
    """

    cfg = config or DEFAULT_CONFIG
    if not scratch_root:
        return []
    root = Path(runs_root)
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    reports: list[ScratchCleanupReport] = []
    for child in children:
        if not child.is_dir() or child.is_symlink():
            continue
        if not (child / "control" / "owner.json").is_file():
            continue
        try:
            run_id = _validate_run_id(child.name)
        except ValueError:
            continue
        reports.append(
            cleanup_run_scratch(run_id, runs_root=root, scratch_root=scratch_root, config=cfg, now=now)
        )
    return reports


__all__ = [
    "DEFAULT_SCRATCH_CLEANUP_DRY_RUN",
    "DEFAULT_SCRATCH_CLEANUP_ENABLED",
    "DEFAULT_SCRATCH_GRACE_HOURS",
    "STATE_DEFERRED_GRACE",
    "STATE_DISABLED",
    "STATE_ERROR",
    "STATE_KEPT_LIVE",
    "STATE_NO_SCRATCH_DIR",
    "STATE_OUTSIDE_ROOT",
    "STATE_REMOVED",
    "STATE_SKIPPED_SYMLINK",
    "STATE_WOULD_REMOVE",
    "ScratchCleanupReport",
    "cleanup_run_scratch",
    "scratch_dir_for",
    "sweep_orphan_scratch",
]
