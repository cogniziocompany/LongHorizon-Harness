"""easybutt0n-140: an in-place continue puts the parked workspace back (real run dir, real git)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from lh_harness.supervisor.service import RunSupervisor
from lh_harness.workspace_park import park_workspace, unpark_marker_path

from .test_launcher_workspace_guard import _make_repo, _git
from .test_workspace_park import _owner

RUN = "20261227T201106Z_7880fdc9"


def _parked_run(tmp_path: Path) -> tuple[Path, Path, RunSupervisor]:
    runs_root = tmp_path / "runs"
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("round 1\n", encoding="utf-8")
    result = park_workspace(RUN, repo, owner=_owner("main"))
    assert result["parked"] and result["backup_ref"] and result["stash_commit"], result
    # the record the supervisor writes for that park (schema-2, masked shape, in the role events)
    events = runs_root / RUN / "lh_harness" / "role_orchestration" / "events.jsonl"
    events.parent.mkdir(parents=True)
    events.write_text(
        json.dumps({"schema_version": 2, "event_id": f"{RUN}:park-1", "type": "workspace.parked",
                    "ts": 1.0, "run_id": RUN, "payload": result}) + "\n",
        encoding="utf-8",
    )
    return repo, runs_root, RunSupervisor(runs_root, workspace_root=tmp_path / "workspace")


def test_resume_continue_unparks_before_worker_starts(tmp_path: Path) -> None:
    repo, _runs, supervisor = _parked_run(tmp_path)
    assert not (repo / "notes.txt").exists() and _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    supervisor._unpark_before_continue(RUN, {"workspace": str(repo)})
    assert (repo / "notes.txt").read_text(encoding="utf-8") == "round 1\n"
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert unpark_marker_path(repo).exists()


def test_resume_continue_refuses_when_unpark_fails(tmp_path: Path) -> None:
    """Stash entry dropped AND its object pruned: the resume is refused with a
    reason and the workspace is left exactly as parked (never a silent start)."""
    repo, _runs, supervisor = _parked_run(tmp_path)
    commit = supervisor._last_park_record(RUN)["stash_commit"]
    _git(repo, "stash", "drop", "stash@{0}")
    import subprocess
    subprocess.run(["git", "-C", str(repo), "reflog", "expire", "--expire=now", "--all"], check=True)
    subprocess.run(["git", "-C", str(repo), "gc", "--prune=now", "-q"], check=True)
    probe = subprocess.run(["git", "-C", str(repo), "cat-file", "-t", commit], capture_output=True, text=True)
    assert probe.returncode != 0, "precondition: the stash object must be gone"
    head = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="resume refused.*is gone"):
        supervisor._unpark_before_continue(RUN, {"workspace": str(repo)})
    assert _git(repo, "rev-parse", "HEAD") == head and not (repo / "notes.txt").exists()
    assert not unpark_marker_path(repo).exists()


def test_resume_continue_no_park_is_a_no_op(tmp_path: Path) -> None:
    repo, runs, _ = _parked_run(tmp_path)
    (runs / RUN / "lh_harness" / "role_orchestration" / "events.jsonl").unlink()
    head = _git(repo, "rev-parse", "HEAD")
    RunSupervisor(runs, workspace_root=tmp_path / "workspace")._unpark_before_continue(RUN, {"workspace": str(repo)})
    assert _git(repo, "rev-parse", "HEAD") == head and not (repo / "notes.txt").exists()
