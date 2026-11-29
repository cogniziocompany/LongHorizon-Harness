"""Per-run scratch directory recorded at launch (easybutt0n-17).

LHH#228 cleans a run's ``scratch_dir`` — read from ``control/owner.json`` —
once the run is terminal.  But nothing in the launcher writes that field, so
the cleanup is inert: no run ever records a scratch dir.  These tests pin the
launcher half, at the point ``owner.json`` is written
(``RunSupervisor.create_run`` → ``_launch_worker``):

* the launcher creates ``<scratch_root>/<run_id>`` with mode ``0700`` and
  records it as ``scratch_dir`` in the run's ``owner.json``;
* the environment handed to the run's worker process exports ``TMPDIR``,
  ``TMP`` and ``TEMP`` — all three — pointing at that directory, so the
  executor/child processes land their temp files inside the run's dir;
* two runs never share a scratch dir;
* with #228's cleanup enabled, a LIVE run's dir survives a cleanup pass and
  a TERMINAL run's dir is removed;
* with ``scratch_root`` unset the dir lands under the harness work root —
  never ``/tmp`` itself and never directly under it;
* a ``scratch_root`` configured as exactly ``/tmp`` is never used as-is.

Every scratch dir in these tests is obtained through the real launcher (the
owner record the launcher itself wrote); nothing is hand-seeded.  The child
process is real — the launch transaction, the environment dict and the
owner writes are the production ones; only the child's argv is swapped for
a one-line script that reports its own environment.  Everything lives under
``tmp_path``; the host's real ``/tmp`` and the real harness work root are
never touched.  Synchronous, pytest + stdlib only; no network.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from lh_harness.disk_retention import config as cfg_mod
from lh_harness.disk_retention import config_from_values

pytestmark = pytest.mark.usefixtures("host_independent_worker_isolation")

HOUR = 3600.0
# A child that reports the three temp-dir variables from ITS OWN environment
# and exits cleanly.  The supervisor hands the worker's env dict straight to
# ``Popen(env=...)``, so what this prints is what a real worker would see.
_ENV_PROBE = (
    "import json, os; "
    "print('LH_PROBE=' + json.dumps({k: os.environ.get(k) for k in ('TMPDIR', 'TMP', 'TEMP')}))"
)


# ------------------------------------------------------------------ helpers
def _read_owner(runs_root: Path, run_id: str) -> dict[str, Any]:
    return json.loads((runs_root / run_id / "control" / "owner.json").read_text(encoding="utf-8"))


def _mode(path: Path) -> int:
    return os.stat(path).st_mode & 0o777


def _system_tmp() -> Path:
    import tempfile

    return Path(os.path.realpath(tempfile.gettempdir()))


@pytest.fixture
def work_root_outside_tmp(tmp_path: Path) -> Path:
    """A scratch space for the work root that is NEVER under the system temp dir.

    ``TestDefaultRoot`` asserts that the default scratch root is under the
    harness work root and NOT under ``/tmp`` / the system temp dir.  When
    pytest's basetemp is the system temp dir itself (``/tmp/pytest-of-<user>``)
    a work root built from ``tmp_path`` IS under ``/tmp``, so the launcher's
    correct default — ``<work root>/scratch`` — trivially lands under ``/tmp``
    and the assertion cannot distinguish "defaulted to /tmp" from "defaulted
    to a work root that happens to live under /tmp".  These two tests need a
    work root outside the system temp dir; use ``LH_TEST_WORK_ROOT_PARENT`` if
    given, else ``tmp_path`` when it is already outside it, else the user's
    cache dir.  Removed on teardown either way.
    """

    system_tmp = _system_tmp()
    if system_tmp not in tmp_path.resolve().parents:
        yield tmp_path
        return
    import shutil
    import tempfile
    import uuid

    parent = os.environ.get("LH_TEST_WORK_ROOT_PARENT")
    base = Path(parent) if parent else Path.home() / ".cache" / "lh-harness-tests"
    base.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="work-root-", dir=str(base)))
    try:
        yield work
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if not parent:
            # Only the cache fallback is ours to tidy; leave an explicit
            # LH_TEST_WORK_ROOT_PARENT alone and never fail the test on cleanup.
            try:
                base.rmdir()
            except OSError:
                pass


def _probe_output(runs_root: Path, run_id: str) -> dict[str, str | None]:
    """The env the launched child reported, read back from ``worker.log``."""

    log = runs_root / run_id / "worker.log"
    for _ in range(100):
        text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
        for line in text.splitlines():
            if line.startswith("LH_PROBE="):
                return json.loads(line[len("LH_PROBE=") :])
        time.sleep(0.05)
    raise AssertionError(f"child never reported its environment; worker.log:\n{log.read_text() if log.exists() else '<missing>'}")


@pytest.fixture
def probe_child(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Launch a REAL child through the REAL launch path; capture what it saw.

    The supervisor calls ``subprocess.Popen(command, env=worker_env, ...)``
    with the real worker argv.  This wrapper keeps the real ``Popen`` and the
    real ``env``/``cwd``/session flags and replaces only the argv with a
    short-lived interpreter that prints its own environment, so the test can
    assert on the environment the launcher actually exported, from inside
    the child, instead of on a mock's call arguments.
    """

    real_popen = subprocess.Popen
    seen: dict[str, list[str]] = {}

    class ProbingPopen(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, args, *rest: Any, **kw: Any) -> None:
            seen.setdefault("argv", [str(a) for a in list(args)[:4]])
            super().__init__([sys.executable, "-c", _ENV_PROBE], *rest, **kw)

    monkeypatch.setattr(subprocess, "Popen", ProbingPopen)
    return seen


def _launch(supervisor: Any, run_id: str, *, task: str = "scratch dir task") -> dict[str, Any]:
    return supervisor.create_run(task=task, run_id=run_id, max_rounds=1)


# ====================================================== creation and recording
class TestScratchDirCreatedAndRecorded:
    def test_dir_is_created_0700_and_recorded_in_owner_json(self, tmp_path: Path, probe_child) -> None:
        from lh_harness.supervisor.service import RunSupervisor

        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        supervisor = RunSupervisor(runs_root, workspace_root=tmp_path / "ws")
        supervisor.scratch_root = scratch_root

        created = _launch(supervisor, "run0700")

        owner = _read_owner(runs_root, created["id"])
        scratch_dir = owner.get("scratch_dir")
        assert scratch_dir, "owner.json must record the run's scratch_dir"
        scratch_dir = Path(str(scratch_dir))
        assert scratch_dir.is_dir(), f"recorded scratch dir {scratch_dir} does not exist"
        assert scratch_dir == scratch_root / created["id"]
        assert _mode(scratch_dir) == 0o700
        # The same field is surfaced on the create result's owner record.
        assert created["owner"].get("scratch_dir") == str(scratch_dir)

    def test_two_runs_never_share_a_scratch_dir(self, tmp_path: Path, probe_child) -> None:
        from lh_harness.supervisor.service import RunSupervisor

        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        supervisor = RunSupervisor(runs_root, workspace_root=tmp_path / "ws")
        supervisor.scratch_root = scratch_root

        first = _launch(supervisor, "runshare1")
        second = _launch(supervisor, "runshare2")

        d1 = Path(str(_read_owner(runs_root, first["id"])["scratch_dir"]))
        d2 = Path(str(_read_owner(runs_root, second["id"])["scratch_dir"]))
        assert d1.is_dir() and d2.is_dir()
        assert d1 != d2
        assert d1 not in d2.parents and d2 not in d1.parents, "one run's scratch dir nests in another's"
        assert d1.parent == d2.parent == scratch_root


# ============================================================== child env
class TestChildTempEnv:
    def test_child_sees_tmpdir_tmp_and_temp_pointing_at_its_run_dir(self, tmp_path: Path, probe_child) -> None:
        from lh_harness.supervisor.service import RunSupervisor

        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        supervisor = RunSupervisor(runs_root, workspace_root=tmp_path / "ws")
        supervisor.scratch_root = scratch_root

        created = _launch(supervisor, "runenv")

        scratch_dir = str(_read_owner(runs_root, created["id"])["scratch_dir"])
        seen = _probe_output(runs_root, created["id"])
        assert seen["TMPDIR"] == scratch_dir
        assert seen["TMP"] == scratch_dir
        assert seen["TEMP"] == scratch_dir

    def test_child_temp_files_land_inside_the_run_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """End to end: a real child's ``tempfile`` call creates a file under the run dir."""
        from lh_harness.supervisor.service import RunSupervisor

        real_popen = subprocess.Popen

        class TempfilePopen(real_popen):  # type: ignore[misc, valid-type]
            def __init__(self, args, *rest: Any, **kw: Any) -> None:
                script = (
                    "import tempfile; "
                    "f = tempfile.NamedTemporaryFile(delete=False); "
                    "print('LH_TMPFILE=' + f.name); f.close()"
                )
                super().__init__([sys.executable, "-c", script], *rest, **kw)

        monkeypatch.setattr(subprocess, "Popen", TempfilePopen)
        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        supervisor = RunSupervisor(runs_root, workspace_root=tmp_path / "ws")
        supervisor.scratch_root = scratch_root

        created = _launch(supervisor, "runtmpfile")

        scratch_dir = Path(str(_read_owner(runs_root, created["id"])["scratch_dir"]))
        log = runs_root / created["id"] / "worker.log"
        created_path: str | None = None
        for _ in range(100):
            text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
            for line in text.splitlines():
                if line.startswith("LH_TMPFILE="):
                    created_path = line[len("LH_TMPFILE=") :]
            if created_path:
                break
            time.sleep(0.05)
        assert created_path, f"child never reported its tempfile; worker.log:\n{log.read_text() if log.exists() else '<missing>'}"
        assert Path(created_path).parent == scratch_dir
        assert Path(created_path).exists()


# ============================================================ cleanup (#228)
class TestCleanupInterplay:
    """With #228's cleanup enabled: a LIVE run's dir is never removed; a terminal run's dir is."""

    @staticmethod
    def _live_config() -> Any:
        """Flag ON and dry-run OFF: the only configuration that removes."""
        return config_from_values(
            {
                cfg_mod.SETTING_SCRATCH_CLEANUP_ENABLED: "true",
                cfg_mod.SETTING_SCRATCH_CLEANUP_DRY_RUN: "false",
                cfg_mod.SETTING_SCRATCH_GRACE_HOURS: "0",
            }
        )

    def test_live_run_scratch_dir_survives_a_cleanup_pass(self, tmp_path: Path, probe_child) -> None:
        from lh_harness.disk_retention import cleanup_run_scratch
        from lh_harness.supervisor.service import RunSupervisor

        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        supervisor = RunSupervisor(runs_root, workspace_root=tmp_path / "ws")
        supervisor.scratch_root = scratch_root
        supervisor.scratch_config = self._live_config()

        created = _launch(supervisor, "runliveenv")
        scratch_dir = Path(str(_read_owner(runs_root, created["id"])["scratch_dir"]))
        assert scratch_dir.is_dir()

        report = cleanup_run_scratch(
            created["id"], runs_root=runs_root, scratch_root=scratch_root, config=self._live_config()
        )
        assert report.state == "kept_live"
        assert scratch_dir.is_dir()

    def test_terminal_run_scratch_dir_is_removed(self, tmp_path: Path, probe_child) -> None:
        from lh_harness.disk_retention import cleanup_run_scratch
        from lh_harness.supervisor.service import RunSupervisor

        runs_root = tmp_path / "runs"
        scratch_root = tmp_path / "scratch"
        supervisor = RunSupervisor(runs_root, workspace_root=tmp_path / "ws")
        supervisor.scratch_root = scratch_root
        supervisor.scratch_config = self._live_config()

        created = _launch(supervisor, "rundoneenv")
        scratch_dir = Path(str(_read_owner(runs_root, created["id"])["scratch_dir"]))
        assert scratch_dir.is_dir()

        # The run reaches a terminal lifecycle (what the poller would observe).
        (runs_root / created["id"] / "control").mkdir(parents=True, exist_ok=True)
        status_path = runs_root / created["id"] / "control" / "status.json"
        status = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
        status_path.write_text(
            json.dumps(
                {**status, "run_id": created["id"], "status": "completed", "alive": False, "finished_at": time.time() - 10 * HOUR}
            ),
            encoding="utf-8",
        )

        report = cleanup_run_scratch(
            created["id"], runs_root=runs_root, scratch_root=scratch_root, config=self._live_config()
        )
        assert report.state == "removed"
        assert not scratch_dir.exists()
        # The run's own records are untouched; only its scratch dir is gone.
        assert (runs_root / created["id"] / "control" / "owner.json").exists()


# ============================================================ default root
class TestDefaultRoot:
    def test_unset_scratch_root_lands_under_the_work_root_not_tmp(
        self, work_root_outside_tmp: Path, probe_child, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No ``scratch_root`` and no ``LH_HARNESS_SCRATCH_ROOT``: the dir is under the harness work root.

        The harness work root is the directory that holds ``runs`` (the CLI's
        default layout is ``./.lh-harness/runs``, so ``runs_root.parent`` IS
        the work root).  With nothing configured the launcher must default to
        a scratch root under it — never the system temp dir, never ``/tmp``.
        """
        from lh_harness.supervisor.service import RunSupervisor

        monkeypatch.delenv("LH_HARNESS_SCRATCH_ROOT", raising=False)
        tmp_path = work_root_outside_tmp
        work_root = tmp_path / "lh-harness"
        runs_root = work_root / "runs"
        supervisor = RunSupervisor(runs_root, workspace_root=tmp_path / "ws")
        assert supervisor.scratch_root is None  # nothing configured anywhere

        created = _launch(supervisor, "rundefault")

        scratch_dir = Path(str(_read_owner(runs_root, created["id"])["scratch_dir"]))
        system_tmp = _system_tmp()
        assert scratch_dir.is_dir()
        assert scratch_dir.name == created["id"]
        assert scratch_dir != Path("/tmp") and scratch_dir != system_tmp
        assert Path("/tmp") not in scratch_dir.parents
        assert system_tmp not in scratch_dir.parents, f"default scratch dir {scratch_dir} is under the system temp dir"
        assert work_root in scratch_dir.parents, f"default scratch dir {scratch_dir} is not under the work root {work_root}"
        assert _mode(scratch_dir) == 0o700

    def test_tmp_as_scratch_root_is_never_used_as_is(self, work_root_outside_tmp: Path, probe_child) -> None:
        """A ``scratch_root`` of exactly ``/tmp`` must not become the run dir's parent as-is."""
        from lh_harness.supervisor.service import RunSupervisor

        tmp_path = work_root_outside_tmp
        runs_root = tmp_path / "runs"
        supervisor = RunSupervisor(runs_root, workspace_root=tmp_path / "ws")
        supervisor.scratch_root = "/tmp"

        try:
            created = _launch(supervisor, "runtmp0")
        except ValueError:
            # Validation error is an acceptable outcome: the launcher refused /tmp.
            return
        owner = _read_owner(runs_root, created["id"])
        scratch_dir = Path(str(owner["scratch_dir"]))
        assert scratch_dir.is_dir()
        assert scratch_dir.parent != Path("/tmp"), "run dir was created directly under /tmp"
        assert Path("/tmp") not in scratch_dir.parents, "run dir lands under /tmp"
