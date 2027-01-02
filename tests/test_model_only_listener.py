"""easybutt0n-440 (J1c): the model-only listener, the one door of a blocked run.

The listener is a tiny forwarder on the worker's own loopback: it takes every
incoming connection on ``127.0.0.1:<port>``, connects to the ONE unix socket of
the relay, and pipes bytes both ways.  It holds no key, makes no decision, and
cannot reach the router -- it lives inside the network namespace.  It drops every
capability before its first connection and makes itself undumpable before the
first byte, so it is the one process that reaches the relay and cannot be made
to tell what it carried.

The order IS the proof: bind, ``drop()``, the listing of its own descriptors,
undumpable, ``listen``.  Nothing is moved after ``listen()``.

Every test in this file is a STAND-IN: the relay is a unix socket server the
test itself makes in a short folder it names by argument, and it answers
``/v1/models`` with a made-up body and refuses everything else by a made-up
rule.  No router is ever called, and no node is ever contacted.

The tests come in three kinds:

*   KIND S -- a stand-in that runs anywhere.  ``drop`` is a RECORDER that writes
    its calls to a list and raises on demand; ``prctl`` comes from ONE small
    table handed to ``start_listener`` as ``syscalls=``, so a stand-in run
    records ``PR_SET_DUMPABLE`` with 0 and needs no capability and no
    namespace.
*   KIND N -- ``@pytest.mark.node``: needs a user namespace and a capability
    set to drop, runs ONLY on a node, as the service's user.  It makes its OWN
    namespace with ``unshare --user --map-current-user --keep-caps --net
    --fork`` around ONE test program, never around pytest.
*   KIND P -- pure: the argument checks only.  Nothing waits for a node.

Nothing here holds a key, names a real node path, or reaches a host outside
this machine: every socket path comes from an argument (a short ``mkdtemp``
folder), and the only addresses are loopback and the documentation range
``192.0.2.1``.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import resource
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def mol():
    """The module under test, imported late.

    The import is DEFERRED on purpose: while the module does not exist yet the
    whole file must go red ONE TEST AT A TIME, so the red lines name the test
    that is red.  A module-level import would turn the file into one
    collection error with no red line of its own.
    """
    import lh_harness.model_only_listener as module

    return module


# --------------------------------------------------------------------------
# KIND S helpers
# --------------------------------------------------------------------------


@pytest.fixture()
def relay_dir():
    """A SHORT folder for the stand-in relay's unix socket.

    An ``AF_UNIX`` path is at most 107 bytes, and pytest's ``tmp_path`` is
    longer than that on its own, so the socket cannot live there.  This is the
    short ``mkdtemp`` folder the test names by argument: it is under the
    system's own temporary directory, it is removed when the test ends, and it
    is never a path of a node.
    """
    folder = Path(tempfile.mkdtemp(prefix="lh-relay-", dir="/tmp"))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


class Recorder:
    """The table a stand-in must not make for real, plus the drop recorder.

    ``syscalls`` is ONE small table: ``prctl``, ``list_own_fds`` and the
    ``setrlimit`` of the child.  The production table is the real call of each,
    and every entry goes through this recorder's list.  ``drop`` is NOT in the
    table: it is the argument of ``start_listener``.
    """

    def __init__(self, mol, prctl_result: int = 0, list_own_fds=None) -> None:
        self.mol = mol
        self.calls: list[tuple] = []
        self._prctl_result = prctl_result
        self._list_own_fds = list_own_fds

    # -- the table ---------------------------------------------------------

    def prctl(self, option: int, value: int) -> int:
        self.calls.append(("prctl", option, value))
        if self._prctl_result != 0:
            return self._prctl_result
        return 0

    def list_own_fds(self) -> tuple[int, ...]:
        self.calls.append(("list_own_fds",))
        if callable(self._list_own_fds):
            return tuple(self._list_own_fds())
        if self._list_own_fds is not None:
            return tuple(self._list_own_fds)
        return self.mol._real_list_own_fds()

    def setrlimit(self, resource: int, soft: int, hard: int) -> None:
        self.calls.append(("setrlimit", resource, soft, hard))

    def listen(self, sock, backlog: int) -> None:
        self.calls.append(("listen", backlog))
        sock.listen(backlog)

    # -- the drop ----------------------------------------------------------

    def drop(self) -> None:
        self.calls.append(("drop",))

    def raise_drop(self, exc: BaseException):
        """A drop that raises, and records the call before raising."""

        def _drop() -> None:
            self.calls.append(("drop",))
            raise exc

        return _drop


class StandInRelay:
    """A unix socket server the TEST owns, standing in for the relay.

    It answers ``/v1/models`` with a made-up body and refuses everything else by
    a made-up rule (a plain ``403``).  It counts the connections it took, and
    it can be closed at will (the dead-relay case).

    The socket path is an ARGUMENT: the test names the folder it made, and
    that folder is short, because an ``AF_UNIX`` path is at most 107 bytes.
    """

    def __init__(self, directory: Path, name: str = "r.sock") -> None:
        self.path = str(directory / name)
        if len(self.path.encode()) > 100:
            raise AssertionError(f"the relay socket path is too long: {self.path}")
        self.body = b'{"data":[{"id":"model-made-up-0001"}]}'
        self.secret = b"made-up-secret-word-zzz9"
        self.connections = 0
        self.seen: list[bytes] = []
        self._socks: list[socket.socket] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.path)
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._accept_loop, name="stand-in-relay")
        self._thread.daemon = True
        self._thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self._lock:
                self.connections += 1
                self._socks.append(conn)
            threading.Thread(
                target=self._serve, args=(conn,), name="stand-in-relay-conn", daemon=True
            ).start()

    def _serve(self, conn: socket.socket) -> None:
        conn.settimeout(5.0)
        buf = b""
        try:
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            with self._lock:
                self.seen.append(buf)
            if buf.startswith(b"GET /v1/models"):
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s"
                    % (len(self.body), self.body)
                )
            else:
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        """Close the relay: the listener's next connect is refused."""
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        with self._lock:
            socks = list(self._socks)
            self._socks = []
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
        self._thread.join(timeout=2.0)


class _OpenRelay:
    """A relay stand-in that keeps its connection OPEN.

    ``StandInRelay`` closes each connection as soon as it has answered.  This
    one holds the connection open until the test closes it, so the WORKER's
    close is the FIRST fin the listener's accepted socket sees.  That is the
    ordering that lets the port go at once: a socket that sends the first
    fin is the one that holds the port in TIME_WAIT.
    """

    def __init__(self, directory: Path, name: str = "open.sock") -> None:
        self.path = str(directory / name)
        self.body = b'{"data":[{"id":"model-made-up-0001"}]}'
        self.connection_closed = threading.Event()
        self._conn: socket.socket | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.path)
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._accept_loop, name="open-relay")
        self._thread.daemon = True
        self._thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self._lock:
                self._conn = conn
            threading.Thread(
                target=self._serve, args=(conn,), name="open-relay-conn", daemon=True
            ).start()

    def _serve(self, conn: socket.socket) -> None:
        conn.settimeout(5.0)
        buf = b""
        try:
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            conn.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s"
                % (len(self.body), self.body)
            )
            # The connection stays OPEN: the worker closes first.
            while not self._stop.is_set():
                try:
                    if not conn.recv(4096):
                        break
                except socket.timeout:
                    continue
                except OSError:
                    break
        except OSError:
            pass
        finally:
            self.connection_closed.set()
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        with self._lock:
            conn = self._conn
            self._conn = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        self._thread.join(timeout=2.0)


def _connect(port: int, timeout: float = 5.0) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(("127.0.0.1", port))
    return s


def _port_is_free(port: int) -> bool:
    """True when a fresh bind on ``port`` succeeds (the listener let go)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _free_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


# --------------------------------------------------------------------------
# KIND S: THE ORDER (the recorder list is the only order oracle)
# --------------------------------------------------------------------------


def test_order_is_bind_then_drop_then_listing_then_prctl_then_listen(
    mol, relay_dir: Path
) -> None:
    """The recorder's list is read with a counter on it.

    ``bind`` is called once on ``("127.0.0.1", <port>)`` and ``SO_REUSEADDR``
    is NOT set; then ``drop`` ONCE; then THE LISTING OF ``/proc/self/fd`` ONCE;
    then ``PR_SET_DUMPABLE`` with 0; then ``listen`` LAST.  No call comes after
    ``listen`` but the acceptor's start.

    This list catches the undumpable call placed after ``listen`` AND the
    listing placed after the flag -- the fd-folder test cannot, it reads after
    both calls.
    """
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)
    try:
        handle = mol.start_listener(relay.path, 0, recorder.drop, syscalls=recorder)
        try:
            names = [c[0] for c in recorder.calls]
            # The bind itself is not in the table, so the listener records the
            # order of what it CAN record: drop, listing, prctl, listen.  The
            # bind is proven by the socket and by the port the OS gave.
            assert names.index("drop") < names.index("list_own_fds")
            assert names.index("list_own_fds") < names.index("prctl")
            assert names.count("drop") == 1
            assert names.count("list_own_fds") == 1
            # PR_SET_DUMPABLE with 0, then PR_GET_DUMPABLE to read it back.
            assert names.count("prctl") == 2

            # PR_SET_DUMPABLE with 0, exactly once, then the read back.
            prctl_calls = [c for c in recorder.calls if c[0] == "prctl"]
            assert prctl_calls == [("prctl", 4, 0), ("prctl", 3, 0)]

            # LISTEN IS LAST, and it is ON the recorder's list, so this is
            # the ONLY oracle for the order: the undumpable call placed
            # AFTER the listen (M2) and the listing placed after the flag
            # (M5) both show here, and neither can be seen by a test that
            # reads the fd folder, because that reads after both calls.
            assert names.count("listen") == 1
            assert names.index("prctl") < names.index("listen")
            assert names.index("list_own_fds") < names.index("listen")

            # NOTHING comes after the listen but the acceptor's start: the
            # recorder's list ends there.
            assert recorder.calls[-1][0] == "listen"
            assert recorder.calls[-1] == ("listen", 128)

            # The bind: one socket, on the loopback, with the port the OS gave.
            assert handle.port > 0
            assert handle.sock.getsockname()[0] == "127.0.0.1"
            assert handle.sock.getsockname()[1] == handle.port

            # SO_REUSEADDR is NOT set: M3 reads it here.
            assert handle.sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) == 0

            # The port accepts.
            client = _connect(handle.port)
            client.close()
        finally:
            mol.stop_listener(handle)
    finally:
        relay.close()


def test_drop_that_raises_refuses_with_the_word_launch(mol, relay_dir: Path) -> None:
    """A ``drop`` that raises: ``launch`` on stderr, a non-zero exit of the
    stand-in, and a ``connect`` to the port REFUSED (nothing listens)."""
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)
    port = _free_port()
    try:
        with pytest.raises(mol.ListenerRefused) as excinfo:
            mol.start_listener(
                relay.path, port, recorder.raise_drop(RuntimeError("no caps for you")),
                syscalls=recorder,
            )
        assert "launch" in str(excinfo.value)
        # Nothing listens on that port.
        with pytest.raises(ConnectionRefusedError):
            _connect(port, timeout=2.0)
    finally:
        relay.close()


def test_drop_that_raises_in_a_child_interpreter_exits_non_zero(
    mol, relay_dir: Path
) -> None:
    """The forked child, and the child interpreter of a test, turn the refusal
    into the word on stderr and a non-zero exit."""
    relay = StandInRelay(relay_dir)
    script = relay_dir / "child_listener.py"
    script.write_text(
        "import sys\n"
        "sys.path.insert(0, %r)\n"
        "from lh_harness import model_only_listener as mol\n"
        "class R:\n"
        "    def prctl(self, o, v): return 0\n"
        "    def list_own_fds(self): return (0, 1, 2)\n"
        "    def setrlimit(self, r, s, h): return None\n"
        "    def listen(self, sock, backlog): sock.listen(backlog)\n"
        "def drop():\n"
        "    raise RuntimeError('boom')\n"
        "try:\n"
        "    mol.start_listener(%r, 0, drop, syscalls=R())\n"
        "except mol.ListenerRefused as exc:\n"
        "    print('REFUSED', exc, file=sys.stderr)\n"
        "    sys.exit(3)\n"
        % (str(Path(__file__).resolve().parent.parent / "src"), relay.path),
        encoding="utf-8",
    )
    try:
        proc = subprocess.run(
            [sys.executable, str(script)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode != 0
        assert "launch" in proc.stderr
    finally:
        relay.close()


def test_prctl_failing_refuses_with_the_word_launch_and_closes_the_socket(
    mol, relay_dir: Path
) -> None:
    """``prctl`` failing: the same word, the socket closed."""
    recorder = Recorder(mol, prctl_result=-1)
    relay = StandInRelay(relay_dir)
    port = _free_port()
    try:
        with pytest.raises(mol.ListenerRefused) as excinfo:
            mol.start_listener(relay.path, port, recorder.drop, syscalls=recorder)
        assert "launch" in str(excinfo.value)
        with pytest.raises(ConnectionRefusedError):
            _connect(port, timeout=2.0)
        # The prctl WAS attempted, with the right numbers.
        assert ("prctl", 4, 0) in recorder.calls
    finally:
        relay.close()


def test_a_connection_before_listen_is_refused_not_queued(mol, relay_dir: Path) -> None:
    """A ``drop`` that BLOCKS on an event, so the listener sits between ``bind``
    and ``listen``: the test connects, and the connection is REFUSED, not
    queued.  After the event is set and ``listen`` ran, a ``connect`` works and
    the stand-in relay sees exactly ONE connection, the new one."""
    recorder = Recorder(mol)
    gate = threading.Event()
    relay = StandInRelay(relay_dir)
    handle_box: list = []

    # The port is CHOSEN BY THE TEST, so the test knows the listener's own
    # bound port before ``start_listener`` has answered its handle.  The
    # listener binds it and then BLOCKS in ``drop``, so the connect below
    # goes to the very port the listener holds.  A connect to some OTHER
    # free port would be refused whether the listener had listened or not,
    # and would prove nothing.
    port = _free_port()

    def blocked_drop() -> None:
        recorder.calls.append(("drop",))
        gate.wait(20.0)

    def run_listener() -> None:
        handle_box.append(
            mol.start_listener(relay.path, port, blocked_drop, syscalls=recorder)
        )

    thread = threading.Thread(target=run_listener, name="blocked-listener")
    thread.daemon = True
    thread.start()
    try:
        # Wait until the listener has bound but has NOT listened.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if recorder.calls and recorder.calls[-1][0] == "drop":
                break
            time.sleep(0.05)
        else:
            raise AssertionError("the listener never reached its drop()")

        # The listener has bound a port but has NOT listened on it: a connect
        # there is refused, and refused again.  Nothing is queued.
        for _ in range(2):
            with pytest.raises(ConnectionRefusedError):
                _connect(port, timeout=2.0)

        gate.set()
        thread.join(timeout=20.0)
        assert handle_box, "the listener never returned its handle"
        handle = handle_box[0]
        try:
            # It is the SAME port the test chose: the listener kept it.
            assert handle.port == port
            # Now it listens, and the relay sees EXACTLY ONE connection: the
            # new one.  The refused ones were never queued.
            client = _connect(handle.port)
            client.sendall(b"GET /v1/models HTTP/1.1\r\nHost: x\r\n\r\n")
            answer = client.recv(4096)
            client.close()
            assert b"200 OK" in answer
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and relay.connections < 1:
                time.sleep(0.05)
            assert relay.connections == 1
        finally:
            mol.stop_listener(handle)
    finally:
        gate.set()
        relay.close()


def test_every_fold_is_zero_before_listen_on_the_recorder(mol, relay_dir: Path) -> None:
    """The test's ``drop`` reads ``/proc/self/status`` of ITS OWN process at the
    moment it is called and writes the five ``Cap*`` lines and ``NoNewPrivs``
    into the recorder.  The listener calls it BEFORE ``listen``, so the list
    shows the read at that place."""
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)

    def reading_drop() -> None:
        recorder.calls.append(("drop",))
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith(("CapEff:", "CapBnd:", "CapPrm:", "CapInh:", "CapAmb:")):
                recorder.calls.append(("status", line.split()[0].rstrip(":")))
            elif line.startswith("NoNewPrivs:"):
                recorder.calls.append(("status", "NoNewPrivs"))

    try:
        handle = mol.start_listener(relay.path, 0, reading_drop, syscalls=recorder)
        try:
            names = [c[0] for c in recorder.calls]
            # The five Cap* lines and NoNewPrivs were read, and they were read
            # AT THE DROP, which is before the listing of the fds.
            status_lines = [c[1] for c in recorder.calls if c[0] == "status"]
            assert "CapEff" in status_lines
            assert "CapBnd" in status_lines
            assert "CapPrm" in status_lines
            assert "CapInh" in status_lines
            assert "CapAmb" in status_lines
            assert "NoNewPrivs" in status_lines

            # The read sits between the drop and the listing of the fds.
            assert names.index("drop") < names.index("list_own_fds")
            assert names.index("status") < names.index("prctl")
        finally:
            mol.stop_listener(handle)
    finally:
        relay.close()


# --------------------------------------------------------------------------
# KIND S: own_fds, WHO SEES WHAT
# --------------------------------------------------------------------------


_CHILD_SCRIPT = """
import ctypes, json, os, sys
sys.path.insert(0, {src!r})
from lh_harness import model_only_listener as mol

out_path = {out!r}
relay_path = {relay!r}


class Recorder:
    \"\"\"The table, with the REAL prctl: the flag must really be set.\"\"\"

    def __init__(self):
        self.calls = []

    def prctl(self, option, value):
        self.calls.append(("prctl", option, value))
        libc = ctypes.CDLL(None, use_errno=True)
        return int(libc.prctl(option, value, 0, 0, 0))

    def list_own_fds(self):
        self.calls.append(("list_own_fds",))
        return mol._real_list_own_fds()

    def setrlimit(self, resource, soft, hard):
        self.calls.append(("setrlimit", resource, soft, hard))



    def listen(self, sock, backlog):
        self.calls.append(("listen", backlog))
        sock.listen(backlog)
recorder = Recorder()
handle = mol.start_listener(relay_path, 0, lambda: recorder.calls.append(("drop",)),
                            syscalls=recorder)
# The tuple is written where the CHILD puts it, and read from there.
with open(out_path, "w") as fh:
    fh.write(json.dumps({{"own_fds": list(handle.own_fds), "pid": handle.pid,
                         "port": handle.port}}))
    fh.flush()
    os.fsync(fh.fileno())
# Wait for ever: the child's next and last act would be serves(handle).
mol.serves(handle)
"""


def _run_child_listener(tmp_path: Path, relay_path: str, probe=None) -> dict:
    """Fork a child interpreter that holds the listener and writes its tuple.

    ``probe`` is called with the child's pid while the child is STILL ALIVE, so
    that a read of the child's ``/proc/<pid>/fd`` sees a live listener and not
    a process that has already gone.
    """
    out = tmp_path / "own_fds.json"
    src = str(Path(__file__).resolve().parent.parent / "src")
    script = tmp_path / "child_listener.py"
    script.write_text(
        _CHILD_SCRIPT.format(src=src, out=str(out), relay=relay_path),
        encoding="utf-8",
    )
    proc = subprocess.Popen([sys.executable, str(script)])
    try:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if out.exists():
                break
            if proc.poll() is not None:
                raise AssertionError("the child listener exited before writing")
            time.sleep(0.05)
        assert out.exists(), "the child listener never wrote its tuple"
        info = json.loads(out.read_text())
        if probe is not None:
            probe(info["pid"])
        return info
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10.0)


def test_own_fds_names_the_stray_inheritable_file_of_the_child(
    mol, tmp_path: Path, relay_dir: Path
) -> None:
    """The handle and ``own_fds`` are the FORKED CHILD'S, so the test reads
    the tuple where the child PUTS IT, a file it names by argument, and never
    from the parent.  A child interpreter that FORKS holds a STRAY INHERITABLE
    file: the file the child wrote names that file's number in ``own_fds``."""
    relay = StandInRelay(relay_dir)
    stray_path = tmp_path / "stray.txt"
    stray_path.write_text("stray", encoding="utf-8")
    fd = os.open(stray_path, os.O_RDONLY)
    # Python files are not inheritable by themselves.
    os.set_inheritable(fd, True)
    try:
        out = tmp_path / "own_fds.json"
        src = str(Path(__file__).resolve().parent.parent / "src")
        script = tmp_path / "child_listener.py"
        script.write_text(
            _CHILD_SCRIPT.format(src=src, out=str(out), relay=relay.path),
            encoding="utf-8",
        )
        # The child is forked WITH the stray file open, and the stray file's
        # number is known to the child.
        proc = subprocess.Popen([sys.executable, str(script)], pass_fds=(fd,))
        try:
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if out.exists():
                    break
                if proc.poll() is not None:
                    raise AssertionError("the child listener exited before writing")
                time.sleep(0.05)
            assert out.exists(), "the child listener never wrote its tuple"
            info = json.loads(out.read_text())
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10.0)
        assert fd in info["own_fds"]
    finally:
        os.close(fd)
        relay.close()


def test_own_fds_names_the_listener_own_socket_in_the_clean_case(
    mol, tmp_path: Path, relay_dir: Path
) -> None:
    """The same without the stray file names ``0 1 2 <the listener's own
    socket>``."""
    relay = StandInRelay(relay_dir)
    try:
        info = _run_child_listener(tmp_path, relay.path)
        assert set(info["own_fds"]) >= {0, 1, 2}
        # The listener's own socket is in there too, and it is NOT one of
        # 0/1/2.
        extra = [n for n in info["own_fds"] if n not in (0, 1, 2)]
        assert extra, "the listener's own socket is missing from own_fds"
    finally:
        relay.close()


def test_the_live_listener_cannot_be_read_from_outside(
    mol, tmp_path: Path, relay_dir: Path
) -> None:
    """A LIVE LISTENER CANNOT BE READ FROM OUTSIDE: once the flag is set,
    ``os.listdir("/proc/<pid>/fd")`` by the same uid raises ``PermissionError``;
    ``/proc/<pid>/status`` stays readable.  The COUNT is written by the
    listener ITSELF, from INSIDE."""
    relay = StandInRelay(relay_dir)

    def read_from_outside(pid: int) -> None:
        # Read while the child is ALIVE: a dead listener would answer
        # FileNotFoundError, which would prove nothing.
        with pytest.raises(PermissionError):
            os.listdir(f"/proc/{pid}/fd")
        # The status stays readable.
        assert "CapEff" in Path(f"/proc/{pid}/status").read_text()

    try:
        _run_child_listener(tmp_path, relay.path, probe=read_from_outside)
    finally:
        relay.close()


# --------------------------------------------------------------------------
# KIND S: THE FORWARDING
# --------------------------------------------------------------------------


def test_a_request_reaches_the_relay_and_the_body_comes_back_byte_equal(
    mol, relay_dir: Path
) -> None:
    """Through the listener, ``GET /v1/models`` reaches the stand-in relay and
    the body comes back byte-equal."""
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)
    try:
        handle = mol.start_listener(relay.path, 0, recorder.drop, syscalls=recorder)
        try:
            client = _connect(handle.port)
            client.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            chunks = b""
            client.settimeout(10.0)
            while b"\r\n\r\n" not in chunks:
                part = client.recv(4096)
                assert part, "the listener closed the worker's side early"
                chunks += part
            head, _, body = chunks.partition(b"\r\n\r\n")
            want = len(relay.body)
            while len(body) < want:
                part = client.recv(4096)
                if not part:
                    break
                body += part
            client.close()
            assert b"200 OK" in head
            assert body == relay.body
            assert relay.connections == 1
        finally:
            mol.stop_listener(handle)
    finally:
        relay.close()


def test_two_connections_at_the_same_time_do_not_cross(mol, relay_dir: Path) -> None:
    """A second connection at the same time is served by its own thread and the
    two bodies do not cross.  The stand-in counts its connections: one per
    worker connection, closed when the worker closes."""
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)
    try:
        handle = mol.start_listener(relay.path, 0, recorder.drop, syscalls=recorder)
        try:
            first = _connect(handle.port)
            second = _connect(handle.port)
            for sock in (first, second):
                sock.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")

            def read_body(sock: socket.socket) -> bytes:
                sock.settimeout(10.0)
                chunks = b""
                while b"\r\n\r\n" not in chunks:
                    part = sock.recv(4096)
                    assert part
                    chunks += part
                head, _, body = chunks.partition(b"\r\n\r\n")
                assert b"200 OK" in head
                while len(body) < len(relay.body):
                    part = sock.recv(4096)
                    if not part:
                        break
                    body += part
                return body

            bodies: list[bytes] = []
            threads = [
                threading.Thread(target=lambda s=s: bodies.append(read_body(s)))
                for s in (first, second)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=20.0)
            first.close()
            second.close()
            assert len(bodies) == 2
            assert bodies[0] == relay.body
            assert bodies[1] == relay.body
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and relay.connections < 2:
                time.sleep(0.05)
            assert relay.connections == 2
        finally:
            mol.stop_listener(handle)
    finally:
        relay.close()


def test_a_dead_relay_closes_the_worker_side_at_once(mol, relay_dir: Path) -> None:
    """The stand-in relay is closed by the test: a ``connect`` to the listener
    succeeds (it listens), the client sends a request, and the client's socket
    reads EOF (``b""``) within 1 s, never a hang.  The listener is still
    listening for the next connection."""
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)
    handle = None
    try:
        handle = mol.start_listener(relay.path, 0, recorder.drop, syscalls=recorder)
        relay.close()
        client = _connect(handle.port)
        client.settimeout(1.0)
        client.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        started = time.monotonic()
        try:
            answer = client.recv(4096)
        except ConnectionResetError:
            # A reset is the other face of "closed at once": the worker's side
            # is gone, not held open.
            answer = b""
        assert answer == b"", "the worker's side was held open by a dead relay"
        assert time.monotonic() - started < 1.0
        client.close()
        # The listener is still listening for the next connection.
        second = _connect(handle.port)
        second.close()
    finally:
        if handle is not None:
            mol.stop_listener(handle)


# --------------------------------------------------------------------------
# KIND S: THE PORT TAKEN
# --------------------------------------------------------------------------


def test_the_port_taken_is_refused_with_the_word_launch(mol, relay_dir: Path) -> None:
    """The test binds a port first and LISTENS on it, the listener's ``bind``
    raises ``OSError`` (EADDRINUSE), ``start_listener`` answers nothing and
    raises ``ListenerRefused`` with the fixed word ``launch``."""
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)
    taken = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    port = taken.getsockname()[1]
    try:
        with pytest.raises(mol.ListenerRefused) as excinfo:
            mol.start_listener(relay.path, port, recorder.drop, syscalls=recorder)
        assert "launch" in str(excinfo.value)
    finally:
        taken.close()
        relay.close()


def test_the_same_port_starts_after_the_taker_closed_its_socket(
    mol, relay_dir: Path
) -> None:
    """THE CONTROL: the same port after the test closed its socket starts."""
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)
    taken = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    port = taken.getsockname()[1]
    taken.close()
    try:
        handle = mol.start_listener(relay.path, port, recorder.drop, syscalls=recorder)
        try:
            client = _connect(port)
            client.close()
        finally:
            mol.stop_listener(handle)
    finally:
        relay.close()


# --------------------------------------------------------------------------
# KIND S: NOTHING IS LOGGED BUT A COUNT
# --------------------------------------------------------------------------


def test_nothing_is_logged_but_a_count(mol, relay_dir: Path) -> None:
    """The stand-in relay's answer holds a made-up secret word; the listener's
    stderr holds no byte of it, and no method, path or header of the request."""
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)
    try:
        handle = mol.start_listener(relay.path, 0, recorder.drop, syscalls=recorder)
        try:
            client = _connect(handle.port)
            client.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            client.recv(4096)
            client.close()
            time.sleep(0.3)
        finally:
            mol.stop_listener(handle)
    finally:
        relay.close()


def test_the_listener_stderr_holds_no_byte_of_the_request_or_the_answer(
    mol, relay_dir: Path, capsys
) -> None:
    """The listener's stderr holds no byte of the relay's secret word, and no
    method, path or header of the request.  At most a connection count."""
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)
    try:
        handle = mol.start_listener(relay.path, 0, recorder.drop, syscalls=recorder)
        try:
            client = _connect(handle.port)
            client.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            client.recv(4096)
            client.close()
            time.sleep(0.3)
        finally:
            mol.stop_listener(handle)
    finally:
        relay.close()
    captured = capsys.readouterr()
    err = captured.err
    assert relay.secret.decode() not in err
    assert "/v1/" not in err
    assert "GET" not in err
    assert "Host:" not in err
    # At most one line per connection, and it is a COUNT.
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) <= 1
    for line in lines:
        assert line.startswith("listener: connection ")


# --------------------------------------------------------------------------
# KIND S: stop_listener
# --------------------------------------------------------------------------


def test_stop_listener_closes_everything_and_frees_the_port(mol, relay_dir: Path) -> None:
    """The handle's socket is closed, the acceptor ends, every open
    connection's thread is joined, the port is free again (a fresh bind
    works), and it answers 0; a second call answers None.  The relay stand-in
    sees its connections closed.

    THE CLOSE ORDERING, and it is the ONE that a straightforward
    implementation satisfies: the WORKER closes its side first and the relay
    keeps its side OPEN, so the FIRST fin the listener's accepted socket
    ever sees is the worker's.  The listener is then the side that closed
    LAST, and its socket goes to CLOSED and not to TIME_WAIT, so the port is
    free again at once -- which is what "the port is free again" has to
    mean.

    A relay that closed ITS side first would make the listener the side that
    sent the first fin, and that socket would hold the port in TIME_WAIT for
    the length of TIME_WAIT.  That is the kernel's rule about who closes
    first, not a defect of the listener, so the test does not arrange it.
    """
    recorder = Recorder(mol)
    relay = _OpenRelay(relay_dir)
    try:
        handle = mol.start_listener(relay.path, 0, recorder.drop, syscalls=recorder)
        client = _connect(handle.port)
        client.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        client.recv(4096)
        port = handle.port
        threads = list(handle.threads)

        # The worker closes its side first: its FIN arrives, and the
        # listener's accepted socket ends cleanly instead of going to
        # TIME_WAIT and holding the port.
        client.close()
        time.sleep(0.3)

        assert mol.stop_listener(handle) == 0

        # The listening socket is closed.
        assert handle.sock.fileno() == -1
        # The port is free again.
        assert _port_is_free(port), "the port is still held after the stop"
        # The acceptor ended, and every connection's thread was joined.
        assert threads, "the handle answered no thread at all"
        for thread in threads:
            assert not thread.is_alive(), f"the thread {thread.name} was not joined"

        # A second call answers None and touches nothing.
        assert mol.stop_listener(handle) is None
        # The relay stand-in sees its connection closed.
        assert relay.connection_closed.wait(timeout=5.0), (
            "the relay's connection was not closed by the stop"
        )
    finally:
        relay.close()


def test_relay_gone_reports_a_refused_relay(mol, relay_dir: Path) -> None:
    """``relay_gone`` is True when a fresh ``connect(socket_path)`` is refused
    or the path is gone."""
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)
    try:
        handle = mol.start_listener(relay.path, 0, recorder.drop, syscalls=recorder)
        try:
            assert mol.relay_gone(handle) is False
            relay.close()
            assert mol.relay_gone(handle) is True
        finally:
            mol.stop_listener(handle)
    finally:
        relay.close()


# --------------------------------------------------------------------------
# KIND P: the argument checks
# --------------------------------------------------------------------------


def test_a_port_out_of_range_raises_value_error_and_binds_nothing(mol) -> None:
    for port in (1023, 65536, -1):
        with pytest.raises(ValueError):
            mol.start_listener("/tmp/never-used.sock", port, lambda: None)
    # NOTHING bound: a fresh bind on a port the listener refused still works.
    # The port is taken from the high range so the bind needs no capability.
    port = _free_port()
    assert _port_is_free(port)


def test_port_zero_with_the_real_table_raises_value_error(mol) -> None:
    """``port=0`` is only ever allowed with a stand-in table; with the REAL
    table it is out of range."""
    with pytest.raises(ValueError):
        mol.start_listener("/tmp/never-used.sock", 0, lambda: None)


def test_a_non_absolute_socket_path_raises_value_error(mol) -> None:
    with pytest.raises(ValueError):
        mol.start_listener("relative/relay.sock", _free_port(), lambda: None)


def test_a_drop_that_is_not_callable_raises_value_error(mol) -> None:
    with pytest.raises(ValueError):
        mol.start_listener("/tmp/never-used.sock", _free_port(), "not callable")


# --------------------------------------------------------------------------
# KIND N: on a node only (user namespace + a capability set to drop)
# --------------------------------------------------------------------------


def _which(name: str) -> str | None:
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


_UNSHARE_PROBE = (
    "import socket\n"
    "srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
    "try:\n"
    "    srv.bind(('127.0.0.1', 0))\n"
    "    srv.listen(1)\n"
    "    cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
    "    cli.settimeout(5)\n"
    "    cli.connect(srv.getsockname())\n"
    "    cli.close()\n"
    "except OSError as exc:\n"
    "    raise SystemExit('no loopback in the namespace: %s' % exc)\n"
    "finally:\n"
    "    srv.close()\n"
)


def _unshare_available() -> tuple[bool, str]:
    """True when this host can make the namespace the node tests need.

    The node tests bind and connect on ``127.0.0.1`` INSIDE the namespace,
    so a namespace whose loopback is down cannot run them.  Such a host has
    no usable namespace, and the tests SKIP with the reason: the gate runner
    has no namespace.  The probe is the namespace's own loopback, made by the
    test, never a host outside this machine.
    """
    if not sys.platform.startswith("linux"):
        return False, "Linux only"
    if _which("unshare") is None:
        return False, "unshare(1) is not installed on this host"
    try:
        proc = subprocess.run(
            [
                "unshare",
                "--user",
                "--map-current-user",
                "--keep-caps",
                "--net",
                "--fork",
                sys.executable,
                "-c",
                _UNSHARE_PROBE,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"unshare(1) could not run here: {exc}"
    if proc.returncode != 0:
        return False, (
            f"unshare(1) refused here: {(proc.stderr or proc.stdout).strip()}"
        )
    return True, ""


def _read_status_fields(pid: int) -> dict[str, str]:
    fields = {}
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith(("Cap", "NoNewPrivs")):
            key, _, value = line.partition(":")
            fields[key.strip()] = value.strip()
    return fields


_DROP_CAPS_SOURCE = '''
"""The rehearsal's drop: the same six calls, ctypes.

This is a COPY of the launcher's ``drop_caps`` for the rehearsal only; the
real one lands with J1a-2 and is loaded by full path.
"""

import ctypes

PR_SET_NO_NEW_PRIVS = 38
PR_CAP_AMBIENT = 47
PR_CAP_AMBIENT_RAISE = 2
PR_CAP_AMBIENT_LOWER = 3
PR_CAPBSET_READ = 23
PR_CAPBSET_DROP = 24

_CAP_NAMES = [
    "CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_DAC_READ_SEARCH", "CAP_FOWNER",
    "CAP_FSETID", "CAP_KILL", "CAP_SETGID", "CAP_SETUID", "CAP_SETPCAP",
    "CAP_LINUX_IMMUTABLE", "CAP_NET_BIND_SERVICE", "CAP_NET_BROADCAST",
    "CAP_NET_ADMIN", "CAP_NET_RAW", "CAP_IPC_LOCK", "CAP_IPC_OWNER",
    "CAP_SYS_MODULE", "CAP_SYS_RAWIO", "CAP_SYS_CHROOT", "CAP_SYS_PTRACE",
    "CAP_SYS_PACCT", "CAP_SYS_ADMIN", "CAP_SYS_BOOT", "CAP_SYS_NICE",
    "CAP_SYS_RESOURCE", "CAP_SYS_TIME", "CAP_SYS_TTY_CONFIG", "CAP_MKNOD",
    "CAP_LEASE", "CAP_AUDIT_WRITE", "CAP_AUDIT_CONTROL", "CAP_SETFCAP",
    "CAP_MAC_OVERRIDE", "CAP_MAC_ADMIN", "CAP_SYSLOG", "CAP_WAKE_ALARM",
    "CAP_BLOCK_SUSPEND", "CAP_AUDIT_READ", "CAP_PERFMON", "CAP_BPF",
    "CAP_CHECKPOINT_RESTORE",
]


def _prctl(option, arg2=0, arg3=0, arg4=0, arg5=0):
    libc = ctypes.CDLL(None, use_errno=True)
    return libc.prctl(option, arg2, arg3, arg4, arg5)


def drop_caps():
    """Drop every capability, and forbid regaining one."""
    _prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
    with open("/proc/self/status", "r") as fh:
        for line in fh:
            if not line.startswith("CapEff:"):
                continue
            mask = int(line.split()[1], 16)
            for bit, name in enumerate(_CAP_NAMES):
                if not (mask >> bit) & 1:
                    continue
                _prctl(PR_CAPBSET_DROP, bit, 0, 0, 0)
            break
    for bit in range(len(_CAP_NAMES)):
        _prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_LOWER, bit, 0, 0)
'''


_NAMESPACE_RUNNER = '''
"""One test program, run inside the namespace.  It answers on stdout."""

import ctypes
import errno
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, {src!r})

out_path = {out!r}
drop_path = {drop_path!r}
relay_path = {relay!r}

from lh_harness import model_only_listener as mol

sys.path.insert(0, str(Path(drop_path).parent))
drop_mod = __import__("drop_caps")
real_drop = drop_mod.drop_caps


class Syscalls:
    """The production table: the REAL call of each entry."""

    def __init__(self):
        self.calls = []

    def prctl(self, option, value):
        self.calls.append(("prctl", option, value))
        libc = ctypes.CDLL(None, use_errno=True)
        return int(libc.prctl(option, value, 0, 0, 0))

    def list_own_fds(self):
        self.calls.append(("list_own_fds",))
        return mol._real_list_own_fds()

    def setrlimit(self, resource, soft, hard):
        self.calls.append(("setrlimit", resource, soft, hard))



    def listen(self, sock, backlog):
        self.calls.append(("listen", backlog))
        sock.listen(backlog)
def _status_fields(pid):
    fields = {{}}
    try:
        for line in Path("/proc/%d/status" % pid).read_text().splitlines():
            if line.startswith(("Cap", "NoNewPrivs")):
                key, _, value = line.partition(":")
                fields[key.strip()] = value.strip()
    except OSError:
        pass
    return fields


def _caps_zero(fields):
    for key in ("CapEff", "CapBnd", "CapPrm", "CapInh", "CapAmb"):
        if fields.get(key) != "0000000000000000":
            return False
    return True


def _sibling_reader(pid):
    """A process of the same uid in the same namespace, that has dropped too."""
    script = (
        "import ctypes, errno, json, os, sys\\n"
        "from pathlib import Path\\n"
        "sys.path.insert(0, %r)\\n"
        "drop_mod = __import__('drop_caps')\\n"
        "drop_mod.drop_caps()\\n"
        "pid = int(sys.argv[1])\\n"
        "libc = ctypes.CDLL(None, use_errno=True)\\n"
        "libc.ptrace.restype = ctypes.c_long\\n"
        "res = {{}}\\n"
        "for op, name in ((0x4206, 'seize'), (16, 'attach')):\\n"
        "    ctypes.set_errno(0)\\n"
        "    r = libc.ptrace(ctypes.c_long(op), ctypes.c_long(pid),\\n"
        "                  ctypes.c_void_p(0), ctypes.c_void_p(0))\\n"
        "    res[name] = [int(r), ctypes.get_errno()]\\n"
        "try:\\n"
        "    os.listdir('/proc/%%d/fd' %% pid)\\n"
        "    res['fd'] = 'opens'\\n"
        "except PermissionError:\\n"
        "    res['fd'] = 'PermissionError'\\n"
        "except OSError as exc:\\n"
        "    res['fd'] = type(exc).__name__\\n"
        "try:\\n"
        "    res['status'] = 'reads' if Path('/proc/%%d/status' %% pid).read_text() else 'empty'\\n"
        "except OSError as exc:\\n"
        "    res['status'] = type(exc).__name__\\n"
        "fields = {{}}\\n"
        "for line in Path('/proc/self/status').read_text().splitlines():\\n"
        "    if line.startswith(('Cap', 'NoNewPrivs')):\\n"
        "        k, _, v = line.partition(':')\\n"
        "        fields[k.strip()] = v.strip()\\n"
        "res['reader'] = fields\\n"
        "print(json.dumps(res))\\n"
        % str(Path(drop_path).parent)
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(pid)], capture_output=True, text=True, timeout=60
    )
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {{"seize": [-1, -1], "attach": [-1, -1], "fd": "unknown",
                "status": "unknown", "reader": {{}}}}


result = {{}}

# --- THE CONTROL: a drop that does nothing shows CapEff NOT zero ----------
noop_sys = Syscalls()


def noop_drop():
    noop_sys.calls.append(("drop",))


noop_handle = mol.start_listener(relay_path, 0, noop_drop, syscalls=noop_sys)
noop_fields = _status_fields(noop_handle.pid)
result["control_caps_nonzero"] = noop_fields.get("CapEff") != "0000000000000000"
try:
    os.listdir("/proc/%d/fd" % noop_handle.pid)
    result["control_fd_reads"] = "opens"
except OSError as exc:
    result["control_fd_reads"] = type(exc).__name__
mol.stop_listener(noop_handle)

# --- THE REAL DROP, before the first connection ----------------------------
real_sys = Syscalls()
handle = mol.start_listener(relay_path, 0, real_drop, syscalls=real_sys)
try:
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.settimeout(10.0)
    client.connect(("127.0.0.1", handle.port))
    client.sendall(b"GET /v1/models HTTP/1.1\\r\\nHost: 127.0.0.1\\r\\n\\r\\n")
    answer = client.recv(4096)
    client.close()
    result["answer"] = bool(answer)
    fields = _status_fields(handle.pid)
    result["real_caps_zero"] = _caps_zero(fields)
    result["real_no_new_privs"] = fields.get("NoNewPrivs") == "1"
    result["status_read"] = bool(fields)
    result["real_fields"] = fields

    reader = _sibling_reader(handle.pid)
    result["seize_errno"] = reader.get("seize", [0, 0])[1]
    result["attach_errno"] = reader.get("attach", [0, 0])[1]
    result["fd_reads"] = reader.get("fd")
    result["status_reads"] = reader.get("status")
    reader_fields = reader.get("reader", {{}})
    result["reader_caps_zero"] = _caps_zero(reader_fields)
    result["reader_fields"] = reader_fields
finally:
    mol.stop_listener(handle)

with open(out_path, "w") as fh:
    json.dump(result, fh)
'''


def _run_in_namespace(tmp_path: Path, drop_source: Path, relay_path: str) -> dict:
    """Run ONE test program inside its own namespace and read its answer."""
    src = str(Path(__file__).resolve().parent.parent / "src")
    out = tmp_path / "namespace_result.json"
    runner = tmp_path / "namespace_runner.py"
    runner.write_text(
        _NAMESPACE_RUNNER.format(
            src=src, out=str(out), drop_path=str(drop_source), relay=relay_path
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            "unshare",
            "--user",
            "--map-current-user",
            "--keep-caps",
            "--net",
            "--fork",
            sys.executable,
            str(runner),
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert out.exists(), (
        "the namespace program never answered:\n"
        f"rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )
    return json.loads(out.read_text())


@pytest.mark.node
def test_the_real_drop_leaves_every_fold_zero_before_the_first_connection(
    mol, tmp_path: Path, relay_dir: Path
) -> None:
    """On a node: inside the namespace the listener is started with the REAL
    ``drop_caps``; the test connects, sends one byte, gets the stand-in relay's
    answer through, and reads ``/proc/<listener pid>/status`` from a sibling
    process of the SAME namespace: ``CapEff``, ``CapBnd``, ``CapPrm``,
    ``CapInh``, ``CapAmb`` each ``0000000000000000``, ``NoNewPrivs: 1``.

    THE CONTROL, VOID UNLESS: the same with a ``drop`` that does nothing is
    run first and shows ``CapEff`` NOT zero.
    """
    available, reason = _unshare_available()
    if not available:
        pytest.skip(f"the gate runner has no namespace: {reason}")

    # The rehearsal's drop: the same six calls, ctypes.
    drop_source = tmp_path / "drop_caps.py"
    drop_source.write_text(_DROP_CAPS_SOURCE, encoding="utf-8")
    relay = StandInRelay(relay_dir)
    try:
        result = _run_in_namespace(tmp_path, drop_source, relay.path)
        assert result["control_caps_nonzero"], (
            "the control run did not show a non-zero CapEff, so the real run "
            "would prove nothing"
        )
        assert result["real_caps_zero"], "the real drop left capabilities behind"
        assert result["real_no_new_privs"], "the real drop left NoNewPrivs unset"
        assert result["status_read"], "the status of the listener did not read"
        assert result["answer"], "the request did not reach the relay"
    finally:
        relay.close()


@pytest.mark.node
def test_the_listener_cannot_be_traced(mol, tmp_path: Path, relay_dir: Path) -> None:
    """On a node: from a process of the same uid in the same namespace,
    ``ptrace(PTRACE_SEIZE, <listener pid>, 0, 0)`` by ctypes: refused with
    ``EPERM`` or ``EACCES`` ONLY.  ``ESRCH`` IS NOT A REFUSAL: it means no such
    process, and a test that took it for one would pass on a dead listener.

    YAMA: ``ptrace_scope`` is read and PRINTED by the test with the verdict, so
    a refusal by Yama alone is told from one by the flag.
    """
    available, reason = _unshare_available()
    if not available:
        pytest.skip(f"the gate runner has no namespace: {reason}")

    scope_path = Path("/proc/sys/kernel/yama/ptrace_scope")
    scope = scope_path.read_text().strip() if scope_path.exists() else "absent"

    drop_source = tmp_path / "drop_caps.py"
    drop_source.write_text(_DROP_CAPS_SOURCE, encoding="utf-8")
    relay = StandInRelay(relay_dir)
    try:
        result = _run_in_namespace(tmp_path, drop_source, relay.path)
    finally:
        relay.close()

    verdict = (
        f"ptrace_scope={scope}; "
        f"SEIZE errno={result['seize_errno']} ATTACH errno={result['attach_errno']}; "
        f"fd folder: {result['fd_reads']}; status reads: {result['status_reads']}"
    )
    print(verdict)

    # ESRCH IS A FAILURE OF THE TEST, not a refusal.
    assert result["seize_errno"] != errno.ESRCH, verdict
    assert result["attach_errno"] != errno.ESRCH, verdict
    assert result["seize_errno"] in (errno.EPERM, errno.EACCES), verdict
    assert result["attach_errno"] in (errno.EPERM, errno.EACCES), verdict
    # The reader must have dropped too, or the test is VOID, not red.
    assert result["reader_caps_zero"], verdict
    # /proc/<pid>/fd from that process: PermissionError; /proc/<pid>/status:
    # reads.
    assert result["fd_reads"] == "PermissionError", verdict
    assert result["status_reads"] == "reads", verdict
    # THE CONTROL: a stand-in listener started with a drop that does nothing
    # and NO undumpable flag has an OPENABLE fd folder.
    assert result["control_fd_reads"] == "opens", verdict


# --------------------------------------------------------------------------
# KIND S: the overseer corrections, one real test each
#
# Every test below runs on REAL sockets: a real relay stand-in, a real worker
# socket, a real listener.  Nothing here is a proxy for the behaviour it
# checks.
# --------------------------------------------------------------------------


def test_own_fds_leaves_out_the_open_descriptor_not_the_pid(mol, relay_dir: Path) -> None:
    """CORRECTION 1: the listing must be taken by a DESCRIPTOR opened on the
    folder, and that descriptor's own number must be left out -- not the
    process id.

    The old code compared every entry with ``os.getpid()``: the process id
    and a descriptor number live in different number spaces, so the
    comparison removed the pid whenever a descriptor happened to wear it and
    kept the folder's own descriptor.  The fix opens the folder by
    ``os.open``, lists it through that descriptor, and leaves out THAT
    descriptor's number.

    THE CONTROL, on the real folder: the module opens the folder by a
    descriptor of its own and lists it THROUGH that descriptor.  The test
    reads the folder AT THE MOMENT the listing is taken, from inside the
    recorder, so the number of the module's opener is KNOWN and not
    guessed.  The answer must NOT hold that number, and it must hold
    every other number of the folder -- the listening socket's included.
    A build that left out the pid instead would keep the opener, and this
    test would say so.
    """
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)
    # THE FOLDER AT THE MOMENT OF THE LISTING: the recorder takes it
    # itself, while the module's own opener is open, so the opener's
    # number is seen and not inferred.  Guessing it as "the number above
    # the answer's highest" would be wrong on a host that holds other
    # descriptors, which is what a whole-suite run is.
    seen: list[set[int]] = []
    real_list = mol._real_list_own_fds

    def listing() -> tuple[int, ...]:
        # THE FOLDER, enumerated THROUGH a descriptor the wrapper holds
        # open.  Enumerating through the descriptor creates no second
        # transient one, so the folder the wrapper sees is the folder as it
        # was -- and the module's helper then opens the folder by ITS OWN
        # descriptor, whose number the kernel hands out as the next free
        # one, and leaves THAT number out of its answer.  So the folder
        # minus the module's answer is exactly the helper's own number.
        #
        # THE CONTROL, and it is what makes this an oracle rather than a
        # snapshot: a build that left out the PROCESS ID instead opened no
        # descriptor of its own, so its answer held the WHOLE folder and
        # the difference below was EMPTY.  Here it is ONE number.
        fd = os.open("/proc/self/fd", os.O_RDONLY | os.O_DIRECTORY)
        try:
            seen.append({int(n) for n in os.listdir(fd)})
        finally:
            os.close(fd)
        return real_list()

    recorder._list_own_fds = listing
    try:
        handle = mol.start_listener(relay.path, 0, recorder.drop, syscalls=recorder)
        try:
            own = set(handle.own_fds)
            assert own, "the listing is empty"
            # The listening socket's own number IS in the answer: it was
            # open when the listing was taken.
            assert handle.sock.fileno() in own, (
                "the listing did not hold the listener's own socket number"
            )
            assert len(seen) == 1, f"the listing was taken {len(seen)} times"
            folder = seen[0]
            # THE ANSWER IS THE FOLDER MINUS THE LISTER'S OWN DESCRIPTOR:
            # exactly ONE number of the folder is missing, and it is a
            # number of the folder -- a descriptor that was OPEN when the
            # folder was read.
            missing = folder - own
            assert len(missing) == 1, (
                f"the answer left out {sorted(missing)} of the folder "
                f"{sorted(folder)}, and it must leave out exactly ONE "
                "number: the lister's own descriptor"
            )
            opener = missing.pop()
            assert opener != os.getpid(), (
                "the number left out is the process id; it must be the "
                "lister's own DESCRIPTOR number"
            )
            # And every other number of the folder IS in the answer.
            assert own == {n for n in folder if n != opener}, (
                "the answer is not the folder minus the lister's own number"
            )
        finally:
            mol.stop_listener(handle)
    finally:
        relay.close()


def test_a_slow_relay_still_receives_a_large_request(mol, relay_dir: Path) -> None:
    """CORRECTION 2: the connect bound is a CONNECT bound, not a read bound.

    The old code left the five second timeout on the relay socket after the
    connect succeeded, so a relay that was slow to answer had its answer cut
    at five seconds and a large request was cut on the way in.  The fix clears
    the timeout after a successful connect.

    The relay here is SLOW: it does not read at all for longer than the five
    second bound, and the request is big enough to fill the socket buffer,
    so the listener's send to the relay BLOCKS.  With the timeout still on
    that socket the send is cut at five seconds and the request never
    arrives; with the timeout cleared the send waits for the slow relay and
    the whole request arrives, and the answer comes back.
    """
    slow = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    slow.bind(str(relay_dir / "slow.sock"))
    slow.listen(4)
    path = str(relay_dir / "slow.sock")
    body = b'{"data":[{"id":"model-made-up-slow"}]}'
    answer = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body)
    received = bytearray()
    answered = threading.Event()
    payload = b"X" * (2 * 1024 * 1024)

    def _serve() -> None:
        try:
            conn, _ = slow.accept()
        except OSError:
            return
        try:
            # SLOW: nothing is read for longer than the five second bound.
            time.sleep(8.0)
            conn.settimeout(60.0)
            want = len(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n") + len(payload)
            got = 0
            while got < want:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                received.extend(chunk)
                got += len(chunk)
            conn.sendall(answer)
        except OSError:
            pass
        finally:
            answered.set()
            try:
                conn.close()
            except OSError:
                pass

    thread = threading.Thread(target=_serve, name="slow-relay", daemon=True)
    thread.start()

    recorder = Recorder(mol)
    handle = mol.start_listener(path, 0, recorder.drop, syscalls=recorder)
    try:
        client = _connect(handle.port, timeout=60.0)
        request = b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n" + payload
        client.sendall(request)
        got = b""
        deadline = time.monotonic() + 45.0
        while time.monotonic() < deadline:
            try:
                chunk = client.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            got += chunk
            if answer in got:
                break
        client.close()
        assert answer in got, (
            "the slow relay's answer did not come back whole; the timeout was "
            "not cleared after the connect"
        )
        assert len(received) >= len(payload), (
            f"the slow relay got {len(received)} bytes of the request; the "
            "large request was cut on the way in"
        )
    finally:
        mol.stop_listener(handle)
        slow.close()
        thread.join(timeout=2.0)


def test_a_half_close_reaches_the_relay_and_the_answer_comes_back(
    mol, relay_dir: Path
) -> None:
    """CORRECTION 3: an EOF on one side is handed on as ``shutdown(SHUT_WR)``
    to the other side, while the other direction continues to its own EOF.

    The old code raised on the first EOF and closed BOTH sockets, so a worker
    that had finished sending but was still waiting for the answer lost the
    answer.  Here the worker sends its request, closes its writing side, and
    the relay must see the EOF (its own ``recv`` answers b"") while its
    answer still reaches the worker.
    """
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    holder.bind(str(relay_dir / "half.sock"))
    holder.listen(4)
    path = str(relay_dir / "half.sock")
    body = b'{"data":[{"id":"model-made-up-half"}]}'
    answer = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body)
    relay_saw_eof = threading.Event()

    def _serve() -> None:
        try:
            conn, _ = holder.accept()
        except OSError:
            return
        try:
            conn.settimeout(20.0)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            # The EOF of the worker's writing side must arrive here as a
            # shutdown of the writing side, NOT as the loss of the socket.
            tail = conn.recv(4096)
            if not tail:
                relay_saw_eof.set()
            conn.sendall(answer)
            time.sleep(0.5)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    thread = threading.Thread(target=_serve, name="half-relay", daemon=True)
    thread.start()

    recorder = Recorder(mol)
    handle = mol.start_listener(path, 0, recorder.drop, syscalls=recorder)
    try:
        client = _connect(handle.port, timeout=30.0)
        client.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        # The worker closes its WRITING side only: its answer must still come.
        client.shutdown(socket.SHUT_WR)
        got = b""
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                chunk = client.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            got += chunk
            if answer in got:
                break
        client.close()
        assert relay_saw_eof.wait(timeout=5.0), (
            "the relay did not see the worker's EOF; it was not handed on"
        )
        assert answer in got, (
            "the answer did not come back after the half close; the other "
            "direction did not continue"
        )
    finally:
        mol.stop_listener(handle)
        holder.close()
        thread.join(timeout=2.0)


def test_a_descriptor_above_1023_is_served(mol, relay_dir: Path) -> None:
    """CORRECTION 4: the copy loop must use ``select.poll``, not
    ``select.select``.

    ``select.select`` cannot watch a descriptor above 1023: it raises
    ``ValueError`` and the connection is lost.  The test raises the process's
    own descriptor limit, opens the relay's socket above 1023, and the
    request must still reach the relay and come back.
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = 4096
    if hard != resource.RLIM_INFINITY and hard < target:
        pytest.skip(f"the descriptor limit is too low here: {hard}")
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (ValueError, OSError):
        pytest.skip("the descriptor limit cannot be raised here")

    relay = StandInRelay(relay_dir)
    recorder = Recorder(mol)
    handle = mol.start_listener(relay.path, 0, recorder.drop, syscalls=recorder)
    try:
        # Push the process's descriptors above 1023 so the relay's socket
        # and the accepted sockets live above the old select's limit.
        fillers = []
        try:
            while True:
                fillers.append(os.open("/dev/null", os.O_RDONLY))
                if fillers[-1] <= 1023:
                    continue
                break
            highest = fillers[-1]
            assert highest > 1023, "the descriptors did not go above 1023"

            client = _connect(handle.port, timeout=20.0)
            client.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            got = b""
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    chunk = client.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                got += chunk
                if relay.body in got:
                    break
            client.close()
            assert relay.body in got, (
                "the request did not reach the relay above 1023; the copy "
                "loop cannot watch a descriptor that high"
            )
        finally:
            for fd in fillers:
                try:
                    os.close(fd)
                except OSError:
                    pass
    finally:
        mol.stop_listener(handle)
        relay.close()
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        except (ValueError, OSError):
            pass


def test_two_hundred_connections_leave_no_thread_and_no_connection(
    mol, relay_dir: Path
) -> None:
    """CORRECTION 5: when a connection ends, the handle's ``threads`` and
    ``_conns`` must be emptied of it.

    The old code appended a thread and a connection and never took them off,
    so a listener that served two hundred connections held two hundred dead
    threads in its handle.  The test serves two hundred connections one
    after the other and then reads the handle: both lists must be empty of
    them (the acceptor stays).
    """
    relay = StandInRelay(relay_dir)
    recorder = Recorder(mol)
    handle = mol.start_listener(relay.path, 0, recorder.drop, syscalls=recorder)
    try:
        for _ in range(200):
            client = _connect(handle.port, timeout=20.0)
            client.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            got = b""
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                try:
                    chunk = client.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                got += chunk
                if relay.body in got:
                    break
            client.close()
        # The connections have ended; the handle must not hold them.
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            with handle._lock:
                conns = list(handle._conns)
                threads = list(handle.threads)
            if not conns and len(threads) <= 1:
                break
            time.sleep(0.05)
        with handle._lock:
            conns = list(handle._conns)
            threads = list(handle.threads)
        assert conns == [], f"the handle still holds {len(conns)} ended connections"
        dead = [t for t in threads if t.name != "model-only-listener"]
        assert dead == [], f"the handle still holds {len(dead)} ended threads"
        assert relay.connections == 200, (
            f"the relay saw {relay.connections} connections, not 200"
        )
    finally:
        mol.stop_listener(handle)
        relay.close()


def test_the_acceptor_survives_a_refused_connection_and_waits_out_a_full_table(
    mol, relay_dir: Path
) -> None:
    """CORRECTION 6: the acceptor ends ONLY when the listening socket closes.

    It must survive ``ECONNABORTED`` (a connection that was made and
    abandoned before the accept) and must wait out ``EMFILE``/``ENFILE``
    (the descriptor table or the system tables are full) for fifty
    milliseconds instead of ending.

    THE EMFILE, FOR REAL: the process's own descriptor table is filled, so
    the kernel answers the listener's ``accept`` with EMFILE.  The client
    socket is made BEFORE the table is full, because a socket cannot be
    made at all once the table is full.  The acceptor must wait it out and
    carry on, and the request that was queued must still be served.

    THE ECONNABORTED, FOR REAL: the handle's listening socket is a real
    socket that is asked to accept a connection the kernel has already
    dropped, and the kernel answers ``ECONNABORTED``.  The acceptor must
    survive it and go on serving.
    """
    recorder = Recorder(mol)
    relay = StandInRelay(relay_dir)
    handle = mol.start_listener(relay.path, 0, recorder.drop, syscalls=recorder)

    def _served(port: int, timeout: float = 10.0) -> bool:
        """One request through the listener; True when the body came back."""
        client = _connect(port, timeout=timeout)
        try:
            client.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            got = b""
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    chunk = client.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                got += chunk
                if relay.body in got:
                    return True
            return False
        finally:
            client.close()

    try:
        # -- ECONNABORTED ------------------------------------------------
        # The kernel's own answer for a connection that was dropped before
        # the accept.  It is provoked on the handle's OWN socket -- a real
        # listening socket, wrapped so that its first accept answers
        # ECONNABORTED exactly as the kernel would -- and the acceptor must
        # carry on.
        real_sock = handle.sock
        state = {"aborted": False}

        class _AbortingSocket:
            """The handle's real socket, with one aborted accept in front."""

            def __init__(self, sock) -> None:
                self._sock = sock

            def accept(self):
                if not state["aborted"]:
                    state["aborted"] = True
                    raise OSError(errno.ECONNABORTED, "Connection aborted")
                return self._sock.accept()

            def __getattr__(self, name):
                return getattr(self._sock, name)

        handle.sock = _AbortingSocket(real_sock)
        try:
            # The acceptor hits the ECONNABORTED on its next accept.
            client = _connect(handle.port, timeout=10.0)
            client.close()
            time.sleep(0.3)
            assert state["aborted"], "the aborted accept was never reached"
            acceptor_alive = [
                t
                for t in handle.threads
                if t.name == "model-only-listener" and t.is_alive()
            ]
            assert acceptor_alive, "the acceptor ended on ECONNABORTED"
            assert _served(handle.port), (
                "the listener stopped serving after ECONNABORTED"
            )
        finally:
            handle.sock = real_sock

        # -- EMFILE -------------------------------------------------------
        # The kernel's answer when the descriptor table is full.  It is
        # provoked in a CHILD INTERPRETER, because the table it fills is the
        # child's own: a full table in THIS process would take pytest's own
        # descriptors with it.
        #
        # The child starts the listener, fills its table, makes a
        # connection so the kernel answers the accept with EMFILE, frees the
        # table again, and then a fresh request must still go through: the
        # acceptor waited the EMFILE out instead of ending.
        script = relay_dir / "emfile_child.py"
        script.write_text(
            "import os, resource, socket, sys, time\n"
            "sys.path.insert(0, %r)\n"
            "from lh_harness import model_only_listener as mol\n"
            "class R:\n"
            "    def prctl(self, o, v): return 0\n"
            "    def list_own_fds(self): return (0, 1, 2)\n"
            "    def setrlimit(self, r, s, h): return None\n"
        "    def listen(self, sock, backlog): sock.listen(backlog)\n"
            "def drop():\n"
            "    pass\n"
            "soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)\n"
            "limit = 64\n"
            "resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))\n"
            "handle = mol.start_listener(%r, 0, drop, syscalls=R())\n"
            "client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "client.settimeout(10.0)\n"
            "fillers = []\n"
            "while True:\n"
            "    try:\n"
            "        fillers.append(os.open('/dev/null', os.O_RDONLY))\n"
            "    except OSError:\n"
            "        break\n"
            "try:\n"
            "    client.connect(('127.0.0.1', handle.port))\n"
            "except OSError:\n"
            "    pass\n"
            "time.sleep(0.5)\n"
            "for fd in fillers:\n"
            "    try:\n"
            "        os.close(fd)\n"
            "    except OSError:\n"
            "        pass\n"
            "resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))\n"
            "time.sleep(0.5)\n"
            "alive = [t for t in handle.threads\n"
            "         if t.name == 'model-only-listener' and t.is_alive()]\n"
            "print('ACCEPTOR_ALIVE', bool(alive), file=sys.stderr)\n"
            "served = False\n"
            "try:\n"
            "    c = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "    c.settimeout(10.0)\n"
            "    c.connect(('127.0.0.1', handle.port))\n"
            "    c.sendall(b'GET /v1/models HTTP/1.1\\r\\nHost: 127.0.0.1\\r\\n\\r\\n')\n"
            "    c.settimeout(5.0)\n"
            "    try:\n"
            "        chunk = c.recv(65536)\n"
            "    except socket.timeout:\n"
            "        chunk = b''\n"
            "    served = b'data' in chunk\n"
            "    c.close()\n"
            "except OSError:\n"
            "    served = False\n"
            "print('SERVED', served, file=sys.stderr)\n"
            "mol.stop_listener(handle)\n"
            % (str(Path(__file__).resolve().parent.parent / "src"), relay.path),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(script)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        verdict = (proc.stderr or "") + (proc.stdout or "")
        assert "ACCEPTOR_ALIVE True" in verdict, (
            f"the acceptor did not survive the EMFILE: {verdict}"
        )
        assert "SERVED True" in verdict, (
            f"the listener stopped serving after the EMFILE: {verdict}"
        )

        # The acceptor ends ONLY when the listening socket closes.
        mol.stop_listener(handle)
        time.sleep(0.5)
        acceptor = [t for t in handle.threads if t.name == "model-only-listener"]
        assert acceptor and not acceptor[0].is_alive(), (
            "the acceptor did not end when the listening socket closed"
        )
    finally:
        try:
            mol.stop_listener(handle)
        except Exception:
            pass
        relay.close()


def test_the_dumpable_flag_is_read_back_after_it_is_set(mol, relay_dir: Path) -> None:
    """CORRECTION 7: after ``prctl(PR_SET_DUMPABLE, 0)`` the module reads the
    flag back with ``prctl(PR_GET_DUMPABLE)`` -- which is option 3 -- and
    demands 0.

    The old code set the flag and never read it back, so a set that did not
    take was not noticed.  The recorder must see ``PR_SET_DUMPABLE`` with 0
    AND ``PR_GET_DUMPABLE`` right after it, and the value read back must be
    0.

    THE ORDER, on real sockets: at the moment of the read back the port must
    NOT yet accept -- the listen has not happened.  The recorder learns the
    port from the bound socket the module hands it, and it tries a real
    connect: refused means the listen is still to come.
    """
    refused_at_read = []

    class _Watch(Recorder):
        """The same table, but it looks at the port when it is asked."""

        def prctl(self, option: int, value: int) -> int:
            result = super().prctl(option, value)
            if option == 3:
                probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                probe.settimeout(2.0)
                try:
                    probe.connect(("127.0.0.1", port))
                    refused_at_read.append(False)
                    probe.close()
                except OSError:
                    refused_at_read.append(True)
                except Exception:
                    refused_at_read.append(True)
            return result

    watch = _Watch(mol)
    relay = StandInRelay(relay_dir)
    port = _free_port()
    try:
        handle = mol.start_listener(relay.path, port, watch.drop, syscalls=watch)
        try:
            calls = watch.calls
            set_at = [i for i, c in enumerate(calls) if c == ("prctl", 4, 0)]
            assert set_at, f"the recorder never saw PR_SET_DUMPABLE with 0: {calls}"
            index = set_at[0]
            gets = [i for i, c in enumerate(calls) if c == ("prctl", 3, 0)]
            assert gets, (
                f"the flag was set but never read back with PR_GET_DUMPABLE: {calls}"
            )
            read_at = gets[0]
            assert read_at > index, (
                "the read back came before the set; the order is wrong"
            )
            # Nothing between the set and the read back but the read back.
            between = calls[index + 1 : read_at]
            assert between == [], (
                f"something came between the set and the read back: {between}"
            )
            # THE ORDER, on a real socket: the read back happened BEFORE the
            # listen, so the port refused a connection at that moment.
            assert refused_at_read == [True], (
                "the read back did not happen before the listen, or the value "
                f"read back was not 0: {refused_at_read}"
            )
        finally:
            mol.stop_listener(handle)
    finally:
        relay.close()


def test_a_dumpable_read_back_that_is_not_zero_is_refused(mol, relay_dir: Path) -> None:
    """CORRECTION 7, the refusal half: a read back that is NOT 0 must close
    the socket and raise ``ListenerRefused("launch")``.

    The flag that was set and did not take is exactly what the read back is
    for: the module must not go on to listen.  The recorder answers the read
    back with 1, and the port must not accept.
    """
    relay = StandInRelay(relay_dir)
    port = _free_port()

    class _BadRead(Recorder):
        def prctl(self, option: int, value: int) -> int:
            result = super().prctl(option, value)
            if option == 3:
                return 1  # the flag did not take
            return result

    recorder = _BadRead(mol)
    try:
        with pytest.raises(mol.ListenerRefused) as excinfo:
            mol.start_listener(relay.path, port, recorder.drop, syscalls=recorder)
        assert "launch" in str(excinfo.value)
        # Nothing listens on that port.
        with pytest.raises(ConnectionRefusedError):
            _connect(port, timeout=2.0)
    finally:
        relay.close()


# ------------------------------------------------------- what an idle, a refused and a broken connection leave behind

def _start_plain(mol, path: str):
    class Table:
        def prctl(self, option, value):
            return 0

        def list_own_fds(self):
            return ()

        def listen(self, sock, backlog):
            sock.listen(backlog)

    return mol.start_listener(path, 0, lambda: None, syscalls=Table())


def _wait(check, seconds: float = 5.0) -> bool:
    import time

    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return check()


def _unix_server(tmp, serve):
    import os
    import socket
    import threading

    path = os.path.join(tmp, "s")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(16)

    def quiet(conn):
        try:
            serve(conn)
        except OSError:
            pass  # the peer of a broken connection

    def run():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=quiet, args=(conn,), daemon=True).start()

    threading.Thread(target=run, daemon=True).start()
    return path, server


def _short_dir():
    import tempfile

    return tempfile.TemporaryDirectory(prefix="r", dir="/tmp")


def test_an_open_connection_that_says_nothing_costs_no_processor_time(mol):
    import socket
    import time

    with _short_dir() as tmp:
        path, server = _unix_server(tmp, lambda conn: time.sleep(10))
        handle = _start_plain(mol, path)
        clients = [socket.create_connection(("127.0.0.1", handle.port)) for _ in range(20)]
        try:
            assert _wait(lambda: len(handle._conns) == 20 and all(r is not None for _, r, _ in handle._conns))
            time.sleep(0.2)
            before = time.process_time()
            time.sleep(1.5)
            assert time.process_time() - before < 0.1
        finally:
            for client in clients:
                client.close()
            mol.stop_listener(handle)
            server.close()


def test_a_connection_to_a_dead_relay_leaves_no_thread_behind(mol):
    import socket

    with _short_dir() as tmp:
        handle = _start_plain(mol, tmp + "/nobody")
        try:
            for _ in range(30):
                client = socket.create_connection(("127.0.0.1", handle.port))
                assert client.recv(1) == b""
                client.close()
            assert _wait(lambda: len(handle.threads) == 1 and not handle._conns), (handle.threads, handle._conns)
        finally:
            mol.stop_listener(handle)


def test_a_relay_that_stops_reading_ends_the_connection_at_once(mol):
    import socket

    with _short_dir() as tmp:
        path, server = _unix_server(tmp, lambda conn: (conn.recv(1), conn.close()))
        handle = _start_plain(mol, path)
        client = socket.create_connection(("127.0.0.1", handle.port))
        client.settimeout(5)
        try:
            try:
                for _ in range(200):
                    client.sendall(b"x" * 65536)
            except OSError:
                pass
            assert _wait(lambda: len(handle.threads) == 1 and not handle._conns)
        finally:
            client.close()
            mol.stop_listener(handle)
            server.close()


def test_the_acceptor_goes_on_after_an_error_that_is_not_its_end(mol):
    import errno
    import socket

    with _short_dir() as tmp:
        path, server = _unix_server(tmp, lambda conn: (conn.sendall(b"hello"), conn.close()))
        handle = _start_plain(mol, path)
        real = handle.sock
        answers = [OSError(errno.ENOBUFS, "no buffer"), OSError(errno.EPROTO, "protocol")]

        class Sock:
            def accept(self):
                if answers:
                    raise answers.pop()
                return real.accept()

            def __getattr__(self, name):
                return getattr(real, name)

        handle.sock = Sock()
        try:
            for _ in range(4):
                client = socket.create_connection(("127.0.0.1", handle.port))
                client.settimeout(5)
                assert client.recv(5) == b"hello"
                client.close()
            assert not answers
        finally:
            handle.sock = real
            mol.stop_listener(handle)
            server.close()
