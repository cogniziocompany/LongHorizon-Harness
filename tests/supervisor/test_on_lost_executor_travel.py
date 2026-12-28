"""easybutt0n-493 slice B2: "ask" reaches the worker on every start of it.

The option lives on the queue entry.  A run that was told to ask before a lost
executor is started again must still ask after a resume, a retry and a restart
of the service, because each of them builds a new worker command.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Any

import pytest

from lh_harness.supervisor.service import RunSupervisor
from lh_harness.webapi.snapshot import _provenance

from ..test_resume import _terminal_run, supervisor  # noqa: F401  (fixture)

FLAG = "--on-lost-executor=ask"


def _command(created: dict[str, Any]) -> list[str]:
    return list(created["owner"]["command"])


def test_q4_ask_is_in_the_first_command_once_and_in_the_record(supervisor: RunSupervisor) -> None:  # noqa: F811
    created = supervisor.create_run(task="do it", max_rounds=2, on_lost_executor="ask")
    assert _command(created).count(FLAG) == 1
    assert created["owner"]["on_lost_executor"] == "ask"


@pytest.mark.parametrize("value", [None, "continue"])
def test_q4_continue_leaves_command_and_record_as_they_were(supervisor: RunSupervisor, value: str | None) -> None:  # noqa: F811
    created = supervisor.create_run(task="do it", max_rounds=2, on_lost_executor=value)
    assert not [part for part in _command(created) if "lost-executor" in part]
    assert "on_lost_executor" not in created["owner"]


@pytest.mark.parametrize("mode", ["continue", "retry"])
def test_q5_every_resume_still_asks(supervisor: RunSupervisor, mode: str) -> None:  # noqa: F811
    run_id = f"20990101T000000Z_ask_{mode}"
    _terminal_run(supervisor, supervisor.runs_root / run_id, run_id, on_lost_executor="ask")
    created = supervisor.resume(run_id, mode=mode)
    assert _command(created).count(FLAG) == 1
    assert created["owner"]["on_lost_executor"] == "ask", "the next resume reads this record"


def test_q5_a_second_supervisor_resumes_from_the_record_alone(supervisor: RunSupervisor) -> None:  # noqa: F811
    """What a restarted service has: the files, nothing in memory."""

    run_id = "20990101T000000Z_restart"
    _terminal_run(supervisor, supervisor.runs_root / run_id, run_id, on_lost_executor="ask")
    restarted = RunSupervisor(supervisor.runs_root, workspace_root=supervisor.workspace_root)
    assert _command(restarted.resume(run_id, mode="continue")).count(FLAG) == 1


@pytest.mark.parametrize("mode", ["continue", "retry"])
@pytest.mark.parametrize("bad", ["", "never", "ASK", 1, ["ask"], {}])
def test_q6_an_unknown_value_refuses_before_anything_changes(
    supervisor: RunSupervisor, mode: str, bad: Any  # noqa: F811
) -> None:
    run_id = "20990101T000000Z_damaged"
    run_dir = supervisor.runs_root / run_id
    _terminal_run(supervisor, run_dir, run_id, on_lost_executor=bad)
    before = (run_dir / "control" / "owner.json").read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="on_lost_executor"):
        supervisor.resume(run_id, mode=mode)
    assert (run_dir / "control" / "owner.json").read_text(encoding="utf-8") == before
    assert [item.name for item in supervisor.runs_root.iterdir() if item.is_dir() and item.name.startswith("2099")] == [run_id]


def test_the_worker_parser_takes_the_flag_the_supervisor_writes() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "lh_harness", "run", "--task=x", "--on-lost-executor=never"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert done.returncode == 2 and "continue, ask" in done.stderr


def test_the_snapshot_names_it_only_when_the_run_asks() -> None:
    assert _provenance({"on_lost_executor": "ask"})["on_lost_executor"] == "ask"
    assert "on_lost_executor" not in _provenance({"agent": "codex"})


@pytest.mark.parametrize("value", ["ask", "continue"])
def test_the_launcher_hands_over_what_the_entry_says(tmp_path, value: str) -> None:
    import asyncio

    from lh_harness.launcher import Launcher
    from lh_harness.queue import default_queue_config

    from ..webapi.test_launcher import FakeSupervisor, _base_entry, _fixture

    class Recording(FakeSupervisor):
        def create_run(self, **kwargs: Any) -> dict[str, Any]:
            self.handed_over = kwargs.get("on_lost_executor")
            return super().create_run(**kwargs)

    root, store, _unused = _fixture(tmp_path)
    recording = Recording(root)
    store.create({**_base_entry(), "on_lost_executor": value})
    asyncio.run(Launcher(recording, store, queue_config=default_queue_config()).tick())
    assert recording.handed_over == value


@pytest.mark.parametrize("bad", ["", "never", "ASK", 1])
def test_a_damaged_entry_is_not_launched_as_continue(supervisor: RunSupervisor, bad: Any) -> None:  # noqa: F811
    with pytest.raises(ValueError, match="on_lost_executor"):
        supervisor.create_run(task="do it", max_rounds=2, on_lost_executor=bad)
    assert not supervisor.runs_root.exists() or not [p for p in supervisor.runs_root.iterdir() if p.name[:2] == "20"]


def test_live_postgres_keeps_ask_and_a_damaged_value(tmp_path) -> None:
    from lh_harness import pg_queue

    from ..webapi.test_launcher import _base_entry
    from ..webapi.test_pg_queue_retry_columns import _live_store

    store = _live_store()
    entry = store.create({**_base_entry(), "name": f"b2-{id(tmp_path)}", "on_lost_executor": "ask"})
    fresh = pg_queue.PgQueueStore(store.database_url)
    read = fresh.get(entry.queue_id)
    assert read is not None and read.on_lost_executor == "ask"
    read.on_lost_executor = "never"
    fresh.update(read)
    assert pg_queue.PgQueueStore(store.database_url).get(entry.queue_id).on_lost_executor == "never"


@pytest.mark.parametrize(("first", "second"), [("ask", "continue"), ("continue", "ask"), (None, "ask")])
def test_one_key_never_answers_for_the_other_choice(supervisor: RunSupervisor, first: Any, second: Any) -> None:  # noqa: F811
    from lh_harness.supervisor.service import IdempotencyConflict

    made = supervisor.create_run(task="do it", max_rounds=2, on_lost_executor=first, idempotency_key="k1")
    again = supervisor.create_run(task="do it", max_rounds=2, on_lost_executor=first, idempotency_key="k1")
    assert again["id"] == made["id"] and again["owner"].get("on_lost_executor") == made["owner"].get("on_lost_executor")
    with pytest.raises(IdempotencyConflict):
        supervisor.create_run(task="do it", max_rounds=2, on_lost_executor=second, idempotency_key="k1")


def test_continue_and_a_missing_option_share_the_old_fingerprint(supervisor: RunSupervisor) -> None:  # noqa: F811
    made = supervisor.create_run(task="do it", max_rounds=2, idempotency_key="k2")
    assert supervisor.create_run(task="do it", max_rounds=2, on_lost_executor="continue", idempotency_key="k2")["id"] == made["id"]


def test_the_direct_create_route_carries_or_refuses_it(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from lh_harness.webapi.server import create_app

    from ..test_resume import FakeProcess

    monkeypatch.setattr("lh_harness.supervisor.service.subprocess.Popen", lambda *a, **k: FakeProcess())
    (tmp_path / "workspace").mkdir()
    monkeypatch.setattr("lh_harness.supervisor.service.os.killpg", lambda *a, **k: None)
    owner_of_runs = RunSupervisor(tmp_path / "runs", workspace_root=tmp_path / "workspace")
    api = TestClient(
        create_app(runs_root=tmp_path / "runs", supervisor=owner_of_runs, control_enabled=True),
        base_url="http://127.0.0.1",
    )

    def _owner(run_id: str) -> dict[str, Any]:
        import json

        return json.loads((tmp_path / "runs" / run_id / "control" / "owner.json").read_text(encoding="utf-8"))

    asked = api.post("/api/runs", json={"task": "do it", "on_lost_executor": "ask"})
    assert asked.status_code == 200, asked.text
    record = _owner(asked.json()["run"]["id"])
    assert record["on_lost_executor"] == "ask" and FLAG in record["command"]
    plain = api.post("/api/runs", json={"task": "do it"})
    assert "on_lost_executor" not in _owner(plain.json()["run"]["id"])
    refused = api.post("/api/runs", json={"task": "do it", "on_lost_executor": "never"})
    assert refused.status_code == 400 and "continue, ask" in refused.text
