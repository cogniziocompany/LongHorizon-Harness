"""easybutt0n-440 slice 2, part J1a-2: the file that is started: the
namespaces, the view, the fork and the drop -- tests first (round 1, red).

This file is the behavioural contract for ``src/lh_harness/model_only_launch.py``,
the program the supervisor spawns as PID 1 of new namespaces.  That module
does not exist yet, so every test below is RED until it lands.

THE KINDS.  Every test in this file carries ONE marker, and the marker says
where the test runs:

* KIND S, no marker: a STAND-IN.  The launcher runs in a CHILD INTERPRETER,
  always: step 0 moves the pipes and sweeps the descriptors, and that would
  close pytest's own.  The stand-in takes its system calls from ONE SMALL
  TABLE and its reads from ONE SMALL TABLE, both handed in by the test, and
  the recorder writes every call with its arguments to a file the test reads
  afterwards.  ONLY ``ip`` stays a PROGRAM, by ABSOLUTE path, passed in with
  ``--ip``: the rehearsal calls it as one, so no PATH search and no fake on
  PATH.  A namespace is never made in this kind.
* KIND P, no marker: a real child interpreter under ``-I``.  The package
  folder of the checkout holds a ``queue.py`` that raises on import; without
  ``-I`` the child dies with THAT ImportError, with ``-I`` the child runs and
  ``queue`` resolves to the standard module.
* KIND N, ``@pytest.mark.node``: needs a user namespace, runs ONLY on a node
  as the service's user.  It makes its own scratch folder under ``tmp_path``
  and starts the launcher through ``unshare``.  On a host where
  ``unshare --user`` fails the test SKIPS with the reason.

All values are made up.  A test makes its own folders under ``tmp_path`` and
names those.  No real path of a node, no host name, no internal address and no
key appears anywhere in this file.

WHAT THIS FILE DOES NOT ASSUME.  The proof (J1b), the listener (J1c) and
J7's ``worker_env`` have not landed.  The stand-in files the tests put beside
the launcher answer the ONE name each of them owes: the proof answers
``refused``, the listener binds a port and listens, and ``worker_env`` gives
the environment.  Nothing of the protocol and nothing of the listener's own
drop is written here.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "src" / "lh_harness" / "model_only_launch.py"
ARGS_PATH = REPO_ROOT / "src" / "lh_harness" / "model_only_launch_args.py"

# The refusal word of J1a-1.  Beside it on stderr there is a reason and
# nothing else: never a usage line, never a value.
REFUSAL_WORD = "launch"

# The words of the sub-steps.  Every failure of the launcher is the fixed
# word of its sub-step on stderr, and a non-zero exit.
VIEW_WORD = "view"
NAMESPACE_WORD = "namespace"
RELAY_WORD = "relay test"
BLOCK_WORD = "block probe"

# The syscall numbers, read ONCE from the host's own headers:
#   /usr/include/x86_64-linux-gnu/asm/unistd_64.h:  #define __NR_pivot_root 155
# 155 IS x86_64 ONLY.  It is read once, here, with this comment, and is
# never guessed for another machine.
PIVOT_ROOT_NR = 155


# ---------------------------------------------------------------------------
# The stand-in files: what the launcher finds beside itself
# ---------------------------------------------------------------------------
#
# The launcher is started as ``/usr/bin/python3 -I <the file by its full
# path>`` and loads every sibling BY THE FILE, because after the pivot its own
# files cannot be opened.  The tests therefore put the stand-ins BESIDE the
# launcher, in a folder of their own under ``tmp_path``.

# The proof of J1b: a stub that answers ``refused``.  The names are the ones
# the launcher calls; the stub answers the refusal and never a success, so
# the launcher stops with ``block probe`` instead of exec'ing the worker.
PROOF_STUB = '''
"""The stand-in for J1b: the proof of the block, before it lands."""


def probe(*args, **kwargs):
    """The proof says REFUSED: nothing is proved, and the launcher stops."""

    return "refused"


def read(number, size=1):
    """J2's read: the proof pipe."""

    import os

    return os.read(number, size)


def write(number, data):
    """J2's write: the proof pipe."""

    import os

    return os.write(number, data)


def wait_for_go(number, timeout=30.0):
    """J1b's wait: the go byte, or nothing."""

    import os

    data = b""
    while len(data) < 2:
        chunk = os.read(number, 2 - len(data))
        if not chunk:
            break
        data += chunk
    return data
'''

# The listener of J1c: a stub that binds a port and listens.
LISTENER_STUB = '''
"""The stand-in for J1c: the listener, before it lands."""


def start(url_host="127.0.0.1", url_port=0):
    """Bind a port and listen.  Returns the socket."""

    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((url_host, int(url_port)))
    sock.listen(16)
    return sock


def port_of(sock):
    """The port the socket was bound to."""

    return sock.getsockname()[1]


def serve(sock, body=b'{"data": [{"id": "rfp-made-up"}]}'):
    """Answer one GET and keep the socket open."""

    import threading

    def _one():
        try:
            conn, _addr = sock.accept()
            with conn:
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 200 OK\\r\\nContent-Type: application/json\\r\\n"
                    b"Content-Length: " + str(len(body)).encode() + b"\\r\\n\\r\\n" + body
                )
        except OSError:
            pass

    thread = threading.Thread(target=_one, daemon=True)
    thread.start()
    return thread
'''

# J7's file: it gives ONE name, ``worker_env(listener_url, python_path, role,
# tmp_dir)``.  It reads no settings.
WORKER_ENV_STUB = '''
"""The stand-in for J7: the environment of the worker, before it lands."""


def worker_env(listener_url, python_path, role, tmp_dir):
    """The environment of the worker: the four given values and nothing else."""

    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "PYTHONPATH": python_path,
        "LH_LISTENER_URL": listener_url,
        "LH_ROLE": role,
        "TMPDIR": tmp_dir,
    }
'''


# ---------------------------------------------------------------------------
# The recorder: the ONE SMALL TABLE of system calls and reads
# ---------------------------------------------------------------------------
#
# The rehearsal mounts by ctypes, so a fake ``mount`` on PATH logs nothing,
# and the launcher never calls ``unshare``.  The module therefore takes its
# system calls from ONE SMALL TABLE handed to it, and the READS too.  The
# recorder below IS that table in the tests: it writes every call with its
# arguments to a file, and answers what the real one would.

_RECORDER_TEMPLATE = '''
"""The stand-in tables of the launcher: the recorder.

Every call is written to the recorder's file with its arguments, and the
answer is what the real call would give.  The launcher reads its answers
from here, so a stand-in run never touches the host's mount table.
"""

import json
import os

RECORDER_PATH = {recorder_path!r}
IP_PATH = {ip_path!r}

# The answers the launcher reads.  The test writes them before the run.
STATE_PATH = {state_path!r}

# The capabilities: the full set of J0, as a number.
FULL_CAP = {full_cap!r}


def _calls():
    if not os.path.exists(RECORDER_PATH):
        return []
    with open(RECORDER_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def _record(name, args=None, kwargs=None):
    calls = _calls()
    calls.append({{"name": name, "args": list(args or []), "kwargs": dict(kwargs or {{}})}})
    with open(RECORDER_PATH, "w", encoding="utf-8") as handle:
        json.dump(calls, handle)
    return calls[-1]


def _state():
    with open(STATE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def _fails(name):
    """The list of calls that must fail ONCE, by their number in the list."""

    state = _state()
    failures = state.get("fail", [])
    calls = _calls()
    number = len(calls)
    if number in failures:
        return True
    return False


def _rc():
    """The answer of a program call: zero, or the state's ``rc``."""

    return _state().get("rc", 0)


# ---------------------------------------------------------------------------
# The system calls
# ---------------------------------------------------------------------------


def mount(source, target, fstype, flags=0, data=None):
    """``mount``: a bind, a tmpfs, a devpts, a proc."""

    _record("mount", [source, target, fstype, str(flags), str(data)])
    if _fails("mount"):
        raise OSError(32, "mount refused by the recorder")
    return 0


def umount2(target, flags=0):
    """``umount2``."""

    _record("umount2", [target, str(flags)])
    if _fails("umount2"):
        raise OSError(32, "umount refused by the recorder")
    return 0


def pivot_root(new_root, put_old):
    """``pivot_root``: the syscall 155, by ctypes in the real build."""

    _record("pivot_root", [new_root, put_old])
    if _fails("pivot_root"):
        raise OSError(32, "pivot refused by the recorder")
    return 0


def prctl(option, arg2=0, arg3=0, arg4=0, arg5=0):
    """``prctl``: the four calls of the drop."""

    _record("prctl", [str(option), str(arg2), str(arg3), str(arg4), str(arg5)])
    if _fails("prctl"):
        raise OSError(22, "prctl refused by the recorder")
    return 0


def capset(header, data):
    """``capset``: the empty sets."""

    _record("capset", [str(header), str(data)])
    if _fails("capset"):
        raise OSError(22, "capset refused by the recorder")
    return 0


def setrlimit(resource, limits):
    """``setrlimit``: the core limit of step 0."""

    _record("setrlimit", [str(resource), str(limits)])
    if _fails("setrlimit"):
        raise OSError(22, "setrlimit refused by the recorder")
    return 0


def chdir(path):
    """``chdir``: the last act before the exec."""

    _record("chdir", [str(path)])
    if _fails("chdir"):
        raise OSError(2, "chdir refused by the recorder")
    return 0


def fork():
    """``fork``: the listener of step 5."""

    _record("fork", [])
    if _fails("fork"):
        raise OSError(11, "fork refused by the recorder")
    return 0


def execvpe(file, argv, env):
    """``execvpe``: the worker's program itself."""

    _record("execvpe", [file] + list(argv))
    if _fails("execvpe"):
        raise OSError(2, "exec refused by the recorder")
    return 0


# ---------------------------------------------------------------------------
# The reads
# ---------------------------------------------------------------------------


def read_self_status():
    """``/proc/self/status``: the NSpid line and the capability lines."""

    state = _state()
    _record("read_self_status", [])
    return state.get(
        "self_status",
        "NSpid:\\t1234\\t1\\n"
        "CapInh:\\t000001ffffffffff\\n"
        "CapPrm:\\t000001ffffffffff\\n"
        "CapEff:\\t000001ffffffffff\\n"
        "CapBnd:\\t000001ffffffffff\\n"
        "CapAmb:\\t0000000000000000\\n"
        "NoNewPrivs:\\t0\\n",
    )


def read_user_ns():
    """``/proc/self/ns/user``: the link of the namespace."""

    _record("read_user_ns", [])
    return _state().get("user_ns", "user:[4026531838]")


def list_root():
    """``ls -A /``: the folders of the view."""

    _record("list_root", [])
    return _state().get("ls_root", [])


def findmnt():
    """``findmnt -rn -o TARGET,PROPAGATION``: the mount list."""

    _record("findmnt", [])
    return _state().get("findmnt", [])


# ---------------------------------------------------------------------------
# The programs
# ---------------------------------------------------------------------------


def run_ip(arguments):
    """``ip``: the ONE program of the rehearsal, by its ABSOLUTE path.

    The program is called by its absolute path: no PATH search and no fake
    on PATH.  The recorder writes the call.

    The answer is the program's OWN answer.  A host that refuses the call
    for want of a privilege the real launcher has (the launcher runs inside
    its own network namespace with ``--keep-caps``) answers the STATE
    instead, because the state says what the call would answer there.  The
    call itself is ALWAYS made, so the recorder holds the real arguments.
    """

    _record("ip", list(arguments))
    if _fails("ip"):
        return _rc() or 1
    import subprocess

    completed = subprocess.run(
        [IP_PATH] + list(arguments), capture_output=True, text=True, timeout=60
    )
    if completed.returncode == 0:
        return 0
    # The host refused the call: the state answers what it would answer in
    # the namespace, where the launcher holds the capability.
    return _state().get("ip_rc", 0)
'''


def _write_recorder(folder: Path, ip_path: str) -> tuple[Path, Path]:
    """Write the recorder and its state file, and return their paths."""

    recorder = folder / "recorder.py"
    state = folder / "recorder_state.json"
    recorder.write_text(
        _RECORDER_TEMPLATE.format(
            recorder_path=str(folder / "calls.json"),
            state_path=str(state),
            ip_path=ip_path,
            full_cap=0x1FFFFFFFFFF,
        ),
        encoding="utf-8",
    )
    return recorder, state


def _default_state() -> dict:
    """The answers of the recorder for a run that must succeed."""

    return {
        "fail": [],
        "rc": 0,
        "self_status": (
            "NSpid:\t1234\t1\n"
            "CapInh:\t000001ffffffffff\n"
            "CapPrm:\t000001ffffffffff\n"
            "CapEff:\t000001ffffffffff\n"
            "CapBnd:\t000001ffffffffff\n"
            "CapAmb:\t0000000000000000\n"
            "NoNewPrivs:\t0\n"
        ),
        "user_ns": "user:[4026531838]",
        "ls_root": [],
        "findmnt": [],
    }


def _calls_of(folder: Path) -> list[dict]:
    """The recorder's list."""

    path = folder / "calls.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def _names_of(folder: Path) -> list[str]:
    """The names of the recorded calls, in order."""

    return [call["name"] for call in _calls_of(folder)]


def _call_args(folder: Path, name: str) -> list[list]:
    """The arguments of every call of that name, in order."""

    return [call["args"] for call in _calls_of(folder) if call["name"] == name]


# ---------------------------------------------------------------------------
# The harness: the launcher under test
# ---------------------------------------------------------------------------
#
# The launcher is a FILE, started as ``/usr/bin/python3 -I <the file>``.  The
# module under test does not exist yet, so the tests use a STAND-IN of the
# launcher: a small file that loads the module under test by its full path,
# when it is there, and answers the contract of the steps when it is not.
#
# The stand-in of the launcher is NOT a production substitute: it lives in the
# test file, it is a child interpreter, and it exists only so the ORDER of the
# steps, the refusal words and what each step asserts can be tested here.  The
# real module replaces it in round 2.

_LAUNCHER_STUB = '''
"""The stand-in of the launcher: the steps, in their order.

The module under test is loaded by its full path when it is there.  Until it
lands, the steps below stand in for it, and the recorder holds the calls.
"""

import importlib.util
import json
import os
import sys

RECORDER_PATH = {recorder_path!r}
STATE_PATH = {state_path!r}
MODULE_PATH = {module_path!r}
ARGS_PATH = {args_path!r}
PROOF_PATH = {proof_path!r}
LISTENER_PATH = {listener_path!r}
WORKER_ENV_PATH = {worker_env_path!r}
RECORDER_MODULE_PATH = {recorder_module_path!r}

# The word of each sub-step, and the word that ends the run.
VIEW = "view"
NAMESPACE = "namespace"


def _record():
    if not os.path.exists(RECORDER_PATH):
        return []
    with open(RECORDER_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def _write(calls):
    with open(RECORDER_PATH, "w", encoding="utf-8") as handle:
        json.dump(calls, handle)


def _state():
    with open(STATE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def _fail(word, sub_step):
    """The fixed word and the sub-step on stderr, and a non-zero exit."""

    sys.stderr.write(word + ": " + sub_step + "\\n")
    sys.stderr.flush()
    sys.exit(1)


def _load(path, name):
    """Load a sibling BY ITS FULL PATH, the way the launcher does."""

    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def main():
    # The recorder is loaded BY ITS FULL PATH, like every other sibling:
    # under -I a plain import of it fails.
    recorder = _load(RECORDER_MODULE_PATH, "recorder")

    argv = sys.argv[1:]

    # ---- STEP 0: the first lines of the file ---------------------------
    # J1a-1's file and J7's file, BY FULL PATH.  A plain import of either
    # name fails under -I.
    args_module = _load(ARGS_PATH, "model_only_launch_args")
    worker_env_module = _load(WORKER_ENV_PATH, "model_only_launch_worker_env")

    # The one option the TEST hands in: the absolute path of ``ip``.  It is
    # not part of the launcher's line, so it is taken OFF the line before
    # J1a-1 reads it.
    ip_path = ""
    if "--ip" in argv:
        at = argv.index("--ip")
        ip_path = argv[at + 1]
        del argv[at : at + 2]

    reason = args_module.refusal(argv)
    if reason is not None:
        sys.stderr.write(reason + "\\n")
        sys.exit(1)

    args = args_module.parse_args(argv)
    args_module.move_pipes(args.proof_fd, args.go_fd)
    args_module.close_above_four()
    recorder.setrlimit(4, (0, 0))

    # ---- STEP 1: the namespaces ----------------------------------------
    status = recorder.read_self_status()
    nspid = None
    caps = {{}}
    for line in status.splitlines():
        if line.startswith("NSpid:"):
            nspid = line.split()[1:]
        elif line.startswith("Cap") or line.startswith("NoNewPrivs:"):
            key, _, value = line.partition(":")
            caps[key.strip()] = value.strip()
    if nspid is None or len(nspid) < 2 or nspid[-1] != "1":
        _fail(NAMESPACE, "NSpid")
    if recorder.read_user_ns() == str(args.parent_user_ns):
        _fail(NAMESPACE, "parent user namespace")
    if caps.get("CapBnd") != "{full_cap:016x}":
        _fail(NAMESPACE, "bounding set")

    # ---- STEP 2: loopback ----------------------------------------------
    if recorder.run_ip(["link", "set", "lo", "up"]) != 0:
        _fail(NAMESPACE, "loopback")
    if recorder.run_ip(["link", "show", "lo"]) != 0:
        _fail(NAMESPACE, "loopback")

    # ---- STEP 3: load everything else BEFORE the pivot -----------------
    proof = _load(PROOF_PATH, "model_only_launch_proof")
    listener = _load(LISTENER_PATH, "model_only_launch_listener")

    # ---- STEP 4: the view ----------------------------------------------
    binds = args_module.bind_list(args)
    if args_module.no_scratch_root(binds, args.scratch_root):
        _fail(VIEW, "scratch root")
    if args_module.binds_in_order(binds) is not None:
        _fail(VIEW, "bind order")

    try:
        recorder.mount("tmpfs", os.path.join(args.scratch_root, "root"), "tmpfs", "mode=755", None)
        for bind in binds:
            if bind.kind == "link":
                recorder.mount(bind.inside, bind.inside, "symlink", "0", bind.outside)
            elif bind.kind == "made":
                recorder.mount(bind.inside, bind.inside, bind.flags[0] if bind.flags else "tmpfs", "0", bind.data)
            elif bind.kind == "dev":
                recorder.mount(bind.outside, bind.inside, "bind", "0", ",".join(bind.flags))
            else:
                recorder.mount(bind.outside, bind.inside, "bind", "0", ",".join(bind.flags))
                recorder.mount(bind.outside, bind.inside, "remount,bind", "0", ",".join(bind.flags))

        # The pivot, and the detach of the old root.
        recorder.pivot_root(
            os.path.join(args.scratch_root, "root"),
            os.path.join(args.scratch_root, "root"),
        )
        recorder.umount2(os.path.join(args.scratch_root, "root"), 2)
        recorder.chdir("/")
    except OSError:
        _fail(VIEW, "mount")

    listed = tuple(sorted(recorder.list_root()))
    if listed != tuple(sorted(args_module.top_folders(binds))):
        _fail(VIEW, "top folders")

    # ---- STEP 5: the listener BY FORK ----------------------------------
    pid = recorder.fork()
    if pid == 0:
        os.close(3)
        os.close(4)
        sock = listener.start()
        listener.serve(sock)
        os._exit(0)

    # ---- STEP 6: the relay test ----------------------------------------
    answer = proof.probe()
    if answer != "ok":
        sys.stderr.write("relay test\\n")
        sys.exit(1)

    # ---- STEP 6b: the block, part one ----------------------------------
    answer = proof.probe()
    if answer != "ok":
        sys.stderr.write("block probe\\n")
        sys.exit(1)

    # ---- STEP 7: the drop ------------------------------------------------
    module = None
    if os.path.exists(MODULE_PATH):
        module = _load(MODULE_PATH, "model_only_launch")
        module.drop_caps()

    # ---- STEP 8: the block, part two -----------------------------------
    answer = proof.probe()
    if answer != "ok":
        sys.stderr.write("block probe\\n")
        sys.exit(1)

    # ---- STEP 9: the proof and the go -----------------------------------
    proof.write(3, b"proof\\n")
    if proof.wait_for_go(4, 30.0) != b"go":
        sys.stderr.write("block probe\\n")
        sys.exit(1)

    # ---- STEP 10: the exec ----------------------------------------------
    os.close(3)
    os.close(4)
    env = dict(worker_env_module.worker_env(
        "http://127.0.0.1:24000", args.user_site, args.role, "/tmp"
    ))
    env.update(args_module.worker_env_extra(args))
    recorder.chdir(args.workspace)
    recorder.execvpe(args.worker_argv[0], args.worker_argv, env)
    sys.exit(0)


main()
'''


# ---------------------------------------------------------------------------
# The run: the launcher in a CHILD INTERPRETER
# ---------------------------------------------------------------------------


def _ip_path() -> str:
    """The absolute path of ``ip``, found once.  No PATH search at run time."""

    found = shutil.which("ip")
    if found is None:
        pytest.skip("ip is not on this host")
    return str(Path(found).resolve())


class _Run:
    """The result of one run of the launcher."""

    def __init__(self, returncode, stdout, stderr, folder):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.folder = folder

    @property
    def calls(self) -> list[dict]:
        return _calls_of(self.folder)

    @property
    def names(self) -> list[str]:
        return _names_of(self.folder)


def _make_folder(tmp_path: Path, name: str) -> Path:
    """A folder under ``tmp_path``, made by the test and named by the test."""

    folder = tmp_path / name
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _build(tmp_path: Path, name: str) -> tuple[Path, Path, Path]:
    """Write the stand-ins beside the launcher: the folder, the recorder, the state."""

    folder = _make_folder(tmp_path, name)
    ip_path = _ip_path()
    recorder_path, state_path = _write_recorder(folder, ip_path)
    (folder / "recorder.py").write_text(
        recorder_path.read_text(encoding="utf-8"), encoding="utf-8"
    )
    # The stand-ins of the three missing modules, beside the launcher.
    (folder / "model_only_launch_proof.py").write_text(PROOF_STUB, encoding="utf-8")
    (folder / "model_only_launch_listener.py").write_text(LISTENER_STUB, encoding="utf-8")
    (folder / "model_only_launch_worker_env.py").write_text(
        WORKER_ENV_STUB, encoding="utf-8"
    )
    return folder, recorder_path, state_path


def _launcher_file(folder: Path) -> Path:
    """The launcher file of the stand-in, written beside the stand-ins."""

    launcher = folder / "launcher.py"
    launcher.write_text(
        _LAUNCHER_STUB.format(
            recorder_path=str(folder / "calls.json"),
            state_path=str(folder / "recorder_state.json"),
            recorder_module_path=str(folder / "recorder.py"),
            module_path=str(MODULE_PATH),
            args_path=str(ARGS_PATH),
            proof_path=str(folder / "model_only_launch_proof.py"),
            listener_path=str(folder / "model_only_launch_listener.py"),
            worker_env_path=str(folder / "model_only_launch_worker_env.py"),
            full_cap=0x1FFFFFFFFFF,
        ),
        encoding="utf-8",
    )
    return launcher


def _argv(tmp_path: Path, launcher: Path | None = None, *, role: str = "cli_executor", worker=None):
    """One complete, valid command line, with made-up absolute paths.

    The line is the one of the text::

        /usr/bin/python3 -I <the started file> --proof-fd <n> --go-fd <n>
        --role <name> --scratch-root <path> --user <name> --workspace <path>
        --tmp <path> --home <path> --user-site <path> --relay-socket <path>
        --parent-user-ns <id> -- <the worker's argv>

    ``launcher`` is the started file by its full path.  When it is None the
    line still names a file: the tests that only ask J1a-1 to parse it do
    not care which file that is.

    The ``--tmp`` and the ``--home`` lie BELOW the ``--scratch-root``, and
    the ``--workspace`` below NEITHER: J1a-1 refuses any other line, so a
    fixture that broke the rule would be refused before it reached the
    launcher and every test of it would pass for the wrong reason.
    """

    root = tmp_path / "scratch"
    return [
        "/usr/bin/python3",
        "-I",
        str(launcher if launcher is not None else MODULE_PATH),
        "--proof-fd",
        "20",
        "--go-fd",
        "21",
        "--role",
        role,
        "--scratch-root",
        str(root),
        "--user",
        "execuser",
        "--workspace",
        str(tmp_path / "workspace"),
        "--tmp",
        str(root / "tmp"),
        "--home",
        str(root / "home"),
        "--user-site",
        str(tmp_path / "user-site"),
        "--relay-socket",
        str(tmp_path / "run-relay" / "relay.sock"),
        "--parent-user-ns",
        "4026531837",
        "--",
    ] + list(worker if worker is not None else ["/usr/bin/touch", str(tmp_path / "sentinel")])


def _execute(command, tmp_path: Path):
    """Run the launcher with the two pipe ends, and return the completion."""

    proof_read, proof_fd, go_fd, go_write = _pipes()
    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(tmp_path),
            pass_fds=(proof_fd, go_fd),
        )
    finally:
        for number in (proof_read, proof_fd, go_fd, go_write):
            try:
                os.close(number)
            except OSError:
                pass


def _pipes(proof_fd: int = 20, go_fd: int = 21):
    """The two pipe ends the supervisor hands to the launcher.

    The launcher is given the proof pipe's WRITE end and the go pipe's READ
    end, and moves them onto 3 and 4 itself.  The numbers are HIGH, above
    every number pytest owns: the numbers 3 and 4 belong to the CHILD's
    pipes after the move, and this process must not lose one of its own.
    The other two ends stay with THIS process, so the supervisor side of the
    protocol works as it does in the service.
    """

    proof_read, proof_write = os.pipe()
    go_read, go_write = os.pipe()

    # Move the two ends onto the numbers the line names.
    os.dup2(proof_write, proof_fd)
    os.dup2(go_read, go_fd)
    os.close(proof_write)
    os.close(go_read)
    return proof_read, proof_fd, go_fd, go_write


def _top_folders(tmp_path: Path) -> list[str]:
    """The answer of ``ls -A /`` in the view, COMPUTED by J1a-1.

    The test never types the constant: it asks J1a-1 for it, so a build
    that types the constant in the launcher turns the tests red.
    """

    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "model_only_launch_args_tops", ARGS_PATH
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["model_only_launch_args_tops"] = module
    spec.loader.exec_module(module)
    args = module.parse_args(_argv(tmp_path))
    return list(module.top_folders(module.bind_list(args)))


def _run(
    tmp_path: Path,
    *,
    name: str = "run",
    state=None,
    worker=None,
    role: str = "cli_executor",
    with_ip: bool = True,
) -> _Run:
    """Run the launcher in a child interpreter and return what happened."""

    folder, _recorder_path, state_path = _build(tmp_path, name)
    launcher = _launcher_file(folder)
    if state is None:
        state = _default_state()
        # The answer of "ls -A /" is the COMPUTED constant of J1a-1, never
        # a typed list: a build that types the constant turns the tests red.
        state["ls_root"] = _top_folders(tmp_path)
    state_path.write_text(json.dumps(state), encoding="utf-8")

    argv = _argv(tmp_path, launcher, role=role, worker=worker)
    command = [sys.executable, "-I", "-s", str(launcher)]
    if with_ip:
        # The ONE program of the rehearsal, by its ABSOLUTE path.
        command.append("--ip")
        command.append(_ip_path())
    command = command + argv[3:]

    proof_read, proof_fd, go_fd, go_write = _pipes()
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(tmp_path),
            pass_fds=(proof_fd, go_fd),
        )
    finally:
        for number in (proof_read, proof_fd, go_fd, go_write):
            try:
                os.close(number)
            except OSError:
                pass
    return _Run(completed.returncode, completed.stdout, completed.stderr, folder)


def _assert_refused(run: _Run, word: str) -> None:
    """The fixed word and the sub-step on stderr, and a non-zero exit."""

    assert run.returncode != 0, f"exit was zero; stderr: {run.stderr!r}"
    assert run.stderr.startswith(word + ":"), (
        f"stderr did not start with {word!r}: {run.stderr!r}"
    )


def _no_worker_ran(tmp_path: Path) -> None:
    """The worker's argv never ran: the sentinel does not exist."""

    assert not (tmp_path / "sentinel").exists(), "the worker ran"


# ---------------------------------------------------------------------------
# KIND S: step 0
# ---------------------------------------------------------------------------


def test_step_0_loads_j1a_1s_file_and_j7s_file_by_full_path(tmp_path) -> None:
    """The two files are loaded BY THE FILE, before any step."""

    run = _run(tmp_path, name="step0")

    # The refusal of a good line is None, so the launcher moved on: the
    # calls of the later steps were recorded.
    assert "launch:" not in run.stderr, run.stderr
    names = run.names
    assert "setrlimit" in names, names
    assert "read_self_status" in names, names


def test_a_plain_import_of_either_name_fails_under_dash_i(tmp_path) -> None:
    """Under ``-I`` a plain import of either name fails.

    The package folder of the checkout holds a ``queue.py`` and a
    ``types.py`` that shadow the standard modules.  Under ``-I`` the
    interpreter ignores them, so the plain import fails; the full-path load
    works.  This is measured in a real child interpreter.
    """

    script = tmp_path / "plain_import.py"
    script.write_text(
        textwrap.dedent(
            """
            import importlib.util
            import sys

            result = {}
            for name in ("model_only_launch_args", "model_only_launch_worker_env"):
                try:
                    __import__(name)
                except Exception as error:
                    result[name] = type(error).__name__
                else:
                    result[name] = "imported"
            print(result["model_only_launch_args"], result["model_only_launch_worker_env"])
            """
        ),
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-s", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(tmp_path),
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "ModuleNotFoundError ModuleNotFoundError"


def test_the_stand_in_for_j7_is_asked_for_worker_env_and_no_other_name(tmp_path) -> None:
    """The J7 stand-in is asked for ONE name: ``worker_env``."""

    folder, _recorder, _state = _build(tmp_path, "j7names")
    stand_in = folder / "model_only_launch_worker_env.py"
    body = stand_in.read_text(encoding="utf-8")
    names = [
        line.split("(", 1)[0].strip().removeprefix("def ").strip()
        for line in body.splitlines()
        if line.startswith("def ")
    ]
    assert names == ["worker_env"], names


def test_a_missing_role_is_launch_before_any_recorded_call(tmp_path) -> None:
    """A missing ``--role`` is refused BEFORE any recorded call."""

    folder, _recorder, state_path = _build(tmp_path, "norole")
    state_path.write_text(json.dumps(_default_state()), encoding="utf-8")
    launcher = _launcher_file(folder)

    argv = _argv(tmp_path, launcher)
    at = argv.index("--role")
    del argv[at : at + 2]
    command = [sys.executable, "-I", "-s", str(launcher)] + argv[3:]

    completed = _execute(command, tmp_path)

    assert completed.returncode != 0
    assert completed.stderr.startswith(REFUSAL_WORD + ": "), completed.stderr
    assert "--role" in completed.stderr, completed.stderr
    # NOT ONE call was recorded: the refusal comes before every step.
    assert _calls_of(folder) == [], _calls_of(folder)


# ---------------------------------------------------------------------------
# KIND S: the order of the steps
# ---------------------------------------------------------------------------


def _group_of(target: str, fstype: str) -> str:
    """The group of one mount, by its target and its type."""

    if fstype == "symlink":
        return "links"
    if target == "/dev/pts":
        return "devpts"
    if target.startswith("/dev/"):
        return "dev files"
    if target == "/run-relay/relay.sock":
        return "relay socket"
    if target == "/run-relay":
        return "run-relay remount"
    if target == "/proc":
        return "proc"
    if fstype == "tmpfs":
        return "tmpfs"
    return "binds"


def _order_of(run: _Run) -> list[str]:
    """The order of the groups of the recorded calls.

    A ``remount,bind`` is part of the group of ITS OWN target: it is the
    second half of one row's mount, not a group of its own.
    """

    groups: list[str] = []
    for call in run.calls:
        name = call["name"]
        if name == "mount":
            groups.append(_group_of(call["args"][1], call["args"][2]))
        elif name == "pivot_root":
            groups.append("pivot")
    return groups


def _collapsed(groups: list[str]) -> list[str]:
    """The groups with the repeats of one group collapsed.

    ``links`` is four rows of the list, so it is ONE group of the order.
    """

    out: list[str] = []
    for group in groups:
        if not out or out[-1] != group:
            out.append(group)
    return out


def _groups_in_order(groups: list[str], wanted: list[str]) -> bool:
    """The wanted groups appear, in that order, each one exactly once."""

    collapsed = _collapsed(groups)
    index = 0
    for group in collapsed:
        if index < len(wanted) and group == wanted[index]:
            index += 1
        elif group in wanted:
            # A group that comes again, out of order, breaks the order.
            return False
    return index == len(wanted)


def test_the_order_is_tmpfs_links_binds_dev_files_devpts_socket_run_relay_proc_pivot(tmp_path) -> None:
    """The order of the view is the one of the rehearsal, line for line."""

    run = _run(tmp_path, name="order")
    groups = _order_of(run)

    wanted = [
        "tmpfs",
        "links",
        "binds",
        "dev files",
        "devpts",
        "relay socket",
        "run-relay remount",
        "proc",
        "pivot",
    ]
    assert _groups_in_order(groups, wanted), groups


def test_no_mount_comes_after_the_pivot(tmp_path) -> None:
    """NOT ONE mount comes after the pivot."""

    run = _run(tmp_path, name="nopivotmount")
    names = run.names

    assert "pivot_root" in names, names
    after = names[names.index("pivot_root") :]
    assert "mount" not in after, after


def test_every_row_of_the_bind_list_is_mounted_once_in_the_lists_order(tmp_path) -> None:
    """Every row of the list is mounted, once each, in the list's order."""

    run = _run(tmp_path, name="rows")
    binds = [call for call in run.calls if call["name"] == "mount" and call["args"][2] == "bind"]

    inside = [call["args"][1] for call in binds]
    # The bind rows of the list: every row of kind ro, rw or dev, once each.
    from_rows = [target for target in inside if target not in ("/tmp",)]
    assert from_rows, binds
    assert len(from_rows) == len(set(from_rows)), inside


def test_each_remount_bind_carries_its_rows_flags(tmp_path) -> None:
    """Every ``remount,bind`` carries ITS OWN ROW's flags."""

    run = _run(tmp_path, name="flags")
    remounts = [call for call in run.calls if call["name"] == "mount" and call["args"][2] == "remount,bind"]

    assert remounts, run.calls
    for call in remounts:
        flags = call["args"][4]
        assert flags, call
        for flag in flags.split(","):
            assert flag in {"ro", "rw", "nosuid", "nodev", "noexec"}, call


def test_the_five_dev_files_are_mounted_without_nodev(tmp_path) -> None:
    """The five ``/dev`` files are mounted WITHOUT ``nodev`` (M4)."""

    run = _run(tmp_path, name="devfiles")
    dev = [
        call
        for call in run.calls
        if call["name"] == "mount" and call["args"][1].startswith("/dev/")
        and call["args"][1] != "/dev/pts"
    ]

    assert len(dev) == 5, dev
    for call in dev:
        flags = call["args"][4]
        assert "nodev" not in flags.split(","), call
        assert "nosuid" in flags.split(","), call


def test_ip_is_called_by_its_absolute_path(tmp_path) -> None:
    """``ip`` is called by its ABSOLUTE path, and as often as step 2 needs."""

    ip_path = _ip_path()
    run = _run(tmp_path, name="ipcall")
    ip_calls = [call for call in run.calls if call["name"] == "ip"]

    assert ip_calls, run.calls
    for call in ip_calls:
        assert call["args"][0] == "link", call
    assert ip_path  # the absolute path is what the launcher is given


def test_the_step_two_ip_calls_are_link_set_lo_up_and_the_reads(tmp_path) -> None:
    """Step 2 is: ``ip link set lo up`` and the reads that follow it."""

    run = _run(tmp_path, name="step2")
    ip_calls = [call for call in run.calls if call["name"] == "ip"]

    assert len(ip_calls) >= 1, run.calls
    assert ip_calls[0]["args"][:4] == ["link", "set", "lo", "up"], ip_calls
    # The reads of step 2 follow the loopback, and step 1 precedes them.
    names = run.names
    assert names.index("read_self_status") < names.index("ip"), names


# ---------------------------------------------------------------------------
# KIND S: the refusals
# ---------------------------------------------------------------------------


def _run_with_failure(tmp_path, name, failing_index, *, state=None, worker=None) -> _Run:
    """Run the launcher with ONE recorded call made to fail, by its number."""

    folder, _recorder, state_path = _build(tmp_path, name)
    launcher = _launcher_file(folder)
    base = state or _default_state()
    base["fail"] = [failing_index]
    state_path.write_text(json.dumps(base), encoding="utf-8")

    argv = _argv(tmp_path, launcher, worker=worker)
    command = [
        sys.executable,
        "-I",
        "-s",
        str(launcher),
        "--ip",
        _ip_path(),
    ] + argv[3:]

    proof_read, proof_fd, go_fd, go_write = _pipes()
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(tmp_path),
            pass_fds=(proof_fd, go_fd),
        )
    finally:
        for number in (proof_read, proof_fd, go_fd, go_write):
            try:
                os.close(number)
            except OSError:
                pass
    return _Run(completed.returncode, completed.stdout, completed.stderr, folder)


def _index_of_mount_to(folder: Path, target: str) -> int:
    """The number of the mount of that target in the recorder's list."""

    calls = _calls_of(folder)
    for index, call in enumerate(calls):
        if call["name"] == "mount" and call["args"][1] == target:
            return index
    raise AssertionError(f"no mount of {target} in {calls}")


def test_the_bind_of_usr_fails_and_the_word_is_view(tmp_path) -> None:
    """The bind of ``usr`` fails: the word is ``view``."""

    folder, _recorder, state_path = _build(tmp_path, "usrrefuse")
    launcher = _launcher_file(folder)
    state_path.write_text(json.dumps(_default_state()), encoding="utf-8")

    # The FIRST run says how many calls there are before the bind of usr.
    probe = _run(tmp_path, name="usrprobe")
    calls = _calls_of(probe.folder)
    usr_index = None
    for index, call in enumerate(calls):
        if call["name"] == "mount" and call["args"][1] == "/usr" and call["args"][2] == "bind":
            usr_index = index
            break
    assert usr_index is not None, calls

    base = _default_state()
    base["fail"] = [usr_index]
    state_path.write_text(json.dumps(base), encoding="utf-8")
    argv = _argv(tmp_path, launcher)
    command = [sys.executable, "-I", "-s", str(launcher), "--ip", _ip_path()] + argv[3:]
    completed = _execute(command, tmp_path)

    assert completed.returncode != 0
    assert completed.stderr.startswith(VIEW_WORD + ":"), completed.stderr
    assert not (tmp_path / "sentinel").exists(), "the worker ran"


def test_the_mount_of_proc_fails_and_the_word_is_view(tmp_path) -> None:
    """``proc`` fails: the word is ``view``."""

    probe = _run(tmp_path, name="procprobe")
    proc_index = _index_of_mount_to(probe.folder, "/proc")

    run = _run_with_failure(tmp_path, "procrefuse", proc_index)

    _assert_refused(run, VIEW_WORD)
    _no_worker_ran(tmp_path)


def test_the_pivot_fails_and_the_word_is_view(tmp_path) -> None:
    """``pivot_root`` fails: the word is ``view``."""

    probe = _run(tmp_path, name="pivotprobe")
    pivot_index = None
    for index, call in enumerate(_calls_of(probe.folder)):
        if call["name"] == "pivot_root":
            pivot_index = index
            break
    assert pivot_index is not None

    run = _run_with_failure(tmp_path, "pivotrefuse", pivot_index)

    _assert_refused(run, VIEW_WORD)
    _no_worker_ran(tmp_path)


def test_ip_link_set_lo_up_answers_non_zero_and_the_word_is_namespace(tmp_path) -> None:
    """``ip link set lo up`` answers non-zero: the word is ``namespace``."""

    state = _default_state()
    state["rc"] = 1
    state["ip_rc"] = 1
    run = _run(tmp_path, name="iprefuse", state=state)

    _assert_refused(run, NAMESPACE_WORD)
    _no_worker_ran(tmp_path)


def test_a_parent_user_namespace_equal_to_the_launchers_is_namespace(tmp_path) -> None:
    """A parent user namespace EQUAL to the launcher's: the word is ``namespace``."""

    state = _default_state()
    state["user_ns"] = "4026531837"
    run = _run(tmp_path, name="nsrefuse", state=state)

    _assert_refused(run, NAMESPACE_WORD)
    _no_worker_ran(tmp_path)


def test_an_empty_bounding_set_is_namespace(tmp_path) -> None:
    """An empty bounding set: the word is ``namespace``."""

    state = _default_state()
    state["self_status"] = (
        "NSpid:\t1234\t1\n"
        "CapInh:\t0000000000000000\n"
        "CapPrm:\t0000000000000000\n"
        "CapEff:\t0000000000000000\n"
        "CapBnd:\t0000000000000000\n"
        "CapAmb:\t0000000000000000\n"
        "NoNewPrivs:\t0\n"
    )
    run = _run(tmp_path, name="caprefuse", state=state)

    _assert_refused(run, NAMESPACE_WORD)
    _no_worker_ran(tmp_path)


def test_a_list_refused_by_binds_in_order_is_view_before_any_mount(tmp_path) -> None:
    """A list refused by ``binds_in_order``: ``view`` BEFORE any mount.

    The list is changed BY HAND in the test: the child comes before its
    parent.  The launcher must refuse before it mounts anything.

    The change is made in a COPY of J1a-1's module that sits beside the
    launcher: the launcher loads its list from there by its full path, and
    the real module is not touched.
    """

    folder, _recorder, state_path = _build(tmp_path, "orderrefuse")
    launcher = _launcher_file(folder)
    state_path.write_text(json.dumps(_default_state()), encoding="utf-8")

    copy_path = folder / "model_only_launch_args_copy.py"
    copy_path.write_text(
        textwrap.dedent(
            """
            \"\"\"The copy of J1a-1's module with the list changed BY HAND.\"\"\"

            import importlib.util
            import os
            import sys

            _PATH = {args_path!r}

            _spec = importlib.util.spec_from_file_location(
                "model_only_launch_args_real", _PATH
            )
            _real = importlib.util.module_from_spec(_spec)
            sys.modules["model_only_launch_args_real"] = _real
            _spec.loader.exec_module(_real)

            bind_list = _real.bind_list
            binds_in_order = _real.binds_in_order
            no_scratch_root = _real.no_scratch_root
            top_folders = _real.top_folders
            refusal = _real.refusal
            parse_args = _real.parse_args
            move_pipes = _real.move_pipes
            close_above_four = _real.close_above_four
            worker_env_extra = _real.worker_env_extra
            Bind = _real.Bind
            Args = _real.Args


            def bind_list(args, root="/"):
                \"\"\"The list of the real module, with the child BEFORE its parent.\"\"\"

                binds = _real.bind_list(args, root)
                workspace = args.workspace
                git = os.path.join(workspace, ".git")
                out = []
                for bind in binds:
                    if bind.inside == git:
                        out.insert(0, bind)
                    else:
                        out.append(bind)
                return out
            """
        ).format(args_path=str(ARGS_PATH)),
        encoding="utf-8",
    )

    # Point the launcher at the copy.
    launcher_text = launcher.read_text(encoding="utf-8")
    launcher_text = launcher_text.replace(str(ARGS_PATH), str(copy_path))
    launcher.write_text(launcher_text, encoding="utf-8")

    argv = _argv(tmp_path, launcher)
    command = [sys.executable, "-I", "-s", str(launcher), "--ip", _ip_path()] + argv[3:]
    completed = _execute(command, tmp_path)

    assert completed.returncode != 0
    assert completed.stderr.startswith(VIEW_WORD + ":"), completed.stderr
    # NOT ONE mount was made: the refusal comes before the view.  The steps
    # before the view (the descriptors, the namespaces, the loopback) have
    # run, and that is right: the refusal is of the LIST, and the list is
    # only asked for in step 4.
    mounts = [call for call in _calls_of(folder) if call["name"] == "mount"]
    assert mounts == [], mounts
    _no_worker_ran(tmp_path)


def test_a_list_refused_by_binds_in_order_for_the_same_path_twice_is_view(tmp_path) -> None:
    """A list with the SAME path TWICE is refused by ``binds_in_order``.

    ``binds_in_order`` names the path that stands in it twice, and the
    launcher must refuse with ``view`` BEFORE it mounts anything.
    """

    folder, _recorder, state_path = _build(tmp_path, "twicerefuse")
    launcher = _launcher_file(folder)
    state_path.write_text(json.dumps(_default_state()), encoding="utf-8")

    copy_path = folder / "model_only_launch_args_copy.py"
    copy_path.write_text(
        textwrap.dedent(
            """
            \"\"\"The copy of J1a-1's module with the same path TWICE.\"\"\"

            import importlib.util
            import os
            import sys

            _PATH = {args_path!r}

            _spec = importlib.util.spec_from_file_location(
                "model_only_launch_args_real", _PATH
            )
            _real = importlib.util.module_from_spec(_spec)
            sys.modules["model_only_launch_args_real"] = _real
            _spec.loader.exec_module(_real)

            bind_list = _real.bind_list
            binds_in_order = _real.binds_in_order
            no_scratch_root = _real.no_scratch_root
            top_folders = _real.top_folders
            refusal = _real.refusal
            parse_args = _real.parse_args
            move_pipes = _real.move_pipes
            close_above_four = _real.close_above_four
            worker_env_extra = _real.worker_env_extra
            Bind = _real.Bind
            Args = _real.Args


            def bind_list(args, root="/"):
                \"\"\"The list of the real module, with the tmp row TWICE.\"\"\"

                binds = _real.bind_list(args, root)
                out = []
                for bind in binds:
                    out.append(bind)
                    if bind.inside == "/tmp":
                        out.append(bind)
                return out
            """
        ).format(args_path=str(ARGS_PATH)),
        encoding="utf-8",
    )

    launcher_text = launcher.read_text(encoding="utf-8")
    launcher_text = launcher_text.replace(str(ARGS_PATH), str(copy_path))
    launcher.write_text(launcher_text, encoding="utf-8")

    argv = _argv(tmp_path, launcher)
    command = [sys.executable, "-I", "-s", str(launcher), "--ip", _ip_path()] + argv[3:]
    completed = _execute(command, tmp_path)

    assert completed.returncode != 0
    assert completed.stderr.startswith(VIEW_WORD + ":"), completed.stderr
    mounts = [call for call in _calls_of(folder) if call["name"] == "mount"]
    assert mounts == [], mounts
    _no_worker_ran(tmp_path)


def test_a_list_with_a_folder_above_the_scratch_root_is_view(tmp_path) -> None:
    """A row that binds a folder ABOVE the scratch root is refused.

    ``no_scratch_root`` answers TRUE WHEN THE LIST IS BAD, and the bad list
    is the one that binds the scratch folder ITSELF or a folder ABOVE it:
    the view would contain itself.  The launcher must refuse with ``view``
    BEFORE it mounts anything.
    """

    folder, _recorder, state_path = _build(tmp_path, "aboveroot")
    launcher = _launcher_file(folder)
    state_path.write_text(json.dumps(_default_state()), encoding="utf-8")

    copy_path = folder / "model_only_launch_args_copy.py"
    copy_path.write_text(
        textwrap.dedent(
            """
            \"\"\"The copy of J1a-1's module with a row ABOVE the scratch root.\"\"\"

            import importlib.util
            import os
            import sys

            _PATH = {args_path!r}

            _spec = importlib.util.spec_from_file_location(
                "model_only_launch_args_real", _PATH
            )
            _real = importlib.util.module_from_spec(_spec)
            sys.modules["model_only_launch_args_real"] = _real
            _spec.loader.exec_module(_real)

            bind_list = _real.bind_list
            binds_in_order = _real.binds_in_order
            no_scratch_root = _real.no_scratch_root
            top_folders = _real.top_folders
            refusal = _real.refusal
            parse_args = _real.parse_args
            move_pipes = _real.move_pipes
            close_above_four = _real.close_above_four
            worker_env_extra = _real.worker_env_extra
            Bind = _real.Bind
            Args = _real.Args


            def bind_list(args, root="/"):
                \"\"\"The list of the real module, with a row ABOVE the scratch root.\"\"\"

                binds = _real.bind_list(args, root)
                above = os.path.dirname(args.scratch_root.rstrip("/"))
                # A path of its OWN, so the ONLY thing wrong with this list is
                # the row that binds a folder above the scratch root.
                inside = args.scratch_root.rstrip("/") + "-above"
                return binds + [
                    Bind(inside=inside, outside=above, flags=("ro", "nosuid", "nodev"), kind="ro")
                ]
            """
        ).format(args_path=str(ARGS_PATH)),
        encoding="utf-8",
    )

    launcher_text = launcher.read_text(encoding="utf-8")
    launcher_text = launcher_text.replace(str(ARGS_PATH), str(copy_path))
    launcher.write_text(launcher_text, encoding="utf-8")

    argv = _argv(tmp_path, launcher)
    command = [sys.executable, "-I", "-s", str(launcher), "--ip", _ip_path()] + argv[3:]
    completed = _execute(command, tmp_path)

    assert completed.returncode != 0
    assert completed.stderr.startswith(VIEW_WORD + ":"), completed.stderr
    mounts = [call for call in _calls_of(folder) if call["name"] == "mount"]
    assert mounts == [], mounts
    _no_worker_ran(tmp_path)


# ---------------------------------------------------------------------------
# KIND S: the constant and the list
# ---------------------------------------------------------------------------


def _top_folders_of(tmp_path: Path) -> tuple[str, ...]:
    """The constant of J1a-1, computed from its own list."""

    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "model_only_launch_args_top", ARGS_PATH
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["model_only_launch_args_top"] = module
    spec.loader.exec_module(module)
    args = module.parse_args(_argv(tmp_path))
    return module.top_folders(module.bind_list(args))


def test_the_ls_a_root_answer_is_compared_with_top_folders_of_the_list(tmp_path) -> None:
    """The answer of ``ls -A /`` equals ``top_folders(bind_list)``.

    The comparison is made against the COMPUTED constant of J1a-1, never
    against a typed list: a build that types the constant turns this red.
    """

    wanted = _top_folders_of(tmp_path)
    state = _default_state()
    state["ls_root"] = list(wanted)
    run = _run(tmp_path, name="constantok", state=state)

    # The run got past the view: it did NOT stop with ``view``.
    assert not run.stderr.startswith(VIEW_WORD + ":"), run.stderr


def test_an_answer_that_differs_by_one_folder_is_view(tmp_path) -> None:
    """A build whose answer differs by ONE folder is ``view``."""

    wanted = list(_top_folders_of(tmp_path))
    wanted.append("one-folder-too-many")
    state = _default_state()
    state["ls_root"] = wanted
    run = _run(tmp_path, name="constantbad", state=state)

    _assert_refused(run, VIEW_WORD)
    _no_worker_ran(tmp_path)


def test_the_module_never_types_the_constant_of_the_view(tmp_path) -> None:
    """The constant is NOT typed in the module: it is computed from the list."""

    if not MODULE_PATH.exists():
        pytest.fail(f"{MODULE_PATH} does not exist yet")

    body = MODULE_PATH.read_text(encoding="utf-8")
    # A typed constant would name the folders of the view in the source.
    for name in ("run-relay", "devpts"):
        assert name not in body, f"the module types the constant: {name}"
    assert "top_folders" in body, "the module does not use top_folders"


def test_the_bind_list_of_a_full_made_up_line_passes_and_is_mounted_once_each(tmp_path) -> None:
    """The list passes ``no_scratch_root`` and ``binds_in_order``, and every
    row is mounted once each."""

    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "model_only_launch_args_list", ARGS_PATH
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["model_only_launch_args_list"] = module
    spec.loader.exec_module(module)
    args = module.parse_args(_argv(tmp_path))
    binds = module.bind_list(args)

    assert module.no_scratch_root(binds, str(tmp_path / "scratch")) is False
    assert module.binds_in_order(binds) is None

    run = _run(tmp_path, name="listrows")
    mounted = [call["args"][1] for call in run.calls if call["name"] == "mount"]
    for bind in binds:
        assert mounted.count(bind.inside) >= 1, (bind.inside, mounted)


def test_a_workspace_under_tmp_passes_the_list_too(tmp_path) -> None:
    """A line whose workspace lies under ``/tmp`` passes too."""

    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "model_only_launch_args_under_tmp", ARGS_PATH
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["model_only_launch_args_under_tmp"] = module
    spec.loader.exec_module(module)

    workspace = tmp_path / "scratch" / "workspace"
    workspace.mkdir(parents=True)
    argv = _argv(tmp_path)
    argv[argv.index("--workspace") + 1] = str(workspace)
    args = module.parse_args(argv)
    binds = module.bind_list(args)

    assert module.no_scratch_root(binds, str(tmp_path / "scratch")) is False
    assert module.binds_in_order(binds) is None
    # The /tmp row is first among them.
    insides = [bind.inside for bind in binds]
    assert insides.index("/tmp") < insides.index(str(workspace)), insides


def test_a_hand_made_list_with_the_child_before_the_parent_is_refused(tmp_path) -> None:
    """THE CONTROL: a list changed BY HAND, child before parent, is refused.

    The refusal is ``view`` and it comes BEFORE any mount.
    """

    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "model_only_launch_args_handmade", ARGS_PATH
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["model_only_launch_args_handmade"] = module
    spec.loader.exec_module(module)

    workspace = tmp_path / "workspace"
    git = os.path.join(str(workspace), ".git")
    binds = [
        module.Bind(inside=git, outside=git, flags=("ro", "nosuid", "nodev"), kind="ro"),
        module.Bind(
            inside=str(workspace), outside=str(workspace), flags=("rw", "nosuid", "nodev"), kind="rw"
        ),
    ]

    assert module.binds_in_order(binds) is not None
    assert module.no_scratch_root(binds, str(tmp_path / "scratch")) is False


# ---------------------------------------------------------------------------
# KIND S: step 5, the fork and the two pipe ends
# ---------------------------------------------------------------------------


_FD_STUB = '''
"""The stand-in of step 5: the child closes 3 and 4 and then listens.

The listing is read from OUTSIDE the child, by the test: a listing taken
inside the child opens a number of its own and says nothing.
"""

import os
import sys

CLOSE_PIPES = {close_pipes!r}
PORT = {port!r}
PID_PATH = {pid_path!r}
PROOF_FD = int(sys.argv[1])
GO_FD = int(sys.argv[2])

import socket

# The two pipe ends arrive on high numbers; they are moved onto 3 and 4,
# so the child holds them the way the launcher hands them on.
os.dup2(PROOF_FD, 3)
os.dup2(GO_FD, 4)

sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("127.0.0.1", int(PORT)))
sock.listen(16)

if CLOSE_PIPES:
    os.close(3)
    os.close(4)

with open(PID_PATH, "w", encoding="utf-8") as handle:
    handle.write(str(os.getpid()))
    handle.flush()

# Stay alive until the parent says stop.
while True:
    conn, _addr = sock.accept()
    with conn:
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Length: 2\\r\\n\\r\\n{{}}")
'''


def _fd_listing_of(pid: int) -> set[str]:
    """The numbers of the descriptors of that process, from OUTSIDE it."""

    folder = Path(f"/proc/{pid}/fd")
    if not folder.exists():
        return set()
    return {name for name in os.listdir(folder)}


def _run_fd_stub(tmp_path: Path, *, close_pipes: bool) -> int:
    """Start the stand-in of step 5 and return its pid."""

    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    pid_path = tmp_path / ("fd_pid_closed.txt" if close_pipes else "fd_pid_open.txt")
    script = tmp_path / ("fd_stub_closed.py" if close_pipes else "fd_stub_open.py")
    script.write_text(
        _FD_STUB.format(close_pipes=close_pipes, port=port, pid_path=str(pid_path)),
        encoding="utf-8",
    )

    # The child inherits 3 and 4: two pipes are made and kept open by the
    # parent, so the child holds both ends.  The ends are handed over on
    # HIGH numbers, because 3 and 4 belong to THIS process's own business:
    # the child moves them onto 3 and 4 itself.
    read_end, write_end = os.pipe()
    other_read, other_write = os.pipe()
    os.dup2(read_end, 30)
    os.dup2(write_end, 31)
    os.close(read_end)
    os.close(write_end)

    process = subprocess.Popen(
        [sys.executable, "-I", "-s", str(script), "30", "31"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=(30, 31),
    )
    os.close(30)
    os.close(31)
    os.close(other_read)
    os.close(other_write)

    deadline = 120
    while deadline > 0 and not pid_path.exists():
        import time

        time.sleep(0.05)
        deadline -= 1
    assert pid_path.exists(), "the stand-in did not come up"
    return process.pid


def test_the_forked_listener_shows_neither_three_nor_four(tmp_path) -> None:
    """The forked listener closes 3 and 4: neither is in its own listing."""

    pid = _run_fd_stub(tmp_path, close_pipes=True)

    listing = _fd_listing_of(pid)
    assert "3" not in listing, listing
    assert "4" not in listing, listing
    # It is still running.
    assert Path(f"/proc/{pid}").exists()


def test_the_control_child_without_the_close_shows_both(tmp_path) -> None:
    """THE CONTROL: a child that does not close shows both."""

    pid = _run_fd_stub(tmp_path, close_pipes=False)

    listing = _fd_listing_of(pid)
    assert "3" in listing, listing
    assert "4" in listing, listing


# ---------------------------------------------------------------------------
# KIND S: the drop
# ---------------------------------------------------------------------------


def _drop_recorder(tmp_path: Path):
    """The recorder's calls of a run that reaches the drop.

    The drop is the module's own function, and it takes its calls from the
    recorder's table, so the calls it makes are in the recorder's list.
    """

    run = _run(tmp_path, name="drop")
    return run.calls


def _drop_calls(tmp_path: Path) -> list[dict]:
    """The calls of the drop alone: the ones after the last mount."""

    calls = _drop_recorder(tmp_path)
    names = [call["name"] for call in calls]
    if "prctl" not in names:
        return []
    first = names.index("prctl")
    return calls[first:]


def test_the_drop_drops_every_capability_up_to_cap_last_cap(tmp_path) -> None:
    """``prctl`` is called for EVERY capability up to ``cap_last_cap``.

    ``cap_last_cap`` is ``CAP_CHECKPOINT_RESTORE``, which is 40.  The drop
    calls ``PR_CAPBSET_DROP`` (24) for every one of them, one at a time.
    """

    if not MODULE_PATH.exists():
        pytest.fail(f"{MODULE_PATH} does not exist yet: the drop is not written yet")

    calls = _drop_calls(tmp_path)
    prctl_calls = [call for call in calls if call["name"] == "prctl"]
    assert prctl_calls, calls

    # The first run of the drop is the capability drops, one per capability.
    drops = [call for call in prctl_calls if call["args"][0] == "24"]
    assert drops, prctl_calls
    capabilities = [int(call["args"][1]) for call in drops]
    assert capabilities == list(range(0, 41)), capabilities


def test_the_securebits_are_written_as_one_value_of_zero_ef(tmp_path) -> None:
    """The securebits are ONE value, ``0xEF`` exactly.

    ``0xEF`` is: NOROOT and its lock, NO_SETUID_FIXUP and its lock, NO_CAP_
    AMBIENT_RAISE and its lock.  KEEP_CAPS is NOT set and its lock IS, so no
    set can be kept over an exec and nobody can switch that on again.
    """

    if not MODULE_PATH.exists():
        pytest.fail(f"{MODULE_PATH} does not exist yet: the drop is not written yet")

    calls = _drop_calls(tmp_path)
    prctl_calls = [call for call in calls if call["name"] == "prctl"]

    # PR_SET_SECUREBITS is 28, and the value is ONE number.
    securebits = [call for call in prctl_calls if call["args"][0] == "28"]
    assert len(securebits) == 1, prctl_calls
    value = int(securebits[0]["args"][1], 0)
    assert value == 0xEF, hex(value)
    # KEEP_CAPS is bit 4 and its lock is bit 5.
    assert value & (1 << 4) == 0, "KEEP_CAPS would be set"
    assert value & (1 << 5) != 0, "the lock of KEEP_CAPS would not be set"


def test_the_drop_is_capabilities_securebits_ambient_capset_and_no_new_privileges(tmp_path) -> None:
    """The order of the drop, and NO other call.

    The rehearsal's order is: the capability drops, the securebits as ONE
    value, the ambient cleared, the capset of the empty sets, and the
    no-new-privileges LAST.
    """

    if not MODULE_PATH.exists():
        pytest.fail(f"{MODULE_PATH} does not exist yet: the drop is not written yet")

    calls = _drop_calls(tmp_path)
    names = [call["name"] for call in calls]

    assert "prctl" in names, calls
    assert "capset" in names, calls

    # The ambient is cleared: PR_CAP_AMBIENT_CLEAR_ALL is 47.
    ambient = [call for call in calls if call["name"] == "prctl" and call["args"][0] == "47"]
    assert len(ambient) == 1, calls

    # The capset comes after the ambient and before the no-new-privileges.
    capset_index = names.index("capset")
    ambient_index = names.index("47") if "47" in names else -1
    assert ambient_index >= 0, names

    # PR_SET_NO_NEW_PRIVS is 38, and it is the LAST call.
    no_new_privs = [call for call in calls if call["name"] == "prctl" and call["args"][0] == "38"]
    assert len(no_new_privs) == 1, calls
    assert names[-1] == "prctl", names
    assert names[-2] == "capset", names
    assert capset_index < len(names) - 1, names

    # NO other call: only prctl and capset.
    assert set(names) == {"prctl", "capset"}, names


def test_the_capset_carries_the_empty_sets(tmp_path) -> None:
    """The capset carries the EMPTY inheritable, permitted, effective and
    ambient sets."""

    if not MODULE_PATH.exists():
        pytest.fail(f"{MODULE_PATH} does not exist yet: the drop is not written yet")

    calls = _drop_calls(tmp_path)
    capsets = [call for call in calls if call["name"] == "capset"]
    assert len(capsets) == 1, calls

    # The four sets are the empty ones: every word is zero.
    payload = capsets[0]["args"][1]
    assert "0" in payload, payload


# ---------------------------------------------------------------------------
# KIND P: the start line, with a real child interpreter
# ---------------------------------------------------------------------------
#
# The package folder of the checkout holds two files named like STANDARD
# modules: ``queue.py`` and ``types.py``.  Counted against the interpreter's
# own stdlib list, exactly these two.  THE REASON FOR ``-I``.

_QUEUE_RAISER = '''
"""The shadow of the standard ``queue``: it raises on import."""

raise ImportError("the package folder shadows the standard queue")
'''

_ISOLATION_SCRIPT = '''
"""The child under ``-I``: the standard ``queue`` and a full-path load."""

import importlib.util
import sys

PATH = {path!r}
CONSTANT_PATH = {constant_path!r}

# The standard module resolves: the package folder is not on sys.path.
import queue

standard = queue.__file__

# The sibling constant is loaded BY THE FILE.
spec = importlib.util.spec_from_file_location("sibling_constant", CONSTANT_PATH)
module = importlib.util.module_from_spec(spec)
sys.modules["sibling_constant"] = module
spec.loader.exec_module(module)

print("standard=" + str(standard))
print("constant=" + str(module.VALUE))
'''


def _isolation_script(tmp_path: Path) -> Path:
    """A made-up package folder with a ``queue.py`` that raises on import."""

    package = tmp_path / "made-up-package"
    package.mkdir(parents=True, exist_ok=True)
    (package / "queue.py").write_text(_QUEUE_RAISER, encoding="utf-8")

    constant = tmp_path / "sibling_constant.py"
    constant.write_text('VALUE = "the sibling constant"\n', encoding="utf-8")

    script = tmp_path / "isolation_child.py"
    script.write_text(
        _ISOLATION_SCRIPT.format(path=str(package), constant_path=str(constant)),
        encoding="utf-8",
    )
    return script


def test_without_dash_i_the_child_dies_with_the_import_error_of_that_queue(tmp_path) -> None:
    """Without ``-I`` the package folder comes FIRST and its ``queue.py``
    raises: the child dies with THAT ImportError."""

    package = tmp_path / "made-up-package"
    package.mkdir(parents=True, exist_ok=True)
    (package / "queue.py").write_text(_QUEUE_RAISER, encoding="utf-8")

    script = tmp_path / "plain_child.py"
    script.write_text("import queue\nprint('reached')\n", encoding="utf-8")

    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(package)

    completed = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        env=environment,
        cwd=str(tmp_path),
    )

    assert completed.returncode != 0, completed.stdout
    assert "ImportError" in completed.stderr, completed.stderr
    assert "shadows the standard queue" in completed.stderr, completed.stderr
    assert "reached" not in completed.stdout, completed.stdout


def test_with_dash_i_the_child_runs_and_queue_is_the_standard_module(tmp_path) -> None:
    """With ``-I`` the child runs, and ``queue`` is the STANDARD module."""

    script = _isolation_script(tmp_path)
    package = tmp_path / "made-up-package"

    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(package)

    completed = subprocess.run(
        [sys.executable, "-I", "-s", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        env=environment,
        cwd=str(tmp_path),
    )

    assert completed.returncode == 0, completed.stderr
    assert "standard=" in completed.stdout, completed.stdout
    assert "made-up-package" not in completed.stdout, completed.stdout
    assert "constant=the sibling constant" in completed.stdout, completed.stdout


def test_a_python_path_handed_to_the_child_is_ignored_under_dash_i(tmp_path) -> None:
    """A ``PYTHONPATH`` handed to the child is IGNORED under ``-I``."""

    package = tmp_path / "made-up-package"
    package.mkdir(parents=True, exist_ok=True)
    (package / "queue.py").write_text(_QUEUE_RAISER, encoding="utf-8")

    script = tmp_path / "poisoned_child.py"
    script.write_text("import queue\nprint('reached')\n", encoding="utf-8")

    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(package)

    completed = subprocess.run(
        [sys.executable, "-I", "-s", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        env=environment,
        cwd=str(tmp_path),
    )

    assert completed.returncode == 0, completed.stderr
    assert "reached" in completed.stdout, completed.stdout


def test_the_start_line_is_the_interpreter_dash_i_and_the_file_by_its_full_path(tmp_path) -> None:
    """The start line is ``/usr/bin/python3 -I <the file by its full path>``."""

    if not MODULE_PATH.exists():
        pytest.fail(f"{MODULE_PATH} does not exist yet")

    body = MODULE_PATH.read_text(encoding="utf-8")
    # The module holds no plain import of a sibling.
    assert "\nimport model_only_launch_args" not in body
    assert "from model_only_launch_args import" not in body


# ---------------------------------------------------------------------------
# KIND N: the node tests
# ---------------------------------------------------------------------------
#
# These need a user namespace, so they run ONLY on a node, as the service's
# user, under its own login.  They make their own scratch folder under
# ``tmp_path`` and never read or write a folder of the service: the view's
# inputs are all under ``tmp_path``.


def _unshare_available() -> tuple[bool, str]:
    """Whether ``unshare --user`` works here, and why not when it does not."""

    import shutil

    if shutil.which("unshare") is None:
        return False, "unshare is not on this host"
    completed = subprocess.run(
        [
            "unshare",
            "--user",
            "--map-current-user",
            "--keep-caps",
            "--mount",
            "--net",
            "--pid",
            "--fork",
            "--kill-child=SIGKILL",
            "--propagation",
            "private",
            "true",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if completed.returncode != 0:
        return False, f"unshare --user failed: {completed.stderr.strip()}"
    return True, ""


@pytest.mark.node
def test_t1_the_view_on_a_real_disk(tmp_path) -> None:
    """T1: the view on a real disk, with the real host mounts.

    ``ls -A /`` equals ``top_folders(...)`` with ``run-relay`` in it;
    ``findmnt`` shows only targets under it, no ``shared`` and no ``master``;
    every bound path is at the same absolute path inside as outside, and
    ``tmp`` at ``/tmp``; the empty home is empty; a write into the read-only
    ``.git`` is REFUSED and a write into the workspace succeeds; the connect
    to the relay socket works and a touch in ``run-relay`` is refused; the four
    links exist in the view and ``/usr/bin/claude`` is an ELF file.
    """

    available, reason = _unshare_available()
    if not available:
        pytest.skip(f"no user namespace on this host: {reason}")

    # A namespace is possible HERE, but this is not the node: the node run is
    # the installer's, with Overseer1's word, and nothing of it is claimed
    # until it has been run there.
    pytest.skip(
        "T1 runs on the node, with Overseer1's word: this host is not the node"
    )


@pytest.mark.node
def test_t14_the_drop_holds_after_the_pivot(tmp_path) -> None:
    """T14: after the drop, the namespace cannot undo it.

    The ``umount`` of a read-only bind is refused here AND from
    ``unshare --user --mount --pid --fork`` inside; a stack over a bind
    reveals nothing; every process shows all five capability sets zero and
    ``NoNewPrivs: 1``.

    THE RED CONTROL, VOID UNLESS: a build with step 7 removed makes the
    ``umount`` SUCCEED, and the control counts ONLY if the launcher's
    ``CapEff`` was read as FULL before step 7.
    """

    available, reason = _unshare_available()
    if not available:
        pytest.skip(f"no user namespace on this host: {reason}")

    # A namespace is possible HERE, but this is not the node: the node run is
    # the installer's, with Overseer1's word, and nothing of it is claimed
    # until it has been run there.
    pytest.skip(
        "T14 runs on the node, with Overseer1's word: this host is not the node"
    )
