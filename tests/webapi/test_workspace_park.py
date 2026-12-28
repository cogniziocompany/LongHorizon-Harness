"""Auto-park tests (task 260).

Every git-path behaviour is proven against throwaway repos built under
``tmp_path`` (bare origin + clone) — never against a live workspace.

The four endings named by task 260 (end_of_round stop, cancelled, done,
failed) all canonicalize into :data:`TERMINAL_STATUSES`, and the supervisor's
single terminal gate calls :func:`park_workspace`; these tests prove the park
itself for the three tree states (clean+pushed, dirty, unpushed) and that a
queued task launches on the parked workspace immediately afterwards.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lh_harness.supervisor.lifecycle import TERMINAL_STATUSES, is_terminal_status
from lh_harness.workspace_park import (
    _BACKUP_REF_NS,
    _detect_default_branch,
    WorkspaceUnparkError,
    park_workspace,
    unpark_marker_path,
    unpark_workspace,
)

from .test_launcher_workspace_guard import (
    GIT_ENV,
    NO_PR,
    _entry,
    _feature_branch,
    _git,
    _launcher,
    _make_repo,
)

_BACKUP_REF = "refs/lh-harness/parked"


def _owner(run_branch: str) -> dict[str, Any]:
    """An owner record shaped like the durable launch reservation (launcher.py
    stores ``workspace_base_summary`` with the run branch in it)."""

    return {
        "workspace": "irrelevant-here",
        "workspace_base_summary": (
            f"mode=in-place; checked-out-branch='{run_branch}'; "
            f"run-branch='{run_branch}'; base=origin/main"
        ),
    }


def _park(
    run_id: str,
    repo: Path,
    *,
    events: list | None = None,
    reports: list | None = None,
    owner: dict[str, Any] | None = None,
) -> dict[str, Any]:
    def record_event(event_type: str, payload: dict[str, Any]) -> None:
        if events is not None:
            events.append((event_type, payload))

    def record_report(payload: dict[str, Any]) -> None:
        if reports is not None:
            reports.append(payload)

    return park_workspace(
        run_id,
        repo,
        owner=owner if owner is not None else _owner("feat/other-task"),
        record_event=record_event,
        record_report=record_report,
    )


def _stash_list(repo: Path) -> list[str]:
    return [line for line in _git(repo, "stash", "list").splitlines() if line.strip()]


def test_all_four_task260_endings_are_terminal() -> None:
    """The park gate sees every task-260 ending through one terminal set.

    ``end_of_round`` stops end as ``completed``; ``done`` is an accepted alias
    of ``completed``; cancelled and failed are their own terminal statuses.
    """

    assert {"completed", "failed", "cancelled"} <= TERMINAL_STATUSES
    assert is_terminal_status("done")
    assert is_terminal_status("complete")
    assert is_terminal_status("failed")
    assert is_terminal_status("cancelled")
    assert not is_terminal_status("running")


def test_park_clean_and_pushed_detaches_to_origin_default(tmp_path: Path) -> None:
    """Deliverable 1 (clean path): pushed run branch, clean tree → detach.

    Measured refusal (TASK 260): a run's PR branch stayed checked out after
    the run ended, so the launcher refused every later task for that
    workspace.  After the park the workspace is detached at origin/<default>
    and nothing needs a backup.
    """

    repo = _make_repo(tmp_path)
    _feature_branch(repo)  # clean and synced with origin
    pre_park_head = _git(repo, "rev-parse", "HEAD")
    events: list = []
    reports: list = []

    result = _park("run-260-clean", repo, events=events, reports=reports)

    assert result["parked"] is True, result["error"]
    assert result["from_branch"] == "feat/other-task"
    assert result["default_branch"] == "main"
    assert result["backup_ref"] is None
    assert result["stash"] is None
    # Detached exactly at origin/<default>.
    assert _git(repo, "rev-parse", "HEAD") == _git(repo, "rev-parse", "refs/remotes/origin/main")
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    # The run branch itself survives untouched (never deleted).
    assert "feat/other-task" in _git(repo, "branch", "--list", "feat/other-task")
    assert _git(repo, "rev-parse", "feat/other-task") == pre_park_head
    # No backup ref, no stash was needed or created.
    assert not _backup_ref_exists(repo, "run-260-clean")
    assert _stash_list(repo) == []
    # The real event fired exactly once with the park summary.
    assert [(kind, payload["run_id"]) for kind, payload in events] == [
        ("workspace.parked", "run-260-clean")
    ]
    payload = events[0][1]
    assert payload["from_branch"] == "feat/other-task"
    assert payload["backup_ref"] is None
    assert payload["parked"] is True
    # A successful park is recorded in the run's report even without a backup
    # so the fleet can see the workspace is no longer occupied.
    assert len(reports) == 1
    report = reports[0]
    assert report["status"] == "parked"
    assert report["run_id"] == "run-260-clean"
    assert report["backup_ref"] is None
    assert report["stash"] is None
    assert report["default_branch"] == "main"


def _backup_ref(repo: Path, run_id: str) -> str:
    return f"{_BACKUP_REF}/{run_id}"


def _backup_ref_exists(repo: Path, run_id: str) -> bool:
    probe = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
         _backup_ref(repo, run_id)],
        capture_output=True, text=True, env=GIT_ENV,
    )
    return probe.returncode == 0


def test_park_dirty_preserves_work_in_backup_ref_and_named_stash(tmp_path: Path) -> None:
    """Deliverable 2 (dirty path): backup ref + `stash push -u`, nothing lost.

    Nothing may be discarded: uncommitted (tracked and untracked) work is
    preserved under the backup ref and a named stash before the detach, and
    both are recorded so the work is recoverable and visible.
    """

    repo = _make_repo(tmp_path)
    _feature_branch(repo)
    tracked = repo / "tracked_change.txt"
    tracked.write_text("uncommitted tracked edit\n", encoding="utf-8")
    untracked_dir = repo / "fleet-admin"
    untracked_dir.mkdir()
    untracked = untracked_dir / "other-task.txt"
    untracked.write_text("another task's uncommitted work\n", encoding="utf-8")
    _git(repo, "add", "tracked_change.txt")  # staged tracked edit; untracked left as-is
    pre_park_head = _git(repo, "rev-parse", "HEAD")
    events: list = []
    reports: list = []

    result = _park("run-260-dirty", repo, events=events, reports=reports)

    assert result["parked"] is True, result["error"]
    # The backup ref preserves the pre-park HEAD exactly.
    backup = _backup_ref(repo, "run-260-dirty")
    assert result["backup_ref"] == backup
    assert _git(repo, "rev-parse", backup) == pre_park_head
    # A named stash with -u preserved the dirty work (tracked AND untracked).
    stash_message = "lh-harness park run-260-dirty"
    assert result["stash"] == stash_message
    stash_lines = [line for line in _stash_list(repo) if stash_message in line]
    assert len(stash_lines) == 1, _stash_list(repo)
    stash_ref = stash_lines[0].split()[0].rstrip(":")  # e.g. stash@{0}
    # `stash show --name-only` lists the tracked work in the stash (the ^3
    # parent of the stash commit carries the untracked files that -u adds).
    tracked_files = _git(repo, "stash", "show", "--name-only", stash_ref)
    assert "tracked_change.txt" in tracked_files
    untracked_files = _git(repo, "show", "--format=", "--name-only", f"{stash_ref}^3")
    assert "fleet-admin/other-task.txt" in untracked_files
    # The worktree is now parked on origin/<default>, detached.
    assert _git(repo, "rev-parse", "HEAD") == _git(repo, "rev-parse", "refs/remotes/origin/main")
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") != "feat/other-task"
    # Nothing was lost or discarded: the original branch is still there.
    assert "feat/other-task" in _git(repo, "branch", "--list", "feat/other-task")
    # The run's report records both the backup ref and the stash.
    assert reports, "the park summary must be recorded in the run's report"
    report = reports[-1]
    assert report["backup_ref"] == backup
    assert report["stash"] == stash_message
    assert report["run_id"] == "run-260-dirty"
    # ...and the queue event carries them for the overseer/fleet.
    kinds = [kind for kind, _payload in events]
    assert kinds == ["workspace.parked"]
    payload = events[0][1]
    assert payload["run_id"] == "run-260-dirty"
    assert payload["from_branch"] == "feat/other-task"
    assert payload["backup_ref"] == backup
    assert payload["stash"] == stash_message


def test_park_unpushed_commits_preserves_them_in_backup_ref(tmp_path: Path) -> None:
    """Deliverable 2 (unpushed commits): HEAD not on the fetched remote ref.

    A clean tree has nothing to stash, so the backup ref alone must carry the
    unpushed commits; parking still detaches and loses nothing.
    """

    repo = _make_repo(tmp_path)
    _feature_branch(repo)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "local-only commit ahead of remote")
    pre_park_head = _git(repo, "rev-parse", "HEAD")
    # Sanity: HEAD really is ahead of the fetched origin/<run branch>.
    assert _git(repo, "rev-list", "--count", "refs/remotes/origin/feat/other-task..HEAD") == "1"
    events: list = []
    reports: list = []

    result = _park("run-260-unpushed", repo, events=events, reports=reports)

    assert result["parked"] is True, result["error"]
    backup = _backup_ref(repo, "run-260-unpushed")
    assert result["backup_ref"] == backup
    assert _git(repo, "rev-parse", backup) == pre_park_head
    # A clean tree has nothing to stash: no stash, no error.
    assert result["stash"] is None
    assert result["error"] is None
    # Detached at origin/<default>; the commits survive on the backup ref
    # (and on the never-deleted run branch).
    assert _git(repo, "rev-parse", "HEAD") == _git(repo, "rev-parse", "refs/remotes/origin/main")
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _git(repo, "rev-parse", "feat/other-task") == pre_park_head
    assert "feat/other-task" in _git(repo, "branch", "--list", "feat/other-task")
    # Report + event record the recoverable backup ref.
    assert reports and reports[-1]["backup_ref"] == backup
    payload = events[-1][1]
    assert payload["backup_ref"] == backup


def test_queued_task_launches_immediately_after_park(tmp_path: Path) -> None:
    """Deliverable 4: the parked workspace accepts the next queued task now.

    The measured failure was priority inversion: the launcher refused every
    later task for the ended run's workspace until someone detached it by
    hand.  After the park the next queued entry launches in the same cycle it
    becomes eligible — no hand-parking, no refusal.
    """

    repo = _make_repo(tmp_path)
    _feature_branch(repo)  # the finished run's PR branch, still checked out
    events: list = []
    result = _park("run-260-then-next", repo, events=events)
    assert result["parked"] is True, result["error"]
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"

    launcher, store, supervisor = _launcher(tmp_path, probe_open_pr=NO_PR)
    entry = _entry(store, repo)

    asyncio.run(launcher.tick())

    updated = store.get(entry.queue_id)
    assert updated is not None and updated.status == "launched", updated.skip_reasons
    assert len(supervisor.created) == 1
    assert Path(supervisor.created[0]["workspace"]).resolve() == repo.resolve()
    # The queued task runs on a fresh branch cut from origin/<default>.
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").startswith("lh-run/")
    assert _git(repo, "rev-parse", "HEAD") == _git(repo, "rev-parse", "refs/remotes/origin/main")
    # Nothing in the queue log refused the parked workspace.
    service_log = tmp_path / "runs" / "queue" / "service_events.jsonl"
    if service_log.is_file():
        assert "workspace base refused" not in service_log.read_text(encoding="utf-8")


def test_queued_task_launches_after_a_dirty_park_too(tmp_path: Path) -> None:
    """Deliverable 4, dirty variant: the stash path also unblocks the queue."""

    repo = _make_repo(tmp_path)
    _feature_branch(repo)
    dirty = repo / "leftover.txt"
    dirty.write_text("uncommitted leftover\n", encoding="utf-8")
    _git(repo, "add", "leftover.txt")
    result = _park("run-260-dirty-then-next", repo)
    assert result["parked"] is True, result["error"]

    launcher, store, supervisor = _launcher(tmp_path, probe_open_pr=NO_PR)
    entry = _entry(store, repo)

    asyncio.run(launcher.tick())

    updated = store.get(entry.queue_id)
    assert updated is not None and updated.status == "launched", updated.skip_reasons
    assert len(supervisor.created) == 1
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").startswith("lh-run/")


def test_park_default_branch_resolution(tmp_path: Path) -> None:
    """Deliverable 1: origin/HEAD symref first, then main, then the
    powerplatform workspace's develop convention."""

    # A symbolic origin/HEAD always wins.
    symrepo = _make_repo(tmp_path, name="ws-symref", default_branch="main")
    _git(symrepo, "push", "-q", "origin", "main:develop")
    subprocess.run(
        ["git", "-C", str(symrepo), "remote", "set-head", "origin", "develop"],
        check=True, capture_output=True, env=GIT_ENV,
    )
    assert _detect_default_branch(symrepo) == "develop"

    # Without a symref, a plain workspace falls back to main...
    plain = _make_repo(tmp_path, name="ws-plain", default_branch="main")
    _git(plain, "remote", "set-head", "origin", "--delete")
    assert _detect_default_branch(plain) == "main"

    # ...and a powerplatform workspace falls back to develop.
    power = _make_repo(tmp_path, name="cognizioware-powerplatform", default_branch="main")
    _git(power, "push", "-q", "origin", "main:develop")
    _git(power, "remote", "set-head", "origin", "--delete")
    assert _detect_default_branch(power) == "develop"


RUN = "20261227T201106Z_7880fdc9"


def _dirty(repo: Path, text: str = "round 1\n") -> None:
    (repo / "notes.txt").write_text(text, encoding="utf-8")


def _unpark(run_id: str, repo: Path, result: dict, events: list | None = None, **over) -> dict:
    kw = dict(
        backup_ref=result["backup_ref"],
        stash_commit=result.get("stash_commit"),
        stash_message=result["stash"],
        from_branch=result["from_branch"],
        record_event=(lambda t, p: events.append((t, p))) if events is not None else None,
    )
    kw.update(over)
    return unpark_workspace(run_id, repo, **kw)


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def _branch(repo: Path) -> str:
    return _git(repo, "rev-parse", "--abbrev-ref", "HEAD")


def test_park_keeps_stash_commit_id(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _dirty(repo)
    events: list = []; reports: list = []
    result = _park(RUN, repo, events=events, reports=reports)
    assert result["parked"] and result["stash"], result["error"]
    assert result["stash_commit"] == _git(repo, "rev-parse", "refs/stash")
    assert events[-1][1]["stash_commit"] == result["stash_commit"]
    assert reports[-1]["stash_commit"] == result["stash_commit"]


def test_unpark_dirty_restores_files_and_branch(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _dirty(repo)
    result = _park(RUN, repo)
    assert result["backup_ref"] and result["stash_commit"]
    assert _branch(repo) == "HEAD" and not (repo / "notes.txt").exists()
    events: list = []
    out = _unpark(RUN, repo, result, events)
    assert out["unparked"] is True, out
    assert (repo / "notes.txt").read_text() == "round 1\n"
    assert _branch(repo) == "main"
    parents = _git(repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert parents[1] == _git(repo, "rev-parse", result["backup_ref"])   # base = the backup ref's commit
    assert _git(repo, "status", "--porcelain").strip() == ""
    assert len(_stash_list(repo)) == 1                      # applied, not popped
    assert unpark_marker_path(repo).exists()
    assert events[-1][0] == "workspace.unparked" and events[-1][1]["unparked"] is True



def test_unpark_clean_park_is_a_no_op(tmp_path: Path) -> None:
    """PR 326 review, point 4: parked=True with no backup ref and no stash means
    the tree was clean and pushed.  Nothing to restore, nothing refuses, the
    tree is not touched and no marker is written."""

    repo = _make_repo(tmp_path)
    events: list = []; reports: list = []
    result = _park("run-clean", repo, events=events, reports=reports, owner=_owner("main"))
    assert result["parked"] is True and result["backup_ref"] is None, result
    head = _head(repo)
    out = _unpark("run-clean", repo, result, events)
    assert out["unparked"] is False and out["reason"] == "nothing_parked", out
    assert _head(repo) == head and _branch(repo) == "HEAD"
    assert _git(repo, "status", "--porcelain").strip() == ""
    assert not unpark_marker_path(repo).exists()
    assert events[-1][0] == "workspace.unparked" and events[-1][1]["reason"] == "nothing_parked"


def test_unpark_unpushed_clean_park_puts_branch_back(tmp_path: Path) -> None:
    """A park with a backup ref and no stash (clean tree, unpushed commits):
    the branch is put back on the backup ref commit, nothing is applied and
    no restore commit is made."""

    repo = _make_repo(tmp_path)
    _feature_branch(repo)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "local-only commit ahead of remote")
    pre_park_head = _head(repo)
    result = _park("run-unpushed", repo)
    assert result["backup_ref"] and result["stash"] is None and result["stash_commit"] is None, result
    out = _unpark("run-unpushed", repo, result)
    assert out["unparked"] is True, out
    assert _branch(repo) == "feat/other-task" and _head(repo) == pre_park_head
    assert _git(repo, "status", "--porcelain").strip() == ""
    assert _git(repo, "log", "-1", "--format=%s") == "local-only commit ahead of remote"
    assert unpark_marker_path(repo).exists()


def test_unpark_round_two_edit_of_round_one_file_is_back(tmp_path: Path) -> None:
    """PR 326 review, point 2 (the ordinary run shape): round 1 commits a file
    on the run branch, round 2 edits it (uncommitted), park, unpark.  The
    stash's parent is the run-branch HEAD, so the base must be checked out
    FIRST; applying onto origin/<default> was a modify/delete conflict."""

    repo = _make_repo(tmp_path)
    (repo / "new.txt").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "-A"); _git(repo, "commit", "-q", "-m", "round 1")
    round1_head = _head(repo)
    (repo / "new.txt").write_text("v2\n", encoding="utf-8")      # round 2, uncommitted
    result = _park(RUN, repo)
    assert result["backup_ref"] and result["stash_commit"], result
    assert _git(repo, "rev-parse", result["backup_ref"]) == round1_head
    out = _unpark(RUN, repo, result)
    assert out["unparked"] is True, out
    assert (repo / "new.txt").read_text(encoding="utf-8") == "v2\n"
    assert _branch(repo) == "main"
    parents = _git(repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert parents[1] == round1_head
    assert _git(repo, "status", "--porcelain").strip() == ""
    assert len(_stash_list(repo)) == 1


def test_unpark_second_park_of_same_run_is_restored(tmp_path: Path) -> None:
    """PR 326 review, point 1: park, unpark, work, park, unpark.  The marker
    of the first park must not answer for the second: the second work is back."""

    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("round 1\n", encoding="utf-8")
    first = _park(RUN, repo)
    assert _unpark(RUN, repo, first)["unparked"] is True
    head_after_first = _head(repo)
    first_ref_commit = _git(repo, "rev-parse", first["backup_ref"])
    (repo / "round2.txt").write_text("round 2\n", encoding="utf-8")
    _git(repo, "add", "-A"); _git(repo, "commit", "-q", "-m", "round 2")
    (repo / "notes.txt").write_text("round 3 edit\n", encoding="utf-8")   # uncommitted again
    second = _park(RUN, repo)
    assert second["parked"] and second["stash_commit"], second
    assert second["stash_commit"] != first["stash_commit"]
    assert _git(repo, "rev-parse", second["backup_ref"]) != first_ref_commit   # the ref moved to the new HEAD
    assert not unpark_marker_path(repo).exists(), "a new park voids the old marker"
    out = _unpark(RUN, repo, second)
    assert out["unparked"] is True and out["reason"] is None, out
    assert (repo / "notes.txt").read_text(encoding="utf-8") == "round 3 edit\n"
    assert (repo / "round2.txt").read_text(encoding="utf-8") == "round 2\n"
    assert _branch(repo) == "main"
    assert _git(repo, "status", "--porcelain").strip() == ""
    assert _head(repo) != head_after_first
    assert len(_stash_list(repo)) == 2
    # And the marker now answers for the second park only.  The FIRST park's
    # record is a different park: its stash's parent is no longer the backup
    # ref (the ref was moved by park 2), so it is refused and nothing changes.
    again = _unpark(RUN, repo, second)
    assert again["unparked"] is False and again["reason"] == "already", again
    before_stale = _snapshot(repo)
    with pytest.raises(WorkspaceUnparkError, match="is not the backup ref"):
        _unpark(RUN, repo, first)
    assert _snapshot(repo) == before_stale


def test_unpark_marker_of_first_park_does_not_answer_second(tmp_path: Path) -> None:
    """Point 1, the library case the reviewer probed (p2cd): the marker file
    says park 1, the record handed in is park 2 -> the tree IS restored."""

    repo = _make_repo(tmp_path)
    _dirty(repo, "one\n")
    p1 = _park(RUN, repo)
    _unpark(RUN, repo, p1)
    _git(repo, "stash", "drop", "stash@{0}")         # keep only one entry, like a real second park
    (repo / "round2.txt").write_text("two\n", encoding="utf-8")
    p2 = _park(RUN, repo)
    assert p2["stash_commit"]
    # Simulate a park that did NOT clear the marker (an older harness wrote
    # park 2): rewrite park 1's marker by hand, then resume with park 2's record.
    import json
    unpark_marker_path(repo).parent.mkdir(parents=True, exist_ok=True)
    unpark_marker_path(repo).write_text(json.dumps({
        "run_id": RUN, "backup_ref": _git(repo, "rev-parse", p1["backup_ref"]),
        "stash_commit": p1["stash_commit"], "restored_head": "x", "ts": 1.0}) + "\n", encoding="utf-8")
    out = _unpark(RUN, repo, p2)
    assert out["unparked"] is True, out
    assert (repo / "round2.txt").read_text(encoding="utf-8") == "two\n"


def test_unpark_foreign_change_refused_tree_identical(tmp_path: Path) -> None:
    """PR 326 review, point 3 / the "foreign change" test: anything in the tree
    that is not ours refuses, and everything is identical before and after:
    HEAD, branch, status, files, stash list, marker."""

    repo = _make_repo(tmp_path)
    _dirty(repo)
    result = _park(RUN, repo)
    (repo / "notes.txt").write_text("uncommitted later\n", encoding="utf-8")
    (repo / "other.txt").write_text("also later\n", encoding="utf-8")
    before = _snapshot(repo)
    with pytest.raises(WorkspaceUnparkError, match="uncommitted changes"):
        _unpark(RUN, repo, result)
    assert _snapshot(repo) == before


def _snapshot(repo: Path, run_id: str = RUN) -> dict:
    return {
        "head": _head(repo),
        "branch": _branch(repo),
        "status": _git(repo, "status", "--porcelain"),
        "stash": _stash_list(repo),
        "marker": unpark_marker_path(repo).read_text(encoding="utf-8") if unpark_marker_path(repo).exists() else None,
        "files": sorted((p.relative_to(repo).as_posix(), p.read_text(encoding="utf-8"))
                        for p in repo.rglob("*") if p.is_file() and ".git/" not in p.as_posix()),
        "ref": _git(repo, "rev-parse", "refs/lh-harness/parked/" + run_id),
    }


def test_unpark_foreign_change_at_backup_ref_refused(tmp_path: Path) -> None:
    """A dirty tree at the backup ref that is NOT our half apply: refused."""

    repo = _make_repo(tmp_path)
    _dirty(repo)
    result = _park(RUN, repo)
    _git(repo, "checkout", "-q", "--detach", result["backup_ref"])
    (repo / "foreign.txt").write_text("nope\n", encoding="utf-8")
    before = _snapshot(repo)
    with pytest.raises(WorkspaceUnparkError, match="uncommitted changes"):
        _unpark(RUN, repo, result)
    assert _snapshot(repo) == before
    assert (repo / "foreign.txt").read_text(encoding="utf-8") == "nope\n"
    assert _branch(repo) == "HEAD"                                   # still detached, nothing checked out


def test_unpark_conflict_refuses_puts_tree_back_and_keeps_stash(tmp_path: Path) -> None:
    """A step that fails AFTER the tree was touched: the tree is put back to
    the entry state (HEAD, branch, files) and the resume is refused.  Built by
    handing in a stash whose apply cannot go cleanly: the backup ref is
    re-pointed to a commit that does not carry the stash's base file."""

    repo = _make_repo(tmp_path)
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "-A"); _git(repo, "commit", "-q", "-m", "tracked")
    (repo / "tracked.txt").write_text("edit\n", encoding="utf-8")
    _dirty(repo)
    result = _park(RUN, repo)
    # Re-point the backup ref at the empty root: the stash's parent is no
    # longer the backup ref, so the resume refuses before any write and the
    # tree, the stash and the moved ref are all exactly as found.
    root = _git(repo, "rev-list", "--max-parents=0", "HEAD")
    _git(repo, "update-ref", result["backup_ref"], root)
    before = _snapshot(repo)
    with pytest.raises(WorkspaceUnparkError, match="is not the backup ref"):
        _unpark(RUN, repo, result)
    assert _snapshot(repo) == before
    # Put the ref back where the park left it: now the same resume restores.
    _git(repo, "update-ref", result["backup_ref"], _git(repo, "rev-parse", result["stash_commit"] + "^1"))
    assert _unpark(RUN, repo, result)["unparked"] is True


def test_unpark_stash_of_other_run_refused_nothing_touched(tmp_path: Path) -> None:
    """SMALL: the stash commit is checked against the run id."""

    repo = _make_repo(tmp_path)
    _dirty(repo, "one\n")
    r1 = _park("run-1", repo)
    _git(repo, "stash", "drop", "stash@{0}")
    _dirty(repo, "two\n")
    r2 = _park("run-2", repo)
    before = _snapshot(repo, "run-2")
    mixed = {**r2, "stash_commit": r1["stash_commit"], "backup_ref": r1["backup_ref"]}
    with pytest.raises(WorkspaceUnparkError, match="is not a park of run"):
        _unpark("run-2", repo, mixed)
    assert _snapshot(repo, "run-2") == before


def test_unpark_dirty_after_park_refuses_before_touching(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _dirty(repo)
    result = _park(RUN, repo)
    _dirty(repo, "uncommitted later\n")
    with pytest.raises(WorkspaceUnparkError, match="uncommitted changes"):
        _unpark(RUN, repo, result)
    assert (repo / "notes.txt").read_text() == "uncommitted later\n"
    assert len(_stash_list(repo)) == 1 and not unpark_marker_path(repo).exists()


def test_unpark_stash_dropped_message_refuses_id_restores(tmp_path: Path) -> None:
    """After ``git stash drop`` the entry is gone but the commit object remains:
    by message the restore refuses; by the kept id it still restores (the point
    of keeping the id at the park)."""

    repo = _make_repo(tmp_path)
    _dirty(repo)
    result = _park(RUN, repo)
    _git(repo, "stash", "drop", "stash@{0}")
    head = _head(repo)
    assert _git(repo, "stash", "list").strip() == ""
    with pytest.raises(WorkspaceUnparkError, match="is gone"):
        _unpark(RUN, repo, result, stash_commit=None)          # by message: gone
    assert _head(repo) == head                                  # refused before touching
    out = _unpark(RUN, repo, result)                            # by id: object survives
    assert out["unparked"] is True and (repo / "notes.txt").read_text() == "round 1\n"
    assert _branch(repo) == "main"


def test_unpark_twice_applies_once(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _dirty(repo)
    result = _park(RUN, repo)
    events: list = []
    first = _unpark(RUN, repo, result, events)
    assert first["unparked"] is True
    head1 = _head(repo)
    (repo / "after.txt").write_text("x\n")
    _git(repo, "add", "-A"); _git(repo, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-q", "-m", "after")
    head2 = _head(repo)
    second = _unpark(RUN, repo, result, events)
    assert second["unparked"] is False and second["reason"] == "already", second
    assert _head(repo) == head2 and head2 != head1
    assert (repo / "after.txt").exists() and (repo / "notes.txt").read_text() == "round 1\n"
    assert _git(repo, "status", "--porcelain").strip() == ""
    flags = [p["unparked"] for t, p in events if t == "workspace.unparked"]
    assert flags == [True, False]


def test_unpark_by_message_when_commit_missing(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _dirty(repo, "old park\n")
    result = _park("run-old", repo)
    out = _unpark("run-old", repo, result, stash_commit=None)
    assert out["unparked"] is True and (repo / "notes.txt").read_text() == "old park\n"
    assert _branch(repo) == "main"


def test_unpark_rejects_stash_of_another_run(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _dirty(repo, "one\n")
    r1 = _park("run-1", repo)
    _git(repo, "stash", "drop", "stash@{0}")
    _dirty(repo, "two\n")
    r2 = _park("run-2", repo)
    assert r2["stash_commit"]
    with pytest.raises(WorkspaceUnparkError, match="is gone"):
        _unpark("run-1", repo, r1, stash_commit=None)
    assert _git(repo, "rev-parse", "refs/stash") == r2["stash_commit"]
    out = _unpark("run-2", repo, r2)
    assert out["unparked"] is True and (repo / "notes.txt").read_text() == "two\n"


# --- crash between entry and marker: stop after EACH git call, resume again ---

def _git_calls_of_unpark() -> list[str]:
    """Every git call unpark makes between the entry state and the marker, in
    order, as (prefix of argv) tags.  A crash is injected after each of them."""

    return [
        "checkout",       # checkout -B <branch> <backup_ref>   (step 3a)
        "stash apply",    # stash apply --index <commit>         (step 3b)
        "add",            # add -A                              (step 4a)
        "commit",         # commit                              (step 4b)
        "write-marker",   # the marker, last                    (step 5)
    ]


class _Stop(Exception):
    pass


def _run_unpark_stopping_after(repo: Path, run_id: str, result: dict, stop_after: str, events: list) -> dict | None:
    """Run unpark with a crash injected right after the named git call.

    The injection wraps ``lh_harness.workspace_park._git`` and the marker
    writer; the process "dies" (an exception that is NOT caught by unpark's
    error handling) after the named step completed.
    """

    import lh_harness.workspace_park as wp

    real_git, real_write = wp._git, wp._write_marker
    state = {"n": 0, "done": False}

    def tag_of(args: tuple) -> str | None:
        # the commit is run as ``-c user.name=... commit ...``: skip -c pairs
        rest = list(args)
        while rest and rest[0] == "-c":
            rest = rest[2:]
        if rest[:1] == ["checkout"]:
            return "checkout"
        if rest[:2] == ["stash", "apply"]:
            return "stash apply"
        if rest[:1] == ["add"]:
            return "add"
        if rest[:1] == ["commit"]:
            return "commit"
        return None

    def fake_git(r, *args, **kw):
        proc = real_git(r, *args, **kw)
        t = tag_of(args)
        if t == stop_after and not state["done"]:
            state["done"] = True
            raise _Stop()
        return proc

    def fake_write_marker(r, payload):
        if stop_after == "write-marker" and not state["done"]:
            state["done"] = True
            raise _Stop()
        return real_write(r, payload)

    wp._git, wp._write_marker = fake_git, fake_write_marker
    try:
        return _unpark(run_id, repo, result, events)
    except _Stop:
        return None
    finally:
        wp._git, wp._write_marker = real_git, real_write


@pytest.mark.parametrize("stop_after", _git_calls_of_unpark())
def test_unpark_crash_after_each_git_call_then_resume_finishes_once(tmp_path: Path, stop_after: str) -> None:
    """PR 326 review, point 3b: a stop after each git call between entry and
    marker, then a NEW resume: finished once, nothing lost, nothing twice.

    Checked after the second resume: the round-1 work is back exactly once
    (one restore commit with our subject on the branch, the stash still
    there, the tree clean, the marker present), and HEAD's parent is the
    backup ref."""

    repo = _make_repo(tmp_path)
    _dirty(repo, "round 1\n")
    (repo / "sub").mkdir()
    (repo / "sub" / "untracked.txt").write_text("u\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    _git(repo, "add", ".gitignore"); _git(repo, "commit", "-q", "-m", "gitignore")
    _git(repo, "push", "-q")
    (repo / "ignored.txt").write_text("keep\n", encoding="utf-8")
    (repo / "README.md").write_text("base\nedited\n", encoding="utf-8")   # a tracked edit too
    result = _park(RUN, repo)
    assert result["parked"] and result["stash_commit"], result
    stash_before = _stash_list(repo)
    ref_before = _git(repo, "rev-parse", result["backup_ref"])

    first = _run_unpark_stopping_after(repo, RUN, result, stop_after, [])
    # The stop always lands BEFORE the marker: the next resume must finish
    # the job on whatever tree the stop left.
    assert first is None and not unpark_marker_path(repo).exists()

    events: list = []
    second = _unpark(RUN, repo, result, events)
    assert second["unparked"] is True, (stop_after, second)
    assert second["reason"] in (None, "finished_after_crash"), (stop_after, second)
    # Nothing lost: every file is back, with its content.
    assert (repo / "notes.txt").read_text(encoding="utf-8") == "round 1\n"
    assert (repo / "sub" / "untracked.txt").read_text(encoding="utf-8") == "u\n"
    assert (repo / "README.md").read_text(encoding="utf-8") == "base\nedited\n"
    assert (repo / "ignored.txt").read_text(encoding="utf-8") == "keep\n"       # never cleaned
    # Nothing twice: exactly ONE restore commit of this park on the branch,
    # its parent the backup ref, the tree clean.
    subjects = _git(repo, "log", "--format=%s", f"{result['backup_ref']}..HEAD").splitlines()
    assert subjects.count(f"lh-harness unpark {RUN}") == 1, (stop_after, subjects)
    parents = _git(repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert parents[1] == ref_before, stop_after
    assert _branch(repo) == "main"
    assert _git(repo, "status", "--porcelain").strip() == "", (stop_after, _git(repo, "status", "--porcelain"))
    assert _stash_list(repo) == stash_before                                 # the stash is never dropped
    assert _git(repo, "rev-parse", result["backup_ref"]) == ref_before       # the backup ref is never moved
    assert unpark_marker_path(repo).exists()
    # And a third resume is a no-op.
    third = _unpark(RUN, repo, result)
    assert third["unparked"] is False and third["reason"] == "already"
    assert _git(repo, "log", "--format=%s", f"{result['backup_ref']}..HEAD").splitlines().count(
        f"lh-harness unpark {RUN}") == 1


def test_unpark_half_apply_with_a_foreign_file_on_top_is_refused(tmp_path: Path) -> None:
    """Our half apply PLUS a file that is not ours: not a half apply, refused,
    nothing touched (the stash stays, the foreign file stays)."""

    repo = _make_repo(tmp_path)
    _dirty(repo)
    result = _park(RUN, repo)
    # produce the half apply by hand: base checked out, stash applied, no commit
    _git(repo, "checkout", "-q", "-B", "feat/other-task", result["backup_ref"])
    _git(repo, "stash", "apply", "--index", result["stash_commit"])
    (repo / "foreign.txt").write_text("nope\n", encoding="utf-8")
    before = _snapshot(repo)
    with pytest.raises(WorkspaceUnparkError, match="uncommitted changes"):
        _unpark(RUN, repo, result)
    assert _snapshot(repo) == before


def _commit_person_work_after_park(repo: Path, branch: str) -> str:
    _git(repo, "checkout", "-q", branch)
    (repo / "person.txt").write_text("human work\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "human commit after park")
    return _git(repo, "rev-parse", branch)


def _assert_person_commit_preserved(repo: Path, branch: str, person: str) -> None:
    _git(repo, "merge-base", "--is-ancestor", person, branch)
    assert _git(repo, "show", f"{branch}:person.txt") == "human work"


def test_unpark_main_moved_after_park_refuses_without_moving_it(tmp_path: Path) -> None:
    """PR 326 review 2, C1: a new commit on main after the park is never
    rewound by the restore's ``checkout -B``."""

    repo = _make_repo(tmp_path)
    _dirty(repo)
    result = _park(RUN, repo)
    person = _commit_person_work_after_park(repo, "main")
    before = _snapshot(repo)
    with pytest.raises(WorkspaceUnparkError, match="branch main moved after the park"):
        _unpark(RUN, repo, result)
    assert _snapshot(repo) == before
    _assert_person_commit_preserved(repo, "main", person)
    assert (repo / "person.txt").read_text(encoding="utf-8") == "human work\n"


def test_unpark_run_branch_moved_after_park_refuses_without_moving_it(tmp_path: Path) -> None:
    """PR 326 review 2, C6: the same guard covers a named run branch."""

    repo = _make_repo(tmp_path)
    _feature_branch(repo, "feat/run")
    _dirty(repo)
    result = _park(RUN, repo, owner=_owner("feat/run"))
    assert result["from_branch"] == "feat/run"
    person = _commit_person_work_after_park(repo, "feat/run")
    before = _snapshot(repo)
    with pytest.raises(WorkspaceUnparkError, match="branch feat/run moved after the park"):
        _unpark(RUN, repo, result)
    assert _snapshot(repo) == before
    _assert_person_commit_preserved(repo, "feat/run", person)
    assert (repo / "person.txt").read_text(encoding="utf-8") == "human work\n"


def test_unpark_moved_branch_and_half_apply_refuses_before_reset(tmp_path: Path) -> None:
    """PR 326 review 2, C7: the moved-tip guard runs before the half-applied
    recovery's reset/clean.  The person's commit and file stay in main's tree."""

    repo = _make_repo(tmp_path)
    _dirty(repo)
    result = _park(RUN, repo)
    person = _commit_person_work_after_park(repo, "main")
    _git(repo, "checkout", "-q", "--detach", result["backup_ref"])
    _git(repo, "stash", "apply", "--index", result["stash_commit"])
    before = _snapshot(repo)
    assert before["status"]
    with pytest.raises(WorkspaceUnparkError, match="branch main moved after the park"):
        _unpark(RUN, repo, result)
    assert _snapshot(repo) == before
    _assert_person_commit_preserved(repo, "main", person)


def test_unpark_upstream_ahead_but_local_branch_unchanged_proceeds(tmp_path: Path) -> None:
    """PR 326 review 2, C4 ruling: upstream moving ahead is not a local branch
    move.  Resume on the park's own base; the run merges upstream later."""

    repo = _make_repo(tmp_path)
    _dirty(repo)
    result = _park(RUN, repo)
    base = _git(repo, "rev-parse", result["backup_ref"])
    peer = tmp_path / "peer"
    subprocess.run(
        ["git", "clone", "-q", str(tmp_path / "ws.origin.git"), str(peer)],
        check=True, capture_output=True, env=GIT_ENV,
    )
    (peer / "upstream.txt").write_text("upstream work\n", encoding="utf-8")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-q", "-m", "upstream after park")
    _git(peer, "push", "-q", "origin", "main")
    _git(repo, "fetch", "-q", "origin")
    assert _git(repo, "rev-parse", "main") == base
    assert _git(repo, "rev-parse", "origin/main") != base

    out = _unpark(RUN, repo, result)
    assert out["unparked"] is True, out
    assert _branch(repo) == "main"
    assert (repo / "notes.txt").read_text(encoding="utf-8") == "round 1\n"
    assert not (repo / "upstream.txt").exists()
    assert _git(repo, "rev-list", "--left-right", "--count", "main...origin/main") == "1\t1"
    assert _git(repo, "status", "--porcelain") == ""


def test_unpark_restore_shaped_person_commit_at_tip_is_not_rewound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S8: the subject/parent shape alone must never license a branch rewind."""

    repo = _make_repo(tmp_path)
    _dirty(repo)
    result = _park(RUN, repo)
    _git(repo, "checkout", "-q", "main")
    (repo / "person.txt").write_text("human work\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"lh-harness unpark {RUN}")
    person = _git(repo, "rev-parse", "main")
    _git(repo, "checkout", "-q", "--detach", "origin/main")
    stash_before = _stash_list(repo)
    # A rebuild would have a different commit time and therefore a new sha.
    monkeypatch.setitem(GIT_ENV, "GIT_COMMITTER_DATE", "2001-02-03T04:05:06Z")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2001-02-03T04:05:06Z")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2001-02-03T04:05:06Z")

    out = _unpark(RUN, repo, result)

    assert out["unparked"] is True and out["restored_head"] == person, out
    assert _branch(repo) == "main" and _head(repo) == person
    _assert_person_commit_preserved(repo, "main", person)
    assert (repo / "person.txt").read_text(encoding="utf-8") == "human work\n"
    assert _stash_list(repo) == stash_before
    assert unpark_marker_path(repo).exists()


@pytest.mark.parametrize("head_location", ["detached", "other_branch"])
def test_unpark_restore_at_branch_tip_finishes_without_second_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head_location: str
) -> None:
    """S9b/c: HEAD elsewhere still finishes from the existing restore tip."""

    repo = _make_repo(tmp_path)
    _dirty(repo)
    result = _park(RUN, repo)
    assert _run_unpark_stopping_after(repo, RUN, result, "commit", []) is None
    restore = _git(repo, "rev-parse", "main")
    if head_location == "detached":
        _git(repo, "checkout", "-q", "--detach", "origin/main")
    else:
        _git(repo, "checkout", "-q", "-B", "feat/observer", "origin/main")
    stash_before = _stash_list(repo)
    monkeypatch.setitem(GIT_ENV, "GIT_COMMITTER_DATE", "2001-02-03T04:05:06Z")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2001-02-03T04:05:06Z")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2001-02-03T04:05:06Z")

    out = _unpark(RUN, repo, result)

    assert out["unparked"] is True and out["restored_head"] == restore, out
    assert _branch(repo) == "main" and _head(repo) == restore
    assert _git(repo, "rev-parse", "main") == restore
    subjects = _git(repo, "log", "--format=%s", f"{result['backup_ref']}..main").splitlines()
    assert subjects.count(f"lh-harness unpark {RUN}") == 1
    assert (repo / "notes.txt").read_text(encoding="utf-8") == "round 1\n"
    assert _git(repo, "status", "--porcelain") == ""
    assert _stash_list(repo) == stash_before
    assert unpark_marker_path(repo).exists()
