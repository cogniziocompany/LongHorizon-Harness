"""Harness disk retention for CT110.

Six components, all configurable via the harness settings DB:

1. ``runs.py`` — prune ``runs/<id>`` folders older than 14 days; move
   failed-run report/summary files to ``runs/_failed-reports/<id>/`` before
   deletion; never touch a run that is running, gated, or queued.
2. ``worktrees.py`` — remove parked work trees idle > 7 days with no active
   run; if dirty, list in the report instead of deleting.
3. ``caches.py`` — cap npm and pip caches at a configurable size (default
   4 GB each), pruning oldest entries.
4. ``disk_check.py`` — warn at 80 % used; pause new launches at 90 %
   (``skip_reason: disk_full``); auto-resume under 85 %.
5. ``config.py`` — a single ``DiskRetentionConfig`` object that reads every
   threshold from the settings DB with safe defaults, and the dry-run
   ``RetainMode`` used by all four retention modules.
6. ``workspaces.py`` — remove the working clone of a run once every run
   and queue entry naming it is TERMINAL and the clone has been so for
   longer than ``LH_HARNESS_DISK_WORKSPACE_MAX_AGE_HOURS`` (default 336
   = 14 days).  Opt-in: ``LH_HARNESS_DISK_WORKSPACE_RETENTION_ENABLED``
   (default false) must be set explicitly before anything is deleted;
   until then the sweep only lists candidates.  A clone that cannot be
   proved clean and pushed (dirty tree, untracked file, unpushed commit,
   no upstream, git failure, not a repository) is kept with the reason
   ``kept_uncommitted``.
7. ``scratch.py`` — remove the scratch directory the harness recorded for
   a run (``<scratch_root>/<run_id>``, the run-scoped ``/tmp`` tree) once
   the run is TERMINAL and past ``LH_HARNESS_DISK_SCRATCH_GRACE_HOURS``
   (default 4 h).  Opt-in: ``LH_HARNESS_DISK_SCRATCH_CLEANUP_ENABLED``
   (default false) must be set explicitly AND
   ``LH_HARNESS_DISK_SCRATCH_CLEANUP_DRY_RUN`` (default true) turned off
   before anything is deleted; until then the cleanup only logs what it
   would remove.  Only the path in the run's own record is ever a
   candidate — never a scan of ``/tmp`` — and a symlink is never
   followed: containment is evaluated on resolved paths and every
   component from the root down is lstat-ed.  The start-up orphan sweep
   is log-only; the terminal gate is the only entry point that removes.

Limits: dry-run is the first mode an operator runs; no module here deletes
or moves a real file unless ``dry_run=False`` is explicit.  See
``docs/disk-retention.md`` for the operator runbook.
"""

from __future__ import annotations

from .config import (
    DEFAULT_CONFIG,
    DEFAULT_SCRATCH_CLEANUP_DRY_RUN,
    DEFAULT_SCRATCH_CLEANUP_ENABLED,
    DEFAULT_SCRATCH_GRACE_HOURS,
    DEFAULT_WORKSPACE_MAX_AGE_HOURS,
    DEFAULT_WORKSPACE_RETENTION_ENABLED,
    DiskRetentionConfig,
    RetainMode,
    config_from_runtime,
    config_from_values,
)
from .caches import prune_caches, prune_caches_report
from .disk_check import (
    DiskState,
    check_disk,
    disk_skip_reason,
    format_warning_event,
)
from .runs import (
    RunRetentionReport,
    prune_runs,
    prune_runs_report,
)
from .scratch import (
    STATE_DEFERRED_GRACE,
    STATE_KEPT_LIVE,
    STATE_REMOVED,
    STATE_SKIPPED_SYMLINK,
    STATE_WOULD_REMOVE,
    ScratchCleanupReport,
    cleanup_run_scratch,
    scratch_dir_for,
    sweep_orphan_scratch,
)
from .workspaces import (
    GIT_PROBE_TIMEOUT_SECONDS,
    QUEUE_TERMINAL_STATUSES,
    STATE_KEPT_UNCOMMITTED,
    CloneGitState,
    WorkspaceRetentionReport,
    inspect_clone_git_state,
    is_terminal_reference,
    should_retain_workspace,
    sweep_workspaces,
    sweep_workspaces_report,
)
from .worktrees import (
    WorkTreeRetentionReport,
    prune_worktrees,
    prune_worktrees_report,
)
from .closeout import (
    CLOSEOUT_MARKER,
    DEFAULT_RETENTION_DAYS,
    SETTING_WORKSPACE_CLOSEOUT,
    CloseoutConfig,
    CloseoutResult,
    closeout_config_from_runtime,
    closeout_config_from_values,
    closeout_workspace,
)

__all__ = [
    "DEFAULT_CONFIG",
    "DEFAULT_SCRATCH_CLEANUP_DRY_RUN",
    "DEFAULT_SCRATCH_CLEANUP_ENABLED",
    "DEFAULT_SCRATCH_GRACE_HOURS",
    "DEFAULT_WORKSPACE_MAX_AGE_HOURS",
    "DEFAULT_WORKSPACE_RETENTION_ENABLED",
    "DiskRetentionConfig",
    "RetainMode",
    "config_from_runtime",
    "config_from_values",
    "STATE_DEFERRED_GRACE",
    "STATE_KEPT_LIVE",
    "STATE_REMOVED",
    "STATE_SKIPPED_SYMLINK",
    "STATE_WOULD_REMOVE",
    "ScratchCleanupReport",
    "cleanup_run_scratch",
    "scratch_dir_for",
    "sweep_orphan_scratch",
    "prune_caches",
    "prune_caches_report",
    "prune_runs",
    "prune_runs_report",
    "prune_worktrees",
    "prune_worktrees_report",
    "QUEUE_TERMINAL_STATUSES",
    "STATE_KEPT_UNCOMMITTED",
    "GIT_PROBE_TIMEOUT_SECONDS",
    "CloneGitState",
    "inspect_clone_git_state",
    "is_terminal_reference",
    "should_retain_workspace",
    "sweep_workspaces",
    "sweep_workspaces_report",
    "check_disk",
    "disk_skip_reason",
    "format_warning_event",
    "DiskState",
    "RunRetentionReport",
    "WorkTreeRetentionReport",
    "WorkspaceRetentionReport",
    "CLOSEOUT_MARKER",
    "DEFAULT_RETENTION_DAYS",
    "SETTING_WORKSPACE_CLOSEOUT",
    "CloseoutConfig",
    "CloseoutResult",
    "closeout_config_from_runtime",
    "closeout_config_from_values",
    "closeout_workspace",
]
