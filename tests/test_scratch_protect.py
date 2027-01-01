"""Scratch cleanup protects real work (easybutt0n-579).

Proven by execution before this file was written, on a copy of ct110's
population (284 run folders, 2,022 git folders: 1,994 pytest fixtures with
an ``init`` commit and no remote, a few two-commit repositories without a
remote, one corrupt ``.git``): at the base, live mode removed every one of
them in a single listing, the only copy of a commit included.  This file
pins the four conditions of continuity1-op:

1. a github repository with a commit or a change on no remote protects the
   WHOLE folder and is named once; unreadable git protects (fail closed);
   a repository without a remote does not;
2. each folder is logged once per state, not per listing.

Job A1 of easybutt0n-579.  The pass bounds (condition 3) are job A2,
``test_scratch_pass_bounds.py``; the auditor's TMPDIR (condition 4) is job B,
``test_auditor_tmpdir.py``.

Synchronous, pytest + stdlib + git.  Every tree is under ``tmp_path``.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

import pytest

from lh_harness.disk_retention import config as cfg_mod
from lh_harness.disk_retention import config_from_values
from lh_harness.disk_retention import protect as prot
from lh_harness.disk_retention import scratch as sm
from lh_harness.disk_retention.protect import ProtectVerdict, inspect_tree
from lh_harness.disk_retention.scratch import (
    STATE_PROTECTED_GIT,
    STATE_PROTECTED_UNREAD,
    STATE_REMOVED,
    STATE_WOULD_REMOVE,
    cleanup_run_scratch,
    scratch_dir_for,
)

HOUR = 3600.0
GIT_ENV = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL")} | {"GIT_TERMINAL_PROMPT": "0"}
GITHUB = "https://github.com/example-org/repo.git"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, env=GIT_ENV, capture_output=True, text=True, check=True,
    )


@pytest.fixture(autouse=True)
def _clean_caches():
    sm._LOGGED.clear()
    sm._VERDICTS.clear()
    yield
    sm._LOGGED.clear()
    sm._VERDICTS.clear()


def _seed(runs_root: Path, scratch_root: Path, run_id: str, *, finished_ago_h: float = 10) -> Path:
    run_dir, sd = runs_root / run_id, scratch_root / run_id
    run_dir.joinpath("control").mkdir(parents=True)
    sd.mkdir(parents=True)
    import time

    (run_dir / "control" / "status.json").write_text(json.dumps(
        {"run_id": run_id, "status": "completed", "managed": True, "alive": False, "finished_at": time.time() - finished_ago_h * HOUR}))
    (run_dir / "control" / "owner.json").write_text(json.dumps(
        {"run_id": run_id, "state": "running", "workspace": f"/nonexistent/ws/{run_id}", "pid": 0, "scratch_dir": str(sd)}))
    return sd


def _repo(path: Path, *, commits: int = 1, remote: str | None = None, msg: str = "init") -> None:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    for i in range(commits):
        (path / f"f{i}.txt").write_text(str(i))
        _git(path, "add", "-A")
        _git(path, "commit", "-q", "-m", msg if i == 0 else f"{msg} {i}")
    if remote:
        _git(path, "remote", "add", "origin", remote)


def _live(**over: str):
    return config_from_values({cfg_mod.SETTING_SCRATCH_CLEANUP_ENABLED: "true", cfg_mod.SETTING_SCRATCH_CLEANUP_DRY_RUN: "false", **over})


def _dry(**over: str):
    return config_from_values({cfg_mod.SETTING_SCRATCH_CLEANUP_ENABLED: "true", **over})


def _lines(caplog: pytest.LogCaptureFixture, needle: str) -> list[str]:
    return [m for m in caplog.messages if needle in m]


# ============================================================ 1. protect
class TestProtectedGit:
    def test_github_remote_and_unpushed_commit_protects_the_whole_folder(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        sd = _seed(runs, scratch, "rreal")
        repo = sd / "deep" / "nested" / "LongHorizon-Harness"  # nested, not at the top
        _repo(repo, remote=GITHUB)
        (repo / "work.txt").write_text("only copy")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "exists only here")
        (sd / "pytest-of-harness").mkdir()
        with caplog.at_level(logging.INFO, logger="lh_harness.disk_retention.scratch"):
            r = cleanup_run_scratch("rreal", runs_root=runs, scratch_root=scratch, config=_live())
        assert r.state == STATE_PROTECTED_GIT
        assert (repo / "work.txt").exists(), "the only copy of the work was removed"
        assert sd.exists(), "the folder was not protected as a whole"
        lines = _lines(caplog, "keeping")
        assert len(lines) == 1 and "rreal" in lines[0] and str(repo) in lines[0], "named once, with the repository"

    def test_github_remote_and_a_changed_file_protects(self, tmp_path: Path) -> None:
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        sd = _seed(runs, scratch, "rdirty")
        repo = sd / "repo"
        _repo(repo, remote=GITHUB)
        (repo / "uncommitted.txt").write_text("dirty")
        r = cleanup_run_scratch("rdirty", runs_root=runs, scratch_root=scratch, config=_live())
        assert r.state == STATE_PROTECTED_GIT
        assert (repo / "uncommitted.txt").exists()

    def test_github_remote_with_everything_pushed_does_not_protect(self, tmp_path: Path) -> None:
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        sd = _seed(runs, scratch, "rpushed")
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(origin)], env=GIT_ENV, check=True)
        repo = sd / "repo"
        _repo(repo, remote=str(origin))
        _git(repo, "push", "-q", "origin", "HEAD")
        r = cleanup_run_scratch("rpushed", runs_root=runs, scratch_root=scratch, config=_live())
        assert r.state == STATE_REMOVED
        assert not sd.exists()

    def test_a_repository_without_a_remote_is_a_fixture_and_does_not_protect(self, tmp_path: Path) -> None:
        """1,994 of these on ct110: pytest's init-commit repositories."""
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        sd = _seed(runs, scratch, "rfix")
        _repo(sd / "pytest-of-harness" / "pytest-0" / "test_00")
        _repo(sd / "ws" / "repo", commits=2, msg="base commit")
        r = cleanup_run_scratch("rfix", runs_root=runs, scratch_root=scratch, config=_live())
        assert r.state == STATE_REMOVED
        assert not sd.exists()

    def test_a_remote_that_is_not_github_does_not_protect(self, tmp_path: Path) -> None:
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        sd = _seed(runs, scratch, "rgitlab")
        _repo(sd / "repo", remote="https://gitlab.com/x/y.git")
        r = cleanup_run_scratch("rgitlab", runs_root=runs, scratch_root=scratch, config=_live())
        assert r.state == STATE_REMOVED

    def test_unreadable_git_protects_fail_closed(self, tmp_path: Path) -> None:
        """The dry run's c26-probe4 case: a .git directory git cannot read."""
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        sd = _seed(runs, scratch, "rbroken")
        broken = sd / "c26-probe4" / "root" / "rfp-fdc65bxs"
        (broken / ".git" / "refs").mkdir(parents=True)
        (broken / ".git" / "HEAD").write_text("garbage\n")
        r = cleanup_run_scratch("rbroken", runs_root=runs, scratch_root=scratch, config=_live())
        assert r.state == STATE_PROTECTED_UNREAD
        assert (broken / ".git" / "HEAD").exists()

    def test_a_git_failure_in_a_readable_repository_protects(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        sd = _seed(runs, scratch, "rfail")
        _repo(sd / "repo", remote=GITHUB)
        (sd / "repo" / "w.txt").write_text("x")
        real = prot._run_git

        def failing(repo: Path, *args: str):
            if args and args[0] == "rev-list":
                raise subprocess.TimeoutExpired(cmd="git", timeout=10)
            return real(repo, *args)

        monkeypatch.setattr(prot, "_run_git", failing)
        r = cleanup_run_scratch("rfail", runs_root=runs, scratch_root=scratch, config=_live())
        assert r.state == STATE_PROTECTED_UNREAD
        assert sd.exists()

    def test_the_look_runs_in_dry_run_too_so_a_dry_run_reports_what_would_be_kept(self, tmp_path: Path) -> None:
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        sd = _seed(runs, scratch, "rdry")
        _repo(sd / "repo", remote=GITHUB)
        (sd / "repo" / "w.txt").write_text("x")
        r = cleanup_run_scratch("rdry", runs_root=runs, scratch_root=scratch, config=_dry())
        assert r.state == STATE_PROTECTED_GIT
        assert sd.exists()

    def test_a_worktree_git_file_counts_as_a_repository(self, tmp_path: Path) -> None:
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        sd = _seed(runs, scratch, "rwt")
        main = tmp_path / "main"
        _repo(main, remote=GITHUB)
        _git(main, "worktree", "add", "-q", str(sd / "wt"), "-b", "side")
        (sd / "wt" / "only.txt").write_text("here")
        _git(sd / "wt", "add", "-A")
        _git(sd / "wt", "commit", "-q", "-m", "only in the worktree")
        repos, why = prot.find_repos(sd)
        assert why == "" and sd / "wt" in repos
        r = cleanup_run_scratch("rwt", runs_root=runs, scratch_root=scratch, config=_live())
        assert r.state == STATE_PROTECTED_GIT

    def test_symlinks_are_never_followed_by_the_look(self, tmp_path: Path) -> None:
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        sd = _seed(runs, scratch, "rlink")
        outside = tmp_path / "outside"
        _repo(outside, remote=GITHUB)
        os.symlink(str(outside), str(sd / "link"))
        v = inspect_tree(sd)
        assert v.protected is False, "a repository reached only through a link is not in the folder"

    def test_inspect_tree_never_raises_on_a_missing_folder(self, tmp_path: Path) -> None:
        """Already gone: nothing to protect and nothing to remove (never a phantom keep)."""
        assert inspect_tree(tmp_path / "gone").protected is False
        assert inspect_tree(tmp_path / "gone").state == "missing"


# ======================================================= 2. once per state
class TestLoggedOncePerState:
    def test_a_repeated_listing_does_not_repeat_the_line(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        _seed(runs, scratch, "ronce")
        with caplog.at_level(logging.INFO, logger="lh_harness.disk_retention.scratch"):
            for _ in range(52):
                cleanup_run_scratch("ronce", runs_root=runs, scratch_root=scratch, config=_dry())
            assert len(_lines(caplog, "would remove")) == 1, "52 listings, 1 line"
            caplog.clear()
            cleanup_run_scratch("ronce", runs_root=runs, scratch_root=scratch, config=_live())
            assert len(_lines(caplog, "removed")) == 1, "a new state is logged once"

    def test_two_runs_log_two_lines(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        _seed(runs, scratch, "ra")
        _seed(runs, scratch, "rb")
        with caplog.at_level(logging.INFO, logger="lh_harness.disk_retention.scratch"):
            cleanup_run_scratch("ra", runs_root=runs, scratch_root=scratch, config=_dry())
            cleanup_run_scratch("rb", runs_root=runs, scratch_root=scratch, config=_dry())
        assert len(_lines(caplog, "would remove")) == 2

    def test_the_verdict_is_cached_per_path_and_mtime(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        runs, scratch = tmp_path / "runs", tmp_path / "scratch"
        sd = _seed(runs, scratch, "rcache")
        _repo(sd / "repo", remote=GITHUB)
        calls = []
        real = sm.inspect_tree
        monkeypatch.setattr(sm, "inspect_tree", lambda p: (calls.append(p), real(p))[1])
        for _ in range(3):
            cleanup_run_scratch("rcache", runs_root=runs, scratch_root=scratch, config=_live())
        assert len(calls) == 1


# =============================================================== helpers
class TestHelpers:
    def test_find_repos_stops_at_a_repository_and_prunes_caches(self, tmp_path: Path) -> None:
        _repo(tmp_path / "a" / "repo", remote=GITHUB)
        (tmp_path / "a" / "node_modules" / "pkg").mkdir(parents=True)
        _repo(tmp_path / "a" / "node_modules" / "pkg" / "dep")  # pruned: not ours
        repos, why = prot.find_repos(tmp_path / "a")
        assert repos == [tmp_path / "a" / "repo"] and why == ""

    def test_bounds_protect_unread(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sd = tmp_path / "sd"
        for i in range(3):
            _repo(sd / f"r{i}")
        monkeypatch.setattr(prot, "MAX_REPOS", 2)
        v = inspect_tree(sd)
        assert v.protected and v.state == STATE_PROTECTED_UNREAD and "not read to the end" in v.reason

    def test_a_tree_deeper_than_the_bound_protects_unread(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # the bound must fire on what is STILL BELOW, before this level's children are cleared:
        # a plain file at the bottom of a tree the walk never reached is work nobody looked at.
        monkeypatch.setattr(prot, "MAX_DEPTH", 3)
        bottom = tmp_path / "sd"
        for name in ("a", "b", "c", "d", "e"):  # 5 < the 16 at head, a fixed literal
            bottom = bottom / name
        bottom.mkdir(parents=True)
        (bottom / "only-copy.txt").write_text("work")
        v = inspect_tree(tmp_path / "sd")
        assert v.protected and v.state == STATE_PROTECTED_UNREAD and "deeper than 3" in v.reason
        # and a tree INSIDE the bound is read to the end: clear, not protected
        (tmp_path / "ok" / "a" / "b").mkdir(parents=True)
        assert inspect_tree(tmp_path / "ok").state == "clear"

    def test_verdict_to_dict(self) -> None:
        d = ProtectVerdict(True, STATE_PROTECTED_GIT, "r", "/p", 3).to_dict()
        assert d == {"protected": True, "state": STATE_PROTECTED_GIT, "reason": "r", "repo": "/p", "repos_seen": 3}
