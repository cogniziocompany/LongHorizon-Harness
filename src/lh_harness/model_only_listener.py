"""The model-only listener: the one door of a blocked run.

The worker talks to ``http://127.0.0.1:<port>``, a NAME-LESS address on the
worker's own loopback.  A tiny forwarder on that port takes every incoming
connection, connects to the ONE unix socket of the relay, and pipes bytes both
ways.  It holds no key, makes no decision, and cannot reach the router: it
lives inside the network namespace.  It drops every capability before its
first connection and makes itself undumpable before the first byte, so it is
the one process that reaches the relay and cannot be made to tell what it
carried.

THE RULES
---------
*   THE ORDER IS THE PROOF: bind, ``drop``, the listing of its own
    descriptors, undumpable, ``listen``.  THIS ORDER WINS wherever another
    line of this text reads otherwise.  A connection before ``listen()`` is
    refused, not queued.  Nothing is moved after ``listen()``.
*   THE LISTENER RUNS IN THE FORKED CHILD AND NEVER COMES BACK: the handle and
    ``own_fds`` exist THERE only and the parent never sees either; the child's
    NEXT and LAST act is ``serves(handle)``, and nothing follows it.
*   A LIVE LISTENER CANNOT BE READ FROM OUTSIDE: once the flag is set,
    ``os.listdir("/proc/<pid>/fd")`` by the same uid raises
    ``PermissionError`` while ``/proc/<pid>/status`` stays readable.  So NO
    test counts the live listener's descriptors from outside: the count is
    written by the listener ITSELF, from INSIDE, between ``drop`` and the
    flag, into ``own_fds`` (a tuple of ints), by ``os.listdir("/proc/self/fd")``
    without the number the listing itself had open.  THE LISTING IS OF ITS OWN FOLDER,
    and that one a process can read after its own flag.  This module REPORTS
    the tuple and refuses nothing on it: the launcher owns the sweep.
*   The module never reads an environment, never opens a file but the socket
    path it is given, and never writes one.  The socket path is not checked
    for length here: the bound file inside the view has the view's own short
    path.

This module OWNS THE LISTENER ONLY.  It is STARTED BY FORK from the launcher:
the child already holds every function, so this module is loaded BY FULL PATH
before the pivot and imports NOTHING from the package and nothing from the
launcher.  It never does the close of fds 3 and 4 (the launcher's own line in
the forked child, BEFORE it calls this module), and it never chooses the port
(the launcher binds once to choose it and hands it in).
"""

from __future__ import annotations

import ctypes
import errno
import os
import select
import socket
import threading
import time

PR_SET_DUMPABLE = 4
PR_GET_DUMPABLE = 3


class ListenerRefused(RuntimeError):
    """Every refusal of this module.  The word is always ``launch``."""


class ListenerHandle:
    """What ``start_listener`` answers.

    ``sock`` is the LISTENING socket, open; the handle owns it.  ``threads``
    holds the acceptor and one thread per OPEN connection, live only.
    """

    def __init__(self, pid, port, sock, threads, own_fds, socket_path):
        self.pid, self.port, self.sock = pid, port, sock
        self.threads, self.own_fds = threads, own_fds
        self.socket_path = socket_path
        # (worker socket, relay socket, thread) of every OPEN connection.
        self._conns = []
        self._lock = threading.Lock()


def _real_prctl(option: int, value: int) -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    return int(libc.prctl(option, value, 0, 0, 0))


def _real_list_own_fds() -> tuple[int, ...]:
    """The descriptors that are OPEN in this process, and no other number.

    Every way to list a folder opens one descriptor for it, also
    ``os.listdir`` on a descriptor, which makes its own copy. So the names
    hold one number too many. It is closed again when the listing is there:
    what ``fstat`` does not know any more is left out.
    """
    own = []
    for name in os.listdir("/proc/self/fd"):
        try:
            os.fstat(int(name))
        except OSError:
            continue
        own.append(int(name))
    return tuple(sorted(own))


class _Real:
    """The production table: the real call of each entry."""

    def prctl(self, option: int, value: int) -> int:
        return _real_prctl(option, value)

    def list_own_fds(self) -> tuple[int, ...]:
        return _real_list_own_fds()

    def setrlimit(self, resource: int, soft: int, hard: int) -> None:
        pass  # the listener raises no limit of its own

    def listen(self, sock: socket.socket, backlog: int) -> None:
        # The real listen.  The table entry is a MARKER that stands on the
        # recorder's list: THE ORDER IS THE PROOF, and the proof is the
        # list, so the listen has to be ON the list beside the calls.
        sock.listen(backlog)


_REAL = _Real()


def _close(sock: socket.socket) -> None:
    """Shut the socket down, then close it.

    The shutdown comes FIRST on purpose: it wakes a thread blocked in
    ``accept()`` on the listening socket, and it lets the local port go at
    once instead of waiting for the TIME_WAIT of a socket that closed first.
    """
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def _refuse(sock: socket.socket, exc: BaseException):
    """Close the socket and answer the ONE refusal of this module."""
    sock.close()
    raise ListenerRefused("launch") from exc


def start_listener(socket_path: str, port: int, drop, syscalls=_REAL) -> ListenerHandle:
    """Bind, drop, list, undumpable, listen -- in THAT order.

    ``socket_path`` is the ABSOLUTE path of the relay's unix socket AS SEEN
    INSIDE THE VIEW; not checked to exist.  ``port`` is an int 1024 to 65535;
    out of range = ``ValueError``, nothing bound.  ``drop`` is the launcher's
    ``drop_caps``, called ONCE, between ``bind`` and ``listen``; a ``drop``
    that raises closes the socket and raises ``ListenerRefused("launch")``.
    """
    stand_in = syscalls is not _REAL
    if isinstance(port, bool) or not isinstance(port, int):
        raise ValueError("port must be an int")
    # port 0 is only ever allowed with a STAND-IN table.
    if not 1024 <= port <= 65535 and not (stand_in and port == 0):
        raise ValueError("port out of range")
    if not isinstance(socket_path, str) or not os.path.isabs(socket_path):
        raise ValueError("socket_path must be an absolute path")
    if not callable(drop):
        raise ValueError("drop must be callable")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # SO_REUSEADDR is NOT set: a port that is LISTENING is refused to a second
    # bind even WITH the flag, so the flag is not what protects a taken port.
    # It is left out because a listener that may share its port with a dying
    # predecessor's TIME_WAIT has two doors, and this one has exactly one.
    try:
        sock.bind(("127.0.0.1", port))
        bound_port = sock.getsockname()[1]
        drop()
        # THE LISTING, from inside, before the flag: the lister's own number
        # left out.  It goes through the table, so it stands on the recorder's
        # list beside the calls.
        own_fds = tuple(syscalls.list_own_fds())
        # UNDUMPABLE, then listen.  A failure here closes the socket.
        if syscalls.prctl(PR_SET_DUMPABLE, 0) != 0:
            raise OSError("prctl(PR_SET_DUMPABLE, 0) failed")
        # READ THE FLAG BACK: the set must have taken.  A flag that did not
        # take would leave the listener dumpable, so the read back is
        # demanded to be 0 and a different value closes the socket.
        if syscalls.prctl(PR_GET_DUMPABLE, 0) != 0:
            raise OSError("prctl(PR_GET_DUMPABLE) is not 0")
        # LISTEN LAST.  It goes through the table so that it stands on the
        # recorder's list: THE ORDER IS THE PROOF, and the list is the proof.
        syscalls.listen(sock, 128)
    except BaseException as exc:
        _refuse(sock, exc)
    handle = ListenerHandle(os.getpid(), bound_port, sock, [], own_fds, socket_path)
    acceptor = threading.Thread(
        target=_acceptor, args=(handle,), name="model-only-listener", daemon=True
    )
    handle.threads.append(acceptor)
    acceptor.start()
    return handle


def _acceptor(handle: ListenerHandle) -> None:
    """Accept for ever; one thread per OPEN connection.

    The acceptor ends ONLY when the listening socket is closed.  A refused
    or aborted connection is NOT an ending: ``ECONNABORTED`` is a connection
    the kernel made and dropped before the accept, and it is survived.  A
    full table (``EMFILE``/``ENFILE``) is waited out for fifty milliseconds
    and then the accept is tried again.
    """
    while True:
        try:
            conn, _ = handle.sock.accept()
        except OSError as exc:
            code = exc.errno
            if code == errno.ECONNABORTED:
                continue  # the connection was dropped before the accept
            if code in (errno.EMFILE, errno.ENFILE):
                time.sleep(0.05)  # the table is full: wait it out
                continue
            if handle.sock.fileno() == -1 or code in (errno.EBADF, errno.EINVAL):
                return  # the listening socket was closed: the acceptor ends
            time.sleep(0.05)  # anything else (ENOBUFS, EPROTO) is not an end
        worker = threading.Thread(target=_forward, args=(handle, conn), daemon=True)
        with handle._lock:
            handle._conns.append((conn, None, worker))
            handle.threads.append(worker)
        worker.start()


def _forward(handle: ListenerHandle, worker: socket.socket) -> None:
    """Pipe bytes both ways, reading NOTHING into a decision.

    One ``poll`` loop over the pair: the worker's socket and a NEW
    ``AF_UNIX`` socket connected to the relay's path.  No method, no path, no
    header is looked at, and nothing is logged but the COUNT of connections.

    A HALF CLOSE is handed on: an EOF on one side becomes a
    ``shutdown(SHUT_WR)`` on the other side, and the other direction carries
    on to its own EOF.  A worker that finished sending still gets its answer.
    """
    relay = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    with handle._lock:
        handle._conns = [(w, relay, t) if w is worker else (w, r, t) for w, r, t in handle._conns]
    try:
        # The five seconds bound the CONNECT only: a slow relay that reads
        # nothing is not cut off five seconds later.
        relay.settimeout(5.0)
        relay.connect(handle.socket_path)
        relay.settimeout(None)
        worker.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        _pipe(worker, relay)
    except (OSError, ValueError):
        pass  # a side that is gone, or a stop from outside: both are closed below
    finally:
        _close(relay)
        _close(worker)
        _drop_connection(handle, worker, threading.current_thread())


def _pipe(worker: socket.socket, relay: socket.socket) -> None:
    """Until both sides have said EOF. A side that cannot take any more bytes ends the pair by its OSError."""
    other = {worker.fileno(): (worker, relay), relay.fileno(): (relay, worker)}
    poller = select.poll()
    for fd in other:
        poller.register(fd, select.POLLIN)
    while other:
        for fd, _event in poller.poll():
            source, target = other[fd]
            data = source.recv(65536)
            if data:
                target.sendall(data)
                continue
            # EOF: told to the other side, whose own direction goes on.
            poller.unregister(fd)
            del other[fd]
            try:
                target.shutdown(socket.SHUT_WR)
            except OSError as exc:
                if exc.errno != errno.ENOTCONN:
                    raise


def _drop_connection(handle: ListenerHandle, worker: socket.socket, thread: threading.Thread) -> None:
    """Take an ended connection off both lists: they hold what is OPEN."""
    with handle._lock:
        handle._conns = [c for c in handle._conns if c[0] is not worker]
        handle.threads = [t for t in handle.threads if t is not thread]


def serves(handle: ListenerHandle) -> None:
    """THE CHILD'S LAST ACT: join the acceptor for ever."""
    for thread in handle.threads:
        if thread.name == "model-only-listener":
            thread.join()


def stop_listener(handle: ListenerHandle, wait: float = 2.0) -> int | None:
    """Close the listening socket, then every connection's two sockets, then
    join the threads up to ``wait``.  A handle whose ``sock`` is already
    closed answers ``None`` and touches nothing.  Never a signal: the
    listener is a child of the launcher, and PID 1's death ends it.

    The connections are closed from the RELAY side, not from the worker's: a
    socket that closes before it has seen the peer's EOF keeps the local port
    in TIME_WAIT, and the port would not be free again straight away.
    """
    sock = getattr(handle, "sock", None)
    if sock is None or sock.fileno() == -1:
        return None
    _close(sock)
    with handle._lock:
        conns = list(handle._conns)
    for _worker, relay, _thread in conns:
        if relay is not None:
            _close(relay)
    deadline = time.monotonic() + wait
    for thread in list(handle.threads):
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    for worker, _relay, _thread in conns:
        _close(worker)
    with handle._lock:
        handle._conns = []
    return 0


def relay_gone(handle: ListenerHandle) -> bool:
    """True when a fresh ``connect(socket_path)`` is refused or the path is
    gone.  The supervisor may ask this AFTER the go."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(2.0)
    try:
        probe.connect(handle.socket_path)
        return False
    except OSError:
        return True
    finally:
        _close(probe)
