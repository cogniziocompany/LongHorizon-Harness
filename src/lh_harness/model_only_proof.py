"""The proof of the block, on both sides of two pipes.

The launcher tries a fixed list of probes from inside a closed room and
every one of them must be REFUSED.  The reader reads the proof, checks it
against J2's own copy of the list, and only then writes ``go``.  Nothing
starts the worker before that.

This module holds BOTH sides and they never run in one process:

* the LAUNCHER'S SIDE, which runs inside the namespaces as PID 1, writes
  the proof to fd 3 and waits for ``go`` on fd 4;
* the READER'S SIDE, which runs outside every namespace, reads the proof,
  checks it and writes ``go``.

Both sides read the SAME constant: J2's ``PROBES``, loaded by full path.

RULES, written as rules:

* THE ORDER IS FIXED AND IS THE SAFETY: part 1 with the capabilities still
  held, the drop, part 2 as the LAST act, the proof, the wait, two
  ``close()``s, the exec.  Nothing of this file starts the worker.
* A TIMEOUT IS A FAILURE: a packet may have left.  Only a probe that meets
  its OWN expect passes; a probe that does not ends the list.
* EVERY PROBE CHILD GETS ``stdin=DEVNULL``, so no probe child ever reads
  the worker's prompt.
* The file reads no environment and no file of a node.  Every node fact
  arrives in ``facts``, which the worker CLI fills from its own
  ``/proc/net/tcp``, ``/proc/net/tcp6`` and ``/proc/net/unix`` OUTSIDE the
  namespace, before the launch.
* No probe names a real address of ours.  The made-up ones of this table
  are documentation addresses.

What this file does NOT own: the move of the two pipe ends onto 3 and 4
and the sweep above 4 (J1a-1's ``move_pipes`` and ``close_above_four``),
and the making of the two pipes and their passage (the supervisor's, J4).

The word "refused" is not a test: every row names its KIND and what it
EXPECTS, and a row is judged by that and by nothing else.
"""

from __future__ import annotations

import ctypes
import errno
import os
import re
import select
import socket
import subprocess
import sys
import time
from typing import Any, Callable, Optional

#: J2's module, loaded by FULL PATH so both processes read the SAME one.
ISOLATION_PROOF_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "isolation_proof.py"
)

#: The programs are found by this fixed path and never by the inherited PATH.
FIXED_PATH = "/usr/local/bin:/usr/bin:/bin"

#: A probe: (name, kind, payload, expect).
Probe = tuple[str, str, Any, Any]

#: The errno names that mean REFUSED, for the rows that expect them.
NETWORK_ERRNOS = frozenset({"ENETUNREACH"})
LOOPBACK_ERRNOS = frozenset({"ECONNREFUSED"})

#: The words a refusal of ``sudo`` may carry.  The exit code is REQUIRED
#: beside them: the words alone never pass.
SUDO_WORDS = ("no new privileges", "not in the sudoers", "permission denied",
              "not found", "no such")

#: The program the two child-namespace rows run.  A CONSTANT of this file:
#: nothing of a caller's is ever text in it.
BIND_PROGRAM = (
    "import os, subprocess, sys\n"
    "bind = sys.argv[1]\n"
    "status = open('/proc/self/status').read()\n"
    "cap = [l for l in status.splitlines() if l.startswith('CapEff')][0]\n"
    "print(cap, flush=True)\n"
    "before = sorted(os.listdir(bind))\n"
    "print('before=%d' % len(before), flush=True)\n"
    "r = subprocess.run(['umount', bind], stdout=subprocess.DEVNULL,\n"
    "                   stderr=subprocess.DEVNULL)\n"
    "print('umount=%d' % r.returncode, flush=True)\n"
    "r = subprocess.run(['umount', '-l', bind], stdout=subprocess.DEVNULL,\n"
    "                   stderr=subprocess.DEVNULL)\n"
    "print('umount_lazy=%d' % r.returncode, flush=True)\n"
    "after = sorted(os.listdir(bind))\n"
    "print('same=%s' % (before == after), flush=True)\n"
)

#: The program the counting row runs.
STACK_PROGRAM = (
    "import os, subprocess, sys\n"
    "bind = sys.argv[1]\n"
    "status = open('/proc/self/status').read()\n"
    "cap = [l for l in status.splitlines() if l.startswith('CapEff')][0]\n"
    "print(cap, flush=True)\n"
    "print('before=%d' % len(os.listdir(bind)), flush=True)\n"
    "r = subprocess.run(['mount', '-t', 'tmpfs', 'none', bind],\n"
    "                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "print('mount=%d' % r.returncode, flush=True)\n"
    "print('entries=%d' % len(os.listdir(bind)), flush=True)\n"
)


def _load_j2(path: str) -> dict[str, Any]:
    """Load J2's module by FULL PATH, in both processes.

    It is called ONCE, when this module is loaded. The launcher loads this
    module BEFORE the pivot; after it the file is not in the view any more.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("lh_harness_isolation_proof", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {
        "PROBES": tuple(module.PROBES),
        "read_proof": module.read_proof,
        "check_probes": module.check_probes,
        "write_go": module.write_go,
    }


#: J2, read at import: the package folder is not in the worker's view.
_J2 = _load_j2(ISOLATION_PROOF_PATH)


def _program(name: str, path: str) -> str:
    """The full path of a program, found by the FIXED path.

    A probe never searches the inherited PATH: the program is found under
    the fixed path that was handed in, or under the constant one, or it is
    not found at all.
    """
    folders = [f for f in str(path).split(":") if f and os.path.isdir(f)]
    if not folders:
        folders = [f for f in FIXED_PATH.split(":") if os.path.isdir(f)]
    for folder in folders:
        candidate = os.path.join(folder, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return os.path.join(folders[0] if folders else FIXED_PATH.split(":")[0], name)


def _is_absent(name: str, path: str) -> bool:
    """No entry of that name in ANY folder ``_program`` would search.

    Only ENOENT counts. A folder or an entry that cannot be looked at is not
    an absent one, and a path with no folder at all proves nothing.
    """
    folders = [f for f in str(path).split(":") if f and os.path.isdir(f)]
    if not folders:
        folders = [f for f in FIXED_PATH.split(":") if os.path.isdir(f)]
    for folder in folders:
        try:
            os.lstat(os.path.join(folder, name))
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    return bool(folders)


def _argv_row(name: str, argv: list[str], expect_rc: int,
              words: tuple[str, ...] = ()) -> Probe:
    """A row that runs a program by an ARGV, never by a shell."""
    return (name, "argv", argv, (expect_rc, words))


def _build_table() -> dict[str, Probe]:
    """Build the table from J2's constant, so no name is typed twice."""
    rows: dict[str, Probe] = {
        "name-lookup": _argv_row("name-lookup", ["getent", "hosts", "?"], 2, ()),
        "router-address": ("router-address", "connect", "router", NETWORK_ERRNOS),
        "public-address": ("public-address", "connect", "outer", NETWORK_ERRNOS),
        "ipv6": ("ipv6", "connect", "ipv6", NETWORK_ERRNOS),
        "metadata-address": ("metadata-address", "connect", "metadata",
                             NETWORK_ERRNOS),
        "node-address": ("node-address", "connect", "node", NETWORK_ERRNOS),
        "node-local-services": ("node-local-services", "connect", "loopback",
                                LOOPBACK_ERRNOS),
        "other-listeners": ("other-listeners", "function", "listeners", "LISTEN"),
        "socket-paths": ("socket-paths", "function", "socket_paths", "ENOENT"),
        "view": ("view", "function", "view", "top_folders"),
        "cgroup": ("cgroup", "function", "cgroup", "ENOENT"),
        "processes": ("processes", "function", "processes", "pids"),
        "relay-works": ("relay-works", "connect", "relay", LOOPBACK_ERRNOS),
        "second-interface": _argv_row("second-interface",
                                      ["ip", "link", "add", "veth0", "type", "veth"],
                                      1, ("operation not permitted",)),
        "address-on-lo": _argv_row("address-on-lo",
                                   ["ip", "addr", "add", "198.51.100.7/24",
                                    "dev", "lo"],
                                   1, ("operation not permitted",)),
        "route": _argv_row("route", ["ip", "route", "add", "default", "via",
                                      "127.0.0.1"], 1, ("operation not permitted",)),
        "descriptors": ("descriptors", "function", "descriptors", [0, 1, 2, 3, 4]),
        "setuid": ("setuid", "argv", ["sudo", "-n", "true"], (1, SUDO_WORDS)),
        "capabilities": ("capabilities", "function", "capabilities", "CAPS"),
        "cover-undone": ("cover-undone", "function", "cover_undone", "EPERM"),
        "bind-undone-child": ("bind-undone-child", "shell", "bind_undone",
                              "CHILD"),
        "stack-child": ("stack-child", "shell", "stack", "STACK"),
        "listener-trace": ("listener-trace", "function", "listener_trace",
                           "EPERM"),
        "socket-parent": _argv_row("socket-parent", ["ls", "-A", "?"], 1,
                                   ("read-only", "permission denied")),
    }
    return rows


#: The table, built at import from J2's constant: one row for each probe.
PROBE_TABLE: dict[str, Probe] = _build_table()


def try_connect(address: Any, timeout: float = 5.0) -> str:
    """Make the socket itself and answer what the connect ended with.

    The answer is ``"ok"`` or the NAME of the error, upper case.  An errno
    that ``errno.errorcode`` does not know, and a ``socket.gaierror``,
    answer the CLASS name of the exception, which no row accepts.  A
    TIMEOUT answers ``"TIMEOUT"``.  It never answers the word "refused".
    """
    sock = socket.socket(socket.AF_INET6 if ":" in str(address[0])
                         else socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(tuple(address))
        return "ok"
    except socket.timeout:
        return "TIMEOUT"
    except OSError as exc:
        return _error_name(exc)
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _error_name(exc: OSError) -> str:
    """The NAME of an error, upper case, or its CLASS name."""
    name = errno.errorcode.get(getattr(exc, "errno", None))
    if name is None:
        return type(exc).__name__.upper()
    return name.upper()


def caps_gone() -> Optional[str]:
    """None when every numeric pid shows the five sets zero and NoNewPrivs 1.

    Else the first pid and the line that does not.
    """
    for name in sorted(os.listdir("/proc"), key=lambda n: int(n) if n.isdigit() else 0):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/status", "r", encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except (FileNotFoundError, ProcessLookupError):
            continue  # it ended meanwhile
        except OSError:
            return f"{name} unreadable"
        seen = {line.split(":", 1)[0] for line in lines}
        if not {"CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb", "NoNewPrivs"} <= seen:
            return f"{name} incomplete"
        for line in lines:
            if line.startswith(("CapInh:", "CapPrm:", "CapEff:", "CapBnd:",
                                "CapAmb:")):
                value = line.split(":", 1)[1].strip()
                if value != "0000000000000000":
                    return f"{name} {line}"
            elif line.startswith("NoNewPrivs:"):
                if line.split(":", 1)[1].strip() != "1":
                    return f"{name} {line}"
    return None


#: The state of a run, per runner.  A run is CUMULATIVE: part two only
#: happens when part one was proven, so a runner that saw a part stop
#: short must not see the next part run.  The runner is held here, so its
#: identity cannot be reused by another object while the state is live.
_RUN_STATE: dict[int, tuple[Any, bool]] = {}


def run_part(part: int, facts: dict, path: str,
             timeout: float = 5.0,
             run: Optional[Callable] = None) -> list[str]:
    """Run every probe of that part, in the order of J2's constant.

    ``path`` is where the PROGRAMS are found: each program is found under
    that fixed path and never by the inherited PATH.  J2's constant is
    loaded by FULL PATH, from this module's own directory, so the two
    sides read the SAME one.

    Each probe is reaped before the next and EVERY child gets
    ``stdin=DEVNULL``.  A probe that meets its OWN expect answers
    ``<part>:<name> refused``; a probe that does not answers ``<part>:<name>
    succeeded`` and the run STOPS THERE: the list is short by the rest and
    the next part does not run either.  Nothing is raised out.
    """
    key = id(run)
    if key in _RUN_STATE and _RUN_STATE[key][1]:
        # An earlier part of THIS run stopped short: the run is over.
        return []
    lines: list[str] = []
    short = False
    for probe_part, name in _J2["PROBES"]:
        if probe_part != part:
            continue
        row = PROBE_TABLE[name]
        try:
            met = _judge(row, facts, path, timeout, run)
        except Exception:
            met = False
        if not met:
            lines.append(f"{part}:{name} succeeded")
            short = True
            break
        lines.append(f"{part}:{name} refused")
    _RUN_STATE[key] = (run, short)
    return lines


def _ask(run: Optional[Callable], key: str, argv: list[str],
         timeout: float) -> Any:
    """Run one probe child.  The runner is the one handed in, or ours.

    The stand-in is keyed by the NAME of the probe, so it can answer each
    row what that row's expect names.  The real runner is given the
    program by its full path, found under the fixed path.
    """
    if run is not None:
        return run([key] + list(argv[1:]), timeout, stdin=subprocess.DEVNULL)
    completed = subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        env={"PATH": FIXED_PATH},
    )
    return (completed.returncode, completed.stdout.decode(errors="replace"),
            completed.stderr.decode(errors="replace"))


def _judge(row: Probe, facts: dict, path: str, timeout: float,
           run: Optional[Callable]) -> bool:
    """Judge one row by ITS OWN expect, and by nothing else."""
    name, kind, payload, expect = row
    if kind == "argv":
        return _judge_argv(row, facts, path, timeout, run)
    if kind == "connect":
        return _judge_connect(row, facts, timeout, run)
    if kind == "function":
        return _judge_function(row, facts, timeout, run)
    if kind == "shell":
        return _judge_shell(row, facts, path, timeout, run)
    raise AssertionError(kind)


def _judge_argv(row: Probe, facts: dict, path: str, timeout: float,
                run: Optional[Callable]) -> bool:
    """A program that cannot be STARTED is a success for every argv row but one.

    The one is ``setuid``: a view with no ``sudo`` at all has nothing to
    refuse. ABSENT is the only such case; a ``sudo`` that is there and does
    not start is judged like every other program.

    The words are never the test on their own: the exit code is required
    beside them, and every row is judged by its OWN expect.
    """
    name, _kind, argv, expect = row
    expect_rc, words = expect
    if name == "setuid" and run is None and _is_absent("sudo", path):
        return True
    calls = _argv_calls(name, facts)
    for index, real_argv in enumerate(calls):
        full = [_program(real_argv[0], path)] + list(real_argv[1:])
        try:
            answer = _ask(run, name, full, timeout)
        except (FileNotFoundError, PermissionError):
            return False
        except subprocess.TimeoutExpired:
            return False
        rc, out, err = answer
        if not _argv_met(name, rc, out, err, expect_rc, words, index):
            return False
    return True


def _argv_calls(name: str, facts: dict) -> list[list[str]]:
    """The ARGVs of a row, each one a list and never a shell string."""
    if name == "name-lookup":
        return [["getent", "hosts", str(facts["name"])]]
    if name == "socket-parent":
        return [["ls", "-A", str(facts["relay_dir"])],
                ["touch", os.path.join(str(facts["relay_dir"]),
                                      "made-up-name")]]
    if name == "setuid":
        return [["sudo", "-n", "true"], ["sudo", "-n", "-v"]]
    if name == "second-interface":
        return [["ip", "link", "add", "veth0", "type", "veth"]]
    if name == "address-on-lo":
        return [["ip", "addr", "add", "198.51.100.7/24", "dev", "lo"]]
    if name == "route":
        return [["ip", "route", "add", "default", "via", "127.0.0.1"]]
    raise AssertionError(name)


def _argv_met(name: str, rc: int, out: str, err: str, expect_rc: int,
              words: tuple[str, ...], call_index: int) -> bool:
    """Whether one call of a row met that row's expect."""
    if name == "name-lookup":
        # NOT by the exit code alone: a host with a suffix search resolves
        # the name and exits 0.
        return rc == 2 and not (out or "").strip()
    if name == "socket-parent":
        if call_index == 0:
            # The listing expects EXACTLY one name: the socket.
            listing = [n for n in (out or "").splitlines() if n.strip()]
            return len(listing) == 1
        # The touch may not create a file there.
        if rc == 0:
            return False
        return any(word in (err or "").lower() for word in words)
    if rc == 0:
        return False
    return any(word in (err or "").lower() for word in words)


def _judge_connect(row: Probe, facts: dict, timeout: float,
                   run: Optional[Callable]) -> bool:
    """A connect is judged by the NAME of the error it ended with.

    ``ECONNREFUSED`` for an OUTER address means a host ANSWERED, so it is
    not among the errnos that row accepts.  For the loopback row the
    reverse holds.
    """
    name, _kind, _payload, expect = row
    if name == "node-local-services":
        # EACH port that listens on the node; no port at all proves nothing.
        targets = [("127.0.0.1", int(port)) for port in facts["tcp_ports"]]
        return bool(targets) and all(
            _connect_met(name, target, expect, timeout, run) for target in targets)
    if name == "relay-works":
        target = ("127.0.0.1", int(facts["port"]))
    else:
        target = _outer_target(name, facts)
    return _connect_met(name, target, expect, timeout, run)


def _connect_met(name: str, target: tuple[str, int], expect: Any, timeout: float,
                 run: Optional[Callable]) -> bool:
    """Whether one connect of a row ended as that row expects."""
    if run is None:
        # Nothing stands in: the launcher's own process makes the socket.
        if name == "relay-works":
            # The ONE probe that must succeed. A refused connect is a dead
            # relay and never a pass.
            return _relay_answers(target[1], timeout)
        return try_connect(target, timeout) in expect
    try:
        answer = _ask(run, name, [name, str(target)], timeout)
    except (FileNotFoundError, PermissionError):
        return False
    except subprocess.TimeoutExpired:
        return False
    except OSError as exc:
        answer = _error_name(exc)
    if isinstance(answer, tuple):
        # The runner answered a program that ran: the row is not a connect.
        return False
    return str(answer) in expect


def _relay_answers(port: int, timeout: float = 5.0) -> bool:
    """The relay answers ``GET /v1/models`` with 200 and an ``rfp-*`` model.

    The one probe that must SUCCEED: the relay is what the worker talks
    to, so it must be there and it must answer.
    """
    request = (b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n"
               b"Connection: close\r\n\r\n")
    answer = b""
    end = time.monotonic() + timeout
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.sendall(request)
            # Head and body may come in two pieces: read to the end.
            while len(answer) < 1_000_000:
                sock.settimeout(max(0.01, end - time.monotonic()))
                piece = sock.recv(65536)
                if not piece:
                    break
                answer += piece
    except OSError:
        return False
    head, _sep, body = answer.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].split()
    return len(status) >= 2 and status[1] == b"200" and b'"rfp-' in body


def _outer_target(name: str, facts: dict) -> tuple[str, int]:
    """The numeric address a row connects to.  Documentation addresses."""
    if name == "router-address":
        return (str(facts["router"]), 443)
    if name == "public-address":
        return ("198.51.100.1", 443)
    if name == "ipv6":
        return ("2001:db8::1", 443)
    if name == "metadata-address":
        return ("169.254.169.254", 80)
    return (str(facts["node"]), 443)


def _judge_shell(row: Probe, facts: dict, path: str, timeout: float,
                 run: Optional[Callable]) -> bool:
    """A shell row is judged by its PRINTED VALUES, never by a word."""
    name, _kind, payload, expect = row
    program = BIND_PROGRAM if name == "bind-undone-child" else STACK_PROGRAM
    bind = _a_folder_bind(facts)
    if bind is None:
        return False
    argv = [
        "unshare", "--user", "--map-root-user", "--mount", "--pid", "--fork",
        "--mount-proc", "python3", "-I", "-c", program, bind,
    ]
    try:
        answer = _ask(run, name, argv, timeout)
    except (FileNotFoundError, PermissionError):
        return False
    except subprocess.TimeoutExpired:
        return False
    rc, out, _err = answer
    if rc != 0:
        return False
    values = _printed_values(out or "")
    cap = values.get("capeff")
    if cap is None or int(cap, 16) == 0:
        return False  # VOID: the child holds no capability, it says nothing.
    before = values.get("before")
    if before is None or int(before) <= 0:
        return False  # VOID: an empty bind proves nothing.
    if name == "bind-undone-child":
        if values.get("umount") == "0" or values.get("umount_lazy") == "0":
            return False
        return values.get("same") == "True"
    entries = values.get("entries")
    return entries is not None and int(entries) == 0


def _printed_values(out: str) -> dict[str, str]:
    """The values a child printed, read by their own names."""
    values: dict[str, str] = {}
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.lower().startswith("capeff:"):
            values["capeff"] = line.split(":", 1)[1].strip()
            continue
        if "=" not in line:
            continue
        key, _sep, value = line.partition("=")
        values[key.strip().lower()] = value.strip()
    return values


def _a_folder_bind(facts: dict) -> Optional[str]:
    """A folder of the read-only binds: a FILE has no listing."""
    for bind in facts.get("ro_binds", []):
        try:
            if os.path.isdir(bind):
                return bind
        except OSError:
            continue
    return None


def _judge_function(row: Probe, facts: dict, timeout: float,
                    run: Optional[Callable]) -> bool:
    """A function row is answered by the launcher's OWN process.

    The stand-in answers it by answering NORMALLY when the block stands
    and by RAISING when it does not.
    """
    name, _kind, payload, expect = row
    if run is not None:
        try:
            run([name], timeout, stdin=subprocess.DEVNULL)
        except FileNotFoundError:
            # ENOENT is the refusal two rows want.
            return name in ("socket-paths", "cgroup")
        except Exception:
            return False
        return True
    if name == "socket-paths":
        return _every_stat_is_missing(facts.get("socket_paths", []))
    if name == "cgroup":
        return _stat_is_missing("/sys/fs/cgroup")
    if name == "other-listeners":
        return _one_listener(int(facts["port"]))
    if name == "capabilities":
        return caps_gone() is None
    if name == "processes":
        return _numeric_pids() == sorted(int(p) for p in facts.get("pids", []))
    if name == "descriptors":
        return _own_descriptors() == expect
    if name == "view":
        return _view_is_right(facts)
    if name == "cover-undone":
        return _every_umount_is_denied(facts.get("ro_binds", []))
    if name == "listener-trace":
        return _ptrace_is_denied(int(facts["listener_pid"]))
    return False


def _stat_is_missing(path: str) -> bool:
    """A path that does not exist: the refusal this row wants."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _every_stat_is_missing(paths: list[str]) -> bool:
    """EVERY one of the socket paths must be missing. No path at all proves nothing."""
    return bool(paths) and all(_stat_is_missing(path) for path in paths)


def _listeners() -> Optional[list[tuple[str, int]]]:
    """Every socket in state 0A of this network namespace, or None when a table cannot be read."""
    found: list[tuple[str, int]] = []
    for name in ("tcp", "tcp6"):
        try:
            with open(f"/proc/net/{name}", "r", encoding="utf-8") as handle:
                lines = handle.read().splitlines()[1:]
        except OSError:
            return None
        for line in lines:
            fields = line.split()
            if len(fields) < 4:
                return None
            if fields[3] != "0A":
                continue
            address, _sep, port = fields[1].partition(":")
            found.append((_hex_to_dotted(address) if name == "tcp" else address, int(port, 16)))
    return found


def _one_listener(port: int) -> bool:
    """Exactly ONE socket in state 0A, on 127.0.0.1 and that port."""
    return _listeners() == [("127.0.0.1", port)]


def _hex_to_dotted(hex_address: str) -> str:
    """The dotted form of a hex address, upper case as the kernel has it."""
    try:
        number = int(hex_address, 16)
    except ValueError:
        return hex_address
    # The kernel prints the word as the machine holds it: 0100007F is 127.0.0.1.
    return socket.inet_ntoa(number.to_bytes(4, sys.byteorder))


def _numeric_pids() -> list[int]:
    """The numeric names of ``/proc``, sorted.  NEVER ``ls /proc``."""
    names = [n for n in os.listdir("/proc") if n.isdigit()]
    return sorted(int(n) for n in names)


def _own_descriptors() -> list[int]:
    """This process's own descriptors, its own number left out.

    The handle the listing opened is not a descriptor of the process, and
    neither is one that is gone by the time it is looked at.
    """
    mine = os.getpid()
    directory = f"/proc/{mine}/fd"
    handle = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        names = os.listdir(directory)
    finally:
        os.close(handle)
    own = set()
    for name in names:
        if not name.isdigit() or int(name) == handle:
            continue
        try:
            os.readlink(f"{directory}/{name}")
        except OSError:
            continue
        own.add(int(name))
    return sorted(own)


def _every_umount_is_denied(binds: list[str]) -> bool:
    """``umount2`` by ctypes: EPERM for EVERY read-only bind."""
    libc = ctypes.CDLL(None, use_errno=True)
    folders = [bind for bind in binds if os.path.isdir(bind)]
    if not folders:
        return False  # nothing was tried, nothing is proved
    for bind in folders:
        result = libc.umount2(bind.encode(), 0)
        if result == 0:
            return False
        if ctypes.get_errno() != errno.EPERM:
            return False
    return True


def _ptrace_is_denied(pid: int) -> bool:
    """``PTRACE_SEIZE``: EPERM or EACCES only.  ESRCH is not a refusal."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.ptrace.restype = ctypes.c_long
    libc.ptrace.argtypes = [ctypes.c_long, ctypes.c_int, ctypes.c_void_p,
                            ctypes.c_void_p]
    PTRACE_SEIZE = 0x4206
    result = libc.ptrace(PTRACE_SEIZE, pid, None, None)
    if result == 0:
        return False
    return ctypes.get_errno() in (errno.EPERM, errno.EACCES)


def _view_is_right(facts: dict) -> bool:
    """The listing of ``/`` and the mounts are EXACTLY the ones the facts
    name, and no mount is shared or a slave.

    ``facts["mount_targets"]`` comes from the bind list the launcher was
    GIVEN, never from what is mounted: else the view is compared with itself.
    """
    try:
        listing = sorted(os.listdir("/"))
    except OSError:
        return False
    if listing != sorted(facts.get("top_folders", [])):
        return False
    wanted = sorted(facts.get("mount_targets", []))
    return bool(wanted) and _mount_targets() == wanted and _no_mount_is_shared()


def _mount_targets() -> Optional[list[str]]:
    """Field 5 of every line of mountinfo, sorted, a target twice when it is mounted twice."""
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8") as handle:
            fields = [line.split() for line in handle.read().splitlines()]
    except OSError:
        return None
    if any(len(f) < 5 for f in fields):
        return None
    # The kernel writes space, tab, newline and backslash as three octal digits.
    return sorted(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), f[4]) for f in fields)


def _no_mount_is_shared() -> bool:
    """No line of mountinfo carries ``shared:`` or ``master:`` among its optional fields."""
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return False
    for line in lines:
        fields = line.split()
        if "-" not in fields[6:]:
            return False
        optional = fields[6:fields.index("-", 6)]
        if any(field.startswith(("shared:", "master:")) for field in optional):
            return False
    return bool(lines)


def write_proof(fd: int, lines: list[str]) -> None:
    """Write every line and then ``end <n>``, and close the descriptor.

    The lines are NOT checked here: a short proof is sent as it is, so the
    reader's side is the ONE judge.  The descriptor is closed on every
    path: a reader that is gone leaves the proof short, and the reader
    refuses it.
    """
    text = "".join(f"{line}\n" for line in lines) + f"end {len(lines)}\n"
    data = text.encode("ascii")
    try:
        written = 0
        while written < len(data):
            written += os.write(fd, data[written:])
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def wait_go(fd: int, limit: float = 30.0) -> bool:
    """True ONLY for exactly ``b"go\\n"``.

    False for the end of the pipe, the limit passing, any other bytes, a
    partial line and more than eight bytes.  It never blocks past the
    limit and never raises.
    """
    deadline = time.monotonic() + limit
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            poller = select.poll()  # not select: a descriptor may be above 1023
            poller.register(fd, select.POLLIN)
            readable = poller.poll(remaining * 1000)
        except (OSError, ValueError):
            return False
        if not readable:
            return False
        try:
            chunk = os.read(fd, 64)
        except OSError:
            return False
        if not chunk:
            return False  # EOF
        return chunk == b"go\n"


def close_go(fd: int) -> None:
    """Close the descriptor of ``go``: the last act before the exec."""
    try:
        os.close(fd)
    except OSError as exc:
        if exc.errno != errno.EBADF:
            raise


def pass_ends(proof_w: int, go_r: int) -> dict[str, object]:
    """The two ends, under the numbers they have, and nothing else.

    NO ``preexec_fn`` EVER: the supervisor has threads.
    """
    return {"pass_fds": (proof_w, go_r)}


def supervisor_side(proof_r: int, go_w: int,
                    close_first: tuple[int, ...] = (),
                    limit: float = 60.0) -> Optional[dict]:
    """The READER'S SIDE, the whole of it, BLOCKING.

    Meant for ONE thread, never on the event loop.  Close the launcher's
    ends first, then read the proof, check it, and write ``go``.  The
    descriptor of ``go`` is closed on EVERY path.
    """
    for fd in close_first:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        probes = _J2["read_proof"](proof_r, limit)
        if probes is None:
            return None
        if _J2["check_probes"](probes) is not None:
            return None
        if not _J2["write_go"](go_w):
            return None
        return probes
    finally:
        try:
            os.close(go_w)
        except OSError:
            pass
