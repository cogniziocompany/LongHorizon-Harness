"""Run-scratch ``/tmp`` cleanup at a run's terminal state (easybutt0n-17, CT110 part B).

Pins the documented behaviour of ``lh_harness.disk_retention.scratch``:

* a run's scratch directory is the one the harness recorded for it at launch
  (``scratch_dir`` in the run's owner record) under the configured scratch
  root — never a glob or a scan of ``/tmp``;
* cleanup is behind ``LH_HARNESS_DISK_SCRATCH_CLEANUP_ENABLED``, which defaults
  OFF: with nothing configured nothing is ever removed, at any entry point;
* dry-run (``LH_HARNESS_DISK_SCRATCH_CLEANUP_DRY_RUN``, the default) computes
  the candidate set and logs one line per candidate naming its path, removing
  nothing;
* a live run's scratch is never removed — only a run whose durable lifecycle
  is TERMINAL, after the grace window;
* a symlink is never followed: a link inside the scratch tree leaves its
  target alone, and a scratch path that is itself a symlink is skipped;
* the real terminal-state transition (``RunSupervisor.status`` →
  ``_refresh`` → ``_maybe_park_terminal_workspace``) drives the cleanup.

Every filesystem test builds its tree under ``tmp_path``; the host's real
``/tmp`` is never a cleanup target.  Synchronous, pytest + stdlib only; no
network, no git subprocess.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import pytest

from lh_harness import disk_retention as dr
from lh_harness.disk_retention import (
    DEFAULT_CONFIG,
    DiskRetentionConfig,
    config_from_values,
)
from lh_harness.disk_retention import config as cfg_mod
from lh_harness.disk_retention.scratch import (
    DEFAULT_SCRATCH_GRACE_HOURS,
    DEFAULT_SCRATCH_CLEANUP_DRY_RUN,
    DEFAULT_SCRATCH_CLEANUP_ENABLED,
    STATE_DEFERRED_GRACE,
    STATE_KEPT_LIVE,
    STATE_OUTSIDE_ROOT,
    STATE_REMOVED,
    STATE_SKIPPED_SYMLINK,
    STATE_WOULD_REMOVE,
    ScratchCleanupReport,
    cleanup_run_scratch,
    scratch_dir_for,
    sweep_orphan_scratch,
)

HOUR = 3600.0
NOW = 1_800_000_000.0  # fixed epoch so grace arithmetic is deterministic


# ------------------------------------------------------------------ helpers
def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _seed_run(
    runs_root: Path,
    run_id: str,
    *,
    status: str,
    scratch_root: Path,
    finished_at: float | None = None,
    scratch: bool = True,
    pid: int = 0,
) -> tuple[Path, Path | None]:
    """One run directory shaped like the supervisor's durable records.

    Returns ``(run_dir, scratch_dir)``.  The scratch directory is created
    exactly where the harness would record it at launch (``scratch_dir`` in
    the owner record) with one payload file inside, so a removal is visible.
    """

    run_dir = runs_root / run_id
    scratch_dir = scratch_dir_for(scratch_root, run_id)
    _write_json(
        run_dir / "control" / "status.json",
        {
            "run_id": run_id,
            "status": status,
            "managed": True,
            "alive": status not in {"completed", "failed", "cancelled", "blocked", "incomplete"},
            **({"finished_at": finished_at} if finished_at is not None else {}),
        },
    )
    _write_json(
        run_dir / "control" / "owner.json",
        {
            "run_id": run_id,
            "state": "running",
            "task": f"task {run_id}",
            "agent": "codex",
            "model": "gpt-5-codex",
            "workspace": f"/nonexistent/ws/{run_id}",
            "pid": pid,
            **({"scratch_dir": str(scratch_dir)} if scratch else {}),
        },
    )
    if scratch:
        scratch_dir.mkdir(parents=True, exist_ok=True)
        (scratch_dir / "payload.bin").write_bytes(b"x" * 64)
        return run_dir, scratch_dir
    return run_dir, None


def _snapshot(root: Path) -> dict[str, set[str]]:
    return {str(p.relative_to(root)) for p in root.rglob("*")} | {"."}


def _enabled(**overrides: Any) -> DiskRetentionConfig:
    """Flag ON with the dry-run left at its default (true)."""

    values = {cfg_mod.SETTING_SCRATCH_CLEANUP_ENABLED: "true", **overrides}
    return config_from_values(values)


def _live(**overrides: Any) -> DiskRetentionConfig:
    """Flag ON and the dry-run explicitly OFF: the only configuration that removes."""

    values = {
        cfg_mod.SETTING_SCRATCH_CLEANUP_ENABLED: "true",
        cfg_mod.SETTING_SCRATCH_CLEANUP_DRY_RUN: "false",
        **overrides,
    }
    return config_from_values(values)


def _completed_report() -> dict[str, Any]:
    """A manager report that projects to ``completed`` (needs completion authority)."""

    return {
        "task": "t",
        "status": "completed",
        "completion_satisfied": True,
        "final_response": "done",
        "rounds": [{"round_index": 1}],
    }


# ================================================================== settings
class TestSettings:
    def test_defaults_are_off_and_dry_run(self) -> None:
        assert DEFAULT_SCRATCH_CLEANUP_ENABLED is False
        assert DEFAULT_SCRATCH_CLEANUP_DRY_RUN is True
        assert DEFAULT_SCRATCH_GRACE_HOURS == 4
        assert DEFAULT_CONFIG.scratch_cleanup_enabled is False
        assert DEFAULT_CONFIG.scratch_cleanup_dry_run is True
        assert DEFAULT_CONFIG.scratch_grace_hours == 4

    def test_config_from_values_without_settings_yields_defaults(self) -> None:
        cfg = config_from_values({})
        assert cfg.scratch_cleanup_enabled is False
        assert cfg.scratch_cleanup_dry_run is True
        assert config_from_values(None).scratch_cleanup_enabled is False

    def test_a_typo_cannot_enable_cleanup(self) -> None:
        cfg = config_from_values({cfg_mod.SETTING_SCRATCH_CLEANUP_ENABLED: "ture"})
        assert cfg.scratch_cleanup_enabled is False

    def test_explicit_truthy_enables_and_dry_run_can_be_turned_off(self) -> None:
        cfg = config_from_values(
            {
                cfg_mod.SETTING_SCRATCH_CLEANUP_ENABLED: "true",
                cfg_mod.SETTING_SCRATCH_CLEANUP_DRY_RUN: "off",
            }
        )
        assert cfg.scratch_cleanup_enabled is True
        assert cfg.scratch_cleanup_dry_run is False

    def test_settings_are_registered_in_the_catalog(self) -> None:
        from lh_harness.settings_store import CATALOG_BY_NAME

        for name in (
            cfg_mod.SETTING_SCRATCH_CLEANUP_ENABLED,
            cfg_mod.SETTING_SCRATCH_CLEANUP_DRY_RUN,
            cfg_mod.SETTING_SCRATCH_GRACE_HOURS,
        ):
            assert name in cfg_mod.SETTING_NAMES, name
            spec = CATALOG_BY_NAME.get(name)
            assert spec is not None, name
            assert spec.secret is False, name
            assert spec.restart is False, name


# ================================================================ scratch_dir
class TestScratchDirFor:
    def test_is_the_run_id_under_the_root(self, tmp_path: Path) -> None:
        assert scratch_dir_for(tmp_path, "abc123") == tmp_path / "abc123"

    def test_rejects_a_run_id_that_escapes_the_root(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            scratch_dir_for(tmp_path, "../other")
        with pytest.raises(ValueError):
            scratch_dir_for(tmp_path, "a/b")


# ========================================================== cleanup_run_scratch
class TestFlagOff:
    """(a) flag off → nothing removed, at any entry point, even past the grace."""

    def test_flag_off_removes_nothing(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, scratch_dir = _seed_run(
            runs_root, "runoff", status="completed", scratch_root=scratch_root, finished_at=NOW - 10 * HOUR
        )
        before = _snapshot(scratch_root)
        cfg = config_from_values({})  # nothing configured
        with caplog.at_level(logging.INFO, logger="lh_harness.disk_retention.scratch"):
            report = cleanup_run_scratch("runoff", runs_root=runs_root, scratch_root=scratch_root, config=cfg, now=NOW)
        assert isinstance(report, ScratchCleanupReport)
        assert report.state == "disabled"
        assert _snapshot(scratch_root) == before
        assert scratch_dir is not None and scratch_dir.exists()
        assert not any("would remove" in line for line in caplog.messages)

    def test_live_mode_with_flag_off_removes_nothing(self, tmp_path: Path) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, scratch_dir = _seed_run(
            runs_root, "runoff", status="completed", scratch_root=scratch_root, finished_at=NOW - 10 * HOUR
        )
        cfg = config_from_values({cfg_mod.SETTING_SCRATCH_CLEANUP_DRY_RUN: "false"})  # dry-run off, flag off
        assert cfg.scratch_cleanup_enabled is False
        cleanup_run_scratch("runoff", runs_root=runs_root, scratch_root=scratch_root, config=cfg, now=NOW)
        assert scratch_dir is not None and scratch_dir.exists()

    def test_real_terminal_transition_with_flag_off_removes_nothing(self, tmp_path: Path) -> None:
        """The supervisor's own terminal observation must not reach the deletion path."""
        from lh_harness.supervisor.service import RunSupervisor

        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, scratch_dir = _seed_run(
            runs_root, "runoff", status="running", scratch_root=scratch_root
        )
        # The supervisor reconciles an exited worker from the durable report
        # at ``<run_dir>/lh_harness/report.json`` (``_run_logs_dir``).
        _write_json(runs_root / "runoff" / "lh_harness" / "report.json", _completed_report())
        supervisor = RunSupervisor(runs_root, workspace_root=None)
        supervisor.scratch_root = scratch_root
        supervisor.scratch_config = config_from_values({})
        status = supervisor.status("runoff")
        assert status["status"] == "completed"
        assert status.get("finished_at")
        assert scratch_dir is not None and scratch_dir.exists()


class TestDryRun:
    """(b) dry-run → nothing removed + one log line per candidate naming its path."""

    def test_dry_run_lists_and_removes_nothing(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, scratch_dir = _seed_run(
            runs_root, "rundry", status="completed", scratch_root=scratch_root, finished_at=NOW - 10 * HOUR
        )
        assert scratch_dir is not None
        before = _snapshot(scratch_root)
        cfg = _enabled()  # enabled, dry-run defaults to true
        assert cfg.scratch_cleanup_dry_run is True
        with caplog.at_level(logging.INFO, logger="lh_harness.disk_retention.scratch"):
            report = cleanup_run_scratch("rundry", runs_root=runs_root, scratch_root=scratch_root, config=cfg, now=NOW)
        assert report.state == STATE_WOULD_REMOVE
        assert _snapshot(scratch_root) == before
        assert scratch_dir.exists()
        (scratch_dir / "payload.bin").read_bytes() == b"x" * 64
        lines = [line for line in caplog.messages if "would remove" in line]
        assert len(lines) == 1
        assert str(scratch_dir) in lines[0]

    def test_dry_run_is_the_default_even_with_flag_on(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, scratch_dir = _seed_run(
            runs_root, "rundry2", status="failed", scratch_root=scratch_root, finished_at=NOW - 10 * HOUR
        )
        cfg = config_from_values({cfg_mod.SETTING_SCRATCH_CLEANUP_ENABLED: "true"})
        assert cfg.scratch_cleanup_dry_run is True
        with caplog.at_level(logging.INFO, logger="lh_harness.disk_retention.scratch"):
            report = cleanup_run_scratch("rundry2", runs_root=runs_root, scratch_root=scratch_root, config=cfg, now=NOW)
        assert report.state == STATE_WOULD_REMOVE
        assert scratch_dir is not None and scratch_dir.exists()
        assert any(str(scratch_dir) in line and "would remove" in line for line in caplog.messages)

    def test_dry_run_survives_the_real_terminal_transition(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        from lh_harness.supervisor.service import RunSupervisor

        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, scratch_dir = _seed_run(runs_root, "rundry3", status="running", scratch_root=scratch_root)
        # The supervisor reconciles an exited worker from the durable report
        # at ``<run_dir>/lh_harness/report.json`` (``_run_logs_dir``).
        _write_json(runs_root / "rundry3" / "lh_harness" / "report.json", _completed_report())
        supervisor = RunSupervisor(runs_root, workspace_root=None)
        supervisor.scratch_root = scratch_root
        # Dry-run left at its default; grace 0 so the terminal observation
        # itself (finished_at = now) is past the window and the "would
        # remove" line is emitted on the same poll.
        supervisor.scratch_config = _enabled(**{cfg_mod.SETTING_SCRATCH_GRACE_HOURS: "0"})
        with caplog.at_level(logging.INFO, logger="lh_harness.disk_retention.scratch"):
            supervisor.status("rundry3")
        assert scratch_dir is not None and scratch_dir.exists()
        assert any(str(scratch_dir) in line and "would remove" in line for line in caplog.messages)


class TestEnabledRemovesOnlyThatRun:
    """(c) on → only the terminal run's scratch dir removed; a decoy sibling survives."""

    def test_removes_only_the_terminal_run(self, tmp_path: Path) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, done_dir = _seed_run(
            runs_root, "runold", status="completed", scratch_root=scratch_root, finished_at=NOW - 10 * HOUR
        )
        # A decoy: another run's scratch dir (live) and an unrelated entry
        # under the same root.  Neither is referenced by the terminal run.
        _, live_dir = _seed_run(runs_root, "runlive", status="running", scratch_root=scratch_root, pid=os.getpid())
        stranger = scratch_root / "not-a-run"
        stranger.mkdir(parents=True)
        (stranger / "keep.txt").write_text("keep", encoding="utf-8")
        assert done_dir is not None and live_dir is not None
        cfg = _live()
        report = cleanup_run_scratch("runold", runs_root=runs_root, scratch_root=scratch_root, config=cfg, now=NOW)
        assert report.state == STATE_REMOVED
        assert not done_dir.exists()
        assert live_dir.exists()
        assert (live_dir / "payload.bin").exists()
        assert stranger.exists()
        assert (stranger / "keep.txt").read_text(encoding="utf-8") == "keep"

    def test_a_live_run_is_never_removed_even_with_flag_on(self, tmp_path: Path) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, live_dir = _seed_run(
            runs_root, "runlive", status="running", scratch_root=scratch_root, pid=os.getpid()
        )
        # A finished_at is absent on a live run, but even a stale one must not
        # make a non-terminal lifecycle eligible.
        _write_json(
            runs_root / "runlive" / "control" / "status.json",
            {"run_id": "runlive", "status": "running", "managed": True, "alive": True, "finished_at": NOW - 100 * HOUR},
        )
        cfg = _enabled()
        report = cleanup_run_scratch("runlive", runs_root=runs_root, scratch_root=scratch_root, config=cfg, now=NOW)
        assert report.state == STATE_KEPT_LIVE
        assert live_dir is not None and live_dir.exists()

    @pytest.mark.parametrize("status", ["starting", "queued", "waiting_approval", "stopping", "unknown"])
    def test_every_non_terminal_status_keeps(self, tmp_path: Path, status: str) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, scratch_dir = _seed_run(
            runs_root, "runx", status=status, scratch_root=scratch_root, finished_at=NOW - 100 * HOUR
        )
        report = cleanup_run_scratch(
            "runx", runs_root=runs_root, scratch_root=scratch_root, config=_live(), now=NOW
        )
        assert report.state == STATE_KEPT_LIVE
        assert scratch_dir is not None and scratch_dir.exists()

    def test_grace_window_defers_removal(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Spec: '+ a grace of a few hours for audit reads'."""
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, scratch_dir = _seed_run(
            runs_root, "rungrace", status="completed", scratch_root=scratch_root, finished_at=NOW - 1 * HOUR
        )
        cfg = _enabled()
        with caplog.at_level(logging.INFO, logger="lh_harness.disk_retention.scratch"):
            report = cleanup_run_scratch(
                "rungrace", runs_root=runs_root, scratch_root=scratch_root, config=cfg, now=NOW
            )
        assert report.state == STATE_DEFERRED_GRACE
        assert scratch_dir is not None and scratch_dir.exists()
        assert any("grace" in line and str(scratch_dir) in line for line in caplog.messages)

    def test_grace_is_configurable(self, tmp_path: Path) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, scratch_dir = _seed_run(
            runs_root, "rungrace2", status="completed", scratch_root=scratch_root, finished_at=NOW - 1 * HOUR
        )
        cfg = _live(**{cfg_mod.SETTING_SCRATCH_GRACE_HOURS: "0"})
        report = cleanup_run_scratch(
            "rungrace2", runs_root=runs_root, scratch_root=scratch_root, config=cfg, now=NOW
        )
        assert report.state == STATE_REMOVED
        assert scratch_dir is not None and not scratch_dir.exists()

    def test_real_terminal_transition_removes_the_run_scratch(self, tmp_path: Path) -> None:
        """The real entry point: RunSupervisor.status → _refresh → terminal gate."""
        from lh_harness.supervisor.service import RunSupervisor

        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, done_dir = _seed_run(runs_root, "runreal", status="running", scratch_root=scratch_root)
        _, live_dir = _seed_run(runs_root, "runreallive", status="running", scratch_root=scratch_root, pid=os.getpid())
        # The supervisor reconciles an exited worker from the durable report
        # at ``<run_dir>/lh_harness/report.json`` (``_run_logs_dir``).
        _write_json(runs_root / "runreal" / "lh_harness" / "report.json", _completed_report())
        supervisor = RunSupervisor(runs_root, workspace_root=None)
        supervisor.scratch_root = scratch_root
        supervisor.scratch_config = _live(**{cfg_mod.SETTING_SCRATCH_GRACE_HOURS: "0"})
        status = supervisor.status("runreal")
        assert status["status"] == "completed"
        assert done_dir is not None and not done_dir.exists()
        assert live_dir is not None and live_dir.exists()

    def test_a_run_without_a_recorded_scratch_dir_is_a_noop(self, tmp_path: Path) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        run_dir, _ = _seed_run(
            runs_root, "runnoscratch", status="completed", scratch_root=scratch_root, finished_at=NOW - 10 * HOUR, scratch=False
        )
        stranger = scratch_root / "runnoscratch"  # same name, but never recorded for the run
        stranger.mkdir(parents=True)
        (stranger / "keep.txt").write_text("keep", encoding="utf-8")
        report = cleanup_run_scratch(
            "runnoscratch", runs_root=runs_root, scratch_root=scratch_root, config=_live(), now=NOW
        )
        assert report.state == "no_scratch_dir"
        assert run_dir.exists()
        assert stranger.exists()


class TestSymlinks:
    """(d) a symlink is never followed outward."""

    def test_a_symlink_inside_the_scratch_dir_does_not_touch_its_target(self, tmp_path: Path) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, scratch_dir = _seed_run(
            runs_root, "runlink", status="completed", scratch_root=scratch_root, finished_at=NOW - 10 * HOUR
        )
        assert scratch_dir is not None
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "precious.txt").write_text("keep", encoding="utf-8")
        os.symlink(str(outside), str(scratch_dir / "link-to-outside"))
        report = cleanup_run_scratch(
            "runlink", runs_root=runs_root, scratch_root=scratch_root, config=_live(), now=NOW
        )
        assert report.state == STATE_REMOVED
        assert not scratch_dir.exists()
        assert outside.exists()
        assert (outside / "precious.txt").read_text(encoding="utf-8") == "keep"

    def test_a_scratch_dir_that_is_itself_a_symlink_is_skipped(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """(d2) the recorded scratch path is a symlink to outside → skipped, target survives."""
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, _ = _seed_run(runs_root, "runlink2", status="completed", scratch_root=scratch_root, finished_at=NOW - 10 * HOUR)
        scratch_dir = scratch_dir_for(scratch_root, "runlink2")
        # Replace the real dir with a symlink pointing outside the root.
        for child in scratch_dir.iterdir():
            child.unlink()
        scratch_dir.rmdir()
        outside = tmp_path / "outside2"
        outside.mkdir()
        (outside / "precious.txt").write_text("keep", encoding="utf-8")
        os.symlink(str(outside), str(scratch_dir))
        with caplog.at_level(logging.WARNING, logger="lh_harness.disk_retention.scratch"):
            report = cleanup_run_scratch(
                "runlink2", runs_root=runs_root, scratch_root=scratch_root, config=_live(), now=NOW
            )
        assert report.state == STATE_SKIPPED_SYMLINK
        assert outside.exists()
        assert (outside / "precious.txt").read_text(encoding="utf-8") == "keep"
        assert scratch_dir.is_symlink()
        assert any(str(scratch_dir) in line and "symlink" in line for line in caplog.messages)

    def test_a_recorded_scratch_dir_outside_the_root_is_refused(self, tmp_path: Path) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        outside = tmp_path / "elsewhere" / "runfar"
        outside.mkdir(parents=True)
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        _write_json(
            runs_root / "runfar" / "control" / "status.json",
            {"run_id": "runfar", "status": "completed", "managed": True, "alive": False, "finished_at": NOW - 10 * HOUR},
        )
        _write_json(
            runs_root / "runfar" / "control" / "owner.json",
            {"run_id": "runfar", "state": "running", "workspace": "/nonexistent/x", "pid": 0, "scratch_dir": str(outside)},
        )
        report = cleanup_run_scratch("runfar", runs_root=runs_root, scratch_root=scratch_root, config=_live(), now=NOW)
        assert report.state == "outside_root"
        assert outside.exists()
        assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"


class TestSymlinkedPathComponents:
    """(e)/(f) containment is evaluated on *resolved* paths, component by component.

    A recorded path can be lexically inside the scratch root and still lead
    outside: ``<scratch_root>/link/run`` where ``link -> /elsewhere``.  The
    leaf ``lstat`` sees a real directory, so a leaf-only check (the first
    implementation) let ``rmtree`` delete ``/elsewhere/run``.  The cleanup
    must resolve the root and the candidate, refuse a candidate whose
    traversal below the root crosses a symlink, and keep the outside target.
    """

    @staticmethod
    def _record(
        runs_root: Path, run_id: str, *, scratch_dir: Path, status: str = "completed", finished_at: float | None = NOW - 10 * HOUR
    ) -> None:
        """Write only the run's records, pointing ``scratch_dir`` where the test needs."""

        _write_json(
            runs_root / run_id / "control" / "status.json",
            {"run_id": run_id, "status": status, "managed": True, "alive": False, "finished_at": finished_at},
        )
        _write_json(
            runs_root / run_id / "control" / "owner.json",
            {"run_id": run_id, "state": "running", "workspace": "/nonexistent/x", "pid": 0, "scratch_dir": str(scratch_dir)},
        )

    def test_e_intermediate_symlink_component_is_skipped_and_outside_survives(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """(e) ``<root>/link -> <outside>``; recorded ``<root>/link/<run>`` is skipped, logged, nothing removed."""
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "precious.txt").write_text("keep", encoding="utf-8")
        scratch_root.mkdir()
        os.symlink(str(outside), str(scratch_root / "link"))
        victim = outside / "rune"  # what <root>/link/rune really is
        victim.mkdir()
        (victim / "payload.bin").write_bytes(b"x" * 64)
        recorded = scratch_root / "link" / "rune"
        self._record(runs_root, "rune", scratch_dir=recorded)

        with caplog.at_level(logging.WARNING, logger="lh_harness.disk_retention.scratch"):
            report = cleanup_run_scratch("rune", runs_root=runs_root, scratch_root=scratch_root, config=_live(), now=NOW)

        assert report.state == STATE_SKIPPED_SYMLINK
        assert victim.exists(), "the directory behind the symlinked component was removed"
        assert (victim / "payload.bin").read_bytes() == b"x" * 64
        assert (outside / "precious.txt").read_text(encoding="utf-8") == "keep"
        assert (scratch_root / "link").is_symlink()
        lines = [line for line in caplog.messages if "symlink" in line.lower()]
        assert any(str(recorded) in line for line in lines), lines

    def test_e_deeper_intermediate_symlink_component_is_skipped(
        self, tmp_path: Path
    ) -> None:
        """(e) the symlink may sit several components below the root, not only at the top."""
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        outside = tmp_path / "outside"
        outside.mkdir()
        (scratch_root / "a" / "b").mkdir(parents=True)
        os.symlink(str(outside), str(scratch_root / "a" / "b" / "link"))
        victim = outside / "rune2"
        victim.mkdir()
        (victim / "payload.bin").write_bytes(b"x" * 64)
        recorded = scratch_root / "a" / "b" / "link" / "rune2"
        self._record(runs_root, "rune2", scratch_dir=recorded)

        report = cleanup_run_scratch("rune2", runs_root=runs_root, scratch_root=scratch_root, config=_live(), now=NOW)

        assert report.state == STATE_SKIPPED_SYMLINK
        assert victim.exists()
        assert (victim / "payload.bin").read_bytes() == b"x" * 64
        # The real components in front of the link are untouched too.
        assert (scratch_root / "a" / "b" / "link").is_symlink()

    def test_e_symlinked_component_in_dry_run_logs_skip_not_would_remove(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Dry-run must not report a symlinked-component path as a would-remove candidate."""
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        outside = tmp_path / "outside"
        outside.mkdir()
        scratch_root.mkdir()
        os.symlink(str(outside), str(scratch_root / "link"))
        recorded = scratch_root / "link" / "rune3"
        self._record(runs_root, "rune3", scratch_dir=recorded)

        with caplog.at_level(logging.INFO, logger="lh_harness.disk_retention.scratch"):
            report = cleanup_run_scratch("rune3", runs_root=runs_root, scratch_root=scratch_root, config=_enabled(), now=NOW)

        assert report.state == STATE_SKIPPED_SYMLINK
        assert not any("would remove" in line for line in caplog.messages)

    def test_f_scratch_root_reached_through_a_symlink_uses_the_resolved_root(
        self, tmp_path: Path
    ) -> None:
        """(f) the configured root is ``<tmp>/rootlink -> <tmp>/real``; the outside sibling survives."""
        runs_root = tmp_path / "runs"
        real_root = tmp_path / "real-root"
        real_root.mkdir()
        root_link = tmp_path / "rootlink"
        os.symlink(str(real_root), str(root_link))
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "precious.txt").write_text("keep", encoding="utf-8")
        # The run's real scratch dir, recorded under the symlinked root spelling.
        _, scratch_dir = _seed_run(runs_root, "runf", status="completed", scratch_root=root_link, finished_at=NOW - 10 * HOUR)
        assert scratch_dir is not None and scratch_dir.exists()
        # A decoy that is a sibling of the *real* root, i.e. outside it however the root is spelled.
        (outside / "runf").mkdir()
        (outside / "runf" / "keep.txt").write_text("keep", encoding="utf-8")
        stranger = real_root / "not-a-run"
        stranger.mkdir()
        (stranger / "keep.txt").write_text("keep", encoding="utf-8")

        report = cleanup_run_scratch("runf", runs_root=runs_root, scratch_root=root_link, config=_live(), now=NOW)

        assert report.state == STATE_REMOVED
        assert not (real_root / "runf").exists()
        assert scratch_dir.is_symlink() is False or not scratch_dir.exists()
        assert (outside / "runf" / "keep.txt").read_text(encoding="utf-8") == "keep"
        assert (stranger / "keep.txt").read_text(encoding="utf-8") == "keep"

    def test_f_recorded_under_the_real_root_spelling_is_still_owned_when_root_is_a_symlink(
        self, tmp_path: Path
    ) -> None:
        """(f) the same run recorded via the resolved spelling is still contained in the symlinked root."""
        runs_root = tmp_path / "runs"
        real_root = tmp_path / "real-root"
        real_root.mkdir()
        root_link = tmp_path / "rootlink"
        os.symlink(str(real_root), str(root_link))
        _, scratch_dir = _seed_run(runs_root, "runf2", status="completed", scratch_root=real_root, finished_at=NOW - 10 * HOUR)
        assert scratch_dir is not None

        report = cleanup_run_scratch("runf2", runs_root=runs_root, scratch_root=root_link, config=_live(), now=NOW)

        assert report.state == STATE_REMOVED
        assert scratch_dir is not None and not scratch_dir.exists()

    def test_f_a_symlinked_root_component_cannot_smuggle_an_outside_candidate(
        self, tmp_path: Path
    ) -> None:
        """(f) ``<tmp>/base/link -> <outside>`` used as the root, with a recorded path *outside* it, is refused."""
        runs_root = tmp_path / "runs"
        real_root = tmp_path / "real-root"
        real_root.mkdir()
        (tmp_path / "base").mkdir()
        os.symlink(str(real_root), str(tmp_path / "base" / "link"))
        root_via_link = tmp_path / "base" / "link"
        outside = tmp_path / "outside"
        victim = outside / "runf3"
        victim.mkdir(parents=True)
        (victim / "keep.txt").write_text("keep", encoding="utf-8")
        # Lexically "sibling of the root's parent", i.e. outside however resolved; must be refused.
        recorded = tmp_path / "base" / ".." / "outside" / "runf3"
        self._record(runs_root, "runf3", scratch_dir=recorded)

        report = cleanup_run_scratch("runf3", runs_root=runs_root, scratch_root=root_via_link, config=_live(), now=NOW)

        assert report.state in {STATE_OUTSIDE_ROOT, STATE_SKIPPED_SYMLINK}
        assert (victim / "keep.txt").read_text(encoding="utf-8") == "keep"

    def test_c_real_terminal_transition_still_removes_only_that_run(
        self, tmp_path: Path
    ) -> None:
        """(c) through the real entry point with a symlinked root: that run goes, the decoy sibling stays."""
        from lh_harness.supervisor.service import RunSupervisor

        runs_root = tmp_path / "runs"
        real_root = tmp_path / "real-root"
        real_root.mkdir()
        root_link = tmp_path / "rootlink"
        os.symlink(str(real_root), str(root_link))
        _, done_dir = _seed_run(runs_root, "runreal2", status="running", scratch_root=root_link)
        _, live_dir = _seed_run(runs_root, "runreal2live", status="running", scratch_root=root_link, pid=os.getpid())
        _write_json(runs_root / "runreal2" / "lh_harness" / "report.json", _completed_report())
        stranger = real_root / "not-a-run"
        stranger.mkdir()
        (stranger / "keep.txt").write_text("keep", encoding="utf-8")
        supervisor = RunSupervisor(runs_root, workspace_root=None)
        supervisor.scratch_root = root_link
        supervisor.scratch_config = _live(**{cfg_mod.SETTING_SCRATCH_GRACE_HOURS: "0"})

        status = supervisor.status("runreal2")

        assert status["status"] == "completed"
        assert done_dir is not None and not done_dir.exists()
        assert live_dir is not None and live_dir.exists()
        assert (stranger / "keep.txt").read_text(encoding="utf-8") == "keep"


# =========================================================== sweep_orphan_scratch
class TestOrphanSweep:
    """Spec: 'and sweeps orphans on start' — log-only in this PR.

    The request's hard rule governs: live-mode deletion is limited to the
    scratch dir recorded for the run that just reached a terminal state.
    The start-up sweep therefore walks the run records (never the scratch
    root or /tmp) and *reports* every orphan candidate, but it never
    removes anything, whatever the flag says.  Removal of an orphan that
    outlived its terminal observation is a follow-up, not this PR.
    """

    def test_sweep_is_log_only_even_with_the_flag_on(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, old_dir = _seed_run(
            runs_root, "orphan-old", status="failed", scratch_root=scratch_root, finished_at=NOW - 10 * HOUR
        )
        _, fresh_dir = _seed_run(
            runs_root, "orphan-fresh", status="completed", scratch_root=scratch_root, finished_at=NOW - 0.5 * HOUR
        )
        _, live_dir = _seed_run(runs_root, "orphan-live", status="running", scratch_root=scratch_root, pid=os.getpid())
        stranger = scratch_root / "not-a-run"
        stranger.mkdir(parents=True)
        cfg = _live()  # flag ON and dry-run OFF: the only configuration that can remove
        with caplog.at_level(logging.INFO, logger="lh_harness.disk_retention.scratch"):
            reports = sweep_orphan_scratch(runs_root=runs_root, scratch_root=scratch_root, config=cfg, now=NOW)
        by_id = {r.run_id: r for r in reports}
        assert by_id["orphan-old"].state == STATE_WOULD_REMOVE
        assert by_id["orphan-fresh"].state == STATE_DEFERRED_GRACE
        assert by_id["orphan-live"].state == STATE_KEPT_LIVE
        # Nothing removed: every scratch dir, the live one, and the unrelated entry survive.
        assert old_dir is not None and old_dir.exists()
        assert (old_dir / "payload.bin").exists()
        assert fresh_dir is not None and fresh_dir.exists()
        assert live_dir is not None and live_dir.exists()
        assert stranger.exists()
        lines = [line for line in caplog.messages if "would remove" in line]
        assert len(lines) == 1
        assert str(old_dir) in lines[0]

    def test_sweep_never_reaches_the_deletion_call(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Even flag ON / dry-run OFF, the sweep must not reach rmtree."""
        from lh_harness.disk_retention import scratch as scratch_mod

        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _seed_run(runs_root, "orphan-nd", status="completed", scratch_root=scratch_root, finished_at=NOW - 10 * HOUR)
        calls: list[str] = []
        monkeypatch.setattr(scratch_mod, "_remove_scratch_tree", lambda p: calls.append(str(p)))
        sweep_orphan_scratch(runs_root=runs_root, scratch_root=scratch_root, config=_live(), now=NOW)
        assert calls == []
        assert (scratch_dir_for(scratch_root, "orphan-nd") / "payload.bin").exists()

    def test_real_terminal_gate_sweep_is_log_only(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Through the supervisor's one-shot start-up sweep: orphans are logged, only the terminating run is removed."""
        import time

        from lh_harness.supervisor.service import RunSupervisor

        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        # The supervisor path reads the clock itself (no ``now=``), so the
        # orphan's finished_at is seeded relative to the real time.
        _, orphan_dir = _seed_run(
            runs_root, "gate-orphan", status="completed", scratch_root=scratch_root, finished_at=time.time() - 10 * HOUR
        )
        _, done_dir = _seed_run(runs_root, "gate-done", status="running", scratch_root=scratch_root)
        _, live_dir = _seed_run(runs_root, "gate-live", status="running", scratch_root=scratch_root, pid=os.getpid())
        _write_json(runs_root / "gate-done" / "lh_harness" / "report.json", _completed_report())
        supervisor = RunSupervisor(runs_root, workspace_root=None)
        supervisor.scratch_root = scratch_root
        supervisor.scratch_config = _live(**{cfg_mod.SETTING_SCRATCH_GRACE_HOURS: "0"})
        with caplog.at_level(logging.INFO, logger="lh_harness.disk_retention.scratch"):
            status = supervisor.status("gate-done")
        assert status["status"] == "completed"
        assert done_dir is not None and not done_dir.exists()  # the run that just terminated: removed
        assert orphan_dir is not None and orphan_dir.exists()  # another run's dir: logged, kept
        assert live_dir is not None and live_dir.exists()
        assert any(str(orphan_dir) in line and "would remove" in line for line in caplog.messages)

    def test_sweep_with_flag_off_removes_nothing(self, tmp_path: Path) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _, old_dir = _seed_run(
            runs_root, "orphan-off", status="completed", scratch_root=scratch_root, finished_at=NOW - 10 * HOUR
        )
        reports = sweep_orphan_scratch(
            runs_root=runs_root, scratch_root=scratch_root, config=config_from_values({}), now=NOW
        )
        assert reports and all(r.state == "disabled" for r in reports)
        assert old_dir is not None and old_dir.exists()

    def test_sweep_dry_run_removes_nothing_and_logs_each(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        for rid in ("orphan-a", "orphan-b"):
            _seed_run(runs_root, rid, status="completed", scratch_root=scratch_root, finished_at=NOW - 10 * HOUR)
        cfg = _enabled()  # dry-run default on
        with caplog.at_level(logging.INFO, logger="lh_harness.disk_retention.scratch"):
            reports = sweep_orphan_scratch(runs_root=runs_root, scratch_root=scratch_root, config=cfg, now=NOW)
        assert [r.state for r in reports] == [STATE_WOULD_REMOVE, STATE_WOULD_REMOVE]
        assert (scratch_dir_for(scratch_root, "orphan-a") / "payload.bin").exists()
        assert (scratch_dir_for(scratch_root, "orphan-b") / "payload.bin").exists()
        lines = [line for line in caplog.messages if "would remove" in line]
        assert len(lines) == 2
        assert any(str(scratch_dir_for(scratch_root, "orphan-a")) in line for line in lines)


# =================================================================== wiring
class TestWiring:
    def test_package_exports_the_surface(self) -> None:
        for name in (
            "DEFAULT_SCRATCH_CLEANUP_ENABLED",
            "DEFAULT_SCRATCH_CLEANUP_DRY_RUN",
            "DEFAULT_SCRATCH_GRACE_HOURS",
            "cleanup_run_scratch",
            "sweep_orphan_scratch",
            "scratch_dir_for",
            "ScratchCleanupReport",
        ):
            assert name in dr.__all__, name
            assert getattr(dr, name) is not None

    def test_supervisor_terminal_gate_calls_the_cleanup(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The real terminal gate invokes cleanup for the run that just terminated."""
        from lh_harness.disk_retention import scratch as scratch_mod
        from lh_harness.supervisor.service import RunSupervisor

        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        _seed_run(runs_root, "runwire", status="cancelled", scratch_root=scratch_root, finished_at=NOW)
        calls: list[tuple[str, str]] = []
        monkeypatch.setattr(
            RunSupervisor, "_cleanup_terminal_run_scratch", lambda self, run_id, status: calls.append((run_id, status.get("status")))
        )
        supervisor = RunSupervisor(runs_root, workspace_root=None)
        supervisor.list_run_items()
        assert ("runwire", "cancelled") in calls

    def test_no_tmp_enumeration_in_the_module(self) -> None:
        """Never a glob or scan of /tmp: the module must not list the temp dir."""
        import inspect

        from lh_harness.disk_retention import scratch as scratch_mod

        source = inspect.getsource(scratch_mod)
        assert "gettempdir" not in source
        assert "glob(" not in source
        assert '"/tmp' not in source
