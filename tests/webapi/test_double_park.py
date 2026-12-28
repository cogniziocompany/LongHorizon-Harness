"""easybutt0n-140: terminal observers park once and never forget parked work."""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

import lh_harness.supervisor.service as service_module
import lh_harness.workspace_park as park_module
from lh_harness.supervisor.service import RunSupervisor
from lh_harness.workspace_park import (
    WorkspaceParkDeadline,
    WorkspaceParkError,
    WorkspaceUnparkError,
    park_workspace,
    unpark_marker_path,
    unpark_workspace,
)

from .test_launcher_workspace_guard import _git, _make_repo
from .test_workspace_park import _branch, _head, _owner, _snapshot, _stash_list

RUN = "20261228T030002Z_1df81e1d"
READ_FAIL_REF = "injected: rev-parse unavailable"
READ_FAIL_LIST = "injected: stash list unavailable"


def _failing_read_git(real_git, *, ref: bool, stash_list: bool):
    """A git whose ``rev-parse --verify --quiet <ref>`` and/or ``stash list`` FAIL.

    Every other call runs for real.  The failures model an unreadable ref or
    stash list (exit 128 with stderr), NOT Git's quiet "no such ref" (exit 1,
    silent), which must keep meaning "absent".
    """
    def failing(repo_arg: Path, *args: str, **kwargs):
        argv = [str(a) for a in args]
        # Only the PARKED-ref read of the resume is made to fail; every other
        # rev-parse (repo setup, HEAD, branches) still runs for real.
        is_ref_read = ref and argv[:3] == ["rev-parse", "--verify", "--quiet"] and "lh-harness/parked/" in argv[3]
        is_list_read = stash_list and argv[:2] == ["stash", "list"]
        if is_ref_read or is_list_read:
            import subprocess as _subprocess
            reason = READ_FAIL_REF if is_ref_read else READ_FAIL_LIST
            return _subprocess.CompletedProcess(
                args=["git", *argv], returncode=128, stdout="", stderr=f"fatal: {reason}\n",
            )
        return real_git(repo_arg, *args, **kwargs)

    return failing


def _seed_run(runs_root: Path, run_id: str, repo: Path) -> RunSupervisor:
    control = runs_root / run_id / "control"
    control.mkdir(parents=True)
    owner = {**_owner("main"), "run_id": run_id, "workspace": str(repo)}
    (control / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
    (control / "status.json").write_text(
        json.dumps({"run_id": run_id, "status": "failed", "resume_epoch": 0}), encoding="utf-8"
    )
    return RunSupervisor(runs_root, workspace_root=runs_root.parent / "workspace")


def _events(runs_root: Path, run_id: str) -> list[dict]:
    path = runs_root / run_id / "lh_harness" / "role_orchestration" / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _two_parkers(supervisor: RunSupervisor, run_ids: list[str]) -> list[BaseException]:
    barrier = threading.Barrier(len(run_ids))
    errors: list[BaseException] = []

    def observe(run_id: str) -> None:
        try:
            barrier.wait(timeout=30)
            supervisor._maybe_park_terminal_workspace(run_id, {"status": "failed"})
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=observe, args=(run_id,)) for run_id in run_ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    return errors


def test_two_terminal_observers_park_once_and_resume_restores_50_times(tmp_path: Path) -> None:
    """Fifty dirty trees, two real terminal gates apiece: one event, one park,
    one durable epoch marker, then a byte-for-byte restore."""
    runs_root = tmp_path / "runs"
    for repetition in range(50):
        run_id = f"{RUN}-{repetition}"
        repo = _make_repo(tmp_path, name=f"ws-{repetition}")
        (repo / "notes.txt").write_text(f"round {repetition}\n", encoding="utf-8")
        supervisor = _seed_run(runs_root, run_id, repo)
        assert _two_parkers(supervisor, [run_id, run_id]) == []
        parked = [event for event in _events(runs_root, run_id) if event["type"] == "workspace.parked"]
        assert len(parked) == 1, (repetition, parked)
        payload = parked[0]["payload"]
        assert payload["parked"] is True and payload["backup_ref"] and payload["stash_commit"], payload
        assert supervisor._bus(run_id).read_owner()["parked_epoch"] == "0"
        assert not (repo / "notes.txt").exists()
        supervisor._unpark_before_continue(run_id, {"workspace": str(repo)})
        assert (repo / "notes.txt").read_bytes() == f"round {repetition}\n".encode()
        assert unpark_marker_path(repo).exists()


def test_stash_written_but_push_reset_fails_is_a_successful_park(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Model git's late reset/index.lock error: refs/stash already holds our
    work, so the park records it, detaches and writes the one-shot marker."""
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("round 1\n", encoding="utf-8")
    runs_root = tmp_path / "runs"
    supervisor = _seed_run(runs_root, RUN, repo)
    real_git = park_module._git
    injected = {"done": False}

    def fail_after_stash(repo_arg: Path, *args: str, **kwargs):
        if args[:2] == ("stash", "push") and not injected["done"]:
            proc = real_git(repo_arg, *args, **kwargs)
            injected["done"] = True
            raise WorkspaceParkError("simulated stash reset index.lock failure")
        return real_git(repo_arg, *args, **kwargs)

    monkeypatch.setattr(park_module, "_git", fail_after_stash)
    supervisor._maybe_park_terminal_workspace(RUN, {"status": "failed"})
    assert injected["done"]
    event = [e for e in _events(runs_root, RUN) if e["type"] == "workspace.parked"]
    assert len(event) == 1
    payload = event[0]["payload"]
    assert payload["parked"] is True and payload["error"] is None, payload
    assert payload["epoch"] == 0
    assert payload["stash"] == f"lh-harness park {RUN} e0"
    assert payload["backup_ref"] == f"refs/lh-harness/parked/{RUN}.e0"
    assert payload["stash_commit"] == _git(repo, "rev-parse", "refs/stash")
    assert supervisor._bus(RUN).read_owner()["parked_epoch"] == "0"
    supervisor._unpark_before_continue(RUN, {"workspace": str(repo)})
    assert (repo / "notes.txt").read_text(encoding="utf-8") == "round 1\n"


def test_newest_empty_record_with_the_exact_park_pair_refuses_and_changes_nothing(tmp_path: Path) -> None:
    """The v6 pair: a failed first record, then parked=true with null ids.
    Existing ref or stash evidence makes 'nothing to restore' unsafe."""
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("round 1\n", encoding="utf-8")
    result = park_workspace(RUN, repo, owner=_owner("main"))
    assert result["parked"] and result["stash_commit"]
    runs_root = tmp_path / "runs"
    _seed_run(runs_root, RUN, repo)
    events = runs_root / RUN / "lh_harness" / "role_orchestration" / "events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    first = {**result, "parked": False, "stash": None, "stash_commit": None,
             "error": "stash failed: unable to write index.lock"}
    second = {**result, "backup_ref": None, "stash": None, "stash_commit": None,
              "parked": True, "error": None}
    events.write_text("".join(
        json.dumps({"schema_version": 2, "event_id": f"{RUN}:park-{n}", "type": "workspace.parked",
                    "run_id": RUN, "payload": payload}) + "\n"
        for n, payload in enumerate((first, second), 1)
    ), encoding="utf-8")
    before = _snapshot(repo, RUN)
    with pytest.raises(ValueError) as caught:
        RunSupervisor(runs_root)._unpark_before_continue(RUN, {"workspace": str(repo)})
    message = str(caught.value)
    assert f"refs/lh-harness/parked/{RUN}" in message
    assert f"lh-harness park {RUN}" in message
    assert _snapshot(repo, RUN) == before


def test_different_runs_do_not_wait_for_each_others_park(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-run control locks, never a supervisor-wide park lock."""
    runs_root = tmp_path / "runs"
    run_ids = ["run-a", "run-b"]
    for run_id in run_ids:
        repo = _make_repo(tmp_path, name=f"ws-{run_id}")
        (repo / "notes.txt").write_text(run_id, encoding="utf-8")
        _seed_run(runs_root, run_id, repo)
    supervisor = RunSupervisor(runs_root)
    both_inside = threading.Barrier(2)
    real_park = service_module.park_workspace

    def concurrent_park(*args, **kwargs):
        both_inside.wait(timeout=20)
        return real_park(*args, **kwargs)

    monkeypatch.setattr(service_module, "park_workspace", concurrent_park)
    assert _two_parkers(supervisor, run_ids) == []
    assert all(len(_events(runs_root, run_id)) == 1 for run_id in run_ids)


def test_park_and_unpark_git_calls_disable_optional_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("round 1\n", encoding="utf-8")
    calls: list[list[str]] = []
    real_run = park_module.subprocess.run

    def record(argv, *args, **kwargs):
        if isinstance(argv, list) and argv[:1] == ["git"]:
            calls.append(argv)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(park_module.subprocess, "run", record)
    result = park_workspace(RUN, repo, owner=_owner("main"))
    assert result["parked"] and result["stash_commit"]
    from lh_harness.workspace_park import unpark_workspace
    out = unpark_workspace(RUN, repo, backup_ref=result["backup_ref"],
                           stash_commit=result["stash_commit"], stash_message=result["stash"],
                           from_branch=result["from_branch"])
    assert out["unparked"]
    assert calls
    assert all("--no-optional-locks" in argv for argv in calls), [argv for argv in calls if "--no-optional-locks" not in argv]


def test_stale_terminal_observer_cannot_park_active_resumed_epoch(tmp_path: Path) -> None:
    """Reviewer R1: real ControlBus writes make epoch 1 active before the stale
    observer arrives; round 2 must remain present with no second park event."""
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("round 1\n", encoding="utf-8")
    runs_root = tmp_path / "runs"
    supervisor = _seed_run(runs_root, RUN, repo)
    supervisor._maybe_park_terminal_workspace(RUN, {"status": "failed"})
    bus = supervisor._bus(RUN)
    bus.write_status({"run_id": RUN, "status": "running", "alive": True, "resume_epoch": 1})
    bus.write_owner({**bus.read_owner(), "state": "running", "resume_epoch": 1})
    (repo / "round2.txt").write_text("active work\n", encoding="utf-8")
    supervisor._maybe_park_terminal_workspace(RUN, {"status": "failed"})
    assert (repo / "round2.txt").read_text(encoding="utf-8") == "active work\n"
    assert len([e for e in _events(runs_root, RUN) if e["type"] == "workspace.parked"]) == 1


def test_epoch_names_and_resume_epoch_transition_keep_old_evidence_separate(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("round 1\n", encoding="utf-8")
    runs_root = tmp_path / "runs"
    supervisor = _seed_run(runs_root, RUN, repo)
    supervisor._maybe_park_terminal_workspace(RUN, {"status": "failed"})
    first = [e for e in _events(runs_root, RUN) if e["type"] == "workspace.parked"][0]["payload"]
    assert first["epoch"] == 0 and first["backup_ref"].endswith(f"/{RUN}.e0")
    prepared, epoch = supervisor._unpark_and_advance_resume(RUN)
    assert epoch == 1 and prepared["resume_epoch"] == 1
    assert supervisor._bus(RUN).read_status()["status"] == "creating"
    # A stale observer cannot re-park the just-restored workspace.
    (repo / "round2.txt").write_text("round 2\n", encoding="utf-8")
    supervisor._maybe_park_terminal_workspace(RUN, {"status": "failed"})
    assert len(_events(runs_root, RUN)) == 2  # park e0 + workspace.unparked e0
    # A genuinely terminal epoch 1 gets its own ref and stash message.
    supervisor._bus(RUN).write_status({"run_id": RUN, "status": "failed", "alive": False, "resume_epoch": 1})
    supervisor._maybe_park_terminal_workspace(RUN, {"status": "failed"})
    second = [e for e in _events(runs_root, RUN) if e["type"] == "workspace.parked"][1]["payload"]
    assert second["epoch"] == 1 and second["backup_ref"].endswith(f"/{RUN}.e1")
    assert second["stash"] == f"lh-harness park {RUN} e1"
    assert second["stash_commit"] != first["stash_commit"]
    supervisor._unpark_before_continue(RUN, supervisor._bus(RUN).read_owner())
    assert (repo / "notes.txt").read_text(encoding="utf-8") == "round 1\n"
    assert (repo / "round2.txt").read_text(encoding="utf-8") == "round 2\n"


def test_clean_later_legacy_park_ignores_earlier_ref_leftover(tmp_path: Path) -> None:
    """Reviewer R2, legacy-record shape: an old ref is not evidence against a
    later clean record. Successful unpark intentionally leaves refs behind."""
    from lh_harness.workspace_park import unpark_workspace
    run_id = "run-old-leftover"
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("round 1\n", encoding="utf-8")
    first = park_workspace(run_id, repo, owner=_owner("main"))
    out = unpark_workspace(run_id, repo, backup_ref=first["backup_ref"],
                           stash_commit=first["stash_commit"], stash_message=first["stash"],
                           from_branch=first["from_branch"])
    assert out["unparked"]
    _git(repo, "stash", "drop", "stash@{0}")
    _git(repo, "push", "-q", "origin", "main")
    second = park_workspace(run_id, repo, owner=_owner("main"))
    assert second["parked"] and second["backup_ref"] is None, second
    clean = unpark_workspace(run_id, repo, backup_ref=None, stash_commit=None,
                             stash_message=None, from_branch="HEAD")
    assert clean["reason"] == "nothing_parked"


def test_late_stash_failure_never_borrows_old_same_name_stash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer R3: fail BEFORE a new stash exists, with an old same-name entry
    available. No new entry means failure and the dirty state is explicit."""
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("old\n", encoding="utf-8")
    first = park_workspace(RUN, repo, owner=_owner("main"))
    assert first["stash_commit"]
    _git(repo, "checkout", "-q", "main")
    (repo / "late.txt").write_text("new work\n", encoding="utf-8")
    real_git = park_module._git
    def fail_before_stash(repo_arg: Path, *args: str, **kwargs):
        if args[:2] == ("stash", "push"):
            raise WorkspaceParkError("simulated failure before stash creation")
        return real_git(repo_arg, *args, **kwargs)
    monkeypatch.setattr(park_module, "_git", fail_before_stash)
    result = park_workspace(RUN, repo, owner=_owner("main"))
    assert result["parked"] is False and result["stash_commit"] is None
    assert result["tree_dirty"] is True and "tree still dirty: True" in result["error"]
    assert (repo / "late.txt").read_text(encoding="utf-8") == "new work\n"


def test_late_stash_failure_finds_our_new_entry_below_another_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer N1: another run's stash above ours does not hide the new match."""
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("round 1\n", encoding="utf-8")
    real_git = park_module._git
    injected = {"done": False}
    def put_other_stash_on_top(repo_arg: Path, *args: str, **kwargs):
        if args[:2] == ("stash", "push") and not injected["done"]:
            ours = real_git(repo_arg, *args, **kwargs)
            (repo / "other.txt").write_text("other run\n", encoding="utf-8")
            real_git(repo_arg, "stash", "push", "-u", "-m", "lh-harness park other-run")
            injected["done"] = True
            raise WorkspaceParkError("simulated late reset failure")
        return real_git(repo_arg, *args, **kwargs)
    monkeypatch.setattr(park_module, "_git", put_other_stash_on_top)
    result = park_workspace(RUN, repo, owner=_owner("main"))
    assert injected["done"] and result["parked"] is True, result
    assert result["stash_commit"] == _git(repo, "stash", "list", "--format=%H").splitlines()[1]
    assert result["stash"] == f"lh-harness park {RUN}"
    from lh_harness.workspace_park import unpark_workspace
    out = unpark_workspace(RUN, repo, backup_ref=result["backup_ref"],
                           stash_commit=result["stash_commit"], stash_message=result["stash"],
                           from_branch=result["from_branch"])
    assert out["unparked"] and (repo / "notes.txt").read_text(encoding="utf-8") == "round 1\n"


def test_whole_park_deadline_reports_not_parked_and_marks_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No unbounded sequence of individually bounded git calls. On expiry the
    real terminal gate records parked=False and closes this park attempt."""
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("round 1\n", encoding="utf-8")
    runs_root = tmp_path / "runs"
    supervisor = _seed_run(runs_root, RUN, repo)
    monkeypatch.setattr(park_module, "_PARK_OVERALL_SECONDS", 0.0)
    supervisor._maybe_park_terminal_workspace(RUN, {"status": "failed"})
    events = [e for e in _events(runs_root, RUN) if e["type"] == "workspace.parked"]
    assert len(events) == 1
    assert events[0]["payload"]["parked"] is False
    assert "overall" in events[0]["payload"]["error"]
    assert supervisor._bus(RUN).read_owner()["parked_epoch"] == "0"


@pytest.mark.parametrize("stop_index", range(1, 14))
def test_resume_after_deadline_at_each_park_git_call_restores_or_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_index: int
) -> None:
    """Expire after every real Git call in park. The after-push IDs are kept;
    afterwards only byte-identical work or a named refusal is acceptable."""
    repo = _make_repo(tmp_path)
    expected = b"round bytes: \x00\x01\xff\n"
    (repo / "notes.txt").write_bytes(expected)
    runs_root = tmp_path / "runs"
    run_id = f"{RUN}-deadline-{stop_index}"
    supervisor = _seed_run(runs_root, run_id, repo)
    real_git = park_module._git
    calls = {"n": 0}

    def expire_after(repo_arg: Path, *args: str, **kwargs):
        proc = real_git(repo_arg, *args, **kwargs)
        calls["n"] += 1
        if calls["n"] == stop_index:
            # Model the real whole-park limit, not a one-off Git exception:
            # later Git calls must also see the expired operation context.
            park_module._GIT_DEADLINE.set(park_module.time.monotonic())
            raise WorkspaceParkDeadline("forced deadline after git call")
        return proc

    monkeypatch.setattr(park_module, "_git", expire_after)
    supervisor._maybe_park_terminal_workspace(run_id, {"status": "failed"})
    assert calls["n"] >= stop_index, "the requested real git call did not execute"
    events = [e for e in _events(runs_root, run_id) if e["type"] == "workspace.parked"]
    assert len(events) == 1
    payload = events[0]["payload"]
    if stop_index >= 8:
        assert payload["backup_ref"] == f"refs/lh-harness/parked/{run_id}.e0", payload
    if stop_index >= 10:
        assert payload["stash"] == f"lh-harness park {run_id} e0"
        assert payload["stash_commit"], payload
    try:
        supervisor._unpark_and_advance_resume(run_id)
    except ValueError as exc:
        message = str(exc)
        assert stop_index in (8, 9), (stop_index, message)
        assert f"refs/lh-harness/parked/{run_id}.e0" in message
        assert "uncommitted changes" in message
    else:
        assert (repo / "notes.txt").read_bytes() == expected, stop_index
        assert supervisor._bus(run_id).read_status()["status"] == "creating"


def _parked_run_with_read_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, ref: bool, stash_list: bool
) -> tuple[RunSupervisor, Path, Path, str, bytes, dict, dict]:
    """A REAL dirty e0 park, THEN a git whose ref / stash-list reads fail."""
    repo = _make_repo(tmp_path)
    expected = b"parked round bytes: \x00\x02\xfe\n"
    (repo / "notes.txt").write_bytes(expected)
    runs_root = tmp_path / "runs"
    run_id = f"{RUN}-readfail-{int(ref)}{int(stash_list)}"
    supervisor = _seed_run(runs_root, run_id, repo)
    supervisor._maybe_park_terminal_workspace(run_id, {"status": "failed"})
    owner = supervisor._bus(run_id).read_owner()
    assert owner["parked_epoch"] == "0"
    assert _git(repo, "rev-parse", "--verify", "--quiet", f"refs/lh-harness/parked/{run_id}.e0")
    assert _git(repo, "stash", "list", "--format=%H").strip()
    assert not (repo / "notes.txt").exists()
    # The shared snapshot helper reads the LEGACY ref name (absent for an epoch
    # park) and asserts on it; take the parts that apply to an epoch park.
    before = {
        "head": _head(repo), "branch": _branch(repo),
        "status": _git(repo, "status", "--porcelain"),
        "stash": _stash_list(repo),
        "stash_ids": _git(repo, "stash", "list", "--format=%H").split(),
        "epoch_ref": _git(repo, "rev-parse", "--verify", "--quiet", f"refs/lh-harness/parked/{run_id}.e0"),
    }
    # From here on, only the evidence reads fail: the resume must refuse with
    # the reason BEFORE touching the record, the tree, the epoch or the status.
    monkeypatch.setattr(
        park_module, "_git", _failing_read_git(park_module._git, ref=ref, stash_list=stash_list)
    )
    return supervisor, repo, runs_root, run_id, expected, owner, before


@pytest.mark.parametrize(
    ("ref", "stash_list"),
    [(True, False), (False, True), (True, True)],
    ids=["rev-parse-fails", "stash-list-fails", "both-fail"],
)
def test_failed_evidence_read_refuses_resume_with_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: bool, stash_list: bool
) -> None:
    """A FAILED ref or stash-list read refuses; only a successful empty read goes on."""
    supervisor, repo, runs_root, run_id, expected, owner, before = _parked_run_with_read_failure(
        tmp_path, monkeypatch, ref=ref, stash_list=stash_list
    )
    with pytest.raises(ValueError) as refused:
        supervisor._unpark_and_advance_resume(run_id)
    message = str(refused.value)
    assert "resume refused" in message
    if ref:
        assert READ_FAIL_REF in message, message
    if stash_list:
        assert READ_FAIL_LIST in message, message
    # Nothing moved: still terminal at epoch 0, tree untouched, work still parked.
    assert supervisor._bus(run_id).read_status()["status"] == "failed"
    assert supervisor._bus(run_id).read_owner()["parked_epoch"] == "0"
    assert supervisor._bus(run_id).read_owner().get("resume_epoch") == owner.get("resume_epoch")
    # The resume must not have restored the tree: the file stays in the stash.
    # (Read with the REAL git again; the injected one is still in place.)
    monkeypatch.undo()
    after = {
        "head": _head(repo), "branch": _branch(repo),
        "status": _git(repo, "status", "--porcelain"),
        "stash": _stash_list(repo),
        "stash_ids": _git(repo, "stash", "list", "--format=%H").split(),
        "epoch_ref": _git(repo, "rev-parse", "--verify", "--quiet", f"refs/lh-harness/parked/{run_id}.e0"),
    }
    assert after == before
    assert not (repo / "notes.txt").exists()


def test_successful_empty_evidence_read_still_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: Git's quiet not-found + an EMPTY stash list is not a failure."""
    repo = _make_repo(tmp_path)
    runs_root = tmp_path / "runs"
    run_id = f"{RUN}-readok"
    supervisor = _seed_run(runs_root, run_id, repo)
    real_git = park_module._git
    seen = {"list": 0}

    def counting(repo_arg: Path, *args: str, **kwargs):
        argv = [str(a) for a in args]
        if argv[:2] == ["stash", "list"]:
            seen["list"] += 1
        return real_git(repo_arg, *args, **kwargs)

    monkeypatch.setattr(park_module, "_git", counting)
    supervisor._unpark_and_advance_resume(run_id)
    assert seen["list"] >= 1
    assert supervisor._bus(run_id).read_status()["status"] == "creating"
    assert supervisor._bus(run_id).read_owner()["resume_epoch"] == 1


@pytest.mark.parametrize(
    ("ref", "stash_list"),
    [(True, False), (False, True), (True, True)],
    ids=["rev-parse-fails", "stash-list-fails", "both-fail"],
)
def test_post_limit_evidence_read_failure_keeps_reason_and_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: bool, stash_list: bool
) -> None:
    """Limit after the push, THEN the evidence read fails: the record keeps the
    ids it could read AND the read reason, and the resume refuses."""
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_bytes(b"limit then unreadable\n")
    runs_root = tmp_path / "runs"
    run_id = f"{RUN}-limit-readfail-{int(ref)}{int(stash_list)}"
    supervisor = _seed_run(runs_root, run_id, repo)
    real_git = park_module._git
    calls = {"n": 0}

    def expire_after_push(repo_arg: Path, *args: str, **kwargs):
        proc = real_git(repo_arg, *args, **kwargs)
        calls["n"] += 1
        if [str(a) for a in args][:2] == ["stash", "push"]:
            # The whole-park limit is now spent: the post-limit evidence read
            # runs with the SAME failing git the resume will see.
            monkeypatch.setattr(
                park_module, "_git", _failing_read_git(real_git, ref=ref, stash_list=stash_list)
            )
            park_module._GIT_DEADLINE.set(park_module.time.monotonic())
            raise WorkspaceParkDeadline("forced overall limit after stash push")
        return proc

    monkeypatch.setattr(park_module, "_git", expire_after_push)
    supervisor._maybe_park_terminal_workspace(run_id, {"status": "failed"})
    events = [e for e in _events(runs_root, run_id) if e["type"] == "workspace.parked"]
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["parked"] is False
    # Every id that the failing git still allowed is kept in the record:
    # the ref whenever rev-parse works, the stash whenever the list works.
    if not ref:
        assert payload["backup_ref"] == f"refs/lh-harness/parked/{run_id}.e0"
    if not stash_list:
        assert payload["stash"] == f"lh-harness park {run_id} e0"
        assert payload["stash_commit"]
    # The read failure is reported, never folded into an all-null "nothing there".
    if ref:
        assert READ_FAIL_REF in payload["error"], payload
    if stash_list:
        assert READ_FAIL_LIST in payload["error"], payload
    with pytest.raises(ValueError) as refused:
        supervisor._unpark_and_advance_resume(run_id)
    assert "resume refused" in str(refused.value)
    assert supervisor._bus(run_id).read_status()["status"] == "failed"
    assert supervisor._bus(run_id).read_owner()["parked_epoch"] == "0"


@pytest.mark.parametrize("which", ["before", "after"])
def test_park_stash_list_read_failure_never_claims_no_new_stash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """The park's own before/after lists: a FAILED read is never 'no new stash'."""
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_bytes(b"list read fails\n")
    runs_root = tmp_path / "runs"
    run_id = f"{RUN}-listfail-{which}"
    supervisor = _seed_run(runs_root, run_id, repo)
    real_git = park_module._git
    lists = {"n": 0}

    def fail_nth_list(repo_arg: Path, *args: str, **kwargs):
        argv = [str(a) for a in args]
        if argv[:2] == ["stash", "list"]:
            lists["n"] += 1
            # "after": the list stays unreadable from the park's after-read ON,
            # so the resume's own evidence read meets the same failed list.
            hit = lists["n"] >= 1 if which == "before" else lists["n"] >= 2
            if hit:
                import subprocess as _subprocess
                return _subprocess.CompletedProcess(
                    args=["git", *argv], returncode=128, stdout="", stderr=f"fatal: {READ_FAIL_LIST}\n",
                )
        return real_git(repo_arg, *args, **kwargs)

    monkeypatch.setattr(park_module, "_git", fail_nth_list)
    supervisor._maybe_park_terminal_workspace(run_id, {"status": "failed"})
    events = [e for e in _events(runs_root, run_id) if e["type"] == "workspace.parked"]
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["parked"] is False
    assert READ_FAIL_LIST in payload["error"], payload
    assert "no new stash" not in payload["error"], payload
    assert payload["backup_ref"] == f"refs/lh-harness/parked/{run_id}.e0"
    if which == "before":
        # Refused BEFORE the push: nothing was stashed, the tree still has the work.
        assert _git(repo, "stash", "list", "--format=%H").strip() == ""
        assert (repo / "notes.txt").read_bytes() == b"list read fails\n"
        assert "no stash was attempted" in payload["error"]
    else:
        # The push ran; whether it stored our work was UNREADABLE, so the record
        # must not say "nothing new" and the resume must refuse (list still fails).
        assert payload["stash"] == f"lh-harness park {run_id} e0"
        assert "could not be read after the push" in payload["error"]
    with pytest.raises(ValueError):
        supervisor._unpark_and_advance_resume(run_id)
    assert supervisor._bus(run_id).read_status()["status"] == "failed"


def test_message_only_unpark_distinguishes_failed_list_from_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct legacy restore by message: a FAILED list read refuses with the read
    reason; a successful EMPTY list keeps saying the stash is gone."""
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_bytes(b"legacy\n")
    parked = park_workspace(RUN, repo, epoch=None)
    assert parked["parked"] and parked["stash"]
    head = _head(repo)

    monkeypatch.setattr(park_module, "_git", _failing_read_git(park_module._git, ref=False, stash_list=True))
    with pytest.raises(WorkspaceUnparkError, match=READ_FAIL_LIST):
        unpark_workspace(RUN, repo, backup_ref=parked["backup_ref"], stash_commit=None,
                         stash_message=parked["stash"], from_branch="main", epoch=None)
    assert _head(repo) == head
    monkeypatch.undo()

    _git(repo, "stash", "drop", "stash@{0}")
    with pytest.raises(WorkspaceUnparkError, match="is gone"):
        unpark_workspace(RUN, repo, backup_ref=parked["backup_ref"], stash_commit=None,
                         stash_message=parked["stash"], from_branch="main", epoch=None)
    assert _head(repo) == head


@pytest.mark.parametrize("legacy", [False, True], ids=["epoch-record", "old-build-record"])
def test_unparks_own_ref_read_failure_is_a_refusal_with_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    """The evidence read succeeds, unpark's OWN ref read fails: still a refusal.

    Review 8140107173 at 81adf53e: the read error escaped the resume as
    ``WorkspaceParkError``, which neither the service nor the web route knows.
    """
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("round 1\n", encoding="utf-8")
    runs_root = tmp_path / "runs"
    run_id = f"{RUN}-second-read-{'old' if legacy else 'epoch'}"
    supervisor = _seed_run(runs_root, run_id, repo)
    if legacy:
        park_workspace(
            run_id, repo, owner=_owner("main"),
            record_event=lambda kind, payload: supervisor._record_park_event(run_id, kind, payload),
        )
        ref = f"refs/lh-harness/parked/{run_id}"
    else:
        supervisor._maybe_park_terminal_workspace(run_id, {"status": "failed"})
        ref = f"refs/lh-harness/parked/{run_id}.e0"
    assert not (repo / "notes.txt").exists()
    stash_before = _stash_list(repo)
    real_git = park_module._git
    failing_git = _failing_read_git(real_git, ref=True, stash_list=False)
    reads = {"parked": 0}

    def second_read_fails(repo_arg: Path, *args: str, **kwargs):
        if [str(a) for a in args] == ["rev-parse", "--verify", "--quiet", ref]:
            reads["parked"] += 1
            if legacy or reads["parked"] > 1:
                return failing_git(repo_arg, *args, **kwargs)
        return real_git(repo_arg, *args, **kwargs)

    monkeypatch.setattr(park_module, "_git", second_read_fails)
    with pytest.raises(ValueError, match="resume refused") as refused:
        supervisor._unpark_and_advance_resume(run_id)
    assert READ_FAIL_REF in str(refused.value)
    assert ref in str(refused.value)
    monkeypatch.undo()
    assert reads["parked"] == (1 if legacy else 2)
    assert supervisor._bus(run_id).read_status()["status"] == "failed"
    assert _stash_list(repo) == stash_before
    assert not (repo / "notes.txt").exists()
    # The same run resumes once git answers again: nothing was lost or marked.
    supervisor._unpark_and_advance_resume(run_id)
    assert (repo / "notes.txt").read_text(encoding="utf-8") == "round 1\n"
