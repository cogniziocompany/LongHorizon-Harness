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

Sub-slice 1b (a later sub-slice) reads the leader's cgroup at open, VERIFIED,
and records it only when it is a DIRECT CHILD of the worker's cgroup base.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from lh_harness.utils import episode_registry as reg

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
