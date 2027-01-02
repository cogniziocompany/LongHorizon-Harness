"""A launcher for the tests only: it builds a real closed view around the proof.

Not production code. It takes the ORDER of the real one: load the modules, move
the pipes to 3 and 4, close the rest, a tmpfs root, the binds, /proc, root
read-only, pivot, loopback up, fork the listener, part 1, drop, part 2, proof,
wait for go. Started by test_model_only_proof_real.py under ``unshare``.
"""
import ctypes
import errno
import fcntl
import importlib.util
import json
import os
import platform
import socket
import struct
import sys
import time

RO, NOSUID, NODEV, NOEXEC, REMOUNT, BIND = 1, 2, 4, 8, 32, 4096
PIVOT_ROOT = {"x86_64": 155, "aarch64": 41}
SOCKET = "/run/relay/r.sock"
args = json.loads(sys.argv[1])
root = args["root"]
spec = importlib.util.spec_from_file_location("model_only_proof", args["module"])
proof = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proof)
libc = ctypes.CDLL(None, use_errno=True)


def must(result: int, what: str) -> None:
    if result:
        raise SystemExit(f"{what}: {errno.errorcode.get(ctypes.get_errno())}")


def mount(source, target, kind, flags, data=None) -> None:
    must(libc.mount(*(v and v.encode() for v in (source, target, kind)), ctypes.c_ulong(flags), data and data.encode()), f"mount {target}")


def bind(source: str, target: str, flags: int) -> None:
    there = root + target
    if os.path.isdir(source):
        os.makedirs(there, exist_ok=True)
    else:
        os.makedirs(os.path.dirname(there), exist_ok=True)
        open(there, "w").close()
    mount(source, there, None, BIND)
    mount(None, there, None, BIND | REMOUNT | flags | (os.statvfs(there).f_flag & 15))


def drop() -> None:
    with open("/proc/sys/kernel/cap_last_cap") as handle:
        last = int(handle.read())
    for cap in range(last + 1):
        must(libc.prctl(24, cap, 0, 0, 0), "bounding set")
    must(libc.prctl(47, 4, 0, 0, 0), "ambient set")
    must(libc.capset((ctypes.c_uint32 * 2)(0x20080522, 0), (ctypes.c_uint32 * 6)()), "capset")
    must(libc.prctl(38, 1, 0, 0, 0), "no new privileges")


def listen(port: int, ready: int) -> None:
    """A stand-in for the listener of J1c: one door, no rights, not traceable."""
    drop()
    must(libc.prctl(4, 0, 0, 0, 0), "not dumpable")
    server = socket.create_server(("127.0.0.1", port))
    os.write(ready, b"1")
    while True:
        here, _ = server.accept()
        with here, socket.socket(socket.AF_UNIX) as relay:
            try:
                relay.connect(SOCKET)
                relay.sendall(here.recv(65536))
                while piece := relay.recv(65536):
                    here.sendall(piece)
            except OSError:
                pass


high = [fcntl.fcntl(fd, fcntl.F_DUPFD, 50) for fd in (args["proof_fd"], args["go_fd"])]
os.dup2(high[0], 3)
os.dup2(high[1], 4)
os.closerange(5, 4096)
mount("none", root, "tmpfs", NOSUID | NODEV, "mode=755")
for name in args["links"]:
    os.symlink(os.readlink("/" + name), f"{root}/{name}")
for source, target, flags in args["binds"]:
    bind(source, target, flags)
os.mkdir(root + "/proc")
mount("proc", root + "/proc", "proc", NOSUID | NODEV | NOEXEC)
mount(None, root, None, BIND | REMOUNT | RO | NOSUID | NODEV)
os.chdir(root)
must(libc.syscall(ctypes.c_long(PIVOT_ROOT[platform.machine()]), b".", b"."), "pivot_root")
must(libc.umount2(b".", 2), "detach")
os.chdir("/")
with socket.socket() as sock:
    fcntl.ioctl(sock, 0x8914, struct.pack("16sH22x", b"lo", 1 | 64))
ready_r, ready_w = os.pipe()
child = os.fork()
if child == 0:
    for fd in (3, 4, ready_r):
        os.close(fd)
    try:
        listen(args["facts"]["port"], ready_w)
    finally:
        os._exit(1)
os.close(ready_w)
if os.read(ready_r, 1) != b"1":
    raise SystemExit("the listener did not start")
os.close(ready_r)
facts = dict(args["facts"], listener_pid=child, pids=[1, child])
print("node-address ends with", proof.try_connect((facts["node"], 443), 5.0), file=sys.stderr, flush=True)
start = time.monotonic()
lines = proof.run_part(1, facts, proof.FIXED_PATH, 10.0)
if len(lines) == 13 and lines[-1].endswith(" refused"):
    drop()
    lines += proof.run_part(2, facts, proof.FIXED_PATH, 10.0)
print(f"{len(lines)} lines in {time.monotonic() - start:.1f} s, last {lines[-1]}", file=sys.stderr, flush=True)
proof.write_proof(3, lines)
if not proof.wait_go(4, 20.0):
    raise SystemExit("no go")
proof.close_go(4)
print("go", flush=True)
