"""The model-only relay, one per run (easybutt0n-440, slice 1, design part 2).

Started by the supervisor OUTSIDE the worker's namespaces, listening on a
unix socket that is bound into them. It passes exactly three routes to the
configured router over TLS with certificate check:

    POST /v1/messages
    POST /v1/messages/count_tokens
    GET  /v1/models

Everything else is answered 403 and logged as METHOD and PATH. The body of
the two POST routes is read first (``check_messages_body``); a refused body
is answered 403 and logged by its reason word, never by its content. The
relay REPLACES whatever credentials the worker sent with the model key from
its settings file, which lies outside everything the worker can write. It
follows no redirect (``http.client`` never does) and it ends with the run.

Nothing here names a host, an address, an account or a key: the settings
file, given by path on the command line, holds them.

This module is not wired into any run. The default isolation stays ``none``.
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import socketserver
import ssl
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from .model_relay import check_messages_body, check_count_tokens_body

__all__ = ["RelaySettings", "load_settings", "RelayHandler", "RelayServer", "serve", "main"]

MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_HEADER_BYTES = 32 * 1024
UPSTREAM_TIMEOUT_SECONDS = 600.0
ROUTES = {("POST", "/v1/messages"), ("POST", "/v1/messages/count_tokens"),
          ("GET", "/v1/models")}
CHECKED_ROUTES = {"/v1/messages": check_messages_body,
                  "/v1/messages/count_tokens": check_count_tokens_body}
# The headers the relay passes on, by lower-cased name. Everything else the
# worker sent is dropped, credentials included. The relay's own credentials
# are added below, never taken from the worker.
PASSTHROUGH_HEADERS = frozenset({
    "content-type", "accept", "anthropic-version", "anthropic-beta",
    "x-litellm-tags", "x-litellm-session-id",
    "langfuse_run_id", "langfuse_queue_id", "langfuse_trio", "langfuse_role",
    "langfuse_round",
})
# Headers that carry the worker's placeholder, or anything else the relay sets itself.
STRIPPED_HEADERS = frozenset({
    "host", "content-length", "connection", "transfer-encoding", "keep-alive",
    "proxy-authenticate", "proxy-authorization", "te", "trailer", "upgrade",
    "authorization", "x-api-key",
})
# The log never holds a body or a header value: one line per request.
LOG_PATH_NONE = "-"


class RelaySettings:
    """What the relay needs, all of it from one JSON file outside the worker.

    ``router_url``   the model router, https, no path
    ``model_key``    the key the relay puts on every call it passes
    ``models``       the model names the body may name; empty = refuse every model
    ``key_header``   how the router takes the key: "authorization" (Bearer) or "x-api-key"
    ``log_path``     one line per request, "-" for stderr
    """

    __slots__ = ("router_url", "model_key", "models", "key_header", "log_path", "host", "port",
                 "ca_file")

    def __init__(self, router_url: str, model_key: str, models: list[str], key_header: str,
                 log_path: str, ca_file: str | None = None) -> None:
        parts = urlsplit(router_url)
        if parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/") \
                or parts.query or parts.fragment or parts.username or parts.password:
            raise ValueError("router_url must be https://<host>[:port], with no path, query or user")
        if key_header not in ("authorization", "x-api-key"):
            raise ValueError("key_header must be authorization or x-api-key")
        if not isinstance(model_key, str) or not model_key or any(c in model_key for c in "\r\n"):
            raise ValueError("model_key must be one non-empty line")
        if not isinstance(models, list) or any(not isinstance(m, str) or not m for m in models):
            raise ValueError("models must be a list of non-empty strings")
        self.router_url = router_url.rstrip("/")
        self.host = parts.hostname
        self.port = parts.port or 443
        self.model_key = model_key
        self.models = tuple(models)
        self.key_header = key_header
        self.log_path = log_path
        # An optional trust anchor of its own (a private router CA). The system
        # store is used when it is absent. There is no setting that turns the
        # certificate check off.
        if ca_file is not None and (not isinstance(ca_file, str) or not ca_file):
            raise ValueError("ca_file must be a path")
        self.ca_file = ca_file

    def ssl_context(self) -> ssl.SSLContext:
        context = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH, cafile=self.ca_file)
        context.check_hostname = True
        context.verify_mode = ssl.CERT_REQUIRED
        return context


def load_settings(path: str) -> RelaySettings:
    """Read the settings file. Refused when the file is readable by others:
    it holds the model key."""
    mode = os.stat(path).st_mode & 0o777
    if mode & 0o077:
        raise ValueError("settings file is readable by group or others (mode %o)" % mode)
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("settings must be one JSON object")
    return RelaySettings(
        router_url=data.get("router_url", ""),
        model_key=data.get("model_key", ""),
        models=data.get("models", []),
        key_header=data.get("key_header", "authorization"),
        log_path=data.get("log_path", LOG_PATH_NONE),
        ca_file=data.get("ca_file"),
    )


class _Log:
    """One line per request. Never a body, never a header value."""

    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        self._path = path
        self._handle = None
        if path != LOG_PATH_NONE:
            self._handle = open(path, "a", encoding="utf-8")   # append: the supervisor made the file

    def write(self, line: str) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        text = "%s %s\n" % (stamp, line)
        with self._lock:
            if self._handle is None:
                sys.stderr.write(text)
            else:
                self._handle.write(text)
                self._handle.flush()

    def close(self) -> None:
        with self._lock:
            if self._handle is not None:
                self._handle.close()
                self._handle = None


def _log_token(text: str) -> str:
    """A client-sent value for the log line, made uninformative on purpose.

    A refused target is whatever the client wrote. Only a leading run of
    ASCII path characters is kept (letters, digits, ``/``, ``-``, ``_``),
    cut at the first ``?``, at most ``MAX_LOGGED_PATH`` characters; every
    other character ends it. A route the relay passes is one of three fixed
    strings, so nothing of value is lost on the passing side."""
    kept = []
    for c in text:
        if not (c.isascii() and (c.isalnum() or c in "/-_")) or len(kept) >= MAX_LOGGED_PATH:
            break
        kept.append(c)
    return "".join(kept) or "-"


def _upstream_headers(incoming: dict[str, str], settings: RelaySettings) -> dict[str, str]:
    headers = {name: value for name, value in incoming.items()
               if name.lower() in PASSTHROUGH_HEADERS}
    if settings.key_header == "authorization":
        headers["Authorization"] = "Bearer " + settings.model_key
    else:
        headers["x-api-key"] = settings.model_key
    return headers


# The response headers the relay passes back. Everything else from the router
# is dropped: cookies, via, server banners and the like have no business in
# a worker.
RESPONSE_PASSTHROUGH_HEADERS = frozenset({
    "content-type", "anthropic-ratelimit-requests-remaining",
    "anthropic-ratelimit-tokens-remaining", "anthropic-ratelimit-requests-reset",
    "anthropic-ratelimit-tokens-reset", "retry-after", "request-id",
})
MAX_LOGGED_PATH = 48


class RelayHandler(socketserver.StreamRequestHandler):
    """One request per connection: the client the harness runs opens a new
    connection per call through its loopback listener, and keeping this
    simple leaves no keep-alive state to get wrong."""
    timeout = 30

    def setup(self) -> None:                                   # noqa: D401 - socketserver API
        super().setup()
        self.connection.settimeout(self.timeout)
        self._log: _Log = self.server.log                      # type: ignore[attr-defined]
        self._settings: RelaySettings = self.server.settings   # type: ignore[attr-defined]

    def _read_request_head(self) -> tuple[str, str, dict[str, str]] | None:
        """Read the request head. What arrives after it in the same read is
        the start of the body and is kept in ``_spill``."""
        head = bytearray()
        while b"\r\n\r\n" not in head:
            chunk = self.request.recv(4096)
            if not chunk:
                return None
            head.extend(chunk)
            if len(head) > MAX_HEADER_BYTES:
                return None
        raw = bytes(head)
        marker = raw.index(b"\r\n\r\n") + 4
        self._spill = raw[marker:]
        lines = raw[:marker].split(b"\r\n")
        method, target, _version = lines[0].decode("latin-1").split(" ", 2)
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if not line or b":" not in line:
                continue
            name, _, value = line.decode("latin-1").partition(":")
            headers[name.strip()] = value.strip()
        return method.upper(), target, headers

    def _read_body(self, length: int) -> bytes | None:
        if length > MAX_BODY_BYTES:
            return None
        data = bytearray(getattr(self, "_spill", b"")[:length])
        while len(data) < length:
            chunk = self.request.recv(min(65536, length - len(data)))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data)

    def _answer(self, status: int, text: str = "") -> None:
        body = text.encode("utf-8")
        reason = {200: "OK", 400: "Bad Request", 403: "Forbidden", 502: "Bad Gateway",
                  413: "Payload Too Large"}.get(status, "Error")
        head = ("HTTP/1.1 %d %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                "Connection: close\r\n\r\n" % (status, reason, len(body)))
        try:
            self.wfile.write(head.encode("latin-1") + body)
            self.wfile.flush()
        except OSError:
            pass

    def _refuse(self, status: int, reason: str, method: str, path: str) -> None:
        # method and path come from the client: logged only as a bounded, reduced shape.
        # The reason is the relay's own fixed word or the check's own key name.
        self._log.write("refused method=%s path=%s reason=%s" % (
            _log_token(method), _log_token(path), reason))
        self._answer(status, json.dumps({"type": "error", "error": {"type": "forbidden_error",
                                                                     "message": reason}}))

    def handle(self) -> None:                                  # noqa: D401 - socketserver API
        try:
            head = self._read_request_head()
        except (ValueError, OSError):
            return
        if head is None:
            return
        method, target, headers = head
        # The route is the exact target. A query string is not stripped and
        # forgotten: it is refused, so nothing the worker sends is dropped on the way.
        if (method, target) not in ROUTES:
            self._refuse(403, "route refused", method, target)
            return
        path = target
        try:
            length = int(headers.get("Content-Length", "0") or "0")
        except ValueError:
            self._refuse(400, "bad content-length", method, path)
            return
        if method == "GET" and length:
            self._refuse(400, "body on a GET", method, path)
            return
        body = b""
        if length:
            body = self._read_body(length) or b""
            if len(body) != length:
                self._refuse(400, "short body", method, path)
                return
        check = CHECKED_ROUTES.get(path)
        if check is not None:
            try:
                document = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._refuse(403, "body not JSON", method, path)
                return
            reason = check(document, self._settings.models)
            if reason is not None:
                self._refuse(403, "body refused: " + reason, method, path)
                return
        self._pass(method, path, body, headers)

    def _pass(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
        settings = self._settings
        out = _upstream_headers(headers, settings)
        out_headers = dict(out)
        if method == "POST":
            out_headers["Content-Length"] = str(len(body))
        started = time.monotonic()
        try:
            connection = http.client.HTTPSConnection(
                settings.host, settings.port, timeout=UPSTREAM_TIMEOUT_SECONDS,
                context=settings.ssl_context())
            try:
                connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
                for name, value in out_headers.items():
                    connection.putheader(name, value)
                connection.putheader("Host", settings.host)
                connection.endheaders(body if method == "POST" else None)
                response = connection.getresponse()
                self._relay_response(response)
                self._log.write("passed method=%s path=%s status=%d bytes_in=%d ms=%d" % (
                    _log_token(method), _log_token(path), response.status, len(body),
                    int((time.monotonic() - started) * 1000)))
            finally:
                connection.close()
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            self._log.write("upstream failed method=%s path=%s error=%s" % (
                _log_token(method), _log_token(path), type(exc).__name__))
            self._answer(502, json.dumps({"type": "error", "error": {
                "type": "api_error", "message": "relay: router unreachable"}}))

    def _relay_response(self, response: http.client.HTTPResponse) -> None:
        # status line and the headers the client needs; the body streams through in chunks
        head = "HTTP/1.1 %d %s\r\n" % (response.status, response.reason)
        for name, value in response.getheaders():
            if name.lower() in RESPONSE_PASSTHROUGH_HEADERS:
                head += "%s: %s\r\n" % (name, value)
        if response.status >= 400:
            payload = response.read(MAX_BODY_BYTES)
            head += "Content-Length: %d\r\nConnection: close\r\n\r\n" % len(payload)
            self.wfile.write(head.encode("latin-1") + payload)
            self.wfile.flush()
            return
        length = response.getheader("Content-Length")
        if length is not None:
            head += "Content-Length: %s\r\nConnection: close\r\n\r\n" % length
            self.wfile.write(head.encode("latin-1"))
        else:
            head += "Connection: close\r\n\r\n"
            self.wfile.write(head.encode("latin-1"))
        try:
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()             # an SSE stream reaches the client as it arrives
        except (OSError, http.client.HTTPException, ssl.SSLError):
            pass

    def log_message(self, *_args: object) -> None:             # silence socketserver's own logging
        return


class RelayServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, socket_path: str, settings: RelaySettings, log: _Log) -> None:
        self.settings = settings
        self.log = log
        super().__init__(socket_path, RelayHandler)


def serve(socket_path: str, settings: RelaySettings) -> None:
    """Listen until the process is killed. The socket is made with mode 600
    for the one user the worker runs as; the supervisor removes it at the end."""
    if os.path.exists(socket_path):
        os.unlink(socket_path)
    log = _Log(settings.log_path)
    server = RelayServer(socket_path, settings, log)
    os.chmod(socket_path, 0o600)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        log.close()
        try:
            os.unlink(socket_path)
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    """``python -m lh_harness.model_relay_server <socket> <settings.json>``."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 2:
        sys.stderr.write("usage: model_relay_server <socket-path> <settings.json>\n")
        return 2
    try:
        settings = load_settings(argv[1])
    except (OSError, ValueError) as exc:
        # the reason is a fixed word plus this text; the launcher never classifies the text (design 6)
        sys.stderr.write("isolation_unavailable: relay settings refused: %s\n" % exc)
        return 3
    serve(argv[0], settings)
    return 0


if __name__ == "__main__":                                     # pragma: no cover - a process entry
    sys.exit(main())
