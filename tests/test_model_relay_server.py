"""The model-only relay end to end over a unix socket against a loopback
router stub (easybutt0n-440, slice 1: proof P3 and P11 of the design).

The stub is an HTTPS server on 127.0.0.1 with a certificate made for the
test; the relay is told to trust that one CA and nothing else. Every model
name, key and body here is made up. The relay's socket path and its settings
file are under tmp_path. Nothing reaches a real router.
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from lh_harness import model_relay_server as relay

def _child_env() -> dict[str, str]:
    """The relay child gets this checkout's own src first, as tests/conftest.py does here."""
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parent.parent / "src")
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


MODELS = ["rfp-one", "rfp-two"]
KEY = "sk-test-" + "x" * 24          # made up; never a real key shape


# ---------------------------------------------------------------- the stub router

class _Stub:
    """Records every request that reaches the router."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.reply = b'{"id":"msg_test","type":"message","content":[{"type":"text","text":"ok"}]}'
        self.reply_headers = {"Content-Type": "application/json"}
        self.redirect_to: str | None = None

    def handler(self) -> type[BaseHTTPRequestHandler]:
        stub = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _run(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                stub.requests.append({
                    "method": self.command, "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                })
                if stub.redirect_to is not None:
                    self.send_response(307)
                    self.send_header("Location", stub.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(stub.status)
                for name, value in stub.reply_headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(stub.reply)))
                self.end_headers()
                self.wfile.write(stub.reply)

            do_POST = _run                 # noqa: N815 - stdlib handler API
            do_GET = _run                  # noqa: N815 - stdlib handler API

            def log_message(self, *_a: object) -> None:
                return

        return H


@pytest.fixture()
def router(tmp_path: Path) -> tuple[_Stub, str, str]:
    """The stub on loopback TLS; answers (stub, base_url, ca_file)."""
    cert_dir = tmp_path / "tls"
    cert_dir.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", str(cert_dir / "key.pem"), "-out", str(cert_dir / "cert.pem")],
                   check=True, capture_output=True, timeout=60)
    stub = _Stub()
    server = ThreadingHTTPServer(("127.0.0.1", 0), stub.handler())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert_dir / "cert.pem"), str(cert_dir / "key.pem"))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield stub, "https://127.0.0.1:%d" % server.server_address[1], str(cert_dir / "cert.pem")
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------- the relay under test

def _settings_file(tmp_path: Path, base_url: str, ca_file: str, **over: Any) -> Path:
    data = {"router_url": base_url, "model_key": KEY, "models": list(MODELS),
            "key_header": "authorization", "log_path": str(tmp_path / "relay.log"), "ca_file": ca_file}
    data.update(over)
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


@pytest.fixture()
def running(tmp_path: Path, router: tuple[_Stub, str, str]):
    """The relay in its OWN process, as the supervisor will start it."""
    stub, base_url, ca_file = router
    settings = _settings_file(tmp_path, base_url, ca_file)
    sock = str(tmp_path / "relay.sock")
    proc = subprocess.Popen(
        [sys.executable, "-m", "lh_harness.model_relay_server", sock, str(settings)],
        env=_child_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 10
    while not os.path.exists(sock):
        if proc.poll() is not None or time.monotonic() > deadline:
            out, err = proc.communicate()
            pytest.fail("relay did not start: rc=%s %s" % (proc.returncode, err.decode()[:400]))
        time.sleep(0.02)
    yield proc, sock, tmp_path / "relay.log"
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def call(sock: str, method: str, path: str, body: Any = None,
         headers: dict[str, str] | None = None, raw: bytes | None = None) -> tuple[int, dict[str, str], bytes]:
    """One request to the relay over its unix socket, as the loopback listener would forward it."""
    payload = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
    head = "%s %s HTTP/1.1\r\nHost: relay\r\n" % (method, path)
    if payload:
        head += "Content-Type: application/json\r\nContent-Length: %d\r\n" % len(payload)
    for name, value in (headers or {}).items():
        head += "%s: %s\r\n" % (name, value)
    head += "\r\n"
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(20)
    client.connect(sock)
    client.sendall(head.encode("latin-1") + payload)
    chunks = []
    while True:
        chunk = client.recv(65536)
        if not chunk:
            break
        chunks.append(chunk)
    client.close()
    data = b"".join(chunks)
    head_bytes, _, rest = data.partition(b"\r\n\r\n")
    lines = head_bytes.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    reply_headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        reply_headers[name.strip().lower()] = value.strip()
    return status, reply_headers, rest


def body_ok(**over: Any) -> dict[str, Any]:
    out = {"model": "rfp-one", "max_tokens": 256, "messages": [{"role": "user", "content": "hi"}]}
    out.update(over)
    return out


def body_count_tokens(**over: Any) -> dict[str, Any]:
    """What the client sends to /v1/messages/count_tokens (recorded from 2.1.251)."""
    out = {"model": "rfp-one", "messages": [{"role": "user", "content": "hi"}]}
    out.update(over)
    return out


def log_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


# ---------------------------------------------------------------- P1 shape: what passes

def test_a_plain_message_reaches_the_router_with_the_relay_key(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    status, headers, payload = call(sock, "POST", "/v1/messages", body_ok(),
                                    headers={"Authorization": "Bearer placeholder-of-the-worker",
                                             "x-api-key": "placeholder-of-the-worker",
                                             "anthropic-version": "2023-06-01",
                                             "x-litellm-tags": "lh-run/abc",
                                             "anthropic-beta": "x-1"})
    assert status == 403                                           # the beta value is on no list: refused
    assert stub.requests == []
    status, headers, payload = call(sock, "POST", "/v1/messages", body_ok(),
                                    headers={"Authorization": "Bearer placeholder-of-the-worker",
                                             "x-api-key": "placeholder-of-the-worker",
                                             "anthropic-version": "2023-06-01",
                                             "x-litellm-tags": "lh-run/abc"})
    assert status == 200 and json.loads(payload)["id"] == "msg_test"
    assert headers["content-type"] == "application/json"
    assert len(stub.requests) == 1
    sent = stub.requests[0]
    assert sent["method"] == "POST" and sent["path"] == "/v1/messages"
    assert sent["headers"]["authorization"] == "Bearer " + KEY     # the REAL key, added by the relay
    assert "x-api-key" not in sent["headers"]                      # the worker's placeholder is gone
    assert "placeholder-of-the-worker" not in json.dumps(sent["headers"])
    assert sent["headers"]["anthropic-version"] == "2023-06-01"
    assert "x-litellm-tags" not in sent["headers"]                 # attribution is never the worker's
    assert json.loads(sent["body"]) == body_ok()                   # the checked value, re-serialised


def test_count_tokens_and_models_pass(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    # recorded from 2.1.251: count_tokens carries messages and model, no max_tokens
    status, _, _ = call(sock, "POST", "/v1/messages/count_tokens", body_count_tokens())
    assert status == 200
    status, _, _ = call(sock, "GET", "/v1/models", headers={"Authorization": "Bearer placeholder"})
    assert status == 200
    assert [(r["method"], r["path"]) for r in stub.requests] == [
        ("POST", "/v1/messages/count_tokens"), ("GET", "/v1/models")]
    assert all(r["headers"]["authorization"] == "Bearer " + KEY for r in stub.requests)


def test_the_worker_cannot_choose_the_key_through_a_header(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    call(sock, "POST", "/v1/messages", body_ok(), headers={"Authorization": "Bearer other",
                                                           "x-api-key": "other",
                                                           "Proxy-Authorization": "Basic z",
                                                           "Cookie": "session=1"})
    sent = stub.requests[0]["headers"]
    assert sent["authorization"] == "Bearer " + KEY
    assert "x-api-key" not in sent and "proxy-authorization" not in sent and "cookie" not in sent


def test_a_streamed_answer_streams_through(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    stub.reply_headers = {"Content-Type": "text/event-stream"}
    stub.reply = b"event: message_start\ndata: {\"type\":\"message_start\"}\n\nevent: message_stop\ndata: {}\n\n"
    status, headers, payload = call(sock, "POST", "/v1/messages", body_ok(stream=True))
    assert status == 200 and headers["content-type"] == "text/event-stream"
    assert payload.count(b"event: ") == 2


def test_a_stream_reaches_the_client_as_it_arrives_not_in_bursts(tmp_path: Path) -> None:
    """Two events with a pause between: the first is at the client BEFORE the
    router sends the second. read(65536) would wait for the whole body and
    deliver both at the end; read1 delivers each turn."""
    first = b"event: message_start\ndata: {\"type\":\"message_start\"}\n\n"
    second = b"event: message_stop\ndata: {}\n\n"
    seen_first = threading.Event()
    release_second = threading.Event()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _run(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(first) + len(second)))
            self.end_headers()
            self.wfile.write(first)
            self.wfile.flush()
            seen_first.wait(10)                                 # hold the second until the client has the first
            self.wfile.write(second)
            self.wfile.flush()

        do_POST = _run                 # noqa: N815 - stdlib handler API

        def log_message(self, *_a: object) -> None:
            return

    cert_dir = tmp_path / "tls-s"
    cert_dir.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", str(cert_dir / "key.pem"), "-out", str(cert_dir / "cert.pem")],
                   check=True, capture_output=True, timeout=60)
    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert_dir / "cert.pem"), str(cert_dir / "key.pem"))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proc, sock = _start_relay(tmp_path, "https://127.0.0.1:%d" % server.server_address[1],
                              str(cert_dir / "cert.pem"), answer_timeout=20)
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(20)
        client.connect(sock)
        client.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: relay\r\nContent-Type: application/json\r\n"
                       b"Content-Length: " + str(len(compact(body_ok()))).encode() + b"\r\n\r\n" + compact(body_ok()))
        got = b""
        while first not in got:                                   # the first event arrives on its own
            chunk = client.recv(65536)
            assert chunk, "relay closed before the first event"
            got += chunk
        assert second not in got                                  # and WITHOUT the second
        seen_first.set()
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            got += chunk
        client.close()
        assert got.endswith(first + second)
        assert log_rows(tmp_path / "relay.log")[-1]["event"] == "passed"
    finally:
        seen_first.set()
        _stop(proc)
        server.shutdown()
        server.server_close()


def test_an_error_from_the_router_is_passed_as_its_status_only(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    stub.status = 429
    stub.reply = b'{"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}'
    status, _, payload = call(sock, "POST", "/v1/messages", body_ok())
    assert status == 429
    assert b"rate_limit_error" not in payload                     # the router's body never reaches the worker
    # a quota status answers the relay's OWN fixed word (repair 1g, point 5)
    assert json.loads(payload)["error"]["message"] == "relay: rate_limit"


# ---------------------------------------------------------------- P3: the MCP route

@pytest.mark.parametrize("method,path", [
    ("POST", "/mcp"),
    ("GET", "/mcp"),
    ("POST", "/v1/messages/../mcp"),
    ("POST", "/"),
    ("GET", "/v1/models/x"),
    ("POST", "/v1/chat/completions"),
    ("PUT", "/v1/messages"),
    ("DELETE", "/v1/models"),
    ("POST", "/v1/messages?beta=false"),
    ("POST", "/v1/messages?beta=true&x=1"),
    ("POST", "/v1/messages?x=1"),
    ("POST", "/v1/messages/count_tokens?x=1"),
    ("GET", "/v1/models?beta=true"),
])
def test_every_other_route_is_403_and_never_reaches_the_router(running, router, method, path) -> None:
    proc, sock, log = running
    stub = router[0]
    status, _, payload = call(sock, method, path, body_ok() if method != "GET" else None)
    assert status == 403
    assert json.loads(payload)["error"]["type"] == "forbidden_error"
    assert stub.requests == []


def test_the_mcp_route_with_a_body_is_403(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    status, _, _ = call(sock, "POST", "/mcp",
                        raw=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}')
    assert status == 403 and stub.requests == []


def test_the_relay_follows_no_redirect(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    stub.redirect_to = "https://example.invalid/elsewhere"
    status, headers, _ = call(sock, "POST", "/v1/messages", body_ok())
    assert status == 307 and "location" not in headers     # passed back, not followed
    assert len(stub.requests) == 1                          # one request, to the router only


# ---------------------------------------------------------------- P11: every refused body

@pytest.mark.parametrize("over,reason", [
    ({"model": "claude-opus-5"}, "model"),
    ({"mcp_servers": [{"type": "url", "url": "https://example.invalid/mcp"}]}, "key"),
    ({"tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}]}, "tool"),
    ({"tools": [{"type": "mcp_20251125", "name": "docs",
                 "mcp_servers": [{"type": "url", "url": "https://example.invalid/mcp"}]}]}, "tool"),
    ({"messages": [{"role": "user", "content": [
        {"type": "document", "source": {"type": "url", "url": "https://example.invalid/a.pdf"}}]}]}, "source"),
    ({"citations": {"enabled": True}}, "key"),
    ({"output_config": {"task_budget": {"type": "tokens", "total": 10}}}, "output_config"),
])
def test_a_refused_body_is_403_and_never_reaches_the_router(running, router, over, reason) -> None:
    proc, sock, log = running
    stub = router[0]
    status, _, payload = call(sock, "POST", "/v1/messages", body_ok(**over))
    assert status == 403
    assert json.loads(payload)["error"]["type"] == "forbidden_error"
    assert stub.requests == []
    row = [r for r in log_rows(log) if r["event"] == "refused"][-1]
    assert row["reason"] == "body refused: " + reason           # the relay's own word, in one JSON line


def test_count_tokens_is_checked_the_same_way(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    status, _, _ = call(sock, "POST", "/v1/messages/count_tokens", body_ok(model="other"))
    assert status == 403 and stub.requests == []


def test_a_body_that_is_not_json_is_403(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    status, _, _ = call(sock, "POST", "/v1/messages", raw=b"not json at all")
    assert status == 403 and stub.requests == []


def test_a_malformed_request_gets_no_upstream_call(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    for raw in (b"GARBAGE\r\n\r\n", b"POST /v1/messages HTTP/1.1\r\nContent-Length: abc\r\n\r\n",
                b"POST /v1/messages HTTP/1.1\r\nContent-Length: 5\r\n\r\nab",
                b"GET /v1/models HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}"):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(20)
        client.connect(sock)
        client.sendall(raw)
        client.settimeout(5)
        try:
            data = client.recv(65536)
        except (socket.timeout, ConnectionError):
            data = b""
        client.close()
        assert data == b"" or data.startswith(b"HTTP/1.1 4"), data[:40]
    assert stub.requests == []


# ---------------------------------------------------------------- the log

def test_the_log_holds_method_path_and_reason_never_a_body_or_a_key(running, router) -> None:
    proc, sock, log = running
    call(sock, "POST", "/v1/messages", body_ok(system="SECRET-SYSTEM-PROMPT"),
         headers={"Authorization": "Bearer SECRET-PLACEHOLDER", "x-api-key": "SECRET-PLACEHOLDER"})
    call(sock, "POST", "/v1/messages", body_ok(model="nope", system="SECRET-REFUSED-PROMPT"))
    call(sock, "POST", "/mcp?x=SECRET-QUERY", raw=b"SECRET-BODY")
    text = log_text(log)
    assert "SECRET" not in text and KEY not in text
    rows = log_rows(log)
    passed = [r for r in rows if r["event"] == "passed"]
    assert passed and passed[0]["path"] == "/v1/messages" and passed[0]["status"] == 200
    refused = [r for r in rows if r["event"] == "refused"]
    assert refused[0]["reason"] == "body refused: model"
    assert refused[1]["path"] == "/mcp" and refused[1]["reason"] == "route refused"
    assert set(passed[0]) == {"ts", "event", "method", "path", "status", "bytes_in", "ms"}


# ---------------------------------------------------------------- settings: fail closed

def test_settings_refuse_a_plain_http_router(tmp_path: Path) -> None:
    path = _settings_file(tmp_path, "http://127.0.0.1:9", "/nonexistent")
    with pytest.raises(ValueError):
        relay.load_settings(str(path))


def test_settings_refuse_a_router_with_a_path_query_or_user(tmp_path: Path) -> None:
    for url in ("https://example.invalid/v1", "https://u:p@example.invalid", "https://example.invalid?x=1"):
        path = _settings_file(tmp_path, url, "/nonexistent")
        with pytest.raises(ValueError):
            relay.load_settings(str(path))


def test_settings_refuse_a_file_readable_by_others(tmp_path: Path) -> None:
    path = _settings_file(tmp_path, "https://example.invalid", "/nonexistent")
    os.chmod(path, 0o644)
    with pytest.raises(ValueError):
        relay.load_settings(str(path))


def test_an_empty_model_list_refuses_every_model_over_the_socket(tmp_path: Path, router) -> None:
    stub, base_url, ca_file = router
    settings = _settings_file(tmp_path, base_url, ca_file, models=[])
    sock = str(tmp_path / "relay.sock")
    proc = subprocess.Popen([sys.executable, "-m", "lh_harness.model_relay_server",
                             sock, str(settings)], env=_child_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while not os.path.exists(sock) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert os.path.exists(sock)
        status, _, _ = call(sock, "POST", "/v1/messages", body_ok())
        assert status == 403 and stub.requests == []
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_main_refuses_bad_settings_with_the_fixed_word(tmp_path: Path, capsys) -> None:
    path = tmp_path / "s.json"
    path.write_text("{}", encoding="utf-8")
    os.chmod(path, 0o600)
    assert relay.main([str(tmp_path / "x.sock"), str(path)]) == 3
    err = capsys.readouterr().err
    assert err.startswith("isolation_unavailable: relay settings refused: ")


def _make_cert(directory: Path) -> None:
    directory.mkdir(exist_ok=True)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", str(directory / "key.pem"), "-out", str(directory / "cert.pem")],
                   check=True, capture_output=True, timeout=60)


def test_the_certificate_of_the_router_is_checked(tmp_path: Path) -> None:
    """The server presents a VALID certificate that is simply not the CA the
    relay was told to trust. (An unparsable CA file would fail while LOADING,
    before any connection, and prove nothing about the check.) With the check
    on, the handshake fails and nothing reaches the server; the same call with
    the right CA succeeds, which is the control that makes the red mean something."""
    served = tmp_path / "tls"
    trusted = tmp_path / "trusted"
    _make_cert(served)
    _make_cert(trusted)
    stub = _Stub()
    server = ThreadingHTTPServer(("127.0.0.1", 0), stub.handler())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(served / "cert.pem"), str(served / "key.pem"))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        def one_call(ca_file: str) -> list[Any]:
            settings = relay.RelaySettings("https://127.0.0.1:%d" % server.server_address[1], KEY,
                                           list(MODELS), "authorization", "-", ca_file=ca_file)
            handler = relay.RelayHandler.__new__(relay.RelayHandler)
            seen: list[Any] = []
            handler._settings = settings
            handler._log = type("L", (), {"write": lambda self, line: seen.append(line)})()
            handler._answer = lambda status, text="": seen.append(("answer", status))
            handler.wfile = type("W", (), {"write": lambda self, data: None, "flush": lambda self: None})()
            handler._pass("POST", "/v1/messages", json.dumps(body_ok()).encode(), [])
            return seen

        seen = one_call(str(trusted / "cert.pem"))            # a valid CA, the WRONG one
        assert any(isinstance(s, tuple) and s[1] == 502 for s in seen), seen
        assert stub.requests == []
        assert any(isinstance(s, dict) and s.get("event") == "upstream failed" for s in seen), seen

        seen = one_call(str(served / "cert.pem"))             # the control: the right CA passes
        assert not any(isinstance(s, tuple) and s[1] == 502 for s in seen), seen
        assert len(stub.requests) == 1
        assert stub.requests[0]["headers"]["authorization"] == "Bearer " + KEY
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------- repair 1c: the relay forwards no bytes it got

def raw_call(sock: str, raw: bytes, timeout: float = 20) -> tuple[int | None, dict[str, str], bytes]:
    """One hand-built request, bytes exactly as given; what the relay answered."""
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    client.connect(sock)
    client.sendall(raw)
    chunks = []
    try:
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    except (socket.timeout, ConnectionError):
        pass
    client.close()
    data = b"".join(chunks)
    if not data.startswith(b"HTTP/1.1 "):
        return None, {}, data
    head_bytes, _, rest = data.partition(b"\r\n\r\n")
    lines = head_bytes.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    reply_headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        reply_headers[name.strip().lower()] = value.strip()
    return status, reply_headers, rest


def request(payload: bytes, *header_lines: bytes, method: bytes = b"POST",
            target: bytes = b"/v1/messages") -> bytes:
    return (method + b" " + target + b" HTTP/1.1\r\nHost: relay\r\n" + b"\r\n".join(header_lines)
            + b"\r\n\r\n" + payload)


def log_rows(path: Path) -> list[dict[str, Any]]:
    text = log_text(path)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def compact(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


# ---- ONE RULE: its own serialisation of the checked object

def test_the_router_receives_the_relays_own_serialisation_not_the_workers_bytes(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    worker_bytes = (b'{ "model" : "rfp-one" , "max_tokens":256, "messages":'
                    b'[ { "role": "user" , "content": "h\\u0069" } ] }')
    status, _, payload = call(sock, "POST", "/v1/messages", raw=worker_bytes,
                              headers={"Content-Type": "application/json"})
    assert status == 200
    assert stub.requests[0]["body"] == compact(body_ok())      # compact, the relay's own form
    assert stub.requests[0]["body"] != worker_bytes            # never the bytes the worker sent


def test_a_doubled_key_is_refused_and_never_forwarded(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    server_tool = compact({"type": "web_search_20250305", "name": "web_search"})
    client_tool = compact({"name": "local_read", "input_schema": {"type": "object"}})
    doubled = (b'{"model":"rfp-one","max_tokens":8,"messages":[{"role":"user","content":"hi"}],'
               b'"tools":[' + server_tool + b'],"tools":[' + client_tool + b']}')
    status, _, _ = call(sock, "POST", "/v1/messages", raw=doubled, headers={"Content-Type": "application/json"})
    assert status == 403 and stub.requests == []
    doubled_model = b'{"model":"other","model":"rfp-one","max_tokens":8,"messages":[{"role":"user","content":"hi"}]}'
    status, _, _ = call(sock, "POST", "/v1/messages", raw=doubled_model, headers={"Content-Type": "application/json"})
    assert status == 403 and stub.requests == []


def test_a_deep_body_is_refused_by_a_rule_not_by_the_interpreter(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    deep = (b'{"model":"rfp-one","max_tokens":8,"messages":[{"role":"user","content":"hi"}],'
            b'"metadata":' + b"[" * 1200 + b"0" + b"]" * 1200 + b"}")
    status, _, _ = call(sock, "POST", "/v1/messages", raw=deep, headers={"Content-Type": "application/json"})
    assert status == 403 and stub.requests == []
    status, _, _ = call(sock, "POST", "/v1/messages", raw=b'{"a":NaN}', headers={"Content-Type": "application/json"})
    assert status == 403 and stub.requests == []


# ---- 1. framing: refused before anything is read

@pytest.mark.parametrize("label,lines", [
    ("two content-length", [b"Content-Length: 0", b"Content-Length: 75"]),
    ("content-length and transfer-encoding", [b"Content-Length: 75", b"Transfer-Encoding: chunked"]),
    ("transfer-encoding identity", [b"Content-Length: 75", b"Transfer-Encoding: identity"]),
    ("content-length with a sign", [b"Content-Length: +75"]),
    ("content-length with a space inside", [b"Content-Length: 7 5"]),
    ("content-length hex", [b"Content-Length: 0x4b"]),
    ("a folded continuation line", [b"Content-Length: 75", b"\tX-Extra: 1"]),
    ("whitespace before the colon", [b"Content-Length : 75"]),
    ("a header with no colon", [b"Content-Length: 75", b"NoColonHere"]),
    ("a post with no content-length", [b"Content-Type: application/json"]),
])
def test_ambiguous_framing_is_refused_before_the_body_is_read(running, router, label: str,
                                                               lines: list[bytes]) -> None:
    proc, sock, log = running
    stub = router[0]
    valid = compact(body_ok())
    lines = [line.replace(b"75", str(len(valid)).encode()) for line in lines]
    raw = request(valid, b"Content-Type: application/json", *lines)
    status, _, _ = raw_call(sock, raw)
    assert status == 400, label
    assert stub.requests == []
    rows = log_rows(log)
    assert rows and rows[-1]["event"] == "refused" and rows[-1]["status"] == 400
    assert rows[-1]["reason"].startswith("framing")


def test_chunked_is_refused_altogether(running, router) -> None:
    proc, sock, log = running
    stub = router[0]
    valid = compact(body_ok())
    chunked = b"%x\r\n%s\r\n0\r\n\r\n" % (len(valid), valid)
    raw = (b"POST /v1/messages HTTP/1.1\r\nHost: relay\r\nContent-Type: application/json\r\n"
           b"Transfer-Encoding: chunked\r\n\r\n" + chunked)
    status, _, _ = raw_call(sock, raw)
    assert status == 400 and stub.requests == []
    assert log_rows(log)[-1]["reason"] == "framing: transfer-encoding"


def test_a_post_with_content_length_zero_and_no_body_is_refused_as_not_json(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    status, _, _ = raw_call(sock, request(b"", b"Content-Type: application/json", b"Content-Length: 0"))
    assert status == 403 and stub.requests == []           # framed fine, body empty: refused by the parse


# ---- 3. worker headers: three, and beta from a list in the settings

FORBIDDEN_HEADERS = ["x-litellm-tags", "x-litellm-session-id", "langfuse_run_id", "langfuse_queue_id",
                     "langfuse_trio", "langfuse_role", "langfuse_round", "cookie", "x-worker-anything"]


def test_exactly_three_worker_headers_pass_and_attribution_comes_from_settings(tmp_path: Path, router) -> None:
    stub, base_url, ca_file = router
    settings = _settings_file(tmp_path, base_url, ca_file,
                              attribution={"x-litellm-tags": "run/from-settings"})
    sock = str(tmp_path / "relay.sock")
    proc = subprocess.Popen([sys.executable, "-m", "lh_harness.model_relay_server",
                             sock, str(settings)], env=_child_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while not os.path.exists(sock) and time.monotonic() < deadline:
            time.sleep(0.02)
        headers = {"Authorization": "Bearer placeholder-of-the-worker", "x-api-key": "placeholder",
                   "anthropic-version": "2023-06-01", "Accept": "application/json"}
        headers.update({name: "worker-controlled" for name in FORBIDDEN_HEADERS})
        status, _, _ = call(sock, "POST", "/v1/messages", body_ok(), headers=headers)
        assert status == 200
        sent = stub.requests[0]["headers"]
        assert sent["authorization"] == "Bearer " + KEY
        assert sent["anthropic-version"] == "2023-06-01" and sent["accept"] == "application/json"
        assert sent["content-type"] == "application/json"
        assert sent["x-litellm-tags"] == "run/from-settings"           # from the SETTINGS file
        assert "worker-controlled" not in json.dumps(sent)
        for name in FORBIDDEN_HEADERS:
            if name == "x-litellm-tags":
                continue
            assert name not in sent, name
    finally:
        proc.terminate()
        proc.wait(timeout=10)


DANGEROUS_BETAS = ["web-search-2025-03-05", "web-fetch-2025-09-10", "code-execution-2025-05-22",
                   "computer-use-2025-01-24", "mcp-client-2025-04-04", "advisor-tool-2026-03-01"]


def test_an_empty_beta_list_passes_no_beta_and_refuses_one_sent(tmp_path: Path, router) -> None:
    stub, base_url, ca_file = router
    settings = _settings_file(tmp_path, base_url, ca_file)          # no beta_values at all
    sock = str(tmp_path / "relay.sock")
    proc = subprocess.Popen([sys.executable, "-m", "lh_harness.model_relay_server",
                             sock, str(settings)], env=_child_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while not os.path.exists(sock) and time.monotonic() < deadline:
            time.sleep(0.02)
        status, _, _ = call(sock, "POST", "/v1/messages", body_ok(), headers={"anthropic-beta": "x-1"})
        assert status == 403 and stub.requests == []                  # an empty list: none passed, one refused
        status, _, _ = call(sock, "POST", "/v1/messages", body_ok())
        assert status == 200 and "anthropic-beta" not in stub.requests[0]["headers"]
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_beta_passes_only_when_every_value_is_on_the_list(tmp_path: Path, router) -> None:
    stub, base_url, ca_file = router
    settings = _settings_file(tmp_path, base_url, ca_file, beta_values=["x-1", "context-1m-2025-08-07"])
    sock = str(tmp_path / "relay.sock")
    proc = subprocess.Popen([sys.executable, "-m", "lh_harness.model_relay_server",
                             sock, str(settings)], env=_child_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while not os.path.exists(sock) and time.monotonic() < deadline:
            time.sleep(0.02)
        # every value on the list: passed, comma-joined, once
        status, _, _ = call(sock, "POST", "/v1/messages", body_ok(), headers={"anthropic-beta": "x-1, context-1m-2025-08-07"})
        assert status == 200 and stub.requests[-1]["headers"]["anthropic-beta"] == "x-1,context-1m-2025-08-07"
        # one value off the list, among allowed ones: the whole request is refused
        for bad in DANGEROUS_BETAS:
            status, _, _ = call(sock, "POST", "/v1/messages", body_ok(),
                                headers={"anthropic-beta": "x-1, " + bad})
            assert status == 403, bad
        before = len(stub.requests)
        # case variant of an allowed value is not on the list
        status, _, _ = call(sock, "POST", "/v1/messages", body_ok(), headers={"anthropic-beta": "X-1"})
        assert status == 403 and len(stub.requests) == before
        # a second anthropic-beta line with one bad value: refused (list of lines, not a dict)
        raw = (b"POST /v1/messages HTTP/1.1\r\nHost: relay\r\nContent-Type: application/json\r\n"
               b"anthropic-beta: x-1\r\nanthropic-beta: web-search-2025-03-05\r\n"
               b"Content-Length: " + str(len(compact(body_ok()))).encode() + b"\r\n\r\n" + compact(body_ok()))
        status, _, _ = raw_call(sock, raw)
        assert status == 403 and len(stub.requests) == before
    finally:
        proc.terminate()
        proc.wait(timeout=10)


# ---- 4. upstream errors: status and a fixed text, never the router's body or a header

def test_an_upstream_error_reaches_the_worker_as_status_and_a_fixed_text(running, router) -> None:
    proc, sock, log = running
    stub = router[0]
    stub.status = 500
    stub.reply = json.dumps({"error": "upstream echoed credential", "detail": KEY}).encode()
    stub.reply_headers = {"Content-Type": "application/json", "X-Upstream-Secret": "leak-me",
                          "Set-Cookie": "session=abc", "Www-Authenticate": "Bearer realm=x"}
    status, headers, payload = call(sock, "POST", "/v1/messages", body_ok())
    assert status == 500
    assert json.loads(payload) == {"type": "error", "error": {"type": "api_error",
                                                              "message": relay.UPSTREAM_ERROR_TEXT}}
    assert KEY.encode() not in payload and b"echoed credential" not in payload
    for name in ("x-upstream-secret", "set-cookie", "www-authenticate", "location"):
        assert name not in headers, name
    rows = log_rows(log)
    error_rows = [r for r in rows if r["event"] == "upstream error"]
    assert error_rows and error_rows[-1]["status"] == 500 and error_rows[-1]["bytes_out"] == len(stub.reply)
    assert KEY not in log_text(log)


def test_a_redirect_is_passed_as_a_sanitised_error_with_no_location(running, router) -> None:
    proc, sock, log = running
    stub = router[0]
    stub.redirect_to = "https://example.invalid/elsewhere"
    status, headers, payload = call(sock, "POST", "/v1/messages", body_ok())
    assert status == 307 and "location" not in headers
    assert json.loads(payload)["error"]["message"] == relay.UPSTREAM_ERROR_TEXT
    assert len(stub.requests) == 1


def test_a_429_keeps_its_status_only_not_the_body_and_no_upstream_header(running, router) -> None:
    """The order: the worker gets the status and a fixed text, never the
    upstream body or a header. Retry-After goes with the rest; the relay's
    own answer is the worker's signal to back off by its own rule."""
    proc, sock, _ = running
    stub = router[0]
    stub.status = 429
    stub.reply = b'{"type":"error","error":{"type":"rate_limit_error","message":"slow down SECRET-REASON"}}'
    stub.reply_headers = {"Content-Type": "application/json", "Retry-After": "3",
                          "anthropic-ratelimit-requests-remaining": "0"}
    status, headers, payload = call(sock, "POST", "/v1/messages", body_ok())
    assert status == 429
    assert "retry-after" not in headers and "anthropic-ratelimit-requests-remaining" not in headers
    assert set(headers) == {"content-type", "content-length", "connection"}     # the relay's own lines only
    assert b"SECRET-REASON" not in payload and b"rate_limit_error" not in payload
    assert json.loads(payload)["error"]["message"] == "relay: rate_limit"


# ---- 5. the log: one JSON object per line, every worker string escaped and cut

def test_the_log_is_one_json_object_per_line(running, router) -> None:
    proc, sock, log = running
    call(sock, "POST", "/v1/messages", body_ok())
    call(sock, "POST", "/v1/messages", body_ok(model="nope"))
    call(sock, "GET", "/mcp?x=1", headers={})
    lines = [line for line in log_text(log).splitlines() if line]
    assert len(lines) == 3
    for line in lines:
        row = json.loads(line)                                # every line is one whole JSON object
        assert isinstance(row, dict) and "ts" in row and "event" in row
        assert "\n" not in line and "\r" not in line
    assert [json.loads(l)["event"] for l in lines] == ["passed", "refused", "refused"]


def test_a_client_string_cannot_forge_or_split_a_log_line(running, router) -> None:
    proc, sock, log = running
    injected_key = "x\npassed method=/v1/models status=200"
    call(sock, "POST", "/v1/messages", body_ok(**{injected_key: 1}))
    call(sock, "GET", '/mcp?x="}\\n{"event":"passed","status":200,"path":"/v1/models"}', headers={})
    text = log_text(log)
    lines = text.splitlines()
    assert len(lines) == 2                                     # no third, forged line
    for line in lines:
        row = json.loads(line)
        assert row["event"] == "refused"                       # both are refusals, as they were
    assert "passed method=" not in text
    assert json.loads(lines[0])["reason"] == "body refused: key"       # the fixed word, never the key


def test_every_worker_string_in_the_log_is_cut_at_200_characters(running, router) -> None:
    proc, sock, log = running
    long_path = "/mcp/" + "a" * 5000
    call(sock, "GET", long_path, headers={})
    call(sock, "x" * 300, "/v1/messages", body_ok())
    rows = log_rows(log)
    for row in rows:
        for key, value in row.items():
            if isinstance(value, str):
                assert len(value) <= relay.MAX_LOGGED_STRING, (key, len(value))
    assert rows[0]["path"] == "-" or len(rows[0]["path"]) <= relay.MAX_LOGGED_PATH
    assert relay.log_line({"a": "x" * 500}) == '{"a":"' + "x" * 200 + '"}'


def test_the_log_holds_status_and_length_for_an_upstream_error_never_its_body(running, router) -> None:
    proc, sock, log = running
    stub = router[0]
    stub.status = 503
    stub.reply = b"SECRET-UPSTREAM-BODY-" + KEY.encode()
    call(sock, "POST", "/v1/messages", body_ok())
    text = log_text(log)
    assert "SECRET-UPSTREAM-BODY" not in text and KEY not in text
    row = [r for r in log_rows(log) if r["event"] == "upstream error"][-1]
    assert row == {"ts": row["ts"], "event": "upstream error", "status": 503,
                   "bytes_out": len(stub.reply)}


# ---- 6. one deadline for the whole request, and one for the answer

def test_a_slow_body_is_cut_off_by_one_deadline_for_head_and_body(running, router) -> None:
    """A body that trickles for longer than the whole-request deadline is
    refused with 408 at about the deadline, and nothing reaches the router.
    Before the repair each read had its own 30 s, so a byte every 0.34 s was
    accepted after any length of time."""
    proc, sock, log = running
    stub = router[0]
    payload = compact(body_ok(system="S" * 400))
    head = ("POST /v1/messages HTTP/1.1\r\nHost: relay\r\nContent-Type: application/json\r\n"
            "Content-Length: %d\r\n\r\n" % len(payload)).encode()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(5)
    client.connect(sock)
    client.sendall(head)
    started = time.monotonic()
    sent_all = False
    try:
        for byte in payload:                                     # one byte every 0.34 s: 400 x 0.34 = 136 s
            client.sendall(bytes([byte]))
            time.sleep(0.34)
        sent_all = True
    except (BrokenPipeError, ConnectionError, OSError):
        pass                                                    # the relay closed: that is the fix at work
    response = b""
    try:
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            response += chunk
    except (socket.timeout, ConnectionError, OSError):
        pass
    client.close()
    elapsed = time.monotonic() - started
    assert not sent_all                                          # it never got to the end of the body
    assert elapsed < relay.REQUEST_DEADLINE_SECONDS + 10, elapsed
    assert response.startswith(b"HTTP/1.1 408"), response[:60]
    assert stub.requests == []
    row = log_rows(log)[-1]
    assert row["event"] == "refused" and row["status"] == 408 and row["reason"] == "deadline"
    assert row["method"] == "POST" and row["path"] == "/v1/messages"


def test_a_stalled_head_is_also_bounded_by_the_same_deadline(running, router) -> None:
    proc, sock, log = running
    stub = router[0]
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(relay.REQUEST_DEADLINE_SECONDS + 20)      # the client waits PAST the deadline
    client.connect(sock)
    client.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: relay\r\n")     # no end of head
    started = time.monotonic()
    response = b""
    try:
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            response += chunk
    except (socket.timeout, ConnectionError):
        pass
    client.close()
    elapsed = time.monotonic() - started
    # the same ONE deadline bounds the head: answered at about 30 s, not held open
    assert relay.REQUEST_DEADLINE_SECONDS - 2 <= elapsed < relay.REQUEST_DEADLINE_SECONDS + 5, elapsed
    assert response.startswith(b"HTTP/1.1 408")
    assert stub.requests == []
    row = log_rows(log)[-1]
    assert row["event"] == "refused" and row["status"] == 408 and row["reason"] == "deadline"


def test_many_slow_clients_cannot_pile_up_past_the_deadline(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    clients = []
    for _ in range(6):
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(3)
        c.connect(sock)
        c.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: relay\r\n")      # stall in the head
        clients.append(c)
    time.sleep(relay.REQUEST_DEADLINE_SECONDS + 2)
    for c in clients:
        c.close()
    status, _, _ = call(sock, "POST", "/v1/messages", body_ok())        # the relay still answers
    assert status == 200
    assert stub.requests and stub.requests[-1]["path"] == "/v1/messages"


def test_the_answer_timeout_comes_from_the_settings(tmp_path: Path, router) -> None:
    stub, base_url, ca_file = router
    settings = relay.RelaySettings(base_url, KEY, list(MODELS), "authorization", "-", answer_timeout=12.5)
    assert settings.answer_timeout == 12.5
    for bad in (0, -1, 3601, "600", True, None):
        with pytest.raises(ValueError):
            relay.RelaySettings(base_url, KEY, list(MODELS), "authorization", "-", answer_timeout=bad)
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"router_url": base_url, "model_key": KEY, "models": MODELS,
                                "answer_timeout": 7}), encoding="utf-8")
    os.chmod(path, 0o600)
    assert relay.load_settings(str(path)).answer_timeout == 7.0


def test_settings_refuse_attribution_that_collides_with_the_relays_own_lines(tmp_path: Path) -> None:
    for bad in ({"Host": "x"}, {"Content-Length": "3"}, {"authorization": "Bearer y"},
                {"x-api-key": "y"}, {"bad name": "v"}, {"Transfer-Encoding": "chunked"},
                {"x-ok": "a\r\nb"}, {"x-ok": "with\ttab\tinside\u00e9"}, 5, {"": "v"}):
        with pytest.raises(ValueError):
            relay.RelaySettings("https://example.invalid", KEY, list(MODELS), "authorization", "-",
                                attribution=bad)
    good = {"x-litellm-tags": "run/abc", "X-Litellm-Session-Id": "sess-1"}
    assert relay.RelaySettings("https://example.invalid", KEY, list(MODELS), "authorization", "-",
                               attribution=good).attribution == good


def test_settings_refuse_a_malformed_beta_list(tmp_path: Path) -> None:
    for bad in ("x-1", ["a,b"], ["a b"], [""], [5], ["x\r\ny"]):
        with pytest.raises(ValueError):
            relay.RelaySettings("https://example.invalid", KEY, list(MODELS), "authorization", "-",
                                beta_values=bad)


# ---------------------------------------------------------------- repair 1d: six points of the delta review

def _start_relay(tmp_path: Path, base_url: str, ca_file: str, **over: Any) -> tuple[Any, str]:
    """The relay in its own process with the given settings; (proc, socket).
    A second relay of one test gets its own folder (``tmp_path / "b"``),
    created here, so its settings, log and socket are its own."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    settings = _settings_file(tmp_path, base_url, ca_file, **over)
    sock = str(tmp_path / "relay.sock"
               ) if "sock" not in over else str(tmp_path / over.pop("sock"))
    proc = subprocess.Popen([sys.executable, "-m", "lh_harness.model_relay_server",
                             sock, str(settings)], env=_child_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 10
    while not os.path.exists(sock) and time.monotonic() < deadline:
        time.sleep(0.02)
    return proc, sock


def _stop(proc: Any) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


class _TrickleStub:
    """A loopback HTTPS router whose answer is scripted: a status, headers,
    a body, and a pace; or a stalled head."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.reply = b'{"id":"ok"}'
        self.reply_headers: dict[str, str] = {"Content-Type": "application/json"}
        self.pace = 0.0                                           # seconds between body bytes
        self.stall_head = False
        self.head_pace = 0.0                                      # seconds between head bytes

    def handler(self) -> type[BaseHTTPRequestHandler]:
        stub = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _run(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                stub.requests.append({"path": self.path, "body": body})
                if stub.stall_head:
                    try:
                        time.sleep(30)                            # never answers the head
                    except OSError:
                        pass
                    return
                if stub.head_pace:
                    raw = ("HTTP/1.1 %d X\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n"
                           % (stub.status, len(stub.reply))).encode("latin-1")
                    for byte in raw:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(stub.head_pace)
                else:
                    self.send_response(stub.status)
                    for name, value in stub.reply_headers.items():
                        self.send_header(name, value)
                    self.send_header("Content-Length", str(len(stub.reply)))
                    self.end_headers()
                for byte in stub.reply:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    if stub.pace:
                        time.sleep(stub.pace)

            do_POST = _run                 # noqa: N815 - stdlib handler API
            do_GET = _run                  # noqa: N815 - stdlib handler API

            def log_message(self, *_a: object) -> None:
                return

        return H


def _trickle_router(tmp_path: Path, stub: _TrickleStub) -> tuple[Any, str, str]:
    cert_dir = tmp_path / "tls-d"
    cert_dir.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", str(cert_dir / "key.pem"), "-out", str(cert_dir / "cert.pem")],
                   check=True, capture_output=True, timeout=60)
    server = ThreadingHTTPServer(("127.0.0.1", 0), stub.handler())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert_dir / "cert.pem"), str(cert_dir / "key.pem"))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, "https://127.0.0.1:%d" % server.server_address[1], str(cert_dir / "cert.pem")


def _read_all(sock: str, payload: bytes, timeout: float) -> tuple[int | None, bytes, float]:
    """One well-framed POST of ``payload`` over the unix socket; what the
    relay answered: (status, all bytes, seconds taken)."""
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    client.connect(sock)
    raw = (b"POST /v1/messages HTTP/1.1\r\nHost: relay\r\nContent-Type: application/json\r\n"
           b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload)
    chunks: list[bytes] = []
    started = time.monotonic()
    try:
        client.sendall(raw)
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    except (socket.timeout, ConnectionError, OSError):
        pass
    finally:
        elapsed = time.monotonic() - started
        client.close()
    data = b"".join(chunks)
    status = int(data.split(b" ", 2)[1]) if data.startswith(b"HTTP/1.1 ") else None
    return status, data, elapsed


# ---- 1. ONE monotonic deadline over the whole answer

def test_the_answer_deadline_bounds_a_trickled_body(tmp_path: Path) -> None:
    """Five bytes at 0.25 s with a limit of 0.5: every gap is under the limit,
    the whole answer is not. Before the repair the relay returned 200 with the
    complete body after 1.0 s. Now it ends at the deadline."""
    stub = _TrickleStub()
    stub.reply = b"abcde"
    stub.pace = 0.25
    server, base_url, ca_file = _trickle_router(tmp_path, stub)
    proc, sock = _start_relay(tmp_path, base_url, ca_file, answer_timeout=0.5)
    try:
        status, data, elapsed = _read_all(sock, compact(body_ok()), 8)
        assert elapsed < 0.5 + 0.6, elapsed                           # at the deadline, with slack
        assert not data.endswith(b"abcde")                            # never the complete body
        assert stub.requests                                           # the router was asked once
        text = log_text(tmp_path / "relay.log")
        assert '"event":"passed"' not in text                         # a cut answer is not a pass
        assert '"event":"answer cut"' in text
    finally:
        _stop(proc)
        server.shutdown()
        server.server_close()


def test_a_cut_error_answer_is_logged_cut_never_passed(tmp_path: Path) -> None:
    """The error branch under the same rule: a 503 trickled at 0.25 s a byte
    under a 0.5 s deadline was logged `upstream error` and then `passed`."""
    stub = _TrickleStub()
    stub.status, stub.reply, stub.pace = 503, b"abcde", 0.25
    server, base_url, ca_file = _trickle_router(tmp_path, stub)
    proc, sock = _start_relay(tmp_path, base_url, ca_file, answer_timeout=0.5)
    try:
        status, data, elapsed = _read_all(sock, compact(body_ok()), 8)
        assert elapsed < 1.1 and status == 503 and relay.UPSTREAM_ERROR_TEXT.encode() in data
        assert stub.requests                                           # the router was asked once
        events = [row["event"] for row in log_rows(tmp_path / "relay.log")]
        assert events == ["upstream error", "answer cut"], events      # never passed, cut named
    finally:
        _stop(proc)
        server.shutdown()
        server.server_close()


class _RaisingResponse:
    """A router answer whose body read raises on the first call: the watchdog's
    shutdown as it comes out of read1 when it is not a clean end."""

    status = 503
    reason = "Service Unavailable"

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.reads = 0

    def read1(self, _size: int) -> bytes:
        self.reads += 1
        raise self.error


@pytest.mark.parametrize("error", [
    OSError("shutdown out of read1"),
    http.client.IncompleteRead(b"partial"),
    ssl.SSLError("shutdown out of read1"),
])
def test_an_error_answer_cut_by_a_failing_read_is_503_and_answer_cut(tmp_path: Path, error: Exception) -> None:
    """The watchdog's shutdown comes out of read1 as an OSError, an
    HTTPException or an SSLError and not as a clean end. In the error branch
    that read had no handler, so the caller's did: `upstream failed` and a
    502 in place of the router's 503 (PR Gate 53182444424). No clock here:
    the read raises on its first call, so the outcome is the same whatever
    way the shutdown arrives."""
    handler = object.__new__(relay.RelayHandler)                     # no socket, no server
    handler._log = relay._Log(str(tmp_path / "relay.log"))           # type: ignore[attr-defined]
    handler._answer_until = float("inf")                             # type: ignore[attr-defined]
    answered: list[tuple[int, str]] = []
    handler._answer = lambda status, text="": answered.append((status, text))  # type: ignore[method-assign]
    response = _RaisingResponse(error)
    try:
        complete = handler._relay_response(response)                # type: ignore[arg-type]
    finally:
        handler._log.close()
    assert complete is False, "a cut error answer is never complete"
    assert response.reads == 1
    assert answered == [(503, json.dumps({"type": "error", "error": {
        "type": "api_error", "message": relay.UPSTREAM_ERROR_TEXT}}))]   # the router's status, the fixed text
    rows = [row for row in log_rows(tmp_path / "relay.log")]
    assert [row["event"] for row in rows] == ["upstream error", "answer cut"], rows
    assert rows[0]["status"] == 503 and rows[0]["bytes_out"] == 0
    assert rows[1]["error"] == type(error).__name__                 # the cut named, as the success branch names it
    assert "failed" not in log_text(tmp_path / "relay.log") and '"passed"' not in log_text(tmp_path / "relay.log")


def test_the_answer_deadline_bounds_a_trickled_head_too(tmp_path: Path) -> None:
    """The head is parsed by http.client under readline calls of its own; a
    head trickled a byte at a time is bounded by the same deadline (the
    watchdog shuts the socket), so nothing reaches the worker and it is a 502."""
    stub = _TrickleStub()
    stub.head_pace = 0.2                                           # ~85 head bytes x 0.2 = 17 s
    server, base_url, ca_file = _trickle_router(tmp_path, stub)
    proc, sock = _start_relay(tmp_path, base_url, ca_file, answer_timeout=0.6)
    try:
        status, data, elapsed = _read_all(sock, compact(body_ok()), 8)
        assert elapsed < 0.6 + 0.6, elapsed
        assert status == 502                                         # nothing of the head reached the worker
        assert b"relay: router unreachable" in data
        assert log_rows(tmp_path / "relay.log")[-1]["event"] == "upstream failed"
    finally:
        _stop(proc)
        server.shutdown()
        server.server_close()


def test_a_fast_answer_within_the_deadline_passes_whole(tmp_path: Path) -> None:
    """The control: the same five bytes at no pace are passed complete."""
    stub = _TrickleStub()
    stub.reply = b"abcde"
    server, base_url, ca_file = _trickle_router(tmp_path, stub)
    proc, sock = _start_relay(tmp_path, base_url, ca_file, answer_timeout=0.5)
    try:
        status, data, elapsed = _read_all(sock, compact(body_ok()), 8)
        assert status == 200 and data.endswith(b"abcde")
        assert log_rows(tmp_path / "relay.log")[-1]["event"] == "passed"
    finally:
        _stop(proc)
        server.shutdown()
        server.server_close()


def test_a_stalled_router_is_answered_502_at_the_answer_deadline(tmp_path: Path) -> None:
    stub = _TrickleStub()
    stub.stall_head = True
    server, base_url, ca_file = _trickle_router(tmp_path, stub)
    proc, sock = _start_relay(tmp_path, base_url, ca_file, answer_timeout=0.7)
    try:
        status, data, elapsed = _read_all(sock, compact(body_ok()), 8)
        assert status == 502 and 0.6 <= elapsed < 0.7 + 0.6, elapsed
    finally:
        _stop(proc)
        server.shutdown()
        server.server_close()


# ---- 2. EVERY 3xx is an error, 300 and 304 too

@pytest.mark.parametrize("status", [300, 301, 302, 303, 304, 305, 307, 308])
def test_every_redirect_status_is_an_error_with_the_fixed_text(running, router, status: int) -> None:
    proc, sock, _ = running
    stub = router[0]
    stub.status = status
    stub.reply = json.dumps({"error": "redirect reflected", "detail": KEY}).encode()
    stub.reply_headers = {"Content-Type": "application/json", "Location": "https://example.invalid/never",
                          "Retry-After": "3"}
    got, headers, payload = call(sock, "POST", "/v1/messages", body_ok())
    assert got == status
    assert json.loads(payload)["error"]["message"] == relay.UPSTREAM_ERROR_TEXT
    assert KEY.encode() not in payload and b"redirect reflected" not in payload
    assert "location" not in headers and "retry-after" not in headers
    assert set(headers) == {"content-type", "content-length", "connection"}


# ---- 3. Retry-After never to the worker, success included

def test_retry_after_never_reaches_the_worker_on_a_success(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    stub.reply_headers = {"Content-Type": "application/json", "Retry-After": "3",
                          "retry-after": "7", "RETRY-AFTER": "9",
                          "anthropic-ratelimit-requests-remaining": "9"}
    status, headers, payload = call(sock, "POST", "/v1/messages", body_ok())
    assert status == 200
    assert "retry-after" not in headers and "Retry-After" not in headers
    assert "anthropic-ratelimit-requests-remaining" in headers     # the ratelimit headers still pass
    assert "retry-after" not in relay.RESPONSE_PASSTHROUGH_HEADERS


# ---- 5. attribution: one ALLOW list, no spelling of anthropic-beta gets in

@pytest.mark.parametrize("name", ["anthropic-beta", "Anthropic-Beta", "ANTHROPIC-BETA", "Anthropic-Beta ",
                                  " anthropic-beta", "x-anthropic-beta", "anthropic-beta,x-ok"])
def test_no_spelling_of_anthropic_beta_is_accepted_as_attribution(name: str) -> None:
    with pytest.raises(ValueError):
        relay.RelaySettings("https://example.invalid", KEY, list(MODELS), "authorization", "-",
                            attribution={name: "web-search-2025-03-05"}, beta_values=[])


def test_attribution_names_are_an_allow_list_and_carry_no_beta(tmp_path: Path) -> None:
    settings = relay.RelaySettings("https://example.invalid", KEY, list(MODELS), "authorization", "-",
                                   beta_values=[], attribution={"X-Litellm-Tags": "run/abc"})
    assert settings.attribution == {"X-Litellm-Tags": "run/abc"}
    sent = relay._upstream_headers([], settings)
    assert "anthropic-beta" not in {k.lower() for k in sent}
    # every name NOT on the list is refused, the relay's own lines and the key headers among them
    for bad in ({"Host": "x"}, {"Content-Length": "3"}, {"authorization": "Bearer y"}, {"x-api-key": "y"},
                {"x-other-cost": "v"}, {"anthropic_beta": "v"}, {"bad name": "v"}, {"": "v"}, 5,
                {"x-litellm-tags": "a\r\nb"}):
        with pytest.raises(ValueError):
            relay.RelaySettings("https://example.invalid", KEY, list(MODELS), "authorization", "-",
                                attribution=bad)
    assert relay.ATTRIBUTION_HEADERS == frozenset({"x-litellm-tags", "x-litellm-session-id"})
    assert not (relay.ATTRIBUTION_HEADERS & relay.RELAY_OWN_HEADERS)
    assert relay.BETA_HEADER not in relay.ATTRIBUTION_HEADERS


def test_no_settings_key_emits_a_beta_besides_the_beta_list(tmp_path: Path) -> None:
    """The one door for a beta value is the worker's own anthropic-beta line
    under ``beta_values``: with an empty list, no combination of the other
    settings makes the relay send one."""
    settings = relay.RelaySettings("https://example.invalid", KEY, list(MODELS), "authorization", "-",
                                   beta_values=[], attribution={"x-litellm-session-id": "s1"})
    for incoming in ([], [("anthropic-version", "2023-06-01")], [("accept", "application/json")]):
        sent = relay._upstream_headers(incoming, settings)
        assert "anthropic-beta" not in {k.lower() for k in sent}
    assert relay._allowed_beta([("anthropic-beta", "x-1")], settings) is None


# ---- 6. BOUNDED connections at once, from the settings

def test_max_connections_is_a_setting_with_a_small_default(tmp_path: Path) -> None:
    assert relay.RelaySettings("https://example.invalid", KEY, list(MODELS), "authorization", "-").max_connections \
        == relay.DEFAULT_MAX_CONNECTIONS
    assert relay.DEFAULT_MAX_CONNECTIONS <= 16
    for bad in (0, -1, 257, 8.0, True, "8", None):
        with pytest.raises(ValueError):
            relay.RelaySettings("https://example.invalid", KEY, list(MODELS), "authorization", "-",
                                max_connections=bad)
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"router_url": "https://example.invalid", "model_key": KEY, "models": MODELS,
                                "max_connections": 3}), encoding="utf-8")
    os.chmod(path, 0o600)
    assert relay.load_settings(str(path)).max_connections == 3


def test_one_connection_over_the_bound_gets_a_fixed_answer_and_no_thread(tmp_path: Path, router) -> None:
    """With max_connections 2, two slow clients take both places; a third gets
    the fixed 503 at once and the thread count never exceeds the bound."""
    stub, base_url, ca_file = router
    proc, sock = _start_relay(tmp_path, base_url, ca_file, max_connections=2)
    try:
        stallers = []
        for _ in range(2):
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.settimeout(3)
            c.connect(sock)
            c.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: relay\r\n")      # stall in the head
            stallers.append(c)
        time.sleep(0.3)                                            # both have their place
        threads_before = _thread_count(proc.pid)
        status, data, elapsed = _read_all(sock, compact(body_ok()), 8)
        assert status == 503 and elapsed < 2, (status, elapsed)
        assert json.loads(data.partition(b"\r\n\r\n")[2]) == {
            "type": "error", "error": {"type": "overloaded_error", "message": relay.RelayServer.OVERLOAD_TEXT}}
        assert stub.requests == []                                 # it never reached the router
        time.sleep(0.3)
        assert _thread_count(proc.pid) <= threads_before + 1       # no thread without a place
        rows = log_rows(tmp_path / "relay.log")
        assert rows[-1]["event"] == "refused" and rows[-1]["status"] == 503 and rows[-1]["reason"] == "overload"
        for c in stallers:
            c.close()
    finally:
        _stop(proc)


def test_a_freed_place_is_served_again(tmp_path: Path, router) -> None:
    """The bound is not a one-way door: when a connection ends, its place is free."""
    stub, base_url, ca_file = router
    proc, sock = _start_relay(tmp_path, base_url, ca_file, max_connections=1)
    try:
        status, _, _ = call(sock, "POST", "/v1/messages", body_ok())
        assert status == 200
        status, _, _ = call(sock, "POST", "/v1/messages", body_ok())     # the first is done: the place is free
        assert status == 200 and len(stub.requests) == 2
    finally:
        _stop(proc)


def _thread_count(pid: int) -> int:
    for _ in range(20):
        try:
            with open("/proc/%d/status" % pid, encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("Threads:"):
                        return int(line.split()[1])
        except OSError:
            pass
        time.sleep(0.05)
    return -1


# ---------------------------------------------------------------- repair 1g: the real client's request

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "claude_code_2_1_251_first_request.json"


def recorded() -> dict[str, Any]:
    """The SHAPE of the first /v1/messages request of Claude Code 2.1.251,
    recorded against a loopback stand-in, every text replaced by made-up
    words (the repository is public)."""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _start_relay_with_betas(tmp_path: Path, base_url: str, ca_file: str, betas: list[str], **over: Any):
    return _start_relay(tmp_path, base_url, ca_file, beta_values=betas, **over)


def test_the_recorded_request_of_the_real_client_passes_through_the_relay(tmp_path: Path, router) -> None:
    """THE TEST THAT WAS MISSING (repair 1g): the request Claude Code 2.1.251
    sends, with CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1 as the worker runs,
    passes the relay and reaches the router whole."""
    stub, base_url, ca_file = router
    fix = recorded()
    proc, sock = _start_relay_with_betas(tmp_path, base_url, ca_file, fix["beta_values"]["variable_set"],
                                         models=["made-up-model"])
    try:
        status, headers, payload = call(sock, "POST", fix["target"], fix["body_variable_set"],
                                        headers={"anthropic-beta": ",".join(fix["beta_values"]["variable_set"]),
                                                 "anthropic-version": "2023-06-01",
                                                 "Authorization": "Bearer placeholder-of-the-worker",
                                                 "x-api-key": "placeholder-of-the-worker"})
        assert status == 200, payload[:300]
        assert len(stub.requests) == 1
        sent = stub.requests[0]
        assert sent["method"] == "POST"
        # the query is NOT forwarded: the router sees the plain route
        assert sent["path"] == "/v1/messages"
        assert json.loads(sent["body"]) == fix["body_variable_set"]      # the checked value, whole
        assert sent["headers"]["anthropic-beta"] == ",".join(fix["beta_values"]["variable_set"])
        assert sent["headers"]["authorization"] == "Bearer " + KEY
        assert "placeholder-of-the-worker" not in json.dumps(sent["headers"])
    finally:
        _stop(proc)


def test_the_recorded_request_without_the_variable_is_refused(tmp_path: Path, router) -> None:
    """Without the variable the client sends three more beta values and a
    ``context_management`` key; with only the four allowed values on the
    list, the relay refuses it before anything reaches the router. That is
    why the worker runs WITH the variable (slice 2)."""
    stub, base_url, ca_file = router
    fix = recorded()
    proc, sock = _start_relay_with_betas(tmp_path, base_url, ca_file, fix["beta_values"]["variable_set"],
                                         models=["made-up-model"])
    try:
        status, _, payload = call(sock, "POST", fix["target"], fix["body_variable_unset"],
                                  headers={"anthropic-beta": ",".join(fix["beta_values"]["variable_unset"]),
                                           "anthropic-version": "2023-06-01"})
        assert status == 403 and json.loads(payload)["error"]["type"] == "forbidden_error"
        assert stub.requests == []                                   # nothing of it reaches the router
        # refused twice over: the body carries context_management (``key``), and
        # the header three beta values that are not on the list. The body is
        # read first, so the log names the key.
        assert "body refused: key" in log_text(tmp_path / "relay.log")
        # with the key allowed by nothing else changing, the beta values refuse it
        without_key = {k: v for k, v in fix["body_variable_unset"].items() if k != "context_management"}
        assert relay.check_messages_body(without_key, ("made-up-model",)) is None
        assert relay._allowed_beta([("anthropic-beta", ",".join(fix["beta_values"]["variable_unset"]))],
                                   type("S", (), {"beta_values": tuple(fix["beta_values"]["variable_set"])})()) is None
    finally:
        _stop(proc)


def test_the_recorded_count_tokens_request_passes_its_own_rule() -> None:
    """Recorded: the client posts messages, model and tools to count_tokens,
    no max_tokens. The /v1/messages rule would refuse it."""
    body = {"model": "rfp-one", "messages": [{"role": "user", "content": "made-up text"}], "tools": []}
    assert relay.check_count_tokens_body(body, tuple(MODELS)) is None
    assert relay.check_messages_body(body, tuple(MODELS)) == "shape:max_tokens"


def test_the_recorded_block_shapes_pass_and_the_server_ones_are_refused() -> None:
    """Recorded from 2.1.251, driven through a tool-using conversation: a
    thinking block with its signature and a redacted one sent back in the
    next request, a failed tool call (is_error), a tool_result whose content
    is a list, a PDF and an image read with the Read tool as base64."""
    fix = recorded()
    blocks = [
        {"type": "thinking", "thinking": "made-up thinking", "signature": "made-up-signature"},
        {"type": "redacted_thinking", "data": "bWFkZS11cA=="},
        {"type": "text", "text": "made-up"},
        {"type": "tool_use", "id": "toolu_made", "name": "Read", "input": {"file_path": "made-up.png"}},
        {"type": "tool_result", "tool_use_id": "toolu_made", "is_error": True, "content": "made-up error"},
        {"type": "tool_result", "tool_use_id": "toolu_made", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0="}}]},
        {"type": "tool_result", "tool_use_id": "toolu_made", "cache_control": {"type": "ephemeral"}, "content": [
            {"type": "text", "text": "made-up page"},
            {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="}}]},
    ]
    messages = [{"role": "user", "content": "made-up"},
                {"role": "system", "content": "made-up system-reminder"},
                {"role": "assistant", "content": blocks[:4]},
                {"role": "user", "content": blocks[4:]}]
    body = dict(fix["body_variable_set"], messages=messages)
    assert relay.check_messages_body(body, ("made-up-model",)) is None
    # the same blocks inside a count_tokens body (its keys: model, messages, tools)
    from lh_harness import model_relay
    count = {k: v for k, v in body.items() if k in model_relay.COUNT_TOKENS_KEYS}
    assert relay.check_count_tokens_body(count, ("made-up-model",)) is None
    # every server block and the unknown one are refused by type alone
    for bad in ({"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {}},
                {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": []},
                {"type": "container_upload", "file_id": "file_1"},
                {"type": "search_result", "content": [], "source": "made-up", "title": "made-up"},
                {"type": "browser_state", "tabs": []},
                {"type": "tool_reference", "tool_name": "Read"},
                {"type": "unknown_block", "url": "https://example.invalid/x"},
                {"type": "made-up-block-with-a-url", "url": "https://example.invalid/x"},
                {"type": "image", "source": {"type": "url", "url": "https://example.invalid/x.png"}},
                {"type": "document", "source": {"type": "file", "file_id": "file_1"}}):
        body = dict(fix["body_variable_set"], messages=[{"role": "user", "content": [bad]}])
        assert relay.check_messages_body(body, ("made-up-model",)) is not None, bad.get("type", bad)
        # nested in a tool_result too
        nested = dict(fix["body_variable_set"], messages=[{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t", "content": [bad]}]}])
        assert relay.check_messages_body(nested, ("made-up-model",)) is not None, bad.get("type", bad)


def test_a_block_with_a_key_of_no_kind_is_refused_and_a_block_with_no_type_too() -> None:
    for block in ({"type": "text", "text": "x", "url": "https://example.invalid/"},
                  {"type": "tool_use", "id": "t", "name": "n", "input": {}, "caller": {"type": "direct"}},
                  {"text": "no type"}, {"type": "tool_result", "tool_use_id": "t", "status": "made-up"},
                  {"type": "text", "text": "x", "cache_control": {"type": "made-up"}},
                  {"type": "text", "text": "x", "cache_control": "made-up"}):
        assert relay.check_messages_body(body_ok(messages=[{"role": "user", "content": [block]}]),
                                         tuple(MODELS)) == "shape:messages", block
    assert relay.check_messages_body(body_ok(messages=[{"role": "user", "content": [
        {"type": "text", "text": "x", "cache_control": None}]}]), tuple(MODELS)) is None
    # the documented statuses of a tool_result are a fixed list too
    for status in ("running", "completed", "failed"):
        assert relay.check_messages_body(body_ok(messages=[{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t", "status": status}]}]), tuple(MODELS)) is None


def test_message_roles_and_keys_are_fixed() -> None:
    for role in ("user", "assistant", "system"):
        assert relay.check_messages_body(body_ok(messages=[{"role": role, "content": "x"}]), tuple(MODELS)) is None
    for role in ("tool", "function", "User", "", "system "):
        assert relay.check_messages_body(body_ok(messages=[{"role": role, "content": "x"}]), tuple(MODELS)) == "shape:messages"
    for extra in ({"name": "x"}, {"id": "x"}):
        assert relay.check_messages_body(body_ok(messages=[dict({"role": "user", "content": "x"}, **extra)]),
                                         tuple(MODELS)) == "shape:messages"


def test_metadata_thinking_and_tool_choice_are_fixed_shapes() -> None:
    """Point 4: fixed keys and fixed values for the three optional objects.
    The recorded client sends metadata {user_id: <json string>} and thinking
    {type: adaptive}."""
    assert relay.check_messages_body(body_ok(metadata={"user_id": "abc"}), tuple(MODELS)) is None
    assert relay.check_messages_body(body_ok(metadata={"user_id": None}), tuple(MODELS)) is None
    assert relay.check_messages_body(body_ok(metadata={}), tuple(MODELS)) is None
    for bad in ({"user_id": 3}, {"user_id": "a", "extra": "b"}, [], "x", {"extra": "b"}):
        assert relay.check_messages_body(body_ok(metadata=bad), tuple(MODELS)) == "shape:metadata", bad
    for good in ({"type": "adaptive"}, {"type": "disabled"}, {"type": "enabled", "budget_tokens": 2048},
                 {"type": "adaptive", "display": "omitted"}, {"type": "enabled", "budget_tokens": 2048, "display": "summarized"}):
        assert relay.check_messages_body(body_ok(thinking=good), tuple(MODELS)) is None, good
    for bad in ({"type": "made-up"}, {"type": "adaptive", "budget_tokens": 2048}, {"type": "enabled"},
                {"type": "enabled", "budget_tokens": 0}, {"type": "enabled", "budget_tokens": True},
                {"type": "disabled", "display": "omitted"}, {"type": "adaptive", "display": "made-up"},
                {}, [], "adaptive", {"type": "adaptive", "budget_tokens": "2048"}):
        assert relay.check_messages_body(body_ok(thinking=bad), tuple(MODELS)) == "shape:thinking", bad
    for good in ({"type": "auto"}, {"type": "any", "disable_parallel_tool_use": True},
                 {"type": "none"}, {"type": "tool", "name": "read_file"}):
        assert relay.check_messages_body(body_ok(tool_choice=good), tuple(MODELS)) is None, good
    for bad in ({"type": "tool"}, {"type": "tool", "name": ""}, {"type": "auto", "name": "x"},
                {"type": "made-up"}, {"type": "auto", "disable_parallel_tool_use": "yes"}, {}, [], {"name": "x"},
                "adaptive", 3, None):
        assert relay.check_messages_body(body_ok(tool_choice=bad), tuple(MODELS)) == "shape:tool_choice", bad
    for bad in ({"effort": "made-up"}, {"effort": None}, {"effort": "high", "format": {}}, {"effort": 3}):
        assert relay.check_messages_body(body_ok(output_config=bad), tuple(MODELS)) == "output_config", bad


def test_a_client_tool_named_litellm_web_search_is_refused_by_its_name() -> None:
    """Point 6."""
    tool = {"name": "litellm_web_search", "description": "d", "input_schema": {"type": "object"}}
    assert relay.check_messages_body(body_ok(tools=[tool]), tuple(MODELS)) == "tool"
    for name in ("litellm_web_search ", " litellm_web_search", "LITELLM_WEB_SEARCH", "litellm-web-search",
                 "litellm_web_searchx"):
        # a name the API's own pattern refuses or that is simply another tool: the relay
        # refuses the ONE name, exactly (the API's name pattern allows no space anyway)
        assert relay.check_messages_body(body_ok(tools=[dict(tool, name=name)]), tuple(MODELS)) in ("tool", None)
    # a server search tool under a client tool's clothes is refused by its name
    assert relay.check_messages_body(body_ok(tools=[dict(tool, name="web_search", type="custom")]), tuple(MODELS)) is None
    assert relay.check_messages_body(body_ok(tools=[dict(tool, name="web_search", type="web_search_20250305")]),
                                     tuple(MODELS)) == "tool"
    # a tool whose NAME is not a string is refused, never hashed
    for name in ([], {}, 3, None, True):
        assert relay.check_messages_body(body_ok(tools=[dict(tool, name=name)]), tuple(MODELS)) == "tool"


# ---------------------------------------------------------------- repair 1g: points 5, 7, 8, 10

def _launcher_parse(text: str, now: float):
    """launcher.py's own reset parser, imported from the package (never a copy)."""
    from lh_harness import launcher
    return launcher._parse_provider_reset(text, now)


def _launcher_classify(text: str):
    """launcher.py's own failure classifier, imported from the package (never a copy)."""
    from lh_harness import launcher
    return launcher._classify_failure_cause(text)


# The word of each quota status and the cause the launcher's classifier reads
# it as. Both are asserted TOGETHER on the relay's real answer (repair 1h,
# point 3): a word the classifier does not know gives no backoff, however
# right the reset time beside it is.
QUOTA_CASES = [(429, "rate_limit", "provider_rate_limit"), (402, "insufficient_quota", "provider_quota")]


@pytest.mark.parametrize("status,word,cause", QUOTA_CASES)
def test_a_used_up_quota_answers_the_fixed_word_and_a_reset_the_relay_parsed(running, router, status: int,
                                                                            word: str, cause: str) -> None:
    """Point 5: the relay reads the router's error body for a reset time IT
    parses, and answers its own fixed word plus that time in the form
    launcher._parse_provider_reset reads. The router's text never reaches the
    worker, and Retry-After does not either. Point 3 (repair 1h): the word is
    one launcher._classify_failure_cause reads as a BACKOFF cause."""
    proc, sock, log = running
    stub = router[0]
    soon = int(time.time()) + 3600
    stub.status = status
    stub.reply = json.dumps({"error": {"type": "rate_limit_error", "message":
                                       "usage limit reached|%d SECRET-ROUTER-TEXT" % soon}}).encode()
    stub.reply_headers = {"Content-Type": "application/json", "Retry-After": "120"}
    status_got, headers, payload = call(sock, "POST", "/v1/messages?beta=true", body_ok())
    assert status_got == status
    assert "retry-after" not in headers and set(headers) == {"content-type", "content-length", "connection"}
    message = json.loads(payload)["error"]["message"]
    assert message == "relay: %s, resets at %s" % (
        word, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(soon)))
    assert "SECRET-ROUTER-TEXT" not in message and "usage limit" not in message
    # the time in the relay's answer is one the launcher's OWN parser reads, to the second ...
    assert _launcher_parse(message, now=time.time()) == float(soon)
    # ... and the word is one the launcher's OWN classifier reads as the backoff cause
    assert _launcher_classify(message) == cause
    assert KEY not in log_text(log)


def test_the_quota_words_are_backoff_causes_the_launcher_knows() -> None:
    """The launcher's rule, read from ITS lists (source: launcher.py
    ``_QUOTA_CAUSE_SIGNATURES``, tried before ``_RETRYABLE_CAUSE_SIGNATURES``
    in ``_classify_failure_cause``): each word of QUOTA_WORDS, with a reset
    and without one, is a backoff cause, and the two statuses read as the two
    DIFFERENT causes. The bare word ``quota`` is on none of its lists: that
    was the 1g defect, so it is refused here by name."""
    from lh_harness import launcher
    assert set(relay.QUOTA_WORDS) == set(relay.QUOTA_STATUSES)
    for status, word, cause in QUOTA_CASES:
        assert relay.QUOTA_WORDS[status] == word
        assert _launcher_classify("relay: %s" % word) == cause
        assert _launcher_classify("relay: %s, resets at 2030-01-01T00:00:00Z" % word) == cause
        assert cause in launcher._BACKOFF_CAUSES and launcher._is_quota_cause("relay: %s" % word)
    assert _launcher_classify("relay: quota") is None and "quota" not in relay.QUOTA_WORDS.values()
    # the 402 word is on the QUOTA list, which the classifier tries first, so a
    # 402 is a quota and not a rate limit even beside a rate-limit wording
    assert "insufficient_quota" in launcher._QUOTA_CAUSE_SIGNATURES
    assert _launcher_classify("relay: insufficient_quota, rate_limit") == "provider_quota"


def test_a_quota_reset_is_read_from_each_shape_the_launcher_reads(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    stub.status = 429
    before = time.time()
    soon = int(before) + 3600                                   # an epoch hint inside the week
    cases = [
        ("Retry-After: 120", 120), ("retry_after: 90", 90), ("retry-after-ms: 1500", 1.5),
        ("Please try again in 1m30s", 90),
        ("resets at %s" % time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(soon)), soon),
        ("reset_at=%d" % soon, soon),
        ("usage limit reached|%d" % soon, soon),
    ]
    for text, want in cases:
        stub.reply = json.dumps({"message": text}).encode()
        _, _, payload = call(sock, "POST", "/v1/messages", body_ok())
        message = json.loads(payload)["error"]["message"]
        assert message.startswith("relay: rate_limit, resets at "), (text, message)
        # launcher.py's OWN parser reads the relay's answer back to the second
        parsed = _launcher_parse(message, now=before)
        assert parsed is not None, (text, message)
        if want == soon:
            assert parsed == float(soon), (text, parsed)
        else:
            assert before + want - 5 <= parsed <= before + want + 30, (text, parsed)


def test_a_quota_reset_out_of_bounds_is_left_out_and_no_text_becomes_one(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    stub.status = 429
    for text in ("resets at 2001-01-01T00:00:00Z", "reset_at=1000000000",        # the past
                 "resets at 2099-01-01T00:00:00Z",                              # beyond the week
                 "resets at 2030-02-30T00:00:00Z",                               # no such date
                 "rate limited, nothing else", "try again in 0s", "Retry-After: 0"):
        stub.reply = json.dumps({"message": text}).encode()
        _, _, payload = call(sock, "POST", "/v1/messages", body_ok())
        assert json.loads(payload)["error"]["message"] == "relay: rate_limit", text
    # the words alone are backoff causes the launcher's classifier reads
    # (repair 1h: the bare ``quota`` of 1g was on none of its lists)
    for _status, word, cause in QUOTA_CASES:
        assert _launcher_classify("relay: %s" % word) == cause


def test_a_non_quota_error_still_gets_the_fixed_text_and_no_reset_is_parsed(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    for status in (500, 503, 400, 401, 403, 404, 408):
        stub.status = status
        stub.reply = b'{"message":"reset_at=1759579200"}'
        got, _, payload = call(sock, "POST", "/v1/messages", body_ok())
        assert got == status
        assert json.loads(payload)["error"]["message"] == relay.UPSTREAM_ERROR_TEXT


def test_a_route_refusal_reads_and_discards_the_body_before_it_answers(running, router) -> None:
    """Point 7: a refusal decided on the request line is written only after
    the body is read and dropped, so the client reads the answer instead of a
    reset. The body reaches nothing."""
    proc, sock, log = running
    stub = router[0]
    payload = json.dumps(body_ok()).encode() * 20
    status, _, answer = call(sock, "POST", "/mcp", raw=payload)
    assert status == 403 and json.loads(answer)["error"]["type"] == "forbidden_error"
    assert stub.requests == []
    rows = log_rows(log)
    assert [r["reason"] for r in rows if r["event"] == "refused"] == ["route refused"]
    assert payload.decode()[:40] not in log_text(log)


def test_a_route_refusal_reaches_a_client_that_is_still_writing_its_body(running, router) -> None:
    """Point 7, the failure the order names: the real client streams a body
    of many kilobytes. A relay that answers the route refusal while the write
    is still going, and closes, makes the write fail (EPIPE or a reset) before
    the answer is read, and the client retries the same refused call. So the
    answer must come AFTER the whole body was taken: the client writes all of
    it, then reads 403. On the relay before this repair this write broke."""
    proc, sock, _ = running
    stub = router[0]
    payload = b"x" * (512 * 1024)                               # far more than a socket buffer holds
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(30)
    client.connect(sock)
    client.sendall(b"POST /mcp HTTP/1.1\r\nHost: relay\r\nContent-Type: application/json\r\n"
                   b"Content-Length: %d\r\n\r\n" % len(payload))
    sent = 0
    while sent < len(payload):                                  # written in pieces, as a client does
        sent += client.send(payload[sent:sent + 4096])
    chunks = []
    while True:
        chunk = client.recv(65536)
        if not chunk:
            break
        chunks.append(chunk)
    client.close()
    assert b" 403 " in b"".join(chunks).split(b"\r\n")[0] + b" "
    assert json.loads(b"".join(chunks).partition(b"\r\n\r\n")[2])["error"]["type"] == "forbidden_error"
    assert stub.requests == []


def test_a_route_refusal_without_a_body_is_answered_too(running, router) -> None:
    proc, sock, _ = running
    status, _, _ = call(sock, "GET", "/mcp")
    assert status == 403
    # a POST with a Content-Length of 0 and no body: the route refusal, no wait
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(20)
    client.connect(sock)
    client.sendall(b"POST /mcp HTTP/1.1\r\nHost: relay\r\nContent-Length: 0\r\n\r\n")
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = client.recv(65536)
        if not chunk:
            break
        data += chunk
    client.close()
    assert int(data.split(b" ", 2)[1]) == 403
    # no Content-Length at all is a framing fault, answered before any route
    status, _, _ = call(sock, "POST", "/mcp", raw=b"")
    assert status == 400


def test_the_body_limit_answers_413_and_the_body_is_never_read(tmp_path: Path, router) -> None:
    """Point 8: 413 is reached. A Content-Length over the limit is answered
    before one byte of the body is read, so a client that announces 9 MB and
    sends nothing still gets 413, and never 400 ``short body``."""
    stub, base_url, ca_file = router
    proc, sock = _start_relay(tmp_path, base_url, ca_file)
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(20)
        client.connect(sock)
        head = ("POST /v1/messages HTTP/1.1\r\nHost: relay\r\nContent-Type: application/json\r\n"
                "Content-Length: %d\r\n\r\n" % (relay.MAX_BODY_BYTES + 1)).encode()
        client.sendall(head)                                      # the body: nothing
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
        client.close()
        assert int(data.split(b" ", 2)[1]) == 413
        assert stub.requests == []
        # exactly at the limit is not over it (it is refused later, as not json)
        status, _, _ = call(sock, "POST", "/v1/messages", raw=b"x" * relay.MAX_BODY_BYTES)
        assert status == 403
    finally:
        _stop(proc)


def test_a_short_body_is_400_and_the_limit_is_413_never_the_other_way(running, router) -> None:
    """Point 8, the other half: a body that ends early is ``short body`` 400
    (once the client closes its write side; while it merely stalls the request
    deadline answers 408), and never 413."""
    proc, sock, log = running
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(20)
    client.connect(sock)
    client.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: relay\r\nContent-Length: 100\r\n\r\nshort")
    client.shutdown(socket.SHUT_WR)                             # the client ends its write side early
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = client.recv(65536)
        if not chunk:
            break
        data += chunk
    client.close()
    assert int(data.split(b" ", 2)[1]) == 400
    assert "short body" in log_text(log)


@pytest.mark.parametrize("what", ["socket-is-a-folder", "socket-in-a-missing-folder", "log-in-a-missing-folder",
                                  "log-is-a-folder"])
def test_main_ends_in_the_fixed_word_when_the_socket_or_the_log_cannot_be_opened(tmp_path: Path, router, capsys,
                                                                                what: str) -> None:
    """Point 10: a socket path or log file that cannot be opened ends in the
    fixed word on stderr and a non-zero code, with no traceback."""
    stub, base_url, ca_file = router
    log_path = str(tmp_path / "relay.log")
    sock = str(tmp_path / "relay.sock")
    if what == "socket-is-a-folder":
        (tmp_path / "relay.sock").mkdir()
    elif what == "socket-in-a-missing-folder":
        sock = str(tmp_path / "no-such-folder" / "relay.sock")
    elif what == "log-in-a-missing-folder":
        log_path = str(tmp_path / "no-such-folder" / "relay.log")
    else:
        (tmp_path / "relay.log").mkdir()
        log_path = str(tmp_path / "relay.log")
    settings = _settings_file(tmp_path, base_url, ca_file, log_path=log_path)
    code = relay.main([sock, str(settings)])
    err = capsys.readouterr().err
    assert code in (3, 4), (what, code, err)
    assert err.startswith("isolation_unavailable: "), (what, err)
    assert "Traceback" not in err


def test_the_compiled_entry_point_ends_in_the_fixed_word_with_no_traceback(tmp_path: Path, router) -> None:
    """The same through the process entry (``python -m``), where a traceback
    would be printed by the interpreter itself."""
    stub, base_url, ca_file = router
    (tmp_path / "relay.sock").mkdir()
    settings = _settings_file(tmp_path, base_url, ca_file)
    proc = subprocess.run([sys.executable, "-m", "lh_harness.model_relay_server",
                           str(tmp_path / "relay.sock"), str(settings)],
                          env=_child_env(), capture_output=True, timeout=60)
    assert proc.returncode != 0
    err = proc.stderr.decode()
    assert err.startswith("isolation_unavailable: ")
    assert "Traceback" not in err


# ---------------------------------------------------------------- repair 1h: one long session, every request

LONG_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "claude_code_2_1_251_long_session.json"
# The settings the worker needs for that session: the four message betas of 1g,
# the count-tokens beta (the client's /context made 14 count_tokens calls),
# the two betas of a sub-agent's call, and the sub-agent's own model name.
LONG_SESSION_BETAS = ["claude-code-20250219", "interleaved-thinking-2025-05-14",
                      "mid-conversation-system-2026-04-07", "effort-2025-11-24"]
LONG_SESSION_MODELS = ["made-up-model", "made-up-sub-model"]


def long_session() -> list[dict[str, Any]]:
    """EVERY request of ONE long session of Claude Code 2.1.251, in order:
    method, target, header list, body - the SHAPE as recorded, every text a
    made-up word. 49 requests: a tool conversation (an image, a PDF, a
    missing file, a failing command, Glob and Grep lists, Edit and Write, a
    sub-agent on the Task tool), 14 count_tokens calls (/context), three
    real auto-compactions and the turns after them."""
    return json.loads(LONG_FIXTURE.read_text(encoding="utf-8"))["requests"]


# The worker's recorded headers that carry a VALUE the relay reads: the rest
# of the recorded lines (the client's own bookkeeping) is dropped by the relay.
_WORKER_HEADER_NAMES = frozenset({"content-type", "accept", "anthropic-version", "anthropic-beta",
                                  "authorization", "x-api-key"})


def _recorded_call(sock: str, request: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    """Send ONE recorded request through the relay as the worker's loopback
    listener would: the exact target, every recorded header of the worker's
    own, the body bytes (the relay's own serialisation of the fixture)."""
    headers = {name: value for name, value in request["headers"] if name.lower() in _WORKER_HEADER_NAMES}
    body = json.dumps(request["body"], separators=(",", ":")).encode("utf-8") if request["body"] is not None else b""
    return call(sock, request["method"], request["target"], raw=body, headers=headers)


def _refusal(status: int, payload: bytes) -> str:
    try:
        return json.loads(payload)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return payload[:120].decode("utf-8", "replace")


def test_every_request_of_one_long_session_of_the_real_client_passes(tmp_path: Path, router) -> None:
    """THE TEST OF REPAIR 1h (the ordered method): every request of ONE
    recorded long session of Claude Code 2.1.251 - headers and body, through
    the relay, not only the body checker - passes, and the count of refused
    requests of that recording is ZERO. The session does what an RFP run
    does: tools, failed tools, lists, an image, a PDF, thinking sent back,
    count_tokens, three auto-compactions and a sub-agent. Each refused
    request is named in the failure."""
    stub, base_url, ca_file = router
    betas = LONG_SESSION_BETAS + ["token-counting-2024-11-01", "context-1m-2025-08-07",
                                  "fallback-credit-2026-06-01"]
    proc, sock = _start_relay(tmp_path, base_url, ca_file, beta_values=betas, models=LONG_SESSION_MODELS)
    try:
        refused = []
        for index, request in enumerate(long_session()):
            status, _, payload = _recorded_call(sock, request)
            if status != 200:
                refused.append((index, status, _refusal(status, payload), request["target"]))
        assert refused == [], refused
        # every one reached the router, as the checked value of its own body
        assert len(stub.requests) == len(long_session()) == 49
        assert sum(r["path"] == "/v1/messages/count_tokens" for r in stub.requests) == 14
    finally:
        _stop(proc)


def test_the_recorded_count_tokens_request_passes_through_the_relay(tmp_path: Path, router) -> None:
    """Point 1 (repair 1h): a WHOLE recorded count_tokens request, headers
    too. The client sends the beta ``token-counting-2024-11-01`` on every
    count_tokens call; that value goes into the worker settings, and with
    it the request passes. With the 1g settings (the four message betas only)
    the SAME request is refused ``beta refused`` before anything reaches the
    router: that was the defect (15 of 15 in the reviewer's recording)."""
    stub, base_url, ca_file = router
    counts = [r for r in long_session() if r["target"].startswith("/v1/messages/count_tokens")]
    assert len(counts) == 14
    request = counts[0]
    beta = ",".join(v for n, v in request["headers"] if n.lower() == "anthropic-beta")
    assert beta == "claude-code-20250219,interleaved-thinking-2025-05-14,token-counting-2024-11-01"
    # the 1g settings: the body passes its rule, the header refuses the request
    proc, sock = _start_relay_with_betas(tmp_path, base_url, ca_file, LONG_SESSION_BETAS, models=LONG_SESSION_MODELS)
    try:
        status, _, payload = _recorded_call(sock, request)
        assert status == 403 and _refusal(status, payload) == "beta refused"
        assert stub.requests == []
    finally:
        _stop(proc)
    # the worker settings with the count-tokens beta: the WHOLE request passes
    proc, sock = _start_relay_with_betas(tmp_path / "b", base_url, ca_file,
                                         LONG_SESSION_BETAS + ["token-counting-2024-11-01"], models=LONG_SESSION_MODELS)
    try:
        status, _, _ = _recorded_call(sock, request)
        assert status == 200
        sent = stub.requests[-1]
        assert sent["path"] == "/v1/messages/count_tokens"             # the query is not forwarded
        assert sent["headers"]["anthropic-beta"] == beta                 # only the values the call sent
        assert set(json.loads(sent["body"])) == {"model", "messages", "tools"}
        assert sent["headers"]["authorization"] == "Bearer " + KEY
        # and the whole recorded set of them, in order, passes too
        for other in counts[1:]:
            assert _recorded_call(sock, other)[0] == 200
    finally:
        _stop(proc)


COMPACTION_INSTRUCTION = "made-up-compaction-instruction"     # the client's own compaction prompt, made up


def _is_compaction(request: dict[str, Any]) -> bool:
    """A recorded auto-compaction request: its LAST user message holds the
    client's compaction instruction as a text block (the fixture's one
    made-up word for that fixed prompt), beside the tool result or after
    the answer of the turn before it; a ``system`` message follows it."""
    messages = request["body"].get("messages", [])
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        return any(block.get("type") == "text" and block.get("text") == COMPACTION_INSTRUCTION
                   for block in message.get("content", []) if isinstance(block, dict))
    return False


def _tool_use_with_cache_control(request: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for message in request["body"].get("messages", []):
        for block in message.get("content", []) if isinstance(message.get("content"), list) else []:
            if block.get("type") == "tool_use" and "cache_control" in block:
                out.append(block)
    return out


def test_the_recorded_auto_compaction_request_passes_through_the_relay(tmp_path: Path, router) -> None:
    """Point 2 (repair 1h): RECORDED auto-compactions, not a shape from the
    documentation. The client's own compaction puts ``cache_control`` on the
    LAST tool_use of the conversation it asks the model to summarise: on the
    two recorded whose turn before ended in a tool call; the third follows a
    turn that answered in text, so it has no tool_use to carry it and is an
    ordinary request for the checker. With that key refused (the 1g
    BLOCK_KEYS) the request is ``body refused: shape:messages`` and never
    reaches the router; with it on the list, under the same fixed check as
    every other cache_control, each whole recorded request passes."""
    stub, base_url, ca_file = router
    compactions = [r for r in long_session() if _is_compaction(r)]
    assert len(compactions) == 3                            # three real auto-compactions, recorded
    marked = {i: _tool_use_with_cache_control(r) for i, r in enumerate(compactions)}
    with_key = [i for i, blocks in marked.items() if blocks]
    assert len(with_key) == 2                               # the two after a turn that called a tool
    for i in with_key:
        # the LAST tool_use of the conversation carries it, once
        blocks = marked[i]
        assert len(blocks) == 1 and blocks[0]["cache_control"] == {"type": "ephemeral"}
        tool_uses = [b for m in compactions[i]["body"]["messages"] for b in
                     (m["content"] if isinstance(m["content"], list) else [])
                     if isinstance(b, dict) and b.get("type") == "tool_use"]
        assert blocks[0] is tool_uses[-1]
    # the third follows a turn that answered in text: no tool_use, so no key
    third = [i for i in marked if not marked[i]]
    assert len(third) == 1
    assert not any(b.get("type") == "tool_use" for m in compactions[third[0]]["body"]["messages"][-3:]
                   for b in (m["content"] if isinstance(m["content"], list) else []))
    request = compactions[with_key[0]]
    body = json.loads(json.dumps(request["body"]))
    # the shape of the key is checked: every other value is refused, as everywhere
    for bad in ({"type": "made-up"}, "ephemeral", {"type": "ephemeral", "ttl": "made-up"}, 3, []):
        changed = json.loads(json.dumps(body))
        _tool_use_with_cache_control({"body": changed})[0]["cache_control"] = bad
        assert relay.check_messages_body(changed, tuple(LONG_SESSION_MODELS)) == "shape:messages", bad
    assert relay.check_messages_body(body, tuple(LONG_SESSION_MODELS)) is None
    # through the relay: each whole recorded compaction request passes
    proc, sock = _start_relay_with_betas(tmp_path, base_url, ca_file, LONG_SESSION_BETAS, models=LONG_SESSION_MODELS)
    try:
        for compaction in compactions:
            status, _, payload = _recorded_call(sock, compaction)
            assert status == 200, _refusal(status, payload)
        assert len(stub.requests) == 3
        # the router got the checked value: the key is there, with its fixed value
        sent = json.loads(stub.requests[0]["body"])
        assert _tool_use_with_cache_control({"body": sent})
        # and the turn AFTER a compaction passes too (the post-compaction shape:
        # the summary as text blocks, the kept tail, an ordinary request)
        after = [r for r in long_session() if not _is_compaction(r) and r["target"].startswith("/v1/messages?")]
        index = long_session().index(compactions[0])
        status, _, payload = _recorded_call(sock, long_session()[index + 1])
        assert status == 200, _refusal(status, payload)
        assert len(after) == 32
    finally:
        _stop(proc)


def test_the_recorded_sub_agent_call_passes_with_its_own_model_and_betas(tmp_path: Path, router) -> None:
    """RECORDED in the long session (new in repair 1h): the call of a
    SUB-AGENT the client starts on the Task tool names ANOTHER model than the
    session's and sends two beta values the session never sends. So the
    worker settings must hold that model name and those two values, or the
    sub-agent's call is refused: for its model, or for its betas."""
    stub, base_url, ca_file = router
    calls = [r for r in long_session()
             if any(n.lower() == "x-claude-code-agent-id" for n, _v in r["headers"])]
    assert len(calls) == 1
    request = calls[0]
    beta = ",".join(v for n, v in request["headers"] if n.lower() == "anthropic-beta")
    assert beta == ",".join(LONG_SESSION_BETAS[:1] + ["context-1m-2025-08-07"] + LONG_SESSION_BETAS[1:]
                            + ["fallback-credit-2026-06-01"])
    assert request["body"]["model"] == "made-up-sub-model"
    # the 1g settings: refused for the model, before anything reaches the router
    proc, sock = _start_relay_with_betas(tmp_path, base_url, ca_file, LONG_SESSION_BETAS, models=["made-up-model"])
    try:
        status, _, payload = _recorded_call(sock, request)
        assert status == 403 and _refusal(status, payload) == "body refused: model"
        assert stub.requests == []
    finally:
        _stop(proc)
    # the model on the list, the two betas not: refused for the betas
    proc, sock = _start_relay_with_betas(tmp_path / "b", base_url, ca_file, LONG_SESSION_BETAS,
                                         models=LONG_SESSION_MODELS)
    try:
        status, _, payload = _recorded_call(sock, request)
        assert status == 403 and _refusal(status, payload) == "beta refused"
        assert stub.requests == []
    finally:
        _stop(proc)
    # both in the settings: the whole recorded request passes
    proc, sock = _start_relay_with_betas(tmp_path / "c", base_url, ca_file,
                                         LONG_SESSION_BETAS + ["context-1m-2025-08-07", "fallback-credit-2026-06-01"],
                                         models=LONG_SESSION_MODELS)
    try:
        status, _, payload = _recorded_call(sock, request)
        assert status == 200, _refusal(status, payload)
        assert json.loads(stub.requests[-1]["body"])["model"] == "made-up-sub-model"
    finally:
        _stop(proc)


def test_the_beta_list_is_one_list_and_each_call_keeps_only_what_it_sent(tmp_path: Path, router) -> None:
    """One beta list serves every kind of call of the session: the relay
    passes the values a call SENT that are on the list, and nothing else, so
    the main session's call carries its four, a count_tokens call its three
    and a sub-agent's call its six - from ONE list."""
    settings = type("S", (), {"beta_values": tuple(LONG_SESSION_BETAS + ["token-counting-2024-11-01",
                                                                         "context-1m-2025-08-07",
                                                                         "fallback-credit-2026-06-01"])})()
    sent = {}
    for request in long_session():
        beta = ",".join(v for n, v in request["headers"] if n.lower() == "anthropic-beta")
        kept = relay._allowed_beta([("anthropic-beta", beta)], settings)
        assert kept == beta, request["target"]
        sent[beta] = sent.get(beta, 0) + 1
    assert sorted(sent.values()) == [1, 14, 34]             # three kinds of call, 49 calls


def test_the_relays_reset_parser_is_the_launchers_over_one_list() -> None:
    """The relay does not import launcher.py, so its four reset patterns are
    copies. This pins them: letter for letter, and the same answer over a
    list of texts, so the time the relay puts in its own answer is one the
    launcher reads."""
    from lh_harness import launcher
    assert [p.pattern for _, p in relay._RESET_HINTS] == [
        launcher._RETRY_AFTER.pattern, launcher._TRY_AGAIN_IN.pattern,
        launcher._RESET_ISO.pattern, launcher._RESET_EPOCH.pattern]
    assert relay._DURATION_PART.pattern == launcher._DURATION_PART.pattern
    assert relay.MAX_QUOTA_RESET_SECONDS == launcher._MAX_RESET_HORIZON_SECONDS
    now = 1_790_000_000.0
    soon = int(now) + 3600
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(soon))
    texts = ["Retry-After: 120", "retry-after-ms: 1500", "Please try again in 1m30s",
             "resets at %s" % iso, "reset at %s" % iso, "reset_at=%d" % soon,
             "usage limit reached|%d" % soon, "resets at 2001-01-01T00:00:00Z", "nothing here",
             "try again in 0s", '{"retry_after": 90}', "resets at 2030-02-30T00:00:00Z"]
    for text in texts:
        assert relay._parse_reset(text, now) == launcher._parse_provider_reset(text, now), text
