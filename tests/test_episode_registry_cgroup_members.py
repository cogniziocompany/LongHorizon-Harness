"""easybutt0n-493 job A, slice 2b: the settle COUNTS the run's cgroup.

With a cgroup, the members are the kernel's own list (``cgroup.procs``), not
the recorded process group and session.  A command the agent started in a NEW
session and a NEW process group is therefore FOUND and COUNTED: it has pid =
pgid = sid of its own, so the recorded pgid/sid do not name it, but it is in
the run's cgroup.

THE FIXTURE is the one of ``test_episode_registry_cgroup_settle.py``: the test
points ``worker_isolation._WORKER_PARENT_CGROUP`` at a NEW directory of the
test's own, one level BELOW the service's base, and removes it.  The
``worker-<nonce>`` child of it is made by the build's own
``_prepare_child_cgroup`` and entered by the build's own ``_enter_cgroup``.
When ``cgroup_subtree_writable()`` is false on that NEW directory (CI without
delegation) the fixture SKIPS every cgroup case with a reason naming the
missing delegation, never a pass.

THE SHAPE.  The AGENT is a python child inside the run's cgroup and in a
session of its own, so the record's pgid and sid name it; the agent's COMMAND
is started in a session of its own, so the command has pid = pgid = sid of its
own and is in the run's cgroup while being in NO recorded group.  Both are
children of the TEST, so the test can signal them and only them.  Every
process carries the test's nonce in its argv, which is how the test proves
what it ends.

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
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and proc.poll() is None:
            if nonce in (_cmdline(proc.pid) or ""):
                break
            time.sleep(0.02)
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
def _command_in_own_session(nonce: str, child: str):
    """A command in a session of its own, inside the run's cgroup.

    The child calls ``os.setsid()`` itself, so its pid = pgid = sid of its
    own: exactly the shape of a real agent's command.  It is in the run's
    cgroup and in NO recorded group.  The nonce rides in its argv, which is
    how the test proves what it ends.
    """
    code = "import sys, time\nsys.argv.append('--op2-nonce=" + nonce + "')\ntime.sleep(30)\n"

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
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and proc.poll() is None:
            if nonce in (_cmdline(proc.pid) or ""):
                break
            time.sleep(0.02)
        assert proc.poll() is None, "the command died before it was ready"
        raw = Path(f"/proc/{proc.pid}/stat").read_text(errors="replace")
        fields = raw[raw.rfind(")") + 2 :].split()
        # The tail starts at field 3 (state), so field 5 (pgrp) is index 2 and
        # field 6 (session) is index 3.
        assert fields[2] == str(proc.pid), f"the command is not its own group: {fields[2]}"
        assert fields[3] == str(proc.pid), f"the command is not its own session: {fields[3]}"
        yield proc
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


def test_k1_a_command_in_its_own_session_is_found_and_counted(tmp_path: Path) -> None:
    """K1: the agent AND its command, the command in a session of its own.

    The command has pid = pgid = sid of its own, so the RECORDED pgid/sid do
    not name it: only the run's cgroup does.  The settle must find it and
    count it.
    """
    nonce = uuid.uuid4().hex[:12]
    with _fixture(nonce) as (worker, child):
        with _command_in_own_session(nonce, child) as command:
            directory = tmp_path / "k1"
            episode = uuid.uuid4().hex
            _write_record(directory, episode, "run-k1", worker.pid, child)
            # The command is in the run's cgroup and in NO recorded group.
            assert command.pid in _procs_of(child)
            report = reg.settle_lost_episodes(
                directory, "run-k1", grace_seconds=0.2, timeout_seconds=0.5
            )
            entry = _entry(report, episode)
            assert entry.get("count") == 2, f"the command was not counted: {entry}"
            assert entry.get("scope") == "cgroup", f"the entry does not say the cgroup: {entry}"


def _until(check, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return bool(check())


def test_k2_an_agent_gone_and_its_command_alive_is_counted(tmp_path: Path) -> None:
    """K2: the agent is gone, the command is alive, re-parented to init.

    The agent's death does not take the command with it: the command is in
    the run's cgroup and nowhere else, so the cgroup still names it and the
    settle still counts it.
    """
    nonce = uuid.uuid4().hex[:12]
    with _fixture(nonce) as (worker, child):
        with _command_in_own_session(nonce, child) as command:
            directory = tmp_path / "k2"
            episode = uuid.uuid4().hex
            _write_record(directory, episode, "run-k2", worker.pid, child)
            # The AGENT dies; the command outlives it, re-parented to init.
            with contextlib.suppress(ProcessLookupError, OSError):
                _assert_ours(worker.pid, nonce)
                worker.kill()
            with contextlib.suppress(Exception):
                worker.wait(timeout=5)
            assert _until(lambda: command.poll() is None, 2.0), "the command died with the agent"
            report = reg.settle_lost_episodes(
                directory, "run-k2", grace_seconds=0.2, timeout_seconds=0.5
            )
            entry = _entry(report, episode)
            assert entry.get("count") == 1, f"the living command was not counted: {entry}"


def test_k5_two_records_of_one_run_count_the_same_members(
    tmp_path: Path, monkeypatch
) -> None:
    """K5: two open records of ONE worker, one run: the multi-role shape.

    The worker's cgroup is one per RUN, so the settle ends every open episode
    of the run together.  Both records name ONE cgroup and both count the
    SAME members; that is never a reason to refuse.

    The cgroup is read ONCE for the run: it is one cgroup, and a second
    reading could name different members than the first.  The reads of
    ``cgroup.procs`` are counted by stubbing the build's own reader, which
    answers with the kernel's own list and counts the calls.
    """
    reads: list[str] = []
    real = reg._cgroup_procs

    def _counting(path: str) -> list[int] | None:
        reads.append(path)
        return real(path)

    monkeypatch.setattr(reg, "_cgroup_procs", _counting)
    nonce = uuid.uuid4().hex[:12]
    with _fixture(nonce) as (worker, child):
        with _command_in_own_session(nonce, child) as command:
            directory = tmp_path / "k5"
            one, two = uuid.uuid4().hex, uuid.uuid4().hex
            _write_record(directory, one, "run-k5", worker.pid, child)
            _write_record(directory, two, "run-k5", worker.pid, child)
            report = reg.settle_lost_episodes(
                directory, "run-k5", grace_seconds=0.2, timeout_seconds=0.5
            )
            first, second = _entry(report, one), _entry(report, two)
            assert first.get("outcome") != "refused", f"K5 refused: {first}"
            assert second.get("outcome") != "refused", f"K5 refused: {second}"
            assert first.get("count") == second.get("count"), (
                f"the two records of ONE run counted differently: {first} and {second}"
            )
            assert first.get("count") == 2, f"the members were not counted: {first}"
            assert len(reads) == 1, f"the run's cgroup was read {len(reads)} times: {reads}"


def test_k1b_the_count_left_is_the_members_still_there(tmp_path: Path) -> None:
    """K1b: ``count`` is the members at the FIRST reading, ``left`` the ones
    that are still there when the settle is done.

    The two are read at DIFFERENT moments and are not the same number: the
    first reading is the kernel's list of the run's cgroup BEFORE the end,
    the second is the same list read back AFTER it.  Since slice 3 the
    settle ends EVERY member of the cgroup, the command -- which is in the
    run's cgroup but in NO recorded group -- among them, so ``left`` is 0
    while ``count`` is still the two members of the first reading.
    """
    nonce = uuid.uuid4().hex[:12]
    with _fixture(nonce) as (worker, child):
        with _command_in_own_session(nonce, child) as command:
            directory = tmp_path / "k1b"
            episode = uuid.uuid4().hex
            _write_record(directory, episode, "run-k1b", worker.pid, child)
            report = reg.settle_lost_episodes(
                directory, "run-k1b", grace_seconds=0.2, timeout_seconds=0.5
            )
            entry = _entry(report, episode)
            assert entry.get("count") == 2, f"the members were not counted: {entry}"
            assert entry.get("left") == 0, f"the members still there were not counted: {entry}"
            assert entry.get("outcome") == "ended", f"the run was not ended: {entry}"
            # The command is in the run's cgroup and in NO recorded group: it
            # is ended by the cgroup, not by the recorded group.
            assert command.poll() is not None, "the command is still running"


def test_k5b_a_member_that_moved_out_is_unreadable_and_nothing_is_signalled(
    tmp_path: Path, monkeypatch
) -> None:
    """K5b: one member's own ``/proc/<pid>/cgroup`` names ANOTHER path.

    The kernel's list of the run's cgroup and the members' own paths
    DISAGREE: the settle can not tell what it is looking at, so it answers
    ``unreadable`` and sends NO signal.

    The disagreement is a real race -- a member moves out between the read
    of the list and the read of its own path -- so the kernel's own answer
    is STUBBED for exactly one member: the stub is the build's own
    ``_cgroup_of_pid``, and it reports the OTHER path for that one pid and
    the real path for every other.  Nothing else is faked, and the signal
    is stubbed too, so that "no signal was sent" is a fact and not an
    inference from "nobody died".
    """
    calls: list = []
    monkeypatch.setattr(reg, "_signal", lambda record, members, number: calls.append(record["pgid"]))
    nonce = uuid.uuid4().hex[:12]
    with _fixture(nonce) as (worker, child):
        with _command_in_own_session(nonce, child) as command:
            elsewhere = f"{child.rsplit('/', 1)[0]}/eb493-elsewhere-{nonce}"
            real = reg._cgroup_of_pid

            def _moved(pid: int) -> str | None:
                if pid == command.pid:
                    return elsewhere
                return real(pid)

            monkeypatch.setattr(reg, "_cgroup_of_pid", _moved)

            directory = tmp_path / "k5b"
            episode = uuid.uuid4().hex
            _write_record(directory, episode, "run-k5b", worker.pid, child)
            report = reg.settle_lost_episodes(
                directory, "run-k5b", grace_seconds=0.2, timeout_seconds=0.5
            )
            entry = _entry(report, episode)
            assert entry["outcome"] == "unreadable", f"the doubt was not reported: {entry}"
            assert not report.ok
    assert calls == [], f"a signal was sent for an unreadable cgroup: {calls}"
