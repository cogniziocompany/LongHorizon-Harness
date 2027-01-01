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
    assert status == 200 and json.loads(payload)["id"] == "msg_test"
    assert headers["content-type"] == "application/json"
    assert len(stub.requests) == 1
    sent = stub.requests[0]
    assert sent["method"] == "POST" and sent["path"] == "/v1/messages"
    assert sent["headers"]["authorization"] == "Bearer " + KEY     # the REAL key, added by the relay
    assert "x-api-key" not in sent["headers"]                      # the worker's placeholder is gone
    assert "placeholder-of-the-worker" not in json.dumps(sent["headers"])
    assert sent["headers"]["anthropic-version"] == "2023-06-01"
    assert sent["headers"]["x-litellm-tags"] == "lh-run/abc"
    assert json.loads(sent["body"]) == body_ok()                   # the body passed unchanged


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


def test_an_error_from_the_router_is_passed_as_its_status(running, router) -> None:
    proc, sock, _ = running
    stub = router[0]
    stub.status = 429
    stub.reply = b'{"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}'
    status, _, payload = call(sock, "POST", "/v1/messages", body_ok())
    assert status == 429 and b"rate_limit_error" in payload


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
    ({"mcp_servers": [{"type": "url", "url": "https://example.invalid/mcp"}]}, "key:mcp_servers"),
    ({"tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}]}, "tool"),
    ({"tools": [{"type": "mcp_20251125", "name": "docs",
                 "mcp_servers": [{"type": "url", "url": "https://example.invalid/mcp"}]}]}, "tool"),
    ({"messages": [{"role": "user", "content": [
        {"type": "document", "source": {"type": "url", "url": "https://example.invalid/a.pdf"}}]}]}, "source"),
    ({"citations": {"enabled": True}}, "key:citations"),
    ({"output_config": {"task_budget": {"type": "tokens", "total": 10}}}, "output_config"),
])
def test_a_refused_body_is_403_and_never_reaches_the_router(running, router, over, reason) -> None:
    proc, sock, log = running
    stub = router[0]
    status, _, payload = call(sock, "POST", "/v1/messages", body_ok(**over))
    assert status == 403
    assert json.loads(payload)["error"]["type"] == "forbidden_error"
    assert stub.requests == []
    assert "reason=body refused: " + reason in log_text(log)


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
    assert "path=/v1/messages status=200" in text
    assert "reason=body refused: model" in text
    assert "path=/mcp" in text and "reason=route refused" in text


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
            handler._pass("POST", "/v1/messages", json.dumps(body_ok()).encode(), {})
            return seen

        seen = one_call(str(trusted / "cert.pem"))            # a valid CA, the WRONG one
        assert any(isinstance(s, tuple) and s[1] == 502 for s in seen), seen
        assert stub.requests == []
        assert any("upstream failed" in s for s in seen)

        seen = one_call(str(served / "cert.pem"))             # the control: the right CA passes
        assert not any(isinstance(s, tuple) and s[1] == 502 for s in seen), seen
        assert len(stub.requests) == 1
        assert stub.requests[0]["headers"]["authorization"] == "Bearer " + KEY
    finally:
        server.shutdown()
        server.server_close()
