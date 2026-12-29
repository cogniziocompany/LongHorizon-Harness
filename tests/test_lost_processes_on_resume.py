# easybutt0n-493 slice C, the manager side: a resume ends the processes of the
# lost worker before it moves a record, asks or starts anything; when it can
# not prove and end them it starts nothing.  The worker is a REAL process and
# dies by a REAL SIGKILL, because that is the only end the cleanup handlers of
# utils/process_group.py do not see.

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from lh_harness import lost_processes, manager
from lh_harness.environment.local import LocalEnvironment
from lh_harness.launcher import _classify_failure_cause
from lh_harness.types import EpisodeResult
from lh_harness.utils import episode_registry

from .test_ask_before_repeat import _config_for, _lost_events, _executor_start_events, _recording_hook
from .test_checkpoint_restore_recovery import _CLEAN_AUDIT, _DONE, _EXECUTED, _PLAN
from .test_e2b_mid_round_restore import _events

pytestmark = pytest.mark.asyncio

_REPO = Path(__file__).resolve().parent.parent
DELAY = 4.0  # the shell of the lost worker makes its effect this late


class _ShellAgent:
    """Scripted, but its executor turn really runs ``command`` through ``exec``."""

    def __init__(self, replies: list[str], command: str) -> None:
        self.replies, self.command, self.calls = list(replies), command, 0

    async def run_episode(self, prompt, env, _budget, live_trajectory_path=None):
        self.calls += 1
        reply = self.replies.pop(0)
        if reply == _EXECUTED:
            await env.exec(self.command, timeout=60)
        return EpisodeResult(status="done", actions_log=reply)


async def _work(root: Path, *, resume: bool, replies: list[str], command: str, option: str | None = None, hook=None):
    agent = _ShellAgent(replies, command)
    report = await manager.run(
        task="finish the refactor", env=LocalEnvironment(str(root / "tmp")), config=_config_for(root, option),
        agent=agent, resume=resume, human_hook=hook,
    )
    return report, agent


def _worker_main(root: str) -> None:
    """Body of the worker process that gets killed."""
    import asyncio

    base = Path(root)
    late = f"echo up > '{base}/up'; sleep {DELAY}; echo lost >> '{base}/effects'; sleep 30"
    asyncio.run(_work(base, resume=False, replies=[_PLAN, _EXECUTED], command=late))


def _lose_a_worker(root: Path) -> dict[str, Any]:
    """Kill the worker while its shell still owes the effect; returns the open record."""
    root.mkdir()
    env = {**os.environ, "PYTHONPATH": f"{_REPO / 'src'}{os.pathsep}{_REPO}"}
    code = f"from tests.test_lost_processes_on_resume import _worker_main; _worker_main({str(root)!r})"
    worker = subprocess.Popen([sys.executable, "-c", code], cwd=_REPO, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while not (root / "up").exists():
            assert worker.poll() is None and time.monotonic() < deadline, "the worker never reached its executor"
            time.sleep(0.02)
    finally:
        os.kill(worker.pid, signal.SIGKILL)
        worker.wait(timeout=10)
    records = [json.loads(p.read_text()) for p in _registry(root).glob("*.json")]
    (record,) = [r for r in records if r["state"] == "open"]
    return record


def _registry(root: Path) -> Path:
    return root / "logs" / "role_orchestration" / "episodes"


def _alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def _effects(root: Path) -> list[str]:
    path = root / "effects"
    return path.read_text().split() if path.exists() else []


@pytest.fixture
def lost(tmp_path: Path):
    root = tmp_path / "run"
    record = _lose_a_worker(root)
    assert _alive(record["pgid"]), "the shell did not outlive its worker"
    started = time.monotonic()
    try:
        yield root, record, lambda: time.sleep(max(0.0, DELAY + 1.0 - (time.monotonic() - started)))
    finally:
        if _alive(record["pgid"]):
            os.killpg(record["pgid"], signal.SIGKILL)


REST = [_EXECUTED, _CLEAN_AUDIT, _DONE, "the final answer"]


async def test_the_lost_shell_is_ended_and_the_effect_happens_once(lost) -> None:
    root, record, wait = lost
    report, _ = await _work(root, resume=True, replies=REST, command=f"echo new >> '{root}/effects'")
    assert not _alive(record["pgid"])
    wait()
    assert _effects(root) == ["new"], "the lost shell repeated the effect"
    (event,) = _lost_events(root)
    assert [e["outcome"] for e in event["settled_processes"]] == ["ended"]
    assert event["settled_processes"][0]["pgid"] == record["pgid"]
    assert report["status"] not in ("failed", "cancelled"), report


async def test_counter_proof_without_the_settle_the_effect_happens_twice(lost, monkeypatch) -> None:
    root, _, wait = lost
    monkeypatch.setattr(manager, "settle_lost_processes", lambda *a: ([], ""))
    await _work(root, resume=True, replies=REST, command=f"echo new >> '{root}/effects'")
    wait()
    assert sorted(_effects(root)) == ["lost", "new"]


async def test_ask_opens_its_question_only_after_the_shell_is_gone(lost) -> None:
    root, record, wait = lost
    seen: list[bool] = []
    hook, calls = _recording_hook()

    async def watching(context):
        if context.get("phase") == "end_of_round" and context.get("question"):
            seen.append(_alive(record["pgid"]))
        return await hook(context)

    await _work(root, resume=True, replies=REST, command=f"echo new >> '{root}/effects'", option="ask", hook=watching)
    assert seen and seen[0] is False, "the question was asked while the lost shell was alive"
    wait()
    assert "lost" not in _effects(root)


def _spoil(kind: str, root: Path, record: dict[str, Any]) -> None:
    path = _registry(root) / f"{record['episode_id']}.json"
    if kind == "record gone":
        path.unlink()
    elif kind == "half a record":
        path.write_text(path.read_text()[:40])
    elif kind == "another start time":
        path.write_text(json.dumps({**record, "start_ticks": "1"}))
    elif kind == "registry gone":
        for item in _registry(root).iterdir():
            item.unlink()
        _registry(root).rmdir()
    elif kind == "index gone":
        (_registry(root) / episode_registry.INDEX_NAME).unlink()
    elif kind == "registry emptied":
        for item in _registry(root).iterdir():
            item.unlink()
    elif kind == "index cut to nothing":
        (_registry(root) / episode_registry.INDEX_NAME).write_text("")
        path.unlink()
    elif kind == "header only":
        (_registry(root) / episode_registry.INDEX_NAME).write_text(episode_registry.INDEX_HEADER + "\n")
        path.unlink()
    elif kind == "older build":
        _spoil("registry gone", root, record)
        ledger = root / "logs" / "role_orchestration" / "events.jsonl"
        lines = [json.loads(line) for line in ledger.read_text().splitlines()]
        for item in lines:
            item.pop("episode_registry", None)
        ledger.write_text("".join(json.dumps(item) + "\n" for item in lines))


@pytest.mark.parametrize("option", ["continue", "ask"])
@pytest.mark.parametrize("kind", ["record gone", "half a record", "another start time", "registry gone", "older build", "kill fails",
                                  "index gone", "registry emptied", "index cut to nothing", "header only"])
async def test_a_doubt_starts_nothing(lost, monkeypatch, kind: str, option: str) -> None:
    root, record, _ = lost
    if kind == "kill fails":
        monkeypatch.setattr(episode_registry, "_signal", lambda *a: None)
        monkeypatch.setattr(
            lost_processes, "settle_lost_episodes",
            lambda d, r: episode_registry.settle_lost_episodes(d, r, timeout_seconds=0.3),
        )
    _spoil(kind, root, record)
    rounds = root / "logs" / "role_orchestration" / "rounds"
    before = {p: p.read_bytes() for p in rounds.rglob("*") if p.is_file()}
    starts = len(_executor_start_events(root))
    hook, calls = _recording_hook()
    report, agent = await _work(root, resume=True, replies=REST, command=f"echo new >> '{root}/effects'", option=option, hook=hook)
    assert report["status"] == "failed" and report["abort_reason"] == "lost_episode_unsettled", report
    assert agent.calls == 0 and calls == [], "a role was started or a question was asked"
    assert {p: p.read_bytes() for p in rounds.rglob("*") if p.is_file()} == before, "a record was moved"
    assert len(_executor_start_events(root)) == starts and _lost_events(root) == []
    assert [e for e in _events(root / "logs" / "role_orchestration") if e["event"] == "lost_episode_unsettled"]
    assert _alive(record["pgid"]), "a process that was not proven was signalled"
    # No successor either: the launcher must not queue the run again, whatever else the text says.
    for text in (report["abort_reason"], f"{report['abort_reason']} | {report.get('failure_reason')} | NO_OUTPUT_STALL | 429"):
        assert _classify_failure_cause(text) is None


async def test_the_registry_is_off_after_the_run(tmp_path: Path) -> None:
    from lh_harness.utils.episode_registry import is_configured

    root = tmp_path / "run"
    await _work(root, resume=False, replies=[_PLAN, *REST], command="true")
    assert not is_configured()
    states = {json.loads(p.read_text())["state"] for p in _registry(root).glob("*.json")}
    assert states == {"ended"}


async def test_nothing_runs_before_the_settle_not_even_the_layout(lost, monkeypatch) -> None:
    root, record, _ = lost
    order: list[str] = []
    settle, layout = manager.settle_lost_processes, manager._ensure_remote_layout

    def first(*args):
        order.append("settle")
        return settle(*args)

    async def second(*args):
        order.append(f"layout, registry {episode_registry.is_configured()}, shell alive {_alive(record['pgid'])}")
        return await layout(*args)

    monkeypatch.setattr(manager, "settle_lost_processes", first)
    monkeypatch.setattr(manager, "_ensure_remote_layout", second)
    await _work(root, resume=True, replies=REST, command="true")
    assert order == ["settle", "layout, registry True, shell alive False"]


@pytest.mark.parametrize("only_the_role_report", [False, True])
async def test_a_finished_report_too_large_to_read_is_kept(lost, monkeypatch, only_the_role_report: bool) -> None:
    root, record, _ = lost
    _spoil("another start time", root, record)
    monkeypatch.setattr(manager, "_MAX_PRESERVED_REPORT_BYTES", 200)
    reports = [root / "logs" / "report.json", root / "logs" / "role_orchestration" / "report.json"]
    if only_the_role_report:
        reports.pop(0).unlink(missing_ok=True)
    for path in reports:
        path.write_text(json.dumps({"status": "complete", "final_response": "x" * 500}))
    before = [path.read_bytes() for path in reports]
    report, agent = await _work(root, resume=True, replies=REST, command="true")
    assert report["abort_reason"] == "lost_episode_unsettled" and agent.calls == 0
    assert [path.read_bytes() for path in reports] == before
