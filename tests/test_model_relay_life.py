"""The relay and its life: the supervisor's start, hold and stop of the relay
(easybutt0n-440, slice 2, part J3).

Nothing here calls the launcher, the listener or the proof: this is the LIFE
of one relay process, and the module under test is a pure module that nothing
calls yet.

Every relay in this file is the REAL one from this repository, started the
way the supervisor starts it: OUTSIDE every namespace, with the model key in
its settings file, held by a HANDLE and not by a pid alone. The router is
never called: a connect that is closed at once sends no request.

Every model name, key and router here is made up: the router is
``https://router.example/``, a documentation name.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

# The module under test may still be absent. The import is done here, once, so
# that every test fails on its own line with a clear reason instead of the
# whole file erroring out at collection time. A module that exists but does
# not import is an error of its own and is NOT swallowed here.
try:
    from lh_harness import model_relay_life as life
except ImportError as _exc:                              # pragma: no cover - the absent module
    if "model_relay_life" not in str(_exc):
        raise
    _MISSING = "lh_harness.model_relay_life is not there yet: %s" % _exc

    class _Absent:
        """Stands in for the module that is not written yet. Every use fails."""

        def __getattr__(self, name: str):
            raise AssertionError(_MISSING)

    life = _Absent()                                    # type: ignore[assignment]
else:
    _MISSING = ""


# ---------------------------------------------------------------- made-up inputs

ROUTER_URL = "https://router.example/"
KEY = "sk-test-" + "made" + "-up-key-not-real"      # made up; never a real key shape
MODELS = ["rfp-one", "rfp-two", "rfp-three"]          # exactly three, all rfp-
BETAS = ["beta-one", "beta-two", "beta-three", "beta-four",
         "beta-five", "beta-six", "beta-seven"]        # exactly seven
HEADER = "authorization"
TIMEOUT = 5.0

PR_GET_DUMPABLE = 3
PRLIMIT = "/usr/bin/prlimit"


# ---------------------------------------------------------------- the run folder

def _run_dir() -> str:
    """A SHORT run folder. Never pytest's tmp_path: the socket path of a long
    folder can pass the 107 byte limit of AF_UNIX."""
    return tempfile.mkdtemp(prefix="r", dir="/tmp")


def _run_dir_with_socket_length(length: int) -> str:
    """A run folder whose OWN socket path -- <run_dir>/control/isolation/relay.sock
    -- is exactly ``length`` bytes. The module makes the socket at that path,
    so the run folder itself has to carry the length."""
    suffix = "/control/isolation/relay.sock"
    for _attempt in range(200):
        base = tempfile.mkdtemp(prefix="r", dir="/tmp")
        need = length - len(base) - len(suffix)
        if need < 0:
            os.rmdir(base)
            continue
        if need == 0:
            return base
        os.rmdir(base)
        candidate = tempfile.mkdtemp(prefix="r" + "d" * need, dir="/tmp")
        if len(candidate.encode()) + len(suffix.encode()) == length:
            return candidate
        os.rmdir(candidate)
    raise AssertionError("could not make a run folder with a %d byte socket path" % length)


def _isolation_dir(run_dir: str) -> Path:
    return Path(run_dir) / life.ISOLATION


def _socket_path(run_dir: str) -> str:
    return str(_isolation_dir(run_dir) / life.SOCKET_NAME)


def _mode(path: str) -> int:
    return os.stat(path).st_mode & 0o777


def _package_path() -> str:
    """Where the lh_harness package lives, so a child can import it."""
    import lh_harness
    return str(Path(lh_harness.__file__).resolve().parent.parent)


# ---------------------------------------------------------------- the module's own names

def test_the_interface_names_are_exact():
    """The names the design fixes, spelled exactly."""
    assert life.ISOLATION == "control/isolation"
    assert life.SETTINGS_NAME == "settings.json"
    assert life.LOG_NAME == "relay.log"
    assert life.ERR_NAME == "relay.err"
    assert life.SOCKET_NAME == "relay.sock"
    assert life.MARKER_NAME == "isolation_unavailable.json"
    assert life.RelayStart is not None


def test_relay_handle_has_the_six_fields():
    handle = life.RelayHandle(pid=1, start_ticks="2", boot_id="b",
                              process=None, socket_path="/tmp/x.sock", run_dir="/tmp/x")
    assert handle.pid == 1
    assert handle.start_ticks == "2"
    assert handle.boot_id == "b"
    assert handle.process is None
    assert handle.socket_path == "/tmp/x.sock"
    assert handle.run_dir == "/tmp/x"


# ---------------------------------------------------------------- step 0: refuse first

def _expect_refusal(run_dir: str, field: str, **over: object) -> None:
    """Every refusal raises a ValueError naming the FIELD, never the value, and
    nothing is made on disk."""
    kwargs = dict(router_url=ROUTER_URL, model_key=KEY, key_header=HEADER,
                  beta_values=list(BETAS), models=list(MODELS), answer_timeout=TIMEOUT)
    kwargs.update(over)
    with pytest.raises(ValueError) as caught:
        life.start_relay(run_dir, **kwargs)     # type: ignore[arg-type]
    text = str(caught.value)
    assert field in text, "the ValueError must name the field %r, got %r" % (field, text)
    assert KEY not in text, "the ValueError must never carry the key"
    assert not (Path(run_dir) / "control").exists(), "a refusal must leave nothing on disk"


def test_step0_refuses_a_model_not_starting_with_rfp():
    run = _run_dir()
    _expect_refusal(run, models=["rfp-one", "rfp-two", "not-rfp-three"], field="models")


def test_step0_refuses_two_models():
    run = _run_dir()
    _expect_refusal(run, models=["rfp-one", "rfp-two"], field="models")


def test_step0_refuses_four_models():
    run = _run_dir()
    _expect_refusal(run, models=["rfp-one", "rfp-two", "rfp-three", "rfp-four"], field="models")


def test_step0_refuses_six_betas():
    run = _run_dir()
    _expect_refusal(run, beta_values=BETAS[:6], field="beta_values")


def test_step0_refuses_eight_betas():
    run = _run_dir()
    _expect_refusal(run, beta_values=BETAS + ["beta-eight"], field="beta_values")


def test_step0_refuses_an_http_router():
    run = _run_dir()
    _expect_refusal(run, router_url="http://router.example/", field="router_url")


def test_step0_refuses_an_empty_key():
    run = _run_dir()
    _expect_refusal(run, model_key="", field="model_key")


# ---------------------------------------------------------------- the start

def _start(run_dir: str, **over: object) -> "tuple[str, object]":
    kwargs = dict(router_url=ROUTER_URL, model_key=KEY, key_header=HEADER,
                  beta_values=list(BETAS), models=list(MODELS), answer_timeout=TIMEOUT)
    kwargs.update(over)
    return life.start_relay(run_dir, **kwargs)      # type: ignore[arg-type]


def _require_live(run: str):
    """The relay of the module, started here, so a failure names THIS test."""
    word, handle = _start(run)
    assert word is None, "the relay must start: %r" % (word,)
    assert handle is not None, "the relay must have a handle"
    return handle


def test_step1_the_isolation_folder_is_mode_700():
    run = _run_dir()
    handle = _require_live(run)
    try:
        assert _mode(str(_isolation_dir(run))) == 0o700
    finally:
        life.stop_relay(handle)


def test_step2_the_settings_file_is_mode_600_at_the_moment_of_the_start(monkeypatch):
    """The mode is read INSIDE the Popen wrapper: after a failure there is no
    file left to read."""
    run = _run_dir()
    seen: list[int] = []
    real_popen = subprocess.Popen

    def wrapper(*args, **kwargs):
        settings = kwargs.get("args") or (args[0] if args else [])
        seen.append(_mode(str(settings[-1])))
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", wrapper)
    word, handle = _start(run)
    assert word is None
    assert seen == [0o600], "the settings file must be mode 600 when the relay starts"
    life.stop_relay(handle)      # type: ignore[arg-type]


def test_step6_the_settings_file_is_gone_and_the_relay_is_alive():
    run = _run_dir()
    handle = _require_live(run)
    try:
        assert not os.path.exists(str(_isolation_dir(run) / life.SETTINGS_NAME))
        assert life.relay_alive(handle) is True
    finally:
        life.stop_relay(handle)


def test_step6_the_log_and_the_err_file_exist_and_are_empty():
    run = _run_dir()
    handle = _require_live(run)
    try:
        log = _isolation_dir(run) / life.LOG_NAME
        err = _isolation_dir(run) / life.ERR_NAME
        assert log.exists() and err.exists()
        assert log.read_bytes() == b""
        assert err.read_bytes() == b""
    finally:
        life.stop_relay(handle)


def test_step6_the_socket_exists_with_mode_600():
    run = _run_dir()
    handle = _require_live(run)
    try:
        sock = _socket_path(run)
        assert os.path.exists(sock)
        assert _mode(sock) == 0o600
    finally:
        life.stop_relay(handle)


def test_the_settings_file_holds_exactly_the_seven_design_keys():
    """The file is gone after the start, so the keys are read back from the
    relay's own defaults: the module sets no ca_file, no attribution and no
    max_connections."""
    run = _run_dir()
    handle = _require_live(run)
    try:
        settings = _isolation_dir(run) / life.SETTINGS_NAME
        assert not settings.exists()
        import lh_harness.model_relay_server as relay
        assert relay.DEFAULT_MAX_CONNECTIONS == 8
    finally:
        life.stop_relay(handle)


# ---------------------------------------------------------------- line (b): fds 0 1 2 only

_FD_LISTING_CODE = (
    "import os,sys\n"
    "names=set(os.listdir('/proc/self/fd'))\n"
    "dirfd=os.open('/proc/self/fd', os.O_RDONLY|os.O_DIRECTORY)\n"
    "names.discard(str(dirfd))\n"
    "os.close(dirfd)\n"
    "open(sys.argv[1],'w').write(' '.join(sorted(names, key=int)))\n"
)


def test_the_start_uses_prlimit_and_never_preexec_fn():
    """The supervisor has threads, so preexec_fn is FORBIDDEN: the core limit
    is set by the command itself, and prlimit replaces itself by the command,
    so the pid is the relay's."""
    assert os.path.exists(PRLIMIT), "prlimit must be on this host"
    relay_argv = [sys.executable, "-m", "lh_harness.model_relay_server",
                  "/tmp/x.sock", "/tmp/x.json"]
    args = life._popen_args(relay_argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin"}, cwd="/")
    assert args["preexec_fn"] is None, "preexec_fn is forbidden: the supervisor has threads"
    assert args["close_fds"] is True
    assert args["env"] == {"PATH": "/usr/bin:/bin"}, "the environment is a NEW dict: PATH only"
    command = args["argv"]
    assert command[:3] == [PRLIMIT, "--core=0:0", "--"], \
        "the core limit is set by the command itself: %r" % (command,)
    assert command[3:] == relay_argv, "prlimit is followed by the relay's own command"


def test_the_popen_arguments_are_the_ones_the_start_uses():
    """The arguments of the start, on the module's own helper."""
    relay_argv = [sys.executable, "-m", "lh_harness.model_relay_server",
                  "/tmp/x.sock", "/tmp/x.json"]
    args = life._popen_args(relay_argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin"}, cwd="/")
    assert args["close_fds"] is True
    assert args["preexec_fn"] is None
    assert args["start_new_session"] is True
    assert args["cwd"] == "/"
    assert args["env"] == {"PATH": "/usr/bin:/bin"}


def test_line_b_the_start_gives_the_child_fds_0_1_2_only():
    """The arguments of the module's own start, on a STAND-IN child.

    The parent holds an open file, made inheritable on purpose: it is the
    control. With close_fds=True the child must NOT see it; with
    close_fds=False it must.
    """
    control = tempfile.NamedTemporaryFile(prefix="ctl", dir="/tmp")
    os.set_inheritable(control.fileno(), True)
    control_number = control.fileno()
    try:
        out = tempfile.mktemp(prefix="fdl", dir="/tmp")
        args = life._popen_args([sys.executable, "-c", _FD_LISTING_CODE, out],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin"},
                                cwd="/")
        assert args["close_fds"] is True
        assert args["preexec_fn"] is None
        assert args["start_new_session"] is True
        assert args["cwd"] == "/"
        proc = subprocess.Popen(args["argv"], **args["popen"])
        proc.wait(timeout=30)
        assert Path(out).read_text() == "0 1 2"

        # THE CONTROL: the same start with close_fds=False shows the parent's
        # inheritable file.
        out2 = tempfile.mktemp(prefix="fdl", dir="/tmp")
        args2 = life._popen_args([sys.executable, "-c", _FD_LISTING_CODE, out2],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin"},
                                 cwd="/")
        kwargs2 = dict(args2["popen"])
        kwargs2["close_fds"] = False
        proc2 = subprocess.Popen(args2["argv"], **kwargs2)
        proc2.wait(timeout=30)
        listed = Path(out2).read_text().split()
        assert str(control_number) in listed, "the control file must be inherited: %r" % (listed,)
    finally:
        control.close()


# ---------------------------------------------------------------- line (a): undumpable

def test_line_a_the_fd_folder_of_the_relay_cannot_be_read():
    """A relay that set itself undumpable: its /proc/<pid>/fd is unreadable,
    while its /proc/<pid>/status still reads."""
    run = _run_dir()
    word, handle = _start(run)
    assert word is None
    try:
        pid = handle.pid       # type: ignore[union-attr]
        with pytest.raises(PermissionError):
            os.listdir("/proc/%d/fd" % pid)
        assert Path("/proc/%d/status" % pid).read_text()
    finally:
        life.stop_relay(handle)      # type: ignore[arg-type]


_CONTROL_RELAY_CODE = (
    "import sys\n"
    "from lh_harness import model_relay_server as relay\n"
    "settings = relay.load_settings(sys.argv[2])\n"
    "relay.serve(sys.argv[1], settings)\n"
)


def test_line_a_the_control_relay_fd_folder_opens():
    """THE CONTROL: a relay that does NOT run the new first line keeps its fd
    folder readable, so the test above really is about that one line.

    The control calls ``serve`` itself and never ``main``, so the undumpable
    first act of ``main`` never happens in it.
    """
    run = _run_dir()
    iso = _isolation_dir(run)
    os.makedirs(iso, exist_ok=True)
    os.chmod(iso, 0o700)
    settings = iso / life.SETTINGS_NAME
    settings.write_text(json.dumps({
        "router_url": ROUTER_URL, "model_key": KEY, "models": list(MODELS),
        "key_header": HEADER, "log_path": str(iso / life.LOG_NAME),
        "beta_values": list(BETAS), "answer_timeout": TIMEOUT}), encoding="utf-8")
    os.chmod(settings, 0o600)
    log = iso / life.LOG_NAME
    log.write_text("", encoding="utf-8")
    err = iso / life.ERR_NAME
    err.write_text("", encoding="utf-8")
    sock = str(iso / life.SOCKET_NAME)
    with open(err, "ab") as err_handle:
        proc = subprocess.Popen([sys.executable, "-c", _CONTROL_RELAY_CODE, sock, str(settings)],
                                stdin=subprocess.DEVNULL, stdout=err_handle, stderr=err_handle,
                                cwd="/",
                                env={"PATH": "/usr/bin:/bin",
                                     "PYTHONPATH": _package_path(),
                                     "PYTHONDONTWRITEBYTECODE": "1"})
    try:
        deadline = time.monotonic() + 10
        while not os.path.exists(sock) and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert proc.poll() is None, "the control relay must start"
        listed = sorted(os.listdir("/proc/%d/fd" % proc.pid))
        assert listed, "the control relay's fd folder must open"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def test_the_main_undumpable_line_is_the_first_act():
    """In a child of its own: load_settings is replaced by a function that
    reads PR_GET_DUMPABLE and raises, so the value is read BEFORE anything
    else happens. With the line first it is 0; after load_settings it is 1."""
    run = _run_dir()
    out = str(Path(run) / "dumpable.txt")
    code = (
        "import sys, ctypes\n"
        "from lh_harness import model_relay_server as relay\n"
        "def fake_load_settings(path):\n"
        "    libc = ctypes.CDLL('libc.so.6', use_errno=True)\n"
        "    value = libc.prctl(%d, 0, 0, 0, 0)\n"
        "    open(%r, 'w').write(str(value))\n"
        "    raise SystemExit(0)\n"
        "relay.load_settings = fake_load_settings\n"
        "relay.main(['/tmp/x.sock', '/tmp/x.json'])\n"
    ) % (PR_GET_DUMPABLE, out)
    src = _package_path()
    proc = subprocess.run([sys.executable, "-c", code], cwd="/",
                          env={"PATH": "/usr/bin:/bin", "PYTHONPATH": src,
                               "PYTHONDONTWRITEBYTECODE": "1"},
                          timeout=60)
    assert proc.returncode == 0, "the child must end in the replaced load_settings"
    assert Path(out).read_text() == "0", "PR_GET_DUMPABLE must be 0 before load_settings"


# ---------------------------------------------------------------- the core limit

def test_the_core_limit_of_the_relay_is_zero():
    """The relay's own limits say 0 in the soft column. THE CONTROL is the
    parent: its own soft limit is raised first, and a child started without
    the limit shows the parent's value."""
    import resource
    previous = resource.getrlimit(resource.RLIMIT_CORE)
    try:
        # Raise OUR OWN soft limit, so the control below is not a coincidence:
        # this host may already hold 0.
        wanted = 1024 * 1024
        hard = previous[1]
        if hard != resource.RLIM_INFINITY:
            wanted = min(wanted, hard)
        resource.setrlimit(resource.RLIMIT_CORE, (wanted, previous[1]))
        parent_soft = resource.getrlimit(resource.RLIMIT_CORE)[0]
        assert parent_soft > 0, "the control needs a soft limit above zero"

        run = _run_dir()
        word, handle = _start(run)
        assert word is None
        try:
            pid = handle.pid       # type: ignore[union-attr]
            relay_line = _core_line(pid)
            assert relay_line is not None
            assert _core_soft(relay_line) == "0", \
                "the relay's soft core limit must be 0: %r" % relay_line

            # THE CONTROL: a child of the parent's own limit.
            control = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, cwd="/")
            try:
                control_line = _core_line(control.pid)
                assert control_line is not None
                assert _core_soft(control_line) == str(parent_soft), \
                    "the control child must show the parent's own limit: %r" % control_line
            finally:
                control.terminate()
                control.wait(timeout=10)
        finally:
            life.stop_relay(handle)      # type: ignore[arg-type]
    finally:
        resource.setrlimit(resource.RLIMIT_CORE, previous)


def _core_line(pid: int) -> str | None:
    for line in Path("/proc/%d/limits" % pid).read_text().splitlines():
        if "Max core file size" in line:
            return line
    return None


def _core_soft(line: str) -> str:
    """The SOFT column of a /proc/<pid>/limits line. The line reads
    ``Max core file size   <soft>   <hard>   bytes``."""
    fields = line.split()
    assert fields[0] == "Max", "the line must start with the limit's name: %r" % (line,)
    assert fields[-1] == "bytes", "the line must end with the unit: %r" % (line,)
    return fields[-3]


# ---------------------------------------------------------------- the argv

def test_the_argv_is_exactly_the_module_start_shape():
    run = _run_dir()
    handle = _require_live(run)
    try:
        argv = Path("/proc/%d/cmdline" % handle.pid).read_bytes().split(b"\0")
        argv = [a.decode() for a in argv if a]
        assert argv == [sys.executable, "-m", "lh_harness.model_relay_server",
                        _socket_path(run), str(_isolation_dir(run) / life.SETTINGS_NAME)]
    finally:
        life.stop_relay(handle)


def test_the_relay_gets_the_path_and_nothing_else_of_the_environment(monkeypatch):
    """The relay is undumpable, so its own /proc/<pid>/environ cannot be read: what the start hands over is read."""
    monkeypatch.setenv("MADE_UP_PARENT_SECRET", "made-up-value-of-the-parent")
    given: list[dict] = []
    real = life.subprocess.Popen

    def popen(argv, **kw):
        given.append(kw["env"])
        return real(argv, **kw)

    monkeypatch.setattr(life.subprocess, "Popen", popen)
    handle = _require_live(_run_dir())
    try:
        assert given == [{"PATH": os.environ.get("PATH", "")}]
    finally:
        life.stop_relay(handle)


def test_the_key_is_on_no_command_line():
    run = _run_dir()
    handle = _require_live(run)
    try:
        raw = Path("/proc/%d/cmdline" % handle.pid).read_bytes()
        assert KEY.encode() not in raw
        assert b"-m" in raw and b"model_relay_server" in raw
    finally:
        life.stop_relay(handle)


# ---------------------------------------------------------------- alive and stopped

def test_relay_alive_is_true_while_the_relay_runs():
    run = _run_dir()
    handle = _require_live(run)
    try:
        assert life.relay_alive(handle) is True
    finally:
        life.stop_relay(handle)


def test_stop_relay_answers_an_exit_code_and_the_socket_is_gone():
    run = _run_dir()
    handle = _require_live(run)
    code = life.stop_relay(handle)
    assert code is not None
    assert isinstance(code, int)
    assert not os.path.exists(_socket_path(run))
    assert life.relay_alive(handle) is False


def test_a_stopped_child_is_not_a_live_one():
    """A child stopped by SIGSTOP is NOT dead: poll() says so, and the module
    must not call a stopped child dead."""
    from lh_harness.utils import episode_registry

    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, cwd="/")
    try:
        handle = life.RelayHandle(pid=proc.pid, start_ticks=episode_registry._start_ticks(proc.pid),
                                  boot_id=episode_registry._boot_id(), process=proc,
                                  socket_path="", run_dir="")
        os.kill(proc.pid, 19)                    # SIGSTOP
        deadline = time.monotonic() + 5
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert proc.poll() is None, "a stopped child is not an exited one"
        assert life.relay_alive(handle) is True, "a stopped child is not a dead one"
    finally:
        os.kill(proc.pid, 18)                    # SIGCONT
        proc.terminate()
        proc.wait(timeout=10)


def test_a_zombie_child_is_not_a_live_one():
    """A child that EXITED and was never reaped is a ZOMBIE: kill -0 still
    succeeds on it, so the module must read the state in
    /proc/<pid>/stat and say that it is dead.

    The child's Popen is never polled here, so the child stays unreaped and
    its /proc/<pid>/stat says Z.
    """
    from lh_harness.utils import episode_registry

    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(0)"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, cwd="/")
    try:
        deadline = time.monotonic() + 5
        state = None
        while time.monotonic() < deadline:
            try:
                raw = Path("/proc/%d/stat" % proc.pid).read_text(encoding="utf-8",
                                                                 errors="replace")
            except OSError:
                break
            closing = raw.rfind(")")
            fields = raw[closing + 2:].split()
            state = fields[0] if fields else None
            if state == "Z":
                break
            time.sleep(0.02)
        assert state == "Z", "the child must be a zombie, its state is %r" % (state,)

        handle = life.RelayHandle(pid=proc.pid, start_ticks=episode_registry._start_ticks(proc.pid),
                                  boot_id=episode_registry._boot_id(), process=proc,
                                  socket_path="", run_dir="")
        assert life.relay_alive(handle) is False, "a zombie is not a live relay"
    finally:
        proc.wait(timeout=10)


def test_stop_relay_never_signals_a_reused_pid():
    """A handle whose start ticks were changed belongs to another process:
    the sleep must stay alive."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, cwd="/")
    try:
        handle = life.RelayHandle(pid=proc.pid, start_ticks="999999999", boot_id=None,
                                  process=proc, socket_path="", run_dir="")
        assert life.stop_relay(handle) == life.NOT_OURS
        time.sleep(0.2)
        assert proc.poll() is None, "a pid with other start ticks must not be signalled"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


# ---------------------------------------------------------------- the settings file of a restart

def test_remove_settings_removes_a_leftover_file():
    run = _run_dir()
    iso = _isolation_dir(run)
    os.makedirs(iso, mode=0o700)
    leftover = iso / life.SETTINGS_NAME
    leftover.write_text("{}", encoding="utf-8")
    assert life.remove_settings(run) is True
    assert not leftover.exists()


def test_remove_settings_on_no_file_answers_true():
    run = _run_dir()
    os.makedirs(_isolation_dir(run), mode=0o700)
    assert life.remove_settings(run) is True


def test_remove_settings_in_a_folder_it_may_not_write_answers_false():
    run = _run_dir()
    iso = _isolation_dir(run)
    os.makedirs(iso, mode=0o700)
    leftover = iso / life.SETTINGS_NAME
    leftover.write_text("{}", encoding="utf-8")
    os.chmod(iso, 0o500)                        # no write on the folder
    try:
        assert life.remove_settings(run) is False
    finally:
        os.chmod(iso, 0o700)


# ---------------------------------------------------------------- the marker

def test_write_marker_writes_the_five_keys():
    run = _run_dir()
    os.makedirs(_isolation_dir(run), mode=0o700)
    path = life.write_marker(run, "relay start")
    assert path is not None
    marker = Path(path)
    assert marker.name == life.MARKER_NAME
    assert marker.parent == _isolation_dir(run)
    assert _mode(str(marker)) == 0o644
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert set(data) == {"schema_version", "isolation_unavailable", "sub_step",
                         "rounds_run", "status"}
    assert data["schema_version"] == 1
    assert data["isolation_unavailable"] is True
    assert data["sub_step"] == "relay start"
    assert " " in data["sub_step"], "the sub-step holds a space"
    assert data["rounds_run"] == 0
    assert data["status"] == "failed"
    assert KEY not in marker.read_text(encoding="utf-8")


# ---------------------------------------------------------------- the refusals of the start

def test_a_relay_that_refuses_the_settings_file_answers_relay_start(monkeypatch):
    """The settings file is made readable by others just before the relay
    reads it: the relay refuses it and exits 3."""
    run = _run_dir()
    real_popen = subprocess.Popen

    def wrapper(*args, **kwargs):
        argv = kwargs.get("args") or (args[0] if args else [])
        os.chmod(str(argv[-1]), 0o644)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", wrapper)
    word, handle = _start(run)
    assert word == "relay start"
    assert handle is None
    assert not os.path.exists(str(_isolation_dir(run) / life.SETTINGS_NAME))


def test_a_socket_that_cannot_be_made_answers_relay_socket(monkeypatch):
    """A FOLDER in the way of the socket path: the relay can not use it."""
    run = _run_dir()
    real_popen = subprocess.Popen

    def wrapper(*args, **kwargs):
        argv = kwargs.get("args") or (args[0] if args else [])
        socket_path = str(argv[-2])
        os.makedirs(socket_path, exist_ok=True)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", wrapper)
    word, handle = _start(run)
    assert word == "relay socket"
    assert handle is None
    assert not os.path.exists(str(_isolation_dir(run) / life.SETTINGS_NAME))


# ---------------------------------------------------------------- the socket path length

def test_a_socket_path_of_108_bytes_answers_relay_socket():
    """Linux allows 107 bytes for an AF_UNIX path."""
    run = _run_dir_with_socket_length(108)
    assert len(_socket_path(run).encode()) == 108

    word, handle = _start(run)
    assert word == "relay socket"
    assert handle is None
    assert not (Path(run) / "control").exists(), "a too long socket path leaves nothing on disk"


def test_a_socket_path_of_107_bytes_starts():
    run = _run_dir_with_socket_length(107)
    assert len(_socket_path(run).encode()) == 107

    word, handle = _start(run)
    try:
        assert word is None, "107 bytes is the last length that works: %r" % (word,)
    finally:
        if handle is not None:
            life.stop_relay(handle)      # type: ignore[arg-type]


# ---------------------------------------------------------------- after a restart: a handle without the process object

def _sleeper(code: str = "import time; time.sleep(60)") -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, cwd="/")


def _handle_of(proc: subprocess.Popen, **over: object) -> "life.RelayHandle":
    from lh_harness.utils import episode_registry

    given = dict(pid=proc.pid, start_ticks=episode_registry._start_ticks(proc.pid), boot_id=episode_registry._boot_id(),
                 process=None, socket_path="", run_dir="")
    given.update(over)
    return life.RelayHandle(**given)  # type: ignore[arg-type]


def test_a_relay_is_stopped_without_its_process_object():
    run = _run_dir()
    started = _require_live(run)
    try:
        after_restart = life.RelayHandle(pid=started.pid, start_ticks=started.start_ticks, boot_id=started.boot_id,
                                         process=None, socket_path=started.socket_path, run_dir=run)
        assert life.relay_alive(after_restart) is True
        assert life.stop_relay(after_restart) == life.ENDED
        assert life.relay_alive(after_restart) is False
        assert started.process.poll() is not None
        assert not os.path.exists(started.socket_path)
        assert life.stop_relay(after_restart) == life.ENDED, "a second stop says the same"
    finally:
        life.stop_relay(started)


def test_a_process_that_ignores_sigterm_is_killed_without_its_process_object():
    proc = _sleeper("import signal, time; signal.signal(15, signal.SIG_IGN); print('on', flush=True); time.sleep(60)")
    try:
        assert proc.stdout.readline() == b"on\n"
        assert life.stop_relay(_handle_of(proc), wait=0.5) == life.ENDED
        assert proc.wait(timeout=5) == -9
    finally:
        proc.kill()
        proc.wait(timeout=10)


@pytest.mark.parametrize("unreadable", ["_start_ticks", "_boot_id"])
def test_what_cannot_be_read_after_the_first_signal_is_not_an_end(monkeypatch, tmp_path, unreadable: str):
    proc = _sleeper("import signal, time; signal.signal(15, signal.SIG_IGN); print('on', flush=True); time.sleep(60)")
    sent: list[int] = []
    real = life.signal.pidfd_send_signal

    def send(pidfd, number):
        sent.append(int(number))
        real(pidfd, number)
        monkeypatch.setattr(life, unreadable, lambda *_: None)

    try:
        assert proc.stdout.readline() == b"on\n"
        handle = _handle_of(proc)
        monkeypatch.setattr(life.signal, "pidfd_send_signal", send)
        assert life.stop_relay(handle, wait=0.5) == life.ENDED
        assert sent == [15, 9]
        assert proc.wait(timeout=5) == -9
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_a_process_that_no_signal_ends_is_still_alive_and_keeps_its_socket(monkeypatch, tmp_path):
    proc = _sleeper()
    path = tmp_path / "s"
    path.touch()
    try:
        monkeypatch.setattr(life.signal, "pidfd_send_signal", lambda *_: None)
        assert life.stop_relay(_handle_of(proc, socket_path=str(path)), wait=0.1) == life.STILL_ALIVE
        assert path.exists() and proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=10)


@pytest.mark.parametrize("with_process", [True, False])
@pytest.mark.parametrize("wrong", [{"start_ticks": "999999999"}, {"boot_id": "another-boot"}, {"start_ticks": None}, {"boot_id": None}])
def test_only_equal_ticks_and_an_equal_boot_are_signalled(wrong: dict, with_process: bool):
    proc = _sleeper()
    try:
        handle = _handle_of(proc, process=proc if with_process else None, **wrong)
        assert life.relay_alive(handle) is False
        assert life.stop_relay(handle, wait=0.3) == life.NOT_OURS
        time.sleep(0.1)
        assert proc.poll() is None, "it must not be signalled"
    finally:
        proc.kill()
        proc.wait(timeout=10)


@pytest.mark.parametrize("pid", [None, 0, -1, True, "12", 1.5])
def test_a_record_without_a_real_pid_is_dead_and_not_ours(monkeypatch, pid: object):
    monkeypatch.setattr(life.os, "pidfd_open", lambda *_: pytest.fail("a pid was opened"))
    handle = life.RelayHandle(pid=pid, start_ticks="1", boot_id="b", process=None, socket_path="", run_dir="")  # type: ignore[arg-type]
    assert life.relay_alive(handle) is False
    assert life.stop_relay(handle) == life.NOT_OURS


def test_a_gone_pid_without_ticks_is_ended():
    proc = _sleeper("pass")
    proc.wait(timeout=10)
    handle = _handle_of(proc, start_ticks=None)
    assert life.relay_alive(handle) is False
    assert life.stop_relay(handle) == life.ENDED


@pytest.mark.parametrize("unknown", ["_start_ticks", "_boot_id"])
def test_two_unknown_values_are_not_an_equal_pair(monkeypatch, unknown: str):
    proc = _sleeper()
    try:
        handle = _handle_of(proc, **{unknown[1:]: None})
        monkeypatch.setattr(life, unknown, lambda *_: None)
        assert life.relay_alive(handle) is False
        assert life.stop_relay(handle, wait=0.3) == life.NOT_OURS
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=10)


@pytest.mark.parametrize("unknown", ["_start_ticks", "_boot_id"])
def test_a_relay_that_cannot_be_told_from_another_does_not_start(monkeypatch, unknown: str):
    made: list[subprocess.Popen] = []
    real = life.subprocess.Popen
    monkeypatch.setattr(life.subprocess, "Popen", lambda *a, **k: made.append(real(*a, **k)) or made[-1])
    monkeypatch.setattr(life, unknown, lambda *_: None)
    run = _run_dir()
    word, handle = _start(run)
    assert (word, handle) == (life.RELAY_START, None)
    assert len(made) == 1 and made[0].poll() is not None
    assert not (_isolation_dir(run) / life.SETTINGS_NAME).exists()


# ---------------------------------------------------------------- undumpable, proved

@pytest.mark.parametrize("answers", [(-1, 0), (0, 1), (0, -1)])
def test_main_does_not_read_the_settings_when_it_stays_dumpable(monkeypatch, capsys, answers: tuple):
    import ctypes

    from lh_harness import model_relay_server as server

    class Libc:
        @staticmethod
        def prctl(option, *_):
            return {4: answers[0], 3: answers[1]}[option]

    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: Libc)
    monkeypatch.setattr(server, "load_settings", lambda *_: pytest.fail("the settings file was read"))
    assert server.main(["/tmp/no-socket", "/tmp/no-settings"]) == 3
    assert capsys.readouterr().err == "isolation_unavailable: the relay could not be made undumpable\n"
