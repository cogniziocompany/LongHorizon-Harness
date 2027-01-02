"""The relay and its life: the supervisor's start, hold and stop of one relay
process (easybutt0n-440, slice 2, part J3).

This module is a PURE module: nothing calls it yet. The wiring into the
supervisor is a later job. What it does here is exactly one life:

  * the relay is started OUTSIDE every namespace, with the model key in its
    settings file and the key file DELETED right after the start, so the key
    lives in the relay's memory and nowhere else;
  * the process is held by a HANDLE (pid plus start ticks plus boot id) and
    not by a pid alone, so a reused pid can never be signalled by mistake;
  * the relay is stopped BY THAT HANDLE.

Every file this module makes lives below ``<run_dir>/control/isolation/``.
Nothing here ever returns, logs, or names the model key: a refusal names the
FIELD that is wrong, never its value.

The core dump limit is set by the COMMAND (``prlimit --core=0:0 --``), never
by ``preexec_fn``: the supervisor has threads and ``preexec_fn`` is forbidden
there. ``prlimit`` replaces itself by the command, so the pid the supervisor
holds IS the relay's pid.
"""
from __future__ import annotations

import json
import os
import select
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lh_harness.supervisor.control_bus import _atomic_bytes_write
from lh_harness.utils.episode_registry import _boot_id, _start_ticks

# ---------------------------------------------------------------- the names

ISOLATION: str = "control/isolation"          # the folder under a run, relative
SETTINGS_NAME: str = "settings.json"
LOG_NAME: str = "relay.log"
ERR_NAME: str = "relay.err"
SOCKET_NAME: str = "relay.sock"
MARKER_NAME: str = "isolation_unavailable.json"

# The fixed words of the design. They are the sub-steps of the marker, WITH
# A SPACE.
RELAY_START: str = "relay start"
RELAY_SOCKET: str = "relay socket"

# Linux allows 107 bytes for an AF_UNIX path.
AF_UNIX_PATH_MAX: int = 107

# What stop_relay answers when there is no exit code.
ENDED: str = "ended"
NOT_OURS: str = "not ours"
STILL_ALIVE: str = "still alive"

PRLIMIT: str = "/usr/bin/prlimit"
CORE_LIMIT_ARGS = ("--core=0:0", "--")

# The wait for the socket: five seconds, polled every fifty milliseconds.
SOCKET_WAIT_SECONDS: float = 5.0
SOCKET_POLL_SECONDS: float = 0.05

# The trio of an RFP run, exactly as the design fixes it.
MODEL_COUNT: int = 3
BETA_COUNT: int = 7
MODEL_PREFIX: str = "rfp-"

# The seven keys the design names. No ca_file, no attribution and no
# max_connections: the relay's own defaults stay.
SETTINGS_KEYS = ("router_url", "model_key", "key_header", "beta_values",
                 "models", "log_path", "answer_timeout")


@dataclass
class RelayHandle:
    """What the supervisor holds per run: the pid AND the two facts that make
    a pid trustworthy, plus the way back to the process and to the socket."""

    pid: int
    start_ticks: str | None
    boot_id: str | None
    process: subprocess.Popen | None
    socket_path: str
    run_dir: str


RelayStart = tuple[str, RelayHandle | None]


# ---------------------------------------------------------------- the paths

def _isolation_dir(run_dir: str) -> Path:
    return Path(run_dir) / ISOLATION


def _settings_path(run_dir: str) -> Path:
    return _isolation_dir(run_dir) / SETTINGS_NAME


def _socket_path_of(run_dir: str) -> Path:
    return _isolation_dir(run_dir) / SOCKET_NAME


# ---------------------------------------------------------------- step 0: refuse first

def _refuse(field: str) -> None:
    """Raise a ValueError that names the FIELD and never its value. The model
    key never reaches an exception text."""
    raise ValueError("%s is not an RFP value for the relay" % field)


def _check_trio(router_url: str, model_key: str, beta_values: list[str],
                models: list[str]) -> None:
    """The refusal of step 0. Nothing is made on disk before it passes."""
    if not isinstance(models, list) or len(models) != MODEL_COUNT \
            or any(not isinstance(m, str) or not m.startswith(MODEL_PREFIX) for m in models):
        _refuse("models")
    if not isinstance(beta_values, list) or len(beta_values) != BETA_COUNT \
            or any(not isinstance(v, str) or not v for v in beta_values):
        _refuse("beta_values")
    if not isinstance(router_url, str) or not router_url.startswith("https://"):
        _refuse("router_url")
    if not isinstance(model_key, str) or not model_key:
        _refuse("model_key")


# ---------------------------------------------------------------- the start's arguments

def _popen_args(relay_argv: list[str], *, stdin: Any, stdout: Any, stderr: Any,
                env: dict[str, str], cwd: str) -> dict[str, Any]:
    """The ONE place the start's arguments are written down.

    The command itself carries the core limit, so no ``preexec_fn`` is used
    (the supervisor has threads). ``prlimit`` replaces itself by the command,
    so the pid the supervisor holds is the relay's pid and
    ``/proc/<pid>/cmdline`` shows the relay's own words.
    """
    argv = [PRLIMIT, *CORE_LIMIT_ARGS, *relay_argv]
    return {
        "argv": argv,
        "close_fds": True,
        "preexec_fn": None,
        "start_new_session": True,
        "cwd": cwd,
        "env": dict(env),
        "popen": {
            "stdin": stdin,
            "stdout": stdout,
            "stderr": stderr,
            "close_fds": True,
            "start_new_session": True,
            "cwd": cwd,
            "env": dict(env),
        },
    }


# ---------------------------------------------------------------- the start

def start_relay(run_dir: str, router_url: str, model_key: str, key_header: str,
                beta_values: list[str], models: list[str],
                answer_timeout: float) -> RelayStart:
    """Start the relay of one run and hold it by a handle.

    The steps, each checked by read-back: refuse, make the folder, write the
    settings file, make the empty log and err files, start, wait for the
    socket, DELETE the settings file. The key is in the relay's memory after
    that and nowhere else.

    Any failure stops what was started, leaves no settings file behind and
    answers the fixed word of the design with no handle.
    """
    _check_trio(router_url, model_key, beta_values, models)

    isolation = _isolation_dir(run_dir)
    socket_path = _socket_path_of(run_dir)

    # Step 0b: the socket path is checked BEFORE anything is made, so a path
    # that Linux can not carry leaves nothing on disk at all.
    if len(str(socket_path).encode()) > AF_UNIX_PATH_MAX:
        return (RELAY_SOCKET, None)

    # A folder that holds a live relay is never started again: a relay that
    # died once is not trusted and is not restarted by this module.
    if _socket_is_live(socket_path):
        return (RELAY_START, None)

    settings_path = _settings_path(run_dir)
    log_path = isolation / LOG_NAME
    err_path = isolation / ERR_NAME
    process: subprocess.Popen | None = None
    err_handle = None

    try:
        # Step 1: the isolation folder, mode 700.
        os.makedirs(isolation, mode=0o700, exist_ok=True)
        if os.stat(isolation).st_mode & 0o777 != 0o700:
            os.chmod(isolation, 0o700)
        if os.stat(isolation).st_mode & 0o777 != 0o700:
            raise OSError("the isolation folder did not stay mode 700")

        # Step 2: the settings file, mode 600, made with os.open so the mode
        # is the one asked for and not the umask's.
        payload = {
            "router_url": router_url,
            "model_key": model_key,
            "key_header": key_header,
            "beta_values": list(beta_values),
            "models": list(models),
            "log_path": str(log_path),
            "answer_timeout": answer_timeout,
        }
        fd = os.open(str(settings_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, json.dumps(payload).encode("utf-8"))
        finally:
            os.close(fd)
        if os.stat(settings_path).st_mode & 0o777 != 0o600:
            os.chmod(settings_path, 0o600)
        if os.stat(settings_path).st_mode & 0o777 != 0o600:
            raise OSError("the settings file did not stay mode 600")

        # Step 3: the empty log and err files. An empty log file is the reason
        # the relay does not refuse its settings.
        for empty in (log_path, err_path):
            with open(empty, "w", encoding="utf-8"):
                pass

        # Step 4: the start. The key is on NO command line: the argv holds the
        # PATH of the file that holds it. stdout and stderr are ONE handle.
        relay_argv = [sys.executable, "-m", "lh_harness.model_relay_server",
                      str(socket_path), str(settings_path)]
        err_handle = open(err_path, "ab")
        args = _popen_args(relay_argv, stdin=subprocess.DEVNULL, stdout=err_handle,
                           stderr=err_handle, env={"PATH": os.environ.get("PATH", "")},
                           cwd="/")
        process = subprocess.Popen(args["argv"], **args["popen"])

        # Step 5: wait for the socket to be there AND to have its mode.
        if not _wait_for_socket(socket_path, process):
            # The child leaving before the socket tells which refusal it was:
            # the relay exits 3 when its settings are refused and 4 when its
            # socket path cannot be used.
            _terminate_process(process)
            code = process.poll()
            _remove_quietly(settings_path)
            return (RELAY_SOCKET if code == 4 else RELAY_START, None)

        # Step 6: the settings file is deleted HERE, and proved gone.
        _remove_quietly(settings_path)
        if os.path.exists(str(settings_path)):
            raise OSError("the settings file was not deleted")

        handle = RelayHandle(pid=process.pid, start_ticks=_start_ticks(process.pid),
                              boot_id=_boot_id(), process=process,
                              socket_path=str(socket_path), run_dir=run_dir)
        if handle.start_ticks is None or handle.boot_id is None:
            raise OSError("the relay could not be told from another process")
        err_handle = None                     # the child owns it now
        return (None, handle)
    except Exception:
        _terminate_process(process)
        _remove_quietly(settings_path)
        return (RELAY_START, None)
    finally:
        if err_handle is not None:
            try:
                err_handle.close()
            except OSError:
                pass


def _probe_socket(socket_path: Path) -> bool:
    """One connect on the socket, closed at once: it sends no request, so the
    router is never called. True when the relay answered the connect."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(str(socket_path))
    except OSError:
        return False
    finally:
        probe.close()
    return True


def _socket_is_live(socket_path: Path) -> bool:
    """True when a relay is listening on this socket path right now."""
    try:
        if os.stat(socket_path).st_mode & 0o777 != 0o600:
            return False
    except OSError:
        return False
    return _probe_socket(socket_path)


def _wait_for_socket(socket_path: Path, process: subprocess.Popen) -> bool:
    """Wait for the socket file to exist AND to have mode 600, then make one
    connect and close it at once. The relay may unlink and rebind the file, so
    a vanished file is not a failure: only the bound passing is, or the child
    leaving before the socket."""
    deadline = time.monotonic() + SOCKET_WAIT_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            mode = os.stat(socket_path).st_mode & 0o777
        except OSError:
            mode = None
        if mode == 0o600 and _probe_socket(socket_path):
            return True
        time.sleep(SOCKET_POLL_SECONDS)
    return False


def _terminate_process(process: subprocess.Popen | None) -> None:
    """Stop a process this module started, and reap it."""
    if process is None or process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=5)
        except OSError:
            pass
    except OSError:
        pass


def _remove_quietly(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


# ---------------------------------------------------------------- alive

def _stat_state(pid: int) -> str | None:
    """The state letter of ``/proc/<pid>/stat``: ``Z`` for a zombie."""
    try:
        raw = Path("/proc/%d/stat" % pid).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    closing = raw.rfind(")")
    if closing < 0:
        return None
    fields = raw[closing + 2:].split()
    return fields[0] if fields else None


def _is_ours(handle: RelayHandle) -> bool:
    """True when the pid is, NOW, the process of this handle: start ticks AND boot id, both known and both equal."""
    if not _is_pid(handle.pid) or handle.start_ticks is None or handle.boot_id is None:
        return False
    return _start_ticks(handle.pid) == handle.start_ticks and _boot_id() == handle.boot_id


def _is_pid(pid: Any) -> bool:
    """A record of an earlier supervisor may hold none, or anything; 0 and below mean a whole group to a signal."""
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def _gone(pid: int) -> bool:
    """True when ``/proc`` shows no such process, or a zombie."""
    return not Path("/proc/%d" % pid).exists() or _stat_state(pid) == "Z"


def relay_alive(handle: RelayHandle) -> bool:
    """True when the relay of this handle is still running.

    Dead means: the child left, or /proc/<pid> is gone, or the state is Z, or
    the start ticks or the boot id are not the ones of the handle, or one of
    them is not known. ``kill -0`` is never used: it succeeds on a zombie.
    """
    if handle.process is not None and handle.process.poll() is not None:
        return False
    return _is_ours(handle) and not _gone(handle.pid)


# ---------------------------------------------------------------- stop

def stop_relay(handle: RelayHandle, wait: float = 5.0) -> int | str:
    """Stop the relay BY ITS HANDLE.

    With the process object the answer is its exit code. Without one, after a
    restart of the supervisor, no exit code can be had and the answer is a
    word: ``ENDED`` when /proc proves the end, ``STILL_ALIVE`` when it does
    not. ``NOT_OURS`` in both cases when the pid is not, or not provably, the
    process of this handle: then nothing is signalled and nothing is removed.
    """
    process = handle.process
    if not _is_pid(handle.pid):
        return NOT_OURS
    if process is not None and process.poll() is not None:
        answer: int | str = process.returncode
    elif process is None and _gone(handle.pid):
        answer = ENDED
    elif not _is_ours(handle):
        return NOT_OURS
    elif process is not None:
        answer = _stop_child(process, wait)
    else:
        answer = _stop_by_pid(handle, wait)
    if handle.socket_path and answer != STILL_ALIVE:
        _remove_quietly(Path(handle.socket_path))
    return answer


def _stop_child(process: subprocess.Popen, wait: float) -> int | str:
    for send in (process.terminate, process.kill):
        try:
            send()
        except OSError:
            pass
        try:
            return process.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            pass
    return STILL_ALIVE


def _stop_by_pid(handle: RelayHandle, wait: float) -> str:
    """SIGTERM, then SIGKILL, through a pidfd: taken first, compared after, so
    a pid that is used again in between can never be hit."""
    try:
        pidfd = os.pidfd_open(handle.pid)
    except ProcessLookupError:
        return ENDED
    except OSError:
        return STILL_ALIVE
    try:
        if not _is_ours(handle):
            return ENDED if _gone(handle.pid) else NOT_OURS
        ended = select.poll()
        ended.register(pidfd, select.POLLIN)
        for number in (signal.SIGTERM, signal.SIGKILL):
            try:
                signal.pidfd_send_signal(pidfd, number)
            except ProcessLookupError:
                return ENDED
            except OSError:
                return STILL_ALIVE
            # Readable = this very process has exited, a zombie too. Nothing of
            # /proc is asked: what cannot be read there is not an end.
            if ended.poll(wait * 1000):
                return ENDED
        return STILL_ALIVE
    finally:
        os.close(pidfd)


# ---------------------------------------------------------------- the restart path

def remove_settings(run_dir: str) -> bool:
    """Remove the settings file of a run for the restart path. True when the
    file does not exist afterwards, False when the folder may not be written."""
    path = _settings_path(run_dir)
    if not path.exists():
        return True
    try:
        os.unlink(path)
    except OSError:
        return False
    return not path.exists()


# ---------------------------------------------------------------- the marker

def write_marker(run_dir: str, sub_step: str) -> str | None:
    """Write the isolation marker of a run and answer its path.

    The content is fixed and holds no key and no part of the settings file.
    """
    isolation = _isolation_dir(run_dir)
    try:
        os.makedirs(isolation, mode=0o700, exist_ok=True)
    except OSError:
        return None
    path = isolation / MARKER_NAME
    payload = {
        "schema_version": 1,
        "isolation_unavailable": True,
        "sub_step": sub_step,
        "rounds_run": 0,
        "status": "failed",
    }
    try:
        _atomic_bytes_write(path, json.dumps(payload).encode("utf-8"), mode=0o644)
    except OSError:
        return None
    return str(path)
