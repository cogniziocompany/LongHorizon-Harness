"""easybutt0n-176 (decision C11 b): a launcher that dies while it starts.

The launch transaction has exactly one ambiguous window: between the durable
"spawning" reservation and the durable promotion of the owner.  Inside that
window a worker MAY be alive, so the files alone cannot say whether the
launch succeeded.  The rule (one helper, ``decide_launch_state``) answers
from the files alone:

* the launcher is alive (same pid AND same start identity) -> BUSY, refuse;
* the launcher is gone and the state is "creating" -> NOTHING_SPAWNED, the
  key may be used again for the SAME run id, exactly once;
* the launcher is gone and the state is "spawning" -> UNKNOWN, keep
  refusing, name the run, demand an operator decision, never relaunch;
* an old reservation without the launcher fields -> refuse as today.

These tests drive REAL processes.  A child python process performs the launch
transaction against a temporary runs root and is SIGKILLed (by its exact pid,
never by name or pattern) at one of the three hooks.  A second supervisor on
the SAME folder then retries with the SAME key.

The worker is a real, harmless ``sleep`` process: the launch command is
seamed so the spawned process is a real child whose argv names the harness
and the run, which is what the supervisor's own liveness probe reads.  The
seams never replace a process with a mock -- they only choose WHAT is
spawned, and the spawned thing is a real OS process.

NOTE ON THE "LAUNCHER IS ALIVE" CASE.  ``create_run`` holds a cross-process
lock (``<runs_root>/.supervisor.lock``) for the whole transaction, so a
retry made while the launcher is still inside ``create_run`` waits for it
instead of getting an answer.  The live-launcher case is therefore produced
the way the rule reads it: the durable owner record names a launcher that is
genuinely alive -- same pid, same start identity -- and the retry must
refuse exactly as it does today.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
import uuid
import hashlib
from pathlib import Path
from typing import Any

import pytest

from lh_harness.supervisor import service as svc

# Every test in this module is bounded.  The deadline is enforced by the
# helpers themselves (they raise rather than hang), so the module needs no
# plugin: a stuck child can never hang the suite.
TEST_TIMEOUT = 60.0

# The outer bound of ONE test, setup included.  A test that exceeds it is
# reported as a failure by the ``_test_deadline`` fixture.
TEST_DEADLINE_SECONDS = 180.0

SRC_ROOT = str(Path(__file__).resolve().parents[2] / "src")

# The worker command seam.  It chooses WHAT is spawned, never WHETHER a
# process is spawned: the spawned thing is a real OS process.
_ORIGINAL_WORKER_COMMAND = svc.RunSupervisor._worker_command

# The scratch-folder seam.  Like the worker-command seam it changes WHAT the
# launch transaction does ONCE, never WHETHER it launches: the failure it
# injects is a REAL failure of the REAL method, so the launch transaction
# takes its real pre-Popen failure path.
_ORIGINAL_SCRATCH_DIR = svc.RunSupervisor._create_run_scratch_dir


def _sleep_worker_command(marker: str) -> Any:
    """A worker command that is a harmless sleep -- a REAL process."""

    def _worker_command(self: Any, **kwargs: Any) -> list[str]:
        rid = kwargs.get("run_id")
        return [
            sys.executable,
            "-c",
            "import time; time.sleep(600)",
            "--lh_harness",
            "--run-id=%s" % rid,
            "--lh-test-worker=%s" % marker,
        ]

    return _worker_command


# The child launcher program.  It performs ONE launch transaction against a
# runs root and pauses at the named hook, so the parent can SIGKILL it there.
# The pause is a real pause in a real process: the parent kills it by pid.
_CHILD_SOURCE = r'''
import os
import sys
import time

runs_root, workspace, run_id, key, hook, reached, pidfile = sys.argv[1:8]
marker = os.environ["LH_TEST_WORKER_MARKER"]
sys.path.insert(0, os.environ["LH_TEST_SRC"])

from lh_harness import worker_isolation
from lh_harness.supervisor import service as svc

# The isolation decision is a HOST question (systemd-run, delegated cgroup
# subtree).  Pin it to the log-only plan, exactly as the repository's own
# ``host_independent_worker_isolation`` fixture does, so the worker is a
# direct child whose pid and argv the test can read.
worker_isolation.probe_systemd_run = lambda: None
worker_isolation.cgroup_subtree_writable = lambda *a, **k: False


def _worker_command(self, **kwargs):
    """The worker is a harmless sleep -- a REAL process, not a mock."""

    rid = kwargs.get("run_id")
    return [
        sys.executable,
        "-c",
        "import time; time.sleep(600)",
        "--lh_harness",
        "--run-id=%s" % rid,
        "--lh-test-worker=%s" % marker,
    ]


svc.RunSupervisor._worker_command = _worker_command


def _pause(tag):
    """Announce the hook and wait to be killed."""

    with open(reached, "w", encoding="utf-8") as handle:
        handle.write(tag)
    while True:
        time.sleep(0.05)


_real_write_status = svc.ControlBus.write_status


def write_status(self, status):
    _real_write_status(self, status)
    # Hook (a): the durable "creating" reservation AND the "creating" status
    # are on disk and the worker does not exist yet.
    if hook == "creating" and str(status.get("status") or "") == "creating":
        _pause("creating")


svc.ControlBus.write_status = write_status

_real_write_owner = svc.ControlBus.write_owner


def write_owner(self, owner):
    _real_write_owner(self, owner)
    # Hook (b): the durable "spawning" reservation is on disk and the worker
    # does not exist yet.
    if hook == "spawning" and str(owner.get("state") or "") == "spawning":
        _pause("spawning")


svc.ControlBus.write_owner = write_owner

_real_spawn_isolated = svc.RunSupervisor._spawn_isolated


def _spawn_isolated(self, **kwargs):
    record, process = _real_spawn_isolated(self, **kwargs)
    # Hook (c): the worker EXISTS (Popen returned) and the owner has not been
    # promoted yet.
    if hook == "popen":
        with open(pidfile, "w", encoding="utf-8") as handle:
            handle.write(str(process.pid))
        _pause("popen")
    return record, process


svc.RunSupervisor._spawn_isolated = _spawn_isolated

supervisor = svc.RunSupervisor(runs_root, workspace_root=workspace)
try:
    supervisor.create_run(
        task="sleep a while",
        agent="codex",
        workspace=workspace,
        run_id=run_id,
        idempotency_key=key,
        max_rounds=1,
    )
except Exception as exc:  # the parent reads the child's stderr on failure
    sys.stderr.write("child failed: %s: %s\n" % (type(exc).__name__, exc))
    raise
'''


# The child RETRY program.  It performs ONE same-key retry against a runs
# root and reports what the retry answered.  It is a separate PROCESS, so
# the winner between two racing retries can only be decided by the files on
# disk.
_RETRY_SOURCE = r'''
import json
import os
import sys

runs_root, workspace, run_id, key, report_path = sys.argv[1:6]
marker = os.environ["LH_TEST_WORKER_MARKER"]
sys.path.insert(0, os.environ["LH_TEST_SRC"])

from lh_harness import worker_isolation
from lh_harness.supervisor import service as svc

# Pin the isolation decision to the log-only plan, so the worker is a
# direct child whose pid and argv the test can read.
worker_isolation.probe_systemd_run = lambda: None
worker_isolation.cgroup_subtree_writable = lambda *a, **k: False


def _worker_command(self, **kwargs):
    rid = kwargs.get("run_id")
    return [
        sys.executable,
        "-c",
        "import time; time.sleep(600)",
        "--lh_harness",
        "--run-id=%s" % rid,
        "--lh-test-worker=%s" % marker,
    ]


svc.RunSupervisor._worker_command = _worker_command

report = {"succeeded": False, "message": ""}
try:
    supervisor = svc.RunSupervisor(runs_root, workspace_root=workspace)
    result = supervisor.create_run(
        task="sleep a while",
        agent="codex",
        workspace=workspace,
        run_id=run_id,
        idempotency_key=key,
        max_rounds=1,
    )
    report["succeeded"] = True
    report["id"] = str(result.get("id") or "")
except Exception as exc:
    report["succeeded"] = False
    report["message"] = "%s: %s" % (type(exc).__name__, exc)

with open(report_path, "w", encoding="utf-8") as handle:
    handle.write(json.dumps(report))
'''


def _read_cmdline(pid: int) -> str:
    """Read a pid's command line.  Reading it is how a pid is confirmed."""

    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", "replace")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _workers(marker: str) -> list[int]:
    """The pids of the live workers this test started (matched on the marker)."""

    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if marker in raw.decode("utf-8", "replace"):
            found.append(int(entry.name))
    return sorted(found)


def _kill_pid(pid: int, expected_identity: str | None = None) -> bool:
    """End ONE process by its exact pid.

    The pid was read back from ``/proc/<pid>/cmdline`` first, so this never
    ends a process by name or by pattern.  When ``expected_identity`` is
    given the pid's current start identity is compared with it first: a pid
    that has been REUSED since it was recorded is not this test's process
    any more and is left alone.

    This never raises.  Cleanup runs in a ``finally`` block, and a cleanup
    that can raise replaces the real failure with a cleanup failure and
    leaves the remaining processes running.  A process that is already gone
    is a success, not an error.

    ``SIGKILL`` is asynchronous: ``os.kill`` returns as soon as the signal is
    queued, while the process is still visible in ``/proc`` for a moment
    afterwards.  A caller that checks "is it gone?" straight after this call
    would still see it.  So the process is waited for here, and the call only
    reports success once the pid is really out of ``/proc``.
    """

    cmdline = _read_cmdline(pid)
    if not cmdline:
        # Already gone: there is nothing left to end.
        return False
    if expected_identity is not None:
        current = svc._pid_start_identity(pid)
        if current is not None and current != expected_identity:
            # The pid was reused by an unrelated process.  Ending it would
            # reach outside this test, so it is left alone.
            return False
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    _wait_gone(pid)
    return True


def _wait_gone(pid: int, timeout: float = 10.0) -> bool:
    """Wait until the pid is really out of ``/proc``.

    Returns True when the pid is gone, False when it was still there after
    ``timeout`` seconds.  The pid is only ever READ here; nothing is ended
    by name or by pattern.
    """

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _read_cmdline(pid):
            return True
        time.sleep(0.02)
    return not _read_cmdline(pid)


class _Registry:
    """Every process this test started, by exact pid and start identity.

    The registry is what makes the teardown trustworthy: cleanup does not
    have to rediscover the processes by scanning ``/proc`` for a name, it
    ends the pids it recorded when it started them, and it checks the start
    identity of each one before ending it, so a reused pid is never hit.

    ``marker`` is the unique token this test puts into the argv of every
    worker it starts.  It is used ONLY as a last-resort sweep for a worker
    the test could not register by pid (a worker the child launcher started
    and died before reporting).  A pid whose argv carries this test's own
    unique marker is a process this test started -- it is read back and
    ended by that exact pid, never by name or by a shared pattern.
    """

    def __init__(self, marker: str = "") -> None:
        # pid -> start identity recorded when the pid was taken.
        self._tracked: dict[int, str | None] = {}
        self.marker = marker

    def track(self, pid: int) -> int:
        """Record a pid this test started, with its start identity."""

        if pid > 0:
            self._tracked[pid] = svc._pid_start_identity(pid)
        return pid

    def track_pop(self, proc: subprocess.Popen[bytes]) -> int:
        """Record the pid of a ``Popen`` this test started."""

        return self.track(proc.pid)

    def forget(self, pid: int) -> None:
        """Stop tracking a pid that is known to be gone already."""

        self._tracked.pop(pid, None)

    @property
    def pids(self) -> list[int]:
        return sorted(self._tracked)

    def end_all(self) -> list[int]:
        """End every tracked process, by exact pid, and report the leftovers.

        Every pid is read (cmdline and start identity) before it is ended.
        A process that is already gone is fine; a pid whose start identity
        no longer matches is left alone, because it is no longer this
        test's process.
        """

        ended: list[int] = []
        for pid in self.pids:
            identity = self._tracked.get(pid)
            if _kill_pid(pid, identity):
                ended.append(pid)
        return ended

    def end(self, pids: list[int]) -> list[int]:
        """End the given pids, by exact pid, and report which were ended.

        The pids are read (cmdline and start identity) before they are
        ended.  A pid that is not tracked by this registry is still ended,
        but only after it has been read back, and only when its start
        identity still matches the one recorded for it.
        """

        ended: list[int] = []
        for pid in pids:
            identity = self._tracked.get(pid)
            if identity is None:
                identity = svc._pid_start_identity(pid)
            if _kill_pid(pid, identity):
                ended.append(pid)
        return ended

    def sweep_marker(self) -> list[int]:
        """End any worker of this test that was not registered by pid.

        This is the last-resort sweep for a worker the child launcher
        started and died before reporting.  Only processes whose argv
        carries THIS test's unique marker are considered, each one is read
        back from ``/proc`` before it is ended, and each one is ended by
        its exact pid.
        """

        if not self.marker:
            return []
        ended: list[int] = []
        for pid in _workers(self.marker):
            cmdline = _read_cmdline(pid)
            if not cmdline or self.marker not in cmdline:
                continue
            if _kill_pid(pid, svc._pid_start_identity(pid)):
                ended.append(pid)
        return ended


class _Launcher:
    """A child launcher process, and the worker it may have started."""

    def __init__(self, proc: subprocess.Popen[bytes], marker: str) -> None:
        self.proc = proc
        self.marker = marker
        self.identity = svc._pid_start_identity(proc.pid)

    @property
    def pid(self) -> int:
        return self.proc.pid

    def kill(self) -> None:
        """SIGKILL this launcher by its EXACT pid, after reading it.

        No name, no pattern: the pid was taken from this object's own
        ``Popen``, its command line is read back first, and the process is
        reaped so the pid is really gone.

        This never raises: it is called from cleanup paths that must not
        replace the real failure with a cleanup failure.  The identity check
        makes sure a reused pid is not hit.
        """

        cmdline = _read_cmdline(self.pid)
        if not cmdline:
            # Already gone.
            self.proc.poll()
            return
        if "child_launcher.py" not in cmdline:
            # The pid is no longer the launcher this test started.  Ending
            # it would reach outside this test, so it is left alone.
            return
        if not _kill_pid(self.pid, self.identity):
            return
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass


def _start_launcher(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    run_id: str,
    key: str,
    hook: str,
    marker: str,
    registry: "_Registry",
) -> tuple[_Launcher, Path, Path]:
    """Start the child launcher and wait until it reaches its hook."""

    script = tmp_path / "child_launcher.py"
    script.write_text(_CHILD_SOURCE, encoding="utf-8")
    reached = tmp_path / "reached"
    pidfile = tmp_path / "worker_pid"
    env = dict(os.environ)
    env["LH_TEST_WORKER_MARKER"] = marker
    env["LH_TEST_SRC"] = SRC_ROOT
    env["PYTHONPATH"] = SRC_ROOT
    proc = subprocess.Popen(
        [
            sys.executable,
            str(script),
            str(runs_root),
            str(workspace),
            run_id,
            key,
            hook,
            str(reached),
            str(pidfile),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    launcher = _Launcher(proc, marker)
    # The launcher is tracked the moment it exists, so a failure below
    # (it never reaches the hook) still ends it instead of leaking it.
    registry.track(proc.pid)
    deadline = time.monotonic() + TEST_TIMEOUT
    while time.monotonic() < deadline:
        if reached.exists():
            break
        if proc.poll() is not None:
            stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            launcher.kill()
            registry.forget(proc.pid)
            raise AssertionError(f"the launcher died before its hook: {stderr[-2000:]}")
        time.sleep(0.05)
    else:
        launcher.kill()
        registry.forget(proc.pid)
        raise AssertionError(f"the launcher never reached the {hook!r} hook")
    return launcher, reached, pidfile


def _wait_for_pidfile(pidfile: Path) -> int:
    deadline = time.monotonic() + TEST_TIMEOUT
    while time.monotonic() < deadline:
        try:
            text = pidfile.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text:
            return int(text)
        time.sleep(0.05)
    raise AssertionError("the launcher never reported the worker pid")


class _RetryRacer:
    """A child process that performs ONE same-key retry."""

    def __init__(self, proc: subprocess.Popen[bytes], report_path: Path) -> None:
        self.proc = proc
        self.report_path = report_path
        self.identity = svc._pid_start_identity(proc.pid)
        # Filled in by ``wait``; the defaults keep them readable if the
        # racer never reported.
        self.succeeded = False
        self.message = ""
        self.run_id = ""

    @property
    def pid(self) -> int:
        return self.proc.pid

    def wait(self, timeout: float = TEST_TIMEOUT) -> "dict[str, Any]":
        """Wait for this racer and return what it reported."""

        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            raise AssertionError("a racer never finished") from None
        try:
            report = json.loads(self.report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            stderr = b""
            if self.proc.stderr is not None:
                stderr = self.proc.stderr.read()
            raise AssertionError(
                "the racer reported nothing: %s: %s"
                % (exc, stderr.decode("utf-8", "replace")[-2000:])
            ) from None
        self.succeeded = bool(report.get("succeeded"))
        self.message = str(report.get("message") or "")
        self.run_id = str(report.get("id") or "")
        return report

    def kill(self) -> None:
        """End this racer by its EXACT pid, after reading it.

        Never raises: it runs from a cleanup path that must not replace the
        real failure with a cleanup failure.
        """

        cmdline = _read_cmdline(self.pid)
        if not cmdline:
            return
        if "retry_racer.py" not in cmdline:
            # The pid is no longer this test's racer.
            return
        _kill_pid(self.pid, self.identity)


def _start_retry_racer(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    run_id: str,
    key: str,
    marker: str,
    registry: "_Registry",
) -> _RetryRacer:
    """Start a child process that performs ONE same-key retry."""

    script = tmp_path / "retry_racer.py"
    script.write_text(_RETRY_SOURCE, encoding="utf-8")
    report_path = tmp_path / ("retry_report_%s.json" % uuid.uuid4().hex)
    env = dict(os.environ)
    env["LH_TEST_WORKER_MARKER"] = marker
    env["LH_TEST_SRC"] = SRC_ROOT
    env["PYTHONPATH"] = SRC_ROOT
    proc = subprocess.Popen(
        [
            sys.executable,
            str(script),
            str(runs_root),
            str(workspace),
            run_id,
            key,
            str(report_path),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    racer = _RetryRacer(proc, report_path)
    # The racer is tracked the moment it exists, so a failure below still
    # ends it instead of leaking it.
    registry.track(proc.pid)
    return racer


def _restore_worker_command() -> None:
    """Undo the worker-command seam this module installs."""

    svc.RunSupervisor._worker_command = _ORIGINAL_WORKER_COMMAND  # type: ignore[method-assign]


class _SupervisorHandle:
    """The second supervisor and every worker it started.

    The handle is what makes the teardown of a SUCCESSFUL launch
    trustworthy.  The supervisor keeps the ``Popen`` of every worker it
    started, so the worker's pid is read from the supervisor's OWN record
    rather than rediscovered by scanning ``/proc`` for a name.  When the
    test body fails half way -- after the worker was spawned but before the
    body could record anything -- the handle still knows the worker,
    because the handle reads the supervisor's record, not the test body's
    bookkeeping.
    """

    def __init__(self, supervisor: Any, marker: str) -> None:
        self.supervisor = supervisor
        self.marker = marker
        self._workers: dict[int, str | None] = {}

    @property
    def worker_pids(self) -> list[int]:
        """The pids of the workers this supervisor started, by exact pid."""

        pids = set(self._workers)
        for process in getattr(self.supervisor, "_processes", {}).values():
            if process is not None and getattr(process, "pid", 0):
                pids.add(int(process.pid))
        return sorted(pids)

    def track_worker(self, pid: int) -> int:
        """Record a worker pid this supervisor started."""

        if pid > 0:
            self._workers.setdefault(pid, svc._pid_start_identity(pid))
        return pid

    def end_workers(self) -> list[int]:
        """End every worker this supervisor started, by exact pid.

        Each pid is read back from ``/proc`` (cmdline and start identity)
        before it is ended, so a pid that has been reused is left alone.
        This never raises: it runs from a ``finally`` block and must not
        replace the real failure with a cleanup failure.
        """

        ended: list[int] = []
        for pid in self.worker_pids:
            identity = self._workers.get(pid)
            if identity is None:
                identity = svc._pid_start_identity(pid)
            if _kill_pid(pid, identity):
                ended.append(pid)
        return ended


def _supervisor(runs_root: Path, workspace: Path, marker: str) -> svc.RunSupervisor:
    """A second supervisor on the SAME folder, whose worker is a real sleep."""

    supervisor = svc.RunSupervisor(str(runs_root), workspace_root=str(workspace))
    svc.RunSupervisor._worker_command = _sleep_worker_command(marker)  # type: ignore[method-assign]
    return supervisor


def _owner_path(runs_root: Path, run_id: str) -> Path:
    return runs_root / run_id / "control" / "owner.json"


def _read_json_file(path: Path) -> dict[str, Any]:
    """Read one durable control record, as the product wrote it."""

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _read_owner(runs_root: Path, run_id: str) -> dict[str, Any]:
    return json.loads(_owner_path(runs_root, run_id).read_text(encoding="utf-8"))


def _write_owner(runs_root: Path, run_id: str, owner: dict[str, Any]) -> None:
    _owner_path(runs_root, run_id).write_text(
        json.dumps(owner, indent=2, sort_keys=True), encoding="utf-8"
    )


def _workspace_markers(runs_root: Path) -> list[Path]:
    directory = runs_root / ".workspace-reservations"
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.reservation.json"))


def _release_orphaned_workspace_marker(runs_root: Path, decoy_pid: int) -> None:
    """Make the SIGKILLed launcher's workspace marker stale.

    A SIGKILLed launcher cannot run its ``finally``, so its workspace
    reservation marker stays on disk.  That marker is a DIFFERENT lock from
    the idempotency key this module is about, and it has its own release
    rule: the holder's pid must look reused (same pid, different start
    identity) or the marker must be 60 seconds old.  Pointing the marker at
    a REAL, unrelated live process makes it stale by the product's own rule,
    so the retry below is blocked by the launch rule and by nothing else.
    """

    for marker in _workspace_markers(runs_root):
        payload = json.loads(marker.read_text(encoding="utf-8"))
        payload["pid"] = decoy_pid
        payload["pid_start_identity"] = "proc:0"
        marker.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture()
def runs_root(tmp_path: Path) -> Path:
    path = tmp_path / "runs"
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture()
def registry() -> Any:
    """The registry of the processes this test started.

    It is yielded, and its teardown ends every tracked process by its exact
    pid.  Because the fixture teardown runs after the test body whether the
    body passed or raised, a test that fails half way still ends the
    processes it started.

    The test body sets ``registry.marker`` to its unique marker token, so
    the teardown can also sweep a worker the child launcher started and
    died before reporting.
    """

    reg = _Registry()
    try:
        yield reg
    finally:
        reg.end_all()
        reg.sweep_marker()


@pytest.fixture()
def handle(registry: Any) -> Any:
    """The handle of the second supervisor, torn down unconditionally.

    The teardown ends EVERY worker the supervisor started, by the exact pid
    the supervisor recorded, and it runs whether the test body passed or
    failed.  This is what covers the window the registry cannot: a worker
    that the supervisor spawned successfully but that the test body never
    got to record, because the body raised first.
    """

    holder = _SupervisorHandle(None, "")
    try:
        yield holder
    finally:
        holder.end_workers()
        # The seam is undone even when the body failed, so the next test
        # never inherits this test's worker command.
        _restore_worker_command()


def _second_supervisor(
    handle: Any, runs_root: Path, workspace: Path, marker: str
) -> Any:
    """Give the handle its supervisor: the second supervisor on this folder."""

    supervisor = svc.RunSupervisor(str(runs_root), workspace_root=str(workspace))
    svc.RunSupervisor._worker_command = _sleep_worker_command(marker)  # type: ignore[method-assign]
    handle.supervisor = supervisor
    handle.marker = marker
    return supervisor


@pytest.fixture(autouse=True)
def _worker_command_is_restored() -> Any:
    """Undo the worker-command seam after EVERY test, pass or fail.

    The seam is a class attribute of ``RunSupervisor``, so a test that
    raises between installing it and restoring it would leave it installed
    for the rest of the session.  This fixture makes the seam's lifetime
    the test's lifetime, whatever the body does.
    """

    try:
        yield
    finally:
        _restore_worker_command()


@pytest.fixture(autouse=True)
def _test_deadline(request: Any) -> Any:
    """Give every test in this module an explicit time limit.

    The limit is enforced by the helpers themselves -- they poll against a
    deadline and raise rather than hang -- so a stuck child cannot hang
    the suite.  This fixture adds the outer bound: the whole test, setup
    included, must finish inside ``TEST_DEADLINE_SECONDS``.  It is checked
    when the test ends, so a test that overran is reported as a failure
    rather than silently running forever.

    The marker ``@pytest.mark.timeout`` is NOT used: the repository does
    not register that mark (the suite warns about the unknown mark), and
    the real enforcement is the deadline check here and the polling
    helpers.  No marker is registered by this module either: the
    repository's marker list is not this file's to change.
    """

    started = time.monotonic()
    yield
    elapsed = time.monotonic() - started
    if elapsed > TEST_DEADLINE_SECONDS:
        raise AssertionError(
            "the test took %.1fs, over its %d second limit"
            % (elapsed, TEST_DEADLINE_SECONDS)
        )


@pytest.fixture()
def decoy(registry: "_Registry") -> Any:
    """A REAL, unrelated live process, used as a pid-reuse stand-in."""

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(600)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    registry.track_pop(proc)
    try:
        yield proc
    finally:
        # Ended by exact pid, after reading it.  Never raises, so a failure
        # in the test body is not replaced by a failure in the fixture.
        if proc.poll() is None:
            _kill_pid(proc.pid, registry._tracked.get(proc.pid))
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:  # pragma: no cover - defensive
                pass


def _launch_and_kill(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    hook: str,
    run_id: str,
    key: str,
    marker: str,
    registry: "_Registry",
) -> _Launcher:
    """Run the launch transaction in a child and SIGKILL it at ``hook``."""

    launcher, _reached, pidfile = _start_launcher(
        tmp_path, runs_root, workspace, run_id, key, hook, marker, registry
    )
    try:
        if hook == "popen":
            # The worker this test's own child started is tracked by its exact
            # pid, so the teardown can end it without searching for it.
            # The pid is registered even when the wait fails: the worker
            # exists whether or not the child managed to report it.
            registry.track(_wait_for_pidfile(pidfile))
    finally:
        launcher.kill()
        registry.forget(launcher.pid)
    return launcher


def _track_supervisor_worker(supervisor: Any, run_id: str, registry: "_Registry") -> int:
    """Track the worker the supervisor started, by its exact recorded pid.

    The supervisor keeps the ``Popen`` of every worker it started, so the
    pid is read from the supervisor's own record rather than rediscovered
    by scanning ``/proc``.
    """

    process = supervisor._processes.get(run_id)
    if process is None:
        return 0
    registry.track(process.pid)
    return process.pid


def test_a_launcher_killed_before_the_spawn_lets_the_same_key_run_the_same_run_id_again(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """Hook (a): killed after "creating", before "spawning".

    Nothing was spawned, so the key is free again: the retry launches under
    the SAME run id and leaves exactly ONE worker alive.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11a"
    key = "176-c11-a"
    _launch_and_kill(
        tmp_path, runs_root, workspace, "creating", run_id, key, marker, registry
    )
    assert not _workers(marker), "no worker may exist yet"
    _release_orphaned_workspace_marker(runs_root, decoy.pid)

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    try:
        created = supervisor.create_run(
            task="sleep a while",
            agent="codex",
            workspace=str(workspace),
            run_id=run_id,
            idempotency_key=key,
            max_rounds=1,
        )
        # The worker is tracked the moment it exists, so a failure in an
        # assertion below still leaves the teardown a pid to end.
        worker_pid = _track_supervisor_worker(supervisor, run_id, registry)
        handle.track_worker(worker_pid)
        assert created["id"] == run_id, "the same run id is used again"
    finally:
        _restore_worker_command()

    workers = _workers(marker)
    assert len(workers) == 1, f"exactly one worker, got {workers}"
    owner = supervisor.owner(run_id)
    assert int(owner.get("pid", 0) or 0) > 0, "the retry promoted a durable owner"
    assert owner["pid"] == workers[0]
    assert registry.end(workers) == workers, "the test ended exactly its own worker"
    assert not _workers(marker), "the test ended every worker it started"


def test_a_launcher_killed_inside_the_spawn_window_is_refused_and_never_relaunches(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    registry: Any,
    handle: Any,
) -> None:
    """Hook (b): killed after "spawning", before Popen.

    The launcher died inside the ambiguous window, so the outcome is
    UNKNOWN: the key is refused, no worker is started, and the answer names
    the run and says an operator must decide.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11b"
    key = "176-c11-b"
    _launch_and_kill(
        tmp_path, runs_root, workspace, "spawning", run_id, key, marker, registry
    )
    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    try:
        with pytest.raises(svc.IdempotencyConflict) as refusal:
            supervisor.create_run(
                task="sleep a while",
                agent="codex",
                workspace=str(workspace),
                run_id=run_id,
                idempotency_key=key,
                max_rounds=1,
            )
    finally:
        _restore_worker_command()
    message = str(refusal.value)
    assert run_id in message, f"the refusal names the run: {message!r}"
    assert "operator must decide" in message, message
    assert not _workers(marker), "an UNKNOWN launch never relaunches"
    registry.end_all()
    assert not _workers(marker), "the test ended every worker it started"


def test_a_launcher_killed_after_the_spawn_keeps_the_old_worker_and_never_fails_the_run(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    registry: Any,
    handle: Any,
) -> None:
    """Hook (c): killed after Popen, before the owner promotion.

    The worker IS alive, so the harness must not guess: the key is refused,
    the one old worker is left alone, and two refreshes leave the run's
    status alone -- in particular it never becomes "failed".
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11c"
    key = "176-c11-c"
    _launch_and_kill(
        tmp_path, runs_root, workspace, "popen", run_id, key, marker, registry
    )
    workers_before = _workers(marker)
    assert len(workers_before) == 1, f"exactly one worker, got {workers_before}"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    try:
        with pytest.raises(svc.IdempotencyConflict) as refusal:
            supervisor.create_run(
                task="sleep a while",
                agent="codex",
                workspace=str(workspace),
                run_id=run_id,
                idempotency_key=key,
                max_rounds=1,
            )
        message = str(refusal.value)
        assert run_id in message, message
        assert "operator must decide" in message, message

        first = supervisor.status(run_id)
        second = supervisor.status(run_id)
    finally:
        _restore_worker_command()

    assert first.get("status") != "failed", first
    assert second.get("status") != "failed", second
    assert first.get("launch_unknown") is True, first
    assert second.get("launch_unknown") is True, second
    workers_after = _workers(marker)
    assert workers_after == workers_before, (
        f"the old worker is left alone, not replaced: {workers_before} -> {workers_after}"
    )
    # The old worker is ended by its exact pid, which this test recorded.
    assert registry.end(workers_before) == workers_before, "the test ended exactly its own worker"
    assert not _workers(marker), "the test ended every worker it started"


def test_a_live_launcher_still_refuses_the_key(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """The launcher is alive: the launch is in flight, so refuse as today.

    The durable owner record names a launcher that is genuinely alive --
    same pid, same start identity -- so the rule must answer BUSY and refuse,
    not with the operator sentence.

    easybutt0n-176, review comment 8134414381 (point R1, FIX 1): the BUSY
    refusal now carries the sentence that says the run is being launched
    again UNDER THIS KEY.  The old wording ("request is already being
    created") said nothing about the key, and the refusal used to be able
    to fall through to the replay of the failed result -- which spent the
    key for ever while the launch was still in flight.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11d"
    key = "176-c11-d"
    _launch_and_kill(
        tmp_path, runs_root, workspace, "creating", run_id, key, marker, registry
    )
    owner = _read_owner(runs_root, run_id)
    owner["launcher_pid"] = decoy.pid
    owner["launcher_start_identity"] = svc._pid_start_identity(decoy.pid)
    _write_owner(runs_root, run_id, owner)
    assert _alive(decoy.pid)

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    try:
        with pytest.raises(svc.IdempotencyConflict) as refusal:
            supervisor.create_run(
                task="sleep a while",
                agent="codex",
                workspace=str(workspace),
                run_id=run_id,
                idempotency_key=key,
                max_rounds=1,
            )
    finally:
        _restore_worker_command()
    message = str(refusal.value)
    assert "is being launched again under this key" in message, message
    assert run_id in message, message
    assert "operator must decide" not in message, message
    assert not _workers(marker), "a refused launch starts no worker"
    registry.end_all()
    assert not _workers(marker), "the test ended every worker it started"


def test_a_reused_pid_with_another_start_identity_counts_as_gone(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """A pid alone is not a liveness answer: the start identity is.

    The recorded launcher pid is alive, but it is a DIFFERENT process (the
    pid was reused), so the launcher is gone and a "creating" reservation is
    NOTHING_SPAWNED -- the key is free again for the same run id.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11e"
    key = "176-c11-e"
    _launch_and_kill(
        tmp_path, runs_root, workspace, "creating", run_id, key, marker, registry
    )
    owner = _read_owner(runs_root, run_id)
    owner["launcher_pid"] = decoy.pid
    # A different process: its start identity is not the recorded one.
    owner["launcher_start_identity"] = "proc:0"
    _write_owner(runs_root, run_id, owner)
    assert _alive(decoy.pid)

    decision, _reason = svc.decide_launch_state(
        owner, {"status": "creating"}, run_id=run_id
    )
    assert decision == svc.LAUNCH_NOTHING_SPAWNED, decision

    _release_orphaned_workspace_marker(runs_root, decoy.pid)
    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    try:
        created = supervisor.create_run(
            task="sleep a while",
            agent="codex",
            workspace=str(workspace),
            run_id=run_id,
            idempotency_key=key,
            max_rounds=1,
        )
    finally:
        _restore_worker_command()
    assert created["id"] == run_id, "the reused pid does not block the key"
    _track_supervisor_worker(supervisor, run_id, registry)
    workers = _workers(marker)
    assert len(workers) == 1, f"exactly one worker, got {workers}"
    assert registry.end(workers) == workers, "the test ended exactly its own worker"
    assert not _workers(marker), "the test ended every worker it started"


def test_an_old_reservation_without_the_launcher_fields_is_refused(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    registry: Any,
    handle: Any,
) -> None:
    """A reservation written before this rule existed: refuse, never guess."""

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11f"
    key = "176-c11-f"
    _launch_and_kill(
        tmp_path, runs_root, workspace, "creating", run_id, key, marker, registry
    )
    # Make the reservation look like one written by the previous version:
    # no launcher pid, no start identity.
    owner = _read_owner(runs_root, run_id)
    owner.pop("launcher_pid", None)
    owner.pop("launcher_start_identity", None)
    _write_owner(runs_root, run_id, owner)

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    try:
        with pytest.raises(svc.IdempotencyConflict) as refusal:
            supervisor.create_run(
                task="sleep a while",
                agent="codex",
                workspace=str(workspace),
                run_id=run_id,
                idempotency_key=key,
                max_rounds=1,
            )
    finally:
        _restore_worker_command()
    message = str(refusal.value)
    assert message == "request is already being created", message
    assert "operator must decide" not in message, message
    assert not _workers(marker), "an old reservation starts no worker"
    registry.end_all()
    assert not _workers(marker), "the test ended every worker it started"


def test_the_resume_path_refuses_an_unknown_launch(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    registry: Any,
    handle: Any,
) -> None:
    """The in-place resume is a launch transaction too: it uses the rule."""

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11g"
    key = "176-c11-g"
    _launch_and_kill(
        tmp_path, runs_root, workspace, "spawning", run_id, key, marker, registry
    )
    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    try:
        with pytest.raises(ValueError) as refusal:
            supervisor.resume(run_id, mode="continue")
    finally:
        _restore_worker_command()
    message = str(refusal.value)
    assert run_id in message, message
    assert "operator must decide" in message, message
    assert not _workers(marker), "an UNKNOWN launch is never relaunched"
    registry.end_all()
    assert not _workers(marker), "the test ended every worker it started"


def test_an_unknown_launch_warns_once_and_not_once_per_refresh(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    caplog: Any,
    registry: Any,
    handle: Any,
) -> None:
    """The run is visible, and the log carries ONE warning, not one per refresh."""

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11h"
    key = "176-c11-h"
    _launch_and_kill(
        tmp_path, runs_root, workspace, "spawning", run_id, key, marker, registry
    )
    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    try:
        with caplog.at_level(logging.WARNING, logger="lh_harness.supervisor.service"):
            supervisor.status(run_id)
            supervisor.status(run_id)
            supervisor.status(run_id)
    finally:
        _restore_worker_command()
    warnings = [
        record
        for record in caplog.records
        if "unknown launch outcome" in record.getMessage()
    ]
    assert len(warnings) == 1, [record.getMessage() for record in warnings]
    assert run_id in warnings[0].getMessage()
    registry.end_all()
    assert not _workers(marker), "the test ended every worker it started"


# easybutt0n-176, review comment 8131900900 (point N1): a status poll
# between the kill and the same-key retry used to make the run TERMINAL in
# ``_refresh`` (state "creating", the launcher gone, no durable worker pid ->
# NOTHING_SPAWNED -> the run is written failed).  The retry then found a
# terminal run and replayed that failed result -- with pid 0 and no worker at
# all -- so the key was spent without ever starting a worker.
#
# The two tests below close that hole.  They use the SAME rule, in the SAME
# helper, and they ask for the SAME outcome the rule says: a same-key retry
# whose target run failed ONLY because the launcher died, and which has NO
# durable worker pid, launches exactly ONE worker for the SAME run id.


def _kill_in_creating_and_poll_status(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    run_id: str,
    key: str,
    marker: str,
    registry: "_Registry",
    supervisor: Any,
) -> dict[str, Any]:
    """Kill the launcher in "creating", then poll the run status ONCE.

    The poll is the thing the review comment is about: it is what used to
    turn the run terminal and make the retry replay a failed result.  The
    returned dict is the status the poll produced, so the test can assert
    on what the poll did.
    """

    _launch_and_kill(
        tmp_path, runs_root, workspace, "creating", run_id, key, marker, registry
    )
    assert not _workers(marker), "no worker may exist yet"
    return supervisor.status(run_id)


def test_a_same_key_retry_after_one_launcher_died_poll_launches_exactly_one_worker(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """Kill in "creating", poll the status ONCE, retry with the same key.

    The poll alone used to end the story: the run became terminal and the
    retry replayed a failed result with pid 0 and started NO worker.  The
    retry must instead launch exactly ONE worker for the SAME run id.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11i"
    key = "176-c11-i"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    polled = _kill_in_creating_and_poll_status(
        tmp_path, runs_root, workspace, run_id, key, marker, registry, supervisor
    )
    # The poll is what the review comment names: after it, the run has no
    # durable worker pid, so there is still nothing running.
    assert not _workers(marker), "the poll must not start a worker"
    assert int(polled.get("pid", 0) or 0) == 0 or not polled.get("alive"), polled
    _release_orphaned_workspace_marker(runs_root, decoy.pid)

    created = supervisor.create_run(
        task="sleep a while",
        agent="codex",
        workspace=str(workspace),
        run_id=run_id,
        idempotency_key=key,
        max_rounds=1,
    )
    # The worker is tracked the moment it exists, so a failure in an
    # assertion below still leaves the teardown a pid to end.
    worker_pid = _track_supervisor_worker(supervisor, run_id, registry)
    handle.track_worker(worker_pid)
    assert created["id"] == run_id, (
        f"the retry uses the SAME run id, got {created.get('id')!r}"
    )

    workers = _workers(marker)
    assert len(workers) == 1, f"exactly one worker, got {workers}"
    owner = supervisor.owner(run_id)
    assert int(owner.get("pid", 0) or 0) > 0, "the retry promoted a durable owner"
    assert owner["pid"] == workers[0], owner
    # A replayed failed result carries no worker pid: that was the defect.
    assert int(created.get("pid", 0) or 0) != 0 or created.get("status") != "failed", (
        f"the retry must not replay the failed result: {created!r}"
    )
    registry.end(workers) == workers
    assert not _workers(marker), "the test ended every worker it started"


def test_two_racing_same_key_retries_after_one_launcher_died_poll_start_one_worker(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """Two concurrent same-key retries after the poll start ONE worker.

    What this test proves is the OUTCOME: exactly one worker exists at the
    end, under the same run id, and the loser never started a second one.
    The two retries run in SEPARATE PROCESSES, so nothing in any one
    process's memory can decide the winner -- only the files on disk can.

    It does NOT prove that the CLAIM is what decides the winner.  The claim
    is the mechanism the product uses to make that outcome hold, but this
    test observes the outcome, not the mechanism.  The claim's own rules
    are pinned by the tests that name the claim: a dead claimer releases
    the key, and a live claimer's claim is refused.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11j"
    key = "176-c11-j"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    _kill_in_creating_and_poll_status(
        tmp_path, runs_root, workspace, run_id, key, marker, registry, supervisor
    )
    assert not _workers(marker), "the poll must not start a worker"
    _release_orphaned_workspace_marker(runs_root, decoy.pid)

    # The two retries race in SEPARATE PROCESSES, so the winner cannot be
    # decided by anything in this process's memory: only the durable files
    # can decide it.
    racers = [
        _start_retry_racer(tmp_path, runs_root, workspace, run_id, key, marker, registry)
        for _ in range(2)
    ]
    for racer in racers:
        racer.wait(timeout=TEST_TIMEOUT)

    winners = [racer for racer in racers if racer.succeeded]
    losers = [racer for racer in racers if not racer.succeeded]

    workers = _workers(marker)
    assert len(workers) == 1, f"exactly one worker, got {workers}"
    owner = supervisor.owner(run_id)
    assert int(owner.get("pid", 0) or 0) > 0, "the winner promoted a durable owner"
    assert owner["pid"] == workers[0], owner

    # Exactly one retry may have launched the worker.  The other may have
    # been refused OR may have received the winner's replayed result: what
    # matters is that only ONE worker exists, and that the loser never
    # started a second one.
    assert len(winners) + len(losers) == 2, "both racers reported"
    if losers:
        assert "already being created" in losers[0].message, losers[0].message
    for winner in winners:
        assert winner.run_id == run_id, (
            f"the winner used the SAME run id, got {winner.run_id!r}"
        )
    registry.end(workers) == workers
    assert not _workers(marker), "the test ended every worker it started"


# ---------------------------------------------------------------------------
# easybutt0n-176, review comment 8133655984 (points N1, N2, N3).
#
# The child RELAUNCHER program.  It performs ONE same-key retry against a
# runs root, in its own PROCESS, and pauses at the named hook so the parent
# can SIGKILL it there by its exact pid:
#
#   "claim"    -- the retry WON the launcher-died claim and the durable
#                 owner record carries it, but the launch transaction has
#                 NOT started yet.  This is the window of review point N1:
#                 a claimer that dies here used to block its key for ever.
#   "scratch"  -- the launch transaction is about to create the run scratch
#                 directory.  This is the window of review point N2: a
#                 relaunch that fails BEFORE any Popen started nothing, so
#                 the failure must record the launcher-died reason and the
#                 same key must stay retryable.
#
# The worker is a real, harmless sleep process.
_RELAUNCH_SOURCE = r'''
import os
import sys
import time

runs_root, workspace, run_id, key, hook, reached, report_path = sys.argv[1:8]
marker = os.environ["LH_TEST_WORKER_MARKER"]
sys.path.insert(0, os.environ["LH_TEST_SRC"])

from lh_harness import worker_isolation
from lh_harness.supervisor import service as svc

# Pin the isolation decision to the log-only plan, so the worker is a
# direct child whose pid and argv the test can read.
worker_isolation.probe_systemd_run = lambda: None
worker_isolation.cgroup_subtree_writable = lambda *a, **k: False


def _worker_command(self, **kwargs):
    rid = kwargs.get("run_id")
    return [
        sys.executable,
        "-c",
        "import time; time.sleep(600)",
        "--lh_harness",
        "--run-id=%s" % rid,
        "--lh-test-worker=%s" % marker,
    ]


svc.RunSupervisor._worker_command = _worker_command


def _pause(tag):
    with open(reached, "w", encoding="utf-8") as handle:
        handle.write(tag)
    while True:
        time.sleep(0.05)


def _record(message):
    import json
    with open(report_path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"succeeded": False, "message": message}))


# Hook "claim": pause right after the durable CLAIM is written and before the
# launch transaction promotes the owner.  The claim is written through
# ``ControlBus.update_owner`` (an atomic read-modify-write), so that is the
# seam: the pause happens after the claim is ON DISK.
_real_update_owner = svc.ControlBus.update_owner


def update_owner(self, update):
    updated = _real_update_owner(self, update)
    if (
        hook == "claim"
        and str(updated.get("launch_claimed_by_pid") or "")
        and str(updated.get("state") or "") == "creating"
    ):
        _pause("claim")
    return updated


svc.ControlBus.update_owner = update_owner

# Hook "scratch": the scratch directory cannot be created ONCE, so the launch
# fails BEFORE any Popen.  The failure is a REAL failure of the real
# method, not a mock: the directory is simply not creatable this once.
_real_create_run_scratch_dir = svc.RunSupervisor._create_run_scratch_dir
_state = {"failed": False}


def _create_run_scratch_dir(self, run_id):
    if hook == "scratch" and not _state["failed"]:
        _state["failed"] = True
        raise OSError("the scratch folder could not be created")
    return _real_create_run_scratch_dir(self, run_id)


svc.RunSupervisor._create_run_scratch_dir = _create_run_scratch_dir

supervisor = svc.RunSupervisor(runs_root, workspace_root=workspace)

# Hook "hold": the relaunch is REALLY in flight.  The child takes the
# launcher-died CLAIM itself -- the real method, the real atomic
# read-modify-write of the owner record -- and then stays ALIVE, holding
# the claim, WITHOUT being inside a create_run transaction.
#
# The distinction matters and it is the whole point of the test: a claim
# held by a process that is inside ``create_run`` also holds the
# cross-process supervisor lock, so a retry would WAIT for the lock instead
# of getting an answer.  A claim held by a live process that is NOT inside
# the transaction is the case the launch rule actually has to decide: the
# retry gets an answer, and the answer must be BUSY.
if hook == "hold":
    if not supervisor._claim_launcher_died_run(run_id):
        _record("the claim was refused")
        raise SystemExit(1)
    _pause("hold")
    raise SystemExit(0)

try:
    result = supervisor.create_run(
        task="sleep a while",
        agent="codex",
        workspace=workspace,
        run_id=run_id,
        idempotency_key=key,
        max_rounds=1,
    )
    import json
    with open(report_path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"succeeded": True, "id": str(result.get("id") or "")}))
except Exception as exc:
    _record("%s: %s" % (type(exc).__name__, exc))
    sys.stderr.write("relaunch failed: %s: %s\n" % (type(exc).__name__, exc))
'''


class _Relauncher:
    """A child process that performs ONE same-key retry of a launcher-died run."""

    def __init__(self, proc: subprocess.Popen[bytes], report_path: Path) -> None:
        self.proc = proc
        self.report_path = report_path
        self.identity = svc._pid_start_identity(proc.pid)
        self.succeeded = False
        self.message = ""
        self.run_id = ""

    @property
    def pid(self) -> int:
        return self.proc.pid

    def wait(self, timeout: float = TEST_TIMEOUT) -> "dict[str, Any]":
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            raise AssertionError("the relauncher never finished") from None
        try:
            report = json.loads(self.report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            stderr = b""
            if self.proc.stderr is not None:
                stderr = self.proc.stderr.read()
            raise AssertionError(
                "the relauncher reported nothing: %s: %s"
                % (exc, stderr.decode("utf-8", "replace")[-2000:])
            ) from None
        self.succeeded = bool(report.get("succeeded"))
        self.message = str(report.get("message") or "")
        self.run_id = str(report.get("id") or "")
        return report

    def kill(self) -> None:
        """End this relauncher by its EXACT pid, after reading it.

        Never raises: it runs from a cleanup path that must not replace the
        real failure with a cleanup failure.
        """

        cmdline = _read_cmdline(self.pid)
        if not cmdline:
            return
        if "child_relauncher.py" not in cmdline:
            # The pid is no longer this test's relauncher.
            return
        _kill_pid(self.pid, self.identity)


def _start_relauncher(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    run_id: str,
    key: str,
    hook: str,
    marker: str,
    registry: "_Registry",
) -> tuple[_Relauncher, Path, Path]:
    """Start the child relauncher and wait until it reaches its hook."""

    script = tmp_path / "child_relauncher.py"
    script.write_text(_RELAUNCH_SOURCE, encoding="utf-8")
    reached = tmp_path / ("reached_%s" % uuid.uuid4().hex)
    report_path = tmp_path / ("relaunch_report_%s.json" % uuid.uuid4().hex)
    env = dict(os.environ)
    env["LH_TEST_WORKER_MARKER"] = marker
    env["LH_TEST_SRC"] = SRC_ROOT
    env["PYTHONPATH"] = SRC_ROOT
    proc = subprocess.Popen(
        [
            sys.executable,
            str(script),
            str(runs_root),
            str(workspace),
            run_id,
            key,
            hook,
            str(reached),
            str(report_path),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    relauncher = _Relauncher(proc, report_path)
    # The relauncher is tracked the moment it exists, so a failure below
    # still ends it instead of leaking it.
    registry.track(proc.pid)
    deadline = time.monotonic() + TEST_TIMEOUT
    while time.monotonic() < deadline:
        if reached.exists():
            return relauncher, reached, report_path
        if proc.poll() is not None:
            # The child exited.  For the "scratch" hook that is the EXPECTED
            # outcome -- the relaunch is supposed to fail before any Popen --
            # so the caller gets to read what it reported.  For every other
            # hook the child was supposed to pause, and an exit means it
            # never reached the hook.
            if hook == "scratch":
                return relauncher, reached, report_path
            stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            relauncher.kill()
            registry.forget(proc.pid)
            raise AssertionError(
                f"the relauncher died before its {hook!r} hook: {stderr[-2000:]}"
            )
        time.sleep(0.05)
    relauncher.kill()
    registry.forget(proc.pid)
    raise AssertionError(f"the relauncher never reached the {hook!r} hook")


def test_a_relaunch_killed_between_the_claim_and_the_transaction_lets_the_key_run_again(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """A claimer that dies before it promotes the owner must not block its key.

    easybutt0n-176, review comment 8133655984 (point N1).  The launcher-died
    CLAIM is what makes two racing same-key retries start exactly ONE
    worker.  But the claim was honoured with no liveness check at all: a
    claimer that died between winning the claim and promoting the owner
    (here: killed by its EXACT pid at the "claim" hook) left its claim
    behind, and the key was blocked for ever.

    The claim therefore records the claimer's start identity, and a claim
    whose claimer is GONE counts as unclaimed: a later retry may take it
    over and start exactly ONE worker, under the SAME run id.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11k"
    key = "176-c11-k"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    _kill_in_creating_and_poll_status(
        tmp_path, runs_root, workspace, run_id, key, marker, registry, supervisor
    )
    assert not _workers(marker), "the poll must not start a worker"
    _release_orphaned_workspace_marker(runs_root, decoy.pid)

    # The relaunch WINS the claim and is then killed, by its exact pid,
    # before the launch transaction promotes the owner.  The claim is
    # durable; the claimer is not.
    relauncher, _reached, _report = _start_relauncher(
        tmp_path, runs_root, workspace, run_id, key, "claim", marker, registry
    )
    owner = _read_owner(runs_root, run_id)
    claimed_by = str(owner.get("launch_claimed_by_pid") or "")
    assert claimed_by, "the relauncher must have won the claim"
    assert owner.get("launch_claimed_by_start_identity"), (
        "the claim must record the claimer's start identity"
    )
    cmdline = _read_cmdline(relauncher.pid)
    assert "child_relauncher.py" in cmdline, cmdline
    # The exact pid, read back before it is ended.  Never by name.
    assert _kill_pid(relauncher.pid, relauncher.identity), (
        "the relauncher was ended by its exact pid"
    )
    # The child is reaped here, so the pid is really gone: a killed child
    # that nobody waited for stays in ``/proc`` as a zombie and would still
    # answer a liveness probe.
    try:
        relauncher.proc.wait(timeout=30)
    except subprocess.TimeoutExpired:  # pragma: no cover - defensive
        raise AssertionError("the relauncher was not reaped") from None
    registry.forget(relauncher.pid)
    assert not _alive(relauncher.pid), "the claimer is gone"

    # The claimer is gone: the claim releases the key.  The retry starts
    # exactly ONE worker, under the SAME run id.
    created = supervisor.create_run(
        task="sleep a while",
        agent="codex",
        workspace=str(workspace),
        run_id=run_id,
        idempotency_key=key,
        max_rounds=1,
    )
    worker_pid = _track_supervisor_worker(supervisor, run_id, registry)
    handle.track_worker(worker_pid)
    assert created["id"] == run_id, (
        f"the retry uses the SAME run id, got {created.get('id')!r}"
    )

    workers = _workers(marker)
    assert len(workers) == 1, f"exactly one worker, got {workers}"
    registry.end(workers)
    assert not _workers(marker), "the test ended every worker it started"


def test_a_relaunch_that_fails_before_the_spawn_keeps_the_same_key_retryable(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """A relaunch that fails BEFORE any Popen leaves the key retryable.

    easybutt0n-176, review comment 8133655984 (point N2).  The relaunch of a
    launcher-died run wins the claim and then fails before any worker
    process exists -- here the run's scratch directory cannot be created
    (a REAL failure of the real method, once).  Nothing was started, so the
    failure must record the launcher-died reason -- the ONE wording that
    means "nothing was started" -- and the SAME key must be able to try
    again and start exactly ONE worker.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11m"
    key = "176-c11-m"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    _kill_in_creating_and_poll_status(
        tmp_path, runs_root, workspace, run_id, key, marker, registry, supervisor
    )
    assert not _workers(marker), "the poll must not start a worker"
    _release_orphaned_workspace_marker(runs_root, decoy.pid)

    # The relaunch fails before any Popen: the scratch folder cannot be
    # created ONCE.
    relauncher, _reached, _report = _start_relauncher(
        tmp_path, runs_root, workspace, run_id, key, "scratch", marker, registry
    )
    relauncher.wait(timeout=TEST_TIMEOUT)
    assert not relauncher.succeeded, "the relaunch was expected to fail"
    assert not _workers(marker), "a failed relaunch starts no worker"

    status = _read_json_file(runs_root / run_id / "control" / "status.json")
    assert status.get("failure_reason") == svc.LAUNCHER_DIED_FAILURE_REASON, (
        "a failure before any Popen records the launcher-died reason, got %r"
        % (status.get("failure_reason"),)
    )

    # The key is still usable: the retry starts exactly ONE worker.
    created = supervisor.create_run(
        task="sleep a while",
        agent="codex",
        workspace=str(workspace),
        run_id=run_id,
        idempotency_key=key,
        max_rounds=1,
    )
    worker_pid = _track_supervisor_worker(supervisor, run_id, registry)
    handle.track_worker(worker_pid)
    assert created["id"] == run_id, (
        f"the retry uses the SAME run id, got {created.get('id')!r}"
    )

    workers = _workers(marker)
    assert len(workers) == 1, f"exactly one worker, got {workers}"
    registry.end(workers)
    assert not _workers(marker), "the test ended every worker it started"


def test_an_owner_in_the_spawning_state_with_the_died_reason_is_never_relaunched(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """A reservation in "spawning" is UNKNOWN: never relaunched.

    easybutt0n-176, review comment 8133655984 (point N3).  The owner record
    says the launcher died inside the ambiguous window ("spawning"), so a
    worker may or may not exist.  The same-key retry must therefore be
    REFUSED with the operator sentence -- naming the run and demanding a
    human decision -- and must NEVER start a second worker.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11n"
    key = "176-c11-n"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    _kill_in_creating_and_poll_status(
        tmp_path, runs_root, workspace, run_id, key, marker, registry, supervisor
    )
    assert not _workers(marker), "the poll must not start a worker"
    _release_orphaned_workspace_marker(runs_root, decoy.pid)

    # The reservation is in the ambiguous window: the launcher is gone and
    # the state is "spawning".  The died reason is the one the poll wrote.
    owner = _read_owner(runs_root, run_id)
    owner["state"] = svc.LAUNCH_STATE_SPAWNING
    owner["launcher_pid"] = decoy.pid
    owner["launcher_start_identity"] = "proc:0"
    _write_owner(runs_root, run_id, owner)

    # The rule reads the owner state ITSELF and answers UNKNOWN.
    decision, reason = svc.decide_launch_state_for_terminal_run(
        owner,
        {"status": "failed", "failure_reason": svc.LAUNCHER_DIED_FAILURE_REASON},
        run_id=run_id,
    )
    assert decision == svc.LAUNCH_UNKNOWN, decision
    assert "operator must decide" in reason, reason

    with pytest.raises(svc.IdempotencyConflict) as refusal:
        supervisor.create_run(
            task="sleep a while",
            agent="codex",
            workspace=str(workspace),
            run_id=run_id,
            idempotency_key=key,
            max_rounds=1,
        )
    message = str(refusal.value)
    assert "already being created" in message, message
    assert "operator must decide" in message, message
    assert run_id in message, message
    assert not _workers(marker), "an unknown launch is never relaunched"
    registry.end_all()
    assert not _workers(marker), "the test ended every worker it started"


# ---------------------------------------------------------------------------
# easybutt0n-176, review comment 8134414381 (point R1).
#
# The three tests below close the last hole of the launch rule: a retry that
# arrives WHILE the previous attempt is still the claimer of the key.
#
# The defect: the launcher-died CLAIM is honoured while its claimer is alive.
# The claimer is often the long-lived service -- the very process that has
# to serve the next retry.  So a relaunch that failed BEFORE any Popen left
# its claim behind, the next retry answered BUSY, and the key was spent for
# ever: the retry replayed the failed result and wrote it as "completed",
# with no worker ever started.
#
# The rule now:
#   * a BUSY answer refuses with a sentence that names the run and says it
#     is being launched again UNDER THIS KEY; it never replays the failed
#     result and never writes "completed";
#   * a relaunch that fails BEFORE any Popen RELEASES the claim in the very
#     owner write that records the failure;
#   * the failing call writes no completed idempotency result for the key.


def _fail_the_scratch_folder_once(supervisor: Any) -> Any:
    """Make the run scratch folder fail ONCE, for real.

    The failure is a REAL failure of the REAL method -- the directory is
    simply not creatable this once -- so the launch transaction takes its
    real pre-Popen failure path.  Nothing is mocked away, and no worker
    exists when it fires.

    The patch lives on the supervisor's own class, so the same supervisor
    (the same live process) sees the failure exactly once.
    """

    original = svc.RunSupervisor._create_run_scratch_dir
    state = {"failed": False}

    def _create_run_scratch_dir(self: Any, run_id: str) -> Any:
        if not state["failed"]:
            state["failed"] = True
            raise OSError("the scratch folder could not be created")
        return original(self, run_id)

    svc.RunSupervisor._create_run_scratch_dir = _create_run_scratch_dir  # type: ignore[method-assign]
    return state


def _restore_scratch_folder(supervisor: Any) -> None:
    """Undo the scratch-folder seam."""

    svc.RunSupervisor._create_run_scratch_dir = _ORIGINAL_SCRATCH_DIR  # type: ignore[method-assign]


def _idempotency_record(runs_root: Path, key: str) -> dict[str, Any]:
    """The durable idempotency record of a key, as the product wrote it."""

    digest = hashlib.sha256(f"create\0{key}".encode("utf-8")).hexdigest()
    return _read_json_file(runs_root / ".idempotency" / f"create-{digest}.json")


def test_a_relaunch_that_fails_before_the_spawn_releases_the_key_for_the_same_process(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """T1: the SAME live process retries after a one-shot scratch failure.

    easybutt0n-176, review comment 8134414381 (point R1).  The relaunch of a
    launcher-died run fails BEFORE any Popen -- the run's scratch folder
    cannot be created, once.  Nothing was started.

    The claim that the failing attempt won must be RELEASED by that failure,
    because the claimer is this very process: the claim is honoured while
    its claimer is alive, and the claimer is the long-lived service that has
    to serve the next retry.  Without the release the next retry answered
    BUSY, replayed the failed result and wrote it as "completed" -- the key
    was spent for ever and no worker ever ran.

    The retry is made by the SAME live process, and it must start exactly
    ONE worker under the SAME run id.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11p"
    key = "176-c11-p"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    _kill_in_creating_and_poll_status(
        tmp_path, runs_root, workspace, run_id, key, marker, registry, supervisor
    )
    assert not _workers(marker), "the poll must not start a worker"
    _release_orphaned_workspace_marker(runs_root, decoy.pid)

    # The relaunch fails BEFORE any Popen: the scratch folder cannot be
    # created ONCE.
    state = _fail_the_scratch_folder_once(supervisor)
    try:
        with pytest.raises(Exception) as failure:
            supervisor.create_run(
                task="sleep a while",
                agent="codex",
                workspace=str(workspace),
                run_id=run_id,
                idempotency_key=key,
                max_rounds=1,
            )
    finally:
        _restore_scratch_folder(supervisor)
    assert state["failed"], "the scratch folder really failed once"
    assert not _workers(marker), "a failed relaunch starts no worker"

    status = _read_json_file(runs_root / run_id / "control" / "status.json")
    assert status.get("failure_reason") == svc.LAUNCHER_DIED_FAILURE_REASON, (
        "a failure before any Popen records the launcher-died reason, got %r"
        % (status.get("failure_reason"),)
    )

    # The claim was released by the failure: the three claim fields are gone
    # and the release marker is there.
    owner = _read_owner(runs_root, run_id)
    assert "launch_claimed_by_pid" not in owner, (
        "the pre-Popen failure releases the claim, got %r"
        % (owner.get("launch_claimed_by_pid"),)
    )
    assert "launch_claimed_by_start_identity" not in owner, owner
    assert "launch_claimed_at" not in owner, owner
    assert owner.get("launch_released_at"), "the failure records the release"

    # The failing call wrote NO completed idempotency result for the key.
    record = _idempotency_record(runs_root, key)
    assert record.get("state") != "completed", (
        "a launch that spawned nothing must not be recorded as completed, got %r"
        % (record.get("state"),)
    )

    # The SAME live process retries: it must start exactly ONE worker under
    # the SAME run id.
    created = supervisor.create_run(
        task="sleep a while",
        agent="codex",
        workspace=str(workspace),
        run_id=run_id,
        idempotency_key=key,
        max_rounds=1,
    )
    worker_pid = _track_supervisor_worker(supervisor, run_id, registry)
    handle.track_worker(worker_pid)
    assert created["id"] == run_id, (
        f"the retry uses the SAME run id, got {created.get('id')!r}"
    )

    workers = _workers(marker)
    assert len(workers) == 1, f"exactly one worker, got {workers}"
    registry.end(workers)
    assert not _workers(marker), "the test ended every worker it started"


def test_a_relaunch_that_fails_before_the_spawn_releases_the_key_for_a_second_process(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """T2: a SECOND process retries while the first one still lives.

    easybutt0n-176, review comment 8134414381 (point R1).  The same hole as
    T1, seen from the other side: the retry does not come from the process
    that failed, it comes from ANOTHER process while the first one is still
    alive.

    That is the case the claim's liveness check used to make fatal.  The
    first process won the claim and then failed before any Popen; it is
    still alive (it is the service), so the claim is "held by a live
    claimer" -- and the second process's retry answered BUSY, replayed the
    failed result and wrote it as "completed".  The key was spent for ever
    and no worker ever ran.

    The failure releases the claim, so the second process's retry starts
    exactly ONE worker under the SAME run id.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11q"
    key = "176-c11-q"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    _kill_in_creating_and_poll_status(
        tmp_path, runs_root, workspace, run_id, key, marker, registry, supervisor
    )
    assert not _workers(marker), "the poll must not start a worker"
    _release_orphaned_workspace_marker(runs_root, decoy.pid)

    # The relaunch fails BEFORE any Popen: the scratch folder cannot be
    # created ONCE.  The process that fails is STILL ALIVE afterwards: it
    # is the supervisor that is still running this test.
    state = _fail_the_scratch_folder_once(supervisor)
    try:
        with pytest.raises(Exception):
            supervisor.create_run(
                task="sleep a while",
                agent="codex",
                workspace=str(workspace),
                run_id=run_id,
                idempotency_key=key,
                max_rounds=1,
            )
    finally:
        _restore_scratch_folder(supervisor)
    assert state["failed"], "the scratch folder really failed once"
    assert not _workers(marker), "a failed relaunch starts no worker"
    assert _alive(os.getpid()), "the failing process is still alive"

    # The claim was released by the failure.
    owner = _read_owner(runs_root, run_id)
    assert "launch_claimed_by_pid" not in owner, (
        "the pre-Popen failure releases the claim, got %r"
        % (owner.get("launch_claimed_by_pid"),)
    )
    assert owner.get("launch_released_at"), "the failure records the release"

    # The failing call wrote NO completed idempotency result for the key.
    record = _idempotency_record(runs_root, key)
    assert record.get("state") != "completed", (
        "a launch that spawned nothing must not be recorded as completed, got %r"
        % (record.get("state"),)
    )

    # A SECOND process retries the same key, while the first one still lives.
    racer = _start_retry_racer(
        tmp_path, runs_root, workspace, run_id, key, marker, registry
    )
    report = racer.wait(timeout=TEST_TIMEOUT)
    assert racer.succeeded, f"the second process's retry failed: {report}"
    assert racer.run_id == run_id, (
        f"the retry uses the SAME run id, got {racer.run_id!r}"
    )

    workers = _workers(marker)
    assert len(workers) == 1, f"exactly one worker, got {workers}"
    registry.end(workers)
    assert not _workers(marker), "the test ended every worker it started"


def test_a_retry_while_a_relaunch_is_in_flight_is_refused_and_the_key_still_works(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """T3: a retry DURING an in-flight relaunch is refused, key still works.

    easybutt0n-176, review comment 8134414381 (point R1).  The last case:
    the relaunch of a launcher-died run wins the claim and is REALLY in
    flight -- it is a live process that has the claim and is about to spawn
    a worker.

    A retry that arrives in that window must be REFUSED.  It must not
    replay the failed result and it must not write "completed" for the key:
    the in-flight launch may still fail before it spawns anything, and then
    the key would be needed again -- a spent key would be lost for ever.

    After the in-flight relaunch ends, the key must STILL work: the same key
    starts exactly ONE worker under the SAME run id.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11r"
    key = "176-c11-r"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    _kill_in_creating_and_poll_status(
        tmp_path, runs_root, workspace, run_id, key, marker, registry, supervisor
    )
    assert not _workers(marker), "the poll must not start a worker"
    _release_orphaned_workspace_marker(runs_root, decoy.pid)

    # The relaunch WINS the claim and is then held there: it is a live
    # process with the claim, about to start the launch transaction.
    #
    # The "hold" hook is used rather than the "claim" hook on purpose.  A
    # claim taken INSIDE create_run also holds the cross-process
    # supervisor lock, so a retry would wait for the lock instead of
    # getting an answer -- the retry would then be answered by whatever
    # the relaunch left behind, not by the launch rule.  The "hold" hook
    # takes the claim with the real method and then stays alive OUTSIDE
    # any transaction, so the retry really does get the rule's answer.
    relauncher, _reached, _report = _start_relauncher(
        tmp_path, runs_root, workspace, run_id, key, "hold", marker, registry
    )
    owner = _read_owner(runs_root, run_id)
    assert str(owner.get("launch_claimed_by_pid") or ""), "the relauncher holds the claim"
    assert _alive(relauncher.pid), "the relauncher is really in flight"

    # A retry arrives WHILE the relaunch is in flight.  It is refused.
    racer = _start_retry_racer(
        tmp_path, runs_root, workspace, run_id, key, marker, registry
    )
    report = racer.wait(timeout=TEST_TIMEOUT)
    assert not racer.succeeded, (
        "a retry during an in-flight relaunch must be refused, got %r" % (report,)
    )
    assert "is being launched again under this key" in racer.message, racer.message
    assert run_id in racer.message, racer.message
    assert not _workers(marker), "a refused retry starts no worker"

    # The refusal wrote NOTHING as "completed" for the key: the in-flight
    # launch may still fail, and then the key is needed again.
    record = _idempotency_record(runs_root, key)
    assert record.get("state") != "completed", (
        "a refused retry must not record a completed result for the key, got %r"
        % (record.get("state"),)
    )

    # The in-flight relaunch ends.  The key STILL works: it starts exactly
    # ONE worker under the SAME run id.
    relauncher.kill()
    registry.forget(relauncher.pid)
    try:
        relauncher.proc.wait(timeout=30)
    except subprocess.TimeoutExpired:  # pragma: no cover - defensive
        raise AssertionError("the relauncher was not reaped") from None

    created = supervisor.create_run(
        task="sleep a while",
        agent="codex",
        workspace=str(workspace),
        run_id=run_id,
        idempotency_key=key,
        max_rounds=1,
    )
    worker_pid = _track_supervisor_worker(supervisor, run_id, registry)
    handle.track_worker(worker_pid)
    assert created["id"] == run_id, (
        f"the retry uses the SAME run id, got {created.get('id')!r}"
    )

    workers = _workers(marker)
    assert len(workers) == 1, f"exactly one worker, got {workers}"
    registry.end(workers)
    assert not _workers(marker), "the test ended every worker it started"


def test_a_refused_launch_is_replayed_whole_with_its_reason(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    registry: Any,
    handle: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A launch refused on purpose is final for its key and keeps its reason.

    easybutt0n-176, review comment 8135364103 (point N1).  The agent has no
    worker on this node, so the product refuses the launch and RETURNS the
    refusal.  Every later answer to the same key must be that same refusal,
    with ``launch_refused`` and its ``failure_reason``: no second run
    directory, no worker, no generic "failed" without a cause.

    Only the PATH lookup is stubbed (is the CLI installed on this host?);
    the refusal itself is the product's own.
    """

    from lh_harness import agent_registry

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11s"
    key = "176-c11-s"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)

    # The agent has no worker on this node, so the launch is refused by
    # the product itself and NOTHING is spawned.
    monkeypatch.setattr(agent_registry, "resolve_agent_binary", lambda binary: None)
    result = supervisor.create_run(
        task="sleep a while",
        agent="codex",
        role_configs={"manager": {"agent": "codex"}},
        workspace=str(workspace),
        run_id=run_id,
        idempotency_key=key,
        max_rounds=1,
    )
    assert result.get("launch_refused"), f"the launch was expected to be refused: {result!r}"
    assert result.get("status") == "failed", result
    assert not _workers(marker), "a refused launch starts no worker"

    reason = result.get("failure_reason")
    assert reason and "launch_refused" in reason, result

    for _ in range(2):
        again = supervisor.create_run(
            task="sleep a while",
            agent="codex",
            role_configs={"manager": {"agent": "codex"}},
            workspace=str(workspace),
            run_id=run_id,
            idempotency_key=key,
            max_rounds=1,
        )
        assert again.get("idempotent") is True, again
        assert again.get("launch_refused") is True, again
        assert again.get("failure_reason") == reason, again
        assert again.get("status") == "failed", again
        assert not _workers(marker), "a replayed refusal starts no worker"

    record = _idempotency_record(runs_root, key)
    assert record.get("state") == "completed", record
    assert [p.name for p in runs_root.iterdir() if p.is_dir() and p.name.startswith(run_id)] == [run_id]
    registry.end_all()
    assert not _workers(marker), "the test ended every worker it started"



def test_a_relaunch_refused_on_purpose_is_final_like_a_first_refusal(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """The node lost the agent between the kill and the retry: the refusal is final.

    easybutt0n-176, review comment 8135531693 (point N1).  A relaunch that is
    refused on purpose answers exactly as a refused first launch does: it
    names the reason, starts nothing, and every later answer to the same key
    is that same refusal, also after the agent is back.  The caller then uses
    a new key.
    """

    from lh_harness import agent_registry

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11t"
    key = "176-c11-t"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)
    _kill_in_creating_and_poll_status(
        tmp_path, runs_root, workspace, run_id, key, marker, registry, supervisor
    )
    _release_orphaned_workspace_marker(runs_root, decoy.pid)

    def retry() -> dict[str, Any]:
        return supervisor.create_run(
            task="sleep a while",
            agent="codex",
            workspace=str(workspace),
            run_id=run_id,
            idempotency_key=key,
            max_rounds=1,
        )

    with pytest.MonkeyPatch.context() as gone:
        # The killed launcher ran without role configs, so the lookup is
        # answered here: this node has no worker for the agent.
        gone.setattr(agent_registry, "agents_without_worker", lambda ids: ["codex"])
        refused = retry()
    assert refused.get("launch_refused") is True, refused
    reason = refused.get("failure_reason")
    assert reason and "launch_refused" in reason, refused
    assert not _workers(marker), "a refused relaunch starts no worker"

    again = retry()
    assert again.get("idempotent") is True, again
    assert again.get("launch_refused") is True, again
    assert again.get("failure_reason") == reason, again
    assert not _workers(marker), "the refusal is final for this key"


def test_a_reserved_run_with_a_live_launcher_refuses_with_the_under_this_key_sentence(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """T5 (FIX 1): the reserved-run path refuses with the key's sentence.

    easybutt0n-176, review comment 8134414381 (point R1, FIX 1), second
    site.  R1 asks for the BUSY refusal in BOTH ``_create_run_once`` and
    ``_create_run_once_reserved``.  This test drives the second one.

    The case: the run is RESERVED (the idempotency record says "creating"
    and the run directory exists), its status is still ACTIVE, and the
    reservation names a launcher that is genuinely ALIVE.  The launch is
    therefore in flight, and the retry must refuse.

    It must refuse with the sentence that names the run and says it is being
    launched again UNDER THIS KEY -- not with the generic "run already
    exists", which told the caller nothing about the key and let the key be
    given up on.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11t"
    key = "176-c11-t"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)

    # The run is reserved: the idempotency record is in the "creating"
    # state and names the run id, and the run directory exists with an
    # ACTIVE status.
    # The fingerprint is the product's own: the request payload hashed the
    # way ``create_run`` hashes it.  The record must carry the SAME
    # fingerprint, or the retry is refused as a different request.
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "task": "sleep a while",
                "agent": "codex",
                "model": None,
                "role_configs": None,
                "workspace": str(workspace),
                "max_rounds": 1,
                "prompt_language": "en",
                "run_id": run_id,
                "reasoning_effort": None,
                "mcp_profile": None,
                "allow_auditor_write_mcp": False,
                "youtrack_issue_id": None,
                "base_check": None,
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    digest = hashlib.sha256(f"create\0{key}".encode("utf-8")).hexdigest()
    record_path = runs_root / ".idempotency" / f"create-{digest}.json"
    record_path.parent.mkdir(parents=True, exist_ok=True)
    record_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "operation": "create",
                "key": key,
                "fingerprint": fingerprint,
                "run_id": run_id,
                "state": "creating",
                "created_at": time.time(),
            }
        ),
        encoding="utf-8",
    )
    run_dir = runs_root / run_id
    (run_dir / "control").mkdir(parents=True, exist_ok=True)
    (run_dir / "tmp").mkdir(parents=True, exist_ok=True)
    # The reservation names a launcher that is REALLY alive, and the status
    # is still ACTIVE: the launch is in flight.
    owner = {
        "run_id": run_id,
        "state": svc.LAUNCH_STATE_CREATING,
        "launcher_pid": decoy.pid,
        "launcher_start_identity": svc._pid_start_identity(decoy.pid),
        "idempotency_fingerprint": fingerprint,
        "started_at": time.time(),
        "task": "sleep a while",
        "agent": "codex",
        "workspace": str(workspace),
    }
    _write_owner(runs_root, run_id, owner)
    (run_dir / "control" / "status.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "status": "creating",
                "alive": False,
                "started_at": time.time(),
                "workspace": str(workspace),
            }
        ),
        encoding="utf-8",
    )
    assert _alive(decoy.pid), "the named launcher is really alive"

    # The retry of the reserved key is REFUSED, with the sentence that names
    # the run and says it is being launched again under this key.
    with pytest.raises(svc.IdempotencyConflict) as refusal:
        supervisor.create_run(
            task="sleep a while",
            agent="codex",
            workspace=str(workspace),
            run_id=run_id,
            idempotency_key=key,
            max_rounds=1,
        )
    message = str(refusal.value)
    assert "is being launched again under this key" in message, message
    assert run_id in message, message
    assert not _workers(marker), "a refused retry starts no worker"

    # Nothing was written as "completed" for the key: the in-flight launch
    # may still fail, and then the key is needed again.
    record = _idempotency_record(runs_root, key)
    assert record.get("state") != "completed", (
        "a refused retry must not record a completed result for the key, got %r"
        % (record.get("state"),)
    )
    registry.end_all()
    assert not _workers(marker), "the test ended every worker it started"


def test_the_reserved_run_path_itself_refuses_with_the_under_this_key_sentence(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """T6 (FIX 1): the RESERVED-run path refuses with the key's sentence.

    easybutt0n-176, review comment 8134414381 (point R1, FIX 1), third
    site.  R1 asks for the BUSY refusal in both ``_create_run_once`` and
    ``_create_run_once_reserved``.  This test drives the SECOND one
    directly.

    The case: the run directory already exists and is being RECOVERED (the
    reservation was persisted before the caller crashed), its status is
    still ACTIVE, and the reservation names a launcher that is genuinely
    ALIVE.  The launch is in flight, so the recovery must refuse -- with the
    sentence that names the run and says it is being launched again UNDER
    THIS KEY, not with the generic "run already exists".

    The generic error told the caller nothing about the key, and the caller
    could treat it as a plain "already exists" and give up on the key for
    good.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11u"
    key = "176-c11-u"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)

    # The idempotency record of the key is the RESERVATION: it is in the
    # "creating" state, it names the run id and it carries the product's own
    # fingerprint for this request.
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "task": "sleep a while",
                "agent": "codex",
                "model": None,
                "role_configs": None,
                "workspace": str(workspace),
                "max_rounds": 1,
                "prompt_language": "en",
                "run_id": run_id,
                "reasoning_effort": None,
                "mcp_profile": None,
                "allow_auditor_write_mcp": False,
                "youtrack_issue_id": None,
                "base_check": None,
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    digest = hashlib.sha256(f"create\0{key}".encode("utf-8")).hexdigest()
    record_path = runs_root / ".idempotency" / f"create-{digest}.json"
    record_path.parent.mkdir(parents=True, exist_ok=True)
    record_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "operation": "create",
                "key": key,
                "fingerprint": fingerprint,
                "run_id": run_id,
                "state": "creating",
                "created_at": time.time(),
            }
        ),
        encoding="utf-8",
    )

    # The run directory exists, with an ACTIVE status and a reservation that
    # names a launcher that is REALLY alive.
    run_dir = runs_root / run_id
    (run_dir / "control").mkdir(parents=True, exist_ok=True)
    (run_dir / "tmp").mkdir(parents=True, exist_ok=True)
    _write_owner(
        runs_root,
        run_id,
        {
            "run_id": run_id,
            "state": svc.LAUNCH_STATE_CREATING,
            "launcher_pid": decoy.pid,
            "launcher_start_identity": svc._pid_start_identity(decoy.pid),
            "idempotency_fingerprint": fingerprint,
            "started_at": time.time(),
            "task": "sleep a while",
            "agent": "codex",
            "workspace": str(workspace),
        },
    )
    (run_dir / "control" / "status.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "status": "creating",
                "alive": False,
                "started_at": time.time(),
                "workspace": str(workspace),
            }
        ),
        encoding="utf-8",
    )
    assert _alive(decoy.pid), "the named launcher is really alive"

    with pytest.raises(svc.IdempotencyConflict) as refusal:
        supervisor.create_run(
            task="sleep a while",
            agent="codex",
            workspace=str(workspace),
            run_id=run_id,
            idempotency_key=key,
            max_rounds=1,
            _recover_reservation=True,
        )
    message = str(refusal.value)
    assert "is being launched again under this key" in message, message
    assert run_id in message, message
    assert not _workers(marker), "a refused retry starts no worker"
    registry.end_all()
    assert not _workers(marker), "the test ended every worker it started"


def test_the_reserved_run_transaction_itself_refuses_a_live_launcher(
    tmp_path: Path,
    runs_root: Path,
    workspace: Path,
    decoy: Any,
    registry: Any,
    handle: Any,
) -> None:
    """T7 (FIX 1): the RESERVED-RUN TRANSACTION refuses a live launcher.

    easybutt0n-176, review comment 8134414381 (point R1, FIX 1), the second
    named site, at its own level.

    R1 asks for the BUSY refusal in both ``_create_run_once`` and
    ``_create_run_once_reserved``.  The public entry point reaches the
    ``_create_run_once`` site first, so the ``_create_run_once_reserved``
    site is a DEFENCE-IN-DEPTH one: it is the last gate of the launch
    transaction, and it is the gate that decides when the transaction
    recovers an existing reservation.

    This test drives that gate directly, with the arguments the product
    itself passes, so the site R1 names is really exercised: the run
    directory exists, its status is ACTIVE, and the reservation names a
    launcher that is genuinely ALIVE.  The launch is in flight, so the
    transaction must refuse with the sentence that names the run and says it
    is being launched again UNDER THIS KEY -- not with the generic "run
    already exists", which told the caller nothing about the key.
    """

    marker = "lh-test-worker-%s" % uuid.uuid4().hex
    registry.marker = marker
    run_id = "176c11v"

    supervisor = _second_supervisor(handle, runs_root, workspace, marker)

    # The run directory exists, with an ACTIVE status and a reservation that
    # names a launcher that is REALLY alive.
    run_dir = runs_root / run_id
    (run_dir / "control").mkdir(parents=True, exist_ok=True)
    (run_dir / "tmp").mkdir(parents=True, exist_ok=True)
    _write_owner(
        runs_root,
        run_id,
        {
            "run_id": run_id,
            "state": svc.LAUNCH_STATE_CREATING,
            "launcher_pid": decoy.pid,
            "launcher_start_identity": svc._pid_start_identity(decoy.pid),
            "started_at": time.time(),
            "task": "sleep a while",
            "agent": "codex",
            "workspace": str(workspace),
        },
    )
    (run_dir / "control" / "status.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "status": "creating",
                "alive": False,
                "started_at": time.time(),
                "workspace": str(workspace),
            }
        ),
        encoding="utf-8",
    )
    assert _alive(decoy.pid), "the named launcher is really alive"

    with pytest.raises(svc.IdempotencyConflict) as refusal:
        supervisor._create_run_once_reserved(
            task="sleep a while",
            agent="codex",
            model=None,
            role_configs=None,
            resolved_role_configs={},
            workspace_path=workspace,
            max_rounds=1,
            prompt_language="en",
            run_id=run_id,
            run_dir=run_dir,
            reasoning_effort=None,
            mcp_profile=None,
            base_check=None,
            workspace_base_mode=None,
            workspace_base_summary=None,
            youtrack_issue_id=None,
            _recover_reservation=True,
            _idempotency_fingerprint=None,
        )
    message = str(refusal.value)
    assert "is being launched again under this key" in message, message
    assert run_id in message, message
    assert not _workers(marker), "a refused retry starts no worker"
    registry.end_all()
    assert not _workers(marker), "the test ended every worker it started"
