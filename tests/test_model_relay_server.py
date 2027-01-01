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
    status, _, _ = call(sock, "POST", "/v1/messages/count_tokens", body_ok())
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


def test_an_error_from_the_router_is_passed_as_its_status_only(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    stub.status = 429
    stub.reply = b'{"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}'
    status, _, payload = call(sock, "POST", "/v1/messages", body_ok())
    assert status == 429
    assert b"rate_limit_error" not in payload                     # the router's body never reaches the worker
    assert json.loads(payload)["error"]["message"] == relay.UPSTREAM_ERROR_TEXT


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
    ("POST", "/v1/messages?beta=true"),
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
    assert json.loads(payload)["error"]["message"] == relay.UPSTREAM_ERROR_TEXT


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
