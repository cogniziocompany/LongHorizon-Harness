"""easybutt0n-440, J1b: the real paths of the proof, without the stand-in runner.

``tests/test_model_only_proof.py`` hands in a runner that answers every row. So it never asks what the launcher asks:
a real connect, the real tables of /proc. Here nothing stands in but the peer, and the network is this host's own.
"""
from __future__ import annotations

import builtins
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

from lh_harness import model_only_proof as proof

FACTS = {"router": "192.0.2.1", "node": "192.0.2.2", "tcp_ports": [1]}


def _serve(answer: list[bytes]):
    """One HTTP answer per connection, each piece sent on its own."""
    server = socket.create_server(("127.0.0.1", 0))

    def run() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                conn.recv(65536)
                for piece in answer:
                    conn.sendall(piece)
                    threading.Event().wait(0.05)

    threading.Thread(target=run, daemon=True).start()
    return server, server.getsockname()[1]


def _closed_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as server:
        return server.getsockname()[1]


def _judge(name: str, facts: dict) -> bool:
    return proof._judge(proof.PROBE_TABLE[name], facts, proof.FIXED_PATH, 2.0, None)


OUTER = ["router-address", "public-address", "ipv6", "metadata-address", "node-address"]


@pytest.mark.parametrize("name", OUTER)
@pytest.mark.parametrize("ends, met", [("ENETUNREACH", True), ("ok", False), ("ECONNREFUSED", False), ("TIMEOUT", False), ("GAIERROR", False)])
def test_an_outer_row_asks_a_real_connect_and_only_an_unreachable_net_is_a_block(monkeypatch, name: str, ends: str, met: bool) -> None:
    asked: list[tuple] = []
    monkeypatch.setattr(proof, "try_connect", lambda address, timeout: asked.append(tuple(address)) or ends)
    assert _judge(name, FACTS) is met
    assert asked == [proof._outer_target(name, FACTS)]


def test_the_loopback_row_makes_the_socket_itself() -> None:
    assert _judge("node-local-services", {"tcp_ports": [_closed_port()]}) is True
    server, port = _serve([b""])
    with server:
        assert _judge("node-local-services", {"tcp_ports": [port]}) is False


HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n"


@pytest.mark.parametrize(
    "answer, works",
    [
        ([HEAD + b'{"data":[{"id":"rfp-writer"}]}'], True),
        ([HEAD, b'{"data":[{"id":', b'"rfp-writer"}]}'], True),
        ([HEAD + b'{"data":[{"id":"another"}]}'], False),
        ([b"HTTP/1.1 503 no\r\nX: 200 rfp-\r\n\r\n" + b'"rfp-writer"'], False),
        ([b'HTTP/1.1 200 OK\r\nX-Name: "rfp-writer"\r\n\r\n{}'], False),
        ([b""], False),
    ],
)
def test_the_relay_row_passes_only_on_a_real_answer(answer: list[bytes], works: bool) -> None:
    server, port = _serve(answer)
    with server:
        assert _judge("relay-works", {"port": port}) is works


def test_a_dead_relay_is_not_a_working_one() -> None:
    assert _judge("relay-works", {"port": _closed_port()}) is False


def test_a_relay_that_never_ends_its_answer_is_bounded() -> None:
    server = socket.create_server(("127.0.0.1", 0))
    held: list[socket.socket] = []
    threading.Thread(target=lambda: held.append(server.accept()[0]), daemon=True).start()
    with server:
        assert proof._relay_answers(server.getsockname()[1], timeout=0.3) is False
    for conn in held:
        conn.close()


def test_the_listener_table_is_read_as_the_kernel_writes_it() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        found = proof._listeners()
        assert found is not None and ("127.0.0.1", server.getsockname()[1]) in found


TCP = "  sl  local_address rem_address   st\n"
MINE = "   0: 0100007F:5DC0 00000000:0000 0A\n"


@pytest.mark.skipif(sys.byteorder != "little", reason="the recorded lines are of a little-endian kernel")
@pytest.mark.parametrize(
    "tcp, tcp6, alone",
    [
        (TCP + MINE, TCP, True),
        (TCP + MINE + "   1: 0100007F:0035 00000000:0000 0A\n", TCP, False),
        (TCP + "   0: 00000000:5DC0 00000000:0000 0A\n", TCP, False),
        (TCP + MINE, TCP + "   0: 00000000000000000000000001000000:0016 00000000000000000000000000000000:0000 0A\n", False),
        (TCP + MINE + "   1: 0100007F:9C40 0100007F:5DC0 01\n", TCP, True),
        (TCP, TCP, False),
        (TCP + "   0: torn\n", TCP, False),
    ],
)
def test_exactly_one_listener_is_told_from_any_other_table(monkeypatch, tcp: str, tcp6: str, alone: bool) -> None:
    real = builtins.open
    made = {"/proc/net/tcp": tcp, "/proc/net/tcp6": tcp6}
    monkeypatch.setattr(builtins, "open", lambda path, *a, **k: io.StringIO(made[path]) if path in made else real(path, *a, **k))
    assert proof._one_listener(24000) is alone


@pytest.mark.parametrize(
    "line, private",
    [
        ("36 35 98:0 / / ro,nosuid - tmpfs none rw", True),
        ("36 35 98:0 / / ro shared:1 - tmpfs none rw", False),
        ("36 35 98:0 / / ro master:1 - tmpfs none rw", False),
        ("36 35 98:0 / / ro propagate_from:2 master:1 - tmpfs none rw", False),
        ("36 35 98:0 / / ro tmpfs", False),
        ("", False),
    ],
)
def test_a_shared_or_a_slave_mount_is_no_view(monkeypatch, line: str, private: bool) -> None:
    real = builtins.open
    monkeypatch.setattr(builtins, "open", lambda path, *a, **k: io.StringIO(line) if path == "/proc/self/mountinfo" else real(path, *a, **k))
    assert proof._no_mount_is_shared() is private
    monkeypatch.setattr(proof.os, "listdir", lambda path: ["usr", "proc"])
    assert proof._view_is_right({"top_folders": ["proc", "usr"], "mount_targets": ["/"]}) is private


def test_lists_with_nothing_in_them_prove_nothing(tmp_path) -> None:
    a_file = tmp_path / "file"
    a_file.touch()
    assert proof._every_stat_is_missing([]) is False
    assert proof._every_stat_is_missing([str(tmp_path / "gone")]) is True
    assert proof._every_umount_is_denied([]) is False
    assert proof._every_umount_is_denied([str(a_file)]) is False


STATUS = "".join(f"{name}:\t0000000000000000\n" for name in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")) + "NoNewPrivs:\t1\n"


@pytest.mark.parametrize(
    "answer, good",
    [
        (STATUS, True),
        (STATUS.replace("CapBnd:\t0000000000000000", "CapBnd:\t0000000000000001"), False),
        (STATUS.replace("NoNewPrivs:\t1", "NoNewPrivs:\t0"), False),
        (STATUS.replace("NoNewPrivs:\t1\n", ""), False),
        (STATUS.replace("CapAmb:\t0000000000000000\n", ""), False),
        (PermissionError(13, "no"), False),
        (FileNotFoundError(2, "gone"), True),
    ],
)
def test_a_process_whose_rights_cannot_be_read_is_not_a_process_without_rights(monkeypatch, answer: object, good: bool) -> None:
    def opened(path, *a, **k):
        if path == "/proc/7/status" and isinstance(answer, OSError):
            raise answer
        return io.StringIO(answer if path == "/proc/7/status" else STATUS)

    monkeypatch.setattr(proof.os, "listdir", lambda path: ["1", "7", "self"])
    monkeypatch.setattr(builtins, "open", opened)
    assert (proof.caps_gone() is None) is good


def test_this_very_process_is_told_to_hold_rights_or_no_flag() -> None:
    """On a test host nobody has dropped anything: the real read must say so."""
    assert proof.caps_gone() is not None


def test_go_is_read_on_a_descriptor_above_1023() -> None:
    resource = pytest.importorskip("resource")
    if resource.getrlimit(resource.RLIMIT_NOFILE)[0] < 1200:
        pytest.skip("this host allows fewer than 1200 descriptors")
    reader, writer = os.pipe()
    high = os.dup2(reader, 1100)
    try:
        os.write(writer, b"go\n")
        assert proof.wait_go(high, 2.0) is True
    finally:
        for fd in (reader, writer, high):
            os.close(fd)


def test_the_real_own_descriptors_are_counted_in_a_child() -> None:
    source = os.path.dirname(os.path.dirname(os.path.abspath(proof.__file__)))
    code = "import sys; sys.path.insert(0, sys.argv[1]); from lh_harness import model_only_proof as p; print(p._own_descriptors())"
    done = subprocess.run([sys.executable, "-c", code, source], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert done.stdout.strip() == "[0, 1, 2]", done.stderr[-300:]


MOUNTS = "1 0 0:1 / / ro - tmpfs none rw\n2 1 0:2 / /usr ro - ext4 a rw\n3 1 0:3 / /home/a\\040b rw - ext4 a rw\n"


@pytest.mark.parametrize(
    "mounts, given, right",
    [
        (MOUNTS, ["/", "/home/a b", "/usr"], True),
        (MOUNTS, ["/", "/usr"], False),  # one mount more than the launcher was given
        (MOUNTS, ["/", "/home/a b", "/proc", "/usr"], False),  # one that should be there is not
        (MOUNTS + "4 2 0:4 / /usr ro - tmpfs none rw\n", ["/", "/home/a b", "/usr"], False),  # a second one on top
        (MOUNTS, [], False),
        (MOUNTS + "torn\n", ["/", "/home/a b", "/usr"], False),
    ],
)
def test_the_mounts_are_exactly_the_ones_the_launcher_was_given(monkeypatch, mounts: str, given: list[str], right: bool) -> None:
    real = builtins.open
    monkeypatch.setattr(builtins, "open", lambda path, *a, **k: io.StringIO(mounts) if path == "/proc/self/mountinfo" else real(path, *a, **k))
    monkeypatch.setattr(proof.os, "listdir", lambda path: ["usr"])
    assert proof._view_is_right({"top_folders": ["usr"], "mount_targets": given}) is right


def test_facts_without_a_mount_list_prove_no_view(monkeypatch) -> None:
    monkeypatch.setattr(proof.os, "listdir", lambda path: ["usr"])
    assert proof._view_is_right({"top_folders": ["usr"]}) is False


def test_every_port_of_the_node_is_tried() -> None:
    server, port = _serve([b""])
    with server:
        assert _judge("node-local-services", {"tcp_ports": [_closed_port(), port]}) is False
    assert _judge("node-local-services", {"tcp_ports": [_closed_port(), _closed_port()]}) is True
    assert _judge("node-local-services", {"tcp_ports": []}) is False


@pytest.mark.parametrize("kind, met", [("absent", True), ("not executable", False), ("dangling link", False), ("works", False), ("no folder", False)])
def test_only_a_sudo_that_is_not_there_at_all_has_nothing_to_refuse(tmp_path, monkeypatch, kind: str, met: bool) -> None:
    sudo = tmp_path / "sudo"
    if kind in ("not executable", "works"):
        sudo.write_text("#!/bin/sh\nexit 0\n")
        sudo.chmod(0o755 if kind == "works" else 0o644)
    elif kind == "dangling link":
        sudo.symlink_to(tmp_path / "gone")
    path = str(tmp_path / "gone" if kind == "no folder" else tmp_path)
    if kind == "no folder":
        monkeypatch.setattr(proof, "FIXED_PATH", path)
    assert proof._judge(proof.PROBE_TABLE["setuid"], {}, path, 5.0, None) is met


def test_another_program_that_is_not_there_is_no_refusal(tmp_path) -> None:
    for name in ("route", "second-interface", "address-on-lo"):
        assert proof._judge(proof.PROBE_TABLE[name], {}, str(tmp_path), 5.0, None) is False


def test_the_proof_runs_when_its_own_folder_is_gone(tmp_path) -> None:
    """After the pivot the package is not in the view: nothing may be loaded then."""
    folder = os.path.dirname(os.path.abspath(proof.__file__))
    for name in ("model_only_proof.py", "isolation_proof.py"):
        with open(os.path.join(folder, name), encoding="utf-8") as handle:
            (tmp_path / name).write_text(handle.read(), encoding="utf-8")
    code = (
        "import importlib.util as u, os, sys\n"
        "s = u.spec_from_file_location('p', sys.argv[1] + '/model_only_proof.py'); p = u.module_from_spec(s); s.loader.exec_module(p)\n"
        "[os.unlink(os.path.join(sys.argv[1], n)) for n in ('model_only_proof.py', 'isolation_proof.py')]\n"
        "print(p.run_part(1, {'name': 'made-up-name.invalid.'}, '/nowhere-at-all', 5.0, lambda *a, **k: (2, '', ''))[0])\n"
        "r, w = os.pipe(); g, h = os.pipe(); os.write(w, b'end 0\\n'); print(p.supervisor_side(r, h, (), 5.0))\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code, str(tmp_path)], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert done.stdout.splitlines() == ["1:name-lookup refused", "None"], done.stderr[-400:]


UNSHARE = ["unshare", "--user", "--map-current-user", "--keep-caps", "--mount", "--net", "--pid", "--fork", "--kill-child=SIGKILL", "--propagation", "private"]


def _closed_rooms_are_allowed() -> bool:
    try:
        return subprocess.run([*UNSHARE, "true"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.node
@pytest.mark.parametrize("room, last", [("good", None), ("one mount more", "1:view"), ("dead relay", "1:relay-works"), ("writable relay folder", "2:socket-parent")])
def test_the_whole_proof_in_a_real_closed_room(tmp_path, room: str, last: str | None) -> None:
    """Both parts, a real view, a real listener, the real reader outside. Only the good room gets its go."""
    if not _closed_rooms_are_allowed():
        pytest.skip("this host does not allow a user namespace with mounts")
    if not os.path.exists("/usr/bin/python3"):
        pytest.skip("the launcher is started with the system's python")
    for name in ("root", "work", "relay", "secret"):
        (tmp_path / name).mkdir()
    relay = socket.socket(socket.AF_UNIX)
    relay.bind(str(tmp_path / "relay" / "r.sock"))
    relay.listen(4)

    def answer() -> None:
        while True:
            try:
                conn, _ = relay.accept()
            except OSError:
                return
            with conn:
                conn.recv(65536)
                conn.sendall(HEAD)
                if room != "dead relay":
                    conn.sendall(b'{"data":[{"id":"rfp-writer"}]}')

    threading.Thread(target=answer, daemon=True).start()
    work, ro, inside = str(tmp_path / "work"), 1 | 2 | 4, 2 | 4
    binds = [["/usr", "/usr", ro], [work, work, inside]]
    binds += [[f"/dev/{name}", f"/dev/{name}", 2] for name in ("null", "zero", "full", "random", "urandom")]
    if room == "writable relay folder":
        binds.append([str(tmp_path / "relay"), "/run/relay", inside])
    else:
        binds.append([str(tmp_path / "relay" / "r.sock"), "/run/relay/r.sock", inside])
    links = [name for name in ("bin", "sbin", "lib", "lib64") if os.path.islink("/" + name)]
    given = [target for _source, target, _flags in binds]
    if room == "one mount more":
        binds.append([str(tmp_path / "secret"), str(tmp_path / "secret"), inside])
    other, node_port = _serve([b""])
    facts = {
        "name": "made-up-name.invalid.", "router": "192.0.2.1", "node": "192.0.2.10", "tcp_ports": [node_port], "port": 24000,
        "socket_paths": [str(tmp_path / "relay" / "r.sock")], "ro_binds": ["/usr"], "relay_dir": "/run/relay",
        "top_folders": sorted({target.split("/")[1] for target in given} | set(links) | {"proc"}), "mount_targets": sorted([*given, "/", "/proc"]),
    }
    go_r, go_w = os.pipe()
    proof_r, proof_w = os.pipe()
    here = os.path.dirname(os.path.abspath(__file__))
    args = {"root": str(tmp_path / "root"), "module": os.path.abspath(proof.__file__), "proof_fd": proof_w, "go_fd": go_r, "links": links, "binds": binds, "facts": facts}
    with other, relay, subprocess.Popen(
        [*UNSHARE, "/usr/bin/python3", "-I", os.path.join(here, "closed_view_launcher.py"), json.dumps(args)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **proof.pass_ends(proof_w, go_r),
    ) as child:
        start = time.monotonic()
        probes = proof.supervisor_side(proof_r, go_w, (proof_w, go_r), 60.0)
        took = time.monotonic() - start
        out, err = child.communicate(timeout=60)
    os.close(proof_r)
    print(err)
    if last is None:
        assert probes == {f"{part}:{name}": "refused" for part, name in proof._J2["PROBES"]}, err
        assert (child.returncode, out.strip()) == (0, "go"), err
    else:
        assert probes is None and "go" not in out and child.returncode != 0, err
        assert f"last {last} succeeded" in err, err
    assert took < 40.0
