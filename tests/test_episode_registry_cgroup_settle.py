"""easybutt0n-493 job A, slice 2: the settle enumerates the run's cgroup.

Slice 1 gave the record the cgroup of its leader.  Slice 2 makes the settle
USE it: with a cgroup, the members are the kernel's own list
(``cgroup.procs``), not the recorded process group and session.  A command
that the agent started in a NEW session and a NEW process group is then
found, counted, and refused only when the cgroup itself is doubtful.

THE FIVE CHECKS (D4), in this order, all BEFORE any signal:

* (a) the recorded path is a DIRECT CHILD of the worker's cgroup base, and
  is named by NO record of ANOTHER run -- else ``refused``;
* (b) ``cgroup.procs`` is readable, and every member's own
  ``/proc/<pid>/cgroup`` names that same path -- else ``unreadable``;
* (c) the run cgroup's ``cgroup.subtree_control`` is EMPTY -- else
  ``refused``: nobody inside can delegate downward;
* (d) the service's own pid is NOT in that ``cgroup.procs`` -- else
  ``refused``;
* (e) the leader identity as today (start ticks, boot id).

Every refusal is a DOUBT with NO signal.  The proof that no signal was sent
is a stub that RECORDS the call and ends nothing: "no signal was sent", not
"nobody died", which a green run cannot tell apart.

THE FIXTURE is the one of ``test_episode_registry_cgroup.py``: the test points
``worker_isolation._WORKER_PARENT_CGROUP`` at a NEW directory of the test's
own, one level BELOW the service's base, and removes it.  The
``worker-<nonce>`` child of it is made by the build's own
``_prepare_child_cgroup`` and entered by the build's own ``_enter_cgroup``.
When ``cgroup_subtree_writable()`` is false on that NEW directory (CI without
delegation) the fixture SKIPS every cgroup case with a reason naming the
missing delegation, never a pass.

THE WRITES under ``/sys/fs/cgroup`` are exactly THREE kinds, all to
directories the test created itself: the ``mkdir`` of its base and of its
``worker-<nonce>`` children, the ``+memory`` into the ``subtree_control`` of
its OWN empty child, and the ``0`` into the ``cgroup.procs`` of its OWN child
to move a process in and back out.

THE SIGNALS.  A test signals NOTHING but its own children: only exact pids
of its own children, through its own ``Popen`` object.  Before every cleanup
kill the test reads ``/proc/<pid>/cmdline`` and asserts its own nonce is in
it.  A process that cannot be proven the test's own is LEFT ALONE and named
in the failure.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from lh_harness import worker_isolation as wi
from lh_harness.utils import episode_registry as reg

#: The cgroup this process occupies, from the ``0::`` line of ``/proc/self/cgroup``.
_OWN_CGROUP = wi.own_cgroup_path()

#: The service's own cgroup base: the PARENT of this process's cgroup, where the
#: delegated controllers live.  The test's fixture base is created ONE level or
#: more BELOW it, never in it and never in the base itself.
_SERVICE_BASE = _OWN_CGROUP.rstrip("/").rsplit("/", 1)[0] if _OWN_CGROUP else None

#: The real boot id of this host; a record that names another boot is another story.
_REAL_BOOT_ID = Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _cmdline(pid: int) -> str:
    """The argv of a pid, as text; empty when it is gone."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\0", b" ").decode("utf-8", errors="replace")


def _assert_ours(pid: int, nonce: str) -> None:
    """The nonce of this test must be in the argv of the pid, or it is not ours."""
    cmdline = _cmdline(pid)
    assert nonce in cmdline, (
        f"pid {pid} does not carry this test's nonce {nonce} (argv: {cmdline!r}); it is LEFT ALONE"
    )


def _cgroup_of(pid: int) -> str | None:
    """The cgroup v2 path of a pid, from the ``0::`` line of ``/proc/<pid>/cgroup``."""
    try:
        raw = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in raw.splitlines():
        if line.startswith("0::"):
            return line[3:]
    return None


def _procs_of(cgroup: str) -> list[int]:
    """The pids the kernel lists in ``cgroup.procs`` of that path."""
    try:
        raw = (wi.CGROUP_ROOT / cgroup.strip("/") / "cgroup.procs").read_text()
    except OSError:
        return []
    return [int(line) for line in raw.split() if line.strip()]


@contextlib.contextmanager
def _fixture(nonce: str):
    """A worker INSIDE the run's cgroup; yields the worker and the cgroup path.

    The fixture base is a NEW directory of this test's own, one level BELOW
    the service's base; the ``worker-<nonce>`` child of it is made by the
    build's own ``_prepare_child_cgroup`` and entered by the build's own
    ``_enter_cgroup``.
    """
    if not _SERVICE_BASE:
        pytest.skip("no cgroup v2 delegation: /proc/self/cgroup names no 0:: path")
    base_path = f"{_SERVICE_BASE.rstrip('/')}/eb493-fixture-{nonce}"
    base_dir = wi.CGROUP_ROOT / base_path.strip("/")
    base_dir.mkdir(parents=True, exist_ok=True)
    previous = wi._WORKER_PARENT_CGROUP
    wi._WORKER_PARENT_CGROUP = base_path
    proc = None
    child = None
    try:
        if not wi.cgroup_subtree_writable(base_path):
            pytest.skip(
                "no cgroup v2 delegation: the fixture's own directory is not writable, "
                "so no cgroup case can run here (a skip is not a pass)"
            )
        child = wi._prepare_child_cgroup(f"eb493-{nonce}", "2G")
        assert child.startswith(f"{base_path}/worker-"), child
        code = (
            "import sys, time\n"
            f"sys.argv.append('--op2-nonce={nonce}')\n"
            "print('READY', flush=True)\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=lambda: wi._enter_cgroup(child),
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and proc.poll() is None:
            if nonce in (_cmdline(proc.pid) or ""):
                break
            time.sleep(0.02)
        assert proc.poll() is None, "the fixture worker died before it was ready"
        yield proc, child
    finally:
        if proc is not None:
            with contextlib.suppress(ProcessLookupError, OSError):
                _assert_ours(proc.pid, nonce)
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                with contextlib.suppress(Exception):
                    stream.close()
        wi._WORKER_PARENT_CGROUP = previous
        if child:
            child_dir = wi.CGROUP_ROOT / child.strip("/")
            with contextlib.suppress(OSError):
                if not (child_dir / "cgroup.procs").read_text().split():
                    child_dir.rmdir()
                else:
                    raise AssertionError(f"the fixture cgroup {child} still holds processes")
        with contextlib.suppress(OSError):
            base_dir.rmdir()


def _write_record(directory: Path, episode_id: str, run_id: str, leader: int, cgroup: str) -> Path:
    """Write an OPEN record of the build's own shape, naming ``cgroup``.

    The index copies are the build's own, so the settle sees the episode as
    ANNOUNCED and its record as present.
    """
    directory.mkdir(parents=True, exist_ok=True)
    reg._start_index(directory)
    reg._announce(directory, episode_id)
    record = {
        "version": 1,
        "run_id": run_id,
        "episode_id": episode_id,
        "pid": leader,
        "pgid": leader,
        "sid": leader,
        "start_ticks": _ticks(leader),
        "boot_id": _REAL_BOOT_ID,
        "state": "open",
        "opened_at": "2026-12-29T00:00:00+00:00",
        "cgroup": cgroup,
    }
    path = directory / f"{episode_id}.json"
    path.write_text(json.dumps(record))
    return path


def _ticks(pid: int) -> str:
    raw = Path(f"/proc/{pid}/stat").read_text(errors="replace")
    return raw[raw.rfind(")") + 2 :].split()[19]


def _forbid_kill(mp: pytest.MonkeyPatch) -> list:
    """No signal may leave the settle; a call is recorded and nothing is ended."""
    calls: list = []
    mp.setattr(reg, "_signal", lambda record, members, number: calls.append(record["pgid"]))
    return calls


def _entry(report, episode_id: str) -> dict:
    hits = [entry for entry in report.entries if entry["episode_id"] == episode_id]
    assert len(hits) == 1, f"exactly one entry expected for {episode_id}: {report}"
    return hits[0]


def test_k4_a_wrong_cgroup_is_refused_and_nothing_is_signalled(tmp_path: Path, monkeypatch) -> None:
    """K4: the base itself, a path with ``..`` in it, and ``/`` are all refused.

    The record names a cgroup that is NOT a direct child of the worker's
    base: the base itself, a path under another parent that climbs out with
    ``..``, and the root.  Each is ``refused`` and NO signal is sent.
    """
    calls = _forbid_kill(monkeypatch)
    nonce = uuid.uuid4().hex[:12]
    with _fixture(nonce) as (proc, child):
        base = child.rsplit("/", 1)[0]
        for label, wrong in (
            ("the base itself", base),
            ("a traversal", f"{base}/../worker-elsewhere"),
            ("the root", "/"),
        ):
            directory = tmp_path / label.replace(" ", "-")
            episode = uuid.uuid4().hex
            _write_record(directory, episode, "run-k4", proc.pid, wrong)
            report = reg.settle_lost_episodes(
                directory, "run-k4", grace_seconds=0.2, timeout_seconds=0.5
            )
            entry = _entry(report, episode)
            assert entry["outcome"] == "refused", f"{label}: {entry}"
            assert not report.ok
        assert calls == [], f"a signal was sent for a refused cgroup: {calls}"
        # Everybody is still alive: the test's own process included.
        assert proc.poll() is None, "the worker was ended by a refused cgroup"


def test_k4b_a_cgroup_named_by_two_runs_is_refused(tmp_path: Path, monkeypatch) -> None:
    """K4b: TWO OPEN records of DIFFERENT runs name ONE cgroup: both refused.

    A cgroup is one per RUN.  Two records of different runs naming one
    cgroup is a doubt about BOTH: the settle cannot tell whose processes it
    would end, so it ends none.
    """
    calls = _forbid_kill(monkeypatch)
    nonce = uuid.uuid4().hex[:12]
    with _fixture(nonce) as (proc, child):
        directory = tmp_path / "shared"
        one, two = uuid.uuid4().hex, uuid.uuid4().hex
        _write_record(directory, one, "run-one", proc.pid, child)
        _write_record(directory, two, "run-two", proc.pid, child)
        for run_id, episode in (("run-one", one), ("run-two", two)):
            report = reg.settle_lost_episodes(
                directory, run_id, grace_seconds=0.2, timeout_seconds=0.5
            )
            entry = _entry(report, episode)
            assert entry["outcome"] == "refused", f"{run_id}: {entry}"
            assert not report.ok
        assert calls == [], f"a signal was sent for a shared cgroup: {calls}"
        assert proc.poll() is None, "the worker was ended by a refused cgroup"
