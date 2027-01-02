"""easybutt0n-493 job A, slice 1a: the record's key set grows by ``cgroup``.

The settle of a lost episode finds the run's processes by their PROCESS GROUP
and their SESSION.  A real agent starts each command through ``sh`` in a NEW
session and a NEW process group, so a command that is still running is found
by neither: the record is written ``ended`` while the command runs on.  That
is a false CLEAN, and the successor gate starts a successor beside it.

The cgroup is the key that does not lie: a process can leave its session with
one syscall, but it can leave its cgroup only by writing its pid into another
cgroup's ``cgroup.procs``, which needs write access THERE.  The build already
puts every worker of a run into a cgroup of its own, and everything the worker
spawns lands there with it.

Sub-slice 1a proves ONE thing: the record's key set grows by EXACTLY ONE key,
``cgroup``, a STRING, and a record written BEFORE that key existed still
parses -- never ``invalid`` -- and reads as ``cgroup: ""``.  The successor gate
must not start refusing every old record.

* S1c) a ten-key record of the build, written before the key existed, parses
  -- never ``invalid`` -- and reads as ``cgroup: ""``.
* S1e) a record opened now carries ``cgroup``, a string, and its key set is
  the old ten keys plus that one.

Sub-slice 1b proves ONE thing more: a cgroup path is a DIRECT CHILD of the
worker's cgroup base, or it is nothing.  A path component of ``..`` or an
empty component is refused: only a plain name is a direct child.

* S1d) a path component of ``..`` or an empty component is refused: only a
  plain name is a direct child.

Sub-slice 1c reads the leader's cgroup at open, VERIFIED, and records it.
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

from lh_harness import worker_isolation as wi
from lh_harness.utils import episode_registry as reg

from tests import cgroup_fixture

#: The cgroup this process occupies, from the ``0::`` line of ``/proc/self/cgroup``.
_OWN_CGROUP = wi.own_cgroup_path()

#: The service's own cgroup base: the PARENT of this process's cgroup, where the
#: delegated controllers live.  The test's fixture base is created ONE level or
#: more BELOW it, never in it and never in the base itself.
_SERVICE_BASE = cgroup_fixture.service_base()

#: The real boot id of this host; a record that names another boot is another story.
_REAL_BOOT_ID = Path("/proc/sys/kernel/random/boot_id").read_text().strip()

#: The key set of a record of the build BEFORE this job: ten keys.
_BASE_KEYS = {
    "version", "run_id", "episode_id", "pid", "pgid", "sid",
    "start_ticks", "boot_id", "state", "opened_at",
}


def test_s1c_a_record_without_the_cgroup_key_parses(tmp_path: Path) -> None:
    """S1c: a ten-key record of the build parses, and reads as ``cgroup: ""``."""
    directory = tmp_path / "reg"
    directory.mkdir()
    record = {
        "version": 1,
        "run_id": "run-s1c",
        "episode_id": "ep-s1c",
        "pid": 4242,
        "pgid": 4242,
        "sid": 4242,
        "start_ticks": "1",
        "boot_id": _REAL_BOOT_ID,
        "state": "open",
        "opened_at": "2026-12-29T00:00:00+00:00",
    }
    assert "cgroup" not in record
    path = directory / "ep-s1c.json"
    path.write_text(json.dumps(record))
    parsed = reg._parse(path, "run-s1c")
    assert parsed is not None, "a record without the cgroup key must parse, not be invalid"
    assert parsed.get("cgroup", "") == "", "a record without the cgroup key reads as unknown"


def test_s1e_an_opened_record_carries_the_cgroup_key(tmp_path: Path) -> None:
    """S1e: the key set grows by EXACTLY one key, ``cgroup``, and it is a string."""
    reg.configure_episode_registry(str(tmp_path / "reg"), "run-s1e")
    try:
        record = reg.open_record(os.getpid(), "ep-s1e")
    finally:
        reg.configure_episode_registry(None, None)
    assert set(record) == _BASE_KEYS | {"cgroup"}, (
        f"the record's key set is {sorted(set(record))}; it must be the old ten keys "
        "plus exactly one, ``cgroup``"
    )
    assert isinstance(record["cgroup"], str), (
        f"``cgroup`` must be a string, not {type(record['cgroup']).__name__}"
    )
    # It is DURABLE before the gate opens: the file on disk carries the key.
    written = json.loads((tmp_path / "reg" / "ep-s1e.json").read_text())
    assert "cgroup" in written, "the durable record must carry the key"
    assert isinstance(written["cgroup"], str)


def test_s1d_a_direct_child_path_refuses_dot_and_empty_components() -> None:
    """S1d: ``..`` and empty components are refused; only a plain name is a child.

    A path is never resolved, so ``/base/..`` would name the base itself and
    ``/base//child`` would name something the kernel never resolves.  Both are
    refused, and so is the base itself, the root, and a grandchild.
    """
    base = "/system.slice/lh-harness.service"
    assert reg._direct_child_of(base, f"{base}/worker-abc") is True
    for path in (
        base,                      # the base itself
        f"{base}/",                # the base itself
        "/",                       # the root
        f"{base}/worker-abc/inner",  # a grandchild
        f"{base}/..",              # resolves to the base itself
        f"{base}/.",               # resolves to the base itself
        f"{base}//worker-abc",     # an empty component
        f"{base}/worker-abc/",     # an empty component
        f"{base}/a/../b",           # a traversal inside
        "",
        None,
    ):
        assert reg._direct_child_of(base, path) is False, f"{path!r} must not be a direct child"
    assert reg._direct_child_of(None, f"{base}/worker-abc") is False
    assert reg._direct_child_of(base, None) is False
    assert reg._direct_child_of("", f"{base}/worker-abc") is False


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

@contextlib.contextmanager
def _fixture(nonce: str, tmp_path: Path):
    """The whole fixture of section 4: a worker INSIDE the run's cgroup.

    Yields the worker process and the path of the cgroup it lives in.  The
    fixture base is a NEW directory of this test's own, one level BELOW the
    service's base; the ``worker-<nonce>`` child of it is made by the build's
    own ``_prepare_child_cgroup`` and entered by the build's own
    ``_enter_cgroup``.

    The shared helper ``tests/cgroup_fixture.py`` creates the base and asks
    about the delegation BEFORE it makes anything: a host that does not own
    its cgroup SKIPS here with a reason naming the path, and no cgroup case
    fails with a bare ``PermissionError``.
    """
    base_path = cgroup_fixture.base_path_for(nonce)
    base_dir = cgroup_fixture.make_base_dir(base_path)
    # This fixture names the base itself.  Alone in its cgroup the process would
    # else be relocated by the build, which then takes ITS cgroup as the base.
    previous = (wi._WORKER_PARENT_CGROUP, wi._RELOCATED)
    wi._WORKER_PARENT_CGROUP, wi._RELOCATED = base_path, True
    proc = None
    child = None
    try:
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
        wi._WORKER_PARENT_CGROUP, wi._RELOCATED = previous
        if child:
            child_dir = wi.CGROUP_ROOT / child.strip("/")
            with contextlib.suppress(OSError):
                if not (child_dir / "cgroup.procs").read_text().split():
                    child_dir.rmdir()
                else:
                    # A non-empty one is left in place and named in the failure.
                    raise AssertionError(f"the fixture cgroup {child} still holds processes")
        with contextlib.suppress(OSError):
            cgroup_fixture.remove_base_dir(base_dir)

def test_s1a_record_names_the_leader_cgroup(tmp_path: Path) -> None:
    """S1a: the leader's cgroup, a direct child of the base, is in the record."""
    nonce = uuid.uuid4().hex[:12]
    reg.configure_episode_registry(str(tmp_path / "reg"), "run-s1a")
    try:
        with _fixture(nonce, tmp_path) as (proc, child):
            leader = proc.pid
            assert _cgroup_of(leader) == child, (
                f"the worker is not in the fixture cgroup: {_cgroup_of(leader)!r} != {child!r}"
            )
            record = reg.open_record(leader, "ep-s1a")
            assert record["cgroup"] == child, (
                f"the record names {record.get('cgroup')!r}, not the leader's cgroup {child!r}"
            )
            # The path recorded is exactly one component below the base.
            assert record["cgroup"] == f"{child.rsplit('/', 1)[0]}/{child.rsplit('/', 1)[1]}"
    finally:
        reg.configure_episode_registry(None, None)

def test_s1b_record_cgroup_is_empty_when_the_leader_is_not_a_direct_child(tmp_path: Path) -> None:
    """S1b: a leader outside a direct child of the base is recorded with ``""``."""
    nonce = uuid.uuid4().hex[:12]
    reg.configure_episode_registry(str(tmp_path / "reg"), "run-s1b")
    try:
        with _fixture(nonce, tmp_path) as (proc, child):
            leader = proc.pid
            assert _cgroup_of(leader) == child
            # The base is set ELSEWHERE: the leader's cgroup is no longer a
            # direct child of the base the record will consult.
            elsewhere = f"{_SERVICE_BASE.rstrip('/')}/eb493-elsewhere-{nonce}"
            wi._WORKER_PARENT_CGROUP = elsewhere
            try:
                record = reg.open_record(leader, "ep-s1b")
            finally:
                wi._WORKER_PARENT_CGROUP = f"{_SERVICE_BASE.rstrip('/')}/eb493-fixture-{nonce}"
            assert record["cgroup"] == "", (
                f"the record guessed {record.get('cgroup')!r}; a leader that is not a "
                "direct child of the base must be recorded as unknown"
            )
    finally:
        reg.configure_episode_registry(None, None)
