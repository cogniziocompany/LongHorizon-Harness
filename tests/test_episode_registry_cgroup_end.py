"""easybutt0n-493 job A, slice 3: the settle ENDS every process of the run.

Slice 2 made the settle FIND and COUNT the run's cgroup.  Slice 3 makes it
END what it found, by exact pid, and READ BACK the kernel's own list.

D6 (the end).  SIGTERM to exact pids, wait ``grace_seconds``, SIGKILL to
exact pids, then read ``cgroup.procs`` again until it is EMPTY: two
consecutive readings that are equal AND empty, so a fork behind the reader
cannot slip through.  Empty: ``ended``.  Not empty: ``survived``, the report
is not ok and the record STAYS OPEN.

D6b (the signal line).  ``_signal`` holds each pid by ``os.pidfd_open`` and
then RE-PROVES it by BOTH facts, read AFTER the pidfd is open: the process
is still there with the same start ticks, AND its own ``/proc/<pid>/cgroup``
names the record's cgroup.  The second fact replaces ``_belongs`` for a
record that knows its cgroup -- a member found by the cgroup alone is in NO
recorded process group, so ``_belongs`` would skip it and the SIGTERM would
never reach it.  For a record WITHOUT a cgroup the line keeps ``_belongs``
exactly as before.

THE SHAPE.  The AGENT is a python child inside the run's cgroup and in a
session of its own; the agent's COMMAND is started in a session of its own,
so it has pid = pgid = sid of its own and is in the run's cgroup while being
in NO recorded group.  Both are children of the TEST, so the test can signal
them and only them.  Every process carries the test's nonce in its argv,
which is how the test proves what it ends.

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
#: more BELOW it, never in it and never the base itself.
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


def _wait_for_line(proc, needle: str, timeout: float) -> bool:
    """Whether ``proc`` printed ``needle`` within ``timeout``; never hangs.

    The line is read from the child's own stdout, so the child has really
    run the code that printed it.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if needle in line:
            return True
        if line == "" and proc.poll() is not None:
            return False
    return False


def _procs_of(cgroup: str) -> list[int]:
    """The pids the kernel lists in ``cgroup.procs`` of that path."""
    try:
        raw = (wi.CGROUP_ROOT / cgroup.strip("/") / "cgroup.procs").read_text()
    except OSError:
        return []
    return [int(line) for line in raw.split() if line.strip()]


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


@contextlib.contextmanager
def _fixture(nonce: str):
    """A worker INSIDE the run's cgroup; yields the worker and the cgroup path.

    The fixture base is a NEW directory of this test's own, one level BELOW
    the service's base; the ``worker-<nonce>`` child of it is made by the
    build's own ``_prepare_child_cgroup`` and entered by the build's own
    ``_enter_cgroup``.  When the delegation is missing the case SKIPS with a
    reason naming it: a skip is not a pass.
    """
    if not _SERVICE_BASE:
        pytest.skip("no cgroup v2 delegation: /proc/self/cgroup names no 0:: path")
    base_path = f"{_SERVICE_BASE.rstrip('/')}/eb493-end-{nonce}"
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

        def _enter() -> None:
            # The AGENT is in a session of its own, so the record's pgid and
            # sid name it and the settle can end it and nothing else.
            os.setsid()
            wi._enter_cgroup(child)

        proc = subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=_enter,
        )
        assert _wait_for_line(proc, "READY", timeout=10.0), "the fixture worker was not ready"
        assert proc.poll() is None, "the fixture worker died before it was ready"
        yield proc, child
    finally:
        if proc is not None:
            if proc.poll() is None:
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


@contextlib.contextmanager
def _command_in_own_session(nonce: str, child: str, *, ignore_term: bool = False):
    """A command in a session of its own, inside the run's cgroup.

    The child calls ``os.setsid()`` itself, so its pid = pgid = sid of its
    own: exactly the shape of a real agent's command.  It is in the run's
    cgroup and in NO recorded group.  The nonce rides in its argv, which is
    how the test proves what it ends.

    With ``ignore_term`` the command ignores SIGTERM, so the settle has to
    go on to SIGKILL.  With ``term_file`` it writes that file when it gets a
    SIGTERM, which is how the test proves the signal REACHED it.
    """
    term_file = Path(f"/tmp/eb493-term-{nonce}")
    if ignore_term:
        code = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"sys.argv.append('--op2-nonce={nonce}')\n"
            "print('READY', flush=True)\n"
            "time.sleep(30)\n"
        )
    else:
        code = (
            "import signal, sys, time\n"
            "def _h(signum, frame):\n"
            f"    open({str(term_file)!r}, 'w').write('TERM')\n"
            "    raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM, _h)\n"
            f"sys.argv.append('--op2-nonce={nonce}')\n"
            "print('READY', flush=True)\n"
            "time.sleep(30)\n"
        )

    def _enter() -> None:
        os.setsid()
        wi._enter_cgroup(child)

    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=_enter,
    )
    try:
        # The child prints READY only AFTER its SIGTERM handler is
        # installed: the nonce is in the argv from the exec, so waiting for
        # the argv would race the handler and a SIGTERM could still hit the
        # default action.
        assert _wait_for_line(proc, "READY", timeout=10.0), "the command was not ready"
        assert proc.poll() is None, "the command died before it was ready"
        raw = Path(f"/proc/{proc.pid}/stat").read_text(errors="replace")
        fields = raw[raw.rfind(")") + 2 :].split()
        # The tail starts at field 3 (state), so field 5 (pgrp) is index 2 and
        # field 6 (session) is index 3.
        assert fields[2] == str(proc.pid), f"the command is not its own group: {fields[2]}"
        assert fields[3] == str(proc.pid), f"the command is not its own session: {fields[3]}"
        yield proc, term_file
    finally:
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                _assert_ours(proc.pid, nonce)
                proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            with contextlib.suppress(Exception):
                stream.close()
        with contextlib.suppress(OSError):
            term_file.unlink()


@contextlib.contextmanager
def _foreign_process(nonce: str):
    """A process of this test in ANOTHER cgroup and ANOTHER session.

    It has a SIGTERM handler that writes a file, so the test can prove it
    was NOT signalled.  It stays in the cgroup this test already occupies --
    a cgroup that is NOT the run's cgroup -- and in a session of its own.
    """
    term_file = Path(f"/tmp/eb493-foreign-{nonce}")
    code = (
        "import signal, sys, time\n"
        "def _h(signum, frame):\n"
        f"    open({str(term_file)!r}, 'w').write('TERM')\n"
        "    raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM, _h)\n"
        f"sys.argv.append('--op2-nonce={nonce}')\n"
        "print('READY', flush=True)\n"
        "time.sleep(30)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert _wait_for_line(proc, "READY", timeout=10.0), "the foreign process was not ready"
        assert proc.poll() is None, "the foreign process died before it was ready"
        yield proc, term_file
    finally:
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                _assert_ours(proc.pid, nonce)
                proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            with contextlib.suppress(Exception):
                stream.close()
        with contextlib.suppress(OSError):
            term_file.unlink()


def _ticks(pid: int) -> str:
    raw = Path(f"/proc/{pid}/stat").read_text(errors="replace")
    return raw[raw.rfind(")") + 2 :].split()[19]


def _write_record(directory: Path, episode_id: str, run_id: str, leader: int, cgroup: str) -> Path:
    """Write an OPEN record of the build's own shape, naming ``cgroup``."""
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


def _entry(report, episode_id: str) -> dict:
    hits = [entry for entry in report.entries if entry["episode_id"] == episode_id]
    assert len(hits) == 1, f"exactly one entry expected for {episode_id}: {report}"
    return hits[0]


def test_k2b_a_command_in_its_own_session_is_signalled_and_ended(tmp_path: Path) -> None:
    """K2b: the SIGNAL LINE reaches a member found by the cgroup ALONE.

    The agent is gone, so the recorded group and session name nothing.  The
    command is alive in a session of its own and is in the run's cgroup: only
    the cgroup names it.  The settle must END it, and the file the command
    writes when it gets a SIGTERM must EXIST: the signal reached it.

    Without D6b the settle skips the command (the recorded pgid/sid do not
    name it) and answers ``ended`` while the command is still running.
    """
    nonce = uuid.uuid4().hex[:12]
    with _fixture(nonce) as (worker, child):
        with _command_in_own_session(nonce, child) as (command, term_file):
            with _foreign_process(nonce) as (foreign, foreign_file):
                directory = tmp_path / "k2b"
                episode = uuid.uuid4().hex
                _write_record(directory, episode, "run-k2b", worker.pid, child)
                # The agent is gone: only the cgroup names the command now.
                _assert_ours(worker.pid, nonce)
                worker.kill()
                worker.wait(timeout=5)
                assert command.pid in _procs_of(child)
                # K9: the foreign process is in ANOTHER cgroup and another
                # session: the settle must never signal it.
                assert foreign.pid not in _procs_of(child)
                report = reg.settle_lost_episodes(
                    directory, "run-k2b", grace_seconds=1.0, timeout_seconds=4.0
                )
                entry = _entry(report, episode)
                assert term_file.exists(), (
                    f"the SIGTERM never reached the command: {term_file} is absent, entry={entry}"
                )
                # K9: the foreign process was NOT signalled: its file is absent.
                assert not foreign_file.exists(), (
                    f"a FOREIGN process was signalled: {foreign_file} exists"
                )
                assert foreign.poll() is None, "the foreign process was ended"
            assert entry.get("scope") == "cgroup", f"the entry does not say the cgroup: {entry}"
            assert entry.get("count") == 1, f"the command was not counted: {entry}"
            assert entry.get("left") == 0, f"the command was left behind: {entry}"
            assert entry.get("outcome") == "ended", f"the run was not ended: {entry}"
            assert report.ok, f"the report is not ok: {report}"


def test_k1_the_agent_and_its_command_are_both_ended(tmp_path: Path) -> None:
    """K1: the agent alive and its command alive: BOTH are ended.

    The command is in a session of its own, so only the cgroup names it.
    After the settle the run's cgroup holds nobody.
    """
    nonce = uuid.uuid4().hex[:12]
    with _fixture(nonce) as (worker, child):
        with _command_in_own_session(nonce, child) as (command, _term_file):
            directory = tmp_path / "k1"
            episode = uuid.uuid4().hex
            _write_record(directory, episode, "run-k1", worker.pid, child)
            report = reg.settle_lost_episodes(
                directory, "run-k1", grace_seconds=1.0, timeout_seconds=4.0
            )
            entry = _entry(report, episode)
            assert entry.get("outcome") == "ended", f"the run was not ended: {entry}"
            assert entry.get("count") == 2, f"both members were not counted: {entry}"
            assert entry.get("left") == 0, f"somebody was left behind: {entry}"
            assert report.ok, f"the report is not ok: {report}"
            assert _procs_of(child) == [], (
                f"the run's cgroup still holds {_procs_of(child)}"
            )
            # The command is gone, ended by the settle.
            assert command.poll() is not None, "the command is still running"


def test_k7_a_survivor_keeps_the_record_open(tmp_path: Path) -> None:
    """K7: a command that IGNORES SIGTERM survives and the record stays OPEN.

    The settle escalates to SIGKILL only after ``grace_seconds``; with a
    short ``timeout_seconds`` the SIGKILL never arrives and the command is
    still there: ``survived``, the report is not ok and the record is open.
    """
    nonce = uuid.uuid4().hex[:12]
    with _fixture(nonce) as (worker, child):
        with _command_in_own_session(nonce, child, ignore_term=True) as (command, _term_file):
            directory = tmp_path / "k7"
            episode = uuid.uuid4().hex
            path = _write_record(directory, episode, "run-k7", worker.pid, child)
            report = reg.settle_lost_episodes(
                directory, "run-k7", grace_seconds=5.0, timeout_seconds=0.5
            )
            entry = _entry(report, episode)
            assert entry.get("outcome") == "survived", f"the survivor was not reported: {entry}"
            assert entry.get("left") == 1, f"the survivor was not counted as left: {entry}"
            assert not report.ok, f"the report is ok although a member survived: {report}"
            record = json.loads(path.read_text())
            assert record["state"] == "open", f"the record was closed although a member lived: {record}"
            # The test ends it by its own pid, after proving it is the test's own.
            assert command.poll() is None
            _assert_ours(command.pid, nonce)
