"""Workspace removal at run close-out (easybutt0n-17 PoC).

The seven contracted cases (a)-(g) for
:func:`lh_harness.disk_retention.closeout_workspace`, all exercised against
temporary trees only: every repository is a local one with a sibling *local
bare* origin (never a network URL), and every work root is a ``tmp_path``
directory.  Nothing here touches the real ``/home/harness/work``, a node, or
the network.

Cases:

(a) clean + pushed + terminal -> deleted in ``on``, listed-not-deleted in
    ``dry-run``, untouched in ``off``;
(b) dirty tree -> kept, reason ``dirty``;
(c) unpushed commit -> kept, reason ``unpushed``, still present after the
    retention window (never auto-removed);
(d) failed run -> kept (reason ``failed-run``), removed only after retention;
(e) path escapes: a symlinked workspace, the work root itself, and a path
    outside the root are never deleted;
(f) a workspace named by another pending/launched queue entry -> kept,
    reason ``shared``;
(g) an internal raise inside ``closeout_workspace`` does not change the
    run's terminal status.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from lh_harness.disk_retention import closeout as closeout_mod
from lh_harness.disk_retention.closeout import (
    CLOSEOUT_MARKER,
    CloseoutConfig,
    closeout_workspace,
)

# Mirror of tests/test_workspace_retention.py's fixture kit: the bare
# "origin" is a local sibling directory, so pushing to it stays off-network.
_GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]


def _git(cwd: Path, *args: str) -> str:
    """Run git in ``cwd`` (a tmp_path fixture tree) and return stdout; fail loudly."""

    proc = subprocess.run(["git", *_GIT_ID, "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return proc.stdout


def _make_clone(root: Path, name: str, files: dict[str, bytes] | None = None, *, pushed: bool = True) -> Path:
    """A clean git workspace at ``root/name`` with its own local bare origin.

    ``pushed=True`` leaves HEAD on a pushed branch with an upstream — the one
    shape the guard lets through.  The bare origin lives OUTSIDE the work
    root (``<root>/../origins/``) so the retention sweep's per-child listing
    of the root never sees it.
    """

    ws = root / name
    origins = root.parent / "origins"
    origins.mkdir(parents=True, exist_ok=True)
    origin = origins / f"{name}.origin"
    ws.mkdir(parents=True)
    _git(root, "init", "-q", "--bare", str(origin))
    _git(ws, "init", "-q", "-b", "main")
    for rel, data in (files or {"src/main.py": b"print('hi')\n"}).items():
        leaf = ws / rel
        leaf.parent.mkdir(parents=True, exist_ok=True)
        leaf.write_bytes(data)
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "init")
    _git(ws, "remote", "add", "origin", str(origin))
    if pushed:
        _git(ws, "push", "-q", "-u", "origin", "main")
    return ws


def _commit(ws: Path, msg: str = "local") -> None:
    """One more unpushed empty commit on the fixture workspace's branch."""

    _git(ws, "commit", "-q", "--allow-empty", "-m", msg)


def _marker_age_days(ws: Path, days: float, *, reason: str = "failed-run") -> None:
    """Backdate the close-out marker inside ``ws`` to ``days`` in the past."""

    marker = ws / CLOSEOUT_MARKER
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["closed_at"] = payload.get("closed_at", 0.0) - days * 86400.0
    marker.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")


@pytest.fixture()
def work_root(tmp_path: Path) -> Path:
    root = tmp_path / "work"
    root.mkdir()
    return root


_ON = CloseoutConfig(mode="on")
_DRY = CloseoutConfig(mode="dry-run")
_OFF = CloseoutConfig(mode="off")
_COMPLETED = {"status": "completed"}
_FAILED = {"status": "failed"}


# ------------------------------------------------------------------ (a)
class TestCleanPushedTerminal:
    """(a) clean + pushed + terminal: the only delete path, per mode."""

    def test_on_deletes(self, work_root: Path) -> None:
        ws = _make_clone(work_root, "ws-a-on")
        result = closeout_workspace("run-a", ws, run_status=_COMPLETED, work_root=work_root, config=_ON)
        assert result.action == "deleted", result
        assert not ws.exists()

    def test_dry_run_lists_not_deletes(self, work_root: Path) -> None:
        ws = _make_clone(work_root, "ws-a-dry")
        result = closeout_workspace("run-a", ws, run_status=_COMPLETED, work_root=work_root, config=_DRY)
        assert result.action == "would-delete", result
        assert ws.exists()

    def test_off_untouched(self, work_root: Path) -> None:
        ws = _make_clone(work_root, "ws-a-off")
        result = closeout_workspace("run-a", ws, run_status=_COMPLETED, work_root=work_root, config=_OFF)
        assert result.action == "disabled", result
        assert ws.exists()
        # off means off: no marker, no side effects.
        assert not (ws / CLOSEOUT_MARKER).exists()


# ------------------------------------------------------------------ (b)
def test_dirty_tree_kept(work_root: Path) -> None:
    """(b) an uncommitted change keeps the workspace, reason ``dirty``."""

    ws = _make_clone(work_root, "ws-b")
    (ws / "src" / "main.py").write_bytes(b"print('edited')\n")
    result = closeout_workspace("run-b", ws, run_status=_COMPLETED, work_root=work_root, config=_ON)
    assert result.action == "kept", result
    assert result.reason == "dirty", result
    assert ws.exists()


# ------------------------------------------------------------------ (c)
def test_unpushed_commit_kept_forever(work_root: Path) -> None:
    """(c) an unpushed commit keeps the workspace (reason ``unpushed``),
    and the retention sweep never auto-removes it, even past the window."""

    ws = _make_clone(work_root, "ws-c")
    _commit(ws, "unpushed work")
    result = closeout_workspace("run-c", ws, run_status=_COMPLETED, work_root=work_root, config=_ON)
    assert result.action == "kept", result
    assert result.reason == "unpushed", result
    assert ws.exists()

    # Past the retention window a second close-out on this node still must
    # NOT remove the unpushed-marked workspace — it is only listed.
    _marker_age_days(ws, 30)
    ws2 = _make_clone(work_root, "ws-c-second")
    second = closeout_workspace("run-c2", ws2, run_status=_COMPLETED, work_root=work_root, config=_ON)
    assert second.action == "deleted", second  # the second clean tree still goes
    assert second.retention_expire == 0, second
    assert ws.exists()
    assert not ws2.exists()


# ------------------------------------------------------------------ (d)
def test_failed_run_kept_then_expired(work_root: Path) -> None:
    """(d) a failed run's clean workspace is kept at close-out, and a later
    close-out on this node removes it only after the retention window."""

    ws = _make_clone(work_root, "ws-d")
    result = closeout_workspace("run-d", ws, run_status=_FAILED, work_root=work_root, config=_ON)
    assert result.action == "kept", result
    assert result.reason == "failed-run", result
    assert ws.exists()
    assert (ws / CLOSEOUT_MARKER).exists()

    # Within the window a second close-out leaves it alone.
    ws2 = _make_clone(work_root, "ws-d-second")
    closeout_workspace("run-d2", ws2, run_status=_COMPLETED, work_root=work_root, config=_ON)
    assert ws.exists()

    # Past the window the retention pass removes it despite the failed mark.
    _marker_age_days(ws, 30)
    ws3 = _make_clone(work_root, "ws-d-third")
    third = closeout_workspace("run-d3", ws3, run_status=_COMPLETED, work_root=work_root, config=_ON)
    assert third.retention_expire == 1, third
    assert not ws.exists()


# ------------------------------------------------------------------ (e)
class TestPathEscapesNeverDeleted:
    """(e) symlinked workspace, the work root itself, outside-root paths."""

    def test_symlinked_workspace(self, work_root: Path) -> None:
        # The real repo lives INSIDE the work root; a symlinked leaf beside
        # it resolves inside the root too, so the symlink guard — not the
        # outside-root guard — is the keep reason.
        real = _make_clone(work_root, "ws-e-real")
        link = work_root / "ws-e-link"
        os.symlink(real, link)
        result = closeout_workspace("run-e", link, run_status=_COMPLETED, work_root=work_root, config=_ON)
        assert result.action == "kept", result
        assert result.reason == "symlink", result
        assert real.exists()
        assert link.exists() or link.is_symlink()

    def test_work_root_itself(self, work_root: Path) -> None:
        result = closeout_workspace("run-e2", work_root, run_status=_COMPLETED, work_root=work_root, config=_ON)
        assert result.action == "kept", result
        assert result.reason == "self-root", result
        assert work_root.exists()

    def test_outside_root(self, work_root: Path, tmp_path: Path) -> None:
        ws = _make_clone(tmp_path, "ws-e-outside")
        assert work_root not in ws.parents
        result = closeout_workspace("run-e3", ws, run_status=_COMPLETED, work_root=work_root, config=_ON)
        assert result.action == "kept", result
        assert result.reason == "outside-root", result
        assert ws.exists()


# ------------------------------------------------------------------ (f)
def test_shared_workspace_kept(work_root: Path) -> None:
    """(f) another pending/launched queue entry naming the same workspace
    keeps it, reason ``shared``."""

    ws = _make_clone(work_root, "ws-f")
    entry = {"workspace": str(ws), "status": "launched"}
    result = closeout_workspace(
        "run-f", ws, run_status=_COMPLETED, work_root=work_root, queue_entries=[entry], config=_ON
    )
    assert result.action == "kept", result
    assert result.reason == "shared", result
    assert ws.exists()


# ------------------------------------------------------------------ (g)
def test_internal_raise_does_not_change_terminal_status(monkeypatch: pytest.MonkeyPatch, work_root: Path) -> None:
    """(g) an internal failure inside ``closeout_workspace`` (and at the
    service seam) must not change the run's already-terminal status."""

    status = dict(_COMPLETED)

    def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("synthetic closeout failure")

    # Module function is pure with respect to the status dict: even with the
    # decision core raising, the already-terminal status is never mutated.
    monkeypatch.setattr(closeout_mod, "_decide_and_maybe_delete", _boom)
    try:
        closeout_workspace("run-g", work_root / "ws-g", run_status=status, work_root=work_root, config=_ON)
    except RuntimeError:
        pass  # the service seam below is the never-raise boundary
    assert status["status"] == "completed"

    # Service seam: a raise inside closeout_workspace itself must be caught
    # by _closeout_terminal_workspace, never reaching the lifecycle.  The
    # seam imports both the function and the settings runtime lazily inside
    # the call, so patching at the source modules is what the seam sees.
    import lh_harness.supervisor.service as svc_mod

    supervisor = svc_mod.RunSupervisor.__new__(svc_mod.RunSupervisor)
    monkeypatch.setattr(svc_mod.RunSupervisor, "workspace_root", work_root, raising=False)

    def _raise(*args: object, **kwargs: object) -> None:
        raise RuntimeError("synthetic seam failure")

    monkeypatch.setattr("lh_harness.disk_retention.closeout_workspace", _raise)

    class _Store:
        def values(self) -> dict[str, str]:
            return {"LH_WORKSPACE_CLOSEOUT": "on"}

    runtime = type("_RT", (), {"store": _Store()})()
    monkeypatch.setattr("lh_harness.settings_store.active_runtime", lambda: runtime)

    class _Bus:
        def read_owner(self) -> dict[str, object]:
            return {"workspace": str(work_root / "ws-g")}

        def update_owner(self, fn: object) -> None:  # pragma: no cover - never reached; the raise fires first
            raise AssertionError("update_owner must not run after a closeout failure")

    supervisor._bus = lambda run_id: _Bus()  # type: ignore[attr-defined]

    supervisor._closeout_terminal_workspace("run-g", status)
    assert status["status"] == "completed"
