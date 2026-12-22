"""Retry successors never inherit a workspace the guard will refuse for ever.

easybutt0n-17.  Measured defect (ct110, 2026-12-21/22, six or more times):
``launcher.py _handle_retry`` calls ``queue_store.requeue`` and the successor
inherited the failed run's workspace.  The failed run had cloned into a
SUBFOLDER, so the workspace root was non-empty and not a repository;
``workspace_guard`` answered ``workspace_not_a_repo`` on every pass and the
retry stayed pending for ever, with no error on the entry and no event.

Deliverables proven here, on temp dirs only:

1. The successor's workspace decision, each branch, on both backends:
   (a) absent / empty / valid-repo original -> kept exactly as today
       (a prepared repository with ``continue_branch`` stays untouched);
   (b) non-empty non-repo original -> a fresh, non-existing sibling
       ``<name>-r<attempt>`` inside the configured root; the original path is
       recorded on the entry and in ``queue.requeued``.
2. The failed workspace is never deleted, moved or cleaned.
3. A PERMANENT skip older than 10 minutes -> exactly one ``queue.needs_review``
   event, a clear reason on the entry (and so in the queue list), the
   ``needs_review`` flag, and NOT auto-failed.  Transient reasons never
   trigger it.
4. The same for quota retries carrying ``not_before`` and for the quota
   fallback route.
5. Name collision picks the next non-existing candidate; the path cannot
   escape the root through ``..`` or a symlink.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import lh_harness.launcher as launcher_module
import lh_harness.queue as queue_module
from lh_harness import pg_queue
from lh_harness.disk_retention.disk_check import SKIP_REASON_DISK_FULL
from lh_harness.launcher import Launcher
from lh_harness.queue import (
    PERMANENT_SKIP_REVIEW_SECONDS,
    QueueEntry,
    QueueStore,
    is_permanent_skip_reason,
    successor_workspace,
)
from lh_harness.webapi.server import _queue_entry_summary

NOW = 1_790_000_000.0  # fixed clock: 2026-09-21T14:13:20Z


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Clock:
    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class _Supervisor:
    """Supervisor stand-in with a ``workspace_root`` and a controllable launch.

    ``fail_with`` makes ``create_run`` raise (a transport-class launch
    failure, which is retryable); otherwise a run is launched and the test
    fails it through ``finish``.
    """

    def __init__(self, runs_root: Path, workspace_root: Path | None) -> None:
        self.runs_root = runs_root
        self.workspace_root = workspace_root
        self.fail_with: Exception | None = None
        self.calls = 0
        self.launched_workspaces: list[str] = []
        self._statuses: dict[str, dict[str, Any]] = {}
        self._owners: dict[str, dict[str, Any]] = {}

    def list_run_items(self) -> list[dict[str, Any]]:
        return [
            {"id": run_id, "status": status.get("status"), "workspace": self._owners[run_id]["workspace"]}
            for run_id, status in self._statuses.items()
        ]

    def owner(self, run_id: str) -> dict[str, Any]:
        return self._owners.get(run_id, {})

    def status(self, run_id: str) -> dict[str, Any]:
        return self._statuses.get(run_id, {"status": "idle", "run_id": run_id})

    def _run_logs_dir(self, run_id: str) -> Path:
        return self.runs_root / run_id / "lh_harness"

    def create_run(self, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        run_id = f"run-{uuid.uuid4().hex[:8]}"
        workspace = str(kwargs.get("workspace", "."))
        self.launched_workspaces.append(workspace)
        self._owners[run_id] = {"run_id": run_id, "workspace": workspace}
        self._statuses[run_id] = {"status": "running", "run_id": run_id}
        return {"id": run_id, "status": "creating", "owner": self._owners[run_id]}

    def finish(self, run_id: str, status: str, report: dict[str, Any]) -> None:
        self._statuses[run_id] = {"status": status, "run_id": run_id}
        report_dir = self.runs_root / run_id / "lh_harness"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "report.json").write_text(json.dumps(report), encoding="utf-8")


def _config(**capacity: Any) -> dict[str, Any]:
    return {
        "trios": {"kimi": {"agent": "codex", "model": None, "mcp_profile": None}},
        "capacity": {"kimi_max": 1, "qwen_max": 1, "poll_seconds": 1, "max_retries": 2, **capacity},
    }


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    """``(runs_root, workspaces_root, store, supervisor, clock, make)``."""

    root = tmp_path / "runs"
    root.mkdir(parents=True)
    workspaces = tmp_path / "workspaces"
    workspaces.mkdir()
    clock = _Clock(NOW)
    monkeypatch.setattr(launcher_module, "_now", clock)
    # The store stamps skips with ITS OWN clock (it must not depend on the
    # launcher's); drive both from the same test clock so a skip recorded by
    # the store ages against the launcher's window.
    monkeypatch.setattr(queue_module, "_now", clock)
    store = QueueStore(root)
    supervisor = _Supervisor(root, workspaces)

    def make(config: dict[str, Any] | None = None) -> Launcher:
        return Launcher(supervisor, store, queue_config=config or _config(), probe_open_pr=None)

    return root, workspaces, store, supervisor, clock, make


def _enqueue(store: QueueStore, workspace: Path | str, name: str = "retry task", **extra: Any) -> QueueEntry:
    body = {
        "name": name,
        "task": "do the thing",
        "workspace": str(workspace),
        "max_rounds": 5,
        "trio": "kimi",
        "priority": 0,
        "requested_by": "ci",
        **extra,
    }
    return store.create(body)


def _pending(store: QueueStore) -> list[QueueEntry]:
    return [entry for entry in store.list() if entry.status == "pending"]


def _events(root: Path, event_type: str) -> list[dict[str, Any]]:
    path = root / "queue" / "service_events.jsonl"
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("type") == event_type:
            out.append(record.get("payload") or {})
    return out


def _failed(store: QueueStore, workspace: Path | str, cause: str = "provider_stall", **extra: Any) -> QueueEntry:
    entry = _enqueue(store, workspace, **extra)
    store.mark_failed(entry.queue_id, cause)
    return entry


# a non-empty directory that is NOT a git repository: the measured shape
def _cloned_subfolder(workspace: Path) -> Path:
    (workspace / "repo").mkdir(parents=True)
    (workspace / "repo" / "unpushed.txt").write_text("work that was never pushed\n", encoding="utf-8")
    return workspace


def _git(repo: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("base\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "initial")
    return path


# =============================================================================
# 1. successor_workspace: each branch of the decision (pure function)
# =============================================================================


def test_case_a_absent_workspace_is_kept(env) -> None:
    _, workspaces, store, _, _, _ = env
    entry = _failed(store, workspaces / "not-there-yet")
    assert successor_workspace(entry, workspace_root=workspaces, next_attempt=2) is None


def test_case_a_empty_workspace_is_kept(env) -> None:
    _, workspaces, store, _, _, _ = env
    empty = workspaces / "empty"
    empty.mkdir()
    entry = _failed(store, empty)
    assert successor_workspace(entry, workspace_root=workspaces, next_attempt=2) is None


def test_case_a_valid_repository_root_is_kept(env) -> None:
    _, workspaces, store, _, _, _ = env
    repo = _repo(workspaces / "repo")
    entry = _failed(store, repo)
    assert successor_workspace(entry, workspace_root=workspaces, next_attempt=2) is None


def test_case_b_non_empty_non_repo_gets_fresh_sibling_with_attempt(env) -> None:
    _, workspaces, store, _, _, _ = env
    original = _cloned_subfolder(workspaces / "task")
    entry = _failed(store, original)
    decided = successor_workspace(entry, workspace_root=workspaces, next_attempt=2)
    assert decided == str(workspaces / "task-r2")
    assert not Path(decided).exists()  # not existing yet
    assert decided != str(original)


def test_case_b_attempt_number_follows_the_successor_attempt(env) -> None:
    _, workspaces, store, _, _, _ = env
    original = _cloned_subfolder(workspaces / "task")
    first = _failed(store, original)
    successor = store.requeue(first.queue_id, "provider_stall", workspace_root=workspaces)
    assert successor is not None and successor.attempt == 2
    assert successor.workspace == str(workspaces / "task-r2")
    store.mark_launched(successor.queue_id, "run-x")
    store.mark_failed(successor.queue_id, "provider_stall")
    second = store.requeue(successor.queue_id, "provider_stall", workspace_root=workspaces)
    assert second is not None and second.attempt == 3
    # The failed first successor's workspace is absent (never launched), so
    # the second successor keeps it -- but the attempt suffix is what names it.
    assert second.workspace == str(workspaces / "task-r2")


def test_case_b_original_recorded_on_entry(env) -> None:
    _, workspaces, store, _, _, _ = env
    original = _cloned_subfolder(workspaces / "task")
    entry = _failed(store, original)
    successor = store.requeue(entry.queue_id, "provider_stall", workspace_root=workspaces)
    assert successor is not None
    assert successor.original_workspace == str(original)
    assert successor.workspace == str(workspaces / "task-r2")
    # persisted: a fresh store reads it back
    reloaded = QueueStore(store._root.parent).get(successor.queue_id)
    assert reloaded is not None and reloaded.original_workspace == str(original)


def test_case_a_original_workspace_field_is_none_when_kept(env) -> None:
    _, workspaces, store, _, _, _ = env
    repo = _repo(workspaces / "repo")
    entry = _failed(store, repo)
    successor = store.requeue(entry.queue_id, "provider_stall", workspace_root=workspaces)
    assert successor is not None
    assert successor.workspace == str(repo)
    assert successor.original_workspace is None


def test_continue_branch_repository_workspace_is_unchanged(env) -> None:
    """The RFP connector's prepared repository with continue_branch: untouched."""

    _, workspaces, store, _, _, _ = env
    repo = _repo(workspaces / "prepared")
    (repo / "wip.txt").write_text("uncommitted\n", encoding="utf-8")
    entry = _failed(store, repo, continue_branch=True)
    successor = store.requeue(entry.queue_id, "provider_stall", workspace_root=workspaces)
    assert successor is not None
    assert successor.workspace == str(repo)
    assert successor.continue_branch is True
    assert successor.original_workspace is None
    assert repo.is_dir() and (repo / "wip.txt").read_text(encoding="utf-8") == "uncommitted\n"


def test_continue_branch_wins_even_when_workspace_is_not_a_repo(env) -> None:
    """A continuation task owns the workspace it names, whatever its state."""

    _, workspaces, store, _, _, _ = env
    original = _cloned_subfolder(workspaces / "task")
    entry = _failed(store, original, continue_branch=True)
    assert successor_workspace(entry, workspace_root=workspaces, next_attempt=2) is None
    entry2 = _failed(store, original, name="named", branch="feat/x")
    assert successor_workspace(entry2, workspace_root=workspaces, next_attempt=2) is None


def test_named_branch_continuation_is_unchanged(env) -> None:
    _, workspaces, store, _, _, _ = env
    repo = _repo(workspaces / "repo")
    entry = _failed(store, repo, branch="main")
    successor = store.requeue(entry.queue_id, "provider_stall", workspace_root=workspaces)
    assert successor is not None and successor.workspace == str(repo)
    assert successor.branch == "main"


# =============================================================================
# 5. name collision and containment
# =============================================================================


def test_name_collision_picks_next_non_existing_candidate(env) -> None:
    _, workspaces, store, _, _, _ = env
    original = _cloned_subfolder(workspaces / "task")
    (workspaces / "task-r2").mkdir()  # taken
    (workspaces / "task-r2" / "mine.txt").write_text("x", encoding="utf-8")
    entry = _failed(store, original)
    decided = successor_workspace(entry, workspace_root=workspaces, next_attempt=2)
    assert decided == str(workspaces / "task-r3")
    assert not Path(decided).exists()
    # the existing sibling is never reused and never touched
    assert (workspaces / "task-r2" / "mine.txt").read_text(encoding="utf-8") == "x"
    # a file at the candidate path is a collision too
    (workspaces / "task-r3").write_text("a file", encoding="utf-8")
    decided = successor_workspace(entry, workspace_root=workspaces, next_attempt=2)
    assert decided == str(workspaces / "task-r4")


def test_collision_does_not_skip_past_the_original_itself(env) -> None:
    # ``<name>-r<n>`` can never resolve back onto the original workspace.
    _, workspaces, store, _, _, _ = env
    original = _cloned_subfolder(workspaces / "task-r2")
    # make "task" (the original's parent-level sibling) irrelevant; the
    # candidate "task-r2-r2" is distinct and non-existing
    entry = _failed(store, original)
    decided = successor_workspace(entry, workspace_root=workspaces, next_attempt=2)
    assert decided == str(workspaces / "task-r2-r2")


def test_path_cannot_escape_root_via_dotdot(env) -> None:
    _, workspaces, store, _, _, _ = env
    outside = workspaces.parent / "outside"
    outside.mkdir()
    _cloned_subfolder(outside)
    # entry.workspace uses ".." to name a directory OUTSIDE the configured root
    sneaky = workspaces / ".." / "outside"
    entry = _failed(store, sneaky)
    decided = successor_workspace(entry, workspace_root=workspaces, next_attempt=2)
    # Never a path outside the root: the decision falls back to keeping the
    # original rather than inventing an escaping sibling.
    assert decided is None
    # and nothing appeared outside the root
    assert sorted(p.name for p in outside.iterdir()) == ["repo"]


def test_path_cannot_escape_root_via_symlink(env) -> None:
    _, workspaces, store, _, _, _ = env
    outside = workspaces.parent / "outside"
    _cloned_subfolder(outside)
    link = workspaces / "link"
    link.symlink_to(outside, target_is_directory=True)
    entry = _failed(store, link)
    decided = successor_workspace(entry, workspace_root=workspaces, next_attempt=2)
    # The original RESOLVES outside the root, so no fresh sibling is made.
    assert decided is None
    assert not (outside / "link-r2").exists()
    assert not (workspaces / "link-r2").exists()


def test_path_cannot_escape_root_via_symlinked_candidate(env) -> None:
    """A pre-placed symlink at the candidate name is never followed or reused."""

    _, workspaces, store, _, _, _ = env
    original = _cloned_subfolder(workspaces / "task")
    outside = workspaces.parent / "outside"
    outside.mkdir()
    (workspaces / "task-r2").symlink_to(outside, target_is_directory=True)
    entry = _failed(store, original)
    decided = successor_workspace(entry, workspace_root=workspaces, next_attempt=2)
    assert decided == str(workspaces / "task-r3")
    assert not Path(decided).is_symlink()
    assert list(outside.iterdir()) == []


def test_without_a_configured_root_the_original_parent_is_the_boundary(env) -> None:
    _, workspaces, store, _, _, _ = env
    original = _cloned_subfolder(workspaces / "task")
    entry = _failed(store, original)
    decided = successor_workspace(entry, workspace_root=None, next_attempt=2)
    assert decided == str(workspaces / "task-r2")


def test_unreadable_or_missing_root_keeps_original(env) -> None:
    _, workspaces, store, _, _, _ = env
    original = _cloned_subfolder(workspaces / "task")
    entry = _failed(store, original)
    assert successor_workspace(entry, workspace_root=workspaces / "no-root", next_attempt=2) is None
    blank = QueueEntry(**{**entry.to_dict(), "workspace": "  "})
    assert successor_workspace(blank, workspace_root=workspaces, next_attempt=2) is None


def test_dotdot_that_stays_inside_the_root_is_normalised(env) -> None:
    """``workspaces/a/../task`` IS inside the root: the sibling is built cleanly."""

    _, workspaces, store, _, _, _ = env
    (workspaces / "a").mkdir()
    original = _cloned_subfolder(workspaces / "task")
    sneaky = workspaces / "a" / ".." / "task"
    entry = _failed(store, sneaky)
    decided = successor_workspace(entry, workspace_root=workspaces, next_attempt=2)
    assert decided is not None
    assert Path(decided).resolve() == (workspaces / "task-r2").resolve()
    assert ".." not in decided
    assert Path(decided).parent == workspaces  # normalised: a sibling of the root
    assert decided == str(workspaces / "task-r2")
    assert not Path(decided).exists()


def test_symlink_to_inside_the_root_is_a_normal_original(env) -> None:
    """A symlinked workspace whose target sits INSIDE the root is fine."""

    _, workspaces, store, _, _, _ = env
    target = _cloned_subfolder(workspaces / "real-task")
    link = workspaces / "task"
    link.symlink_to(target, target_is_directory=True)
    entry = _failed(store, link)
    decided = successor_workspace(entry, workspace_root=workspaces, next_attempt=2)
    # The sibling is built next to the LINK (the name the entry uses), never
    # next to the target, and it does not exist yet.
    assert decided == str(workspaces / "task-r2")
    assert not Path(decided).exists()
    assert not (workspaces / "real-task-r2").exists()


def test_relative_workspace_cannot_be_verified_and_is_kept(env) -> None:
    """A relative path resolves against the process CWD, outside the root: kept."""

    _, workspaces, store, _, _, _ = env
    entry = _failed(store, "./workspace")
    assert successor_workspace(entry, workspace_root=workspaces, next_attempt=2) is None


# =============================================================================
# 2. the failed workspace is never deleted, moved or cleaned
# =============================================================================


def test_failed_workspace_and_its_contents_survive_requeue(env) -> None:
    _, workspaces, store, supervisor, clock, make = env
    original = _cloned_subfolder(workspaces / "task")
    before = sorted(str(p.relative_to(original)) for p in original.rglob("*"))
    entry = _failed(store, original)
    successor = store.requeue(entry.queue_id, "provider_stall", workspace_root=workspaces)
    assert successor is not None
    assert original.is_dir()
    assert sorted(str(p.relative_to(original)) for p in original.rglob("*")) == before
    assert (original / "repo" / "unpushed.txt").read_text(encoding="utf-8") == "work that was never pushed\n"


def test_launcher_retry_path_never_touches_the_failed_workspace(env) -> None:
    """End to end through ``_handle_retry``: the original tree is byte-identical."""

    root, workspaces, store, supervisor, clock, make = env
    original = _cloned_subfolder(workspaces / "task")
    entry = _failed(store, original)
    before = {str(p.relative_to(original)): p.read_bytes() for p in original.rglob("*") if p.is_file()}

    launcher = make()
    launcher._handle_retry(entry, "provider_stall")

    [successor] = _pending(store)
    assert successor.workspace == str(workspaces / "task-r2")
    after = {str(p.relative_to(original)): p.read_bytes() for p in original.rglob("*") if p.is_file()}
    assert after == before
    assert original.is_dir()


def test_retry_path_has_no_delete_move_or_clean_of_the_failed_workspace() -> None:
    """Static guard: the retry path contains no removal/relocation calls."""

    import inspect

    from lh_harness import queue as queue_module

    forbidden = ("rmtree", "os.remove", "os.rename", "os.unlink", ".unlink(", "shutil.move", "git clean", "reset --hard")
    for function in (queue_module.successor_workspace, Launcher._handle_retry, Launcher._flag_permanent_skip):
        source = inspect.getsource(function)
        for needle in forbidden:
            assert needle not in source, f"{function.__name__} mentions {needle}"


# =============================================================================
# launcher: queue.requeued event carries the original path
# =============================================================================


def test_requeued_event_records_original_workspace_when_relocated(env) -> None:
    root, workspaces, store, supervisor, clock, make = env
    original = _cloned_subfolder(workspaces / "task")
    entry = _failed(store, original)
    make()._handle_retry(entry, "provider_stall")
    [payload] = _events(root, "queue.requeued")
    assert payload["original_workspace"] == str(original)
    assert payload["workspace"] == str(workspaces / "task-r2")
    assert payload["workspace_relocated"] is True
    assert payload["original"] == entry.queue_id
    assert payload["attempt"] == 2


def test_requeued_event_records_original_workspace_when_kept(env) -> None:
    root, workspaces, store, supervisor, clock, make = env
    repo = _repo(workspaces / "repo")
    entry = _failed(store, repo, continue_branch=True)
    make()._handle_retry(entry, "provider_stall")
    [payload] = _events(root, "queue.requeued")
    assert payload["original_workspace"] == str(repo)
    assert payload["workspace"] == str(repo)
    assert "workspace_relocated" not in payload


# =============================================================================
# 4. quota retries with not_before and the quota fallback route
# =============================================================================


def test_quota_retry_with_not_before_gets_fresh_workspace_and_records_original(env) -> None:
    root, workspaces, store, supervisor, clock, make = env
    original = _cloned_subfolder(workspaces / "task")
    entry = _failed(store, original, cause="provider 429 Too Many Requests")
    make()._handle_retry(entry, "provider 429 Too Many Requests")
    [successor] = _pending(store)
    assert successor.not_before == pytest.approx(NOW + 30 * 60)
    assert successor.wait_reason == "provider_rate_limit"
    assert successor.workspace == str(workspaces / "task-r2")
    assert successor.original_workspace == str(original)
    [payload] = _events(root, "queue.requeued")
    assert payload["not_before"] == pytest.approx(NOW + 30 * 60)
    assert payload["original_workspace"] == str(original)
    assert payload["workspace_relocated"] is True
    assert original.is_dir() and (original / "repo" / "unpushed.txt").exists()


def test_quota_fallback_route_gets_fresh_workspace_and_records_original(env) -> None:
    root, workspaces, store, supervisor, clock, make = env
    config = _config(quota_fallbacks={"kimi": "qwen"})
    config["trios"]["qwen"] = dict(config["trios"]["kimi"], model="local")
    original = _cloned_subfolder(workspaces / "task")
    entry = _failed(store, original, cause="provider_quota | run failed")
    make(config)._handle_retry(entry, "provider_quota | run failed")
    [successor] = _pending(store)
    assert successor.trio == "qwen"
    assert successor.not_before is None
    assert successor.workspace == str(workspaces / "task-r2")
    assert successor.original_workspace == str(original)
    [payload] = _events(root, "queue.requeued")
    assert payload["to_trio"] == "qwen"
    assert payload["original_workspace"] == str(original)
    assert payload["workspace_relocated"] is True


def test_quota_retry_full_tick_launches_in_fresh_workspace_after_the_window(env) -> None:
    """The whole measured loop: launch, clone-into-subfolder, fail, wait, relaunch.

    The original workspace is ABSENT at launch (the worker creates it -- case
    (a), kept as today).  The run then clones into a SUBFOLDER and fails on
    quota.  At requeue the workspace is a non-empty non-repository, so the
    successor gets a fresh sibling and waits out ``not_before``; after the
    window it launches in the FRESH workspace, never the refused one.
    """

    root, workspaces, store, supervisor, clock, make = env
    launcher = make()
    original = workspaces / "task"
    entry = _enqueue(store, original)  # absent: the worker creates it
    asyncio.run(launcher.tick())
    launched = store.get(entry.queue_id)
    assert launched.status == "launched"
    assert supervisor.launched_workspaces == [str(original)]
    # the run cloned into a subfolder and left unpushed work behind
    _cloned_subfolder(original)
    supervisor.finish(launched.run_id, "failed", {"abort_reason": "provider_quota", "failure_reason": "quota exceeded"})
    asyncio.run(launcher.tick())
    [successor] = _pending(store)
    assert successor.workspace == str(workspaces / "task-r2")
    assert successor.original_workspace == str(original)
    assert successor.not_before == pytest.approx(NOW + 30 * 60)
    # inside the window: skipped as waiting, nothing launched
    clock.now = NOW + 5 * 60
    asyncio.run(launcher.tick())
    assert store.get(successor.queue_id).status == "pending"
    assert store.get(successor.queue_id).skip_reasons[-1].startswith("waiting: provider_quota until")
    # after the window: launched in the FRESH workspace, never the failed one
    clock.now = successor.not_before + 1
    asyncio.run(launcher.tick())
    assert store.get(successor.queue_id).status == "launched"
    assert supervisor.launched_workspaces[-1] == str(workspaces / "task-r2")
    assert original.is_dir() and (original / "repo" / "unpushed.txt").exists()


def test_the_measured_bug_plain_retry_no_longer_waits_for_ever(env) -> None:
    """Without a quota window: the plain retry after the clone-into-subfolder."""

    root, workspaces, store, supervisor, clock, make = env
    launcher = make()
    original = workspaces / "task"
    entry = _enqueue(store, original)
    asyncio.run(launcher.tick())
    launched = store.get(entry.queue_id)
    _cloned_subfolder(original)
    supervisor.finish(launched.run_id, "failed", {"abort_reason": "provider_stall", "failure_reason": "stalled episode"})
    asyncio.run(launcher.tick())
    [successor] = _pending(store)
    assert successor.workspace == str(workspaces / "task-r2")
    assert successor.original_workspace == str(original)
    # the next pass launches it (no window): today's behaviour would have
    # refused the inherited workspace with workspace_not_a_repo for ever.
    asyncio.run(launcher.tick())
    assert store.get(successor.queue_id).status == "launched"
    assert supervisor.launched_workspaces[-1] == str(workspaces / "task-r2")
    assert _events(root, "queue.needs_review") == []
    assert (original / "repo" / "unpushed.txt").exists()


def test_quota_backoff_stand_in_without_workspace_root_still_requeues(env) -> None:
    """The quota-backoff test stand-in has no ``workspace_root``: today's path."""

    root, workspaces, store, supervisor, clock, make = env
    del supervisor.workspace_root  # type: ignore[attr-defined]
    original = _cloned_subfolder(workspaces / "task")
    entry = _failed(store, original, cause="provider 429")
    make()._handle_retry(entry, "provider 429")
    [successor] = _pending(store)
    # no root known -> the original's own parent is the boundary
    assert successor.workspace == str(workspaces / "task-r2")
    assert successor.not_before == pytest.approx(NOW + 30 * 60)


# =============================================================================
# 3. no silent wait: permanent skip > 10 minutes
# =============================================================================


def _not_a_repo_reason(workspace: Path) -> str:
    return f"workspace_not_a_repo: workspace {workspace} is not a git checkout"


def test_permanent_skip_classification() -> None:
    assert is_permanent_skip_reason(_not_a_repo_reason(Path("/w")))
    assert is_permanent_skip_reason("workspace base refused: checked-out branch 'x': no clean base")
    assert is_permanent_skip_reason("launch refused: auditor must stay read-only")
    for transient in (
        "kimi at capacity",
        "node at capacity: 5 active runs, node max 5",
        "waiting: provider_quota until 2026-09-21T14:43:20Z",
        "disk full",
        "queue drained: deploy",
        "workspace /w has active run r",
        "workspace /w occupied: dirty tree (git status --porcelain non-empty)",
        "",
        None,
    ):
        assert not is_permanent_skip_reason(transient), transient


def test_record_skip_stamps_when_and_why(env) -> None:
    _, _, store, _, clock, _ = env
    entry = _enqueue(store, "/w")
    clock.now = NOW + 5
    store.record_skip(entry.queue_id, "kimi at capacity")
    got = store.get(entry.queue_id)
    assert got.last_skip_at == NOW + 5
    assert got.last_skip_reason == "kimi at capacity"


def test_repeated_permanent_skip_keeps_its_first_timestamp(env) -> None:
    """The clock starts when the permanent reason FIRST appeared, not each pass."""

    _, _, store, _, clock, _ = env
    entry = _enqueue(store, "/w")
    reason = _not_a_repo_reason(Path("/w"))
    store.record_skip(entry.queue_id, reason)
    clock.now = NOW + 60
    store.record_skip(entry.queue_id, reason)
    clock.now = NOW + 120
    store.record_skip(entry.queue_id, reason)
    got = store.get(entry.queue_id)
    assert got.last_skip_at == NOW  # first appearance
    assert len(got.skip_reasons) == 3
    # a transient skip in between restarts the permanent clock
    clock.now = NOW + 130
    store.record_skip(entry.queue_id, "kimi at capacity")
    assert store.get(entry.queue_id).last_skip_at == NOW + 130
    assert store.get(entry.queue_id).last_skip_reason == "kimi at capacity"
    # ...and the permanent reason coming back starts over from that pass
    clock.now = NOW + 200
    store.record_skip(entry.queue_id, reason)
    assert store.get(entry.queue_id).last_skip_at == NOW + 200


def test_permanent_skip_older_than_window_fires_exactly_one_event_and_flags(env) -> None:
    root, workspaces, store, supervisor, clock, make = env
    entry = _enqueue(store, workspaces / "scratch")
    reason = _not_a_repo_reason(workspaces / "scratch")
    launcher = make()
    # inside the window: nothing fires
    launcher._skip(entry, reason)
    assert store.get(entry.queue_id).needs_review is False
    assert _events(root, "queue.needs_review") == []
    # past the window on a later pass: the one event
    clock.now = NOW + PERMANENT_SKIP_REVIEW_SECONDS + 1
    launcher._skip(entry, reason)
    flagged = store.get(entry.queue_id)
    assert flagged.needs_review is True
    assert flagged.status == "pending"  # NOT auto-failed
    assert flagged.needs_review_event_at == NOW + PERMANENT_SKIP_REVIEW_SECONDS + 1
    assert flagged.reason.startswith("needs_review: skipped for more than 10 minutes")
    assert "workspace_not_a_repo" in flagged.reason
    [event] = _events(root, "queue.needs_review")
    assert event["queue_id"] == entry.queue_id
    assert event["reason"] == reason
    assert event["skipped_for_seconds"] == PERMANENT_SKIP_REVIEW_SECONDS + 1
    assert "not auto-failed" in event["message"]
    # many more passes: never a second event, flag stays
    for minute in (12, 15, 30, 90):
        clock.now = NOW + minute * 60
        launcher._skip(entry, reason)
    assert len(_events(root, "queue.needs_review")) == 1
    assert store.get(entry.queue_id).needs_review is True
    assert store.get(entry.queue_id).status == "pending"


def test_needs_review_event_does_not_refire_after_a_restart(env) -> None:
    """The flag is persisted, so a NEW launcher (restart) never fires it again."""

    root, workspaces, store, supervisor, clock, make = env
    entry = _enqueue(store, workspaces / "scratch")
    reason = _not_a_repo_reason(workspaces / "scratch")
    make()._skip(entry, reason)
    clock.now = NOW + PERMANENT_SKIP_REVIEW_SECONDS + 1
    make()._skip(entry, reason)
    assert len(_events(root, "queue.needs_review")) == 1
    restarted = make()  # fresh launcher over the same store
    for minute in (11, 20, 40):
        clock.now = NOW + minute * 60
        restarted._skip(entry, reason)
    assert len(_events(root, "queue.needs_review")) == 1


def test_permanent_skip_exactly_at_the_window_does_not_fire_yet(env) -> None:
    root, workspaces, store, supervisor, clock, make = env
    entry = _enqueue(store, workspaces / "scratch")
    reason = _not_a_repo_reason(workspaces / "scratch")
    launcher = make()
    launcher._skip(entry, reason)
    clock.now = NOW + PERMANENT_SKIP_REVIEW_SECONDS  # "more than 10 minutes": not yet
    launcher._skip(entry, reason)
    assert _events(root, "queue.needs_review") == []
    assert store.get(entry.queue_id).needs_review is False


def test_transient_reasons_never_trigger_the_event(env) -> None:
    root, workspaces, store, supervisor, clock, make = env
    entry = _enqueue(store, workspaces / "scratch")
    launcher = make()
    transient = [
        "kimi at capacity",
        "node at capacity: 5 active runs, node max 5",
        f"waiting: provider_quota until {_iso(NOW + 30 * 60)}",
        f"{SKIP_REASON_DISK_FULL}: /data at 99% (pause 95%)",
    ]
    for index, reason in enumerate(transient, start=1):
        launcher._skip(entry, reason)
        clock.now = NOW + index * 30 * 60  # hours of transient waits
    for reason in transient:
        launcher._skip(entry, reason)
    assert _events(root, "queue.needs_review") == []
    got = store.get(entry.queue_id)
    assert got.needs_review is False
    assert got.needs_review_event_at is None
    assert got.status == "pending"
    assert len(got.skip_reasons) == 2 * len(transient)  # every skip still recorded as today


def test_transient_wait_then_permanent_skip_ages_from_the_permanent_one(env) -> None:
    root, workspaces, store, supervisor, clock, make = env
    entry = _enqueue(store, workspaces / "scratch")
    reason = _not_a_repo_reason(workspaces / "scratch")
    launcher = make()
    launcher._skip(entry, "kimi at capacity")  # transient, long ago
    clock.now = NOW + 60 * 60
    launcher._skip(entry, reason)  # permanent starts NOW
    clock.now = NOW + 60 * 60 + PERMANENT_SKIP_REVIEW_SECONDS - 1
    launcher._skip(entry, reason)
    assert _events(root, "queue.needs_review") == []
    clock.now = NOW + 60 * 60 + PERMANENT_SKIP_REVIEW_SECONDS + 1
    launcher._skip(entry, reason)
    assert len(_events(root, "queue.needs_review")) == 1


def test_queue_list_shows_the_reason_and_the_flag(env) -> None:
    """The queue list renders ``to_dict()``: reason + needs_review are visible."""

    root, workspaces, store, supervisor, clock, make = env
    entry = _enqueue(store, workspaces / "scratch")
    reason = _not_a_repo_reason(workspaces / "scratch")
    launcher = make()
    launcher._skip(entry, reason)
    clock.now = NOW + PERMANENT_SKIP_REVIEW_SECONDS + 1
    launcher._skip(entry, reason)
    summary = _queue_entry_summary(store.get(entry.queue_id))
    assert summary["needs_review"] is True
    assert summary["reason"].startswith("needs_review: skipped for more than 10 minutes")
    assert "workspace_not_a_repo" in summary["reason"]
    assert summary["status"] == "pending"


def test_launcher_not_a_repo_refusal_is_flagged_after_the_window(env) -> None:
    """Through the real ``_launch`` guard refusal path, not just ``_skip``."""

    root, workspaces, store, supervisor, clock, make = env
    original = _cloned_subfolder(workspaces / "scratch")
    entry = _enqueue(store, original)
    launcher = make()
    asyncio.run(launcher.tick())
    skipped = store.get(entry.queue_id)
    assert skipped.status == "pending"
    assert skipped.skip_reasons[-1] == _not_a_repo_reason(original)
    assert skipped.reason == _not_a_repo_reason(original)
    assert skipped.needs_review is False
    assert supervisor.calls == 0
    # the window passes with the same permanent refusal on every pass
    clock.now = NOW + PERMANENT_SKIP_REVIEW_SECONDS + 1
    asyncio.run(launcher.tick())
    flagged = store.get(entry.queue_id)
    assert flagged.needs_review is True
    assert flagged.status == "pending"
    assert flagged.reason.startswith("needs_review:")
    assert len(_events(root, "queue.needs_review")) == 1
    assert supervisor.calls == 0  # never launched, never auto-failed


def test_guard_refusal_site_is_flagged_after_the_window(env) -> None:
    """The ``workspace base refused`` site (guard refusal) is covered too."""

    root, workspaces, store, supervisor, clock, make = env
    repo = _repo(workspaces / "repo")
    # a non-default branch with an OPEN PR: the guard refuses every pass
    _git(repo, "checkout", "-q", "-b", "feat/x")
    (repo / "f.txt").write_text("f\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "f")
    entry = _enqueue(store, repo)
    launcher = Launcher(
        supervisor, store, queue_config=_config(), probe_open_pr=lambda r, b: "#1 'other task' https://example.invalid"
    )
    asyncio.run(launcher.tick())
    first = store.get(entry.queue_id)
    assert first.status == "pending"
    assert first.skip_reasons[-1].startswith("workspace base refused:")
    assert first.needs_review is False
    clock.now = NOW + PERMANENT_SKIP_REVIEW_SECONDS + 1
    asyncio.run(launcher.tick())
    flagged = store.get(entry.queue_id)
    assert flagged.needs_review is True
    assert flagged.status == "pending"
    assert flagged.reason.startswith("needs_review:")
    [event] = _events(root, "queue.needs_review")
    assert event["reason"].startswith("workspace base refused:")


def test_needs_review_survives_disk_round_trip(env) -> None:
    root, workspaces, store, supervisor, clock, make = env
    entry = _enqueue(store, workspaces / "scratch")
    reason = _not_a_repo_reason(workspaces / "scratch")
    make()._skip(entry, reason)
    clock.now = NOW + PERMANENT_SKIP_REVIEW_SECONDS + 1
    make()._skip(entry, reason)
    reloaded = QueueStore(root).get(entry.queue_id)
    assert reloaded is not None
    assert reloaded.needs_review is True
    assert reloaded.needs_review_event_at == NOW + PERMANENT_SKIP_REVIEW_SECONDS + 1
    assert reloaded.last_skip_at == NOW


def test_legacy_entry_without_new_fields_loads() -> None:
    legacy = {
        "queue_id": "q-legacy",
        "name": "old",
        "task": "t",
        "workspace": "./w",
        "max_rounds": 3,
        "trio": "kimi",
        "priority": 0,
        "requested_by": "ci",
        "retry_of": "q-older",
        "attempt": 2,
    }
    entry = QueueEntry.from_dict(legacy)
    assert entry.last_skip_at is None
    assert entry.last_skip_reason is None
    assert entry.needs_review_event_at is None
    assert entry.original_workspace is None


# =============================================================================
# Postgres backend: the same decision, the same columns
# =============================================================================


class _FakeCursor:
    def __init__(self, conn: "_FakeConn") -> None:
        self.conn = conn
        self._result: list[tuple[Any, ...]] = []

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.statements.append((sql, params))
        text = " ".join(sql.split())
        cols = pg_queue._QUEUE_COLUMNS
        if text.startswith("INSERT INTO harness.queue ("):
            row = tuple(params)
            self.conn.rows[row[0]] = row
            self._result = []
        elif text.startswith("UPDATE harness.queue SET"):
            row = tuple(params[: len(cols)])
            self.conn.rows[params[-1]] = row
            self._result = []
        elif text.startswith("SELECT") and "FROM harness.queue WHERE queue_id" in text:
            row = self.conn.rows.get(params[0])
            self._result = [row] if row else []
        elif text.startswith("SELECT") and "FROM harness.queue" in text and "WHERE" not in text:
            self._result = list(self.conn.rows.values())
        else:
            self._result = []

    def fetchone(self) -> Any:
        return self._result[0] if self._result else None

    def fetchall(self) -> list[Any]:
        return list(self._result)

    def close(self) -> None:
        self.conn.closed_cursors += 1


class _FakeConn:
    def __init__(self) -> None:
        self.statements: list[tuple[str, Any]] = []
        self.rows: dict[str, tuple[Any, ...]] = {}
        self.commits = 0
        self.rollbacks = 0
        self.closed_cursors = 0

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


@pytest.fixture()
def fake_store(tmp_path: Path):
    conn = _FakeConn()
    with patch("lh_harness.pg_queue._pg_connect", return_value=conn):
        store = pg_queue.PgQueueStore("postgresql://fake/scratch")
    return store, conn


def test_pg_migration_011_adds_the_columns_in_the_committed_unit(fake_store) -> None:
    store, conn = fake_store
    applied = [sql for sql, params in conn.statements if params is None]
    assert any("migration 011" in sql and "last_skip_at DOUBLE PRECISION" in sql for sql in applied)
    assert any("original_workspace TEXT" in sql for sql in applied)
    assert conn.commits >= 1 and conn.rollbacks == 0
    for column in ("last_skip_at", "last_skip_reason", "needs_review_event_at", "original_workspace"):
        assert column in pg_queue._QUEUE_COLUMNS


def test_pg_case_b_requeue_writes_fresh_workspace_and_original(fake_store, tmp_path: Path) -> None:
    store, conn = fake_store
    workspaces = tmp_path / "workspaces"
    workspaces.mkdir()
    original = _cloned_subfolder(workspaces / "task")
    entry = store.create(
        {"name": "t", "task": "t", "workspace": str(original), "trio": "kimi", "requested_by": "ci"}
    )
    store.mark_failed(entry.queue_id, "provider_stall")
    successor = store.requeue(entry.queue_id, "provider_stall", workspace_root=workspaces)
    assert successor is not None
    row = dict(zip(pg_queue._QUEUE_COLUMNS, conn.rows[successor.queue_id]))
    assert row["workspace"] == str(workspaces / "task-r2")
    assert row["original_workspace"] == str(original)
    read = store.get(successor.queue_id)
    assert read is not None
    assert read.workspace == str(workspaces / "task-r2")
    assert read.original_workspace == str(original)
    assert original.is_dir()


def test_pg_case_a_repo_requeue_keeps_workspace(fake_store, tmp_path: Path) -> None:
    store, conn = fake_store
    workspaces = tmp_path / "workspaces"
    repo = _repo(workspaces / "repo")
    entry = store.create(
        {"name": "t", "task": "t", "workspace": str(repo), "trio": "kimi", "requested_by": "ci",
         "continue_branch": True}
    )
    store.mark_failed(entry.queue_id, "provider_stall")
    successor = store.requeue(entry.queue_id, "provider_stall", workspace_root=workspaces)
    assert successor is not None
    row = dict(zip(pg_queue._QUEUE_COLUMNS, conn.rows[successor.queue_id]))
    assert row["workspace"] == str(repo)
    assert row["original_workspace"] is None
    assert row["continue_branch"] is True
    read = store.get(successor.queue_id)
    assert read is not None and read.workspace == str(repo) and read.original_workspace is None


def test_pg_record_skip_stamps_and_ages(fake_store) -> None:
    store, conn = fake_store
    entry = store.create(
        {"name": "t", "task": "t", "workspace": "/w", "trio": "kimi", "requested_by": "ci"}
    )
    reason = _not_a_repo_reason(Path("/w"))
    store.record_skip(entry.queue_id, reason)
    read = store.get(entry.queue_id)
    assert read is not None
    assert read.last_skip_reason == reason
    assert isinstance(read.last_skip_at, float) and read.last_skip_at > 0
    row = dict(zip(pg_queue._QUEUE_COLUMNS, conn.rows[entry.queue_id]))
    assert row["last_skip_reason"] == reason
    assert isinstance(row["last_skip_at"], float)
    # a flag written by the launcher round-trips too
    read.needs_review = True
    read.needs_review_event_at = 123.5
    store.update(read)
    again = store.get(entry.queue_id)
    assert again is not None and again.needs_review is True and again.needs_review_event_at == 123.5


def test_pg_row_values_for_a_legacy_entry_are_null() -> None:
    entry = QueueEntry(
        queue_id="q-1", name="n", task="t", workspace="w", max_rounds=3, trio="kimi",
        priority=1, requested_by="ci", attempt=0, wait_reason="orphan label",
    )
    values = dict(zip(pg_queue._QUEUE_COLUMNS, pg_queue._entry_values(entry)))
    assert values["last_skip_at"] is None
    assert values["last_skip_reason"] is None
    assert values["needs_review_event_at"] is None
    assert values["original_workspace"] is None
    assert len(pg_queue._entry_values(entry)) == len(pg_queue._QUEUE_COLUMNS)
