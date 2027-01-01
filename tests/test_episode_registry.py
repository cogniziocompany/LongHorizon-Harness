"""easybutt0n-493 slice C: durable identity of role processes.

Round-1 cases a-d, written against the spec before the implementation
exists, so this file is RED on unmodified main (the module
``lh_harness.utils.episode_registry`` is absent).

* a) registry off: ``exec`` is byte for byte as today (same command text,
  no stdin argument, no extra environment variable).
* b) registry on: the command runs exactly as without the registry (the
  command's stdin is empty), and the record is open while it runs and
  ended afterwards -- also after a timeout and after a cancel.
* c) order: nothing of the command may run before the record is durable.
* d) the worker dying before the release never releases the gate.

Round 3 (head d94a1ee) adds e-j plus the vanished-shell case, written RED
while ``settle_lost_episodes`` is still missing and ``open_record`` still
lets the raw ``ProcessLookupError`` out:

* e) the worker dying AFTER the release: the lost group is ended by the
  settle; without it, the same run writes its file (the counter proof).
* f) a dead leader with a living member: the environment variable is the
  only proof -- with it ended, without it unproven and untouched.
* g) changed start ticks: reused; own group, own session, an ancestor's
  group, pid 1, pid 0: refused; nothing is ever signalled here.
* h) broken records are invalid one by one; a good open record beside
  them is still settled.
* i) a foreign boot id: rebooted, nothing to end; a kill that does
  nothing leaves a member: survived, the record stays open.
* j) a second settle has no entries to end and signals nothing; a fresh
  python process reads the same answers from the same directory.
* the vanished shell: a reaped pid makes open_record raise
  EpisodeRegistryError, not the raw ProcessLookupError.

Real processes where needed; each is cleaned up in a ``finally`` by its own
Popen object (or via the function under test for the groups it ends; the
members that may never be signalled are self-terminating sleeps).  No
sleep in one test exceeds 5 seconds; waits poll with a limit.
"""

from __future__ import annotations

import asyncio
import asyncio.subprocess
import contextlib
import json
import os
import signal
import select
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from lh_harness.environment.local import LocalEnvironment
from lh_harness.utils import episode_registry as reg

_SRC = str((Path(__file__).resolve().parent.parent / "src").resolve())


@pytest.fixture(autouse=True)
def _registry_off():
    # Off is the default; make it explicit so case order never contaminates.
    reg.configure_episode_registry(None, None)
    yield
    reg.configure_episode_registry(None, None)


def _wait_for_line(proc: subprocess.Popen, marker: str, timeout: float = 10.0) -> str:
    """Read the child's stdout until ``marker`` appears or the limit passes."""
    deadline = time.monotonic() + timeout
    lines: list[str] = []
    while time.monotonic() < deadline:
        ready, _, _ = select.select([proc.stdout], [], [], 0.1)
        if ready:
            line = proc.stdout.readline()
            if line == "":
                break
            lines.append(line.rstrip("\n"))
            if marker in line:
                return line.rstrip("\n")
        if proc.poll() is not None and not ready:
            break
    return lines[-1] if lines else ""


def _child_code(patch_block: str, directory: str, run_id: str, command: str) -> str:
    """A real python worker: configure the registry, patch the durable write
    seam, then run the command through LocalEnvironment.exec."""
    return f"""
import os, sys
sys.path.insert(0, {repr(_SRC)})
import lh_harness.utils.episode_registry as reg
reg.configure_episode_registry({directory!r}, {run_id!r})
{patch_block}
print("READY", flush=True)
import asyncio
from lh_harness.environment.local import LocalEnvironment
env = LocalEnvironment({str(Path(directory).parent)!r})
try:
    asyncio.run(env.exec({command!r}, timeout=10))
    print("NO-EXC", flush=True)
    sys.exit(30)
except reg.EpisodeRegistryError:
    print("REG-EXC", flush=True)
    sys.exit(0)
except Exception as exc:
    print("OTHER-EXC " + type(exc).__name__, flush=True)
    sys.exit(31)
"""


def _run_child(code: str, cwd: Path) -> tuple[int, str]:
    """Run the child with its own Popen; always reap and kill in a finally."""
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(cwd),
    )
    try:
        ready_line = _wait_for_line(proc, "READY", timeout=15.0)
        out = ready_line
        try:
            out += proc.stdout.read()
        except Exception:
            pass
        rc = proc.wait(timeout=15)
        return rc, out
    finally:
        if proc.poll() is None:
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.close()


@pytest.mark.asyncio
async def test_a_registry_off_is_byte_for_byte(tmp_path: Path) -> None:
    os.environ.pop(reg.EPISODE_ID_ENV, None)
    captured: dict = {}
    real_create = asyncio.create_subprocess_shell

    async def recording(command, *args, **kwargs):
        captured["command"] = command
        captured["args"] = args
        captured["kwargs"] = dict(kwargs)
        return await real_create(command, *args, **kwargs)

    env = LocalEnvironment(str(tmp_path))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(asyncio, "create_subprocess_shell", recording)
        result = await env.exec("echo off-on", timeout=15)
    assert result.stdout == "off-on\n"
    assert result.exit_code == 0
    assert captured["command"] == "echo off-on"
    assert captured["args"] == ()
    assert "stdin" not in captured["kwargs"], "registry off must not add a stdin"
    assert captured["kwargs"].get("env", {}).get(reg.EPISODE_ID_ENV) is None


@pytest.mark.asyncio
async def test_b_registry_on_runs_and_lifecycle(tmp_path: Path) -> None:
    registry_dir = tmp_path / "reg"
    reg.configure_episode_registry(str(registry_dir), "run-b")
    env = LocalEnvironment(str(tmp_path))

    # 1) normal run: output and exit code as without the registry; the
    #    command's stdin is empty (the probe file stays empty).
    probe = tmp_path / "stdin_probe"
    result = await env.exec(f"cat > {probe}; echo hello", timeout=15)
    assert result.stdout == "hello\n"
    assert result.exit_code == 0
    assert probe.read_text() == "", "the command's stdin must be empty"
    records = sorted(p.name for p in registry_dir.glob("*.json"))
    assert len(records) == 1
    record = json.loads((registry_dir / records[0]).read_text())
    assert records[0] == record["episode_id"] + ".json"
    assert set(record) == {
        "version", "run_id", "episode_id", "pid", "pgid", "sid",
        "start_ticks", "boot_id", "state", "opened_at", "cgroup",
    }
    assert record["version"] == 1
    assert record["run_id"] == "run-b"
    assert record["state"] == "ended"
    assert record["pgid"] == record["pid"]
    assert record["sid"] == record["pid"]
    assert isinstance(record["start_ticks"], str) and record["start_ticks"]

    # 2) timeout: the record still ends, the group is ended by exec itself.
    reg.configure_episode_registry(str(registry_dir / "t"), "run-b")
    timed = await env.exec("sleep 5", timeout=1)
    assert timed.termination_reason == "timeout"
    t_records = sorted(p.name for p in (registry_dir / "t").glob("*.json"))
    assert len(t_records) == 1
    assert json.loads((registry_dir / "t" / t_records[0]).read_text())["state"] == "ended"

    # 3) cancel: same, the record ends even when exec raises.
    reg.configure_episode_registry(str(registry_dir / "c"), "run-b")
    task = asyncio.get_event_loop().create_task(env.exec("sleep 5", timeout=30))
    await asyncio.sleep(0.3)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    c_records = sorted(p.name for p in (registry_dir / "c").glob("*.json"))
    assert len(c_records) == 1
    assert json.loads((registry_dir / "c" / c_records[0]).read_text())["state"] == "ended"


def test_c_command_never_runs_before_the_record_is_durable(tmp_path: Path) -> None:
    # c1) the durable write fails: the command (which would create a file)
    #     did not run, and EpisodeRegistryError comes out of exec.
    marker = tmp_path / "c1_marker"
    patch_c1 = (
        "def _poison(*a, **k):\n"
        "    raise OSError('durable write disabled')\n"
        "reg.durable_write_json = _poison\n"
    )
    code = _child_code(patch_c1, str(tmp_path / "reg"), "run-c", f"touch {marker}")
    rc, out = _run_child(code, tmp_path)
    assert "READY" in out, out
    assert "REG-EXC" in out, out
    assert rc == 0, out
    assert not marker.exists(), "the command ran although the record is not durable"

    # c2) at the moment the write is attempted, no record file exists yet.
    side = tmp_path / "c2_probe"
    patch_c2 = (
        f"def _probe(path, payload):\n"
        f"    with open({str(side)!r}, 'w') as fh:\n"
        f"        fh.write(str(os.path.exists(str(path))))\n"
        f"    raise OSError('durable write disabled')\n"
        f"reg.durable_write_json = _probe\n"
    )
    marker2 = tmp_path / "c2_marker"
    code2 = _child_code(patch_c2, str(tmp_path / "reg2"), "run-c", f"touch {marker2}")
    rc2, out2 = _run_child(code2, tmp_path)
    assert "READY" in out2, out2
    assert "REG-EXC" in out2, out2
    assert rc2 == 0, out2
    assert side.read_text() == "False", "a record file existed before the write"
    assert not marker2.exists()


def test_d_worker_dies_before_the_release(tmp_path: Path) -> None:
    # The worker's durable write kills the worker (os._exit(1)): the child
    # shell then reads end of file and exits 97 without running anything.
    marker = tmp_path / "d_marker"
    patch_d = (
        "def _die(*a, **k):\n"
        "    os._exit(1)\n"
        "reg.durable_write_json = _die\n"
    )
    code = _child_code(patch_d, str(tmp_path / "reg"), "run-d", f"touch {marker}")
    rc, out = _run_child(code, tmp_path)
    assert "READY" in out, out
    assert rc == 1, f"the worker must die in the durable write, got {rc}: {out}"
    time.sleep(1.0)
    assert not marker.exists(), "the command ran although the worker died first"


# ---------------------------------------------------------------------------
# Round 3, cases e-j and the vanished shell: RED on head d94a1ee while
# settle_lost_episodes is still missing and open_record still lets the raw
# ProcessLookupError out of os.getpgid / os.getsid.
# ---------------------------------------------------------------------------

_REAL_BOOT_ID = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
_FAKE_BOOT_ID = uuid.uuid4().hex


def _proc_state(pid: int) -> str | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(errors="replace")
    except OSError:
        return None
    closing = raw.rfind(")")
    return raw[closing + 2 :].split()[0] if closing >= 0 else None


def _read_record(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _find_entry(report, episode_id: str) -> dict:
    hits = [entry for entry in report.entries if entry["episode_id"] == episode_id]
    assert len(hits) == 1, f"exactly one entry expected for {episode_id}: {report}"
    return hits[0]


def _settle(directory, run_id, grace_seconds=0.5, timeout_seconds=4.0):
    """Call the function under test; it must never raise for a bad record."""
    return reg.settle_lost_episodes(
        directory, run_id, grace_seconds=grace_seconds, timeout_seconds=timeout_seconds
    )


def _group_members(pgid: int) -> list[int]:
    """Non-zombie processes in group ``pgid`` from one /proc scan."""
    members = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            raw = Path(f"/proc/{name}/stat").read_text(errors="replace")
        except OSError:
            continue
        closing = raw.rfind(")")
        if closing >= 0:
            fields = raw[closing + 2 :].split()
            if len(fields) > 3 and fields[0] != "Z" and fields[2] == str(pgid):
                members.append(int(name))
    return members


def _late_worker_code(directory: str, run_id: str, command: str, sleep_seconds: float) -> str:
    """A worker with the registry on and the REAL durable write: it pumps its
    own event loop for ``sleep_seconds`` so exec really spawns, records and
    releases the gate, then dies (os._exit(42)); the shell keeps running
    ``command`` on, so its group outlives the worker and is lost, exactly
    like the measured build-24240242 incident."""
    return f"""
import os, sys
sys.path.insert(0, {repr(_SRC)})
import lh_harness.utils.episode_registry as reg
reg.configure_episode_registry({directory!r}, {run_id!r})
print("READY", flush=True)
import asyncio, time
from lh_harness.environment.local import LocalEnvironment
env = LocalEnvironment({str(Path(directory).parent)!r})
loop = asyncio.new_event_loop()
task = loop.create_task(env.exec({command!r}, timeout=60))
deadline = time.monotonic() + {sleep_seconds}
while time.monotonic() < deadline:
    loop.run_until_complete(asyncio.sleep(0.05))
    if task.done():
        break
os._exit(42)
"""


def _worker(directory: str, run_id: str, command: str, sleep_seconds: float):
    """Run the late worker; its Popen object is reaped in a finally."""
    proc = subprocess.Popen(
        [sys.executable, "-c", _late_worker_code(str(directory), run_id, command, sleep_seconds)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert _wait_for_line(proc, "READY", timeout=15.0)
        proc.wait(timeout=15)
        assert proc.returncode == 42, f"the worker must die at the release, got {proc.returncode}"
    finally:
        if proc.poll() is None:
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            with contextlib.suppress(Exception):
                stream.close()


def _record(episode_id, run_id, pid, pgid, sid, start_ticks="1", boot_id=None, state="open", cgroup=""):
    record = {
        "version": 1,
        "run_id": run_id,
        "episode_id": episode_id,
        "pid": pid,
        "pgid": pgid,
        "sid": sid,
        "start_ticks": start_ticks,
        "boot_id": boot_id if boot_id is not None else _REAL_BOOT_ID,
        "state": state,
        "opened_at": "2026-12-29T00:00:00+00:00",
    }
    # The ``cgroup`` key is OPTIONAL (D2): a record written before the key
    # existed parses and reads as an unknown cgroup.  A default factory
    # record therefore keeps the ten-key shape it always had, and only a
    # record that NAMES a cgroup carries the key.
    if cgroup:
        record["cgroup"] = cgroup
    return record


def _write_records(directory: Path, records: list) -> list[str]:
    """Write one JSON record per episode id into a fresh directory."""
    directory.mkdir()
    lines = [reg.INDEX_HEADER, *(record["episode_id"] for record in records), ""]
    for path in reg._indexes(directory):
        path.write_text("\n".join(lines))
    for record in records:
        (directory / f"{record['episode_id']}.json").write_text(json.dumps(record))
    return [record["episode_id"] for record in records]


def _forbid_kill(mp: pytest.MonkeyPatch) -> list:
    """No signal may leave the settle; a call is recorded and nothing is ended."""
    calls: list = []
    mp.setattr(reg, "_signal", lambda record, members, number: calls.append(record["pgid"]))
    return calls


@contextlib.contextmanager
def _group(code: str, env: dict | None = None):
    """A process of this test in its own session; its whole group is ended afterwards."""
    proc = subprocess.Popen(["/bin/sh", "-c", code], start_new_session=True, env=env, stdout=subprocess.PIPE, text=True)
    try:
        yield proc
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        proc.stdout.close()


def _ticks(pid: int) -> str:
    raw = Path(f"/proc/{pid}/stat").read_text(errors="replace")
    return raw[raw.rfind(")") + 2 :].split()[19]


def _only(directory: Path) -> Path:
    paths = list(directory.glob("*.json"))
    assert len(paths) == 1, paths
    return paths[0]


def _until(check, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return bool(check())


def test_e_late_worker_is_ended_by_the_settle(tmp_path: Path) -> None:
    # The worker dies after 1 s; its shell owes the file at 3 s.
    for name, settle in (("with", True), ("without", False)):
        directory, marker = tmp_path / name, tmp_path / f"{name}.effect"
        _worker(directory, "run-e", f"sleep 3; echo late > '{marker}'", 1.0)
        path = _only(directory)
        record = _read_record(path)
        assert record["state"] == "open" and _group_members(record["pgid"]), "the shell did not outlive its worker"
        if settle:
            report = _settle(directory, "run-e")
            assert report.ok and _find_entry(report, record["episode_id"])["outcome"] == "ended", report
            assert _group_members(record["pgid"]) == [] and _read_record(path)["state"] == "ended"
            assert not _until(marker.exists, 4.0), "the ended shell still made its effect"
        else:
            # Counter proof: nothing but the settle stops it.
            assert _until(marker.exists, 5.0), "the setup does not reproduce the lost shell"


def test_f_dead_leader_is_proven_only_by_the_variable(tmp_path: Path) -> None:
    for tag, value, outcome in (("same", None, "ended"), ("none", "", "unproven"), ("longer", "x", "unproven")):
        episode, directory = uuid.uuid4().hex, tmp_path / tag
        env = {"PATH": os.environ["PATH"]}
        if value != "":
            env[reg.EPISODE_ID_ENV] = episode + (value or "")
        with _group("sleep 30 >/dev/null & echo $!", env) as proc:
            child = int(proc.stdout.readline())
            ticks = _ticks(proc.pid) if Path(f"/proc/{proc.pid}/stat").exists() else "1"
            assert _until(lambda: _proc_state(proc.pid) in (None, "Z"), 5.0)
            _write_records(directory, [_record(episode, "run-f", proc.pid, proc.pid, proc.pid, ticks)])
            report = _settle(directory, "run-f")
            assert _find_entry(report, episode)["outcome"] == outcome, (tag, report)
            assert report.ok is (outcome == "ended")
            alive = _proc_state(child) not in (None, "Z")
            assert alive is (outcome == "unproven"), tag
            assert _read_record(_only(directory))["state"] == ("ended" if outcome == "ended" else "open")


def test_g_reused_and_refused_are_never_signalled(tmp_path: Path, monkeypatch) -> None:
    calls = _forbid_kill(monkeypatch)
    with _group("sleep 30") as other:
        episode = uuid.uuid4().hex
        _write_records(tmp_path / "reused", [_record(episode, "r", other.pid, other.pid, other.pid, "1")])
        report = _settle(tmp_path / "reused", "r")
        assert _find_entry(report, episode)["outcome"] == "reused" and not report.ok
        me, group, session, above = os.getpid(), os.getpgid(0), os.getsid(0), os.getppid()
        cases = [(group, group, group), (session, session, session), (os.getpgid(above),) * 3, (1, 1, 1), (0, 0, 0),
                 (-1, -1, -1), (me, group, session), (other.pid, other.pid, session), (other.pid, group, other.pid)]
        ids = _write_records(tmp_path / "refused", [_record(uuid.uuid4().hex, "r", *c, _ticks(other.pid)) for c in cases])
        report = _settle(tmp_path / "refused", "r")
        got = [_find_entry(report, i)["outcome"] for i in ids]
        assert got == ["refused"] * len(cases) and not report.ok, got
        assert other.poll() is None
    assert calls == []


def test_h_broken_records_do_not_stop_the_good_one(tmp_path: Path) -> None:
    directory, far = tmp_path / "h", 4000000
    with _group("sleep 30") as proc:
        good = uuid.uuid4().hex
        _write_records(directory, [_record(good, "r", proc.pid, proc.pid, proc.pid, _ticks(proc.pid))])
        broken = []

        def put(text: str, name: str | None = None) -> None:
            broken.append(name or uuid.uuid4().hex)
            (directory / f"{broken[-1]}.json").write_text(text)

        for text in ("", "{", "[]", "null", "1", "[" * 100000):
            put(text)
        for key, value in (("version", 2), ("version", True), ("version", "1"), ("pid", True), ("pid", "7"), ("pid", 7.0),
                           ("pgid", None), ("sid", [1]), ("start_ticks", ""), ("start_ticks", 5), ("start_ticks", "x"),
                           ("boot_id", ""), ("boot_id", None), ("state", "OPEN"), ("state", None), ("run_id", "other"),
                           ("run_id", None), ("episode_id", "zz"), ("opened_at", 0), ("more", 1)):
            name = uuid.uuid4().hex
            put(json.dumps({**_record(name, "r", far, far, far), key: value}), name)
        for key in _record("x", "r", far, far, far):
            name = uuid.uuid4().hex
            put(json.dumps({k: v for k, v in _record(name, "r", far, far, far).items() if k != key}), name)
        report = _settle(directory, "r")
        assert {_find_entry(report, name)["outcome"] for name in broken} == {"invalid"}, report
        assert _find_entry(report, good)["outcome"] == "ended" and not report.ok
        assert len(report.entries) == len(broken) + 1
        assert _until(lambda: _group_members(proc.pid) == [], 2.0)


def test_i_rebooted_survived_and_unreadable(tmp_path: Path, monkeypatch) -> None:
    calls = _forbid_kill(monkeypatch)
    with _group("sleep 30") as proc:
        ids = [uuid.uuid4().hex for _ in range(2)]
        args = ("r", proc.pid, proc.pid, proc.pid, _ticks(proc.pid))
        _write_records(tmp_path / "boot", [_record(ids[0], *args, boot_id=_FAKE_BOOT_ID)])
        report = _settle(tmp_path / "boot", "r")
        assert _find_entry(report, ids[0])["outcome"] == "rebooted" and report.ok and calls == []

        _write_records(tmp_path / "stays", [_record(ids[1], *args)])
        report = _settle(tmp_path / "stays", "r", timeout_seconds=0.5)
        assert _find_entry(report, ids[1])["outcome"] == "survived" and not report.ok
        assert set(calls) == {proc.pid} and _read_record(_only(tmp_path / "stays"))["state"] == "open"

        calls.clear()
        real = os.listdir

        def refuse(path="."):
            if str(path) == "/proc":
                raise PermissionError("no")
            return real(path)

        monkeypatch.setattr(reg.os, "listdir", refuse)
        report = _settle(tmp_path / "stays", "r")
        assert _find_entry(report, ids[1])["outcome"] == "unreadable" and not report.ok and calls == []


def test_j_settling_twice_and_in_a_fresh_process(tmp_path: Path) -> None:
    directory, episode = tmp_path / "j", uuid.uuid4().hex
    _write_records(directory, [_record(episode, "r", 4000000, 4000000, 4000000)])
    code = (f"import sys; sys.path.insert(0, {_SRC!r}); import lh_harness.utils.episode_registry as r; "
            f"x = r.settle_lost_episodes({str(directory)!r}, 'r'); print(x.ok, [e['outcome'] for e in x.entries])")

    def fresh() -> str:
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30, check=True).stdout.strip()

    assert fresh() == "True ['gone']"
    assert fresh() == "True []"
    second = _settle(directory, "r")
    assert second.ok and second.entries == ()
    missing = _settle(tmp_path / "nowhere", "r")
    assert missing.ok and missing.reason == "no registry"


def test_k_a_term_ignoring_group_is_ended_and_its_children_too(tmp_path: Path) -> None:
    with _group("trap '' TERM; sleep 30 & sleep 30 & echo up; wait; sleep 30") as proc:
        assert proc.stdout.readline().strip() == "up"
        episode = uuid.uuid4().hex
        _write_records(tmp_path / "k", [_record(episode, "r", proc.pid, proc.pid, proc.pid, _ticks(proc.pid))])
        report = _settle(tmp_path / "k", "r", grace_seconds=0.3)
        assert _find_entry(report, episode)["outcome"] == "ended" and report.ok
        assert _group_members(proc.pid) == []


def test_l_a_fork_behind_the_reader_is_not_gone(tmp_path: Path, monkeypatch) -> None:
    """/proc is read one by one: the first reading misses a member that is there."""
    with _group("sleep 30 >/dev/null & echo $!") as proc:
        child = int(proc.stdout.readline())
        assert _until(lambda: _proc_state(proc.pid) in (None, "Z"), 5.0)
        real, misses = reg._scan, [1]

        def late():
            found = real()
            if misses:
                misses.pop()
                return {pid: p for pid, p in found.items() if p.pgid != proc.pid}
            return found

        monkeypatch.setattr(reg, "_scan", late)
        episode = uuid.uuid4().hex
        _write_records(tmp_path / "l", [_record(episode, "r", proc.pid, proc.pid, proc.pid, _ticks(proc.pid))])
        report = _settle(tmp_path / "l", "r")
        assert not misses and _find_entry(report, episode)["outcome"] == "unproven" and not report.ok
        assert _proc_state(child) not in (None, "Z")


_CHAIN = """
import os, sys
sys.stdin.readline()
while True:
    if os.fork():
        os._exit(0)
    os.write(1, b"%d\\n" % os.getpid())
    if not os.read(0, 1):
        os._exit(0)
"""


def test_l2_a_chain_of_forks_never_hides_behind_the_listing(tmp_path: Path, monkeypatch) -> None:
    """Review 8200564719, 1: at every listing the living member is one born after it, its parent is gone."""
    proc = subprocess.Popen([sys.executable, "-c", _CHAIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True, bufsize=0)
    record = _record("e", "r", proc.pid, proc.pid, proc.pid, _ticks(proc.pid))
    real, births = reg._scan, []

    def step() -> int:
        proc.stdin.write(b"\n")
        births.append(int(proc.stdout.readline()))
        return births[-1]

    def late():
        newest = step()
        return {pid: p for pid, p in real().items() if pid != newest}

    try:
        step()
        proc.wait(timeout=5)
        monkeypatch.setattr(reg, "_scan", late)
        for _ in range(5):
            outcome, members = reg._survey(record)
            assert outcome == "unproven" and [m.pid for m in members] == [births[-1]]
        monkeypatch.setattr(reg, "_scan", real)
        proc.stdin.close()
        assert _until(lambda: _proc_state(births[-1]) in (None, "Z"), 5.0)
        assert reg._survey(record) == ("gone", [])
    finally:
        for pid in _group_members(proc.pid):
            os.kill(pid, signal.SIGKILL)


def test_l3_births_all_around_do_not_make_a_doubt() -> None:
    """A busy host: a group that is gone is still seen as gone."""
    noise = [subprocess.Popen(["/bin/sh", "-c", "while :; do /bin/true; done"], start_new_session=True) for _ in range(3)]
    try:
        with _group("exit 0") as proc:
            assert _until(lambda: _proc_state(proc.pid) == "Z", 5.0)
            record = _record("e", "r", proc.pid, proc.pid, proc.pid, _ticks(proc.pid))
            assert [reg._survey(record)[0] for _ in range(20)] == ["gone"] * 20
    finally:
        for shell in noise:
            os.killpg(shell.pid, signal.SIGKILL)
            shell.wait()


def test_l3b_births_that_never_end_are_a_doubt(monkeypatch) -> None:
    with _group("exit 0") as proc:
        assert _until(lambda: _proc_state(proc.pid) == "Z", 5.0)
        numbers = iter(range(3 * 10**6, 4 * 10**6))
        monkeypatch.setattr(reg, "_last_pid", lambda: next(numbers))
        with pytest.raises(reg._ScanError):
            reg._survey(_record("e", "r", proc.pid, proc.pid, proc.pid, _ticks(proc.pid)), 0.1)


@pytest.mark.parametrize("copy", [0, 1])
@pytest.mark.parametrize("loss", ["gone", "header only", "empty"])
def test_l4_one_lost_copy_of_the_index_is_seen(tmp_path: Path, copy: int, loss: str) -> None:
    directory = tmp_path / "l4"
    with _group("sleep 30") as proc:
        [episode] = _write_records(directory, [_record("a" * 32, "r", proc.pid, proc.pid, proc.pid, _ticks(proc.pid))])
        (directory / f"{episode}.json").unlink()
        path = reg._indexes(directory)[copy]
        if loss == "gone":
            path.unlink()
        else:
            path.write_text(reg.INDEX_HEADER + "\n" if loss == "header only" else "")
        assert not _settle(directory, "r").ok and proc.poll() is None


async def _exec_once(directory: Path, workspace: Path) -> None:
    reg.configure_episode_registry(directory, "r")
    try:
        await LocalEnvironment(str(workspace)).exec("true", timeout=10)
    finally:
        reg.configure_episode_registry(None, None)


@pytest.mark.asyncio
async def test_l6_no_process_exists_before_it_is_announced(tmp_path: Path, monkeypatch) -> None:
    """Review 8201383375: a worker that dies between the start and the record."""
    from lh_harness.environment import local

    real, seen = local.open_record, []

    def at_the_record(pid, episode_id):
        seen.append(_settle(tmp_path / "l6", "r"))
        return real(pid, episode_id)

    monkeypatch.setattr(local, "open_record", at_the_record)
    await _exec_once(tmp_path / "l6", tmp_path)
    assert [r.ok for r in seen] == [False] and "missing" in seen[0].reason
    assert _settle(tmp_path / "l6", "r").ok


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["no process", "no record", "no withdrawal"])
async def test_l7_what_never_ran_is_withdrawn(tmp_path: Path, monkeypatch, way: str) -> None:
    from lh_harness.environment import local

    async def no_process(*args, **kwargs):
        raise OSError("no process today")

    def no_record(pid, episode_id):
        raise reg.EpisodeRegistryError("no record today")

    if way == "no process":
        monkeypatch.setattr(local.asyncio, "create_subprocess_shell", no_process)
    else:
        monkeypatch.setattr(local, "open_record", no_record)
    if way == "no withdrawal":
        monkeypatch.setattr(local, "withdraw_episode", lambda episode_id: None)
    with pytest.raises((OSError, reg.EpisodeRegistryError)):
        await _exec_once(tmp_path / "l7", tmp_path)
    assert _settle(tmp_path / "l7", "r").ok is (way != "no withdrawal")


def test_l8_withdrawal_in_only_one_copy_leaves_doubt(tmp_path: Path) -> None:
    """A withdrawal seen in only one copy does not take the announcement back.

    One copy of the index was lost, cut or rebuilt; the other still holds the
    announcement.  A withdrawal that only one copy carries may be the work of a
    half finished write, so the id stays announced and the doubt stands.
    """
    directory = tmp_path / "l8"
    episode_id = uuid.uuid4().hex
    outer, inner = reg._indexes(directory)
    outer.parent.mkdir(parents=True, exist_ok=True)
    inner.parent.mkdir(parents=True, exist_ok=True)
    outer.write_text(f"{reg.INDEX_HEADER}\n{episode_id}\n-{episode_id}\n")
    inner.write_text(f"{reg.INDEX_HEADER}\n{episode_id}\n")
    report = _settle(directory, "r")
    assert report.ok is False
    assert report.reason == f"{episode_id} missing"


def test_l5_nothing_announced_is_settled(tmp_path: Path) -> None:
    """The worker died before its first command: the gate never opened."""
    reg.configure_episode_registry(tmp_path / "l5", "r")
    reg.configure_episode_registry(None, None)
    assert _settle(tmp_path / "l5", "r").ok


def test_m_a_signal_reaches_only_the_process_it_was_proven_for() -> None:
    with _group("sleep 30") as proc:
        record = _record("e", "r", proc.pid, proc.pid, proc.pid, _ticks(proc.pid))
        other = reg._Process(proc.pid, 1, proc.pid, proc.pid, "1", False)  # the number was given to somebody else
        reg._signal(record, [other], signal.SIGKILL)
        reg._signal({**record, "pgid": 1, "sid": 1}, [reg._read_process(proc.pid)], signal.SIGKILL)
        time.sleep(0.2)
        assert proc.poll() is None, "a process that was not the proven one was signalled"


def test_n_a_refused_signal_is_a_doubt(tmp_path: Path, monkeypatch) -> None:
    def refuse(*a):
        raise PermissionError("no")

    with _group("sleep 0.4") as proc:
        monkeypatch.setattr(reg.signal, "pidfd_send_signal", refuse)
        episode = uuid.uuid4().hex
        _write_records(tmp_path / "n", [_record(episode, "r", proc.pid, proc.pid, proc.pid, _ticks(proc.pid))])
        report = _settle(tmp_path / "n", "r")
        # It ends by itself a moment later; that is not our ending.
        assert _find_entry(report, episode)["outcome"] == "unreadable" and not report.ok


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["timeout", "stall", "cancel"])
async def test_o_a_child_that_survives_the_cleanup_keeps_the_record_open(tmp_path: Path, way: str) -> None:
    directory, pidfile = tmp_path / "o", tmp_path / "child"
    reg.configure_episode_registry(directory, "r")
    # The leader ends on SIGTERM, its child ignores it.
    command = f"(trap '' TERM; echo $$ > /dev/null; sleep 30) >/dev/null 2>&1 & echo $! > '{pidfile}'; wait"
    options = {"timeout": 1} if way == "timeout" else {"timeout": 60, "no_output_stall_seconds": 1} if way == "stall" else {"timeout": 60}
    task = asyncio.ensure_future(LocalEnvironment(str(tmp_path)).exec(command, **options))
    try:
        for _ in range(100):
            if pidfile.exists() and pidfile.read_text().strip():
                break
            await asyncio.sleep(0.05)
        if way == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task).termination_reason == way
        record = _read_record(_only(directory))
        assert _group_members(record["pgid"]), "the setup has no survivor"
        assert record["state"] == "open", "a living child was forgotten"
        report = _settle(directory, "r")
        assert report.ok and _find_entry(report, record["episode_id"])["outcome"] == "ended"
        assert _group_members(record["pgid"]) == []
    finally:
        reg.configure_episode_registry(None, None)
        for pid in _group_members(_read_record(_only(directory))["pgid"]):
            os.kill(pid, signal.SIGKILL)


def test_p_a_failed_sweep_of_the_isolated_user_stays_a_doubt(tmp_path: Path) -> None:
    directory = tmp_path / "p"
    reg.configure_episode_registry(directory, "r")
    with _group("sleep 30") as proc:
        record = reg.open_record(proc.pid, uuid.uuid4().hex)
        reg.end_record(record, ended_by_itself=False, unclean=True)
    reg.configure_episode_registry(None, None)
    report = _settle(directory, "r")
    assert _find_entry(report, record["episode_id"])["outcome"] == "unclean" and not report.ok


def test_vanished_shell_is_an_episode_registry_error(tmp_path: Path) -> None:
    # The shell is gone before the record is built: its reap is done first,
    # so os.getpgid / os.getsid raise ProcessLookupError deterministically,
    # and open_record must answer EpisodeRegistryError instead.
    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(0)"])
    try:
        proc.wait(timeout=15)
        reg.configure_episode_registry(tmp_path / "reg_v", "run-v")
        with pytest.raises(reg.EpisodeRegistryError):
            reg.open_record(proc.pid, uuid.uuid4().hex)
        assert sorted((tmp_path / "reg_v").glob("*.json")) == []
    finally:
        if proc.poll() is None:
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)

