"""easybutt0n-140: terminal observers park once and never forget parked work."""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

import lh_harness.supervisor.service as service_module
import lh_harness.workspace_park as park_module
from lh_harness.supervisor.service import RunSupervisor
from lh_harness.workspace_park import WorkspaceParkError, park_workspace, unpark_marker_path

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
    assert payload["stash"] == f"lh-harness park {RUN}"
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
