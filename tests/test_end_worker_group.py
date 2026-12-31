"""Ending a finished run's process group (easybutt0n-515, slice A).

``end_worker_group`` must end every process of ONE ended run's cgroup group
and read back that the group is empty.  Every fixture here lives under
``tmp_path``: the function's ``root`` parameter points at a scratch tree, so
nothing is ever read or written under ``/sys/fs/cgroup``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Exercise the checkout's own src tree, not whatever lh_harness copy a host
# venv may have installed: a non-editable install predates worker_isolation.
sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "src")
)

from lh_harness import worker_isolation  # noqa: E402
from lh_harness.worker_isolation import end_worker_group  # noqa: E402


@pytest.fixture()
def own_cgroup(monkeypatch: pytest.MonkeyPatch) -> str:
    """This process is said to sit in /svc/main: never a worker group."""
    monkeypatch.setattr(worker_isolation, "_cgroup_of_pid", lambda _pid: "/svc/main")
    return "/svc/main"


def make_group(root: Path) -> Path:
    """A scratch worker group: tmp_path/svc/worker-a with two live pids."""
    group = root / "svc" / "worker-a"
    group.mkdir(parents=True)
    (group / "cgroup.procs").write_text("11\n12\n", encoding="utf-8")
    (group / "cgroup.kill").write_text("", encoding="utf-8")
    return group


def killing_sleep(group: Path):
    """An injected sleep that stands in for the kernel ending the group."""

    def _sleep(_seconds: float) -> None:
        (group / "cgroup.procs").write_text("", encoding="utf-8")

    return _sleep


def test_ended_read_back_empty(own_cgroup: str, tmp_path: Path) -> None:
    # a) the injected sleep empties the group; the kill is written and read back.
    group = make_group(tmp_path)
    result = end_worker_group(
        "/svc/worker-a", root=tmp_path, sleep=killing_sleep(group)
    )
    assert result.ok is True
    assert result.before == 2
    assert result.left == 0
    assert result.reason == "ended"
    assert (group / "cgroup.kill").read_text(encoding="utf-8") == "1"


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        (None, "no_group"),
        ("", "no_group"),
        ("/", "no_group"),
        ("/svc", "not_a_worker_group"),
        ("/svc/worker-a/..", "not_a_worker_group"),
        ("/svc/../worker-a", "not_a_worker_group"),
    ],
)
def test_refused_paths_never_touch_the_group(
    own_cgroup: str, tmp_path: Path, path: str | None, reason: str
) -> None:
    # b) refusals happen before any write: cgroup.kill stays untouched.
    group = make_group(tmp_path)
    result = end_worker_group(path, root=tmp_path, sleep=killing_sleep(group))
    assert result.ok is False
    assert result.reason == reason
    assert (group / "cgroup.kill").read_text(encoding="utf-8") == ""


@pytest.mark.parametrize(
    ("own", "reason"),
    [
        ("/svc/worker-a", "own_group"),
        ("/svc/worker-a/leaf", "own_group"),
    ],
)
def test_own_group_is_never_touched(
    own_cgroup: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str, reason: str
) -> None:
    # c) if this process is inside the target, nothing may be written.
    monkeypatch.setattr(worker_isolation, "_cgroup_of_pid", lambda _pid: own)
    group = make_group(tmp_path)
    result = end_worker_group("/svc/worker-a", root=tmp_path)
    assert result.ok is False
    assert result.reason == reason
    assert (group / "cgroup.kill").read_text(encoding="utf-8") == ""


def test_sibling_group_name_is_not_protected(
    own_cgroup: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # c) "/svc/worker-ab" shares the prefix but is a different group.
    monkeypatch.setattr(worker_isolation, "_cgroup_of_pid", lambda _pid: "/svc/worker-ab")
    group = make_group(tmp_path)
    result = end_worker_group(
        "/svc/worker-a", root=tmp_path, sleep=killing_sleep(group)
    )
    assert result.ok is True
    assert result.reason == "ended"
    assert result.before == 2
    assert result.left == 0


def test_nobody_dies_reports_still_alive(own_cgroup: str, tmp_path: Path) -> None:
    # d) a counting clock runs out with the pids still present.
    group = make_group(tmp_path)
    calls = {"n": 0}

    def _clock() -> float:
        value = calls["n"] * 0.1
        calls["n"] += 1
        return value

    result = end_worker_group(
        "/svc/worker-a", root=tmp_path, clock=_clock, sleep=lambda _s: None
    )
    assert result.ok is False
    assert result.left == 2
    assert result.reason == "still_alive"


def test_processes_in_a_group_below_are_counted_and_ended(
    own_cgroup: str, tmp_path: Path
) -> None:
    # e) a pid only in worker-a/x still belongs to the group being ended.
    group = make_group(tmp_path)
    (group / "cgroup.procs").write_text("", encoding="utf-8")
    below = group / "x"
    below.mkdir()
    (below / "cgroup.procs").write_text("33\n", encoding="utf-8")

    def _sleep(_seconds: float) -> None:
        (below / "cgroup.procs").write_text("", encoding="utf-8")

    result = end_worker_group("/svc/worker-a", root=tmp_path, sleep=_sleep)
    assert result.ok is True
    assert result.before == 1
    assert result.left == 0
    assert result.reason == "ended"
    assert (group / "cgroup.kill").read_text(encoding="utf-8") == "1"


def test_missing_folder_is_gone(own_cgroup: str, tmp_path: Path) -> None:
    # f) no folder at all: nothing to end, not a failure.
    result = end_worker_group("/svc/worker-a", root=tmp_path)
    assert result.ok is True
    assert result.reason == "gone"


def test_empty_group_is_empty(own_cgroup: str, tmp_path: Path) -> None:
    # f) the group exists but holds no pids.
    group = make_group(tmp_path)
    (group / "cgroup.procs").write_text("", encoding="utf-8")
    result = end_worker_group("/svc/worker-a", root=tmp_path)
    assert result.ok is True
    assert result.reason == "empty"
    assert (group / "cgroup.kill").read_text(encoding="utf-8") == ""


def test_unwritable_kill_file_fails_loudly(own_cgroup: str, tmp_path: Path) -> None:
    # g) cgroup.kill cannot be a directory: the write must raise and be named.
    group = make_group(tmp_path)
    (group / "cgroup.kill").unlink()
    (group / "cgroup.kill").mkdir()
    result = end_worker_group("/svc/worker-a", root=tmp_path, sleep=killing_sleep(group))
    assert result.ok is False
    assert result.reason.startswith("unreadable:")


@pytest.mark.parametrize("here", [None, ""])
def test_an_unknown_own_group_refuses(tmp_path, monkeypatch, here) -> None:
    """Nobody can say the target is not our own group: nothing is written."""
    monkeypatch.setattr(worker_isolation, "_cgroup_of_pid", lambda _pid: here)
    group = make_group(tmp_path)
    ended = end_worker_group("/svc/worker-a", root=tmp_path)
    assert (ended.ok, ended.reason) == (False, "own_group_unknown")
    assert (group / "cgroup.kill").read_text(encoding="utf-8") == ""


def test_an_own_group_at_the_top_is_known(tmp_path, monkeypatch) -> None:
    """Inside a container the service may sit at "/": known, and not the target."""
    monkeypatch.setattr(worker_isolation, "_cgroup_of_pid", lambda _pid: "/")
    group = make_group(tmp_path)
    ended = end_worker_group("/svc/worker-a", root=tmp_path, sleep=killing_sleep(group))
    assert ended.ok


@pytest.mark.parametrize("link,path", [("svc/worker-b", "/svc/worker-b"), ("alias", "/alias/worker-a")])
def test_a_link_is_never_followed(tmp_path, own_cgroup, link, path) -> None:
    """A link named like a worker, or above one, may point at any group."""
    group = make_group(tmp_path)
    (tmp_path / link).symlink_to(group if link.endswith("b") else group.parent)
    ended = end_worker_group(path, root=tmp_path)
    assert (ended.ok, ended.reason) == (False, "link_in_path")
    assert (group / "cgroup.kill").read_text(encoding="utf-8") == ""


@pytest.mark.parametrize("path", ["/svc//worker-a", "/svc///worker-a", "//svc//worker-a"])
@pytest.mark.parametrize("own", ["/svc/worker-a", "/svc/worker-a/main"])
def test_no_spelling_of_the_path_reaches_the_own_group(tmp_path, monkeypatch, path, own) -> None:
    """An empty part of the path must not hide that the group is ours."""
    monkeypatch.setattr(worker_isolation, "_cgroup_of_pid", lambda _pid: own)
    group = make_group(tmp_path)
    (tmp_path / own.strip("/")).mkdir(parents=True, exist_ok=True)
    ended = end_worker_group(path, root=tmp_path)
    assert (ended.ok, ended.reason) == (False, "not_a_worker_group")
    assert (group / "cgroup.kill").read_text(encoding="utf-8") == ""


def test_the_folders_are_compared_not_only_the_names(tmp_path, monkeypatch) -> None:
    """If /proc writes our own group in another way, the folder still tells."""
    monkeypatch.setattr(worker_isolation, "_cgroup_of_pid", lambda _pid: "/svc//worker-a/main")
    group = make_group(tmp_path)
    (group / "main").mkdir()
    ended = end_worker_group("/svc/worker-a", root=tmp_path)
    assert (ended.ok, ended.reason) == (False, "own_group")
    assert (group / "cgroup.kill").read_text(encoding="utf-8") == ""


def test_the_own_group_under_another_name_is_still_the_own_group(tmp_path, monkeypatch) -> None:
    """/proc names us through an alias; only the folder itself tells."""
    group = make_group(tmp_path)
    (group / "main").mkdir()
    (tmp_path / "alias").symlink_to(tmp_path / "svc")
    monkeypatch.setattr(worker_isolation, "_cgroup_of_pid", lambda _pid: "/alias/worker-a/main")
    ended = end_worker_group("/svc/worker-a", root=tmp_path)
    assert (ended.ok, ended.reason) == (False, "own_group")
    assert (group / "cgroup.kill").read_text(encoding="utf-8") == ""
