"""easybutt0n-440 slice 2, part J1a-1: the arguments, the descriptors, the
environment and the ONE bind list.

This module is PURE: every function takes what it needs as ARGUMENTS and
reads no environment, no file of a node and no mount table.  The single
exception is the four ``/usr`` links of the bind list, which are asked about
under a caller-supplied ``root``.  It is loaded BY ITS FULL PATH, because the
package is not bound into the view.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
from dataclasses import dataclass, field
from typing import NamedTuple

# The ONE fixed PATH of the view: the same string for every run, never the
# service's own PATH.
FIXED_PATH = "/usr/local/bin:/usr/bin:/bin"

# The refusal word.  Beside it on stderr there is a reason and nothing else:
# never a usage line, never a value (a value could be a path of the node).
REFUSAL_WORD = "launch"

# The tmp of the view: the design names /tmp, and no program of the worker is
# told the real path.
VIEW_TMP = "/tmp"

# The data string the devpts row carries: the namespace's own pseudo terminal
# filesystem, with no gid.
DEVPTS_DATA = "newinstance,ptmxmode=0666"

# The longest --facts: one argument of a command line may hold 128 KiB, and the
# whole ``sh -c`` string counts as one.
FACTS_MAX_BYTES = 100_000

# Folders the view makes or binds by itself: no argument may take their place.
VIEW_FOLDERS = frozenset({"/", "/bin", "/sbin", "/lib", "/lib64", "/usr", "/etc", "/tmp", "/dev", "/dev/pts", "/proc", "/run-relay"})

# The flags of the read-only rows and of the read-write rows.
RO_FLAGS = ("ro", "nosuid", "nodev")
RW_FLAGS = ("rw", "nosuid", "nodev")


class Args(NamedTuple):
    """The arguments of the launcher, as given."""

    proof_fd: int
    go_fd: int
    role: str
    scratch_root: str
    user: str
    workspace: str
    tmp: str
    home: str
    user_site: str
    relay_socket: str
    parent_user_ns: int
    worker_argv: list[str]
    facts: str = ""


@dataclass(frozen=True)
class Bind:
    """One row of the ONE bind list.

    ``inside`` is the path in the view, ``outside`` the real path, ``flags``
    the extra mount flags as strings, and ``kind`` one of ``ro``, ``rw``,
    ``dev``, ``link`` and ``made``.  ``data`` carries the data string of the
    rows that have one (``devpts``).
    """

    inside: str
    outside: str
    flags: tuple[str, ...]
    kind: str
    data: str | None = field(default=None)


def refusal(argv: list[str]) -> str | None:
    """The reason the line is refused, or None when it is good.

    The reason is the fixed word ``launch`` and, beside it, the reason: the
    name of the option and never a value.  It is the ONLY text on stderr
    beside the word.
    """

    reason = _refuse_reason(argv)
    if reason is None:
        return None
    return f"{REFUSAL_WORD}: {reason}"


# The options of the launcher, in the order of the line.  Each entry is
# (option, field, kind): the kind is "int", "text" or "path", and a path
# must be ABSOLUTE.
_OPTIONS = (
    ("--proof-fd", "proof_fd", "int"),
    ("--go-fd", "go_fd", "int"),
    ("--role", "role", "text"),
    ("--scratch-root", "scratch_root", "path"),
    ("--user", "user", "text"),
    ("--workspace", "workspace", "path"),
    ("--tmp", "tmp", "path"),
    ("--home", "home", "path"),
    ("--user-site", "user_site", "path"),
    ("--relay-socket", "relay_socket", "path"),
    ("--parent-user-ns", "parent_user_ns", "int"),
)
_OPTIONAL = (("--facts", "facts", "facts"),)
_FIELDS = {option: (name, kind) for option, name, kind in _OPTIONS + _OPTIONAL}


def _option_tokens(head: list[str]) -> list[str]:
    """What stands behind the program, ``-I`` and the started file.

    At most three leading tokens, so the full line and the line without the
    interpreter are both read.
    """

    for index, token in enumerate(head[:4]):
        if token.startswith("--"):
            return head[index:]
    return head[3:]


def _bad_value(kind: str, value: str) -> bool:
    if kind == "path":
        # Only the normal form: "/s/./x" and "//s/x" are the same folder as
        # "/s/x" and would pass the checks that compare text.  Nothing is
        # resolved, the path stays as given.
        return not os.path.isabs(value) or value.startswith("//") or os.path.normpath(value) != value or "\0" in value
    if kind == "int":
        return not (value.isascii() and value.isdigit() and len(value) <= 18)
    if kind == "facts":
        if len(value.encode("utf-8", "surrogateescape")) > FACTS_MAX_BYTES:
            return True
        try:
            return not isinstance(json.loads(value), dict)
        except (ValueError, RecursionError):
            return True
    return not value


def _refuse_reason(argv: list[str]) -> str | None:
    """The reason alone, naming the option and never a value."""

    if "--" not in argv:
        return "--"
    separator = argv.index("--")
    head, worker_argv = argv[:separator], argv[separator + 1 :]
    if not worker_argv:
        return "--"

    tokens = _option_tokens(head)
    values: dict[str, str] = {}
    for index in range(0, len(tokens), 2):
        token = tokens[index]
        if token not in _FIELDS:
            # An option's name may be said; anything else could be a value, a path of the node.
            return token if re.fullmatch(r"--[a-z][a-z-]{0,40}", token) else "unknown argument"
        name = _FIELDS[token][0]
        if index + 1 >= len(tokens) or name in values:
            return token
        values[name] = tokens[index + 1]

    for option, name, _kind in _OPTIONS:
        if name not in values:
            return option
    for option, name, kind in _OPTIONS + _OPTIONAL:
        if name in values and _bad_value(kind, values[name]):
            return option
    # 0, 1 and 2 are the worker's own, 0 is its prompt; two pipes are two numbers.
    for option, name in (("--proof-fd", "proof_fd"), ("--go-fd", "go_fd")):
        if int(values[name]) < 3:
            return option
    if int(values["proof_fd"]) == int(values["go_fd"]):
        return "--go-fd"
    for option, name in (("--workspace", "workspace"), ("--home", "home"), ("--user-site", "user_site")):
        if values[name] in VIEW_FOLDERS:
            return option
    # The scratch root is the PARENT of the home and of the tmp folder.  A tmp
    # that is the workspace, or stands above it, would show the workspace a
    # second time, with a ``.git`` that can be written.
    for option, name in (("--tmp", "tmp"), ("--home", "home")):
        if not _below(values[name], values["scratch_root"]):
            return option
    for name in ("tmp", "home"):
        if values["workspace"] == values[name] or _below(values["workspace"], values[name]):
            return "--workspace"
    if values["tmp"] == values["home"] or _below(values["home"], values["tmp"]) or _below(values["tmp"], values["home"]):
        return "--home"
    return None


def _below(path: str, folder: str) -> bool:
    """True when ``path`` lies below ``folder``; both are in their normal form."""

    return path.startswith(folder.rstrip("/") + "/")


def parse_args(argv: list[str]) -> Args | None:
    """The arguments of the line, or None when the line is refused.

    Raises nothing: a refusal is a value, not an exception.  Every path
    argument must be ABSOLUTE, and none is resolved or expanded, so a
    symlinked path is bound where it stands.
    """

    if _refuse_reason(argv) is not None:
        return None

    separator = argv.index("--")
    tokens = _option_tokens(argv[:separator])
    values: dict[str, str] = {}
    for index in range(0, len(tokens), 2):
        values[_FIELDS[tokens[index]][0]] = tokens[index + 1]
    return Args(
        proof_fd=int(values["proof_fd"]),
        go_fd=int(values["go_fd"]),
        role=values["role"],
        scratch_root=values["scratch_root"],
        user=values["user"],
        workspace=values["workspace"],
        tmp=values["tmp"],
        home=values["home"],
        user_site=values["user_site"],
        relay_socket=values["relay_socket"],
        parent_user_ns=int(values["parent_user_ns"]),
        worker_argv=list(argv[separator + 1 :]),
        facts=values.get("facts", ""),
    )


def move_pipes(proof_w: int, go_r: int) -> None:
    """Move the two pipe ends onto 3 (proof, write) and 4 (go, read).

    NEVER a direct ``dup2``: an end may already HAVE number 3 or 4, and a
    direct ``dup2`` onto it closes the other pipe.  So each end is first
    copied onto a FREE HIGH NUMBER, and only then are those copied onto 3 and
    4; the high numbers are closed afterwards.
    """

    proof_high = fcntl.fcntl(proof_w, fcntl.F_DUPFD, 10)
    go_high = fcntl.fcntl(go_r, fcntl.F_DUPFD, 10)
    try:
        os.dup2(proof_high, 3)
        os.dup2(go_high, 4)
    finally:
        os.close(proof_high)
        os.close(go_high)


def close_above_four() -> list[int]:
    """Close every descriptor above 4 and return the numbers closed.

    The list is read ONCE from ``/proc/self/fd``: a remembered list misses a
    number that a ``dup2`` has just reused.  The lister's own descriptor is IN
    the list and is already gone when the loop reaches it, so ``EBADF`` is
    ignored.
    """

    closed: list[int] = []
    # A list that can not be read RAISES: a sweep that did nothing must be heard.
    names = os.listdir("/proc/self/fd")
    for name in names:
        try:
            number = int(name)
        except ValueError:
            continue
        if number <= 4:
            continue
        try:
            os.close(number)
        except OSError:
            continue
        closed.append(number)
    return closed


def worker_env_extra(args: Args) -> dict[str, str]:
    """The environment ADDED to J7's ``worker_env(...)`` at the exec.

    Every value is a VALUE OF ITS OWN: no key of ``os.environ`` is read.
    """

    env: dict[str, str] = {
        "HOME": args.home,
        "PATH": FIXED_PATH,
        "USER": args.user,
        "LOGNAME": args.user,
        "TMPDIR": VIEW_TMP,
        "TMP": VIEW_TMP,
        "TEMP": VIEW_TMP,
    }
    # The git variables in the shape of role_isolation.py l.188-208: the count
    # as a string, then one KEY and one VALUE per directory.  The count is
    # always the two: no inherited count is read or continued.
    directories = (args.workspace, os.path.join(args.workspace, ".git"))
    env["GIT_CONFIG_COUNT"] = str(len(directories))
    for index, directory in enumerate(directories):
        env[f"GIT_CONFIG_KEY_{index}"] = "safe.directory"
        env[f"GIT_CONFIG_VALUE_{index}"] = directory
    return env


def bind_list(args: Args, root: str = "/") -> list[Bind]:
    """The ONE list of binds, in the order the mounts use it.

    ``root`` says where the four ``/usr`` links are looked for: they are the
    ONE thing this module reads.  No mount table is read.
    """

    binds: list[Bind] = []
    # (1) The four links of /usr: a link row when the host has them as a
    # link, a read-only bind when the host has them as a folder.
    for name in ("bin", "sbin", "lib", "lib64"):
        path = os.path.join(root, name)
        if os.path.islink(path):
            binds.append(Bind(inside=f"/{name}", outside=path, flags=(), kind="link"))
        else:
            binds.append(Bind(inside=f"/{name}", outside=path, flags=RO_FLAGS, kind="ro"))
    # (2) /usr carries the worker program; no further bind.
    binds.append(Bind(inside="/usr", outside="/usr", flags=RO_FLAGS, kind="ro"))
    # (3) The scratch tmp folder, bound AT /tmp, before every path that can
    # lie under /tmp.
    binds.append(Bind(inside=VIEW_TMP, outside=args.tmp, flags=RW_FLAGS, kind="rw"))
    # (4) The home of the worker.
    binds.append(Bind(inside=args.home, outside=args.home, flags=RW_FLAGS, kind="rw"))
    # (5) The user site of word B.
    binds.append(Bind(inside=args.user_site, outside=args.user_site, flags=RO_FLAGS, kind="ro"))
    # (6) The workspace.
    binds.append(Bind(inside=args.workspace, outside=args.workspace, flags=RW_FLAGS, kind="rw"))
    # (7) The .git of the workspace, AFTER its parent.
    git = os.path.join(args.workspace, ".git")
    binds.append(Bind(inside=git, outside=git, flags=RO_FLAGS, kind="ro"))
    # (8) The three files of etc, one by one, and nothing else of etc.
    for name in ("/etc/passwd", "/etc/group", "/etc/localtime"):
        binds.append(Bind(inside=name, outside=name, flags=RO_FLAGS, kind="ro"))
    # (9) The five device files: nosuid and WITHOUT nodev.
    for name in ("null", "zero", "full", "random", "urandom"):
        path = f"/dev/{name}"
        binds.append(Bind(inside=path, outside=path, flags=("nosuid",), kind="dev"))
    # (10) devpts: the namespace's own.
    binds.append(Bind("/dev/pts", "/dev/pts", ("nosuid", "noexec"), "made", DEVPTS_DATA))
    # (11) The relay socket, directly before the folder it lands in.
    binds.append(Bind("/run-relay/relay.sock", args.relay_socket, RO_FLAGS, "ro"))
    # (12) The folder the launcher makes, read-only.
    binds.append(Bind("/run-relay", "/run-relay", RO_FLAGS, "made"))
    # (13) proc.
    binds.append(Bind("/proc", "/proc", (), "made"))
    # NEVER the scratch folder itself, and NEVER sys.
    return binds


def top_folders(bind_list: list[Bind]) -> tuple[str, ...]:
    """The sorted, unique first path parts of every row's inside path.

    This is the value ``ls -A /`` equals in the view.  It is COMPUTED, never
    typed: a build that types the constant turns the tests red.
    """

    parts = set()
    for bind in bind_list:
        parts.add(bind.inside.split("/", 2)[1])
    return tuple(sorted(parts))


def binds_in_order(bind_list: list[Bind]) -> str | None:
    """Name the pair when a bound path has a bound ANCESTOR LATER in the list,
    or the path that stands in it twice.

    The comparison is on the INSIDE path: on the outside the two rows have
    no relation, so an outside compare finds nothing.  Only ``ro``, ``rw``
    and ``dev`` rows are compared; the rows the launcher MAKES are not
    mounts and cover nothing.
    """

    compared = [
        (index, bind.inside)
        for index, bind in enumerate(bind_list)
        if bind.kind in {"ro", "rw", "dev"}
    ]
    for index, inside in compared:
        for later_index, later_inside in compared:
            if later_index <= index:
                continue
            if later_inside == inside:
                return f"{inside} twice"
            if inside.startswith(later_inside.rstrip("/") + "/"):
                return f"{later_inside} covers {inside}"
    return None


def no_scratch_root(bind_list: list[Bind], scratch_root: str) -> bool:
    """True when the list is BAD: a row binds the scratch folder itself or a
    folder above it, and the view would contain itself (point 3)."""

    wanted = scratch_root.rstrip("/") + "/"
    for bind in bind_list:
        if bind.kind in {"ro", "rw", "dev"} and wanted.startswith(bind.outside.rstrip("/") + "/"):
            return True
    return False
