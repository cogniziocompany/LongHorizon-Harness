"""The model-only relay, one per run (easybutt0n-440, slice 1, design part 2).

Started by the supervisor OUTSIDE the worker's namespaces, listening on a
unix socket that is bound into them. It passes exactly three routes to the
configured router over TLS with certificate check:

    POST /v1/messages
    POST /v1/messages/count_tokens
    GET  /v1/models

Everything else is answered 403 and logged as METHOD and PATH.

THE RELAY NEVER FORWARDS BYTES IT GOT. The body of the two POST routes is
parsed strictly, checked (``check_messages_body``), and the relay sends its
own serialisation of the checked value. The request head is read as a list of
header lines, and an ambiguous framing (two Content-Length, Content-Length
together with Transfer-Encoding, any Transfer-Encoding) is refused before
anything of the body is read.

The relay REPLACES whatever credentials the worker sent with the model key
from its settings file, which lies outside everything the worker can write,
and passes exactly three worker headers on; the rest is dropped. It follows
no redirect (``http.client`` never does) and it ends with the run. An error
from the router reaches the worker as its status and a fixed text, never as
the router's own body or a header.

The log is one JSON object per line: every string in it is the relay's own
word or a bounded, escaped reduction of what the client sent.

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

from .model_relay import (BodyError, check_count_tokens_body, check_messages_body, parse_body,
                          serialise)

__all__ = ["RelaySettings", "load_settings", "RelayHandler", "RelayServer", "serve", "main"]

MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_HEADER_BYTES = 32 * 1024
UPSTREAM_TIMEOUT_SECONDS = 600.0
REQUEST_DEADLINE_SECONDS = 30.0
MAX_LOGGED_STRING = 200
ROUTES = {("POST", "/v1/messages"), ("POST", "/v1/messages/count_tokens"),
          ("GET", "/v1/models")}
CHECKED_ROUTES = {"/v1/messages": check_messages_body,
                  "/v1/messages/count_tokens": check_count_tokens_body}
# The worker headers the relay passes on, by lower-cased name. Everything
# else the worker sent is dropped, credentials included. Cost attribution is
# not among them: the relay adds it from its settings, never from the worker.
PASSTHROUGH_HEADERS = frozenset({"content-type", "accept", "anthropic-version"})
# Passed only when the settings name it, and then only a value on that list.
BETA_HEADER = "anthropic-beta"
# Headers the relay sets itself; a worker's line of the same name is dropped.
RELAY_OWN_HEADERS = frozenset({"host", "content-length", "connection", "transfer-encoding",
                               "keep-alive", "te", "trailer", "upgrade"})
# The response headers the relay passes back. Everything else from the router
# is dropped: cookies, via, server banners and the like have no business in
# a worker.
RESPONSE_PASSTHROUGH_HEADERS = frozenset({
    "content-type", "anthropic-ratelimit-requests-remaining",
    "anthropic-ratelimit-tokens-remaining", "anthropic-ratelimit-requests-reset",
    "anthropic-ratelimit-tokens-reset", "retry-after", "request-id",
})
MAX_LOGGED_PATH = 48
UPSTREAM_ERROR_TEXT = "relay: the router answered with an error"


class RelaySettings:
    """What the relay needs, all of it from one JSON file outside the worker.

    ``router_url``     the model router, https, no path
    ``model_key``      the key the relay puts on every call it passes
    ``models``         the model names the body may name; empty = refuse every model
    ``key_header``     how the router takes the key: "authorization" (Bearer) or "x-api-key"
    ``log_path``       one line per request, "-" for stderr
    ``beta_values``    the anthropic-beta values the relay passes on; absent or empty = none
    ``attribution``    headers the relay adds to every call (cost attribution), from this
                       file; absent = none added
    ``answer_timeout`` seconds the relay waits for the router's whole answer
    """

    __slots__ = ("router_url", "model_key", "models", "key_header", "log_path", "host", "port",
                 "ca_file", "beta_values", "attribution", "answer_timeout")

    def __init__(self, router_url: str, model_key: str, models: list[str], key_header: str,
                 log_path: str, ca_file: str | None = None, beta_values: list[str] | None = None,
                 attribution: dict[str, str] | None = None,
                 answer_timeout: float = UPSTREAM_TIMEOUT_SECONDS) -> None:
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
        # The beta values the relay may pass. None and [] both mean: none.
        if beta_values is None:
            beta_values = []
        if not isinstance(beta_values, list) or any(
                not isinstance(v, str) or not v or any(c in v for c in ",\r\n \t") for v in beta_values):
            raise ValueError("beta_values must be a list of single values")
        self.beta_values = tuple(beta_values)
        # Cost attribution, added by the relay from this file. Names are
        # checked here so nothing can collide with the relay's own lines.
        if attribution is None:
            attribution = {}
        if not isinstance(attribution, dict) or any(
                not isinstance(k, str) or not _is_header_name(k) or k.lower() in RELAY_OWN_HEADERS
                or k.lower() in ("authorization", "x-api-key")
                or not isinstance(v, str) or not _is_header_value(v)
                for k, v in attribution.items()):
            raise ValueError("attribution must be header names to single-line values")
        self.attribution = dict(attribution)
        if not isinstance(answer_timeout, (int, float)) or isinstance(answer_timeout, bool) \
                or not 0 < answer_timeout <= 3600:
            raise ValueError("answer_timeout must be a number of seconds above 0 and at most 3600")
        self.answer_timeout = float(answer_timeout)

    def ssl_context(self) -> ssl.SSLContext:
        context = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH, cafile=self.ca_file)
        context.check_hostname = True
        context.verify_mode = ssl.CERT_REQUIRED
        return context


_TOKEN_CHARS = frozenset(
    "!#$%&'*+-.^_`|~0123456789"
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")


def _is_header_name(text: str) -> bool:
    return 0 < len(text) <= 128 and all(c in _TOKEN_CHARS for c in text)


def _is_header_value(text: str) -> bool:
    # one line, printable ASCII and spaces and tabs; no control character, no CR or LF
    return len(text) <= 2000 and all(c in "\t" or 32 <= ord(c) <= 126 for c in text)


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
        beta_values=data.get("beta_values"),
        attribution=data.get("attribution"),
        answer_timeout=data.get("answer_timeout", UPSTREAM_TIMEOUT_SECONDS),
    )


LOG_PATH_NONE = "-"


def log_line(event: dict[str, Any]) -> str:
    """One JSON object on one line. Every string is cut at MAX_LOGGED_STRING
    characters, and JSON escaping makes a newline, a quote or a backslash in
    it harmless: the line cannot be forged or split."""
    clean = {key: (value[:MAX_LOGGED_STRING] if isinstance(value, str) else value)
             for key, value in event.items()}
    return json.dumps(clean, separators=(",", ":"), ensure_ascii=True, sort_keys=True)


class _Log:
    """One line per request. Never a body, never a header value."""

    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        self._path = path
        self._handle = None
        if path != LOG_PATH_NONE:
            self._handle = open(path, "a", encoding="utf-8")   # append: the supervisor made the file

    def write(self, event: dict[str, Any]) -> None:
        line = log_line(dict(ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **event))
        text = line + "\n"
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
    cut at the first ``?``, at most MAX_LOGGED_PATH characters; every other
    character ends it. A route the relay passes is one of three fixed strings,
    so nothing of value is lost on the passing side."""
    kept = []
    for c in text:
        if not (c.isascii() and (c.isalnum() or c in "/-_")) or len(kept) >= MAX_LOGGED_PATH:
            break
        kept.append(c)
    return "".join(kept) or "-"


def _upstream_headers(incoming: list[tuple[str, str]], settings: RelaySettings) -> dict[str, str]:
    """The headers the relay sends: its key, the attribution from the
    settings, the three worker headers, and the beta header only when every
    comma-separated value is on the settings list."""
    headers: dict[str, str] = {}
    passed = {name.lower(): value for name, value in incoming if name.lower() in PASSTHROUGH_HEADERS}
    for name, value in settings.attribution.items():
        headers[name] = value
    headers.update(passed)
    beta = _allowed_beta(incoming, settings)
    if beta:
        headers["anthropic-beta"] = beta
    if settings.key_header == "authorization":
        headers["Authorization"] = "Bearer " + settings.model_key
    else:
        headers["x-api-key"] = settings.model_key
    return headers


def _allowed_beta(incoming: list[tuple[str, str]], settings: RelaySettings) -> str | None:
    """The beta values to pass: every value of every anthropic-beta line,
    split on commas, must be on the settings list; one value that is not
    refuses the whole header (and with it the request, by the caller)."""
    allowed = set(settings.beta_values)
    kept: list[str] = []
    for name, value in incoming:
        if name.lower() != BETA_HEADER:
            continue
        for part in value.split(","):
            part = part.strip()
            if part not in allowed:
                return None
            if part not in kept:
                kept.append(part)
    return ",".join(kept) if kept else None


class _BadFraming(Exception):
    """The request head is ambiguous. ``code`` is a fixed word."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class RelayHandler(socketserver.StreamRequestHandler):
    """One request per connection: the client the harness runs opens a new
    connection per call through its loopback listener, and keeping this
    simple leaves no keep-alive state to get wrong.

    One deadline bounds the whole request, head and body together:
    ``REQUEST_DEADLINE_SECONDS`` from the first byte. A slow client cannot
    hold a thread longer than that, whatever it sends, byte by byte."""

    def setup(self) -> None:                                   # noqa: D401 - socketserver API
        super().setup()
        self._deadline = time.monotonic() + REQUEST_DEADLINE_SECONDS
        self._log: _Log = self.server.log                      # type: ignore[attr-defined]
        self._settings: RelaySettings = self.server.settings   # type: ignore[attr-defined]

    def _recv(self, size: int) -> bytes:
        """Read up to ``size`` bytes; b"" at the deadline, closed or timed out."""
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        self.connection.settimeout(left)
        return self.request.recv(size)

    def _read_request_head(self) -> tuple[str, str, list[tuple[str, str]]] | None:
        """Read the request head as a list of (name, value) lines, so a header
        sent twice is seen twice. What arrives after it in the same read is
        the start of the body and is kept in ``_spill``. Refuses a head with
        a bare LF line end, a line without a colon, or a name that is not a
        token."""
        head = bytearray()
        while b"\r\n\r\n" not in head:
            chunk = self._recv(4096)
            if not chunk:
                return None
            head.extend(chunk)
            if len(head) > MAX_HEADER_BYTES:
                return None
        raw = bytes(head)
        marker = raw.index(b"\r\n\r\n") + 4
        self._spill = raw[marker:]
        lines = raw[:marker].split(b"\r\n")
        request = lines[0].decode("latin-1")
        parts = request.split(" ")
        if len(parts) != 3 or parts[2] != "HTTP/1.1" or not parts[0].isalpha() or not parts[1]:
            raise _BadFraming("request line")
        headers: list[tuple[str, str]] = []
        for line in lines[1:]:
            if not line:
                continue
            # A folded continuation line (obsolete line folding) begins with
            # SP or HTAB and holds no colon before its own end or holds one
            # inside a value: either way its "name" is not a token, so it is
            # refused here with the rest. Whitespace between name and colon
            # is refused too: the name must end exactly at the colon.
            name, colon, value = line.decode("latin-1").partition(":")
            if not colon or not _is_header_name(name) or not _is_header_value(value.strip()):
                raise _BadFraming("header line")
            headers.append((name, value.strip()))
        return parts[0].upper(), parts[1], headers

    def _check_framing(self, headers: list[tuple[str, str]], method: str) -> int:
        """The one Content-Length of the request. Refuses: any
        Transfer-Encoding (chunked is one), two Content-Length lines, a
        Content-Length that is not one decimal number. Called before any
        body byte is read."""
        lengths = [value for name, value in headers if name.lower() == "content-length"]
        if any(name.lower() == "transfer-encoding" for name, _value in headers):
            raise _BadFraming("transfer-encoding")
        if len(lengths) > 1:
            raise _BadFraming("two content-length")
        if not lengths:
            if method == "GET":
                return 0
            raise _BadFraming("no content-length")
        text = lengths[0]
        if not text.isdigit() or len(text) > 12:
            raise _BadFraming("bad content-length")
        return int(text)

    def _read_body(self, length: int) -> bytes | None:
        if length > MAX_BODY_BYTES:
            return None
        data = bytearray(getattr(self, "_spill", b"")[:length])
        while len(data) < length:
            chunk = self._recv(min(65536, length - len(data)))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data)

    def _answer(self, status: int, text: str = "") -> None:
        body = text.encode("utf-8")
        reason = {200: "OK", 400: "Bad Request", 403: "Forbidden", 408: "Request Timeout",
                  502: "Bad Gateway", 413: "Payload Too Large"}.get(status, "Error")
        head = ("HTTP/1.1 %d %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                "Connection: close\r\n\r\n" % (status, reason, len(body)))
        try:
            self.wfile.write(head.encode("latin-1") + body)
            self.wfile.flush()
        except OSError:
            pass

    def _error_body(self, message: str) -> str:
        return json.dumps({"type": "error", "error": {"type": "forbidden_error", "message": message}})

    def _deadline_passed(self, method: str = "-", path: str = "-") -> None:
        """The one request deadline ran out. Said once, logged once; the
        client may already be gone, in which case the answer is lost with it."""
        self._log.write({"event": "refused", "method": _log_token(method), "path": _log_token(path),
                         "status": 408, "reason": "deadline"})
        self._answer(408, self._error_body("request deadline passed"))

    def _refuse(self, status: int, reason: str, method: str, path: str) -> None:
        # ``reason`` is one of the relay's fixed words; ``method`` and ``path`` come
        # from the client and reach the log only as a bounded, escaped reduction.
        self._log.write({"event": "refused", "method": _log_token(method), "path": _log_token(path),
                         "status": status, "reason": reason})
        self._answer(status, self._error_body(reason))

    def handle(self) -> None:                                  # noqa: D401 - socketserver API
        try:
            head = self._read_request_head()
            length = None if head is None else self._check_framing(head[2], head[0])
        except _BadFraming as exc:
            self._log.write({"event": "refused", "method": "-", "path": "-", "status": 400,
                             "reason": "framing: " + exc.code})
            self._answer(400, self._error_body("framing refused"))
            return
        except (TimeoutError, socket.timeout):
            # socket.timeout IS an OSError: it must be caught BEFORE the next
            # clause, or a stalled client would be closed with no answer and
            # no log line
            self._deadline_passed()
            return
        except (ValueError, OSError):
            return                                             # closed, or nothing usable: say nothing
        if head is None:
            return
        method, target, headers = head
        # The route is the exact target. A query string is not stripped and
        # forgotten: it is refused, so nothing the worker sends is dropped on the way.
        if (method, target) not in ROUTES:
            self._refuse(403, "route refused", method, target)
            return
        path = target
        if method == "GET" and length:
            self._refuse(400, "body on a GET", method, path)
            return
        body = b""
        if length:
            try:
                body = self._read_body(length) or b""
            except (TimeoutError, socket.timeout):
                self._deadline_passed(method, path)
                return
            if len(body) != length:
                self._refuse(400, "short body", method, path)
                return
            if length > MAX_BODY_BYTES:
                self._refuse(413, "body too large", method, path)
                return
        check = CHECKED_ROUTES.get(path)
        out = body
        if check is not None:
            try:
                document = parse_body(body)
            except BodyError as exc:
                self._refuse(403, "body refused: " + str(exc), method, path)
                return
            reason = check(document, self._settings.models)
            if reason is not None:
                self._refuse(403, "body refused: " + reason, method, path)
                return
            try:
                out = serialise(document)         # the relay's OWN serialisation, never the bytes
            except (ValueError, TypeError) as exc:
                # cannot happen on a value the strict parse built; a worker
                # input must still never end a handler thread without an answer
                self._log.write({"event": "refused", "method": _log_token(method),
                                 "path": _log_token(path), "status": 403,
                                 "reason": "serialise: " + type(exc).__name__})
                self._answer(403, self._error_body("body refused: shape"))
                return
        self._pass(method, path, out, headers)

    def _pass(self, method: str, path: str, body: bytes, headers: list[tuple[str, str]]) -> None:
        settings = self._settings
        beta = _allowed_beta(headers, settings)
        sent_beta = [value for name, value in headers if name.lower() == BETA_HEADER]
        if sent_beta and beta is None:
            # a beta value off the list: refused here, before anything leaves
            self._refuse(403, "beta refused", method, path)
            return
        out_headers = _upstream_headers(headers, settings)
        if method == "POST":
            out_headers["Content-Length"] = str(len(body))
        started = time.monotonic()
        try:
            connection = http.client.HTTPSConnection(
                settings.host, settings.port, timeout=settings.answer_timeout,
                context=settings.ssl_context())
            try:
                connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
                for name, value in out_headers.items():
                    connection.putheader(name, value)
                connection.putheader("Host", settings.host)
                connection.endheaders(body if method == "POST" else None)
                response = connection.getresponse()
                self._relay_response(response)
                self._log.write({"event": "passed", "method": _log_token(method),
                                 "path": _log_token(path), "status": response.status,
                                 "bytes_in": len(body), "ms": int((time.monotonic() - started) * 1000)})
            finally:
                connection.close()
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            self._log.write({"event": "upstream failed", "method": _log_token(method),
                             "path": _log_token(path), "error": type(exc).__name__})
            self._answer(502, json.dumps({"type": "error", "error": {
                "type": "api_error", "message": "relay: router unreachable"}}))

    def _relay_response(self, response: http.client.HTTPResponse) -> None:
        # status line and the headers the client needs; a success body streams
        # through in chunks. An error reaches the worker as status + fixed text.
        if response.status >= 400 or response.status in (301, 302, 303, 307, 308):
            # read and discard: the router's error body and headers never reach the worker
            length = 0
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                length += len(chunk)
            self._log.write({"event": "upstream error", "status": response.status,
                             "bytes_out": length})
            self._answer(response.status, json.dumps({"type": "error", "error": {
                "type": "api_error", "message": UPSTREAM_ERROR_TEXT}}))
            return
        head = "HTTP/1.1 %d %s\r\n" % (response.status, response.reason)
        for name, value in response.getheaders():
            if name.lower() in RESPONSE_PASSTHROUGH_HEADERS:
                head += "%s: %s\r\n" % (name, value)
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
