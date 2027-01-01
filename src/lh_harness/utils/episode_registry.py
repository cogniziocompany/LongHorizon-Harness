"""Durable identity of role processes (easybutt0n-493, slice C, part 1).

``LocalEnvironment.exec`` writes one JSON record per episode BEFORE any of the
command may run, so the identity of a ``start_new_session=True`` shell
survives the worker dying.  It carries pid/pgid/sid, start ticks (field 22 of
``/proc/<pid>/stat``, read behind the last closing bracket as
``supervisor/service.py`` does) and the boot id -- never command text,
environment, or a path of a secret.

``settle_lost_episodes`` is the other half: a resume calls it BEFORE it moves a
record, asks a question or starts a successor.  It ends an open episode's group
only when the group is PROVEN to be the recorded one and reads back that no
member is left.  Any doubt is ``ok=False``.

Why not ``kill_process_group``: it signals a NUMBER, twice, and hides a refused
signal.  A group can end and its number be given to somebody else between the
proof and the signal.  Here every signal goes through a pidfd whose process is
compared with the record AFTER the pidfd is open, so it can not reach another
one, and a refused signal is a doubt.

What this can NOT do: a process that left its group AND its session is not
found; an effect that was already sent out can not be taken back; and it is no
exactly-once guarantee for a free shell command.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import threading
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

EPISODE_ID_ENV = "LH_HARNESS_EPISODE_ID"

#: The gate prepended to a gated command: nothing runs before the release line
#: arrives on the child's stdin; end of file without it ends the shell with
#: exit 97 without running anything.
GATE_LINE = "IFS= read -r _ || exit 97; exec </dev/null"


#: A header, then one episode id per line, append-only, in the registry directory.
INDEX_NAME = "index.txt"
INDEX_HEADER = "lh-harness episodes 1"
#: ``SettleReport.reason`` when there is no registry directory at all.
NO_REGISTRY = "no registry"


class EpisodeRegistryError(Exception):
    """The episode record could not be made durable before the gate opened."""


_lock = threading.Lock()
_directory: Path | None = None
_run_id: str | None = None


def configure_episode_registry(directory: Path | None, run_id: str | None) -> None:
    """Set this process's ONE registry setting; ``None`` switches it off.

    Off is the default.  A string directory is accepted and stored as a
    :class:`~pathlib.Path`; ``run_id`` is recorded verbatim, since a settle
    matches records against it.
    """
    global _directory, _run_id
    if directory is not None:
        # From here on a missing registry or index is a visible loss.
        _start_index(Path(directory))
    with _lock:
        _directory = None if directory is None else Path(directory)
        _run_id = None if directory is None else run_id


def is_configured() -> bool:
    """True when the registry is on in this process."""
    with _lock:
        return _directory is not None


def _start_ticks(pid: int) -> str | None:
    """Field 22 of ``/proc/<pid>/stat`` as text, or None when unreadable.

    Read behind the LAST closing bracket, as ``service.py::_pid_start_identity``
    does: the executable name may hold spaces and parentheses.  Field 22 is
    index 19 of the fields after it.
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    closing = raw.rfind(")")
    if closing < 0:
        return None
    fields = raw[closing + 2 :].split()
    if len(fields) > 19 and fields[19]:
        return fields[19]
    return None


def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None


def _cgroup_of_pid(pid: int) -> str | None:
    """The cgroup v2 path of ``pid``, from the ``0::`` line of ``/proc/<pid>/cgroup``.

    Only the ``0::`` line names the unified (v2) hierarchy; the v1 lines name
    other controllers and are not this path.  ``None`` when the file is
    unreadable or names no unified line.
    """
    try:
        raw = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in raw.splitlines():
        if line.startswith("0::"):
            return line[3:]
    return None


def _direct_child_of(base: str | None, path: str | None) -> bool:
    """Whether ``path`` is a DIRECT CHILD of ``base``: exactly one component below.
    Never the base itself, never the root, never a grandchild.  An empty or
    absent ``base`` or ``path`` is never a match: a guess is worse than a
    known absence.

    A path component of ``..`` or ``.`` is REFUSED, and so is an empty
    component: a path is never resolved, so ``/base/..`` would name the base
    itself and ``/base//child`` would name something the kernel never
    resolves.  Only a plain name is a direct child.
    """
    if not base or not path:
        return False
    base = base.rstrip("/")
    prefix = f"{base}/"
    if not path.startswith(prefix):
        return False
    remainder = path[len(prefix) :]
    if not remainder or "/" in remainder:
        return False
    return remainder not in (".", "..")


def _leader_cgroup(pid: int) -> str:
    """The cgroup of the leader, when it is a direct child of the worker's base.

    The build puts every worker of a run into a cgroup of its own, and
    everything the worker spawns lands there with it: one cgroup per RUN
    holds every process of the run, in whatever session.  A leader whose
    cgroup is NOT a direct child of that base -- no delegation, the log-only
    plan, a scope launch outside the subtree -- is recorded with ``""``, a
    known absence.  Never a guess.
    """
    try:
        from lh_harness import worker_isolation
    except ImportError:  # pragma: no cover - the module is always present
        return ""
    base = worker_isolation._worker_cgroup_base()
    path = _cgroup_of_pid(pid)
    if not _direct_child_of(base, path):
        return ""
    return path or ""


def _read_cgroup_procs(path: str) -> list[int] | None:
    """The kernel's own list of the pids in that cgroup; None when unreadable.

    ``cgroup.procs`` is read to EOF and every line is an int.  This is the
    membership the kernel keeps, not a list this build assembled: a process
    in another session or another process group is still a member when it is
    in this cgroup.
    """
    try:
        raw = (Path(_cgroup_root()) / path.strip("/") / "cgroup.procs").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return None
    pids = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            pids.append(int(line))
        except ValueError:
            return None
    return pids


def _cgroup_procs(path: str) -> list[int] | None:
    """The ENUMERATION reader: the members of that cgroup for the settle.

    It is called ONCE for a cgroup in a settle and its answer is shared by
    every record of that run, so two records of one run can never count
    different members.  The read-back after the end asks a DIFFERENT
    question and uses :func:`_cgroup_procs_now`.
    """
    return _read_cgroup_procs(path)


def _cgroup_procs_now(path: str) -> list[int] | None:
    """The kernel's list of that cgroup, read RIGHT NOW.

    The read-back after the end asks a new question: does the cgroup hold
    anybody still?  It is a SEPARATE read from the enumeration, so the
    enumeration of a run stays ONE reading shared by all its records, and
    two consecutive readings that are equal and empty can be waited for.
    """
    return _read_cgroup_procs(path)


def _cgroup_root() -> str:
    """Where the cgroup v2 hierarchy is mounted."""
    return "/sys/fs/cgroup"


def _cgroup_doubt(
    record: dict[str, Any], path: str, claimed: set[str], reading: _CgroupReading
) -> tuple[str | None, list[int]]:
    """What the recorded cgroup says about itself, and the members it names.

    The five checks of D4, in this order, all BEFORE any signal:

    * (a) the path is a DIRECT CHILD of the worker's cgroup base, and is
      named by NO record of ANOTHER run -- else ``refused``;
    * (b) ``cgroup.procs`` is readable and every member's own
      ``/proc/<pid>/cgroup`` names that same path -- else ``unreadable``;
    * (c) the run cgroup's ``cgroup.subtree_control`` is EMPTY -- else
      ``refused``: somebody inside could delegate downward;
    * (d) the service's own pid is NOT in that ``cgroup.procs`` -- else
      ``refused``: the settle would be ending itself.

    The second value is the kernel's OWN list of the members: the pids the
    kernel keeps for that cgroup, in whatever session or process group they
    are.  It is read ONCE and handed back, so the doubt and the count are
    made of the same reading.

    ``claimed`` holds the cgroup paths named by the records of OTHER runs.
    Several open records of the SAME run naming one cgroup is the normal
    multi-role shape, never a reason to refuse.
    """
    try:
        from lh_harness import worker_isolation
    except ImportError:  # pragma: no cover - the module is always present
        return "unreadable", []
    base = worker_isolation._worker_cgroup_base()
    if not _direct_child_of(base, path):
        return "refused", []
    if path in claimed:
        return "refused", []
    pids = reading.members(path)
    if pids is None:
        return "unreadable", []
    for pid in pids:
        if _cgroup_of_pid(pid) != path:
            # A member that is not in the cgroup that named it: the list and
            # the kernel disagree, so the settle cannot say what it looks at.
            return "unreadable", []
    subtree = Path(_cgroup_root()) / path.strip("/") / "cgroup.subtree_control"
    try:
        enabled = subtree.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "unreadable", []
    if enabled:
        return "refused", []
    if os.getpid() in pids:
        return "refused", []
    return None, pids


class _CgroupReading:
    """The kernel's own list of a run's cgroup, read ONCE for the settle.

    A run has ONE cgroup and several records may name it.  The members are
    read once and the reading is shared, so two records of one run cannot
    count different members: the doubt and the count are made of the same
    reading, and a member that moves between two readings cannot slip
    between them.
    """

    def __init__(self) -> None:
        self._readings: dict[str, list[int] | None] = {}

    def members(self, path: str) -> list[int] | None:
        """The pids the kernel lists for ``path``; None when unreadable."""
        if path not in self._readings:
            self._readings[path] = _cgroup_procs(path)
        return self._readings[path]


def durable_write_json(path: object, payload: dict) -> None:
    """Make ``payload`` durable at ``path``; the seam the tests patch.

    The control-bus atomic-write form: a temporary sibling in the target
    directory is written and fsynced, moved over the destination with
    ``os.replace``, and the directory is fsynced -- a killed writer leaves the
    old record or nothing, never a partial one.
    """
    path = Path(path)
    payload_bytes = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(payload_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if fd is not None:
            os.close(fd)
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _indexes(directory: Path) -> tuple[Path, Path]:
    """The two copies of the index: beside the registry, and in it.

    One of them lost, cut or rebuilt is seen by the other.
    """
    return directory.with_name(f"{directory.name}.index"), directory / INDEX_NAME


def _start_index(directory: Path) -> None:
    """Create directory and both indexes, durable; an existing index is left alone."""
    directory.parent.mkdir(parents=True, exist_ok=True)
    for path in _indexes(directory):
        path.parent.mkdir(exist_ok=True)
        if path.exists():
            continue
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0), 0o600)
        try:
            os.write(fd, f"{INDEX_HEADER}\n".encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path)
        _sync_directory(path.parent)
    _sync_directory(directory.parent)


def _announce(directory: Path, episode_id: str) -> None:
    """Append one line to both indexes, durable."""
    for path in _indexes(directory):
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_CLOEXEC", 0))
        try:
            os.write(fd, f"{episode_id}\n".encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)


def announce_episode() -> str:
    """A new episode id, durable in the index BEFORE its process is started.

    So there is no moment with a process nobody knows of: a worker that dies
    between this and the record leaves an id without a record, a visible doubt.
    """
    with _lock:
        directory = _directory
    if directory is None:
        raise RuntimeError("the episode registry is not configured")
    episode_id = uuid.uuid4().hex
    try:
        _announce(directory, episode_id)
    except OSError as exc:
        raise EpisodeRegistryError(f"the episode could not be announced ({type(exc).__name__})") from exc
    return episode_id


def withdraw_episode(episode_id: str) -> None:
    """Take an announcement back: its process never started, or was waited for behind a closed gate.

    A withdrawal that can not be written leaves the doubt standing.  A
    withdrawal that only one copy of the index carries leaves it standing too:
    both copies must carry the withdrawal before it takes the announcement back.
    """
    with _lock:
        directory = _directory
    if directory is not None:
        try:
            _announce(directory, f"-{episode_id}")
        except OSError as exc:
            logger.error("an episode announcement could not be withdrawn: %s", type(exc).__name__)


def _announced(directory: Path) -> list[str]:
    """Every id either copy names and no copy withdraws it; a copy that is not one raises ``_ScanError``.

    A withdrawal counts only when BOTH valid copies carry it: one copy that
    withdraws may be a half finished write, so the id stays announced and the
    doubt that its record is missing stands.
    """
    names: dict[str, None] = {}
    withdrawn: list[set[str]] = []
    for path in _indexes(directory):
        try:
            header, *lines = path.read_text(encoding="ascii", errors="replace").split("\n")
        except OSError as exc:
            raise _ScanError(f"the registry index is not readable ({type(exc).__name__})") from None
        if header != INDEX_HEADER:
            raise _ScanError("the registry index is not one")
        names.update(dict.fromkeys(line for line in lines if line))
        withdrawn.append({line[1:] for line in lines if line.startswith("-")})
    every_copy_withdrew = set.intersection(*withdrawn) if withdrawn else set()
    return [
        name
        for name in names
        if not name.startswith("-") and name not in every_copy_withdrew
    ]


def open_record(pid: int, episode_id: str) -> dict:
    """Build the ``state=open`` record for ``pid`` and make it durable.

    Durability IS the contract: the caller releases the gate only after this
    returns.  A write that cannot become durable raises
    :class:`EpisodeRegistryError`, which keeps the gate closed so nothing of
    the command runs.  ``episode_id`` comes from :func:`announce_episode`.
    """
    with _lock:
        directory, run_id = _directory, _run_id
    if directory is None:
        raise RuntimeError("the episode registry is not configured")
    try:
        pgid, sid = os.getpgid(pid), os.getsid(pid)
    except OSError as exc:
        raise EpisodeRegistryError(f"cannot durably identify pid {pid}: it is gone") from exc
    record = {
        "version": 1,
        "run_id": run_id,
        "episode_id": episode_id,
        "pid": pid,
        "pgid": pgid,
        "sid": sid,
        "start_ticks": _start_ticks(pid),
        "boot_id": _boot_id(),
        "state": "open",
        "opened_at": datetime.now(timezone.utc).isoformat(),
        # The cgroup of the leader, read and VERIFIED at open.  ``""`` is a
        # KNOWN absence: the leader is not in a direct child of the worker's
        # cgroup base, so the settle falls back to what it did before.  Never
        # a guess.
        "cgroup": _leader_cgroup(pid),
    }
    if record["start_ticks"] is None or record["boot_id"] is None:
        raise EpisodeRegistryError(
            f"cannot durably identify pid {pid}: start ticks or boot id unreadable"
        )
    try:
        durable_write_json(directory / f"{episode_id}.json", record)
    except Exception as exc:
        raise EpisodeRegistryError(
            f"the episode record for pid {pid} could not be made durable"
        ) from exc
    return record


def end_record(record: dict | None, *, ended_by_itself: bool = True, unclean: bool = False) -> None:
    """Close ``record``, durable; never raises.

    ``ended_by_itself``: the command finished; a child it left in the background
    on purpose is not this record's business.  Otherwise the group was killed,
    and the record is closed only when a fresh look finds nobody left; it stays
    ``open`` for a later settle when somebody is, or when nobody can say.
    ``unclean``: the sweep of the isolated executor user failed; no later look
    at the group can take that back.  A write failure is logged and leaves the
    record open, which is the safe side.
    """
    if record is None:
        return
    try:
        with _lock:
            directory = _directory
        if directory is None:
            raise OSError("the episode registry is no longer configured")
        state = "ended"
        if unclean:
            state = "unclean"
        elif not ended_by_itself:
            try:
                left = _survey(record)[0] != "gone"
            except _ScanError:
                left = True
            if left:
                logger.error("a killed episode still has processes; its record stays open")
                return
        durable_write_json(directory / f"{record['episode_id']}.json", {**record, "state": state})
    except Exception as exc:  # noqa: BLE001 - logged by contract, never raised
        logger.error("episode record could not be marked ended: %s", exc)


# --------------------------------------------------------------------------
# Settling what a killed worker left behind
# --------------------------------------------------------------------------

_RECORD_KEYS = frozenset(
    {
        "version", "run_id", "episode_id", "pid", "pgid", "sid", "start_ticks", "boot_id",
        "state", "opened_at", "cgroup",
    }
)
#: The keys a record may CARRY but does not have to: a record written before
#: the ``cgroup`` key existed parses, and reads as an unknown cgroup.
_OPTIONAL_RECORD_KEYS = frozenset({"cgroup"})
#: Outcomes after which a successor may start.  Everything else is a doubt.
_SETTLED = frozenset({"gone", "rebooted", "ended"})


class _ScanError(Exception):
    """``/proc`` could not be read completely; never the same as nobody there."""


@dataclass(frozen=True)
class SettleReport:
    """``ok`` is True only when every open episode is settled."""

    ok: bool
    entries: tuple[dict[str, Any], ...]
    reason: str


@dataclass(frozen=True)
class _Process:
    pid: int
    ppid: int
    pgid: int
    sid: int
    start_ticks: str
    zombie: bool


def _read_process(pid: int | str) -> _Process | None:
    """One process as it is now; None when it is gone."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError as exc:
        raise _ScanError(f"a process is not readable ({type(exc).__name__})") from None
    fields = raw[raw.rfind(")") + 2 :].split()
    if len(fields) < 20:
        raise _ScanError("a process entry is incomplete")
    return _Process(int(pid), int(fields[1]), int(fields[2]), int(fields[3]), fields[19], fields[0] in ("Z", "X"))


def _process_of(pid: int) -> _Process:
    """The process of that pid, for the signal line.

    The kernel's list of a cgroup gives NUMBERS.  A number alone is not
    enough to signal: the signal line re-proves the process by its start
    ticks, and those come from ``/proc``.  A pid that is gone by the time
    it is read has no start ticks and is therefore never signalled.
    """
    now = _read_process(pid)
    if now is None:
        raise _ScanError(f"a member of the run's cgroup could not be read ({pid})")
    return now


def _is_alive(pid: int) -> bool:
    """Whether a pid is a process that is still running.

    A ZOMBIE is not alive: it has ended and only its exit status is left.
    A pid that is gone, or whose entry is unreadable, is not alive either.
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError, OSError):
        return False
    fields = raw[raw.rfind(")") + 2 :].split()
    if not fields:
        return False
    return fields[0] not in ("Z", "X")


def _scan() -> dict[int, _Process]:
    """Every process, zombies included.  NOT one moment: it is read one by one."""
    try:
        names = os.listdir("/proc")
    except OSError as exc:
        raise _ScanError(f"/proc is not listable ({type(exc).__name__})") from None
    found = {int(name): _read_process(name) for name in names if name.isdigit()}
    return {pid: process for pid, process in found.items() if process is not None}


def _parse(path: Path, run_id: str) -> dict[str, Any] | None:
    """The record, or None when anything at all about it is not as written."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or not set(record) <= _RECORD_KEYS:
        return None
    if not _RECORD_KEYS - set(record) <= _OPTIONAL_RECORD_KEYS:
        return None
    if type(record["version"]) is not int or record["version"] != 1:
        return None
    if any(type(record[key]) is not int for key in ("pid", "pgid", "sid")):
        return None
    if any(not isinstance(record[key], str) or not record[key] for key in ("episode_id", "start_ticks", "boot_id", "opened_at")):
        return None
    if record["state"] not in ("open", "ended", "unclean") or not record["start_ticks"].isdigit():
        return None
    if record["run_id"] != run_id or record["episode_id"] != path.stem:
        return None
    if "cgroup" not in record:
        # A record written before the key existed: it parses, and its cgroup
        # is UNKNOWN.  Never invalid: the successor gate must not refuse
        # every old record.
        return {**record, "cgroup": ""}
    if not isinstance(record["cgroup"], str):
        return None
    return record


def _own_groups(processes: dict[int, _Process]) -> set[int]:
    """Groups and sessions of this process and of every ancestor."""
    own, pid = {0, 1}, os.getpid()
    while pid in processes:
        own.update((processes[pid].pgid, processes[pid].sid))
        if processes[pid].ppid == pid:
            break
        pid = processes[pid].ppid
    return own


def _carries_episode(pid: int, episode_id: str) -> bool:
    """Whether ``pid`` holds exactly this episode's variable; unreadable is no."""
    try:
        block = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return False
    return f"{EPISODE_ID_ENV}={episode_id}".encode() in block.split(b"\0")


def _belongs(record: dict[str, Any], process: _Process) -> bool:
    return process.pgid == record["pgid"] or process.sid == record["sid"]


def _group_exists(pgid: int) -> bool:
    """The kernel's own answer, in one moment, zombies included."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _last_pid() -> int:
    """The last pid the kernel gave out here."""
    try:
        return int(Path("/proc/sys/kernel/ns_last_pid").read_text(encoding="ascii"))
    except (OSError, ValueError) as exc:
        raise _ScanError(f"the kernel's last pid is not readable ({type(exc).__name__})") from None


def _is_process(pid: int) -> bool:
    """False for a thread, whose number answers in ``/proc`` as well."""
    try:
        return f"\nTgid:\t{pid}\n" in Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return False
    except OSError as exc:
        raise _ScanError(f"a process is not readable ({type(exc).__name__})") from None


def _complete_scan(deadline: float) -> dict[int, _Process]:
    """A reading that narrows the window in which somebody can hide.

    Who was born before it is in the listing.  Who was born during it has one of
    the pids given out since, and each of those is read as well, until no new
    one was given out.  So births, however many, delay it.  But a pid that was
    allocated need not be visible in ``/proc`` yet, so even two readings can
    miss it: the scans reduce that window, they do not close it.
    """
    while True:
        last = _last_pid()
        processes = _scan()
        while True:
            if time.monotonic() >= deadline:
                raise _ScanError("processes were born faster than they could be read")
            now = _last_pid()
            if now == last:
                return processes
            if not last < now <= last + 5000:
                break  # the numbers began again, or too many: read everything anew
            for pid in range(last + 1, now + 1):
                process = _read_process(pid)
                if process is not None and _is_process(pid):
                    processes[pid] = process
            last = now


def _judge(record: dict[str, Any], processes: dict[int, _Process]) -> tuple[str, list[_Process]] | None:
    """What one reading says; None when it shows nobody living."""
    pid = record["pid"]
    if os.getpid() not in processes:
        raise _ScanError("this process is not in its own scan")
    if pid <= 1 or record["pgid"] != pid or record["sid"] != pid or pid in _own_groups(processes):
        return "refused", []
    leader = processes.get(pid)
    if leader is not None and leader.start_ticks != record["start_ticks"]:
        return "reused", []
    every = [p for p in processes.values() if _belongs(record, p)]
    members = [p for p in every if not p.zombie]
    if not members:
        if not every and _group_exists(record["pgid"]):
            # An existing group without anybody seen in it was read too late.
            return "again", []
        return None
    # A living leader with the recorded start time is the recorded shell, and
    # its number names one group and one session.  Without it every member has
    # to show the episode's own variable.
    living = leader is not None and not leader.zombie
    if not living and not all(_carries_episode(p.pid, record["episode_id"]) for p in members):
        return "unproven", members
    return "proven", members


def _survey(record: dict[str, Any], patience_seconds: float = 5.0) -> tuple[str, list[_Process]]:
    """``gone``, ``refused``, ``reused``, ``unproven`` or ``proven``, and the living members.

    ``/proc`` is read one process after the other, so a member can fork behind
    the reader and end before it is read; no number of empty readings proves
    that nobody is left.  ``gone`` therefore needs COMPLETE readings, see
    :func:`_complete_scan`, and two of them: a process whose number was given
    out a moment before it can be seen is in the second.
    """
    deadline = time.monotonic() + patience_seconds
    while True:
        verdict = _judge(record, _complete_scan(deadline)) or _judge(record, _complete_scan(deadline))
        if verdict is None:
            return "gone", []
        if verdict[0] != "again":
            return verdict
        time.sleep(0.01)


def _still_there(record: dict[str, Any], member: _Process) -> bool:
    """Whether ``member`` is still the process the settle means, RIGHT NOW.

    The pid is held by a pidfd, so the number cannot be reused under us, but
    the PROCESS behind the number may have ended and its number given to
    another one.  Two facts are re-read AFTER the pidfd is open:

    * the process is still there, with the SAME start ticks as when it was
      found -- the same way to say "this is the same process";
    * and it is still where it was: the cgroup it was found in names it
      (``/proc/<pid>/cgroup`` read at this moment), or, for a record that
      knows NO cgroup, the recorded group and session still name it.

    The cgroup replaces the group/session ONLY for a record that names a
    cgroup: a member found by the cgroup alone is in NO recorded group, so
    the group/session would skip it and the signal would never reach it.
    The cgroup is read HERE, never out of a list read earlier.
    """
    now = _read_process(member.pid)
    if now is None or now.start_ticks != member.start_ticks:
        return False
    cgroup = record.get("cgroup") or ""
    if cgroup:
        return _cgroup_of_pid(member.pid) == cgroup
    return _belongs(record, now)


def _signal(record: dict[str, Any], members: Iterable[_Process], number: int) -> None:
    """Signal exactly these processes; a refused signal is a doubt."""
    for member in members:
        try:
            handle = os.pidfd_open(member.pid)
        except ProcessLookupError:
            continue
        except OSError as exc:
            raise _ScanError(f"a process could not be held ({type(exc).__name__})") from None
        try:
            # The number is only now fixed to one process: compare AFTER that.
            if not _still_there(record, member):
                # A member that ended in this window is skipped quietly.
                continue
            signal.pidfd_send_signal(handle, number)
        except ProcessLookupError:
            continue
        except OSError as exc:
            raise _ScanError(f"a signal was refused ({type(exc).__name__})") from None
        finally:
            os.close(handle)


def _cgroup_empty(path: str) -> bool:
    """Whether the run's cgroup holds NOBODY, read from the kernel.

    ``cgroup.procs`` is read to EOF.  TWO CONSECUTIVE readings that are
    equal AND empty are required: a fork behind the reader would show up in
    the second reading, so a single empty reading is not proof.
    """
    previous = _cgroup_procs_now(path)
    if previous is None:
        return False
    if previous:
        return False
    current = _cgroup_procs_now(path)
    return current is not None and current == previous


def _end_cgroup(
    record: dict[str, Any],
    path: str,
    members: list[_Process],
    grace_seconds: float,
    timeout_seconds: float,
) -> str:
    """End the members of the run's cgroup by EXACT pid, and read back.

    The end is: SIGTERM to those exact pids, wait ``grace_seconds``, SIGKILL
    to those exact pids, and then read the kernel's own ``cgroup.procs``
    again until it is EMPTY.  Empty: ``ended``.  Not empty when the timeout
    is over: ``survived``, and the record stays open.

    The members are the ones the KERNEL listed, and each one is re-proved
    by :func:`_still_there` at the moment the signal is sent, so a pid that
    was given out to another process is never signalled.
    """
    start = time.monotonic()
    signalled_term = False
    signalled_kill = False
    while True:
        if _cgroup_empty(path):
            return "ended"
        elapsed = time.monotonic() - start
        if elapsed >= timeout_seconds:
            return "survived"
        if not signalled_term:
            _signal(record, members, signal.SIGTERM)
            signalled_term = True
        elif elapsed >= grace_seconds and not signalled_kill:
            _signal(record, members, signal.SIGKILL)
            signalled_kill = True
        time.sleep(0.02)


def _end(record: dict[str, Any], grace_seconds: float, timeout_seconds: float) -> str:
    """End a proven group and read back; ``ended`` only when nobody is left."""
    start = time.monotonic()
    number = signal.SIGTERM
    while True:
        outcome, members = _survey(record)
        if outcome == "gone":
            return "ended"
        elapsed = time.monotonic() - start
        if outcome != "proven" or elapsed >= timeout_seconds:
            return "survived"
        if number == signal.SIGTERM:
            _signal(record, members, number)
            number = 0
        elif elapsed >= grace_seconds:
            _signal(record, members, signal.SIGKILL)
        time.sleep(0.02)


def _cgroups_of_other_runs(root: Path, paths: list[Path], run_id: str) -> set[str]:
    """The cgroup paths named by the records of OTHER runs.

    A cgroup is one per RUN.  Two records of DIFFERENT runs naming one
    cgroup is a doubt about both: the settle cannot tell whose processes it
    would end.  Several records of the SAME run naming one cgroup is the
    normal multi-role shape and is never a reason to refuse, so the paths of
    this run's own records are left out.
    """
    claimed: set[str] = set()
    for path in paths:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(record, dict) or record.get("run_id") == run_id:
            continue
        cgroup = record.get("cgroup")
        if isinstance(cgroup, str) and cgroup:
            claimed.add(cgroup)
    return claimed


def _settle_one(
    path: Path,
    run_id: str,
    boot_id: str | None,
    grace_seconds: float,
    timeout_seconds: float,
    claimed: set[str] | None = None,
    reading: _CgroupReading | None = None,
) -> dict[str, Any] | None:
    record = _parse(path, run_id)
    if record is None:
        return {"episode_id": path.stem, "pid": None, "pgid": None, "outcome": "invalid"}
    if record["state"] == "ended":
        return None
    if record["state"] == "unclean":
        return {"episode_id": record["episode_id"], "pid": record["pid"], "pgid": record["pgid"], "outcome": "unclean"}
    entry = {"episode_id": record["episode_id"], "pid": record["pid"], "pgid": record["pgid"]}
    cgroup = record.get("cgroup") or ""
    members: list[int] = []
    try:
        if boot_id is None:
            raise _ScanError("the boot id is not readable")
        if record["boot_id"] != boot_id:
            outcome = "rebooted"
        else:
            if cgroup:
                # The cgroup is judged BEFORE anything else, and a doubt
                # about it is a doubt about the whole settle: no signal.
                doubt, members = _cgroup_doubt(
                    record, cgroup, claimed or set(), reading or _CgroupReading()
                )
                if doubt is not None:
                    return {**entry, "outcome": doubt}
                # The membership is the KERNEL'S list, not the recorded
                # process group and session: a command the agent started in
                # a session of its own is in it and is counted.
                entry = {**entry, "scope": "cgroup", "count": len(members)}
                # The leader identity as today (D4e): the recorded process
                # must still be the one the record names.
                leader = _read_process(record["pid"])
                if leader is not None and leader.start_ticks != record["start_ticks"]:
                    return {**entry, "outcome": "reused"}
                # The END is by exact pid, and the read back is the kernel's
                # own list: a member of the cgroup is ended even when it is
                # in no recorded group, and the run is over only when the
                # cgroup holds nobody.
                outcome = _end_cgroup(
                    record,
                    cgroup,
                    [_process_of(pid) for pid in members],
                    grace_seconds,
                    timeout_seconds,
                )
            else:
                outcome = _survey(record)[0]
                if outcome == "proven":
                    outcome = _end(record, grace_seconds, timeout_seconds)
    except _ScanError as exc:
        return {**entry, "outcome": "unreadable", "detail": str(exc)}
    if cgroup and members:
        # The number LEFT is read from the KERNEL after the end: the pids
        # the cgroup still lists.  Not a number written by hand.
        entry = {**entry, "left": len(_cgroup_procs_now(cgroup) or [])}
    if outcome in _SETTLED:
        try:
            durable_write_json(path, {**record, "state": "ended"})
        except OSError as exc:
            # The group is gone, only the note of it is not durable: the next
            # settle finds nobody and writes it again.
            logger.error("a settled episode record could not be marked ended: %s", type(exc).__name__)
    return {**entry, "outcome": outcome}


def settle_lost_episodes(
    directory: Path | str, run_id: str, *, grace_seconds: float = 2.0, timeout_seconds: float = 10.0
) -> SettleReport:
    """Account for every episode of ``run_id`` that no worker closed; never raises for a bad record.

    ``ok`` is False when a copy of the index is missing or one record is missing, invalid,
    unclean, refused, reused, unproven, unreadable or survived: then the caller moves no record, asks no question
    that can start something, and starts no successor.  A missing directory is
    ``ok`` with the reason ``no registry``; what that means is the caller's call.
    """
    root = Path(directory)
    try:
        paths = sorted(p for p in root.iterdir() if p.name.endswith(".json") and not p.name.startswith("."))
    except FileNotFoundError:
        if _indexes(root)[0].exists():
            return SettleReport(False, (), "the registry is gone, its index beside it is not")
        return SettleReport(True, (), NO_REGISTRY)
    except OSError as exc:
        return SettleReport(False, (), f"the registry is not readable ({type(exc).__name__})")
    try:
        announced = _announced(root)
    except _ScanError as exc:
        return SettleReport(False, (), str(exc))
    boot_id, present = _boot_id(), {path.stem for path in paths}
    claimed = _cgroups_of_other_runs(root, paths, run_id)
    # ONE reading per cgroup for the whole settle: a run has ONE cgroup and
    # several records may name it, and two readings could name different
    # members.
    reading = _CgroupReading()
    settled = [
        _settle_one(path, run_id, boot_id, grace_seconds, timeout_seconds, claimed, reading)
        for path in paths
    ]
    settled += [
        {"episode_id": name[:64], "pid": None, "pgid": None, "outcome": "missing"}
        for name in announced if name not in present
    ]
    entries = tuple(entry for entry in settled if entry is not None)
    doubts = [entry for entry in entries if entry["outcome"] not in _SETTLED]
    reason = "; ".join(f"{entry['episode_id']} {entry['outcome']}" for entry in doubts)
    return SettleReport(not doubts, entries, reason or "settled")
