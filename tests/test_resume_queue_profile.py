"""easybutt0n-440 (PR 286 review, B-2): resume / continue of a run whose owner
record carries NO ``mcp_profile`` anywhere, started from a queue entry.

The review's g2: a pre-PR ``owner.json`` (every ``mcp_profile`` key removed)
resumed with ``mode="retry"`` from a NEW ``none`` entry spawned with tools --
``argv_flags: {}``, ``reservation.mcp_profile: null``.  The reservation won and
the worker ran on the default, which is the exact fallback this PR removes.

Contract (B-2):
  * the owner record is read FIRST; a record that carries a profile is unchanged;
  * a record WITHOUT any profile consults the queue entry (``queue_profile_resolver``);
  * the entry names a KNOWN profile -> it is used for BOTH the reservation and the
    worker argv (never the default);
  * the entry names a NONEXISTENT profile -> refused with a reason, never the default;
  * the entry names none (null or absent) -> today's default path, byte-identical;
  * an old entry AND an old record, both without the field -> exactly today.

Every test here drives the real ``RunSupervisor.resume`` with the process spawn
stubbed (``tests/test_resume.py``'s idiom) and inspects the owner record the
supervisor returns: ``owner["command"]`` is the worker argv; ``owner["role_configs"]``
and ``owner["mcp_profile"]`` are the reservation.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from lh_harness.supervisor.service import RunSupervisor
from lh_harness.types import ManagedRound

# The supervisor tests below stub Popen with FakeProcess; keep the worker
# memory-isolation choice off the host (see tests/conftest.py).
pytestmark = pytest.mark.usefixtures("host_independent_worker_isolation")

_ROLES = ("manager", "executor", "auditor")


class FakeProcess:
    pid = 4242
    returncode = None

    def poll(self):
        return self.returncode


def _round(index: int) -> dict[str, Any]:
    record = ManagedRound(
        round_index=index,
        next_step="cli",
        plan_text=f"plan {index}",
        executor_output=f"output {index}",
        auditor_report=f"report {index}",
        harness_feedback="",
        task_state=f"state {index}",
        task_contract=f"contract {index}",
        related_report_refs=[],
        manager_status={"ok": True},
        executor_status={},
        auditor_status={},
    )
    return asdict(record)


def _write_ledger(role_dir: Path, records: list[dict[str, Any]]) -> None:
    role_dir.mkdir(parents=True, exist_ok=True)
    with (role_dir / "rounds.jsonl").open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


# --- fixtures -----------------------------------------------------------------


@pytest.fixture()
def supervisor(monkeypatch, tmp_path: Path) -> RunSupervisor:
    monkeypatch.setattr(
        "lh_harness.supervisor.service.subprocess.Popen",
        lambda *args, **kwargs: FakeProcess(),
    )
    monkeypatch.setattr("lh_harness.supervisor.service.os.killpg", lambda *args, **kwargs: None)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return RunSupervisor(tmp_path / "runs", workspace_root=workspace)


def _terminal_pre_pr_run(supervisor: RunSupervisor, run_id: str, **owner_extra: Any) -> Path:
    """A terminal run whose owner.json is PRE-PR: no ``mcp_profile`` key anywhere.

    The run was launched from the ``kimi`` trio when that trio pinned ``none``,
    but the record predates the field -- exactly the review's g2 record.
    ``owner_extra`` overrides keys (to shape a record that DOES carry a profile).
    """
    run_dir = supervisor.runs_root / run_id
    role = run_dir / "lh_harness" / "role_orchestration"
    (run_dir / "control").mkdir(parents=True, exist_ok=True)
    (run_dir / "tmp").mkdir(parents=True, exist_ok=True)
    _write_ledger(role, [_round(1), _round(2)])
    owner = {
        "run_id": run_id,
        "state": "cancelled",
        "task": "keep going",
        "agent": "claude_code",
        "model": "kimi-k3",
        "max_rounds": 5,
        "prompt_language": "en",
        "workspace": str(supervisor.workspace_root),
        "pid": 999_999,
        "pgid": 999_999,
        "exit_code": 143,
        "requested_action": "stop",
        "command": ["stale"],
        "command_display": "stale",
        "role_configs": {r: {"agent": "claude_code", "model": "kimi-k3"} for r in _ROLES},
        "queue_id": "q-g2",
        "trio": "kimi",
    }
    owner.update(owner_extra)
    (run_dir / "control" / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
    (run_dir / "control" / "status.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "status": "cancelled",
                "alive": False,
                "finished_at": time.time(),
                "requested_action": "stop",
            }
        ),
        encoding="utf-8",
    )
    return run_dir


def _pins(profile: Any = None, *, auditor: Any = None, roles: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """What the resolver returns for a queue entry: per-role RAW profile pins.

    Mirrors the launcher's per-role precedence (manager/executor take the trio
    ``mcp_profile``; the auditor takes ``auditor_mcp_profile`` or it) with the
    entry's own ``roles`` pins on top.  ``None`` = the entry names no profile.
    """
    if profile is None and auditor is None and not roles:
        return None
    out: dict[str, Any] = {}
    for role in _ROLES:
        value = auditor if (role == "auditor" and auditor is not None) else profile
        pin = (roles or {}).get(role)
        if isinstance(pin, dict) and pin.get("mcp_profile") is not None:
            value = pin["mcp_profile"]
        if value is not None:
            out[role] = {"mcp_profile": value}
    return out or None


def _with_resolver(supervisor: RunSupervisor, pins: dict[str, Any] | None, calls: list[dict[str, Any]] | None = None) -> RunSupervisor:
    def _resolve(owner: dict[str, Any]) -> dict[str, Any] | None:
        if calls is not None:
            calls.append(dict(owner))
        return pins

    supervisor._queue_profile_resolver = _resolve
    return supervisor


def _argv_profile_flags(owner: dict[str, Any]) -> list[str]:
    return sorted(t for t in (owner.get("command") or []) if t.startswith("--") and "-mcp-profile=" in t)


def _reserved_role_profiles(owner: dict[str, Any]) -> dict[str, Any]:
    return {r: (owner.get("role_configs") or {}).get(r, {}).get("mcp_profile") for r in _ROLES}


# --- T1 (guard): entry names none + record without key -> retry: today's default path ----
# "null" and "absent" are the two ways an entry's trio names none; both reach the
# resolver as "no pins", and both must produce today's bytes.


@pytest.mark.parametrize("entry_names_none_by", ["null", "absent"])
def test_t1_retry_without_any_profile_keeps_the_default_path(supervisor: RunSupervisor, entry_names_none_by: str) -> None:
    run_id = "20990101T000000Z_t1_retry"
    _terminal_pre_pr_run(supervisor, run_id)
    _with_resolver(supervisor, None)

    result = supervisor.resume(run_id, mode="retry")

    owner = result["owner"]
    assert result["id"] != run_id
    assert owner["resume_kind"] == "retry"
    # Today's default: no profile flag on any role, run-level null, no run-level flag.
    assert _argv_profile_flags(owner) == []
    assert _reserved_role_profiles(owner) == {"manager": None, "executor": None, "auditor": None}
    assert owner["mcp_profile"] is None
    assert "--mcp-profile" not in " ".join(owner["command"])


@pytest.mark.parametrize("entry_names_none_by", ["null", "absent"])
def test_t1_continue_without_any_profile_keeps_the_default_path(supervisor: RunSupervisor, entry_names_none_by: str) -> None:
    run_id = "20990101T000000Z_t1_cont"
    _terminal_pre_pr_run(supervisor, run_id)
    _with_resolver(supervisor, None)

    result = supervisor.resume(run_id, mode="continue")

    owner = result["owner"]
    assert result["id"] == run_id
    assert owner["resume_kind"] == "continue"
    assert _argv_profile_flags(owner) == []
    assert _reserved_role_profiles(owner) == {"manager": None, "executor": None, "auditor": None}
    assert "mcp_profile" not in owner  # the continue reservation adds no run-level key
    assert "--mcp-profile" not in " ".join(owner["command"])


# --- T2 (red): entry names a known profile + record without key -> retry uses it for BOTH ----


@pytest.mark.parametrize("profile", ["none", "audit"])
def test_t2_retry_uses_the_entry_profile_for_reservation_and_argv(supervisor: RunSupervisor, profile: str) -> None:
    run_id = "20990101T000000Z_t2_retry"
    _terminal_pre_pr_run(supervisor, run_id)
    _with_resolver(supervisor, _pins(profile))

    result = supervisor.resume(run_id, mode="retry")

    owner = result["owner"]
    # The worker argv carries the entry's profile per role -- not the default.
    assert _argv_profile_flags(owner) == sorted(f"--{r}-mcp-profile={profile}" for r in _ROLES)
    # AND the reservation carries it per role.
    assert _reserved_role_profiles(owner) == {"manager": profile, "executor": profile, "auditor": profile}
    assert owner["mcp_profile"] is None  # run level stays unset, like a queue launch
    assert owner["queue_id"] == "q-g2" and owner["trio"] == "kimi"
    # Nothing else about the retry changed.
    assert owner["resume_kind"] == "retry" and owner["resumed_from"] == run_id
    assert "--resume" not in owner["command"]


# --- T3 (red): same on the continue path ----


@pytest.mark.parametrize("profile", ["none", "audit"])
def test_t3_continue_uses_the_entry_profile_for_reservation_and_argv(supervisor: RunSupervisor, profile: str) -> None:
    run_id = "20990101T000000Z_t3_cont"
    _terminal_pre_pr_run(supervisor, run_id)
    _with_resolver(supervisor, _pins(profile))

    result = supervisor.resume(run_id, mode="continue")

    owner = result["owner"]
    assert result["id"] == run_id
    assert owner["resume_kind"] == "continue"
    assert _argv_profile_flags(owner) == sorted(f"--{r}-mcp-profile={profile}" for r in _ROLES)
    assert _reserved_role_profiles(owner) == {"manager": profile, "executor": profile, "auditor": profile}
    assert "--resume" in owner["command"]


# --- T4 (guard): old entry (field absent) + old record (field absent), both paths: exactly today ----


@pytest.mark.parametrize("mode", ["retry", "continue"])
def test_t4_old_entry_and_old_record_behave_exactly_as_today(supervisor: RunSupervisor, mode: str) -> None:
    run_id = f"20990101T000000Z_t4_{mode}"
    _terminal_pre_pr_run(supervisor, run_id)
    # An old entry: its trio carries no mcp_profile key at all -> no pins.
    _with_resolver(supervisor, None)

    result = supervisor.resume(run_id, mode=mode)

    owner = result["owner"]
    assert _argv_profile_flags(owner) == []
    assert _reserved_role_profiles(owner) == {"manager": None, "executor": None, "auditor": None}
    if mode == "retry":
        assert owner["mcp_profile"] is None
    else:
        assert "mcp_profile" not in owner


# --- T5 (red): entry names a NONEXISTENT profile + record without key -> refused, never the default ----


@pytest.mark.parametrize("mode", ["retry", "continue"])
@pytest.mark.parametrize("bad", ["nnoe", " none", "None"], ids=["typo", "padded", "wrong-case"])
def test_t5_entry_naming_a_nonexistent_profile_is_refused(supervisor: RunSupervisor, mode: str, bad: str) -> None:
    run_id = "20990101T000000Z_t5"
    run_dir = _terminal_pre_pr_run(supervisor, run_id)
    _with_resolver(supervisor, _pins(bad))

    with pytest.raises(ValueError, match="mcp_profile") as excinfo:
        supervisor.resume(run_id, mode=mode)

    reason = str(excinfo.value)
    # The refusal names the bad value and the entry, and says there is no fallback.
    assert repr(bad) in reason
    assert "q-g2" in reason
    assert "no fallback" in reason
    # Refused BEFORE anything was reserved: the original record is untouched and no
    # successor run directory exists (retry would have created <run_id>-resume-*).
    assert "resume_kind" not in (run_dir / "control" / "owner.json").read_text(encoding="utf-8")
    assert not any(p.name.startswith(f"{run_id}-resume-") for p in supervisor.runs_root.iterdir())


# --- T6 (guard): record carries a key -> unchanged on both paths; the entry is never consulted ----


@pytest.mark.parametrize("mode", ["retry", "continue"])
@pytest.mark.parametrize("record_profile", ["none", "audit"])
def test_t6_record_with_a_per_role_profile_is_unchanged_and_the_entry_is_not_consulted(
    supervisor: RunSupervisor, mode: str, record_profile: str
) -> None:
    run_id = "20990101T000000Z_t6"
    roles = {r: {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": record_profile} for r in _ROLES}
    _terminal_pre_pr_run(supervisor, run_id, role_configs=roles)
    calls: list[dict[str, Any]] = []
    # The entry would name a DIFFERENT profile; the record must win untouched.
    _with_resolver(supervisor, _pins("ops" if record_profile == "none" else "none"), calls)

    result = supervisor.resume(run_id, mode=mode)

    owner = result["owner"]
    assert _reserved_role_profiles(owner) == {"manager": record_profile, "executor": record_profile, "auditor": record_profile}
    assert _argv_profile_flags(owner) == sorted(f"--{r}-mcp-profile={record_profile}" for r in _ROLES)
    assert calls == []  # the record carried a profile -> the entry was never consulted


@pytest.mark.parametrize("mode", ["retry", "continue"])
def test_t6_record_with_a_run_level_key_is_unchanged(supervisor: RunSupervisor, mode: str) -> None:
    run_id = "20990101T000000Z_t6_run"
    # Run-level key only (no per-role): _normalise_role_configs applies it per role as today.
    _terminal_pre_pr_run(supervisor, run_id, mcp_profile="none")
    calls: list[dict[str, Any]] = []
    _with_resolver(supervisor, _pins("ops"), calls)

    result = supervisor.resume(run_id, mode=mode)

    owner = result["owner"]
    assert _reserved_role_profiles(owner) == {"manager": "none", "executor": "none", "auditor": "none"}
    assert calls == []


# --- T7 (red): the entry's per-role PRECEDENCE is honoured like a launch ----
# A launch of an entry reads the trio's profile per role: manager/executor take
# ``mcp_profile``, the auditor takes ``auditor_mcp_profile`` when set, else it
# (launcher ``_role_configs``).  The resolver reports exactly those pins, and
# the resume applies them per role -- a mixed profile, not the default.


def test_t7_retry_honours_the_entry_per_role_precedence(supervisor: RunSupervisor) -> None:
    run_id = "20990101T000000Z_t7"
    _terminal_pre_pr_run(supervisor, run_id)
    # The entry's trio: none for manager/executor, audit for the auditor.
    _with_resolver(supervisor, _pins("none", auditor="audit"))

    result = supervisor.resume(run_id, mode="retry")

    owner = result["owner"]
    assert _reserved_role_profiles(owner) == {"manager": "none", "executor": "none", "auditor": "audit"}
    assert _argv_profile_flags(owner) == ["--auditor-mcp-profile=audit", "--executor-mcp-profile=none", "--manager-mcp-profile=none"]


# --- T8 (guard): a supervisor WITHOUT a resolver (standalone / CLI) is byte-for-byte today ----


@pytest.mark.parametrize("mode", ["retry", "continue"])
def test_t8_no_resolver_is_today(supervisor: RunSupervisor, mode: str) -> None:
    run_id = f"20990101T000000Z_t8_{mode}"
    _terminal_pre_pr_run(supervisor, run_id)

    result = supervisor.resume(run_id, mode=mode)

    owner = result["owner"]
    assert _argv_profile_flags(owner) == []
    assert _reserved_role_profiles(owner) == {"manager": None, "executor": None, "auditor": None}


# --- the resolver contract: consulted ONLY when the record carries no profile anywhere ----


def test_the_resolver_is_called_with_the_owner_record_when_it_carries_no_profile(supervisor: RunSupervisor) -> None:
    run_id = "20990101T000000Z_call"
    _terminal_pre_pr_run(supervisor, run_id)
    calls: list[dict[str, Any]] = []
    _with_resolver(supervisor, None, calls)

    supervisor.resume(run_id, mode="retry")

    assert len(calls) == 1
    assert calls[0]["queue_id"] == "q-g2" and calls[0]["trio"] == "kimi"
    assert "mcp_profile" not in calls[0]


# --- the real wiring: web API resolver + launcher precedence + a real QueueStore entry ----
# End to end: a pre-PR record (queue_id "q-g2", trio "kimi"), a real queue entry q-g2 on a
# trio that NOW pins ``none`` (the review's g2: a NEW none entry), and the resolver the web
# API installs.  Nothing is hand-fed: the pins come from the store entry and the launcher's
# merged trios exactly as a launch of that entry would read them.


def _wired_supervisor(monkeypatch, tmp_path: Path, trios: dict[str, Any]) -> tuple[RunSupervisor, Any]:
    from lh_harness.launcher import Launcher
    from lh_harness.queue import QueueStore

    # On a tree without the B-2 wiring there is no resolver to install: the
    # guard tests below then exercise today's path through the same fixture,
    # which is exactly what they assert (so they stay green on both sides).
    try:
        from lh_harness.webapi.server import _queue_entry_profile_resolver
    except ImportError:
        _queue_entry_profile_resolver = None

    monkeypatch.setattr(
        "lh_harness.supervisor.service.subprocess.Popen",
        lambda *args, **kwargs: FakeProcess(),
    )
    monkeypatch.setattr("lh_harness.supervisor.service.os.killpg", lambda *args, **kwargs: None)
    store_root = tmp_path / "queue-root"
    store_root.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    store = QueueStore(store_root)
    store.create({"name": "g2", "task": "t", "workspace": str(workspace), "trio": "kimi", "priority": 0, "requested_by": "ci"})
    entry = next(e for e in store.list() if e.trio == "kimi")
    launcher = Launcher(None, store, queue_config={"trios": trios}, probe_open_pr=lambda *a, **k: None)
    resolver = _queue_entry_profile_resolver(store, launcher) if _queue_entry_profile_resolver else None
    if resolver is None:
        sup = RunSupervisor(tmp_path / "harness-runs", workspace_root=workspace)
    else:
        sup = RunSupervisor(tmp_path / "harness-runs", workspace_root=workspace, queue_profile_resolver=resolver)
    return sup, entry


def test_wired_g2_retry_from_a_none_entry_keeps_none(supervisor: RunSupervisor, monkeypatch, tmp_path: Path) -> None:
    none_trio = {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none"}
    sup, entry = _wired_supervisor(monkeypatch, tmp_path, {"kimi": none_trio})
    run_id = "20990101T000000Z_wired"
    # The owner record links to the real entry's queue_id.
    _terminal_pre_pr_run(sup, run_id, queue_id=entry.queue_id)

    result = sup.resume(run_id, mode="retry")

    owner = result["owner"]
    assert _argv_profile_flags(owner) == ["--auditor-mcp-profile=none", "--executor-mcp-profile=none", "--manager-mcp-profile=none"]
    assert _reserved_role_profiles(owner) == {"manager": "none", "executor": "none", "auditor": "none"}
    assert owner["mcp_profile"] is None


def test_wired_g2_continue_from_a_none_entry_keeps_none(supervisor: RunSupervisor, monkeypatch, tmp_path: Path) -> None:
    none_trio = {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none"}
    sup, entry = _wired_supervisor(monkeypatch, tmp_path, {"kimi": none_trio})
    run_id = "20990101T000000Z_wiredc"
    _terminal_pre_pr_run(sup, run_id, queue_id=entry.queue_id)

    result = sup.resume(run_id, mode="continue")

    owner = result["owner"]
    assert _argv_profile_flags(owner) == ["--auditor-mcp-profile=none", "--executor-mcp-profile=none", "--manager-mcp-profile=none"]
    assert _reserved_role_profiles(owner) == {"manager": "none", "executor": "none", "auditor": "none"}


def test_wired_old_entry_with_a_default_trio_is_today(monkeypatch, tmp_path: Path) -> None:
    # The trio names the built-in default (and, in the second case, nothing at all):
    # the entry names none -> today's default path, byte for byte.
    for trios in ({"kimi": {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": None}}, {"kimi": {"agent": "claude_code", "model": "kimi-k3"}}):
        sup, entry = _wired_supervisor(monkeypatch, tmp_path / ("a" if "mcp_profile" in trios["kimi"] else "b"), trios)
        run_id = "20990101T000000Z_wiredold"
        _terminal_pre_pr_run(sup, run_id, queue_id=entry.queue_id)

        owner = sup.resume(run_id, mode="retry")["owner"]

        assert _argv_profile_flags(owner) == []
        assert _reserved_role_profiles(owner) == {"manager": None, "executor": None, "auditor": None}


def test_wired_entry_with_a_typo_trio_is_refused_never_the_default(monkeypatch, tmp_path: Path) -> None:
    sup, entry = _wired_supervisor(monkeypatch, tmp_path, {"kimi": {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "nnoe"}})
    run_id = "20990101T000000Z_wiredtypo"
    _terminal_pre_pr_run(sup, run_id, queue_id=entry.queue_id)

    with pytest.raises(ValueError, match="nnoe") as excinfo:
        sup.resume(run_id, mode="retry")

    assert entry.queue_id in str(excinfo.value)
    assert "no fallback" in str(excinfo.value)


def test_wired_record_without_a_queue_link_is_today(monkeypatch, tmp_path: Path) -> None:
    none_trio = {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none"}
    sup, _entry = _wired_supervisor(monkeypatch, tmp_path, {"kimi": none_trio})
    run_id = "20990101T000000Z_wirednolink"
    # No queue_id on the record (a direct launch): the entry cannot be found -> today.
    _terminal_pre_pr_run(sup, run_id, queue_id=None)

    owner = sup.resume(run_id, mode="retry")["owner"]

    assert _argv_profile_flags(owner) == []
    assert _reserved_role_profiles(owner) == {"manager": None, "executor": None, "auditor": None}


# --- G1 (round 4): the maintenance-resume path gets the same B-2 protection --------------
# SEARCH round 3, gap G1: ``_resume_manifest_records`` (webapi/server.py, the shared body of
# POST /api/maintenance/resume and the failed-suspend cleanup) calls ``supervisor.resume(...,
# mode="continue")`` WITHOUT installing the queue-entry resolver.  On a process where no
# POST /api/runs/{id}/resume request has run yet, the g2 record parked by a suspend is
# re-launched on the DEFAULT with tools through this route.  The fix installs the resolver
# once at app construction (create_app), so every resume path has it.

_MAINTENANCE_AUTH = {"Authorization": "Bearer secret"}


def _maintenance_app(monkeypatch, tmp_path: Path, trios: dict[str, Any]) -> tuple[Any, Any, RunSupervisor, Any, Path]:
    """A real create_app over a REAL RunSupervisor (spawn stubbed) and a real QueueStore
    entry on ``trios["kimi"]`` -- the review's g2 setup reached through the maintenance
    resume route.  The trios reach the app's launcher the way they do in production:
    a ``config.toml`` next to the runs root (``create_app`` reads
    ``runs_root/.lh-harness/config.toml``), never a hand-fed launcher.
    Returns (TestClient, app, supervisor, entry, runs_root)."""
    from fastapi.testclient import TestClient

    from lh_harness.queue import QueueStore
    from lh_harness.webapi.server import create_app

    monkeypatch.setattr(
        "lh_harness.supervisor.service.subprocess.Popen",
        lambda *args, **kwargs: FakeProcess(),
    )
    monkeypatch.setattr("lh_harness.supervisor.service.os.killpg", lambda *args, **kwargs: None)
    root = tmp_path / "runs"
    root.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # The required trios are kimi and qwen; the test's trios override kimi's profile.
    qwen = trios.get("qwen") or {"agent": "claude_code", "model": "qwen-max"}
    kimi = dict(trios["kimi"])
    kimi.setdefault("agent", "claude_code")
    lines = ["[queue.trios.kimi]", f"agent = {json.dumps(kimi['agent'])}"]
    if kimi.get("model"):
        lines.append(f"model = {json.dumps(kimi['model'])}")
    if "mcp_profile" in kimi:
        lines.append(f"mcp_profile = {json.dumps(kimi['mcp_profile'])}")
    lines += ["", "[queue.trios.qwen]", f"agent = {json.dumps(qwen['agent'])}"]
    if qwen.get("model"):
        lines.append(f"model = {json.dumps(qwen['model'])}")
    (root / ".lh-harness").mkdir()
    (root / ".lh-harness" / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    store = QueueStore(root)
    store.create({"name": "g1", "task": "t", "workspace": str(workspace), "trio": "kimi", "priority": 0, "requested_by": "ci"})
    entry = next(e for e in store.list() if e.trio == "kimi")
    sup = RunSupervisor(root, workspace_root=workspace)
    app = create_app(runs_root=root, supervisor=sup, auth_token="secret", bind_host="testserver", probe_open_pr=None)
    # Plain TestClient: the lifespan never starts the launcher loop, so no tick races.
    return TestClient(app), app, sup, entry, root


# --- B-2 final blocker: an absent / unreadable linked entry is not "no profile" ---
# Persist a real entry before removing or making it unreadable.  The HTTP boundary
# must refuse without entering the worker-spawn boundary; the queue store itself
# currently turns a read error into None, below the web resolver's try/except.


@pytest.mark.parametrize("problem", ["missing", "unreadable"])
@pytest.mark.parametrize("mode", ["retry", "continue"])
def test_b2_missing_or_unreadable_linked_entry_refuses_without_starting_a_worker(
    monkeypatch, tmp_path: Path, problem: str, mode: str
) -> None:
    client, _app, sup, entry, _root = _maintenance_app(
        monkeypatch, tmp_path, {"kimi": {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none"}}
    )
    spawns: list[tuple[Any, ...]] = []

    def _no_worker(self: RunSupervisor, **kwargs: Any) -> dict[str, Any]:
        spawns.append((kwargs["run_id"], kwargs["command"]))
        raise AssertionError("a refused resume reached the worker-launch boundary")

    monkeypatch.setattr(RunSupervisor, "_launch_worker", _no_worker)
    run_id = f"20990101T000000Z_b2_{problem}_{mode}"
    _terminal_pre_pr_run(sup, run_id, queue_id=entry.queue_id)
    before = (sup._run_dir(run_id) / "control" / "owner.json").read_bytes()
    entry_path = sup.runs_root / "queue" / f"{entry.queue_id}.json"
    assert entry_path.is_file()  # a real persisted entry, not a synthetic store response
    if problem == "missing":
        entry_path.unlink()
    else:
        entry_path.chmod(0)
        if os.geteuid() == 0:
            pytest.skip("mode-0 permission refusal requires a non-root user")

    try:
        response = client.post(
            f"/api/runs/{run_id}/resume",
            json={"mode": mode, "cancelReasonAck": "reviewed cancellation"},
            headers=_MAINTENANCE_AUTH,
        )

        assert response.status_code == 409, response.text
        reason = response.json()["detail"]
        assert entry.queue_id in reason
        assert problem in reason
        assert "no mcp_profile" in reason
        assert "never the default" in reason
        assert spawns == []
        assert (sup._run_dir(run_id) / "control" / "owner.json").read_bytes() == before
        assert not any(p.name.startswith(f"{run_id}-resume-") for p in sup.runs_root.iterdir())
    finally:
        if problem == "unreadable":
            entry_path.chmod(0o600)


def test_b2_unreadable_linked_entry_is_distinct_from_a_missing_one(tmp_path: Path) -> None:
    """Exercise the file-store error-to-None caller independently of the HTTP tests."""
    from lh_harness.queue import QueueStore

    store = QueueStore(tmp_path)
    entry = store.create({"name": "unreadable", "task": "t", "workspace": str(tmp_path), "trio": "kimi", "requested_by": "ci"})
    path = tmp_path / "queue" / f"{entry.queue_id}.json"
    path.chmod(0)
    if os.geteuid() == 0:
        pytest.skip("mode-0 permission refusal requires a non-root user")
    try:
        assert path.exists()
        with pytest.raises(OSError, match="unreadable queue entry") as excinfo:
            store.get_for_resume(entry.queue_id)
        assert entry.queue_id in str(excinfo.value)
    finally:
        path.chmod(0o600)


@pytest.mark.parametrize(
    "raw",
    ["", "{not json", "[]", '{"queue_id": "only-this"}'],
    ids=["empty", "broken-json", "not-an-object", "required-field-absent"],
)
def test_b2_undecodable_entry_is_unreadable_not_missing(tmp_path: Path, raw: str) -> None:
    """A file that is there but cannot be decoded must never read as missing."""
    from lh_harness.queue import QueueStore

    store = QueueStore(tmp_path)
    entry = store.create({"name": "undecodable", "task": "t", "workspace": str(tmp_path), "trio": "kimi", "requested_by": "ci"})
    path = tmp_path / "queue" / f"{entry.queue_id}.json"
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match="unreadable queue entry") as excinfo:
        store.get_for_resume(entry.queue_id)
    assert entry.queue_id in str(excinfo.value)
    assert store.get_for_resume("q-0000000000000000") is None


@pytest.mark.parametrize("mode", ["retry", "continue"])
def test_b2_entry_belonging_to_another_run_keeps_its_none_pin(monkeypatch, tmp_path: Path, mode: str) -> None:
    client, _app, sup, entry, _root = _maintenance_app(
        monkeypatch, tmp_path, {"kimi": {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none"}}
    )
    from lh_harness.queue import QueueStore

    store = QueueStore(sup.runs_root)
    store.mark_launched(entry.queue_id, "20990101T000000Z_another_run")
    run_id = f"20990101T000000Z_b2_other_run_{mode}"
    _terminal_pre_pr_run(sup, run_id, queue_id=entry.queue_id)

    response = client.post(
        f"/api/runs/{run_id}/resume",
        json={"mode": mode, "cancelReasonAck": "reviewed cancellation"},
        headers=_MAINTENANCE_AUTH,
    )

    assert response.status_code == 200, response.text
    owner = sup.owner(response.json()["run"]["id"])
    assert _argv_profile_flags(owner) == ["--auditor-mcp-profile=none", "--executor-mcp-profile=none", "--manager-mcp-profile=none"]
    assert _reserved_role_profiles(owner) == {"manager": "none", "executor": "none", "auditor": "none"}


def _park_in_manifest(root: Path, suspend_id: str, run_id: str, queue_id: str | None) -> None:
    """Seed the per-suspend manifest exactly as the suspend job writes it."""
    from lh_harness.launcher import maintenance_manifest_path

    path = maintenance_manifest_path(root, suspend_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "suspend_id": suspend_id,
                "reason": "deploy",
                "created_at": "2099-01-01T00:00:00Z",
                "runs": [{"run_id": run_id, "queue_id": queue_id}],
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
        encoding="utf-8",
    )


def test_g1_maintenance_resume_uses_the_entry_profile_for_reservation_and_argv(monkeypatch, tmp_path: Path) -> None:
    """G1: a pre-PR record (no mcp_profile key) parked by a suspend, whose queue entry's trio
    NOW pins ``none``, resumed through POST /api/maintenance/resume on a FRESH process (no
    /api/runs resume has run) carries ``none`` on BOTH the worker argv and the reservation --
    never the default with tools."""
    none_trio = {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none"}
    client, _app, sup, entry, root = _maintenance_app(monkeypatch, tmp_path, {"kimi": none_trio})
    run_id = "20990101T000000Z_g1"
    _terminal_pre_pr_run(sup, run_id, queue_id=entry.queue_id)
    _park_in_manifest(root, "g1-window", run_id, entry.queue_id)
    # Fresh process: no /api/runs resume request has run in this app.  On a
    # fixed tree the hook is already in place from create_app; on an unfixed
    # one it is the constructor default (or absent before B-2) and the
    # maintenance resume below re-launches on the default.

    response = client.post("/api/maintenance/resume", json={"suspend_id": "g1-window"}, headers=_MAINTENANCE_AUTH)

    assert response.status_code == 200, response.text
    [item] = response.json()["runs"]
    assert item["run_id"] == run_id and item["ok"] is True, item
    owner = sup.owner(run_id)
    assert _argv_profile_flags(owner) == ["--auditor-mcp-profile=none", "--executor-mcp-profile=none", "--manager-mcp-profile=none"]
    assert _reserved_role_profiles(owner) == {"manager": "none", "executor": "none", "auditor": "none"}
    # A continue carries the profile per role; the run-level key of a pre-PR
    # record stays absent (continue preserves the record's own keys), never a
    # tools-bearing name.
    assert owner.get("mcp_profile") is None


def test_g1_maintenance_resume_of_a_nonexistent_entry_profile_is_refused_never_the_default(monkeypatch, tmp_path: Path) -> None:
    """G1: through the maintenance route too, an entry whose trio NOW names a profile the
    parser refuses (the review's (f): the profile was usable at launch and is not any more --
    a settings-DB row or a renamed profile) makes the resume FAIL with the reason -- the run
    stays parked in the manifest for a retry -- instead of re-launching on the default.
    The unusable value is placed on the launcher's live merged trios, the state the
    resolver reads; a typo in config.toml itself is refused earlier, at create_app."""
    none_trio = {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none"}
    client, app, sup, entry, root = _maintenance_app(monkeypatch, tmp_path, {"kimi": none_trio})
    run_id = "20990101T000000Z_g1typo"
    _terminal_pre_pr_run(sup, run_id, queue_id=entry.queue_id)
    _park_in_manifest(root, "g1-window", run_id, entry.queue_id)
    app.state.launcher._config["trios"]["kimi"]["mcp_profile"] = "nnoe"

    response = client.post("/api/maintenance/resume", json={"suspend_id": "g1-window"}, headers=_MAINTENANCE_AUTH)

    assert response.status_code == 200, response.text
    body = response.json()
    [item] = body["runs"]
    assert item["ok"] is False, item
    assert "nnoe" in (item["error"] or "") and entry.queue_id in (item["error"] or ""), item
    # Refused: nothing was reserved (no new owner with a live command) and the manifest keeps it.
    from lh_harness.launcher import maintenance_manifest_path

    assert maintenance_manifest_path(root, "g1-window").exists()
    owner = sup.owner(run_id)
    assert owner.get("command") == ["stale"] and owner.get("pid") == 999_999, owner


def test_g1_maintenance_resume_of_an_old_entry_and_old_record_is_today(monkeypatch, tmp_path: Path) -> None:
    """Guard (green on both sides): old entry (trio names no profile) AND old record -> the
    maintenance resume is exactly today's default path: no profile flag, no reservation pin."""
    client, _app, sup, entry, root = _maintenance_app(monkeypatch, tmp_path, {"kimi": {"agent": "claude_code", "model": "kimi-k3"}})
    run_id = "20990101T000000Z_g1old"
    _terminal_pre_pr_run(sup, run_id, queue_id=entry.queue_id)
    _park_in_manifest(root, "g1-window", run_id, entry.queue_id)

    response = client.post("/api/maintenance/resume", json={"suspend_id": "g1-window"}, headers=_MAINTENANCE_AUTH)

    assert response.status_code == 200, response.text
    assert [item["ok"] for item in response.json()["runs"]] == [True], response.text
    owner = sup.owner(run_id)
    assert _argv_profile_flags(owner) == []
    assert _reserved_role_profiles(owner) == {"manager": None, "executor": None, "auditor": None}
