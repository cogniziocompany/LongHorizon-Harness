"""easybutt0n-415 acceptance: a synthetic credential never reaches the run record.

One real manager round is driven end to end through the real plumbing
(``lh_harness.manager.run`` + ``LocalEnvironment`` + the real round/ledger/
event/report writers) with a fake executor whose output echoes a SYNTHETIC
``GH_TOKEN`` three ways: plain, inside an ``https://x-access-token:<value>@``
URL, and inside JSON.  The test then proves the value appears NOWHERE the run
persisted or served it:

* every file under the run directory, read as bytes (full walk, filenames
  included), which covers round transcripts, tool outputs, the raw and
  normalized trajectories, episode records, the final response, events.jsonl,
  rounds.jsonl, report.json, agent.log and chat.jsonl;
* the snapshot API response (``GET /api/runs/{id}/snapshot``), invoked
  in-process through the FastAPI TestClient over the same run directory;
* the ``final_response`` field of the returned report and of the snapshot;
* the fleet-admin telemetry (events + round content + report), captured
  through a recording fake reporter so the API write path is exercised with
  NO socket.

and that the fixed marker ``[REDACTED:GH_TOKEN]`` does appear in each.

The subject harness runs with a MINIMAL environment: the synthetic GH_TOKEN
plus only what the harness needs (PATH/HOME/TMPDIR/LANG/PYTHONDONTWRITEBYTECODE).
No other real secret variable is inherited, so only the synthetic value is a
rule-(a) secret during the round.  The synthetic value is built at runtime by
concatenation so this file holds no full token-shaped literal.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lh_harness import caller_auth
from lh_harness.credential_mask import GH_TOKEN_MARKER
from lh_harness.dashboard.state import DashboardState
from lh_harness.environment.local import LocalEnvironment
from lh_harness.manager import run
from lh_harness.supervisor.service import RunSupervisor
from lh_harness.types import EpisodeResult, HarnessConfig
from lh_harness.webapi.server import create_app

# Synthetic only.  Built at runtime; never a real credential.
SYN = "ghp_" + "SYNTHETICtestvalue" + "0" * 22
assert len(SYN) >= 8 and SYN.startswith("ghp_")

# The three echo forms the executor emits.
PLAIN = f"executor saw the token {SYN} in the environment"
URL = f"git clone https://x-access-token:{SYN}@github.com/x/y"
JSON_LINE = json.dumps({"token": SYN, "note": "inside json"})
EXECUTOR_OUTPUT = "\n".join((PLAIN, URL, JSON_LINE))

# Minimal environment for the subject harness process.  Only what it needs.
_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TZ")


@pytest.fixture
def minimal_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run the subject with ONLY the synthetic GH_TOKEN plus necessities.

    Every other variable is removed for the duration of the test, so no real
    secret held by the developer/CI environment is a rule-(a) secret and none
    can leak into (or affect) the run record.  The original environment is
    restored on teardown.
    """
    saved = dict(os.environ)
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "tmp").mkdir()
    fresh: dict[str, str] = {
        "HOME": str(home),
        "TMPDIR": str(tmp_path / "tmp"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "GH_TOKEN": SYN,
    }
    for name in _PASSTHROUGH:
        if name in saved:
            fresh[name] = saved[name]
    os.environ.clear()
    os.environ.update(fresh)
    monkeypatch.setattr(caller_auth, "_CAPTURED_SECRETS", {})
    yield fresh
    os.environ.clear()
    os.environ.update(saved)


class _RecordingReporter:
    """Stand-in for the fleet reporter: captures every queued payload, no socket."""

    def __init__(self) -> None:
        self.enabled = True
        self.events: list[Any] = []
        self.round_content: list[tuple[Any, Any, Any, Any, Any]] = []

    def queue_event(self, event: Any) -> None:
        self.events.append(event)

    def queue_round_content(self, run_id, round_index, artifacts, trajectories, report=None) -> None:
        self.round_content.append((run_id, round_index, artifacts, trajectories, report))

    def queue_heartbeat(self, *args: Any, **kwargs: Any) -> None:
        pass

    def stop(self) -> None:
        pass


@pytest.fixture
def fleet_post_mock(monkeypatch: pytest.MonkeyPatch) -> _RecordingReporter:
    """Mock the fleet-admin POST: every hook is routed to an in-memory recorder."""
    from lh_harness.fleet import reporter as reporter_module

    recorder = _RecordingReporter()
    monkeypatch.setattr(reporter_module, "get_reporter", lambda *a, **k: recorder)
    return recorder


class _EchoExecutor:
    """Fake CLI/GUI executor whose output echoes the synthetic token 3 ways."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def run_episode(self, prompt, _env, _budget, live_trajectory_path=None):
        self.prompts.append(str(prompt))
        return EpisodeResult(
            status="done",
            actions_log=EXECUTOR_OUTPUT,
            metadata={
                "assistant_visible_output": EXECUTOR_OUTPUT,
                "command": f"GH_TOKEN={SYN} ./do-work.sh",
                "stderr_tail": f"warning: token {SYN} used",
            },
        )


class _Scripted:
    """Replies with a fixed text regardless of prompt."""

    def __init__(self, reply: str) -> None:
        self._reply = reply

    async def run_episode(self, prompt, _env, _budget, live_trajectory_path=None):
        return EpisodeResult(status="done", actions_log=self._reply)


_PLAN = "Next: cli\n\nCurrent Task State:\nstill working\n\nPlan:\nrun the thing"
_AUDIT = "Status: complete\nIntegrity: clean\nContract audit: aligned\n\nSummary:\nverified"
_DONE = "Next: done\n\nCurrent Task State:\nall finished"


def _walk_bytes(root: Path) -> list[tuple[Path, bytes]]:
    """Every regular file under ``root`` as (relative path, raw bytes)."""
    found: list[tuple[Path, bytes]] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            continue
        if path.is_file():
            found.append((path.relative_to(root), path.read_bytes()))
    return found


@pytest.mark.asyncio
async def test_synthetic_credential_never_reaches_the_run_record(
    tmp_path: Path, minimal_env, fleet_post_mock: _RecordingReporter
) -> None:
    # --- the subject harness runs ONE real round with a minimal environment ---
    assert set(minimal_env) <= {"HOME", "TMPDIR", "PYTHONDONTWRITEBYTECODE", "GH_TOKEN", *_PASSTHROUGH}
    assert minimal_env["GH_TOKEN"] == SYN
    assert "ANTHROPIC_API_KEY" not in minimal_env and "GITHUB_TOKEN" not in minimal_env

    runs_root = tmp_path / "runs"
    run_dir = runs_root / "eb415-acceptance"
    log_dir = run_dir / "lh_harness"
    executor = _EchoExecutor()
    report = await run(
        task="echo the credential three ways",
        env=LocalEnvironment(str(tmp_path / "tmp")),
        config=HarnessConfig(
            max_total_episodes=2,
            workspace_path=str(tmp_path / "workspace"),
            harness_dir=str(tmp_path / "workspace" / ".harness"),
            log_dir=str(log_dir),
            runs_root=str(runs_root),
        ),
        manager_agent=_Scripted(_PLAN),
        cli_executor_agent=executor,
        gui_executor_agent=executor,
        cli_auditor_agent=_Scripted(_AUDIT),
        gui_auditor_agent=_Scripted(_AUDIT),
        final_response_agent=_EchoExecutor(),
    )

    # The round really ran: the executor saw a prompt and the report has rounds.
    assert executor.prompts, "the executor must have been driven"
    assert report["rounds_run"] >= 1
    syn_bytes = SYN.encode("utf-8")
    marker = GH_TOKEN_MARKER.encode("utf-8")

    # --- 1. final_response (returned report) ---
    assert SYN not in report["final_response"]
    assert GH_TOKEN_MARKER in report["final_response"]
    assert SYN not in json.dumps(report, ensure_ascii=False)

    # --- 2. the run directory: every file, every byte, filenames included ---
    files = _walk_bytes(run_dir)
    assert files, "the run must have persisted artifacts"
    # The write sites we rely on were all produced.
    names = {str(rel) for rel, _ in files}
    for expected in (
        "lh_harness/role_orchestration/rounds.jsonl",
        "lh_harness/role_orchestration/events.jsonl",
        "lh_harness/role_orchestration/report.json",
        "lh_harness/report.json",
        "lh_harness/role_orchestration/final_response.txt",
        "lh_harness/role_orchestration/rounds/round_001/executor_output.txt",
        "lh_harness/role_orchestration/rounds/round_001/executor_raw_trajectory.jsonl",
        "lh_harness/role_orchestration/orchestration_transcript.txt",
        "agent.log",
        "chat.jsonl",
    ):
        assert expected in names, f"missing write-site artifact: {expected}"
    for rel, payload in files:
        assert syn_bytes not in rel.name.encode("utf-8"), f"synthetic value in filename: {rel}"
        assert syn_bytes not in payload, f"synthetic value persisted in {rel}"
    joined = b"".join(payload for _, payload in files)
    assert marker in joined, "the marker must appear in the run record"

    # --- 3. the fleet-admin API write path (events + round content + report) ---
    assert fleet_post_mock.events, "events must have been queued to the fleet hook"
    assert fleet_post_mock.round_content, "round content must have been queued to the fleet hook"
    fleet_blob = json.dumps(
        {
            "events": [getattr(e, "__dict__", e) for e in fleet_post_mock.events],
            "rounds": [
                [a, b, c, d, (r if isinstance(r, (dict, list)) else str(r))]
                for a, b, c, d, r in fleet_post_mock.round_content
            ],
        },
        default=str,
    )
    assert SYN not in fleet_blob
    assert GH_TOKEN_MARKER in fleet_blob

    # --- 4. the snapshot API, in-process over the same run directory ---
    state = DashboardState(log_dir, runs_root=runs_root)
    app = create_app(
        state=state,
        runs_root=runs_root,
        supervisor=RunSupervisor(runs_root),
        control_enabled=False,
        bind_host="127.0.0.1",
        probe_open_pr=None,
        caller_configs=None,
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        snapshot = client.get("/api/runs/eb415-acceptance/snapshot")
        assert snapshot.status_code == 200, snapshot.text
        snapshot_text = snapshot.text
        for name in ("executor_output.txt", "executor_raw_trajectory.jsonl"):
            art = client.get(
                f"/api/runs/eb415-acceptance/rounds/1/artifacts/{name}"
            )
            assert art.status_code == 200
            assert SYN not in art.text, f"artifact {name} leaked through the API"
            assert GH_TOKEN_MARKER in art.text
        events = client.get("/api/runs/eb415-acceptance/events")
        assert events.status_code == 200
        assert SYN not in events.text

    assert SYN not in snapshot_text
    snapshot_json = snapshot.json()
    assert SYN not in snapshot_json["run"]["final_response"]
    assert GH_TOKEN_MARKER in snapshot_json["run"]["final_response"]
    assert GH_TOKEN_MARKER in snapshot_text
    # The rounds carry the masked executor output in the API response.
    assert any(GH_TOKEN_MARKER in str(r.get("executor_output", "")) for r in snapshot_json["rounds"])
