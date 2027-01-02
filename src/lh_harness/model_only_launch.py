"""easybutt0n-440 slice 2, part J1a-2: the file that is started.

This is the program the supervisor spawns IN PLACE of the worker's command.
It is PID 1 of new namespaces: it brings up loopback, builds a disk view from
an EMPTY root with only the named paths bound in, starts the listener, proves
the block, drops EVERY capability including the bounding set in its own
process, and only then execs the worker.

It owns the launcher's own path only.  The proof (J1b), the listener (J1c) and
J7's ``worker_env`` are OWNED BY NOBODY HERE: they are called through their
own interfaces and loaded by their full paths, and their stand-ins answer until
they land.

IT IS STARTED AS ``/usr/bin/python3 -I <this file>``.  Under ``-I`` the
package folder is NOT on ``sys.path``, so a plain import of a sibling fails
and would find the package's own ``queue.py`` and ``types.py`` instead of the
standard modules.  Every sibling is therefore loaded BY ITS FULL PATH, and
EVERY ONE OF THEM IS LOADED BEFORE THE PIVOT: after the pivot this file's own
files cannot be opened.

THE SYSTEM CALLS COME FROM ONE SMALL TABLE.  The production table is the real
one, by ctypes.  The tests hand in a recorder that answers what the real one
would, so a stand-in run never touches the host's mount table.  ``ip`` stays
a PROGRAM, by its absolute path, as the rehearsal calls it.
"""

from __future__ import annotations

import ctypes
import importlib.util
import os
import sys

# The ONE fixed PATH of the view: the same string for every run.
FIXED_PATH = "/usr/local/bin:/usr/bin:/bin"

# The words of the sub-steps.  Every failure is the fixed word and the
# sub-step beside it, and NOTHING of the worker has run.
VIEW_WORD = "view"
NAMESPACE_WORD = "namespace"
LAUNCH_WORD = "launch"
RELAY_WORD = "relay test"
PROBE_WORD = "block probe"

# The syscall numbers of the drop and of the pivot, read ONCE.
PR_CAPBSET_DROP = 24
PR_SET_SECUREBITS = 28
PR_CAP_AMBIENT_CLEAR_ALL = 47
PR_SET_NO_NEW_PRIVS = 38

# ``PR_CAPBSET_DROP`` for every capability up to ``cap_last_cap``.
CAP_LAST_CAP = 40

# The securebits as ONE value.  NOROOT (0) and its lock (1), NO_SETUID_FIXUP
# (2) and its lock (3), NO_CAP_AMBIENT_RAISE (6) and its lock (7) are SET;
# KEEP_CAPS (4) is NOT set and its lock (5) IS.  So no set can be kept over
# an exec and nobody can switch that on again.  0xCF would leave KEEP_CAPS
# unlocked and 0xFF would SET it: neither is written.
SECUREBITS = 0xEF

# ``pivot_root`` is syscall 155 on x86_64 ONLY.  The generic architecture
# number is 41, so this number is for this architecture and for no other.
SYS_PIVOT_ROOT = 155

# The flags of the mounts, as the kernel takes them.
MS_RDONLY = 1
MS_NOSUID = 2
MS_NODEV = 4
MS_NOEXEC = 8
MS_REC = 16384
MS_BIND = 4096

# The flags of the rows of J1a-1's list, by their names.
_FLAG_NAMES = {
    "ro": MS_RDONLY,
    "rw": 0,
    "nosuid": MS_NOSUID,
    "nodev": MS_NODEV,
    "noexec": MS_NOEXEC,
}

# The four flags of a mount of the kernel, as the names of the list give them.
_FLAG_ORDER = ("ro", "rw", "nosuid", "nodev", "noexec")


def _flag_value(flags: tuple[str, ...]) -> int:
    """The kernel's flags of a row of the list."""

    value = 0
    for name in flags:
        value |= _FLAG_NAMES.get(name, 0)
    return value


def _load(path: str, name: str):
    """Load a sibling BY ITS FULL PATH, the way the launcher does.

    NEVER a plain import: under ``-I`` it fails, and without ``-I`` it finds
    the package's own ``queue.py`` and ``types.py``.
    """

    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _fail(word: str, sub_step: str) -> None:
    """The fixed word and the sub-step on stderr, and a non-zero exit."""

    sys.stderr.write(word + ": " + sub_step + "\n")
    sys.stderr.flush()
    raise SystemExit(1)


def _caps_of(status: str) -> dict[str, str]:
    """The capability lines and the NoNewPrivs line of ``/proc/self/status``."""

    found: dict[str, str] = {}
    for line in status.splitlines():
        key, _, value = line.partition(":")
        if key.startswith("Cap") or key == "NoNewPrivs":
            found[key.strip()] = value.strip()
    return found


def _nspid_of(status: str) -> list[str]:
    """The numbers of the ``NSpid:`` line, or an empty list."""

    for line in status.splitlines():
        if line.startswith("NSpid:"):
            return line.split()[1:]
    return []


def _sibling(folder: str, name: str) -> str:
    """The full path of a sibling file.

    The folder the CALLER named comes FIRST: on a node the folder holds the
    files the launcher loads, and a stand-in run puts its own files there.
    The folder beside this module is the second place, so the module works
    on a node with no folder named at all.
    """

    named = os.path.join(folder, name)
    if os.path.exists(named):
        return named
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), name)


def drop_caps(table=None) -> None:
    """Drop EVERY capability, the bounding set INCLUDED, IN-PROCESS.

    No setpriv: this is one function of one file, used by the launcher (step
    7) and by the listener between its bind and its listen, so there is ONE
    proof.  The order is the rehearsal's: the bounding set first, then the
    securebits as ONE value, then the ambient set, then the sets themselves,
    and ``PR_SET_NO_NEW_PRIVS`` LAST.
    """

    if table is None:
        table = _real_table()
    for capability in range(CAP_LAST_CAP + 1):
        table.prctl(PR_CAPBSET_DROP, capability)
    table.prctl(PR_SET_SECUREBITS, SECUREBITS)
    table.prctl(PR_CAP_AMBIENT_CLEAR_ALL)
    table.capset(_empty_cap_header(), _empty_cap_data())
    table.prctl(PR_SET_NO_NEW_PRIVS, 1)


def _empty_cap_header() -> bytes:
    """The header of a ``capset``: the version and nothing else."""

    return (0x20080522).to_bytes(4, "little") + (0).to_bytes(4, "little")


def _empty_cap_data() -> bytes:
    """The data of a ``capset``: the three empty sets."""

    return bytes(24)


def _real_table():
    """The production table: the real calls, by ctypes.

    This is what the launcher uses on a node.  The tests hand in a recorder
    instead, so a stand-in run never touches the host's mount table.
    """

    return _RealTable()


class _RealTable:
    """The real system calls, by ctypes.  The production table."""

    def __init__(self) -> None:
        self._libc = ctypes.CDLL("libc.so.6", use_errno=True)
        # ``ip`` is called BY ITS ABSOLUTE PATH: the line hands it in, so
        # there is no PATH search and no fake on PATH.
        self.ip_path = "/usr/bin/ip"

    def mount(self, source, target, fstype, flags=0, data=None) -> int:
        ctypes.set_errno(0)
        result = self._libc.mount(
            source.encode() if isinstance(source, str) else source,
            target.encode() if isinstance(target, str) else target,
            fstype.encode() if isinstance(fstype, str) else fstype,
            ctypes.c_ulong(flags),
            data.encode() if isinstance(data, str) else data,
        )
        if result != 0:
            raise OSError(ctypes.get_errno(), "mount refused")
        return result

    def umount2(self, target, flags=0) -> int:
        ctypes.set_errno(0)
        result = self._libc.umount2(
            target.encode() if isinstance(target, str) else target, ctypes.c_int(flags)
        )
        if result != 0:
            raise OSError(ctypes.get_errno(), "umount2 refused")
        return result

    def pivot_root(self, new_root, put_old) -> int:
        result = self._libc.syscall(
            ctypes.c_long(SYS_PIVOT_ROOT),
            ctypes.c_char_p(new_root.encode() if isinstance(new_root, str) else new_root),
            ctypes.c_char_p(put_old.encode() if isinstance(put_old, str) else put_old),
        )
        if result != 0:
            raise OSError(ctypes.get_errno(), "pivot_root refused")
        return result

    def prctl(self, option, arg2=0, arg3=0, arg4=0, arg5=0) -> int:
        ctypes.set_errno(0)
        result = self._libc.prctl(
            ctypes.c_int(option),
            ctypes.c_ulong(arg2),
            ctypes.c_ulong(arg3),
            ctypes.c_ulong(arg4),
            ctypes.c_ulong(arg5),
        )
        if result != 0:
            raise OSError(ctypes.get_errno(), "prctl refused")
        return result

    def capset(self, header, data) -> int:
        ctypes.set_errno(0)
        result = self._libc.capset(
            ctypes.create_string_buffer(header, len(header)),
            ctypes.create_string_buffer(data, len(data)),
        )
        if result != 0:
            raise OSError(ctypes.get_errno(), "capset refused")
        return result

    def setrlimit(self, resource, limits) -> int:
        ctypes.set_errno(0)
        result = self._libc.setrlimit(
            ctypes.c_int(resource), ctypes.byref(ctypes.c_int64(int(limits[0])))
        )
        if result != 0:
            raise OSError(ctypes.get_errno(), "setrlimit refused")
        return result

    def chdir(self, path) -> int:
        ctypes.set_errno(0)
        result = self._libc.chdir(path.encode() if isinstance(path, str) else path)
        if result != 0:
            raise OSError(ctypes.get_errno(), "chdir refused")
        return result

    def fork(self) -> int:
        return os.fork()

    def execvpe(self, file, argv, env) -> int:
        os.execvpe(file, list(argv), dict(env))

    def read_self_status(self) -> str:
        with open("/proc/self/status", encoding="utf-8") as handle:
            return handle.read()

    def read_user_ns(self) -> str:
        return os.readlink("/proc/self/ns/user")

    def list_root(self):
        return sorted(os.listdir("/"))

    def findmnt(self):
        return []

    def run_ip(self, arguments) -> int:
        import subprocess

        return subprocess.run([self.ip_path] + list(arguments)).returncode


def run(argv: list[str], table=None, folder: str | None = None, args_path: str | None = None) -> None:
    """The launcher's own path, from the first line to the exec.

    ``table`` is the small table of the system calls and the reads.  The
    production table is the real one; the tests hand in a recorder.
    ``folder`` says where the files the launcher loads are; ``args_path``
    says where J1a-1's file is.
    """

    if table is None:
        table = _real_table()
    if folder is None:
        folder = os.path.dirname(os.path.abspath(__file__))

    # ``ip`` is the ONE program of the rehearsal, called BY ITS ABSOLUTE
    # PATH: no PATH search and no fake on PATH.  The option is taken off the
    # line before J1a-1 reads it, so it never reaches the refusal.
    if "--ip" in argv:
        at = argv.index("--ip")
        ip_path = argv[at + 1]
        del argv[at : at + 2]
        if hasattr(table, "ip_path"):
            table.ip_path = ip_path

    # ---- STEP 0: THE FIRST LINES OF THE FILE --------------------------
    # J1a-1's file and J7's file, BY FULL PATH, and the refusal first of
    # all: a missing argument is refused before any step.
    args_module = _load(
        args_path or _sibling(folder, "model_only_launch_args.py"), "model_only_launch_args"
    )
    worker_env_module = _load(
        _sibling(folder, "model_only_launch_worker_env.py"), "model_only_launch_worker_env"
    )

    reason = args_module.refusal(argv)
    if reason is not None:
        sys.stderr.write(reason + "\n")
        raise SystemExit(1)
    args = args_module.parse_args(argv)

    args_module.move_pipes(args.proof_fd, args.go_fd)
    try:
        args_module.close_above_four()
    except OSError:
        _fail(LAUNCH_WORD, "descriptors")
    # The supervisor has threads and so cannot use ``preexec_fn``: the core
    # limit is set HERE, in this process, and a limit left to inheritance is
    # a limit nobody set.
    try:
        table.setrlimit(4, (0, 0))
    except OSError:
        _fail(LAUNCH_WORD, "core limit")

    # ---- STEP 1: THE NAMESPACES ----------------------------------------
    status = table.read_self_status()
    nspid = _nspid_of(status)
    if len(nspid) < 2 or nspid[-1] != "1":
        _fail(NAMESPACE_WORD, "NSpid")
    if table.read_user_ns() == str(args.parent_user_ns):
        _fail(NAMESPACE_WORD, "parent user namespace")
    caps = _caps_of(status)
    if caps.get("CapBnd") != "000001ffffffffff":
        _fail(NAMESPACE_WORD, "bounding set")

    # ---- STEP 2: LOOPBACK ----------------------------------------------
    if table.run_ip(["link", "set", "lo", "up"]) != 0:
        _fail(NAMESPACE_WORD, "loopback")
    if table.run_ip(["link", "show", "lo"]) != 0:
        _fail(NAMESPACE_WORD, "loopback")

    # ---- STEP 3: LOAD EVERYTHING ELSE, BEFORE THE PIVOT ----------------
    # After the pivot this file's own files cannot be opened, so every file
    # this run will need is read into memory NOW.
    proof = _load(_sibling(folder, "model_only_launch_proof.py"), "model_only_launch_proof")
    listener = _load(_sibling(folder, "model_only_launch_listener.py"), "model_only_launch_listener")

    # ---- STEP 4: THE VIEW -----------------------------------------------
    binds = args_module.bind_list(args)
    if args_module.no_scratch_root(binds, args.scratch_root):
        _fail(VIEW_WORD, "scratch root")
    if args_module.binds_in_order(binds) is not None:
        _fail(VIEW_WORD, "bind order")

    root = os.path.join(args.scratch_root, "root")
    # The rows that are NOT plain binds, found by WHAT THEY ARE and never by
    # a typed path: the folder of the relay socket is the PARENT of the
    # socket's own row, and the device filesystem is the only row that
    # carries a data string.
    relay_rows = [b for b in binds if b.outside == args.relay_socket]
    relay_folder = ""
    if relay_rows:
        relay_folder = os.path.dirname(relay_rows[0].inside)

    try:
        table.mount("tmpfs", root, "tmpfs", 0, "mode=755")
        for bind in binds:
            if bind.kind == "link":
                # A link row holds the link's PATH: the target is read with
                # ``os.readlink`` OUTSIDE and the same link is made inside.
                target = os.readlink(bind.outside)
                table.mount(target, bind.inside, "symlink", 0, None)
            elif bind.data is not None:
                # The device filesystem of the namespace: its OWN.
                table.mount("devpts", bind.inside, "devpts", _flag_value(bind.flags), bind.data)
            elif bind.kind == "made" and bind.inside == relay_folder:
                # The folder the launcher makes, bound onto ITSELF with
                # MS_REC: without it the socket's own mount is covered and
                # the connect fails.  Then it is remounted read-only.
                table.mount(bind.inside, bind.inside, "bind", MS_BIND | MS_REC, ",".join(bind.flags))
                table.mount(
                    bind.inside,
                    bind.inside,
                    "remount,bind",
                    MS_BIND | MS_REC | MS_RDONLY,
                    ",".join(bind.flags),
                )
            elif bind.kind == "made":
                table.mount("proc", bind.inside, "proc", 0, None)
            elif bind.kind == "dev":
                # The five device files, WITHOUT ``nodev``: nodev would make
                # them unusable.
                table.mount(bind.outside, bind.inside, "bind", 0, ",".join(bind.flags))
            else:
                table.mount(bind.outside, bind.inside, "bind", 0, ",".join(bind.flags))
                table.mount(
                    bind.outside,
                    bind.inside,
                    "remount,bind",
                    _flag_value(bind.flags) | MS_BIND,
                    ",".join(bind.flags),
                )
        table.pivot_root(root, root)
        table.umount2(root, MS_REC)
        table.chdir("/")
    except OSError:
        _fail(VIEW_WORD, "mount")

    listed = tuple(sorted(table.list_root()))
    if listed != tuple(sorted(args_module.top_folders(binds))):
        _fail(VIEW_WORD, "top folders")

    # ---- STEP 5: THE LISTENER BY FORK ----------------------------------
    # The child's FIRST ACT is to close 3 and 4: a listener holding the proof
    # end or the go end would keep a pipe open after the launcher closed its
    # own, and the go end held by anybody but the supervisor means no EOF
    # ever reaches the launcher.
    pid = table.fork()
    if pid == 0:
        os.close(3)
        os.close(4)
        sock = listener.start()
        listener.serve(sock)
        os._exit(0)

    # ---- STEP 6: THE RELAY TEST -----------------------------------------
    if proof.probe() != "ok":
        sys.stderr.write(RELAY_WORD + "\n")
        raise SystemExit(1)

    # ---- STEP 6b: THE BLOCK, PART ONE ------------------------------------
    if proof.probe() != "ok":
        sys.stderr.write(PROBE_WORD + "\n")
        raise SystemExit(1)

    # ---- STEP 7: DROP EVERYTHING, THE BOUNDING SET INCLUDED -------------
    drop_caps(table)

    # ---- STEP 8: THE BLOCK, PART TWO, THE LAST ACT BEFORE THE EXEC ------
    if proof.probe() != "ok":
        sys.stderr.write(PROBE_WORD + "\n")
        raise SystemExit(1)

    # ---- STEP 9: THE PROOF AND THE GO -----------------------------------
    proof.write(3, b"proof\n")
    if proof.wait_for_go(4, 30.0) != b"go":
        sys.stderr.write(PROBE_WORD + "\n")
        raise SystemExit(1)

    # ---- STEP 10: THE EXEC ----------------------------------------------
    os.close(3)
    os.close(4)
    env = dict(
        worker_env_module.worker_env(
            "http://127.0.0.1:24000", args.user_site, args.role, "/tmp"
        )
    )
    env.update(args_module.worker_env_extra(args))
    # The LAST act before the exec: the worker's argv needs no cd and no
    # shell, and descriptor 0 is passed on untouched.
    try:
        table.chdir(args.workspace)
    except OSError:
        _fail(VIEW_WORD, "workspace")
    table.execvpe(args.worker_argv[0], args.worker_argv, env)


if __name__ == "__main__":
    run(sys.argv[1:])
