"""easybutt0n-140: terminal observers park once and never forget parked work."""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

import lh_harness.supervisor.service as service_module
import lh_harness.workspace_park as park_module
from lh_harness.supervisor.service import RunSupervisor
from lh_harness.workspace_park import WorkspaceParkDeadline, WorkspaceParkError, park_workspace, unpark_marker_path

from .test_launcher_workspace_guard import _git, _make_repo
from .test_workspace_park import _owner, _snapshot

RUN = "20261228T030002Z_1df81e1d"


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
