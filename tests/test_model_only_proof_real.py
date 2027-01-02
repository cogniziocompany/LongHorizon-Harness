"""easybutt0n-440, J1b: the real paths of the proof, without the stand-in runner.

``tests/test_model_only_proof.py`` hands in a runner that answers every row. So it never asks what the launcher asks:
a real connect, the real tables of /proc. Here nothing stands in but the peer, and the network is this host's own.
"""
from __future__ import annotations

import builtins
import io
import os
import socket
import subprocess
import sys
import threading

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
    assert proof._view_is_right({"top_folders": ["proc", "usr"]}) is private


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
