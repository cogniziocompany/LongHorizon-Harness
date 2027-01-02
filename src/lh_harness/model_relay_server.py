"""The model-only relay, one per run (easybutt0n-440, slice 1, design part 2).

Started by the supervisor OUTSIDE the worker's namespaces, listening on a
unix socket that is bound into them. It passes exactly three routes to the
configured router over TLS with certificate check:

    POST /v1/messages            (the target /v1/messages?beta=true is the same route)
    POST /v1/messages/count_tokens (the same, with ?beta=true)
    GET  /v1/models

Everything else is answered 403 and logged as METHOD and PATH. The one
accepted query is the one the real client sends (Claude Code 2.1.251,
recorded against a loopback stand-in); any other query is refused.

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
import re
import socket
import socketserver
import ssl
import sys
import threading
import time
from datetime import datetime, timezone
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
# The ONE query the real client sends: Claude Code posts to
# ``/v1/messages?beta=true`` (recorded from 2.1.251, repair 1g). That exact
# target is the same route; the query is not forwarded. Every other query is
# refused like every other target.
BETA_QUERY_ROUTES = {("POST", "/v1/messages?beta=true"): "/v1/messages",
                     ("POST", "/v1/messages/count_tokens?beta=true"): "/v1/messages/count_tokens"}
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
# The ONLY header names the ``attribution`` setting may carry: cost
# attribution, nothing else. An ALLOW list: anthropic-beta, the key headers
# and every relay-own line are not on it, so no spelling of them gets in.
ATTRIBUTION_HEADERS = frozenset({"x-litellm-tags", "x-litellm-session-id"})
# At most this many connections are served at once (a setting, the same
# name); one more than that gets a short fixed answer at once.
DEFAULT_MAX_CONNECTIONS = 8
MIN_MAX_CONNECTIONS = 1
MAX_MAX_CONNECTIONS = 256
# The response headers the relay passes back on a success. Everything else
# from the router is dropped: cookies, via, server banners and the like have
# no business in a worker. Retry-After is NOT here and never will be: the
# decision is that the worker never gets it, on a success either.
RESPONSE_PASSTHROUGH_HEADERS = frozenset({
    "content-type", "anthropic-ratelimit-requests-remaining",
    "anthropic-ratelimit-tokens-remaining", "anthropic-ratelimit-requests-reset",
    "anthropic-ratelimit-tokens-reset", "request-id",
})
MAX_LOGGED_PATH = 48
UPSTREAM_ERROR_TEXT = "relay: the router answered with an error"
# A used-up quota (repair 1g, point 5). The relay READS the router's own
# error answer for ONE thing, a reset time, and answers the worker with its
# own FIXED word and that time in the form launcher.py
# ``_parse_provider_reset`` reads (``resets at <ISO-8601 UTC>``); the router's
# text itself never reaches the worker. Each word is one the launcher's
# classifier reads as a BACKOFF CAUSE, so the worker's failure gets the
# quota backoff and not a plain retry at once (repair 1h, point 3):
# ``rate_limit`` is on launcher.py ``_RETRYABLE_CAUSE_SIGNATURES`` and reads
# as provider_rate_limit; ``insufficient_quota`` is on its
# ``_QUOTA_CAUSE_SIGNATURES``, which are tried FIRST, and reads as
# provider_quota. The bare word ``quota`` is on none of its lists (a 402
# that said it was never backed off), so it is not used. A test runs the
# launcher's own classifier over both words and asserts the cause.
QUOTA_STATUSES = frozenset({402, 429})
QUOTA_WORDS = {429: "rate_limit", 402: "insufficient_quota"}
# A reset further out than this is treated as garbage and left out (the
# launcher's own horizon).
MAX_QUOTA_RESET_SECONDS = 7 * 24 * 3600
# The router's error body is read for a reset hint up to this many bytes; the
# rest of it is discarded unread.
MAX_QUOTA_BODY_BYTES = 64 * 1024
# The four patterns below are launcher.py's (_RETRY_AFTER, _TRY_AGAIN_IN,
# _RESET_ISO, _RESET_EPOCH) and _DURATION_PART is its _DURATION_PART, letter
# for letter. The relay does not import the launcher (that pulls the whole
# queue and supervisor stack into a process that must hold nothing of the
# kind), so a test runs BOTH parsers over one list of texts and requires the
# same answer, and the patterns equal: a divergence is a red test.
_RESET_HINTS = (
    ("retry-after", re.compile(
        r"retry[-_ ]?after(?P<ms>[-_ ]?ms)?[\"']?\s*[:=]?\s*(?P<value>\d+(?:\.\d+)?)"
        r"\s*(?P<unit>ms|milliseconds?|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)?(?![a-z])", re.I)),
    ("try-again", re.compile(
        r"try again in\s+(?P<spec>(?:\d+(?:\.\d+)?\s*(?:ms|milliseconds?|hours?|hrs?|h|minutes?|mins?|m|"
        r"seconds?|secs?|s)(?![a-z])[\s,]*(?:and\s+)?)+)", re.I)),
    ("iso", re.compile(
        r"reset(?:s|_at|s_at|s at| at)?[\"']?\s*[:=]?\s*[\"']?"
        r"(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)", re.I)),
    ("epoch", re.compile(
        r"(?:reset(?:s|_at|s_at|s at| at)?[\"']?\s*[:=]?\s*[\"']?|usage limit reached\s*\|\s*)"
        r"(?P<epoch>\d{10})(?:\.\d+)?\b", re.I)),
)
_DURATION_PART = re.compile(
    r"(\d+(?:\.\d+)?)\s*(ms|milliseconds?|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])",
    re.I,
)


def _duration_seconds(value: float, unit: str | None) -> float:
    unit = (unit or "s").lower()
    if unit.startswith("ms") or unit.startswith("milli"):
        return value / 1000.0
    if unit.startswith("h"):
        return value * 3600.0
    if unit.startswith("m"):
        return value * 60.0
    return value


def _parse_reset(text: str, now: float) -> float | None:
    """The latest reset time named in a router's error text, as epoch seconds.

    The four shapes launcher.py reads, so the relay's own answer, which
    carries the time parsed here, is read back by the launcher's own parser.
    ``None`` when the text names none, or only one in the past or more than a
    week out."""
    candidates: list[float] = []
    for kind, pattern in _RESET_HINTS:
        for match in pattern.finditer(text):
            try:
                if kind == "retry-after":
                    unit = "ms" if match.group("ms") else match.group("unit")
                    candidates.append(now + _duration_seconds(float(match.group("value")), unit))
                elif kind == "try-again":
                    total = sum(_duration_seconds(float(p.group(1)), p.group(2)) for p in
                                _DURATION_PART.finditer(match.group("spec")))
                    if total > 0:
                        candidates.append(now + total)
                elif kind == "iso":
                    raw = match.group("ts").replace(" ", "T")
                    if raw.endswith(("Z", "z")):
                        raw = raw[:-1] + "+00:00"
                    parsed = datetime.fromisoformat(raw)
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    candidates.append(parsed.timestamp())
                else:
                    candidates.append(float(match.group("epoch")))
            except (ValueError, OverflowError):
                continue                                   # a date that does not exist: not a hint
    valid = [ts for ts in candidates if now < ts <= now + MAX_QUOTA_RESET_SECONDS]
    return max(valid) if valid else None


def quota_answer_text(status: int, reset: float | None) -> str:
    """The relay's answer to the worker on a used-up quota: its fixed word
    for the status, and the reset time it parsed itself, in the form
    ``resets at <ISO-8601 UTC>``, which ``_parse_provider_reset`` reads.
    Called for a status of QUOTA_STATUSES only, so every status has its
    word; any other is a KeyError here, not a word nobody chose."""
    word = QUOTA_WORDS[status]
    if reset is None:
        return "relay: %s" % word
    return "relay: %s, resets at %s" % (word, datetime.fromtimestamp(reset, tz=timezone.utc)
                                        .strftime("%Y-%m-%dT%H:%M:%SZ"))


class RelaySettings:
    """What the relay needs, all of it from one JSON file outside the worker.

    ``router_url``     the model router, https, no path
    ``model_key``      the key the relay puts on every call it passes
    ``models``         the model names the body may name; empty = refuse every model
    ``key_header``     how the router takes the key: "authorization" (Bearer) or "x-api-key"
    ``log_path``       one line per request, "-" for stderr
    ``beta_values``    the anthropic-beta values the relay passes on; absent or empty = none.
                       THE CLIENT DOES NOT STOP SENDING BETAS: Claude Code 2.1.251 with
                       CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1 (how the worker runs,
                       slice 2) still sends ``claude-code-20250219,interleaved-thinking-2025-05-14,
                       mid-conversation-system-2026-04-07,effort-2025-11-24`` on every call,
                       and posts to ``/v1/messages?beta=true``; with the variable unset it sends
                       three more and a ``context_management`` key the relay refuses. So the
                       four values go on this list, and the client that sends them passes.
                       THREE MORE VALUES ARE RECORDED, and each belongs on this list or that
                       real call is refused ``beta refused`` (repair 1h, one long session):
                       ``token-counting-2024-11-01`` on EVERY /v1/messages/count_tokens call
                       (the client's /context command made 14, and it asks for the count
                       whenever its context is large); ``context-1m-2025-08-07`` and
                       ``fallback-credit-2026-06-01`` on the call of a SUB-AGENT the
                       client starts (the Task tool). The beta list is one list for the
                       whole worker: the relay keeps the values a call sent and drops
                       the rest, so a value for one kind of call refuses no other.
    ``models``         must hold every model name the client may name: a sub-agent
                       (the Explore type, started with the Task tool) was RECORDED naming
                       ANOTHER model than the session's - chosen by the client for that
                       type, not configured by the worker - and a model not on the
                       list is refused before anything reaches the router.
    ``attribution``    headers the relay adds to every call (cost attribution), from this
                       file; absent = none added. The names must be on ATTRIBUTION_HEADERS
    ``answer_timeout`` seconds the relay waits for the router's WHOLE answer, head and
                       body together, one monotonic deadline
    ``max_connections`` how many connections are served at once; one more is refused
    """

    __slots__ = ("router_url", "model_key", "models", "key_header", "log_path", "host", "port",
                 "ca_file", "beta_values", "attribution", "answer_timeout", "max_connections")

    def __init__(self, router_url: str, model_key: str, models: list[str], key_header: str,
                 log_path: str, ca_file: str | None = None, beta_values: list[str] | None = None,
                 attribution: dict[str, str] | None = None,
                 answer_timeout: float = UPSTREAM_TIMEOUT_SECONDS,
                 max_connections: int = DEFAULT_MAX_CONNECTIONS) -> None:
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
        # Cost attribution, added by the relay from this file. The names are
        # an ALLOW list, so no other settings key can emit a beta header, in
        # any spelling: a name not on the list is refused here at load.
        if attribution is None:
            attribution = {}
        if not isinstance(attribution, dict) or any(
                not isinstance(k, str) or k.lower() not in ATTRIBUTION_HEADERS
                or not isinstance(v, str) or not _is_header_value(v)
                for k, v in attribution.items()):
            raise ValueError("attribution must be %s to single-line values"
                             % ", ".join(sorted(ATTRIBUTION_HEADERS)))
        self.attribution = dict(attribution)
        if not isinstance(answer_timeout, (int, float)) or isinstance(answer_timeout, bool) \
                or not 0 < answer_timeout <= 3600:
            raise ValueError("answer_timeout must be a number of seconds above 0 and at most 3600")
        self.answer_timeout = float(answer_timeout)
        if type(max_connections) is not int \
                or not MIN_MAX_CONNECTIONS <= max_connections <= MAX_MAX_CONNECTIONS:
            raise ValueError("max_connections must be an integer from %d to %d"
                             % (MIN_MAX_CONNECTIONS, MAX_MAX_CONNECTIONS))
        self.max_connections = max_connections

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
        max_connections=data.get("max_connections", DEFAULT_MAX_CONNECTIONS),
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
        # The route is the exact target, with the one recorded alias. A query
        # string is not stripped and forgotten: any other is refused, so
        # nothing the worker sends is dropped on the way.
        path = BETA_QUERY_ROUTES.get((method, target))
        if path is None:
            if (method, target) in ROUTES:
                path = target
            else:
                self._refuse_after_body(403, "route refused", method, target, headers, length)
                return
        if method == "GET" and length:
            self._refuse(400, "body on a GET", method, path)
            return
        if length > MAX_BODY_BYTES:
            # said before anything of it is read: the relay never holds a body
            # over the limit, and never reads one either (the connection ends)
            self._refuse(413, "body too large", method, path)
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

    def _refuse_after_body(self, status: int, reason: str, method: str, target: str,
                           headers: list[tuple[str, str]], length: int | None) -> None:
        """A refusal decided on the request LINE, before the body is read.

        The client has sent, or is still sending, its body. Answering at once
        and closing makes the client see a reset (its write fails before it
        reads the answer) instead of the refusal, and a client that never
        learns the refusal retries the same call. So the body is read and
        DISCARDED first: up to the size limit, inside the request deadline
        (the read is the same bounded ``_recv``), in the connection's own slot;
        then the fixed answer is written. What was read reaches nothing."""
        if length and length <= MAX_BODY_BYTES:
            try:
                self._read_body(length)
            except (TimeoutError, socket.timeout, OSError):
                pass                                       # the deadline or the client ended it
        self._refuse(status, reason, method, target)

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
        # ONE monotonic deadline over the router's WHOLE answer, the connect,
        # the head and the body together, however the bytes arrive: a watchdog
        # shuts the upstream socket when the time is up. One clock, one
        # mechanism: it reaches the head too, which http.client parses under
        # readline calls of its own, and a body trickled a byte at a time
        # ends at the deadline and not per byte. The connect is bounded by the
        # socket timeout the connection is built with; the watchdog is armed
        # the moment the connect is done, with the time LEFT (a connect that
        # ate the whole window leaves none, and the next read ends at once).
        self._answer_until = started + settings.answer_timeout
        watchdog: list[threading.Timer] = []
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
                watchdog.append(self._start_watchdog(connection))
                response = connection.getresponse()
                if self._relay_response(response):                  # its True = whole, inside the deadline
                    self._log.write({"event": "passed", "method": _log_token(method),
                                     "path": _log_token(path), "status": response.status,
                                     "bytes_in": len(body), "ms": int((time.monotonic() - started) * 1000)})
            finally:
                for timer in watchdog:
                    timer.cancel()
                connection.close()
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            self._log.write({"event": "upstream failed", "method": _log_token(method),
                             "path": _log_token(path), "error": type(exc).__name__})
            self._answer(502, json.dumps({"type": "error", "error": {
                "type": "api_error", "message": "relay: router unreachable"}}))

    def _answer_complete(self) -> bool:
        """True when the deadline held to the end of the answer. A socket the
        watchdog shut reads as a clean end too, so the clock is asked."""
        return time.monotonic() < self._answer_until

    def _start_watchdog(self, connection: http.client.HTTPSConnection) -> threading.Timer:
        """A timer for the answer deadline that shuts the upstream socket
        when it fires, so a read blocked anywhere (the head included) ends.
        Cancelled by the caller when the answer is done."""
        left = max(0.0, self._answer_until - time.monotonic())

        def fire() -> None:
            sock = connection.sock
            if sock is None:
                return
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass                                           # already closed: the deadline held

        timer = threading.Timer(left, fire)
        timer.daemon = True
        timer.start()
        return timer

    def _relay_response(self, response: http.client.HTTPResponse) -> bool:
        """Pass the router's answer to the worker. True when it was complete.

        The status line and the headers the client needs; a success body
        streams through in chunks until the router ends it or the watchdog
        ends it at the deadline. An error (every 3xx, 4xx and 5xx) reaches
        the worker as status + fixed text. True only when the answer was
        whole: the caller writes ``passed`` on True and nothing else."""
        if response.status >= 300:
            # every 3xx and every 4xx/5xx, 300 and 304 among them: for the
            # worker each is an error. Read and discard: the router's error
            # body and headers never reach the worker, Retry-After included.
            # The watchdog ends a body that runs past the deadline; the worker
            # gets the status and the fixed text either way, the cut logged.
            # Its shutdown may come out of the read as an error and not as a
            # clean end: caught here as the success branch catches it, so it
            # never reaches the caller's handler as a 502.
            length = 0
            complete = False
            cut = "deadline"
            kept = bytearray()                            # only for a quota status, bounded
            try:
                while True:
                    chunk = response.read1(65536)
                    if not chunk:
                        break
                    length += len(chunk)
                    if response.status in QUOTA_STATUSES and len(kept) < MAX_QUOTA_BODY_BYTES:
                        kept += chunk[:MAX_QUOTA_BODY_BYTES - len(kept)]
                complete = self._answer_complete()
            except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
                cut = type(exc).__name__
            self._log.write({"event": "upstream error", "status": response.status,
                             "bytes_out": length})
            if not complete:
                self._log.write({"event": "answer cut", "error": cut})
            if response.status in QUOTA_STATUSES:
                # the relay's OWN word and a time IT parsed; the router's
                # text, its headers and Retry-After never reach the worker
                reset = _parse_reset(kept.decode("utf-8", "replace"), time.time())
                text = quota_answer_text(response.status, reset)
            else:
                text = UPSTREAM_ERROR_TEXT
            self._answer(response.status, json.dumps({"type": "error", "error": {
                "type": "api_error", "message": text}}))
            return complete
        head = "HTTP/1.1 %d %s\r\n" % (response.status, response.reason)
        for name, value in response.getheaders():
            if name.lower() in RESPONSE_PASSTHROUGH_HEADERS:
                head += "%s: %s\r\n" % (name, value)
        length = response.getheader("Content-Length")
        head += ("Connection: close\r\n\r\n" if length is None
                 else "Content-Length: %s\r\nConnection: close\r\n\r\n" % length)
        try:
            self.wfile.write(head.encode("latin-1"))
        except OSError:
            return False                                          # the worker is gone
        complete = False
        cut = "deadline"
        try:
            while True:
                # read1: at most one system call per turn, so an SSE stream
                # reaches the client as it arrives. read(65536) would wait
                # for the whole buffer and deliver a stream in bursts. The
                # deadline is the watchdog's: it shuts this socket when the
                # time is up, and the read below ends.
                chunk = response.read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
            # A shut socket reads as a clean end too: the answer is complete
            # only when the deadline held to the end.
            complete = self._answer_complete()
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            # The deadline ended the answer, or the router or the worker went
            # away. The stream ends HERE: no 502 after a partial body. The
            # worker sees a short body (its client raises on Content-Length)
            # or a cut stream, never a complete-looking answer that ran
            # past the deadline.
            cut = type(exc).__name__
        if not complete:
            # one line, whichever way it ended: the clock, or the error
            self._log.write({"event": "answer cut", "error": cut})
        return complete

    def log_message(self, *_args: object) -> None:             # silence socketserver's own logging
        return


class RelayServer(socketserver.ThreadingUnixStreamServer):
    """At most ``settings.max_connections`` connections are served at once.

    The slot is taken BEFORE a thread is started, so there is never a thread
    without a place: one connection over the bound is answered at once, in
    the accept loop, with a short fixed 503 and no thread of its own. A
    slow client holds one slot for at most the request deadline. A NAMED
    LIMIT, no defect: under a flood of such connections a client may see a
    broken connection in place of the fixed 503 (the answer is written and
    the socket closed without reading the request); nothing passes, and
    the places come back."""
    allow_reuse_address = False
    daemon_threads = True
    OVERLOAD_STATUS = 503
    OVERLOAD_TEXT = "relay: too many connections"

    def __init__(self, socket_path: str, settings: RelaySettings, log: _Log) -> None:
        self.settings = settings
        self.log = log
        self._slots = threading.BoundedSemaphore(settings.max_connections)
        super().__init__(socket_path, RelayHandler)

    def process_request(self, request: socket.socket, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            # over the bound: answered here, at once, and no thread is started
            self.log.write({"event": "refused", "method": "-", "path": "-",
                            "status": self.OVERLOAD_STATUS, "reason": "overload"})
            try:
                request.settimeout(5)
                request.sendall(self._overload_answer())
            except OSError:
                pass                                             # it is gone already: nothing to answer
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise                                                # no thread: the slot is free again

    def process_request_thread(self, request: socket.socket, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()                                # the thread ends: its place is free

    def _overload_answer(self) -> bytes:
        body = json.dumps({"type": "error", "error": {
            "type": "overloaded_error", "message": self.OVERLOAD_TEXT}}).encode("utf-8")
        return ("HTTP/1.1 %d Service Unavailable\r\nContent-Type: application/json\r\n"
                "Content-Length: %d\r\nConnection: close\r\n\r\n" % (self.OVERLOAD_STATUS, len(body))
                ).encode("latin-1") + body


def serve(socket_path: str, settings: RelaySettings, log: _Log | None = None) -> None:
    """Listen until the process is killed. The socket is made with mode 600
    for the one user the worker runs as; the supervisor removes it at the end.
    Raises ``OSError`` when the socket path cannot be used; ``main`` turns
    that into the fixed word."""
    if os.path.exists(socket_path):
        os.unlink(socket_path)
    if log is None:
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


def _make_undumpable() -> bool:
    """PR_SET_DUMPABLE 0, and True only when PR_GET_DUMPABLE then answers 0. A prctl that fails answers -1 and raises nothing."""
    try:
        import ctypes

        prctl = ctypes.CDLL("libc.so.6", use_errno=True).prctl
        return prctl(4, 0, 0, 0, 0) == 0 and prctl(3, 0, 0, 0, 0) == 0
    except Exception:
        return False


def main(argv: list[str] | None = None) -> int:
    """``python -m lh_harness.model_relay_server <socket> <settings.json>``.

    Every way this can fail to START ends in the fixed word
    ``isolation_unavailable`` on stderr and a non-zero code, never a
    traceback: an unusable settings file, and a socket path or a log file
    that cannot be opened (a folder in the way, a folder that does not
    exist, no permission). The launcher never classifies the text (design 6)."""
    # The FIRST act of this process, before anything is read: it becomes
    # undumpable, so there is no window in which the model key is in its
    # memory and a core dump of it is still possible. Not proved = no start.
    if not _make_undumpable():
        sys.stderr.write("isolation_unavailable: the relay could not be made undumpable\n")
        return 3
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 2:
        sys.stderr.write("usage: model_relay_server <socket-path> <settings.json>\n")
        return 2
    try:
        settings = load_settings(argv[1])
        log = _Log(settings.log_path)
    except (OSError, ValueError) as exc:
        # the reason is a fixed word plus this text; the launcher never classifies the text (design 6)
        sys.stderr.write("isolation_unavailable: relay settings refused: %s\n" % exc)
        return 3
    try:
        serve(argv[0], settings, log)
    except OSError as exc:
        log.close()
        sys.stderr.write("isolation_unavailable: relay socket refused: %s\n" % exc)
        return 4
    return 0


if __name__ == "__main__":                                     # pragma: no cover - a process entry
    sys.exit(main())