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
* **Symlinks are never followed.**  Containment is evaluated on *resolved*
  paths: the scratch root is resolved before use, and a recorded path is
  owned only when its resolved form sits strictly inside the resolved root.
  Then every component from the root down to the leaf is ``lstat``-ed: a
  candidate whose traversal crosses a symlink (``<root>/link -> /elsewhere``
  with the path recorded as ``<root>/link/<run>``) is skipped with a warning,
  because its lexical shape says "inside" while its target is outside.  A
  leaf that is itself a symlink is likewise skipped.  The tree is removed
  with ``rmtree`` on the validated resolved path only; ``rmtree`` unlinks
  nested symlinks without descending into their targets.

Entry points:

* :func:`cleanup_run_scratch` — one run, called from the supervisor's
  terminal gate (``_maybe_park_terminal_workspace``) so it fires on the
  same poll that observes the terminal lifecycle.  This is the only
  entry point that can remove.
* :func:`sweep_orphan_scratch` — the start-up sweep over the run records
  (not the temp directory), for terminal runs whose grace has lapsed
  without a terminal observation.  Log-only: it reports and names each
  orphan candidate and never removes, whatever the configuration says.
"""

from __future__ import annotations

import dataclasses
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
from .protect import STATE_PROTECTED_GIT, STATE_PROTECTED_UNREAD, ProtectVerdict, inspect_tree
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
# easybutt0n-579: each folder is LOGGED once per state, not at every listing.
# In the measured population, 284 rows listed 52 times in ten minutes would
# otherwise produce 14,768 identical lines.  Keyed by (run id, state).
_LOGGED: set[tuple[str, str]] = set()
# The verdict of the git look, per scratch path: a repeated listing must not
# walk 2,000 repositories again.  Cleared when the path's mtime changes.
_VERDICTS: dict[str, tuple[float, ProtectVerdict]] = {}


def _log_once(run_id: str, state: str, message: str, *args: object, level: int = logging.INFO) -> None:
    key = (run_id, state)
    if key in _LOGGED:
        return
    _LOGGED.add(key)
    logger.log(level, message, *args)


@dataclass
class ScratchCleanupReport:
    """What one run's scratch cleanup decided and did.

    ``state`` is one of the ``STATE_*`` constants (plus the two protect
    states ``protected_git`` and ``protected_unread``); ``reason`` is a
    short human-readable explanation suitable for a log line.
    """

    run_id: str
    state: str
    reason: str = ""
    scratch_dir: str = ""
    repo: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "state": self.state,
            "reason": self.reason,
            "scratch_dir": self.scratch_dir,
            "repo": self.repo,
        }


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
    """Lexical containment on the normalised text (no symlink resolution).

    A cheap deny-by-default gate run before any filesystem lookup: a
    recorded path like ``/tmp/root/../elsewhere/x`` is refused here rather
    than resolved into something that merely looks contained.  It is not
    sufficient on its own — ``<root>/link/<run>`` with ``link`` a symlink
    passes it — so :func:`_resolved_containment` runs afterwards.
    """

    try:
        path_abs = Path(os.path.normpath(str(path))).absolute()
        root_abs = Path(os.path.normpath(str(root))).absolute()
    except (TypeError, ValueError):
        return False
    return path_abs != root_abs and root_abs in path_abs.parents


def _resolved_root(root: Path) -> Path | None:
    """The scratch root with every component resolved (a symlinked root is followed once, on purpose)."""

    try:
        return Path(os.path.realpath(str(root)))
    except (OSError, TypeError, ValueError):
        return None


def _lexical_root_for(candidate: Path, root: Path, root_resolved: Path) -> Path | None:
    """Which spelling of the root ``candidate`` is lexically below: the configured one or the resolved one.

    A node may configure the scratch root through a symlink while a run
    record names the resolved location (or the other way round).  Both
    spellings name the same directory, so a path below either is below the
    root; the component walk then steps from the resolved root over the
    components the matching spelling contributes.  ``None`` means the
    candidate is below neither spelling.
    """

    if _is_within_root(candidate, root):
        return root
    if root_resolved != root and _is_within_root(candidate, root_resolved):
        return root_resolved
    return None


def _resolved_containment(candidate: Path, root: Path) -> bool:
    """True when ``candidate``'s resolved form is strictly inside the resolved ``root``."""

    try:
        resolved = Path(os.path.realpath(str(candidate)))
        root_resolved = Path(os.path.realpath(str(root)))
    except (OSError, TypeError, ValueError):
        return False
    return resolved != root_resolved and root_resolved in resolved.parents


def _symlinked_component(candidate: Path, root: Path, root_resolved: Path) -> Path | None:
    """The first component on the way from ``root`` to ``candidate`` that is a symlink.

    ``candidate`` is the *recorded* (lexical) path, already proved to sit
    lexically inside ``root`` by :func:`_is_within_root`.  The walk starts
    at ``root_resolved`` — the root with its own components resolved, since
    a root reached through a symlink is the configured location and is
    followed on purpose — and steps through the recorded path's components
    below the root one ``lstat`` at a time.  The root itself is therefore
    not re-checked; every component strictly between the root and the
    leaf, and the leaf, is.  Returns the first symlink found, or ``None``
    when the traversal crosses none (a missing component is not a link:
    nothing to follow, and the caller reports "already gone").
    """

    try:
        parts = candidate.absolute().relative_to(root.absolute()).parts
    except ValueError:
        return candidate  # not below the root at all: refuse, let the caller say why
    current = root_resolved
    for part in parts:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return None
        except OSError:
            return current
        if stat.S_ISLNK(st.st_mode):
            return current
    return None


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

    ``scratch_dir`` is the validated *resolved* path: the caller has proved
    it sits strictly inside the resolved scratch root and that no component
    on the way down is a symlink.  ``shutil.rmtree`` is symlink-attack
    resistant on Linux: it opens each directory with ``O_NOFOLLOW`` relative
    to a directory ``fd`` and unlinks a nested symlink as a link, never
    descending into its target.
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

    # Gate 1 (lexical, before any candidate lookup): the root is resolved
    # once — a root reached through a symlinked component is followed on
    # purpose, since that is the configured location — and the recorded
    # path's normalised text must sit strictly inside either spelling of
    # it, so a path that merely normalises into the root (".."/"." tricks)
    # is refused outright.
    scratch_dir = Path(recorded)
    root_resolved = _resolved_root(root)
    if root_resolved is None:
        logger.warning("run-scratch cleanup: cannot resolve the scratch root %s for run %s; refusing", root, run_id)
        return ScratchCleanupReport(run_id, STATE_ERROR, "cannot resolve the scratch root", str(scratch_dir))
    lexical_root = _lexical_root_for(scratch_dir, root, root_resolved)
    if lexical_root is None:
        logger.warning("run-scratch cleanup: %s for run %s is outside the scratch root %s; refusing", scratch_dir, run_id, root)
        return ScratchCleanupReport(run_id, STATE_OUTSIDE_ROOT, "recorded scratch dir is outside the scratch root", str(scratch_dir))

    terminal, expired, finished_ts = _terminal_and_expired(status, cfg.scratch_grace_hours * 3600.0, now_ts)
    if not terminal:
        return ScratchCleanupReport(run_id, STATE_KEPT_LIVE, "run is not terminal", str(scratch_dir))
    if not expired:
        _log_once(
            run_id,
            STATE_DEFERRED_GRACE,
            "run-scratch cleanup: %s for run %s is inside the grace window (%.1f h of %d h); deferred",
            scratch_dir,
            run_id,
            (now_ts - finished_ts) / 3600.0 if finished_ts is not None else 0.0,
            cfg.scratch_grace_hours,
        )
        return ScratchCleanupReport(run_id, STATE_DEFERRED_GRACE, "terminal but inside the grace window", str(scratch_dir))

    # Gate 2 (component walk): every component of the *recorded* path below
    # the root is lstat-ed, starting from the resolved root.  A symlink
    # anywhere on the way — an intermediate component or the leaf itself —
    # means the lexical path and the real target disagree: the candidate
    # is skipped, never followed.  This is what refuses <root>/link/<run>
    # with link -> /elsewhere, whose leaf lstat alone sees an ordinary
    # directory.
    link = _symlinked_component(scratch_dir, lexical_root, root_resolved)
    if link is not None:
        logger.warning(
            "run-scratch cleanup: %s for run %s crosses a symlink (%s); skipping", scratch_dir, run_id, link
        )
        return ScratchCleanupReport(
            run_id, STATE_SKIPPED_SYMLINK, f"scratch path crosses a symlink ({link}); not followed", str(scratch_dir)
        )

    # Gate 3 (resolved): with no symlink on the way, the candidate's
    # resolved form must still sit strictly inside the resolved root.  The
    # walk above already refused every link below the root; this is the
    # final guard on the path rmtree will actually be given.
    try:
        resolved_candidate = Path(os.path.realpath(str(scratch_dir)))
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("run-scratch cleanup: cannot resolve %s for run %s: %s", scratch_dir, run_id, exc)
        return ScratchCleanupReport(run_id, STATE_ERROR, f"cannot resolve scratch dir: {exc}", str(scratch_dir))
    if not _resolved_containment(resolved_candidate, root_resolved):
        logger.warning(
            "run-scratch cleanup: %s for run %s resolves outside the scratch root %s; refusing", scratch_dir, run_id, root
        )
        return ScratchCleanupReport(
            run_id, STATE_OUTSIDE_ROOT, "recorded scratch dir resolves outside the scratch root", str(scratch_dir)
        )

    try:
        st = os.lstat(resolved_candidate)
    except FileNotFoundError:
        return ScratchCleanupReport(run_id, STATE_NO_SCRATCH_DIR, "scratch directory is already gone", str(scratch_dir))
    except OSError as exc:
        logger.warning("run-scratch cleanup: cannot stat %s for run %s: %s", scratch_dir, run_id, exc)
        return ScratchCleanupReport(run_id, STATE_ERROR, f"cannot stat scratch dir: {exc}", str(scratch_dir))
    if not stat.S_ISDIR(st.st_mode):
        return ScratchCleanupReport(run_id, STATE_ERROR, "scratch dir is not a directory", str(scratch_dir))

    # Gate 4 (easybutt0n-579): a repository whose work exists only here
    # protects the WHOLE folder.  Runs in dry-run too, so a dry run reports
    # what the real word would keep.  The cache cheapens repeated log looks;
    # it can never authorize removal because a nested commit need not change
    # the scratch root's mtime.  Inspect again immediately before every live
    # removal, after a dry run and on the first live listing alike.
    verdict = _cached_verdict(resolved_candidate)
    if not cfg.scratch_cleanup_dry_run and not verdict.protected:
        verdict = inspect_tree(resolved_candidate)
    if verdict.protected:
        _log_once(
            run_id,
            verdict.state,
            "run-scratch cleanup: keeping %s for run %s: %s (%s)",
            scratch_dir,
            run_id,
            verdict.reason,
            verdict.repo or "no single repository named",
        )
        return ScratchCleanupReport(run_id, verdict.state, verdict.reason, str(scratch_dir), verdict.repo)

    if cfg.scratch_cleanup_dry_run:
        _log_once(run_id, STATE_WOULD_REMOVE, "run-scratch cleanup: would remove %s for run %s (dry-run)", scratch_dir, run_id)
        return ScratchCleanupReport(run_id, STATE_WOULD_REMOVE, "dry-run: nothing removed", str(scratch_dir))


    try:
        _remove_scratch_tree(resolved_candidate)
    except OSError as exc:
        logger.warning("run-scratch cleanup: failed to remove %s for run %s: %s", scratch_dir, run_id, exc)
        return ScratchCleanupReport(run_id, STATE_ERROR, f"failed to remove scratch dir: {exc}", str(scratch_dir))
    logger.info("run-scratch cleanup: removed %s for run %s", scratch_dir, run_id)
    return ScratchCleanupReport(run_id, STATE_REMOVED, "removed", str(scratch_dir))


def _cached_verdict(path: Path) -> ProtectVerdict:
    """The git look once per (path, mtime): a listing re-asks every terminal
    row, and the look walks up to 2,000 repositories.
    """

    try:
        mtime = os.lstat(path).st_mtime
    except OSError as exc:
        return ProtectVerdict(True, STATE_PROTECTED_UNREAD, f"cannot stat the scratch tree: {exc}")
    key = str(path)
    hit = _VERDICTS.get(key)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    verdict = inspect_tree(path)
    _VERDICTS[key] = (mtime, verdict)
    return verdict


def sweep_orphan_scratch(
    *,
    runs_root: str | Path,
    scratch_root: str | Path | None,
    config: DiskRetentionConfig | None = None,
    now: float | None = None,
) -> list[ScratchCleanupReport]:
    """Start-up sweep: every run record under ``runs_root`` through the same gate — **log-only**.

    The sweep walks the *runs* tree (the harness's own records), never the
    scratch root or the temp directory: an orphan is a terminal run whose
    scratch outlived it, and the only way to find one safely is by its
    record.  Live runs are kept by :func:`cleanup_run_scratch` as always.
    With the flag off every run yields a ``disabled`` report — nothing is
    stat-ed or removed, and the caller can prove the sweep was a no-op.

    The sweep never removes, whatever the configuration says: it runs each
    record through :func:`cleanup_run_scratch` with the dry-run forced on,
    so an expired orphan is reported ``would_remove`` and named in one
    ``INFO`` line.  Live-mode deletion in this module is limited to the
    scratch dir recorded for the run that just reached a terminal state
    (the terminal gate); removing an orphan that outlived its terminal
    observation is a follow-up, not this PR.
    """

    cfg = config or DEFAULT_CONFIG
    if not scratch_root:
        return []
    sweep_cfg = dataclasses.replace(cfg, scratch_cleanup_dry_run=True)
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
            cleanup_run_scratch(run_id, runs_root=root, scratch_root=scratch_root, config=sweep_cfg, now=now)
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
