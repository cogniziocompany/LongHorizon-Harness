"""FastAPI REST/WebSocket server for the Web workbench."""

from __future__ import annotations

import asyncio
import base64
import binascii
import gzip
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import threading
import tracemalloc
from collections import OrderedDict
import time
import uuid
import zlib
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from fastapi import Body, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

from ..dashboard.state import DashboardState
from ..launcher import (
    Launcher,
    clear_maintenance_launch_pause,
    maintenance_manifest_path,
    read_maintenance_launch_pause,
    read_maintenance_manifest,
    set_maintenance_launch_pause,
)
from ..mcp_profiles import _default_profile_for_role, gateway_configured, list_available_profiles
from ..caller_auth import (
    ANON_CALLER,
    ANNOTATE_TOOL,
    RESOLVE_TOOL,
    caller_configs_or_defaults,
    captured_secret,
    compute_signature,
    emit_caller_audit,
    emit_refusal_audit,
    enqueue_rate_violation,
    header_names,
    may_delete_entry,
    resolve_rest_caller,
    rounds_clamp_violation,
    run_control_allowed,
    tool_allowed,
)
from ..mcp_tools import dispatch as _dispatch_mcp_tool, normalize_request_token, tools_manifest
from .. import effect_lease, effect_lease_wire
from ..overseer_state import resolve_overseer_root
from ..duplicate_work import find_duplicate_work
from . import mcp_jsonrpc as mcp_protocol
from . import memory_debug
from ..build_info import build_info
from ..credential_mask import mask_credential_value, mask_credentials
from ..model_catalog import discover_model_catalog
from ..supervisor.service import (
    IdempotencyConflict,
    RunSupervisor,
    _finish_policy_line,
    run_mirror_repair_in_background,
)
from ..supervisor.lifecycle import (
    ACTIVE_STATUSES,
    TERMINAL_STATUSES,
    canonical_lifecycle_status,
    is_active_status,
    resume_epoch,
)
from ..supervisor.control_bus import (
    CommandConflict,
    RevisionConflict,
    _append_jsonl,
    _atomic_bytes_write,
    _read_json_file,
)
from ..fleet import get_reporter
from ..fleet.channel import get_channel, loopback_api_base, start_channel, stop_channel
from ..queue import (
    PgQueueStore,
    QueueStore,
    DuplicateQueueEntryError,
    UnknownQueueFieldError,
    default_queue_config,
    queue_config_from_config,
    read_lease,
    validate_on_lost_executor,
    validate_time_limit_minutes,
    _select_queue_store,
)
from ..types import DEFAULT_CODEX_MODEL, DEFAULT_MAX_ROUNDS, MAX_ROUNDS
from ..workspace_guard import (
    WorkspaceBaseError,
    probe_open_pr_gh,
    require_git_checkout,
    resolve_run_base,
)
from ..utils.agent_cli import resolve_codex_binary, resolve_dsh_binary, resolve_opencode_binary
from ..utils.run_boundary import safe_run_control, safe_run_dir, safe_run_logs, safe_run_role, safe_run_rounds

import logging

from .events import EventTailer

logger = logging.getLogger(__name__)

# The standalone workbench has no project ``config.toml`` of its own (one
# server can host runs across many workspaces), so the New Task form's
# starting agent/model has always been a hardcoded "codex" literal here,
# ignoring whatever the deployment actually wants to route to. Let an
# operator set the workbench-wide default via environment instead, same way
# --base-url/--api-key already reach the spawned agent CLI through the
# process environment rather than a per-workspace file.
_WEB_DEFAULT_AGENT = os.environ.get("LH_HARNESS_WEB_DEFAULT_AGENT") or "codex"
_WEB_DEFAULT_MODEL = os.environ.get("LH_HARNESS_WEB_DEFAULT_MODEL") or DEFAULT_CODEX_MODEL
_WEB_DEFAULT_MANAGER_MODEL = (
    os.environ.get("LH_HARNESS_WEB_DEFAULT_MANAGER_MODEL") or _WEB_DEFAULT_MODEL
)
_WEB_DEFAULT_AUDITOR_MODEL = (
    os.environ.get("LH_HARNESS_WEB_DEFAULT_AUDITOR_MODEL") or _WEB_DEFAULT_MODEL
)
from .protocol import build_meta
from .snapshot import _provenance, build_run_summary, build_snapshot
from .experience_routes import register_experience_api


# ----------------------------------------------------- effect-lease helpers --
# A tiny proxy exposing ``.app`` so the wire installer (which expects a
# ``Request``-shaped object) can attach a gate to ``app.state`` directly
# during ``create_app``.  ``install_gate`` reads ``request.app.state`` only.
class _RequestProxy:
    __slots__ = ("app", "state")

    def __init__(self, app: Any) -> None:
        self.app = app
        self.state = app.state


def _lease_db_path(runs_root: Any) -> Path | None:
    """Return the lease-DB path next to the settings store.

    When the deployment does not have a settings store (no DB path env),
    fall back to ``<runs_root>/.lh-harness/lease.db`` if a runs root is
    available.  When neither is available, return None and the wire layer
    stays inert (the flag is set but there is nowhere to persist).
    """
    from ..settings_store import DB_ENV as _DB_ENV

    db_env = os.environ.get(_DB_ENV)
    if db_env:
        return Path(db_env + effect_lease.LEASE_DB_SUFFIX)
    if runs_root:
        return Path(runs_root) / ".lh-harness" / "lease.db"
    return None

# Vite builds directly into this directory, so a source checkout and an
# installed wheel resolve the same path.  It is absent until the frontend is
# built; the API then serves JSON only.
_STATIC_DIR = Path(__file__).resolve().parents[1] / "_frontend" / "web" / "dist"
_DASHBOARD_MIME_TYPES = {
    ".js": "application/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
}

_MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
_MAX_CONTROL_BODY_BYTES = 1 * 1024 * 1024
# Both byte bounds are configurable through the settings DB (catalog entries in
# ``settings_store``); ``apply_startup_settings`` copies DB values over the
# environment at service start, so ``os.environ`` is the read path.  Defaults
# keep the historic behavior unchanged until an admin configures a value.
_ENV_MAX_ARTIFACT_BYTES = "LH_HARNESS_MAX_ARTIFACT_BYTES"
_ENV_MAX_TRANSCRIPT_BYTES = "LH_HARNESS_MAX_TRANSCRIPT_BYTES"
# Hard cap for the chunked transcript upload path (reporter -> ingest): a run
# file larger than this is never accepted, even in chunks.
_MAX_TRANSCRIPT_BYTES = 64 * 1024 * 1024
# The reporter emits 512 KiB raw slices; the inflate ceiling is what the
# receiver tolerates per chunk.  Chunk bodies fit inside
# ``_MAX_CONTROL_BODY_BYTES`` (gzip+base64 of 512 KiB stays under 1 MB).
_MAX_CHUNK_INFLATE_BYTES = 8 * 1024 * 1024
_MAX_UPLOAD_CHUNKS = 4096
_SAFE_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,256}")
_ROLE_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _bounded_int_setting(name: str, default: int) -> int:
    """Environment-backed integer bound (settings DB is applied to env at start).

    Missing, unparsable, or absurd values fall back to ``default`` so a bad
    setting can never disable a server-side bound.
    """

    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if not 1 <= value <= 1024 * 1024 * 1024:
        return default
    return value


def _max_artifact_bytes() -> int:
    return _bounded_int_setting(_ENV_MAX_ARTIFACT_BYTES, _MAX_ARTIFACT_BYTES)


def _max_transcript_bytes() -> int:
    return _bounded_int_setting(_ENV_MAX_TRANSCRIPT_BYTES, _MAX_TRANSCRIPT_BYTES)


def _gunzip_bounded(data: bytes, limit: int) -> bytes | None:
    """Inflate one gzip chunk with a hard output ceiling (zip-bomb guard)."""

    try:
        decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)
        out = decompressor.decompress(data, limit + 1)
        if len(out) > limit or decompressor.unconsumed_tail:
            return None
        out += decompressor.flush(limit + 1 - len(out))
        if len(out) > limit or decompressor.unused_data:
            return None
        return out
    except zlib.error:
        return None


_upload_locks: dict[str, threading.Lock] = {}
_upload_locks_guard = threading.Lock()
# The map is keyed by spool path, so it grows once per distinct upload.  Bound
# it: past the ceiling, unlocked entries are evicted until the map fits.  A
# lock handed out by an in-flight call is still referenced by that caller, so
# eviction never breaks mutual exclusion for live uploads (the lock object
# stays alive and held); a same-key request racing the eviction simply builds
# a fresh lock and serializes on the on-disk meta.json under the new one.
_MAX_UPLOAD_LOCKS = 4096


def _upload_lock_for(key: str) -> threading.Lock:
    with _upload_locks_guard:
        lock = _upload_locks.get(key)
        if lock is None:
            if len(_upload_locks) >= _MAX_UPLOAD_LOCKS:
                for stale in [
                    stale_key
                    for stale_key, stale_lock in _upload_locks.items()
                    if not stale_lock.locked()
                ]:
                    del _upload_locks[stale]
                    if len(_upload_locks) < _MAX_UPLOAD_LOCKS:
                        break
            lock = threading.Lock()
            _upload_locks[key] = lock
        return lock


def _store_upload_chunk(
    log_dir: Path,
    round_index: int,
    envelope: Any,
    *,
    hard_cap: int,
) -> dict[str, Any]:
    """Spool one chunk of a chunked artifact upload to disk and assemble on completion.

    Every chunk lands in a per-upload spool directory as it arrives (never more
    than one chunk in memory); when the last missing chunk arrives the parts are
    concatenated in index order into the assembled file with 64 KiB reads, the
    sha256 of the assembled bytes is verified, and the spooled parts are removed.
    The whole transcript is therefore never resident in the web process.
    """

    if not isinstance(envelope, dict):
        raise HTTPException(status_code=400, detail="chunk envelope must be an object")
    kind = envelope.get("kind")
    if kind not in {"artifact", "trajectory"}:
        raise HTTPException(status_code=400, detail="kind must be artifact or trajectory")
    name = envelope.get("name")
    if not isinstance(name, str) or not _SAFE_NAME_RE.fullmatch(name) or name in {".", ".."}:
        raise HTTPException(status_code=400, detail="invalid artifact name")
    role = envelope.get("role")
    if kind == "trajectory":
        if not isinstance(role, str) or not _ROLE_TOKEN_RE.fullmatch(role):
            raise HTTPException(status_code=400, detail="invalid trajectory role")
    elif role is not None:
        raise HTTPException(status_code=400, detail="role is only valid for trajectories")
    if envelope.get("encoding") != "gzip+base64":
        raise HTTPException(status_code=400, detail="encoding must be gzip+base64")
    sha256 = envelope.get("sha256")
    if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
        raise HTTPException(status_code=400, detail="sha256 must be 64 lowercase hex chars")
    try:
        total_bytes = int(envelope.get("bytes"))
        chunk_count = int(envelope.get("chunk_count"))
        chunk_index = int(envelope.get("chunk_index"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="bytes/chunk_count/chunk_index must be integers") from None
    if total_bytes < 1 or total_bytes > hard_cap:
        raise HTTPException(status_code=413, detail="transcript exceeds the configured upload cap")
    if not 1 <= chunk_count <= _MAX_UPLOAD_CHUNKS or not 0 <= chunk_index < chunk_count:
        raise HTTPException(status_code=400, detail="chunk index/count out of range")
    data = envelope.get("data")
    if not isinstance(data, str) or not data:
        raise HTTPException(status_code=400, detail="chunk data must be base64 text")
    try:
        compressed = base64.b64decode(data.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError, binascii.Error):
        raise HTTPException(status_code=400, detail="chunk data is not valid base64") from None
    raw_chunk = _gunzip_bounded(compressed, _MAX_CHUNK_INFLATE_BYTES)
    if raw_chunk is None:
        raise HTTPException(status_code=413, detail="chunk inflates beyond the per-chunk cap")
    if chunk_index < chunk_count - 1 and not raw_chunk:
        raise HTTPException(status_code=400, detail="intermediate chunks must not be empty")

    upload_root = Path(log_dir) / "_artifact_uploads" / f"round_{round_index:03d}"
    spool = upload_root / f".upload-{sha256[:16]}"
    lock = _upload_lock_for(str(spool))
    with lock:
        try:
            resolved_root = Path(log_dir).resolve(strict=False)
            spool.mkdir(parents=True, exist_ok=True)
            resolved_spool = spool.resolve(strict=False)
            resolved_spool.relative_to(resolved_root)
            if resolved_spool.is_symlink() or upload_root.is_symlink():
                raise OSError("spool path must not be a symlink")
        except (OSError, RuntimeError, ValueError):
            raise HTTPException(status_code=400, detail="upload target is not writable here") from None

        meta_path = spool / "meta.json"
        meta: dict[str, Any] = {}
        if meta_path.exists():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None
            if isinstance(loaded, dict):
                meta = loaded
        if meta:
            for field, expected in (
                ("sha256", sha256),
                ("bytes", total_bytes),
                ("chunk_count", chunk_count),
                ("name", name),
                ("kind", kind),
            ):
                if meta.get(field) != expected:
                    raise HTTPException(status_code=409, detail=f"chunk envelope conflicts on {field}")
        received: set[int] = {int(i) for i in meta.get("received", []) if isinstance(i, int)}

        part_path = spool / f"chunk_{chunk_index:06d}.part"
        try:
            fd = os.open(part_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            try:
                view = memoryview(raw_chunk)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            raise HTTPException(status_code=500, detail="failed to spool chunk") from None
        received.add(chunk_index)

        complete = len(received) == chunk_count
        meta = {
            "run_upload": True,
            "kind": kind,
            "role": role if kind == "trajectory" else None,
            "name": name,
            "bytes": total_bytes,
            "sha256": sha256,
            "chunk_count": chunk_count,
            "received": sorted(received),
            "complete": complete,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if not complete:
            _write_meta(meta_path, meta)
            return {"ok": True, "received": len(received), "complete": False}

        assembled_path = upload_root / name
        digest = hashlib.sha256()
        assembled_size = 0
        try:
            out_fd = os.open(assembled_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            try:
                for index in range(chunk_count):
                    part = spool / f"chunk_{index:06d}.part"
                    in_fd = os.open(part, os.O_RDONLY | os.O_NOFOLLOW)
                    try:
                        while True:
                            buf = os.read(in_fd, 64 * 1024)
                            if not buf:
                                break
                            digest.update(buf)
                            assembled_size += len(buf)
                            view = memoryview(buf)
                            while view:
                                view = view[os.write(out_fd, view) :]
                    finally:
                        os.close(in_fd)
                os.fsync(out_fd)
            finally:
                os.close(out_fd)
        except OSError:
            raise HTTPException(status_code=500, detail="failed to assemble transcript") from None
        if digest.hexdigest() != sha256 or assembled_size != total_bytes:
            try:
                assembled_path.unlink()
            except OSError:
                pass
            _write_meta(meta_path, {**meta, "complete": False, "last_error": "sha256 mismatch"})
            raise HTTPException(status_code=422, detail="assembled bytes failed the sha256 check")
        # Assembly verified: drop this upload's own spool part files.
        for index in range(chunk_count):
            try:
                (spool / f"chunk_{index:06d}.part").unlink()
            except OSError:
                pass
        meta["assembled_at"] = meta["updated_at"]
        _write_meta(meta_path, meta)
        return {"ok": True, "received": len(received), "complete": True, "path": str(assembled_path)}


def _write_meta(meta_path: Path, meta: dict[str, Any]) -> None:
    tmp = meta_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, meta_path)

# Agent-produced artifacts are untrusted.  Only a small, explicit raster
# allow-list is rendered in the dashboard origin; everything else is a
# download (including SVG, PDF and browser document formats).  Do not derive
# this decision from ``mimetypes.guess_type`` alone: several platforms report
# SVG/XHTML as an executable document type.
_INLINE_RASTER_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
}
_TEXT_ARTIFACT_SUFFIXES = {
    ".txt", ".md", ".markdown", ".json", ".jsonl", ".log", ".csv", ".tsv",
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".css", ".scss",
    ".html", ".htm", ".xhtml", ".xht", ".xml", ".svg", ".svgz", ".yaml", ".yml",
    ".toml", ".ini", ".sh", ".zsh", ".bash", ".diff", ".patch", ".rst",
}


def _artifact_content_disposition(disposition: str, name: str) -> str:
    """Build a header-safe, Unicode-preserving Content-Disposition value.

    ``name`` comes from an agent-controlled directory entry.  A quoted raw
    filename is not sufficient: quotes/newlines can corrupt the header and
    non-Latin names cannot be encoded by the Latin-1 ASGI header transport.
    Keep a conservative ASCII fallback for old clients and add RFC 5987's
    ``filename*`` for clients that understand UTF-8.
    """

    original = str(name or "artifact").replace("\r", "_").replace("\n", "_")
    suffix = Path(original).suffix
    safe_suffix = suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,16}", suffix) else ""
    stem_source = original[: -len(suffix)] if suffix else original
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem_source).strip("._-") or "artifact"
    fallback = f"{safe_stem[: max(1, 120 - len(safe_suffix))]}{safe_suffix}"
    return f"{disposition}; filename=\"{fallback}\"; filename*=UTF-8''{quote(original, safe='')}"

# Native browser WebSocket clients cannot set an ``Authorization`` header.
# Passing the long-lived bearer in ``?token=`` leaks it into access logs,
# reverse-proxy traces, browser history, and copied URLs.  Built-in clients use
# two URL-safe subprotocols instead: a public marker plus a base64url-encoded
# token.  The server echoes only the marker during the handshake.
_WS_AUTH_MARKER = "lh-harness-auth.v1"
_WS_AUTH_TOKEN_PREFIX = "lh-harness-token."


def _is_loopback_host(host: str) -> bool:
    value = str(host or "").strip().lower().strip("[]")
    if value in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _request_hostname(host_header: str) -> str:
    """Return the hostname from a Host header, ignoring an optional port."""

    value = str(host_header or "").strip()
    if not value:
        return ""
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return ""
        return value[1:end]
    if value.count(":") == 1:
        return value.rsplit(":", 1)[0]
    return value


def _host_header_allowed(host_header: str, bind_host: str) -> bool:
    hostname = _request_hostname(host_header)
    if not hostname:
        return False
    if _is_loopback_host(hostname):
        return True
    configured = str(bind_host or "").strip().lower().strip("[]")
    return bool(configured) and hostname.lower() == configured


def _is_json_content_type(value: str | None) -> bool:
    media = (value or "").split(";", 1)[0].strip().lower()
    return media == "application/json"


async def _cache_bounded_request_body(request: Request, limit: int) -> bool:
    """Buffer at most ``limit`` bytes and replay them to the route handler.

    ``Request.body()`` consumes the complete ASGI stream before its caller can
    inspect the size.  Reading the documented streaming interface lets the
    control plane reject an undeclared/chunked oversized body as soon as it
    crosses the limit.  Starlette's middleware request wrapper replays the
    cached body to ``call_next``.
    """

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            return False
        body.extend(chunk)
    request._body = bytes(body)
    return True


def _configured_token(explicit: str | None) -> str | None:
    value = explicit if explicit is not None else os.environ.get("LH_HARNESS_WEB_TOKEN")
    value = str(value or "").strip()
    return value or None


def _bearer_matches(value: str | None, token: str | None) -> bool:
    if token is None:
        return True
    if not value or not value.startswith("Bearer "):
        return False
    supplied = value.removeprefix("Bearer ").strip()
    return bool(supplied) and hmac.compare_digest(supplied, token)


# Paths guarded by the same bearer boundary as /api.  The MCP streamable-HTTP
# endpoint lives at /mcp (outside the /api/ prefix), so it is listed here to
# share the authentication logic rather than duplicating it.
_BEARER_GUARDED_PREFIXES = ("/api/", "/mcp", "/mcp/")


def _path_requires_bearer(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix) for prefix in _BEARER_GUARDED_PREFIXES)


def _client_requested_by_text(body: dict[str, Any]) -> str:
    """The CLIENT's own ``requested_by`` text, ready to be kept aside.

    easybutt0n-440 (finding 4): an ``on_finish = "end"`` enqueue stores the
    VERIFIED identity in ``requested_by``, so the client's own text would
    otherwise be lost.  It is kept in the separate ``requested_by_claimed``
    field instead -- visible, but never mistaken for the proof.

    The text is read exactly as the client sent it: a missing or non-string
    value is no claim at all, so the field stays empty.  The store validates
    the shape (a string, at most 256 characters) when it takes the field.
    """
    raw = body.get("requested_by")
    if isinstance(raw, bool) or not isinstance(raw, str):
        return ""
    return raw


def _load_caller_specs(
    runs_root: str | Path | None,
) -> dict[str, dict[str, Any]] | None:
    """Load the [callers] table for per-caller scoping (task 174).

    Prefers the project config next to the runs root, falls back to the CWD
    config.  Returns ``None`` when NO config file in the chain defines a
    ``[callers]`` table: scoping then stays OFF and the API keeps the
    bearer-only behavior every pre-task-174 deployment and client relies on
    (merged decision -- see PR #36 comment).  A config that DOES define
    ``[callers]`` gets the full task-174 model: defaults merged under the
    configured overrides, and a malformed ``[callers]`` section degrades to
    the enforced migration-doc defaults rather than taking the API down
    (fail-closed on misconfiguration, matching task 174's own degradation
    rule) -- an audit-visible misconfiguration is the launcher's concern,
    not the API's availability.
    """
    try:
        from ..config import (
            PROJECT_CONFIG_PATH,
            config_defines_callers,
            load_caller_configs,
            load_run_defaults,
        )
    except ImportError:  # pragma: no cover - config always present in-tree
        return caller_configs_or_defaults(None)
    config_path: Path | None = None
    if runs_root is not None:
        try:
            config_path = _runs_root_config_path(runs_root)
        except Exception:
            config_path = None
    try:
        if config_path is not None and config_defines_callers(config_path):
            return caller_configs_or_defaults(load_run_defaults(config_path)["callers"])
        if config_defines_callers(PROJECT_CONFIG_PATH):
            return caller_configs_or_defaults(load_caller_configs(PROJECT_CONFIG_PATH))
        return None
    except Exception:
        # A file that declares [callers] but fails validation is an operator
        # mistake that must fail closed (enforced defaults), not open.
        return caller_configs_or_defaults(None)


def _decode_ws_token_protocol(value: str) -> str | None:
    """Decode one bounded, URL-safe WebSocket auth protocol value."""

    if not value.startswith(_WS_AUTH_TOKEN_PREFIX):
        return None
    encoded = value[len(_WS_AUTH_TOKEN_PREFIX) :]
    if not encoded or len(encoded) > 2048:
        return None
    # Base64url without padding is the only representation emitted by the
    # frontends.  Restrict the alphabet before decoding so malformed protocol
    # headers cannot be interpreted ambiguously.
    if any(char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for char in encoded):
        return None
    try:
        padded = encoded + "=" * (-len(encoded) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    return decoded or None


def _websocket_auth(websocket: WebSocket, token: str | None) -> tuple[bool, str | None]:
    """Authenticate a WebSocket and return the subprotocol to echo."""

    if token is None:
        return True, None
    if _bearer_matches(websocket.headers.get("authorization"), token):
        return True, None
    protocols = {
        item.strip()
        for item in websocket.headers.get("sec-websocket-protocol", "").split(",")
        if item.strip()
    }
    if _WS_AUTH_MARKER not in protocols:
        # Deliberately do not accept query-string credentials.  A query token
        # is a bearer credential with a much wider leak surface than a header.
        return False, None
    for protocol in protocols:
        supplied = _decode_ws_token_protocol(protocol)
        if supplied is not None and hmac.compare_digest(supplied, token):
            return True, _WS_AUTH_MARKER
    return False, None


def _origin_allowed(origin: str | None, host: str, allowed_origins: set[str]) -> bool:
    # Non-browser clients generally omit Origin.  An explicit Origin must be
    # checked because browsers allow cross-site WebSocket upgrades without
    # applying CORS rules.
    if not origin:
        return True
    if origin in allowed_origins:
        return True
    parsed = urlsplit(origin)
    if parsed.scheme not in {"http", "https"}:
        return False
    # Compare the complete authority, not only the hostname: accepting an
    # arbitrary port on the same machine still permits a cross-site browser
    # to read the stream.
    return parsed.netloc.lower().rstrip("/") == host.lower().rstrip("/")


# Upper bounds for the web process's per-run in-memory state (2026-10-07 leak fix).
#
# LHH-WEB-LEAK-FIX c1: the per-run state cache bound moved to the
# ``LH_HARNESS_WEB_STATE_CACHE`` knob (see ``_STATE_REGISTRY_CACHE_MAX``
# below).  ``_STATE_REGISTRY_MAX`` is kept as the LEGACY knob: when
# ``LH_HARNESS_WEB_STATE_CACHE`` is unset, the legacy
# ``LH_HARNESS_STATE_REGISTRY_MAX`` value still bounds the cache, so an
# operator (or a test) that already tuned the old knob keeps working.
_STATE_REGISTRY_MAX = int(os.environ.get("LH_HARNESS_STATE_REGISTRY_MAX", "64") or 64)
_SNAPSHOT_CACHE_MAX = int(os.environ.get("LH_HARNESS_SNAPSHOT_CACHE_MAX", "64") or 64)

# LHH-WEB-LEAK-FIX c1: the run-state cache bounds and TTL.
#
# ``LH_HARNESS_WEB_STATE_CACHE`` bounds the per-run state cache.  The old
# fixed bound of 64 was SMALLER than the number of runs on a busy node
# (~800 on CT110), so the cache could never hold a full listing: every
# ``GET /api/runs`` evicted the entries it had just built and re-walked
# every run boundary from scratch.  The default now exceeds CT110's run
# count so the whole listing fits.
_STATE_REGISTRY_CACHE_MAX = int(
    os.environ.get("LH_HARNESS_WEB_STATE_CACHE")
    or os.environ.get("LH_HARNESS_STATE_REGISTRY_MAX")
    or 2048
)
# How long a cached run boundary may be trusted without re-walking it.
_STATE_REGISTRY_TTL_S = float(os.environ.get("LH_HARNESS_WEB_STATE_TTL_S", "30") or 30)

# LHH-WEB-LEAK-FIX c1: the web process's own RSS watchdog.
#
# ``LH_HARNESS_WEB_RSS_WARN_MB`` is the resident-set threshold (MiB) above
# which the web process logs ONE warning line.  ``0`` disables the watchdog.
# The watchdog is LOG ONLY: it never exits, never restarts the process, and
# never changes the behaviour of any request.
_RSS_WARN_MB_DEFAULT = 3072
_RSS_WARN_INTERVAL_S = 60.0


def _rss_warn_threshold_mb() -> int | None:
    """The configured RSS warning threshold in MiB, or ``None`` if disabled.

    ``LH_HARNESS_WEB_RSS_WARN_MB`` is read on EVERY call (not at import time)
    so an operator can change the knob and have the running web process pick
    it up on its next sample.  A value of ``0`` disables the watchdog; so does
    an unset or unparseable value falling back to the default.
    """

    raw = os.environ.get("LH_HARNESS_WEB_RSS_WARN_MB")
    if raw is None or not str(raw).strip():
        return _RSS_WARN_MB_DEFAULT
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return _RSS_WARN_MB_DEFAULT
    if value <= 0:
        return None
    return value


def _process_rss_mb() -> float:
    """This process's CURRENT resident set size in MiB (0.0 when unavailable).

    ``/proc/self/status`` ``VmRSS`` is the current RSS.  The ``resource``
    fallback is only used when ``/proc`` is unavailable; note that
    ``ru_maxrss`` is the PEAK RSS on Linux, so it is a conservative
    over-estimate, never an under-report.
    """

    try:
        with open("/proc/self/status", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError, IndexError):
        pass
    try:
        import resource

        # ``ru_maxrss`` is KiB on Linux and is the PEAK RSS.
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except Exception:
        return 0.0


def _rss_watchdog_loop(stop_event: threading.Event) -> None:
    """Sample this process's RSS every 60 s and log ONE warning when exceeded.

    LHH-WEB-LEAK-FIX c1.  The watchdog is LOG ONLY: it never exits, never
    restarts the process, and never touches any request path.  It exists so
    the operator can see the web process crossing the memory threshold that
    precedes the symptom (the root page stops answering) on the node where
    it happens, instead of inferring it from a restart.

    The warning line is exactly::

        web RSS <mb> MB above LH_HARNESS_WEB_RSS_WARN_MB=<n>

    ONE line is logged per crossing: the watchdog warns when the RSS first
    goes above the threshold and stays quiet on the following samples for as
    long as the RSS stays above it.  It warns again only after the RSS has
    dropped back below the threshold and crossed it once more, so a long
    leak does not turn into one log line per minute.
    """

    above = False
    while not stop_event.wait(_RSS_WARN_INTERVAL_S):
        threshold = _rss_warn_threshold_mb()
        if threshold is None:
            above = False
            continue
        rss_mb = _process_rss_mb()
        if rss_mb <= 0.0:
            continue
        if rss_mb > threshold:
            if not above:
                logger.warning(
                    "web RSS %.0f MB above LH_HARNESS_WEB_RSS_WARN_MB=%d",
                    rss_mb,
                    threshold,
                )
            above = True
        else:
            above = False


def _start_rss_watchdog() -> threading.Event | None:
    """Start the RSS watchdog thread, if the knob is enabled.

    Returns the stop event so the caller can shut the thread down, or
    ``None`` when the watchdog is disabled (knob set to ``0``).
    """

    if _rss_warn_threshold_mb() is None:
        return None
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_rss_watchdog_loop,
        args=(stop_event,),
        name="lh-web-rss-watchdog",
        daemon=True,
    )
    thread.start()
    return stop_event



_QUEUE_PAGE_DEFAULT = 100
_QUEUE_PAGE_MAX = 500
_QUEUE_PREVIEW_CHARS = 200
_QUEUE_SKIP_REASONS_KEEP = 3

# Async maintenance suspend timing (LHH-SUSPEND-TIMEOUT).  The 2026-10-08
# deploy-ct110 failure (run 37737427710) was the OLD synchronous suspend
# blocking a request thread on an unbounded per-run stop until the client's
# 120 s timeout fired.  The async flow makes every wait bounded: each run
# gets a safe-checkpoint grace after its stop request, and the whole job has
# a hard deadline, after which it rolls back instead of waiting forever.
# Both knobs are read per request so overrides take effect without a restart;
# only the env var NAMES are documented here, never a deployment value, and
# an unset or unparseable value keeps every deployment on the defaults.
_ENV_SUSPEND_RUN_GRACE = "LH_HARNESS_SUSPEND_RUN_GRACE_SECONDS"
_DEFAULT_SUSPEND_RUN_GRACE = 30.0
_ENV_SUSPEND_DEADLINE = "LH_HARNESS_SUSPEND_DEADLINE_SECONDS"
_DEFAULT_SUSPEND_DEADLINE = 120.0


def _suspend_run_grace_seconds() -> float:
    """Per-run safe-checkpoint grace from ``LH_HARNESS_SUSPEND_RUN_GRACE_SECONDS``."""

    raw = (os.environ.get(_ENV_SUSPEND_RUN_GRACE) or "").strip()
    if not raw:
        return _DEFAULT_SUSPEND_RUN_GRACE
    try:
        return max(0.0, float(raw))
    except ValueError:
        return _DEFAULT_SUSPEND_RUN_GRACE


def _suspend_deadline_seconds() -> float:
    """Overall suspend job deadline from ``LH_HARNESS_SUSPEND_DEADLINE_SECONDS``."""

    raw = (os.environ.get(_ENV_SUSPEND_DEADLINE) or "").strip()
    if not raw:
        return _DEFAULT_SUSPEND_DEADLINE
    try:
        return max(1.0, float(raw))
    except ValueError:
        return _DEFAULT_SUSPEND_DEADLINE


def _queue_entry_summary(item: Any) -> dict[str, Any]:
    """A queue entry without its task text: what a tick or a list view needs."""
    data = item.to_dict()
    task = data.pop("task", "") or ""
    data["task_preview"] = task[:_QUEUE_PREVIEW_CHARS]
    data["task_bytes"] = len(task.encode("utf-8"))
    reasons = data.get("skip_reasons") or []
    if len(reasons) > _QUEUE_SKIP_REASONS_KEEP:
        data["skip_reasons"] = reasons[-_QUEUE_SKIP_REASONS_KEEP:]
        data["skip_reasons_total"] = len(reasons)
    return data


def _live_run_rows(runs_root: Any) -> list[dict[str, Any]]:
    """Read one row per run directory: its lifecycle status and its origin.

    The canonical managed-run layout keeps the lifecycle status in
    ``control/status.json`` and the provenance (including the record-only
    ``work_origin`` block) in ``control/owner.json``.  This reads both
    directly, so the duplicate-work view works the same whether or not a
    supervisor is attached to this app -- the view is a READ-ONLY
    projection of the run records, not a supervisor operation.

    A run directory that cannot be read safely (outside the runs root, a
    broken symlink, malformed JSON) is simply absent from the result: the
    view reports what it can read and never fails a request over one bad
    directory.
    """

    if runs_root is None:
        return []
    root = Path(runs_root)
    try:
        if not root.is_dir():
            return []
        entries = sorted(root.iterdir())
    except OSError:
        return []

    rows: list[dict[str, Any]] = []
    for entry in entries:
        try:
            run_dir = safe_run_dir(root, entry.name)
            if run_dir is None or not run_dir.is_dir():
                continue
            control = safe_run_control(root, run_dir, allow_missing=True)
            if control is None:
                continue
            status = _read_json_file(control / "status.json")
            owner = _read_json_file(control / "owner.json")
        except (OSError, RuntimeError, ValueError):
            continue
        if not isinstance(status, dict):
            status = {}
        if not isinstance(owner, dict):
            owner = {}
        row: dict[str, Any] = {
            "id": entry.name,
            "status": str(status.get("status") or ""),
        }
        work_origin = owner.get("work_origin")
        if isinstance(work_origin, dict):
            row["work_origin"] = work_origin
        # easybutt0n-440: the one short line that says why the run will not
        # ask when it finishes.  Built by the same helper the queue entry
        # uses, so all three surfaces say exactly the same thing.
        finish_line = _finish_policy_line(owner)
        if finish_line is not None:
            row["finish_policy"] = finish_line
        branch = owner.get("branch")
        if isinstance(branch, str) and branch.strip():
            row["branch"] = branch.strip()
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Full-projection summary cache
# ---------------------------------------------------------------------------
#
# ``GET /api/runs`` with no ``fields`` parameter returns complete run objects,
# and building one means ``build_run_summary``: read ``control/owner.json`` and
# ``report.json`` for provenance/status fallbacks, build a ``DashboardState``
# (which reads ``status.json`` and ``owner.json`` again through
# ``can_control``) and project it.  Nothing memoized that projection, so a warm
# request repeated the whole cold cost: with 372 run dirs the first listing
# took 23.9 s and consecutive ones exceeded 60 s at 253% CPU.
#
# This cache is the same shape as the #193 runs-scan holder in
# ``dashboard/state.py``: a process-wide dict keyed by the runs root, one lock
# per holder.  The difference is what it keys on.  An entry is reusable only
# while the run's *own files* are unchanged, and "unchanged" means the run-dir
# stamp PLUS the per-run metadata files the projection reads -- rewriting
# ``control/status.json`` does not move the run directory's mtime, so a
# run-dir-only key serves stale summaries (the #193 audit finding).
#
# The stamps are one ``os.stat`` per file per run, i.e. cheap O(N) work; the
# expensive per-run projection (JSON parses, snapshot fallback, state
# construction) is then done only for runs whose stamps moved.  Nothing here
# memoizes a wall-clock value: every field of the summary derives from the run's
# own files (``updated_at`` is the run row's file mtime), so a cached summary
# ages exactly like the files it came from.

# Run-relative paths whose contents ``build_run_summary`` projects.
# Control metadata lives directly under the run directory.
_SUMMARY_STAMP_RUN_FILES = (
    "control/status.json",
    "control/owner.json",
)
# Everything else lives under the run's LOG directory (``<run>/lh_harness`` for
# current runs, the legacy names for older ones) -- the listing row's
# ``log_dir``.  Stamping these relative to the run directory would stat paths
# that never exist, so a report/approval/event change would never invalidate.
_SUMMARY_STAMP_LOG_FILES = (
    "report.json",
    "role_orchestration/report.json",
    "role_management/report.json",
    "role_orchestration/approvals.jsonl",
    "role_management/approvals.jsonl",
    # ``build_run_summary``'s status fallback (a row with no status) calls
    # ``DashboardState.snapshot()``, which derives the lifecycle status from
    # ``read_events``; ``snapshot()`` also reads ``rounds.jsonl`` and
    # ``final_response.txt``.  Without these stamps a run whose status lives
    # only in its event log would serve a stale status forever.
    "role_orchestration/events.jsonl",
    "role_management/events.jsonl",
    "role_orchestration/rounds.jsonl",
    "role_management/rounds.jsonl",
    "role_orchestration/final_response.txt",
    "role_management/final_response.txt",
)


@dataclass
class _SummaryEntry:
    stamp: tuple[tuple[str, int, int], ...]
    summary: dict[str, Any]


@dataclass
class _SummaryCacheHolder:
    lock: threading.Lock = field(default_factory=threading.Lock)
    entries: dict[str, _SummaryEntry] = field(default_factory=dict)

    def prune(self, live_ids: set[str]) -> None:
        """Drop entries for run dirs that no longer exist."""
        for run_id in [key for key in self.entries if key not in live_ids]:
            del self.entries[run_id]


_SUMMARY_CACHE_HOLDERS: dict[str, _SummaryCacheHolder] = {}
_SUMMARY_CACHE_HOLDERS_LOCK = threading.Lock()


def _summary_cache_for(runs_root: Any) -> _SummaryCacheHolder | None:
    """Return the shared summary-cache holder for ``runs_root``.

    ``None`` (no runs root) gets no cache: such a registry serves a single
    embedded run and must never share a slot with a real root.
    """

    if runs_root is None:
        return None
    key = str(runs_root)
    with _SUMMARY_CACHE_HOLDERS_LOCK:
        holder = _SUMMARY_CACHE_HOLDERS.get(key)
        if holder is None:
            holder = _SummaryCacheHolder()
            _SUMMARY_CACHE_HOLDERS[key] = holder
        return holder


def _run_summary_stamp(
    run_dir: Path, log_dir: Path | None = None
) -> tuple[tuple[str, int, int], ...] | None:
    """Cheap per-run change stamp: run dir + every metadata file projected.

    ``st_mtime_ns`` alone is not enough for the directory: two writes inside one
    coarse filesystem timestamp would look identical.  Pairing it with
    ``st_size`` catches a same-timestamp rewrite; the metadata files get the
    same treatment.  A missing file is recorded as ``(0, 0)`` so its later
    appearance changes the stamp.

    ``log_dir`` is the listing row's log directory; the report, approvals,
    events, rounds and final-response files are stamped there, the control
    files under ``run_dir``.
    """

    targets: list[tuple[str, Path]] = [(".", run_dir)]
    targets += [(name, run_dir / name) for name in _SUMMARY_STAMP_RUN_FILES]
    base = log_dir if log_dir is not None else run_dir
    targets += [("log/" + name, base / name) for name in _SUMMARY_STAMP_LOG_FILES]
    parts: list[tuple[str, int, int]] = []
    for label, target in targets:
        try:
            info = os.stat(target)
        except OSError:
            parts.append((label, 0, 0))
            continue
        parts.append((label, info.st_mtime_ns, info.st_size))
    return tuple(parts)


class StateRegistry:
    """Resolve run ids without letting API paths escape the configured root."""

    def __init__(
        self,
        *,
        state: DashboardState,
        runs_root: str | Path | None = None,
        run_id: str | None = None,
        supervisor: RunSupervisor | None = None,
    ) -> None:
        self.base_state = state
        self.runs_root = Path(runs_root).expanduser().resolve() if runs_root else None
        # A multi-run registry must not invent a ``local`` run merely because
        # its base state has not been selected yet.  The old sentinel caused a
        # read of /api/runs/local/snapshot to create durable control metadata
        # for a run that never existed.
        derived_run_id = state.current_run_id if run_id is None else ""
        self.base_run_id = run_id or derived_run_id or ("local" if self.runs_root is None else "")
        self.supervisor = supervisor
        # Bounded LRU (2026-10-07 leak fix): one DashboardState per run id used to
        # live forever, so every run ever opened (1,000+ on CT110) stayed in
        # memory with its read caches. The base run is pinned; other entries are
        # evicted least-recently-used beyond ``_STATE_REGISTRY_MAX``.
        self._states: OrderedDict[str, DashboardState] = OrderedDict()
        # LHH-WEB-LEAK-FIX c1: the validated boundary stamp per cached run id.
        #
        # Pre-fix, a cache HIT still re-walked the whole run boundary
        # (``_run_paths`` -> ``safe_run_dir``/``safe_run_logs``/``safe_run_
        # control``/``safe_run_rounds``/``safe_run_role``, each of which
        # realpaths every component).  ``GET /api/runs`` calls ``state_for``
        # once per run, so one request performed O(runs) boundary walks and a
        # listing of N runs cost O(N^2) realpath calls -- the per-request
        # re-walk that made the web process grow to gigabytes.
        #
        # The stamp is ``(st_mtime_ns, st_ino)`` of the run directory, taken
        # with ONE ``os.stat``.  While the stamp is unchanged AND the entry is
        # younger than ``LH_HARNESS_WEB_STATE_TTL_S``, the cached boundary is
        # trusted and the boundary is NOT re-walked.  A changed stamp or an
        # expired TTL re-walks the boundary exactly as pre-fix.
        self._boundary_stamps: dict[str, tuple[int, int]] = {}
        # Monotonic timestamp of the last successful boundary validation.
        self._boundary_checked_at: dict[str, float] = {}
        if self.base_run_id:
            self._states[self.base_run_id] = state

    def _refresh_control_capability(self, run_id: str, state: DashboardState) -> DashboardState:
        """Keep a cached DashboardState aligned with the live supervisor.

        A state can be cached while a newly-created worker is still in its
        reservation window.  Persisting that initial ``False`` forever makes
        later instructions and approvals fail even after the worker is live.
        The supervisor remains the authority, so refresh the mutable adapter
        flag every time the state is attached to an API request.
        """

        if self.supervisor is not None:
            try:
                state.control_enabled = bool(self.supervisor.can_control(run_id))
            except (OSError, ValueError):
                state.control_enabled = False
        return state

    def _run_paths(self, run_id: str) -> tuple[Path, Path] | None:
        """Validate one run boundary before a state can read from it.

        A control-only reservation is valid before its worker creates
        ``lh_harness``. Existing result/control children, however, must be
        real directories belonging to this exact run; a link to a sibling run
        is rejected even though its target remains below ``runs_root``.
        """

        root = self.runs_root
        if root is None:
            return None
        run_dir = safe_run_dir(root, run_id)
        if run_dir is None or not run_dir.is_dir():
            return None
        log_dir = safe_run_logs(root, run_dir, allow_missing=True)
        control_dir = safe_run_control(root, run_dir, allow_missing=True)
        rounds_dir = safe_run_rounds(root, run_dir, allow_missing=True)
        role_dir = safe_run_role(root, run_dir, allow_missing=True)
        if log_dir is None or control_dir is None or rounds_dir is None or role_dir is None:
            return None
        if not role_dir.is_dir() and not control_dir.is_dir():
            return None
        return run_dir, log_dir

    def _run_stamp(self, run_id: str) -> tuple[int, int] | None:
        """ONE ``os.stat`` of the run directory, as ``(st_mtime_ns, st_ino)``.

        This is the cheap validation used on a cache hit.  It answers "has
        this run directory been replaced or modified since the boundary was
        last walked?" without realpath-ing every component of the boundary.
        ``None`` means the run directory could not be stat'ed at all (it was
        removed, or it is not a directory), which is a change.
        """

        root = self.runs_root
        if root is None:
            return None
        run_dir = root / run_id
        try:
            stat_result = os.stat(run_dir)
        except (OSError, ValueError):
            return None
        return (int(stat_result.st_mtime_ns), int(stat_result.st_ino))

    def _cached_boundary_is_fresh(self, run_id: str) -> bool:
        """Is the cached boundary for ``run_id`` still trustworthy?

        True when the run directory's stamp is UNCHANGED since the last walk
        AND the entry is younger than ``LH_HARNESS_WEB_STATE_TTL_S``.  When
        this returns False the caller re-walks the boundary, exactly as the
        pre-fix code always did.
        """

        previous = self._boundary_stamps.get(run_id)
        if previous is None:
            return False
        checked_at = self._boundary_checked_at.get(run_id)
        if checked_at is None:
            return False
        if (time.monotonic() - checked_at) > _STATE_REGISTRY_TTL_S:
            return False
        current = self._run_stamp(run_id)
        if current is None or current != previous:
            return False
        return True

    def state_for(self, run_id: str, *, refresh_control_capability: bool = True) -> DashboardState | None:
        if not _safe_run_id(run_id):
            return None
        # An embedded dashboard is intentionally single-run.  Reject foreign
        # ids before touching the filesystem so direct API paths cannot inspect
        # or control another worker through the attached supervisor.
        if self.supervisor is not None and bool(getattr(self.supervisor, "attached_only", False)):
            attached_run_id = getattr(self.supervisor, "attached_run_id", None)
            if not attached_run_id or run_id != attached_run_id:
                return None
        if run_id in self._states:
            cached = self._states[run_id]
            self._states.move_to_end(run_id)
            if self.runs_root is not None:
                # The base DashboardState may have auto-selected a run during
                # construction. Revalidate the cached path; otherwise a
                # symlinked ``runs/<id>`` could bypass the normal state_for
                # boundary check simply because it was already in the
                # registry cache.
                #
                # LHH-WEB-LEAK-FIX c1: the revalidation is ONE ``os.stat`` of
                # the run directory while the cached stamp is unchanged and
                # the entry is within the TTL.  Only a changed stamp or an
                # expired TTL re-walks the boundary -- pre-fix EVERY cache
                # hit re-walked it, which is what made the run listing
                # quadratic.
                if not self._cached_boundary_is_fresh(run_id):
                    paths = self._run_paths(run_id)
                    if paths is None:
                        self._forget_boundary(run_id)
                        return None
                    _, log_dir = paths
                    try:
                        if cached.log_dir.resolve(strict=False) != log_dir:
                            self._forget_boundary(run_id)
                            return None
                    except (OSError, RuntimeError, ValueError):
                        self._forget_boundary(run_id)
                        return None
                    # Remember the freshly walked boundary so the next hit
                    # can be validated with a single stat.
                    self._remember_boundary(run_id)
            if refresh_control_capability:
                return self._refresh_control_capability(run_id, cached)
            return cached
        if self.runs_root is None or not _safe_run_id(run_id):
            return None
        paths = self._run_paths(run_id)
        if paths is None:
            return None
        _, log_dir = paths
        state = DashboardState(
            log_dir,
            runs_root=self.runs_root,
            control_enabled=False,
        )
        self._states[run_id] = state
        self._remember_boundary(run_id)
        self._evict_states()
        if refresh_control_capability:
            return self._refresh_control_capability(run_id, state)
        return state

    def _remember_boundary(self, run_id: str) -> None:
        """Record the boundary stamp for a freshly walked run."""

        stamp = self._run_stamp(run_id)
        if stamp is None:
            self._forget_boundary(run_id)
            return
        self._boundary_stamps[run_id] = stamp
        self._boundary_checked_at[run_id] = time.monotonic()

    def _forget_boundary(self, run_id: str) -> None:
        """Drop the cached boundary stamp for a run."""

        self._boundary_stamps.pop(run_id, None)
        self._boundary_checked_at.pop(run_id, None)

    def _evict_states(self) -> None:
        """Drop least-recently-used states beyond the bound; the base run is pinned."""
        excess = len(self._states) - _STATE_REGISTRY_CACHE_MAX
        if excess <= 0:
            return
        for key in [k for k in self._states if k != self.base_run_id][:excess]:
            self._states.pop(key, None)
            self._forget_boundary(key)

    def default_state(self) -> tuple[str, DashboardState]:
        if self.base_state.current_run_id:
            return self.base_state.current_run_id, self.base_state
        if self.base_run_id:
            return self.base_run_id, self.base_state
        if self.runs_root is not None:
            items = self.supervisor.list_run_items() if self.supervisor is not None else self.base_state.list_runs()
            if items:
                selected = str(items[0].get("id") or "")
                selected_state = self.state_for(selected)
                if selected_state is not None:
                    return selected, selected_state
        return self.base_run_id, self.base_state

    def run_items(self) -> list[dict[str, Any]]:
        if self.supervisor is not None:
            return self.supervisor.list_run_items()
        items = self.base_state.list_runs()
        if items:
            return items
        if self.runs_root is not None:
            return []
        run_id, state = self.default_state()
        return [
            {
                "id": run_id,
                "log_dir": str(state.log_dir),
                "mtime": 0.0,
                "status": "",
            }
        ]

    def run_items_cheap(self) -> list[dict[str, Any]]:
        """Cheap run enumeration for the ``/api/runs`` list projection.

        The supervisor path reads each run's small durable control records
        only (no per-run deep boundary validation, no report/task reads, no
        lifecycle reconciliation).  Without a supervisor the registry falls
        back to the dashboard scan, which is only worth using for a handful of
        embedded runs.
        """

        if self.supervisor is not None and hasattr(self.supervisor, "list_run_summaries"):
            return self.supervisor.list_run_summaries()
        items = self.base_state.list_runs()
        if items:
            return items
        if self.runs_root is not None:
            return []
        return self.run_items()


def _safe_run_id(run_id: str) -> bool:
    return (
        isinstance(run_id, str)
        and bool(run_id)
        and len(run_id) <= 128
        and run_id not in {".", ".."}
        and "/" not in run_id
        and "\\" not in run_id
        and not any(ord(char) < 0x20 or ord(char) == 0x7F for char in run_id)
    )


def _runs_root_config_path(runs_root: str | Path | None) -> Path | None:
    """Return the project config path inside ``runs_root/.lh-harness`` if it exists."""

    if not runs_root:
        return None
    path = Path(runs_root) / ".lh-harness" / "config.toml"
    return path if path.is_file() else None


def _bounded_command_id(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    if len(normalized) > 256 or "\x00" in normalized:
        raise HTTPException(status_code=422, detail="Idempotency-Key must be at most 256 characters")
    return normalized or None


def _bounded_cursor(value: str | None) -> str | None:
    if value is None:
        return None
    if len(value) > 256 or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise HTTPException(status_code=422, detail="after cursor is invalid or too long")
    return value


def _body_positive_int(value: Any, *, field: str, default: int | None = None) -> int:
    if value is None and default is not None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise HTTPException(status_code=422, detail=f"{field} must be an integer of at least 1")
    if field == "max_rounds" and value > MAX_ROUNDS:
        raise HTTPException(status_code=422, detail=f"{field} must be at most {MAX_ROUNDS}")
    return value


def _strict_optional_revision(value: Any) -> int | None:
    """Parse a JSON revision without lossy ``int()`` coercion.

    In particular, ``1.5`` must not silently become revision ``1`` and bools
    must not pass as Python's integer subtype.  Strings are accepted only in
    the canonical optional-sign decimal form for compatibility with clients
    that serialize form values.
    """

    if value is None:
        return None
    if isinstance(value, bool):
        raise HTTPException(status_code=422, detail="expected_revision must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        raise HTTPException(status_code=422, detail="expected_revision must be an integer")
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 32 or not re.fullmatch(r"[+-]?\d+", text):
            raise HTTPException(status_code=422, detail="expected_revision must be an integer")
        try:
            return int(text, 10)
        except ValueError:
            raise HTTPException(status_code=422, detail="expected_revision must be an integer") from None
    raise HTTPException(status_code=422, detail="expected_revision must be an integer")


def _optional_extra_rounds(value: Any) -> int | None:
    """Parse an optional extra-round grant from a request body.

    Rejecting an out-of-range value at the boundary (rather than clamping it)
    keeps an obvious operator mistake visible instead of silently granting a
    different budget than the one that was typed.
    """

    if value is None or value == "":
        return None
    detail = f"extra_rounds must be an integer from 1 to {MAX_ROUNDS}"
    if isinstance(value, bool) or isinstance(value, float):
        raise HTTPException(status_code=422, detail=detail)
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 16 or not re.fullmatch(r"\d+", text):
            raise HTTPException(status_code=422, detail=detail)
        value = int(text, 10)
    if not isinstance(value, int) or not 1 <= value <= MAX_ROUNDS:
        raise HTTPException(status_code=422, detail=detail)
    return value


def _body_text(value: Any, *, field: str, required: bool = False, max_chars: int = 100_000, strip: bool = True) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value.strip() if strip else value
    else:
        raise HTTPException(status_code=422, detail=f"{field} must be a string")
    if required and not text:
        raise HTTPException(status_code=422, detail=f"{field} is required")
    if len(text) > max_chars:
        raise HTTPException(status_code=413, detail=f"{field} is too large")
    if "\x00" in text:
        raise HTTPException(status_code=422, detail=f"{field} contains a NUL byte")
    return text


def _state_or_404(registry: StateRegistry, run_id: str) -> DashboardState:
    state = registry.state_for(run_id)
    if state is None:
        raise HTTPException(status_code=404, detail="run not found")
    return state


def _public_owner(owner: dict[str, Any]) -> dict[str, Any]:
    """Expose lifecycle metadata without echoing prompts/argv/credentials."""

    allowed = {
        "run_id",
        "pid",
        "pgid",
        "started_at",
        "agent",
        "model",
        "reasoning_effort",
        "role_configs",
        "max_rounds",
        "prompt_language",
        "workspace",
        "resumed_from",
        "resume_kind",
        "resume_epoch",
        "mcp_profile",
    }
    # easybutt0n-415: mask on READ as well as at write time.  ``owner.json`` is
    # masked where it is serialised (``ControlBus._mask_owner``), but a run
    # created before that holds the raw value on disk, and this function is
    # what serves it.
    result = mask_credential_value({key: owner[key] for key in allowed if key in owner})
    if isinstance(owner.get("task"), str):
        result["task_summary"] = mask_credentials(str(owner["task"])[:500])
    return result


def _public_created(created: dict[str, Any]) -> dict[str, Any]:
    """The create/resume result as served to a caller (easybutt0n-415).

    ``create_run`` returns the task verbatim because internal callers
    (``retry`` re-launches from it) need it.  What crosses the API boundary is
    a RECORD of the run, so it is masked here, with the same two functions
    every other served surface uses.
    """
    served = {**created, "task": mask_credentials(str(created.get("task") or ""))}
    if isinstance(served.get("owner"), dict):
        served["owner"] = _public_owner(served["owner"])
    return served


def _event_tailer(state: DashboardState, run_id: str) -> EventTailer:
    return EventTailer(state.role_dir / "events.jsonl", run_id=run_id)


def _queue_run_map(
    queue_store: QueueStore | PgQueueStore | None,
    default_time_limit_minutes: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Map ``run_id`` -> ``{"queue_id", "name"}`` from durable queue entries.

    Runs carry no queue linkage of their own; the queue entry is the durable
    record that names which task a launch came from.  One ``list()`` scan
    (small bounded per-entry reads) serves every row of a liveness poll, and
    a queue-store failure degrades the linkage to ``None`` instead of failing
    the liveness response.
    """

    mapping: dict[str, dict[str, Any]] = {}
    if queue_store is None:
        return mapping
    try:
        entries = queue_store.list()
    except Exception:
        return mapping
    for entry in entries:
        run_id = getattr(entry, "run_id", None)
        if not run_id:
            continue
        name = getattr(entry, "name", None)
        minutes = getattr(entry, "time_limit_minutes", None)
        if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 1:
            minutes = default_time_limit_minutes
        mapping.setdefault(
            str(run_id),
            {
                "queue_id": str(getattr(entry, "queue_id", "") or "") or None,
                "name": str(name) if name else None,
                # fc-H2: effective wall-clock limit and the launch time it
                # counts from (the launcher enforces it; /latest reports it).
                "time_limit_minutes": minutes,
                "launched_at": getattr(entry, "launched_at", None),
            },
        )
    return mapping


def _queue_entry_profile_resolver(
    queue_store: QueueStore | PgQueueStore | None,
    launcher: Any | None,
) -> Callable[[dict[str, Any]], dict[str, Any] | None] | None:
    """The resume-time hook that names a run's queue entry's MCP profile.

    easybutt0n-440 (PR 286 review, B-2).  Installed on the supervisor by the
    resume route.  Given the owner record of a run that carries no profile, it
    reads the entry the record came from (``queue_id``) out of the store this
    API owns and returns the per-role profile pins a launch of that entry
    would carry NOW -- ``launcher.queue_entry_role_profiles`` over the merged
    trios the launcher holds this pass (settings-DB rows over the bootstrap
    config).  None when there is no store, no launcher, no ``queue_id``, or
    the entry's trio names no profile: "the entry names none".

    A linked pre-PR record's missing or unreadable entry refuses the resume
    before a worker starts; uncertainty never widens access to the default.
    A profile the entry names that the ONE parser refuses (unknown, padded,
    blank, wrongly typed) propagates as the parser's ``ValueError`` -- the
    supervisor wraps it into the resume refusal; nothing here defaults it.
    """
    if queue_store is None or launcher is None:
        return None
    from ..launcher import queue_entry_role_profiles

    def _resolve(owner: dict[str, Any]) -> dict[str, Any] | None:
        queue_id = str(owner.get("queue_id") or "")
        if not queue_id:
            return None
        try:
            entry = queue_store.get_for_resume(queue_id)
        except Exception as exc:
            raise ValueError(
                f"queue entry {queue_id!r} is unreadable; refusing to resume "
                "a record with no mcp_profile -- never the default"
            ) from exc
        if entry is None:
            raise ValueError(
                f"queue entry {queue_id!r} is missing; refusing to resume "
                "a record with no mcp_profile -- never the default"
            )
        trios = getattr(launcher, "_config", {}).get("trios", {})
        return queue_entry_role_profiles(entry, trios if isinstance(trios, dict) else {})

    return _resolve


def _time_limit_view(queue_link: dict[str, Any], now: float) -> dict[str, Any] | None:
    """``{minutes, expires_at, remaining_seconds}`` for a limited run, else None."""

    minutes = queue_link.get("time_limit_minutes")
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 1:
        return None
    launched_at = queue_link.get("launched_at")
    if isinstance(launched_at, bool) or not isinstance(launched_at, (int, float)) or not launched_at:
        return {"minutes": minutes, "expires_at": None, "remaining_seconds": None}
    expires_at = float(launched_at) + minutes * 60
    return {
        "minutes": minutes,
        "expires_at": expires_at,
        "remaining_seconds": max(0.0, expires_at - now),
    }


def _latest_projection(
    registry: StateRegistry,
    item: dict[str, Any],
    queue_map: dict[str, dict[str, str | None]],
    now: float,
) -> dict[str, Any] | None:
    """Build one ``/api/runs/*/latest`` row without a snapshot build.

    Cost per row: the registry's cheap durable ``status.json`` item plus one
    bounded tail read of the run's ``events.jsonl`` (``EventTailer.read_last``
    seeks from the end; the whole log is never replayed).  ``round`` comes
    from the durable item when it has one and from the last event otherwise;
    ``active_role`` is reported only when the last event is an unclosed
    ``*.started`` of a non-terminal run, which is the cheapest honest signal.
    """

    run_id = str(item.get("id") or "")
    if not run_id:
        return None
    state = registry.state_for(run_id, refresh_control_capability=False)
    if state is None:
        return None
    status = canonical_lifecycle_status(item.get("status"), default="unknown")
    tailer = _event_tailer(state, run_id)
    tail = tailer.read_last(1)
    last = tail[-1] if tail else None
    last_event: dict[str, Any] | None = None
    last_event_age_seconds: float | None = None
    if last is not None:
        last_event = {
            "id": last.event_id,
            "type": last.type,
            "ts": last.ts,
            "round": last.round,
            "role": last.role,
        }
        last_event_age_seconds = now - last.ts
    round_value: int | None = None
    raw_round = item.get("round")
    if isinstance(raw_round, int) and not isinstance(raw_round, bool):
        round_value = raw_round
    elif last is not None and isinstance(last.round, int):
        round_value = last.round
    active_role: str | None = None
    if last is not None and status not in TERMINAL_STATUSES and last.type.endswith(".started"):
        active_role = last.role
    queue_link = queue_map.get(run_id) or {}
    return {
        "run_id": run_id,
        "status": status,
        "round": round_value,
        "active_role": active_role,
        "queue_id": queue_link.get("queue_id"),
        "name": queue_link.get("name"),
        "last_event": last_event,
        "last_event_age_seconds": last_event_age_seconds,
        "console_path": f"/runs/{run_id}",
        "now": now,
        # Task fc-H2: the queue entry's wall-clock limit, None when unlimited.
        "time_limit": _time_limit_view(queue_link, now),
    }


def _emit_run_created_event(
    supervisor: Any,
    run_id: str,
    base: "WorkspaceBase",
    workspace: str | None,
) -> None:
    """Record the guard's base decision in the run's own event ledger.

    Same provenance contract as the queue Launcher's ``queue.launched`` event:
    the run-created event carries ``workspace_base`` (``base.summary()``) so
    operators can see which mode the launch used (on-default / in-place /
    worktree / stash) and which foreign branch was left untouched.
    """

    try:
        role_dir = supervisor._run_logs_dir(run_id) / "role_orchestration"
        record = {
            "schema_version": 2,
            "event_id": f"{run_id}:run-created-{time.time():.6f}",
            "type": "run.created",
            "ts": time.time(),
            "run_id": run_id,
            "payload": {
                "workspace": workspace,
                "workspace_base": base.summary(),
            },
        }
        _append_jsonl(role_dir / "events.jsonl", record)
    except Exception:
        # The guard decision is already durable in the owner record; a failed
        # provenance append must never fail the run creation itself.
        pass


def _snapshot_for(registry: StateRegistry, state: DashboardState, run_id: str) -> dict[str, Any]:
    """Overlay durable Supervisor lifecycle state on the log projection.

    A stopped Worker can have a perfectly valid ``events.jsonl`` tail but no
    final report. The log-only projection would call that run ``running``;
    standalone Web clients must trust the persisted process owner/status
    when one exists.
    """
    result = build_snapshot(state, run_id=run_id)
    supervisor = registry.supervisor
    if supervisor is None:
        return result
    # A caller may provide a single-run DashboardState without ``runs_root``;
    # in that mode build_snapshot cannot safely discover control/owner.json on
    # its own.  The supervisor remains the durable provenance authority.
    try:
        owner = supervisor.owner(run_id)
    except (OSError, RuntimeError, ValueError):
        owner = {}
    if isinstance(owner, dict):
        result["run"].update(_provenance(owner))
        # Single-run DashboardState instances may not have ``runs_root`` and
        # therefore cannot read owner.json inside build_snapshot().  The
        # Supervisor is authoritative here, including for the task shown while
        # the first Manager round is running.
        if not str(result.get("mission", {}).get("task") or "").strip():
            owner_task = owner.get("task")
            if isinstance(owner_task, str) and owner_task.strip():
                # easybutt0n-415: mask on read, for a run whose ``owner.json``
                # was written before the record itself was masked.
                result["mission"]["task"] = mask_credentials(owner_task)
    managed = supervisor.status(run_id)
    if managed.get("managed") is False:
        # Keep unmanaged runs' log/report projection visible, but do not let
        # stale lifecycle metadata overwrite it or re-enable operator controls.
        result["run"]["managed"] = False
        result["controls"] = {
            **result.get("controls", {}),
            "can_inject": False,
            "can_abort": False,
            "can_resume": False,
        }
        return result
    status = canonical_lifecycle_status(managed.get("status") or result["run"].get("status") or "idle")
    result["run"]["status"] = status
    # Keep the auditor/report vocabulary available as evidence without making
    # it the process-lifecycle authority.
    if managed.get("report_status"):
        result["run"]["report_status"] = managed["report_status"]
    for field in ("completion_satisfied", "completion_authority", "exit_code", "failure_reason", "finished_at", "started_at"):
        if field in managed and managed.get(field) is not None:
            result["run"][field] = managed[field]
    # Lets a client tell "stopping normally" from "SIGTERM was ignored" and only
    # then offer the force-kill escalation.
    for field in ("requested_action", "stop_requested_at"):
        if managed.get(field) is not None:
            result["run"][field] = managed[field]
    # easybutt0n-176: a run whose launch outcome is UNKNOWN (the launcher died
    # inside the spawn window, so a worker may or may not exist) says so in
    # the run view, so an operator can see that the harness is deliberately
    # not deciding.
    for field in ("launch_unknown", "launch_unknown_reason"):
        if managed.get(field) is not None:
            result["run"][field] = managed[field]
    # Clients keep lifecycle monotonic to survive REST/WS races, so a resumed
    # run needs an explicit generation counter: without it a reopened run looks
    # like a stale "running" frame arriving after a terminal one and is dropped.
    epoch = resume_epoch(managed) or resume_epoch(owner)
    if epoch:
        result["run"]["resume_epoch"] = epoch
    if status in TERMINAL_STATUSES:
        # Supervisor lifecycle is authoritative even when the worker died
        # before its final round directory was marked closed. Do not expose a
        # stale in-progress round/role after stop, abort, or terminal exit.
        result["active_round"] = None
        result["active_role"] = None
    alive = bool(managed.get("alive"))
    result["controls"] = {
        **result.get("controls", {}),
        "can_inject": alive,
        "can_abort": alive and status in {"running", "waiting_approval", "starting"},
        "can_resume": (
            not bool(getattr(supervisor, "attached_only", False))
            and not alive
            and status in TERMINAL_STATUSES
        ),
    }
    return result


def _maybe_start_fleet_reporter(
    registry: StateRegistry,
    supervisor: RunSupervisor | None,
    queue_store: QueueStore | PgQueueStore | None = None,
) -> None:
    """Start the fleet reporter when LH_HARNESS_FLEET_URL is configured.

    The reporter is a fail-open side-car: if the env var is unset, this function
    is a no-op and the web server behaves exactly as before.  When enabled, it
    registers a heartbeat callback that describes this node and its supervised
    runs every 30 s.
    """

    if not os.environ.get("LH_HARNESS_FLEET_URL"):
        return

    version = "unknown"
    try:
        from ... import __version__ as _lh_version

        version = _lh_version
    except Exception:
        pass

    # Capacity is best-effort: count the workers this supervisor already owns.
    active_cap = 0 if supervisor is None else max(1, len(supervisor._processes))

    def _heartbeat() -> tuple[list[dict[str, Any]], int, int, int, float | None, dict[str, Any] | None]:
        runs: list[dict[str, Any]] = []
        active = 0
        queue_len = 0
        # Orchestrator liveness (task 173, scope 6 / migration doc §4.3): the
        # launcher lease is refreshed on every pass, so its ts is the
        # launcher's last tick and its pid/host identify the holder.  Absent
        # lease -> None, the fleet window reads that as "no launcher".
        launcher_tick_at: float | None = None
        lease_holder: dict[str, Any] | None = None
        try:
            for item in registry.run_items():
                run_id = str(item.get("id") or "")
                if not run_id:
                    continue
                state = registry.state_for(run_id)
                runs.append(build_run_summary(item, state=state))
            if supervisor is not None:
                active = sum(
                    1 for p in supervisor._processes.values() if p.poll() is None
                )
            # Real queue depth: the non-terminal entries (pending + launched)
            # the orchestrator still owns, read from the durable QueueStore so
            # the fleet window sees the actual backlog instead of a placeholder.
            if queue_store is not None:
                counts = queue_store.counts()
                queue_len = counts.get("pending", 0) + counts.get("launched", 0)
            runs_root = getattr(queue_store, "runs_root", None)
            if runs_root is not None:
                lease = read_lease(runs_root)
                if lease is not None:
                    ts = lease.get("ts")
                    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                        launcher_tick_at = float(ts)
                    lease_holder = {"pid": lease.get("pid"), "host": lease.get("host")}
        except Exception:
            logger.exception("fleet heartbeat callback failed")
        return runs, active, active_cap, queue_len, launcher_tick_at, lease_holder

    reporter = get_reporter(version=version, capacity=active_cap)
    if reporter is not None and reporter.enabled:
        reporter.register_heartbeat(_heartbeat)


def _maybe_start_fleet_channel(
    token: str | None,
    bind_host: str,
    bind_port: int,
    caller_specs: dict[str, dict[str, Any]] | None,
) -> bool:
    """Start the fleet channel (fc-H3) when configured; True when it runs.

    Off by default: it needs LH_HARNESS_FLEET_URL and LH_HARNESS_FLEET_KEY and
    LH_HARNESS_FLEET_CHANNEL not "0". Proxied calls reach this process's own
    API with the service bearer. When [callers] scoping is on, the run-control
    routes also need a caller identity: LH_HARNESS_FLEET_CHANNEL_CALLER names
    the [callers] entry the channel signs as (its secret comes from that
    entry's secret_env, never from here).
    """

    caller_name = (os.environ.get("LH_HARNESS_FLEET_CHANNEL_CALLER") or "").strip()
    caller_headers = None
    spec = (caller_specs or {}).get(caller_name) if caller_name else None
    if spec is not None:
        secret_env = str(spec.get("secret_env") or "").strip()
        names = header_names()

        def caller_headers() -> dict[str, str]:
            secret = captured_secret(secret_env) if secret_env else None
            if not secret:
                return {}
            ts = str(int(time.time()))
            return {
                names["caller"]: caller_name,
                names["timestamp"]: ts,
                names["signature"]: compute_signature(caller_name, ts, secret),
            }

    channel = start_channel(
        api_base=loopback_api_base(bind_host, bind_port),
        token=token,
        caller_headers=caller_headers,
    )
    return channel is not None


def _stream_projection_signature(snapshot: dict[str, Any]) -> tuple[Any, ...]:
    """Track snapshot-only state that must wake connected Web clients."""

    operator_messages = tuple(
        (item.get("id"), item.get("status"))
        for item in snapshot.get("operator_messages", [])
        if isinstance(item, dict)
    )
    approvals = tuple(
        (
            item.get("approval_id"),
            item.get("status"),
            item.get("action"),
            item.get("user_input"),
            item.get("resolved_at"),
        )
        for item in snapshot.get("approvals", [])
        if isinstance(item, dict)
    )
    return (
        snapshot.get("run", {}).get("status"),
        snapshot.get("run", {}).get("finished_at"),
        snapshot.get("run", {}).get("exit_code"),
        snapshot.get("run", {}).get("resume_epoch"),
        snapshot.get("active_round"),
        snapshot.get("active_role"),
        snapshot.get("controls", {}).get("can_inject"),
        snapshot.get("controls", {}).get("can_abort"),
        snapshot.get("controls", {}).get("can_resume"),
        operator_messages,
        approvals,
    )


# Fields that make a snapshot expensive for the UI switch path.  The summary
# snapshot omits them; the dashboard later fetches rounds/transcripts on demand.
_HEAVY_SNAPSHOT_FIELDS = frozenset({"rounds", "events", "legacy"})


def _build_summary_projection(item: dict[str, Any]) -> dict[str, Any]:
    """Project one cheap run item into the ``fields=summary`` response row.

    The projection deliberately omits ``task``/``task_summary`` and every
    other per-run-large field; ``round`` is included only when the run's
    durable state already carried one, because deriving it otherwise would
    require a per-run rounds/events read, which is exactly the cost this path
    exists to avoid.

    LHH-GATE-OWNER-NOTE: callers may pass ``runs_root`` to enable a bounded
    read of each waiting_approval row's ``approvals.jsonl`` so the runs list
    can surface the pending decision's ``owner`` + (capped) ``owner_note``
    without loading the full snapshot.  ``runs_root=None`` skips that read;
    the badge simply won't appear (non-blocking).
    """

    row: dict[str, Any] = {
        "id": str(item.get("id") or ""),
        "status": str(item.get("status") or "unknown"),
        "updated_at": item.get("mtime", 0.0),
        "workspace": str(item.get("workspace") or ""),
    }
    for field in ("agent", "model", "max_rounds", "prompt_language", "task_name"):
        if field in item:
            row[field] = item[field]
    # How a finished run ended (terminal runs only; absent on live rows, so
    # older readers see the same shape).  ASCII, at most 200 characters.
    for field in ("outcome", "abort_reason", "failure_reason"):
        value = item.get(field)
        if isinstance(value, str) and value:
            row[field] = value
    # ``OutcomeCache`` derives these from report.json for terminal runs, so
    # summary rows consume the already-read report fields on the item itself.
    # The nested fallback keeps this projection compatible with callers that
    # build a snapshot-shaped item directly.
    if canonical_lifecycle_status(item.get("status") or "") in TERMINAL_STATUSES:
        report_status = item.get("report_status")
        completion_satisfied = item.get("completion_satisfied")
        if "report_status" not in item or "completion_satisfied" not in item:
            report = item.get("report")
            report = report if isinstance(report, dict) else {}
            if "report_status" not in item and report.get("status") is not None:
                report_status = canonical_lifecycle_status(report.get("status"))
            if "completion_satisfied" not in item:
                completion_satisfied = report.get("completion_satisfied")
                if not isinstance(completion_satisfied, bool):
                    completion_satisfied = None
        row["completion_satisfied"] = completion_satisfied
        row["report_status"] = report_status
    if isinstance(item.get("round"), int) and not isinstance(item.get("round"), bool):
        row["round"] = item["round"]
    return row


def _attach_pending_decision(row: dict[str, Any], *, runs_root: Any) -> None:
    """Best-effort bounded read for the runs-list badge.

    Mutates ``row`` in place to add ``pending_decision_owner`` /
    ``pending_decision_owner_note`` when the run has a pending approval.
    Stays no-op on any filesystem or JSONL failure so the runs list still
    renders when the approval file is missing or malformed — the badge is
    advisory, not load-bearing.  Reads from the tail of ``approvals.jsonl``
    and returns on the FIRST pending record.
    """

    if row.get("status") != "waiting_approval":
        return
    run_id = row.get("id")
    if not isinstance(run_id, str) or not run_id or runs_root is None:
        return
    approvals_path = Path(runs_root) / run_id / "role_orchestration" / "approvals.jsonl"
    if not approvals_path.is_file():
        return
    try:
        with approvals_path.open("r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict):
            continue
        if record.get("status") != "pending":
            continue
        owner = record.get("owner")
        if isinstance(owner, str) and owner.strip():
            row["pending_decision_owner"] = owner
        note = record.get("owner_note")
        if isinstance(note, str) and note.strip():
            row["pending_decision_owner_note"] = note[:4000]
        return


def _summary_from_full(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Return a lightweight snapshot for run list switching.

    Keeps run, mission, active_round/role, approvals, operator_messages and
    controls.  Drops rounds, events and legacy.  The full payload remains
    available through the unparameterized snapshot route and the per-round
    transcript/artifact endpoints.
    """

    result = dict(snapshot)
    for field in _HEAVY_SNAPSHOT_FIELDS:
        result.pop(field, None)
    # Preserve the schema contract and diagnostics shape without the heavy
    # arrays; the UI uses event_count as a freshness hint.
    result["diagnostics"] = {**snapshot.get("diagnostics", {})}
    result["diagnostics"].pop("warnings", None)
    result["diagnostics"]["event_count"] = snapshot.get("diagnostics", {}).get("event_count", 0)
    return result


def _snapshot_etag(snapshot: dict[str, Any]) -> str:
    """Stable ETag for a snapshot payload; changes when content changes."""

    digest = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    )
    return f'"{digest.hexdigest()}"'


class _SnapshotCache:
    """In-memory cache for per-run snapshots keyed by filesystem mtime+size."""

    def __init__(self, ttl_seconds: float = 2.0, max_entries: int | None = None) -> None:
        self._lock = threading.Lock()
        # Bounded LRU (2026-10-07 leak fix): the TTL used to be checked only on
        # read, so expired snapshots were never removed.
        self._data: OrderedDict[str, tuple[tuple[float, int, float], dict[str, Any]]] = OrderedDict()
        self._ttl = ttl_seconds
        self._max_entries = max(1, int(max_entries if max_entries is not None else _SNAPSHOT_CACHE_MAX))

    def _signature(self, state: DashboardState, run_id: str) -> tuple[float, int, float]:
        events_path = state.role_dir / "events.jsonl"
        rounds_root = state._safe_rounds_root()
        try:
            events_stat = events_path.stat()
            events_mtime = events_stat.st_mtime
            events_size = events_stat.st_size
        except (OSError, ValueError):
            events_mtime = 0.0
            events_size = 0
        rounds_mtime = 0.0
        if rounds_root is not None:
            try:
                rounds_stat = rounds_root.stat()
                rounds_mtime = rounds_stat.st_mtime
            except (OSError, ValueError):
                pass
        return (events_mtime, events_size, rounds_mtime)

    def _control_signature(self, state: DashboardState) -> str:
        """Include control-bus state that affects operator_messages/approvals.

        The control bus writes append files and updates receipts that are not
        captured by the events.jsonl mtime/size or the rounds directory mtime.
        """
        control_dir = getattr(state, "control_bus", None)
        if control_dir is None:
            return ""
        control_root = Path(control_dir.run_dir) / "control"
        sig: list[tuple[float, int]] = []
        # The control bus persists commands in ``commands.jsonl`` and receipts
        # in ``command_receipts.jsonl``.  Include both so applied/resolved
        # operator interactions invalidate the cached snapshot.
        for name in ("commands.jsonl", "command_receipts.jsonl"):
            try:
                st = (control_root / name).stat()
                sig.append((st.st_mtime, st.st_size))
            except (OSError, ValueError):
                sig.append((0.0, 0))
        return json.dumps(sig, separators=(",", ":"))

    def get(self, state: DashboardState, run_id: str) -> tuple[tuple[float, int, float, str], dict[str, Any]] | None:
        signature = self._signature(state, run_id)
        control_signature = self._control_signature(state)
        with self._lock:
            cached = self._data.get(run_id)
            if cached is None:
                return None
            cached_signature, snapshot = cached
            # Treat the signature as a freshness hint: if the on-disk state has
            # changed, always rebuild.  Otherwise reuse the in-memory copy for
            # ``ttl_seconds`` so rapid switch polling avoids repeated rebuilds.
            now = time.monotonic()
            if cached_signature != signature + (control_signature,):
                return None
            if now - getattr(self, "_last_write", {}).get(run_id, 0.0) > self._ttl:
                return None
            return signature + (control_signature,), snapshot

    def put(self, run_id: str, signature: tuple[float, int, float, str], snapshot: dict[str, Any]) -> None:
        with self._lock:
            now = time.monotonic()
            last_write = getattr(self, "_last_write", {})
            # Drop every expired entry, then bound the size (least recently written first).
            for key in [k for k, ts in last_write.items() if now - ts > self._ttl and k != run_id]:
                self._data.pop(key, None)
                last_write.pop(key, None)
            self._data[run_id] = (signature, snapshot)
            self._data.move_to_end(run_id)
            last_write[run_id] = now
            while len(self._data) > self._max_entries:
                oldest, _ = self._data.popitem(last=False)
                last_write.pop(oldest, None)
            self._last_write = last_write

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    def invalidate(self, run_id: str) -> None:
        with self._lock:
            self._data.pop(run_id, None)
            last_write = getattr(self, "_last_write", {})
            last_write.pop(run_id, None)
            self._last_write = last_write


def create_app(
    *,
    state: DashboardState | None = None,
    log_dir: str | Path | None = None,
    runs_root: str | Path | None = None,
    run_id: str | None = None,
    control_enabled: bool = False,
    workspace_root: str | Path | None = None,
    supervisor: RunSupervisor | None = None,
    auth_token: str | None = None,
    allowed_origins: set[str] | list[str] | tuple[str, ...] | None = None,
    bind_host: str = "127.0.0.1",
    probe_open_pr: "Callable[[Path, str], str | None] | None" = probe_open_pr_gh,
    caller_configs: dict[str, dict[str, Any]] | None = None,
    ask_runtime: Any = None,
    settings_runtime: Any = None,
    bind_port: int | None = None,
) -> FastAPI:
    """Create an API app over a live shared state or a historical runs root.

    ``probe_open_pr`` follows the same default-on contract as the queue
    Launcher (task 195 deliverable 3): production POST /api/runs probes origin
    for a colliding OPEN PR with no flag or config.  Pass ``None`` only to
    disable the probe explicitly (tests and offline runs).
    ``bind_port`` is passed only by the web service (``run_web``); it is what
    starts the fleet channel (fc-H3), so embedded and test apps never dial out.
    ``supervisor`` accepts the real :class:`RunSupervisor` or any stand-in
    exposing the same surface (tests pass an in-memory fake so the launcher
    the app builds can be driven without spawning workers).
    """

    dashboard_state = state or DashboardState(
        log_dir,
        runs_root=runs_root,
        control_enabled=control_enabled,
    )
    registry = StateRegistry(
        state=dashboard_state,
        runs_root=runs_root,
        run_id=run_id,
        supervisor=supervisor,
    )
    token = _configured_token(auth_token)
    origins = {str(item).rstrip("/") for item in (allowed_origins or ()) if str(item).strip()}
    # Per-caller scoping (task 174): the caller table comes from [callers] in
    # the project config next to the runs root (falling back to the CWD
    # config), merged over the migration-doc defaults.  ``None`` means no
    # [callers] table anywhere in the chain: scoping stays OFF and the app
    # keeps the bearer-only behavior (merged decision -- see PR #36 comment).
    # Tests (and embedded service processes) may inject ``caller_configs``
    # directly, which skips the config lookup entirely and keeps the app
    # hermetic.
    if caller_configs is None:
        caller_specs = _load_caller_specs(runs_root)
    else:
        caller_specs = caller_configs_or_defaults(caller_configs)
    # Task A3d: ask store, vault and grants, resolved once. Never raises: a
    # bad [asks] table or an unsafe vault disables the ask tools with a logged
    # reason instead of taking the API down. Tests inject their own runtime.
    if ask_runtime is None:
        from ..ask_store import load_ask_runtime

        ask_runtime = load_ask_runtime(runs_root)
    for _reason in (ask_runtime.disabled_reason, ask_runtime.secrets_disabled_reason):
        if _reason:
            logger.warning("ask store: %s", _reason)

    def _tools_manifest_for_scoping() -> list[dict[str, Any]]:
        """Manifest for this app: scoped hint when scoping is ON (task 174)."""
        return tools_manifest(caller_scoped=caller_specs is not None)

    def _scoped_caller(request: Request, tool: str, run_id: str | None = None) -> str | None:
        """Resolve and authorize the REST caller for scoped routes (task 174).

        Returns ``None`` when scoping is OFF (no [callers] table configured)
        so the route keeps the bearer-only behavior of the pre-task-174 API.

        Raises 401 for an unverifiable identity (anon) and 403 when the
        verified caller's allowlist does not name ``tool``.  Refused
        gate-resolution attempts emit the audit event
        ``{caller, tool, run_id, decision}`` -- including the anon case, since
        a bearer with no caller headers trying to resolve a gate is exactly
        the leak this scoping exists to catch (migration doc 3.4).
        """
        if caller_specs is None:
            return None
        caller = resolve_rest_caller(request.headers, caller_specs)
        if caller == ANON_CALLER:
            if tool in (RESOLVE_TOOL, ANNOTATE_TOOL):
                emit_refusal_audit(runs_root, caller=caller, tool=tool, run_id=run_id)
            raise HTTPException(status_code=401, detail="invalid or missing caller identity")
        if not tool_allowed(caller, tool, caller_specs):
            if tool in (RESOLVE_TOOL, ANNOTATE_TOOL):
                emit_refusal_audit(
                    runs_root,
                    caller=caller,
                    tool=tool,
                    run_id=run_id,
                )
            raise HTTPException(
                status_code=403,
                detail=f"caller '{caller}' is not allowed to use '{tool}'",
            )
        # Effect-lease gate (default OFF). When the flag is on, mutating
        # routes through this helper refuse stale / missing epochs from the
        # non-holder with HTTP 409.  Reads and listener-only paths do not
        # reach this line.
        effect_lease_wire.check_effect(request, caller=caller, tool=tool)
        return caller

    def _refuse_end(request: Request, body: dict[str, Any]) -> str | None:
        """Refuse an unauthorized ``on_finish = "end"`` enqueue (easybutt0n-440).

        Raises HTTPException(403) with a message that names the problem.
        Returns quietly for every enqueue that does not ask for "end" and
        for every "end" enqueue whose signature verifies against a caller
        listed in ``[on_finish].end_allowed``.

        easybutt0n-440 (finding 4): an authorized "end" returns the VERIFIED
        caller name, so the enqueue path can store THAT as ``requested_by``
        instead of the client's own text.  The verified name is never dropped:
        a refusal still raises, and an authorized end returns the name that
        checked out.  ``None`` means "this enqueue does not ask for an end",
        so nothing is stamped.

        easybutt0n-440 (finding 5): a REFUSED "end" leaves a denied audit
        record, so an operator can see who tried to use "end" and was turned
        away.  The event carries the caller, the tool and the decision only
        -- never the task text and never a secret.
        """
        from ..on_finish import (
            OnFinishError,
            authorize_end_headers,
            refused_end_caller_headers,
        )

        raw = body.get("on_finish")
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        if isinstance(raw, str) and raw.strip() == "ask":
            # "ask" stays open to everybody with the plain bearer.
            return None
        if isinstance(raw, str) and raw.strip() != "end":
            # Neither "ask" nor "end": the store's own validator refuses it
            # with the allowed values named.
            return None
        try:
            verified, reason = authorize_end_headers(
                request.headers,
                runs_root=runs_root,
                caller_configs=caller_specs,
            )
        except OnFinishError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        if verified is None:
            # easybutt0n-440 (finding 5): the refusal is audited BEFORE the
            # 403 is raised, so the record exists even though the request
            # ends in an error.  The caller is the VERIFIED name, also when
            # that caller is merely not in end_allowed -- and "anon" when the
            # request carried no verifiable identity at all, since an
            # unverified claim is not an identity.
            emit_refusal_audit(
                runs_root,
                caller=refused_end_caller_headers(
                    request.headers,
                    runs_root=runs_root,
                    caller_configs=caller_specs,
                ),
                tool="harness_enqueue_task",
                run_id=None,
            )
            raise HTTPException(
                status_code=403,
                detail=f"on_finish='end' refused: {reason}",
            )
        return verified

    def _audit_authorized_end(queue_id: str, verified: str | None) -> None:
        """Record an AUTHORIZED ``on_finish = "end"`` enqueue (finding 5).

        An operator must be able to see WHO used "end", so an authorized
        end leaves one audit record naming the verified caller, the tool and
        the queue id it created.  The event carries the identity, the tool
        and the decision only -- never the task text and never a secret.

        The record is emitted AFTER the entry is created, because the queue
        id is the store's to assign.  An enqueue that does not ask for an
        "end" has no verified name and leaves no record at all.
        """
        if verified is None:
            return
        emit_caller_audit(
            runs_root,
            {
                "caller": verified,
                "tool": "harness_enqueue_task",
                "run_id": queue_id,
                "queue_id": queue_id,
                "decision": "authorized",
            },
        )

    def _run_control_caller(request: Request) -> str | None:
        """401/403 gate for the overseer-only REST run-control routes.

        Returns ``None`` when scoping is OFF (no [callers] table configured).
        """
        if caller_specs is None:
            return None
        caller = resolve_rest_caller(request.headers, caller_specs)
        if caller == ANON_CALLER:
            raise HTTPException(status_code=401, detail="invalid or missing caller identity")
        if not run_control_allowed(caller, caller_specs):
            raise HTTPException(
                status_code=403,
                detail=f"caller '{caller}' is not allowed to control runs",
            )
        effect_lease_wire.check_effect(request, caller=caller, tool="rest_run_control")
        return caller

    # Bound before the try/except so the Launcher path below always has the
    # default config even when a non-ValueError config error skips the stores.
    queue_config = default_queue_config()
    queue_store: QueueStore | PgQueueStore | None = None
    if runs_root is not None:
        try:
            from ..config import PROJECT_CONFIG_PATH, load_run_defaults

            # Prefer a project config next to the runs root; fall back to the
            # current working directory so existing deployments keep working.
            config_path = _runs_root_config_path(runs_root) or PROJECT_CONFIG_PATH
            project = load_run_defaults(config_path)
            # An unknown backend name raises out of _select_queue_store so a
            # misconfigured deployment fails at startup instead of silently
            # running on the file store.
            selected = _select_queue_store(runs_root, project)
            if isinstance(project.get("queue"), dict):
                queue_config = queue_config_from_config(project)
            if isinstance(selected, QueueStore):
                # The selector builds the file store bare; rebuild it with the
                # queue_config derived above so the file-store path stays
                # byte-for-byte the construction it replaces.
                selected = QueueStore(runs_root, queue_config)
        except ValueError:
            raise
        except Exception:
            pass  # Keep default queue_config
        else:
            queue_store = selected
        if queue_store is None:
            queue_store = QueueStore(runs_root, queue_config)
    launcher: Launcher | None = None
    if supervisor is not None and queue_store is not None:
        launcher = Launcher(
            supervisor, queue_store, queue_config=queue_config, probe_open_pr=probe_open_pr
        )
        # easybutt0n-440 (PR 286 review, B-2 / SEARCH G1+G2): the resume-time
        # queue-entry profile hook is installed ONCE here, at app construction,
        # so every resume path on this supervisor -- POST /api/runs/{id}/resume
        # AND the maintenance resume (``_resume_manifest_records``, shared by
        # POST /api/maintenance/resume and the failed-suspend cleanup) -- reads
        # the entry's profile for a record that carries none.  Per-request
        # installation left the maintenance path on the default with tools
        # whenever no /api/runs resume had run yet in this process.
        supervisor._queue_profile_resolver = _queue_entry_profile_resolver(
            queue_store, launcher
        )
        # easybutt0n-176 (C3 letter a): the run-creation mirror hook is
        # installed ONCE here, in the same spot and the same way:
        # ``create_run`` calls it AFTER every file write of a durable receipt
        # (``RunSupervisor._mirror_run_creation_receipt``), and a failure is
        # logged and never fails or delays the creation.  Only the Postgres
        # store owns the ``harness.queue_events`` table the row is mirrored
        # into, so a file-store supervisor keeps the hook at its None
        # default and mirrors nothing.
        if isinstance(queue_store, PgQueueStore):
            supervisor._mirror_run_creation_hook = queue_store.mirror_run_creation

    # Task 235: the overseer-state tools read the migrated apparatus archive
    # (tasks/, queue/done, queue/blocked, docs/) from this checkout. Resolve
    # the root once; None just means those tools report themselves unavailable.
    overseer_root = resolve_overseer_root()

    snapshot_cache = _SnapshotCache(ttl_seconds=2.0)

    snapshot_build_locks: dict[str, threading.Lock] = {}
    snapshot_build_locks_guard = threading.Lock()

    def _cached_snapshot_for(state: DashboardState, run_id: str) -> dict[str, Any]:
        cached = snapshot_cache.get(state, run_id)
        if cached is not None:
            return cached[1]
        # A page load asks for the full snapshot, the summary and the stream's
        # initial frame at once.  Build once and let the others reuse it.
        with snapshot_build_locks_guard:
            build_lock = snapshot_build_locks.setdefault(run_id, threading.Lock())
        with build_lock:
            cached = snapshot_cache.get(state, run_id)
            if cached is not None:
                return cached[1]
            snapshot = _snapshot_for(registry, state, run_id)
            signature = snapshot_cache._signature(state, run_id)
            control_signature = snapshot_cache._control_signature(state)
            snapshot_cache.put(run_id, signature + (control_signature,), snapshot)
            return snapshot

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> Any:
        if launcher is not None:
            await launcher.start()
        # easybutt0n-176 (C3 letter a): once the service is up, repair the
        # run-creation mirror in the background.  Only the Postgres store owns
        # the ``harness.queue_events`` table the rows are written into, so the
        # file store keeps exactly what it had before: nothing runs.  The
        # receipt files live under ``supervisor.runs_root`` (where
        # ``create_run`` writes them), not the app's ``runs_root`` argument.
        # The mirror hook itself is only installed when the supervisor owns
        # the store (see the launcher block above), so the repair is gated on
        # the same pair: no supervisor, no receipts to repair.
        if supervisor is not None and isinstance(queue_store, PgQueueStore):
            run_mirror_repair_in_background(supervisor.runs_root, queue_store)
        # LHH-WEB-LEAK-FIX c1: the RSS watchdog runs for the lifetime of the
        # web process.  It only logs; it never exits or restarts anything.
        rss_stop_event = _start_rss_watchdog()
        try:
            yield
        finally:
            if rss_stop_event is not None:
                rss_stop_event.set()
            # easybutt0n-176: the creation mirror's own session ends with the
            # service; a late mirror call would only open a new one.
            if isinstance(queue_store, PgQueueStore):
                queue_store.close_mirror()
            if launcher is not None:
                await launcher.stop()

    app = FastAPI(title="LongHorizon-Harness Web API", version="1", lifespan=_lifespan)
    # Read the build identity once, at startup: /api/meta must describe the
    # code this process loaded, not a wheel installed underneath it later.
    build_info()
    app.state.registry = registry
    app.state.queue_store = queue_store
    app.state.auth_token = token
    app.state.allowed_origins = origins
    app.state.bind_host = bind_host
    # Effect-lease gate (default OFF). The gate is installed but inert until
    # LH_HARNESS_EFFECT_LEASE_ENABLED is true; until then mutating endpoints
    # and MCP tools skip the lease check entirely (see effect_lease_wire).
    if effect_lease.is_enabled():
        lease_path = _lease_db_path(runs_root)
        lease_store = effect_lease.LeaseStore(lease_path)
        lease_gate = effect_lease_wire.install_gate(
            _RequestProxy(app),
            store=lease_store,
        )
        for _caller, _spec in (caller_specs or {}).items():
            _family = _spec.get("family") if isinstance(_spec, dict) else None
            _pair = _spec.get("pair") if isinstance(_spec, dict) else None
            if isinstance(_family, str) and _family in effect_lease.FAMILIES:
                try:
                    lease_gate.declare_caller(_caller, family=_family, pair=_pair if isinstance(_pair, str) else None)
                except ValueError:
                    pass
        app.state.lease_store = lease_store
    _maybe_start_fleet_reporter(registry, supervisor, queue_store)
    if bind_port is not None and _maybe_start_fleet_channel(token, bind_host, bind_port, caller_specs):
        app.router.add_event_handler("shutdown", stop_channel)
    app.state.launcher = launcher
    if supervisor is not None:
        async def _shutdown_owned_workers() -> None:
            await asyncio.to_thread(supervisor.shutdown)

        app.router.add_event_handler("shutdown", _shutdown_owned_workers)

    @app.middleware("http")
    async def _security_headers_and_auth(request: Request, call_next):
        # Static assets remain public so a browser can render the login-free
        # shell, but every API route (including legacy compatibility routes and
        # artifact reads) shares one authentication boundary when a token is
        # configured.
        if _is_loopback_host(bind_host) and not _host_header_allowed(
            request.headers.get("host", ""), bind_host
        ):
            return JSONResponse({"detail": "host is not allowed"}, status_code=403)
        authenticated = _bearer_matches(request.headers.get("authorization"), token)
        if token and _path_requires_bearer(request.url.path) and not authenticated:
            return JSONResponse(
                {"detail": "invalid or missing bearer token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        if request.method in {"POST", "PUT", "PATCH"} and request.url.path.startswith("/api/"):
            content_type = request.headers.get("content-type")
            if not _is_json_content_type(content_type):
                return JSONResponse(
                    {"detail": "request must be application/json"},
                    status_code=415,
                )
            content_length = request.headers.get("content-length")
            if content_length is not None:
                try:
                    declared = int(content_length)
                except ValueError:
                    return JSONResponse({"detail": "invalid content-length"}, status_code=400)
                if declared < 0:
                    return JSONResponse({"detail": "invalid content-length"}, status_code=400)
                if declared > _MAX_CONTROL_BODY_BYTES:
                    return JSONResponse({"detail": "request body is too large"}, status_code=413)
            if not await _cache_bounded_request_body(request, _MAX_CONTROL_BODY_BYTES):
                return JSONResponse({"detail": "request body is too large"}, status_code=413)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        # API snapshot responses set their own cache headers via _snapshot_response.
        if not request.url.path.startswith("/api/runs/") or not request.url.path.endswith("/snapshot"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # Read-only MSCE experience levels (L1/L2/L3) for the fleet surfaces.
    # Registration adds no auth surface: the middleware above guards /api/*.
    register_experience_api(app, registry, runs_root=registry.runs_root)

    # ------------------------------------------------------------------
    # LHH-WEB-LEAK-FIX c3: opt-in live memory measurement (ticket easybutt0n-17).
    #
    # The CT110 web process grows from ~0.8 GB RSS at start to >3 GB within
    # ~70 min.  These routes let an operator measure WHAT grows, live, on
    # the node where it grows, without restarting the process.
    #
    # The whole family is OPT-IN: when ``LH_HARNESS_MEM_DEBUG`` is not ``1``
    # every route below answers 404 -- the routes are invisible, not merely
    # forbidden -- so the default deployment exposes no new surface at all.
    # When the flag IS on, the routes inherit the SAME bearer boundary as
    # every other /api/ route from the middleware above (401 without a
    # valid bearer).
    # ------------------------------------------------------------------
    memory_snapshots = memory_debug.MemorySnapshotStore()

    def _memory_debug_enabled() -> bool:
        return memory_debug.memory_debug_enabled()

    def _require_memory_debug() -> None:
        """404 unless the operator opted in to the memory debug routes.

        404 (not 403) is deliberate: without the flag the routes are not
        part of the API surface at all, and a scanner should not learn that
        a diagnostic endpoint exists behind the bearer.
        """

        if not _memory_debug_enabled():
            raise HTTPException(status_code=404, detail="not found")

    def _memory_report() -> dict[str, Any]:
        """The full memory payload: RSS, tracemalloc, gc and cache sizes."""

        tracing = tracemalloc.is_tracing()
        report: dict[str, Any] = {
            "enabled": True,
            "tracemalloc": {
                "tracing": tracing,
                "current_bytes": 0,
                "peak_bytes": 0,
                "frames": memory_debug.TRACEMALLOC_FRAMES,
                "top_allocations": [],
            },
            "rss_bytes": memory_debug.read_rss_bytes(),
            "gc": memory_debug._gc_stats(),
            "caches": memory_debug.cache_sizes(registry, snapshot_cache),
            "snapshots_held": memory_snapshots.count(),
            "snapshot_cap": memory_debug.MAX_SNAPSHOTS,
        }
        if tracing:
            current, peak = tracemalloc.get_traced_memory()
            report["tracemalloc"]["current_bytes"] = current
            report["tracemalloc"]["peak_bytes"] = peak
            report["tracemalloc"]["top_allocations"] = memory_debug._allocation_groups(
                tracemalloc.take_snapshot(),
                memory_debug.TOP_ALLOCATION_GROUPS,
            )
        return report

    @app.get("/api/debug/memory")
    def debug_memory() -> dict[str, Any]:
        """LIVE memory report for this web process.

        Returns the process RSS, the tracemalloc current/peak totals, the
        top 30 allocation groups by size (each with a depth-6 file:line
        traceback and a count), the GC counters with the tracked-object
        census bucketed by the top 15 types, and the sizes of the known
        in-memory caches.
        """

        _require_memory_debug()
        return _memory_report()

    @app.post("/api/debug/memory/snapshot")
    def debug_memory_snapshot() -> dict[str, Any]:
        """Store a tracemalloc snapshot IN MEMORY (never on disk).

        At most 3 snapshots are retained; the oldest is evicted beyond that.
        Two calls 10 minutes apart therefore leave two comparable snapshots
        in the store.
        """

        _require_memory_debug()
        if not tracemalloc.is_tracing():
            raise HTTPException(status_code=409, detail="tracemalloc is not running")
        snapshot = tracemalloc.take_snapshot()
        held = memory_snapshots.add(snapshot)
        current, peak = tracemalloc.get_traced_memory()
        return {
            "taken_at": time.time(),
            "snapshots_held": held,
            "snapshot_cap": memory_debug.MAX_SNAPSHOTS,
            "current_bytes": current,
            "peak_bytes": peak,
        }

    @app.get("/api/debug/memory/diff")
    def debug_memory_diff() -> dict[str, Any]:
        """Compare the LATEST TWO snapshots: what grew between them.

        Returns the top 30 growth entries (positive size differences first).
        Each entry carries the size difference, the count difference and a
        depth-6 file:line traceback.
        """

        _require_memory_debug()
        pair = memory_snapshots.latest_two()
        if len(pair) < 2:
            raise HTTPException(
                status_code=409,
                detail="need at least two snapshots; POST /api/debug/memory/snapshot twice",
            )
        (older_at, older), (newer_at, newer) = pair
        return {
            "older_taken_at": older_at,
            "newer_taken_at": newer_at,
            "interval_seconds": newer_at - older_at,
            "top_growth": memory_debug.diff_snapshots(
                older,
                newer,
                limit=memory_debug.TOP_DIFF_GROUPS,
            ),
        }

    def _fleet_channel_state() -> dict[str, Any]:
        channel = get_channel()
        if channel is None:
            return {"connected": False, "since": None, "last_error": None}
        return channel.status()

    @app.get("/api/meta")
    def meta(request: Request) -> dict[str, Any]:
        return _meta_response(request, force_models=False)

    def _meta_response(request: Request, *, force_models: bool) -> dict[str, Any]:
        endpoint = str(request.base_url).rstrip("/")
        live_control = any(item.control_enabled for item in registry._states.values()) or supervisor is not None
        catalogue = discover_model_catalog(
            force=force_models,
            codex_binary=resolve_codex_binary(),
            dsh_binary=resolve_dsh_binary(),
            opencode_binary=resolve_opencode_binary(),
        )
        reporter = get_reporter()
        fleet_state = reporter.registration_state() if reporter is not None else {}
        # Drain state (task 242): surfaced here so the fleet window, Hydra and
        # deploy tooling see a maintenance window in the same handshake they
        # already poll.  A store without drain support reports not-drained —
        # the flag is an explicit operator action, so absence must fail open.
        drain: dict[str, Any] = {"enabled": False, "reason": None, "since": None}
        get_drain = getattr(queue_store, "get_drain", None) if queue_store is not None else None
        if get_drain is not None:
            try:
                drain = get_drain()
            except Exception:
                pass
        # Launcher stall detector (task 230): read the launcher's own state,
        # never a re-created one, so the flag reflects live passes.  Fail-open:
        # a launcher that cannot report its stall state degrades to "not
        # stalled" rather than aborting the metadata handshake.
        launcher_stalled = False
        launcher_stall_cycles = None
        if launcher is not None:
            try:
                launcher_stalled = bool(launcher.stall_fired)
                launcher_stall_cycles = launcher.stall_cycles or None
            except Exception:
                pass
        # LHH-CT110-DISK: report disk usage in the same handshake the
        # dashboard already polls.  The check is cheap (one statvfs call)
        # and never blocks on I/O.  ``runs_root`` is the same path the
        # launcher checks; surfacing the same value keeps the two views
        # consistent.  A failure is reported as ``ok`` so a transient
        # statvfs error does not flash a red banner.
        disk: dict[str, Any] = {"state": "ok", "percent_used": 0.0, "skip_reason": None}
        try:
            from ..disk_retention import (
                DiskRetentionConfig,
                check_disk,
                config_from_runtime,
                format_warning_event,
            )
            from ..settings_store import active_runtime
            disk_runs_root = None
            if launcher is not None:
                disk_runs_root = getattr(getattr(launcher, "supervisor", None), "runs_root", None)
            if disk_runs_root is None and queue_store is not None:
                disk_runs_root = getattr(queue_store, "runs_root", None)
            if disk_runs_root is not None:
                cfg = config_from_runtime(active_runtime())
                sticky = bool(getattr(launcher, "_disk_full_sticky", False)) if launcher is not None else False
                state = check_disk(disk_runs_root, config=cfg, previously_paused=sticky)
                disk = state.to_dict()
                # Emit a one-shot warning event for the operator/overseer
                # the first time the state moves to warn; the dashboard
                # picks the state up via /api/meta; the event is for the
                # log/seq ingest.
                if state.state == "warn" and launcher is not None and not getattr(launcher, "_disk_warn_emitted", False):
                    try:
                        from ..seq_logging import get_seq_logger
                        get_seq_logger().info("disk.warning", extra=format_warning_event(state))
                    except Exception:
                        pass
                    launcher._disk_warn_emitted = True
                if state.state in ("ok", "resumed"):
                    if launcher is not None:
                        launcher._disk_warn_emitted = False
        except Exception:
            pass
        return build_meta(
            endpoint=endpoint,
            fleet_configured=bool(reporter is not None and reporter.configured),
            fleet_ever_succeeded=bool(fleet_state.get("ever_succeeded", False)),
            fleet_last_ok=fleet_state.get("last_ok"),
            fleet_last_error=fleet_state.get("last_error"),
            fleet_channel=_fleet_channel_state(),
            launcher_stalled=launcher_stalled,
            launcher_stall_cycles=launcher_stall_cycles,
            capabilities={
                "approvals": live_control,
                "injections": live_control,
                "run_control": supervisor is not None,
                "create_run": supervisor is not None and not bool(getattr(supervisor, "attached_only", False)),
                "resume": supervisor is not None and not bool(getattr(supervisor, "attached_only", False)),
                "stop": supervisor is not None,
                "abort": supervisor is not None,
                # fc-H4a: suspend/resume every active run as one maintenance
                # operation; usable when both sides exist to stop and re-start.
                "maintenance": supervisor is not None and queue_store is not None,
                "fleet_mcp_tools": queue_store is not None,
            },
            drain=drain,
            build=build_info(),
            mcp_gateway_alias="lhharness",
            agents=catalogue["agents"],
            models=catalogue["models"],
            defaults={
                "agent": _WEB_DEFAULT_AGENT,
                "model": _WEB_DEFAULT_MODEL,
                "roles": {
                    "manager": {
                        "agent": _WEB_DEFAULT_AGENT,
                        "model": _WEB_DEFAULT_MANAGER_MODEL,
                        "mcp_profile": _default_profile_for_role("manager"),
                    },
                    "executor": {
                        "agent": _WEB_DEFAULT_AGENT,
                        "model": _WEB_DEFAULT_MODEL,
                        "mcp_profile": _default_profile_for_role("executor"),
                    },
                    "auditor": {
                        "agent": _WEB_DEFAULT_AGENT,
                        "model": _WEB_DEFAULT_AUDITOR_MODEL,
                        "mcp_profile": _default_profile_for_role("auditor"),
                    },
                },
            },
            mcp_profiles=list_available_profiles(),
            mcp_gateway_configured=gateway_configured(),
            model_discovery=catalogue["model_discovery"],
            disk=disk,
        )

    @app.post("/api/models/refresh")
    def refresh_models(request: Request) -> dict[str, Any]:
        """Explicitly refresh login-aware model discovery.

        Ordinary metadata polling stays cheap.  The workbench invokes this
        endpoint only when the user asks to re-detect local provider models.
        """
        effect_lease_wire.check_effect(request, caller=None, tool="models_refresh")

        return _meta_response(request, force_models=True)

    @app.post("/api/queue")
    def create_queue_entry(request: Request, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
        if queue_store is None:
            raise HTTPException(status_code=501, detail="queue requires a configured runs root")
        # easybutt0n-440: an enqueue that asks for on_finish='end' needs a
        # verified signature from a caller listed in [on_finish].end_allowed.
        # The check runs BEFORE the task-174 scoping, because the "end" list
        # is its own table and must work while the [callers] scoping is off.
        # A refusal is a clear error, never a silent downgrade to "ask".
        #
        # easybutt0n-440 (finding 4): an authorized "end" hands back the
        # VERIFIED name, so the entry stores THAT as ``requested_by`` and
        # keeps the client's own text aside in ``requested_by_claimed``.
        # ``None`` means the enqueue does not ask for an end, so nothing is
        # stamped and the entry is stored exactly as today.
        end_verified = _refuse_end(request, body)
        caller = _scoped_caller(request, "harness_enqueue_task")
        if caller is not None:
            spec = caller_specs.get(caller)
            # Budget ceilings (task 174, section 3.5) run before payload validation:
            # the hourly ceiling answers 429 with a Retry-After hint, the rounds
            # clamp answers 422 and the request is refused -- never truncated.
            rate = enqueue_rate_violation(spec, queue_store, caller)
            if rate is not None:
                raise HTTPException(
                    status_code=429,
                    detail=rate["error"],
                    headers={"Retry-After": str(rate["retry_after"])},
                )
            clamp_reason = rounds_clamp_violation(spec, body.get("max_rounds"))
            if clamp_reason is not None:
                raise HTTPException(status_code=422, detail=clamp_reason)
            # requested_by is stamped from the VERIFIED caller identity; a client
            # value is overridden so the ownership proof cannot be forged
            # (task 174 scope item 3).
            stamped = dict(body)
            stamped["requested_by"] = caller
            # easybutt0n-440 (finding 4): an "end" entry stores the VERIFIED
            # name.  The end identity and the scoping identity are verified
            # from the SAME caller name with the SAME secret, so they are the
            # same string; the stamp below therefore leaves the scoping-ON
            # path exactly as it was.  The client's own text is kept aside,
            # so the claim stays visible but can never be mistaken for the
            # proof.  The claim is passed to the store as its OWN parameter,
            # never in the body: a client may not assert it.
            claimed = ""
            if end_verified is not None:
                stamped["requested_by"] = end_verified
                claimed = _client_requested_by_text(body)
            # The requester block is passed through as an opaque dict; the
            # client may supply it (validated by the store), and the server
            # stamps the host it observed and the verified caller into it.  The
            # client may not set observed_addr/verified_caller -- the store
            # rejects them from the block and stamps them here instead (task 300).
            observed = request.client.host if request.client is not None else None
            try:
                entry = queue_store.create(
                    stamped,
                    observed_addr=observed,
                    verified_caller=caller,
                    requested_by_claimed=claimed,
                )
            except DuplicateQueueEntryError as exc:
                # Form-like intake (2026-10-11): a live entry with the same
                # normalized task name already exists. 409 with the structured
                # "form" body so an agent caller can act without guessing.
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "duplicate_queue_entry",
                        "existing_queue_id": exc.existing.queue_id,
                        "existing_status": exc.existing.status,
                        "existing_name": exc.existing.name,
                        "form": [
                            {
                                "field": "name",
                                "message": (
                                    "a non-terminal queue entry with this task name already "
                                    "exists; cancel it (DELETE /api/queue/{id}) or wait for it "
                                    "to finish, or enqueue a re-slice under a new name "
                                    "(<task>-a, <task>-b) or with a dedup_key to adopt the "
                                    "existing entry"
                                ),
                            }
                        ],
                    },
                ) from exc
            except UnknownQueueFieldError as exc:
                # Task 233: a body with keys outside the accepted set is a client
                # error (400) that names every offending field -- never a silent
                # drop and never a generic 422.
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            # easybutt0n-440 (finding 5): an authorized "end" is audited once,
            # after the store assigned the queue id.
            _audit_authorized_end(entry.queue_id, end_verified)
            return {"ok": True, "queue_id": entry.queue_id, "requested_by": caller}
        # Scoping OFF (no [callers] configured): the store's own contract
        # (task 233) validates the client-supplied requested_by.  No verified
        # caller is stamped, and the client-supplied requester block is still
        # validated (strict mode still requires it).  ``observed_addr`` is
        # stamped from the request client when present (store-set only).
        #
        # easybutt0n-440 (finding 4): an "end" enqueue is the ONE case where
        # a verified identity exists even with the [callers] scoping off --
        # the "end" list is its own table.  There the VERIFIED name is stored
        # as ``requested_by`` and the client's own text is kept aside in
        # ``requested_by_claimed``.  Every enqueue without an "end" is stored
        # exactly as today.  The claim travels to the store as its OWN
        # parameter, never in the body: a client may not assert it.
        stored = body
        claimed = ""
        if end_verified is not None:
            stored = dict(body)
            stored["requested_by"] = end_verified
            claimed = _client_requested_by_text(body)
        observed = request.client.host if request.client is not None else None
        try:
            entry = queue_store.create(
                stored,
                observed_addr=observed,
                requested_by_claimed=claimed,
            )
        except DuplicateQueueEntryError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "duplicate_queue_entry",
                    "existing_queue_id": exc.existing.queue_id,
                    "existing_status": exc.existing.status,
                    "existing_name": exc.existing.name,
                    "form": [
                        {
                            "field": "name",
                            "message": "a non-terminal queue entry with this task name already exists",
                        }
                    ],
                },
            ) from exc
        except UnknownQueueFieldError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # easybutt0n-440 (finding 5): an authorized "end" is audited once,
        # after the store assigned the queue id.  The scoping-OFF branch is
        # the one that matters here: with no [callers] table the "end" list
        # is the only identity there is, and it is verified.
        _audit_authorized_end(entry.queue_id, end_verified)
        return {"ok": True, "queue_id": entry.queue_id}

    @app.post("/api/queue/drain")
    def set_queue_drain(request: Request, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
        """Set/clear the queue drain flag (task 242).

        ``{"enabled": true, "reason": "deploy 228"}`` stops NEW queue launches
        (live runs are untouched) and ``{"enabled": false}`` resumes.  The
        flag persists across service restarts — a deploy must come back up
        still drained until it is verified and an operator clears it.  The
        current state is always visible in GET /api/meta under ``drain``.

        This inherits the single bearer-token boundary that guards every
        /api/ route (no separate role-token layer exists in this codebase).
        """
        effect_lease_wire.check_effect(request, caller=None, tool="queue_drain")

        if queue_store is None:
            raise HTTPException(status_code=501, detail="queue requires a configured runs root")
        set_drain = getattr(queue_store, "set_drain", None)
        if set_drain is None:
            raise HTTPException(
                status_code=501,
                detail=(
                    "queue drain is not available for the "
                    f"{type(queue_store).__name__} queue store"
                ),
            )
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=422, detail="enabled must be a boolean")
        reason = body.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise HTTPException(status_code=422, detail="reason must be a string")
        if enabled and not (reason or "").strip():
            raise HTTPException(status_code=422, detail="reason is required when enabling drain")
        try:
            state = set_drain(enabled, reason if isinstance(reason, str) else None)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"could not persist drain state: {exc}") from exc
        return {"ok": True, "drain": state}

    # ------------------------------------------------------------------
    # Maintenance suspend/resume (fc-H4a; asynchronous since
    # LHH-SUSPEND-TIMEOUT)
    #
    # A deploy drains the queue, then POST /api/maintenance/suspend pauses
    # every ACTIVE run through the supervisor.  The flow is async: the POST
    # sets the maintenance launch pause (launcher.py gate) synchronously,
    # records a suspend id, and returns 202 at once — the 2026-10-08
    # deploy-ct110 failure (run 37737427710) was the OLD synchronous handler
    # blocking the request thread on per-run stops until the client's 120 s
    # timeout fired mid-window.  GET /api/maintenance/suspend/{id} reports
    # per-run state until every run is paused or the deadline passes.  Paused
    # runs live in a manifest keyed by suspend id
    # (runs_root/queue/maintenance_manifest_<id>.json), and
    # POST /api/maintenance/resume consumes only the manifest of the suspend
    # id it is given (or of the one suspend this process has open), never
    # whatever file happens to exist — the incident mechanism was exactly a
    # provenance-free resume reviving run 20261008T054411Z_4c9cce84 from an
    # older suspend's stale manifest a day later.  The launcher refuses to
    # reconcile a parked run's queue entry to failed while ANY manifest lists
    # it (protection ignores provenance; revival requires it).
    #
    # These inherit the single bearer-token boundary that guards every /api/
    # route, exactly like POST /api/queue/drain above.
    # ------------------------------------------------------------------

    def _maintenance_runs_root() -> Path | None:
        root = getattr(queue_store, "runs_root", None) if queue_store is not None else None
        if root is None:
            root = registry.runs_root
        return Path(root) if root is not None else None

    # In-memory suspend registry.  The manifest on disk is the durable cargo;
    # the registry tracks live job state for GET status and id resolution.
    _suspend_lock = threading.Lock()
    _suspend_records: dict[str, dict[str, Any]] = {}
    _SUSPEND_OPEN_STATES = ("running", "suspended")
    # Client-supplied suspend ids feed a filename: refuse anything that is
    # not a plain path-safe token.
    _SUSPEND_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

    def _suspend_open_record() -> dict[str, Any] | None:
        with _suspend_lock:
            open_records = [
                rec for rec in _suspend_records.values() if rec["state"] in _SUSPEND_OPEN_STATES
            ]
        if not open_records:
            return None
        return sorted(open_records, key=lambda rec: float(rec["created_at"]))[-1]

    def _resume_manifest_records(
        records: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Resume each parked manifest record; return (results, remaining).

        Runs already active count as success (idempotent replay); a failing
        resume keeps its entry in ``remaining`` so the caller can persist it
        for a retry.  Shared by the resume endpoint and the failed-suspend
        cleanup so both apply exactly the same semantics.
        """

        results: list[dict[str, Any]] = []
        remaining: list[dict[str, Any]] = []
        for record in records:
            run_id = record.get("run_id") if isinstance(record, dict) else None
            if not run_id:
                results.append({"run_id": run_id, "ok": False, "error": "manifest entry has no run_id"})
                remaining.append(record)
                continue
            run_id = str(run_id)
            try:
                status = supervisor.status(run_id)
                lifecycle = canonical_lifecycle_status(status.get("status"))
            except Exception as exc:
                results.append({"run_id": run_id, "ok": False, "error": str(exc)})
                remaining.append(record)
                continue
            if lifecycle in ACTIVE_STATUSES:
                _restore_launched_entry(record, run_id)
                results.append({"run_id": run_id, "ok": True, "error": None})
                continue
            try:
                supervisor.resume(run_id, mode="continue")
                _restore_launched_entry(record, run_id)
                results.append({"run_id": run_id, "ok": True, "error": None})
            except (TypeError, ValueError, OSError, RevisionConflict, IdempotencyConflict) as exc:
                results.append({"run_id": run_id, "ok": False, "error": str(exc)})
                remaining.append(record)
        return results, remaining

    def _restore_launched_entry(record: dict[str, Any], run_id: str) -> None:
        """Put a revived run's queue entry back to ``launched``.

        If the launcher reconciled the entry to failed/done while the run was
        parked (the 2026-10-11 defect: live runs invisible to the trio cap and
        shown as failed), the resume is the moment to undo that.  Entries
        still launched, or without a queue id, are left alone.
        """

        if queue_store is None or not isinstance(record, dict):
            return
        queue_id = record.get("queue_id")
        if not queue_id:
            return
        try:
            entry = queue_store.get(str(queue_id))
        except Exception:
            return
        if entry is None or entry.status == "launched":
            return
        # mark_launched() only accepts pending entries; a reconciled entry is
        # failed/done, so set the fields directly and persist through update().
        entry.status = "launched"
        entry.run_id = run_id
        if getattr(entry, "launched_at", None) is None:
            entry.launched_at = time.time()
        try:
            queue_store.update(entry)
        except Exception:  # pragma: no cover - best effort bookkeeping
            return

    @app.get("/api/maintenance")
    def get_maintenance() -> dict[str, Any]:
        """Return every run parked by any suspend manifest, or the empty shape."""

        root = _maintenance_runs_root()
        if root is None:
            return {"runs": []}
        manifests: list[dict[str, Any]] = [read_maintenance_manifest(root)]
        try:
            for path in sorted((root / "queue").glob("maintenance_manifest_*.json")):
                manifests.append(
                    read_maintenance_manifest(root, path.stem.removeprefix("maintenance_manifest_"))
                )
        except OSError:
            pass
        parked: dict[str, dict[str, Any]] = {}
        for data in manifests:
            for item in data.get("runs", []):
                if isinstance(item, dict) and item.get("run_id"):
                    parked[str(item["run_id"])] = item
        return {"runs": list(parked.values())}

    @app.get("/api/maintenance/suspend/{suspend_id}")
    def maintenance_suspend_status(suspend_id: str) -> dict[str, Any]:
        """Per-run status of one suspend until all runs pause or the deadline passes."""

        with _suspend_lock:
            record = _suspend_records.get(suspend_id)
            snapshot = (
                None
                if record is None
                else {
                    "ok": True,
                    "suspend_id": record["id"],
                    "state": record["state"],
                    "reason": record["reason"],
                    "created_at": record["created_at"],
                    "finished_at": record["finished_at"],
                    "grace_seconds": record["grace_seconds"],
                    "deadline_seconds": record["deadline_seconds"],
                    "deadline_at": record["deadline_at"],
                    "runs": sorted(record["runs"].values(), key=lambda item: str(item["run_id"])),
                    "errors": list(record["errors"]),
                    "cleanup_done": record["cleanup_done"],
                    "cleanup": list(record["cleanup"]),
                }
            )
        if snapshot is None:
            raise HTTPException(status_code=404, detail=f"unknown suspend id: {suspend_id}")
        root = _maintenance_runs_root()
        if root is not None:
            snapshot["launch_pause"] = read_maintenance_launch_pause(root)
        return snapshot

    @app.post("/api/maintenance/suspend", status_code=202)
    def maintenance_suspend(request: Request, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
        """Begin an asynchronous suspend; return 202 with the suspend id at once.

        Refused with 409 unless the queue drain is already enabled: suspend is
        the second half of a deploy window, never a standalone kill switch.
        The maintenance launch pause is set synchronously in THIS handler
        before any run is touched, so nothing new launches inside the window.
        Every run pause happens in a background job: stop at the next safe
        checkpoint, wait per run at most the configured grace
        (LH_HARNESS_SUSPEND_RUN_GRACE_SECONDS), and bound the whole job by a
        deadline (LH_HARNESS_SUSPEND_DEADLINE_SECONDS).  Any failure or
        deadline expiry rolls back: exactly the runs THIS suspend paused are
        resumed and the launch pause is cleared — idempotently, never leaving
        a run stopped.  A second suspend while one is open is refused with
        409: windows never overlap, so manifests never merge and one suspend
        can only ever revive its own runs.
        """
        effect_lease_wire.check_effect(request, caller=None, tool="maintenance_suspend")

        if queue_store is None:
            raise HTTPException(status_code=501, detail="maintenance requires a configured runs root")
        if supervisor is None:
            raise HTTPException(status_code=501, detail="suspend requires the standalone Web supervisor")
        root = _maintenance_runs_root()
        if root is None:
            raise HTTPException(status_code=501, detail="maintenance requires a configured runs root")
        reason = body.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise HTTPException(status_code=422, detail="reason must be a string")
        get_drain = getattr(queue_store, "get_drain", None)
        drain: dict[str, Any] = {}
        if get_drain is not None:
            try:
                drain = get_drain() or {}
            except Exception:
                drain = {}
        if not drain.get("enabled"):
            raise HTTPException(
                status_code=409,
                detail="queue drain must be enabled before maintenance suspend",
            )

        started_at = time.time()
        grace_seconds = _suspend_run_grace_seconds()
        deadline_seconds = _suspend_deadline_seconds()
        suspend_id = (
            f"sus-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(started_at))}-{uuid.uuid4().hex[:8]}"
        )

        record: dict[str, Any] = {
            "id": suspend_id,
            "reason": reason,
            "created_at": started_at,
            "state": "running",
            "grace_seconds": grace_seconds,
            "deadline_seconds": deadline_seconds,
            "deadline_at": started_at + deadline_seconds,
            "runs": {},
            "errors": [],
            "cleanup_done": False,
            "cleanup": [],
            "cleanup_claimed": False,
            "finished_at": None,
        }
        # One locked section makes the open-window check, the launch-pause
        # write, and the registration atomic: a refused second suspend never
        # overwrites the open window's flag with its own id, and the
        # background job only starts after the flag is durable.  Launch pause
        # FIRST, synchronously, before any run pause begins, and fail-closed:
        # never register a suspend whose launch gate could not be persisted.
        with _suspend_lock:
            open_ids = [
                rec["id"] for rec in _suspend_records.values() if rec["state"] in _SUSPEND_OPEN_STATES
            ]
            if open_ids:
                # The open window already holds the launch pause; refusing
                # leaves it set (correct) and never drops its bookkeeping.
                raise HTTPException(
                    status_code=409,
                    detail=f"maintenance suspend already in progress: {open_ids[-1]}",
                )
            try:
                set_maintenance_launch_pause(root, reason=reason, suspend_id=suspend_id)
            except OSError as exc:
                raise HTTPException(
                    status_code=500, detail=f"could not set maintenance launch pause: {exc}"
                ) from exc
            _suspend_records[suspend_id] = record

        thread = threading.Thread(
            target=_suspend_job,
            args=(record, root),
            name=f"lh-suspend-{suspend_id}",
            daemon=True,
        )
        thread.start()
        return {
            "ok": True,
            "suspend_id": suspend_id,
            "state": "running",
            "reason": reason,
            "grace_seconds": grace_seconds,
            "deadline_seconds": deadline_seconds,
            "status_url": f"/api/maintenance/suspend/{suspend_id}",
        }

    def _suspend_job(record: dict[str, Any], root: Path) -> None:
        """Background run-pausing job for one suspend (daemon thread).

        Scans for active runs, requests a stop at the next safe checkpoint,
        and waits per run at most the configured grace; the whole job is
        bounded by the deadline.  On success the per-suspend-id manifest is
        the durable record and the launch pause STAYS set for the deploy
        window.  On any failure or deadline expiry the job rolls back:
        resume exactly the runs it paused, clear the launch pause, and keep
        any unresumable run in the manifest for an operator retry.
        """

        suspend_id = str(record["id"])
        grace_seconds = float(record["grace_seconds"])
        deadline_mono = time.monotonic() + float(record["deadline_seconds"])
        launched_by_run: dict[str, str] = {}
        try:
            for entry in queue_store.list():
                if entry.status == "launched" and entry.run_id:
                    launched_by_run[entry.run_id] = entry.queue_id
        except Exception:
            launched_by_run = {}

        paused: list[dict[str, Any]] = []
        paused_ids: set[str] = set()

        def persist(runs_list: list[dict[str, Any]]) -> None:
            """Write the per-suspend manifest with ``runs_list`` as its runs.

            Called the moment a run is asked to stop, not only at the end: the
            launcher's reconciliation guard (``maintenance_manifest_run_ids``)
            reads this file, and on 2026-10-11 (sus-20261011T200603Z-7777c916)
            six launched queue entries were marked failed "run cancelled"
            during the grace window because the manifest only appeared after
            every run had paused.  A run listed here while still "stopping"
            is protected from reconciliation until it is resumed.
            """

            payload = {
                "suspend_id": suspend_id,
                "reason": record["reason"],
                "created_at": record["created_at"],
                "runs": runs_list,
            }
            _atomic_bytes_write(
                maintenance_manifest_path(root, suspend_id),
                json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"),
            )
        pending: dict[str, dict[str, Any]] = {}
        stop_requested_at: dict[str, float] = {}
        failed_run_ids: set[str] = set()
        failed = False

        def note_error(run_id: str | None, message: str) -> None:
            with _suspend_lock:
                record["errors"].append({"run_id": run_id, "error": message})

        def mark_run(manifest_record: dict[str, Any], state: str, detail: str | None) -> None:
            with _suspend_lock:
                record["runs"][str(manifest_record["run_id"])] = {
                    "run_id": manifest_record["run_id"],
                    "queue_id": manifest_record.get("queue_id"),
                    "resume_epoch_before": manifest_record.get("resume_epoch_before"),
                    "state": state,
                    "detail": detail,
                }

        while True:
            if not pending and failed:
                break
            if time.monotonic() >= deadline_mono:
                for run_id in list(pending):
                    manifest_record = pending.pop(run_id)
                    note_error(run_id, "suspend deadline passed before the run reached a safe checkpoint")
                    mark_run(manifest_record, "active", "deadline passed; left running")
                    failed = True
                break
            try:
                run_items = supervisor.list_run_items()
            except Exception as exc:
                note_error(None, f"could not list runs: {exc}")
                failed = True
                break
            discovered = False
            for item in run_items or []:
                run_id = item.get("id") if isinstance(item, dict) else None
                if not run_id:
                    continue
                run_id = str(run_id)
                if run_id in paused_ids or run_id in pending or run_id in failed_run_ids:
                    continue
                try:
                    status = supervisor.status(run_id)
                except Exception as exc:
                    note_error(run_id, f"could not read run status: {exc}")
                    failed_run_ids.add(run_id)
                    failed = True
                    continue
                if canonical_lifecycle_status(status.get("status")) not in ACTIVE_STATUSES:
                    continue
                discovered = True
                try:
                    epoch = resume_epoch(status) or resume_epoch(supervisor.owner(run_id))
                except Exception:
                    epoch = 0
                try:
                    supervisor.stop(run_id)
                except Exception as exc:
                    # The run may have exited between the status read and the
                    # signal; that is benign — suspend only fails when the run
                    # is STILL active afterwards (it escaped its stop).
                    try:
                        after = supervisor.status(run_id)
                    except Exception:
                        after = {}
                    if canonical_lifecycle_status(after.get("status")) in ACTIVE_STATUSES:
                        note_error(run_id, str(exc))
                        failed_run_ids.add(run_id)
                        failed = True
                    continue
                manifest_record = {
                    "run_id": run_id,
                    "queue_id": launched_by_run.get(run_id),
                    "resume_epoch_before": epoch,
                }
                pending[run_id] = manifest_record
                stop_requested_at[run_id] = time.monotonic()
                mark_run(manifest_record, "stopping", None)
                try:
                    persist(paused + list(pending.values()))
                except OSError as exc:
                    note_error(run_id, f"could not persist maintenance manifest early: {exc}")
            for run_id in list(pending):
                try:
                    status = supervisor.status(run_id)
                    lifecycle = canonical_lifecycle_status(status.get("status"))
                except Exception as exc:
                    note_error(run_id, f"could not poll pausing run: {exc}")
                    failed_run_ids.add(run_id)
                    failed = True
                    continue
                if lifecycle in ACTIVE_STATUSES:
                    if time.monotonic() - stop_requested_at[run_id] >= grace_seconds:
                        manifest_record = pending.pop(run_id)
                        note_error(
                            run_id,
                            f"safe-checkpoint grace {grace_seconds:.1f}s exceeded; leaving run active",
                        )
                        mark_run(manifest_record, "active", "grace period exceeded; left running")
                        failed_run_ids.add(run_id)
                        failed = True
                    continue
                manifest_record = pending.pop(run_id)
                paused.append(manifest_record)
                paused_ids.add(run_id)
                mark_run(manifest_record, "paused", None)
            if not pending and not discovered:
                break
            time.sleep(0.2)

        payload = {
            "suspend_id": suspend_id,
            "reason": record["reason"],
            "created_at": record["created_at"],
            "runs": paused,
        }
        try:
            persist(paused)
        except OSError as exc:
            note_error(None, f"could not persist maintenance manifest: {exc}")
            failed = True

        with _suspend_lock:
            record["finished_at"] = time.time()
            record["state"] = "failed" if failed else "suspended"

        if failed:
            _suspend_cleanup(record, root, payload)

    def _suspend_cleanup(record: dict[str, Any], root: Path, payload: dict[str, Any]) -> None:
        """Roll back a failed suspend.

        Resumes exactly the runs THIS suspend paused (its own manifest list —
        nothing else is ever touched), then clears the launch pause.  Safe to
        run twice: the guard flag short-circuits, and a replay would see every
        run already active (counted as resumed).  Runs that refuse to resume
        stay in this suspend's manifest with its id, so an operator can retry
        via POST /api/maintenance/resume with the suspend id.
        """

        with _suspend_lock:
            if record["cleanup_claimed"]:
                return
            # Claim the rollback under the lock (a replay must never resume
            # twice), but do NOT publish cleanup_done yet: the done flag and
            # the cleanup list are one status update below, so a client can
            # never read done=True while the list is still empty.
            record["cleanup_claimed"] = True
        suspend_id = str(record["id"])
        paused = [item for item in payload.get("runs", []) if isinstance(item, dict)]
        results, remaining = _resume_manifest_records(paused)
        with _suspend_lock:
            record["cleanup"] = results
            record["cleanup_done"] = True
            for item in results:
                if item.get("ok") and record["runs"].get(str(item.get("run_id"))):
                    record["runs"][str(item["run_id"])]["state"] = "resumed"
        path = maintenance_manifest_path(root, suspend_id)
        try:
            if remaining:
                _atomic_bytes_write(
                    path,
                    json.dumps({**payload, "runs": remaining}, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                )
            else:
                path.unlink(missing_ok=True)
        except OSError as exc:
            with _suspend_lock:
                record["errors"].append({"run_id": None, "error": f"could not update maintenance manifest during cleanup: {exc}"})
        # Owner-checked under the suspend lock: a newer suspend stamps the
        # flag under the same lock, so this check-and-clear can never race it,
        # and a stale (own-id) flag is the only one ever removed here.
        with _suspend_lock:
            try:
                clear_maintenance_launch_pause(root, if_suspend_id=suspend_id)
            except OSError as exc:
                record["errors"].append({"run_id": None, "error": f"could not clear maintenance launch pause: {exc}"})

    @app.post("/api/maintenance/resume")
    def maintenance_resume(request: Request, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
        """Resume every run parked by one specific suspend id.

        The suspend id comes from the request body, or — when omitted — from
        the one suspend this process currently has open.  Without either, the
        request is refused with 409: consuming whatever manifest file happens
        to exist is the stale-manifest revival path (a 2026-10-08 day-later
        resume revived run 20261008T054411Z_4c9cce84 from an older suspend's
        manifest), and that path is now structurally closed.  Each manifest
        run that reached a terminal status is resumed with mode="continue";
        runs already active count as success, so a repeat resume is a safe
        no-op.  The manifest is deleted only when every run resumed or was
        already active — a failing resume keeps its entry for a retry.  The
        maintenance launch pause is cleared on every accepted call, ending
        the window — but only while the flag still names this suspend, so a
        retry for an older window never tears down a newer suspend's flag.
        The operator drain is a separate flag and untouched.
        """
        effect_lease_wire.check_effect(request, caller=None, tool="maintenance_resume")

        if queue_store is None:
            raise HTTPException(status_code=501, detail="maintenance requires a configured runs root")
        if supervisor is None or bool(getattr(supervisor, "attached_only", False)):
            raise HTTPException(status_code=501, detail="resume requires the standalone Web supervisor")
        root = _maintenance_runs_root()
        if root is None:
            raise HTTPException(status_code=501, detail="maintenance requires a configured runs root")

        sid = body.get("suspend_id")
        if sid is not None and not isinstance(sid, str):
            raise HTTPException(status_code=422, detail="suspend_id must be a string")
        if sid is not None and not _SUSPEND_ID_RE.match(sid):
            raise HTTPException(status_code=422, detail="suspend_id has an invalid form")
        record: dict[str, Any] | None = None
        if sid is None:
            record = _suspend_open_record()
            if record is None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "resume requires a suspend_id: no suspend is open in this "
                        "process, and provenance-free resume of whatever manifest "
                        "exists is refused — stale manifests from older suspends "
                        "must never revive runs"
                    ),
                )
            sid = str(record["id"])
        with _suspend_lock:
            record = _suspend_records.get(sid)
        if record is not None and record["state"] == "running":
            raise HTTPException(
                status_code=409, detail=f"suspend {sid} is still pausing runs"
            )

        manifest = read_maintenance_manifest(root, sid)
        results, remaining = _resume_manifest_records(manifest.get("runs", []))

        path = maintenance_manifest_path(root, sid)
        try:
            if remaining:
                _atomic_bytes_write(
                    path,
                    json.dumps(
                        {**manifest, "runs": remaining}, ensure_ascii=False, sort_keys=True
                    ).encode("utf-8"),
                )
            else:
                path.unlink(missing_ok=True)
        except OSError as exc:
            raise HTTPException(
                status_code=500, detail=f"could not update maintenance manifest: {exc}"
            ) from exc
        try:
            with _suspend_lock:
                clear_maintenance_launch_pause(root, if_suspend_id=sid)
        except OSError as exc:
            raise HTTPException(
                status_code=500, detail=f"could not clear maintenance launch pause: {exc}"
            ) from exc
        if record is not None and not remaining:
            with _suspend_lock:
                record["state"] = "resumed"
        return {"ok": not remaining, "suspend_id": sid, "runs": results}

    @app.get("/api/queue")
    def list_queue(
        request: Request,
        status: str | None = None,
        view: str | None = Query(None),
        limit: int | None = Query(None, ge=1, le=_QUEUE_PAGE_MAX),
        after: str | None = Query(None, max_length=200),
        since: float | None = Query(None),
        name: str | None = Query(None, max_length=200),
        trio: str | None = Query(None, max_length=64),
        groups: str | None = Query(None),
    ) -> dict[str, Any]:
        """List queue entries.

        Default (no new parameters): the legacy ``{entries, groups, counts}`` shape with
        full entries, so existing callers are unchanged.  Opt-in (2026-10-07, the CT110
        leak fix): ``view=summary`` drops the task text (``task_preview`` + ``task_bytes``
        instead) and trims ``skip_reasons``; ``limit``/``after`` page newest-first with a
        ``next_cursor``; ``status`` (comma list), ``since``, ``name`` (substring) and
        ``trio`` filter BEFORE serialising; ``groups=ids`` returns queue ids per status,
        ``groups=0`` omits them.  ``GET /api/queue/{id}`` returns one full entry.
        """
        if queue_store is None:
            raise HTTPException(status_code=501, detail="queue requires a configured runs root")
        _scoped_caller(request, "harness_list_queue")
        entries = queue_store.list()
        # The status set is canonical in queue.py; a "blocked" entry (the PC
        # queue's fifth state) is surfaced as its own group, not a failure.
        valid_statuses = {"pending", "launched", "done", "failed", "blocked"}
        wanted: set[str] | None = None
        if status is not None:
            wanted = {s.strip() for s in status.split(",") if s.strip()}
            bad = wanted - valid_statuses
            if not wanted or bad:
                raise HTTPException(status_code=422, detail=f"status must be one of: {', '.join(sorted(valid_statuses))}")
        if view not in (None, "full", "summary"):
            raise HTTPException(status_code=422, detail="view must be 'full' or 'summary'")
        if groups not in (None, "1", "full", "ids", "0", "none"):
            raise HTTPException(status_code=422, detail="groups must be one of: full, ids, 0")
        new_api = any(v is not None for v in (view, limit, after, since, name, trio, groups))

        filtered = [item for item in entries if wanted is None or item.status in wanted]
        if not new_api:
            legacy_groups: dict[str, list[dict[str, Any]]] = {s: [] for s in ("pending", "launched", "done", "failed", "blocked")}
            for item in entries:
                legacy_groups[item.status].append(item.to_dict())
            return {
                "entries": [item.to_dict() for item in filtered],
                "groups": legacy_groups,
                "counts": queue_store.counts(),
            }

        if since is not None:
            filtered = [item for item in filtered if float(item.updated_at or item.created_at or 0) >= since]
        if name:
            needle = name.lower()
            filtered = [item for item in filtered if needle in (item.name or "").lower()]
        if trio:
            filtered = [item for item in filtered if (item.trio or "") == trio]
        # Newest first, stable on queue_id; the cursor is "<created_at>,<queue_id>".
        filtered.sort(key=lambda item: (float(item.created_at or 0), item.queue_id), reverse=True)
        if after:
            try:
                cursor_ts_raw, cursor_id = after.split(",", 1)
                cursor_key = (float(cursor_ts_raw), cursor_id)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="after must be '<created_at>,<queue_id>'") from exc
            filtered = [item for item in filtered if (float(item.created_at or 0), item.queue_id) < cursor_key]
        page_size = limit or _QUEUE_PAGE_DEFAULT
        page = filtered[:page_size]
        next_cursor = None
        if len(filtered) > page_size and page:
            last = page[-1]
            next_cursor = f"{float(last.created_at or 0)!r},{last.queue_id}"
        summary = view == "summary"
        result: dict[str, Any] = {
            "entries": [_queue_entry_summary(item) if summary else item.to_dict() for item in page],
            "counts": queue_store.counts(),
            "total": len(filtered),
            "next_cursor": next_cursor,
            "view": "summary" if summary else "full",
        }
        if groups in ("1", "full"):
            full_groups: dict[str, list[dict[str, Any]]] = {s: [] for s in ("pending", "launched", "done", "failed", "blocked")}
            for item in entries:
                full_groups[item.status].append(_queue_entry_summary(item) if summary else item.to_dict())
            result["groups"] = full_groups
        elif groups == "ids":
            id_groups: dict[str, list[str]] = {s: [] for s in ("pending", "launched", "done", "failed", "blocked")}
            for item in entries:
                id_groups[item.status].append(item.queue_id)
            result["groups"] = id_groups
        return result

    @app.get("/api/queue/stats")
    def queue_stats() -> dict[str, Any]:
        """Deterministic fleet-window numbers, computed at the source (2026-10-11).

        One small payload the fleet window can stamp verbatim instead of
        re-deriving counts from independently-synced mirror tables:
          * ``counts``     — queue entries per status (the same ``counts()`` the
                              list route reports, read in the same request)
          * ``by_trio``    — non-terminal entries per trio, so the UI chips and
                              the enqueue-time feedback share one source
          * ``runs``       — live run counts (``running`` / ``waiting_approval`` /
                              ``starting``) from the cheap registry scan
          * ``reconciliation`` — ``queue_launched - runs_running``: the drift the
                              window used to hide behind two different counters.
                              Zero is healthy; non-zero names real drift (a run
                              created outside the queue, or a mirror lag).
          * ``computed_at`` — epoch seconds at the source; consumers show
                              freshness from this stamp, never from their own
                              poll time.
        """
        if queue_store is None:
            raise HTTPException(status_code=501, detail="queue requires a configured runs root")
        entries = queue_store.list()
        counts: dict[str, int] = {s: 0 for s in ("pending", "launched", "done", "failed", "blocked")}
        by_trio: dict[str, dict[str, int]] = {}
        for entry in entries:
            counts[entry.status] = counts.get(entry.status, 0) + 1
            if entry.status in ("pending", "launched"):
                trio = entry.trio or "unassigned"
                bucket = by_trio.setdefault(trio, {"pending": 0, "launched": 0})
                bucket[entry.status] += 1
        runs_running = 0
        runs_waiting = 0
        runs_starting = 0
        try:
            for item in registry.run_items_cheap():
                status = str(item.get("status") or "")
                if status == "running" or status == "in_progress":
                    runs_running += 1
                elif status == "waiting_approval":
                    runs_waiting += 1
                elif status in ("starting", "queued", "launching"):
                    runs_starting += 1
        except Exception:
            pass  # a registry hiccup must not take the queue numbers down
        return {
            "counts": counts,
            "by_trio": by_trio,
            "runs": {
                "running": runs_running,
                "waiting_approval": runs_waiting,
                "starting": runs_starting,
            },
            "reconciliation": {
                "queue_launched_minus_runs_running": counts.get("launched", 0) - runs_running,
            },
            "computed_at": time.time(),
        }

    @app.delete("/api/queue/{queue_id}")
    def delete_queue_entry(queue_id: str, request: Request) -> dict[str, Any]:
        if queue_store is None:
            raise HTTPException(status_code=501, detail="queue requires a configured runs root")
        caller = _scoped_caller(request, "harness_list_queue")
        entry = queue_store.get(queue_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="queue entry not found")
        if entry.status != "pending":
            raise HTTPException(status_code=409, detail=f"cannot delete entry with status {entry.status}")
        if caller is not None:
            # Task 174: chat-agent may only delete entries it created; the
            # overseer/operator manage the whole queue.  Scoping OFF keeps the
            # pre-174 delete rule (pending-only, bearer-gated).
            spec = caller_specs.get(caller)
            if not may_delete_entry(caller, spec, entry):
                raise HTTPException(
                    status_code=403,
                    detail=f"caller '{caller}' may not delete entry '{queue_id}' created by '{entry.requested_by}'",
                )
        removed = queue_store.delete(queue_id)
        if removed is None:
            raise HTTPException(status_code=404, detail="queue entry not found")
        return {"ok": True, "queue_id": queue_id, "status": "deleted"}

    @app.get("/api/mcp/fleet/tools")
    def mcp_fleet_tools() -> dict[str, Any]:
        # With scoping ON the manifest must not advertise caller fields the
        # dispatcher strips before a tool ever sees them (task 174 merged with
        # task 233's additionalProperties=false: advertised-but-rejected
        # fields break schema-conformant clients).  Scoping OFF keeps the
        # plain manifest.  One source of truth for both transports (the /mcp
        # tools/list uses the same helper), and the scoping-OFF branch must
        # request the plain manifest explicitly -- the bare default of
        # tools_manifest() is the scoped hint.
        manifest = _tools_manifest_for_scoping()
        return {"ok": True, "gateway_alias": "lhharness", "tools": manifest}

    def _invoke_fleet_tool(tool_name: str, arguments: dict[str, Any], request: Request) -> dict[str, Any]:
        """Run one fleet MCP tool.

        Single dispatch path shared by the REST bridge (``POST
        /api/mcp/fleet/{tool_name}``) and the MCP streamable-HTTP endpoint
        (``POST /mcp`` tools/call), so both transports behave identically.
        """
        return _dispatch_mcp_tool(
            tool_name,
            arguments,
            queue_store=queue_store,
            registry=registry,
            supervisor=supervisor,
            auth_token=token,
            request_token=normalize_request_token(request.headers.get("authorization")),
            # Task 174: per-caller scoping rides the same single dispatch path;
            # the verified-caller stamp and the [callers] table apply to both
            # transports.  ``None`` (no [callers] configured) dispatches
            # without identity enforcement, matching the REST routes.
            caller_configs=caller_specs,
            overseer_root=str(overseer_root) if overseer_root is not None else None,
            ask_runtime=ask_runtime,
            # Effect-lease gate (default OFF): when set on ``app.state`` and
            # the flag is ON, every MCP mutating tool goes through the lease
            # check using the same wire module the REST routes use.
            lease_gate=getattr(request.app.state, "effect_gate", None),
        )

    @app.post("/api/mcp/fleet/{tool_name}")
    def mcp_fleet_invoke(
        tool_name: str,
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
    ) -> dict[str, Any]:
        result = _invoke_fleet_tool(tool_name, body.get("arguments", {}), request)
        status = result.get("code", 200)
        if status == 401:
            return JSONResponse(result, status_code=401, headers={"WWW-Authenticate": "Bearer"})
        if status == 429:
            # MCP is not a native HTTP transport, but REST-style callers still
            # expect a Retry-After on the 429 envelope; gateways strip unknown
            # fields unless they are in the standard response.
            return JSONResponse(
                result,
                status_code=429,
                headers={"Retry-After": str(result.get("retry_after", 60))},
            )
        if status == 404:
            return JSONResponse(result, status_code=404)
        if status >= 400:
            return JSONResponse(result, status_code=status)
        return result

    @app.post("/mcp")
    @app.post("/mcp/")
    async def mcp_streamable_http(request: Request) -> Response:
        """MCP streamable-HTTP (JSON-RPC 2.0) endpoint over the fleet tools.

        Shares ``tools_manifest()`` and the fleet dispatch path with the REST
        bridge above; see ``webapi.mcp_jsonrpc`` for the protocol layer.
        """
        raw = await request.body()
        message = mcp_protocol.parse_message(raw)
        if mcp_protocol.is_error_envelope(message):
            return JSONResponse(message, status_code=400)

        def call_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            return _invoke_fleet_tool(tool_name, arguments, request)

        status, payload = mcp_protocol.handle_message(
            message,
            list_tools=_tools_manifest_for_scoping,
            call_tool=call_tool,
        )
        if payload is None:
            return Response(status_code=status)
        return JSONResponse(payload, status_code=status)

    @app.post("/api/queue/{queue_id}/priority")
    def update_queue_priority(queue_id: str, request: Request, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
        if queue_store is None:
            raise HTTPException(status_code=501, detail="queue requires a configured runs root")
        priority = body.get("priority")
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise HTTPException(status_code=422, detail="priority must be an integer")
        effect_lease_wire.check_effect(request, caller=None, tool="queue_priority")
        entry = queue_store.get(queue_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="queue entry not found")
        if entry.status != "pending":
            raise HTTPException(status_code=409, detail=f"cannot update priority for status {entry.status}")
        updated = queue_store.set_priority(queue_id, priority)
        if updated is None:
            raise HTTPException(status_code=404, detail="queue entry not found")
        return {"ok": True, "queue_id": queue_id, "priority": updated.priority}

    @app.get("/api/queue/config")
    def queue_config_endpoint() -> dict[str, Any]:
        if queue_store is None:
            return default_queue_config()
        effective = default_queue_config()
        try:
            from ..config import load_run_defaults, PROJECT_CONFIG_PATH
            project = load_run_defaults(PROJECT_CONFIG_PATH)
            project_queue = project.get("queue")
            if isinstance(project_queue, dict):
                effective = queue_config_from_config(project)
        except Exception:
            pass
        # Hot reload (LHH-QUEUE-HOTRELOAD): once the settings store is seeded it,
        # not config.toml, decides trios and per-trio caps. This endpoint is what
        # the overseer, the fleet page and operators read back, so it must show
        # what the launcher will actually enforce. On 2026-10-12 a runtime change
        # of zai_max 5 -> 4 was live in the launcher while this still said 5.
        if launcher is not None:
            try:
                launcher._refresh_queue_config()
                live = launcher._config if isinstance(launcher._config, dict) else {}
                if isinstance(live.get("trios"), dict):
                    effective["trios"] = {
                        name: dict(spec) for name, spec in live["trios"].items() if isinstance(spec, dict)
                    }
                if isinstance(live.get("capacity"), dict):
                    effective["capacity"] = {**effective.get("capacity", {}), **live["capacity"]}
                effective["source"] = "settings_store" if launcher._settings_store is not None else "config_file"
            except Exception:  # noqa: BLE001 - reporting must never break on the store
                pass
        return effective

    @app.get("/api/queue/shadow")
    def queue_shadow_events(since: str | None = None) -> dict[str, Any]:
        """Shadow (observe-mode) decisions over a fleet window (task 173).

        One record per would-launch / would-skip decision, read from the
        durable shadow log (``runs_root/queue/shadow.jsonl`` plus its daily
        rotations).  ``since`` accepts epoch seconds or an ISO-8601 timestamp
        and filters on the record ``ts``.

        Only the file-backed store carries the shadow log.  A store without
        ``read_shadow_records`` (``PgQueueStore`` under ``[queue] backend =
        "postgres"``) gets an explicit 501 naming the store — never an
        AttributeError/500 (task 220).
        """

        if queue_store is None:
            raise HTTPException(status_code=501, detail="queue requires a configured runs root")
        since_ts: float | None = None
        if since is not None and since.strip():
            raw = since.strip()
            try:
                since_ts = float(raw)
            except ValueError:
                try:
                    from datetime import datetime, timezone

                    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    since_ts = parsed.timestamp()
                except ValueError as exc:
                    raise HTTPException(
                        status_code=422,
                        detail="since must be epoch seconds or an ISO-8601 timestamp",
                    ) from exc
        if not hasattr(queue_store, "read_shadow_records"):
            raise HTTPException(
                status_code=501,
                detail=(
                    "shadow records are not available for the "
                    f"{type(queue_store).__name__} queue store"
                ),
            )
        records = queue_store.read_shadow_records(since=since_ts)
        return {"ok": True, "count": len(records), "events": records}

    @app.get("/api/queue/duplicate-work")
    def duplicate_work() -> dict[str, Any]:
        """The READ-ONLY duplicate-work view (task easybutt0n-17).

        Lists the claims held by MORE THAN ONE live run: the YouTrack ticket
        a run recorded in its ``work_origin`` block (or, for work that
        recorded no ticket, the branch it continues) that two live runs claim
        at the same time.  An empty list means no live run claims the same
        piece of work -- the normal case, and the case the view must stay
        quiet about.

        READ-ONLY BY CONSTRUCTION: this route reads the queue and the run
        rows and returns what it finds.  It writes nothing, creates no
        store, refuses nothing, and gates nothing -- the ``work_origin``
        block is a record of where work came from, never a decision about
        whether it may run.  The Harness queue stays the only execution
        store and YouTrack the only ticket store.

        Declared BEFORE ``GET /api/queue/{queue_id}`` so the literal path
        segment "duplicate-work" is never read as a queue id.
        """

        if queue_store is None:
            raise HTTPException(status_code=501, detail="queue requires a configured runs root")
        entries = queue_store.list()
        runs = _live_run_rows(runs_root)
        groups = find_duplicate_work(runs, entries=entries)
        return {
            "ok": True,
            "duplicates": groups,
            "count": len(groups),
        }

    @app.get("/api/queue/{queue_id}")
    def get_queue_entry(queue_id: str, request: Request) -> dict[str, Any]:
        """One full queue entry (task text included) for callers paging with view=summary."""
        if queue_store is None:
            raise HTTPException(status_code=501, detail="queue requires a configured runs root")
        _scoped_caller(request, "harness_list_queue")
        if not re.fullmatch(r"q-[0-9a-f]{6,64}", queue_id or ""):
            raise HTTPException(status_code=404, detail="queue entry not found")
        entry = queue_store.get(queue_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="queue entry not found")
        return entry.to_dict()

    @app.get("/api/fleet/contentions")
    def fleet_contentions() -> dict[str, Any]:
        if runs_root is None:
            raise HTTPException(status_code=501, detail="fleet contentions require a configured runs root")
        path = Path(runs_root) / "queue" / "contention.json"
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            return {"ok": True, "available": False, "contentions": []}
        except Exception:
            pass
        return {"ok": True, "available": False, "contentions": []}

    @app.get("/api/runs")
    def runs(
        fields: str | None = Query(default=None),
        status: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """List runs.  Default projection is unchanged and full; opt-in to cheap.

        Query parameters:
            fields=summary  - omit large per-run fields (``task``, ``task_summary``,
                              provenance blob, etc.) and return only ``id``,
                              ``status``, ``workspace``, ``updated_at`` and
                              ``round``, plus, for terminal runs only,
                              ``outcome``, ``abort_reason`` and
                              ``failure_reason`` (ASCII, <=200 chars; see
                              ``lh_harness.run_outcome``).
            status=x,y,z    - comma-list filter; only runs whose lifecycle status is
                              exactly one of the given values are returned.

        The cheap path is O(runs) with only small bounded reads per run and no
        deep boundary validation, report/owner re-reads, or per-row state
        construction.  Status values are read from durable ``status.json``/owner
        records.  They can therefore be stale by the configured cache window
        (currently 5 seconds) when the supervisor is not actively refreshing
        the run.  This is acceptable for gate detection, which only needs a
        recent snapshot, not a live process poll.  Existing callers that pass no
        parameters receive the same full projection they always have.
        """

        summary_mode = bool(fields and fields.strip().lower() == "summary")
        status_filter: set[str] | None = None
        if status:
            status_filter = {s.strip() for s in status.split(",") if s.strip()}

        if summary_mode:
            # Cheap path: avoid per-run boundary validation and state_for churn.
            items = registry.run_items_cheap()
            if status_filter:
                items = [item for item in items if str(item.get("status") or "") in status_filter]
            result = [_build_summary_projection(item) for item in items]
            # LHH-GATE-OWNER-NOTE: one bounded per-row approval tail read for
            # waiting_approval rows so the runs list badge has its data. The
            # read is small (a single file, tail-first scan, early break on
            # first pending record).
            for row in result:
                _attach_pending_decision(row, runs_root=registry.runs_root)
            return {"runs": result}

        result: list[dict[str, Any]] = []
        contentions = _load_contentions(runs_root)
        items = [
            item for item in registry.run_items()
            if not status_filter or str(item.get("status") or "") in status_filter
        ]
        for summary in _project_run_summaries(registry, items):
            result.append(_annotate_contention(summary, contentions))
        return {"runs": result}

    def _project_run_summaries(
        registry_value: StateRegistry, items: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Project listing rows into full summaries, reusing unchanged ones.

        Only rows whose per-run stamp moved (or that have no cached summary) pay
        the ``state_for`` + ``build_run_summary`` cost; unchanged rows reuse the
        summary built for an identical stamp tuple.  The returned dicts are
        copies, so contention annotation cannot mutate a cached summary.
        """

        holder = _summary_cache_for(registry_value.runs_root)
        if holder is None:
            return [
                build_run_summary(
                    item, state=registry_value.state_for(str(item.get("id") or ""))
                )
                for item in items
            ]
        summaries: list[dict[str, Any]] = []
        live_ids = {str(item.get("id") or "") for item in items}
        with holder.lock:
            recomputed: dict[str, _SummaryEntry] = {}
            for item in items:
                run_id = str(item.get("id") or "")
                log_dir = Path(str(item.get("log_dir") or ""))
                run_dir = log_dir.parent
                stamp = (
                    _run_summary_stamp(run_dir, log_dir)
                    if run_id and run_dir.name
                    else None
                )
                if stamp is not None:
                    cached = recomputed.get(run_id) or holder.entries.get(run_id)
                    if cached is not None and cached.stamp == stamp:
                        summaries.append(dict(cached.summary))
                        continue
                state = registry_value.state_for(run_id)
                summary = build_run_summary(item, state=state)
                if stamp is not None:
                    recomputed[run_id] = _SummaryEntry(stamp=stamp, summary=summary)
                summaries.append(dict(summary))
            holder.entries.update(recomputed)
            holder.prune(live_ids)
        return summaries

    def _load_contentions(runs_root_value: Any) -> list[dict[str, Any]]:
        if runs_root_value is None:
            return []
        path = Path(runs_root_value) / "queue" / "contention.json"
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("contentions"), list):
                return data["contentions"]
        except Exception:
            pass
        return []

    def _annotate_contention(
        summary: dict[str, Any], contentions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        run_id = summary.get("id")
        matches = [
            group for group in contentions
            if any(member.get("run_id") == run_id for member in group.get("members", []))
        ]
        if not matches:
            return summary
        annotated = dict(summary)
        annotated["contention"] = {
            "contention_id": matches[0]["contention_id"],
            "severity": matches[0]["severity"],
            "peers": [
                {
                    "run_id": member.get("run_id"),
                    "workspace": member.get("workspace"),
                    "branch": member.get("branch"),
                }
                for member in matches[0].get("members", [])
                if member.get("run_id") != run_id
            ],
        }
        return annotated

    @app.post("/api/runs")
    def create_run(request: Request, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
        _run_control_caller(request)
        if supervisor is None or bool(getattr(supervisor, "attached_only", False)):
            raise HTTPException(status_code=501, detail="run creation requires the standalone Web supervisor")
        try:
            task = _body_text(body.get("task", body.get("instructions", "")), field="task", required=True)
            agent = _body_text(body.get("agent", "codex"), field="agent", required=True, max_chars=64)
            model = _body_text(body.get("model"), field="model", max_chars=256) or None
            reasoning_effort = _body_text(
                body.get("reasoning_effort"), field="reasoning_effort", max_chars=64
            ) or None
            role_configs = body.get("roles")
            workspace = _body_text(body.get("workspace"), field="workspace", max_chars=4096) or None
            run_id_value = _body_text(body.get("run_id"), field="run_id", max_chars=128) or None
            max_rounds = _body_positive_int(
                body.get("max_rounds"),
                field="max_rounds",
                default=DEFAULT_MAX_ROUNDS,
            )
            prompt_language = _body_text(
                body.get("prompt_language", "en"),
                field="prompt_language",
                required=True,
                max_chars=2,
            )
            if prompt_language not in {"en", "zh"}:
                raise ValueError("prompt_language must be en or zh")
            # easybutt0n-440 (PR 286 review, B1/B2): the profile value is read
            # RAW (never stripped here) and a blank is NOT turned into unset:
            # the ONE parser in ``create_run`` decides -- a padded name, a
            # blank, or a non-string is refused with the reason.  Only a
            # missing field or JSON null is unset -- and that distinction is
            # made HERE, on the body itself, before ``_body_text`` (which
            # spells both as ``""``) can collapse it: ``{"mcp_profile": null}``
            # and an absent key are unset exactly as before (``or None`` on
            # base), ``{"mcp_profile": ""}`` is a written blank the parser
            # refuses.
            if "mcp_profile" not in body or body.get("mcp_profile") is None:
                mcp_profile = None
            else:
                mcp_profile = _body_text(body.get("mcp_profile"), field="mcp_profile", max_chars=64, strip=False)
            youtrack_issue_id = _body_text(body.get("youtrack_issue_id"), field="youtrack_issue_id", max_chars=64) or None
            # easybutt0n-493: the direct create takes the option like the
            # queue does; a request that asks must never get a run that does not.
            on_lost_executor = validate_on_lost_executor(body.get("on_lost_executor"))
            # Workspace branch guard: identical semantics to the queue
            # Launcher's launch path (task 195 / task 200).  A non-default
            # checked-out branch must not be used as-is; the run gets a base
            # cut fresh from origin's default, and another task's
            # uncommitted/unpushed work is never destroyed.  A refused base
            # fails loudly as 409 before any run row is created.
            try:
                base, guarded_workspace = resolve_run_base(
                    workspace,
                    run_label=uuid.uuid4().hex[:8],
                    base_root=getattr(supervisor, "workspace_root", None),
                    probe_open_pr=probe_open_pr,
                )
            except WorkspaceBaseError as exc:
                raise HTTPException(status_code=409, detail=f"workspace base refused: {exc}") from exc
            # Workspace preflight (easybutt0n-17): the same named refusal the
            # queue Launcher makes (launcher.py, ``require_git_checkout``).
            # The direct create path used to resolve a base and hand the plain
            # directory straight to ``supervisor.create_run``, so a run was
            # ACCEPTED and STARTED onto a workspace that the queue path had
            # already refused (``workspace_not_a_repo``) -- two answers to the
            # same question, depending only on which door the caller used.
            # The guard's OWN resolution already classified the workspace
            # (``base.mode == "not-a-repo"``), so this reads that mode; no
            # second ``.git`` probe, no second implementation.  A workspace
            # that does not exist yet is NOT this refusal (the worker creates
            # it), and ``base is None`` (no explicit workspace) is not either.
            # Like the branch-base refusal above, this fails loudly as 409
            # BEFORE any run row is created and before any process is spawned.
            not_a_repo = require_git_checkout(base, guarded_workspace)
            if not_a_repo is not None:
                raise HTTPException(status_code=409, detail=not_a_repo) from None
            created = supervisor.create_run(
                task=task,
                agent=agent,
                model=model,
                role_configs=role_configs,
                workspace=guarded_workspace,
                max_rounds=max_rounds,
                prompt_language=prompt_language,
                run_id=run_id_value,
                reasoning_effort=reasoning_effort,
                mcp_profile=mcp_profile,
                youtrack_issue_id=youtrack_issue_id,
                on_lost_executor=on_lost_executor,
                idempotency_key=_bounded_command_id(request.headers.get("Idempotency-Key")),
            )
            if base is not None:
                run_id = str(created.get("id") or "")
                if run_id:
                    _emit_run_created_event(supervisor, run_id, base, guarded_workspace)
        except IdempotencyConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (TypeError, ValueError, OSError) as exc:
            detail = str(exc)
            if isinstance(exc, ValueError) and "reserved by another launch" in detail:
                raise HTTPException(status_code=409, detail=detail) from exc
            raise HTTPException(status_code=400, detail=detail) from exc
        if isinstance(created.get("owner"), dict):
            created = _public_created(created)
        return {"ok": True, "run": created}

    # Registered BEFORE the ``/api/runs/{run_id}/...`` routes so "latest" is
    # never parsed as a run id.  Both routes stay cheap by design: durable
    # status.json items plus one bounded tail read per run, never a snapshot
    # build.  The standard /api bearer middleware guards them unchanged.
    @app.get("/api/runs/latest")
    def runs_latest() -> dict[str, Any]:
        """Latest event for every ACTIVE-status run (overseer liveness).

        Lets an overseer tell a quiet run from a dead one without building
        per-run snapshots or hand-setting time limits (task fc-H1a).
        """

        now = time.time()
        queue_map = _queue_run_map(queue_store, queue_config.get("default_time_limit_minutes"))
        rows: list[dict[str, Any]] = []
        for item in registry.run_items_cheap():
            if not is_active_status(item.get("status")):
                continue
            row = _latest_projection(registry, item, queue_map, now)
            if row is not None:
                rows.append(row)
        return {"now": now, "runs": rows}

    @app.get("/api/runs/{run_id}/latest")
    def run_latest(run_id: str) -> dict[str, Any]:
        """Latest event for one run; 404 for an unknown run."""

        _state_or_404(registry, run_id)
        item = next(
            (entry for entry in registry.run_items_cheap() if str(entry.get("id") or "") == run_id),
            None,
        )
        if item is None:
            item = {"id": run_id, "status": ""}
            if registry.supervisor is not None:
                try:
                    item["status"] = registry.supervisor.status(run_id).get("status") or ""
                except Exception:
                    pass
        row = _latest_projection(
            registry,
            item,
            _queue_run_map(queue_store, queue_config.get("default_time_limit_minutes")),
            time.time(),
        )
        if row is None:
            raise HTTPException(status_code=404, detail="run not found")
        return row

    def _snapshot_response(
        request: Request,
        state: DashboardState,
        run_id: str,
        *,
        summary_only: bool,
    ) -> Response:
        snapshot = _cached_snapshot_for(state, run_id)
        etag = _snapshot_etag(snapshot)
        if_none_match = request.headers.get("if-none-match")
        # Fast equality without hashing twice on the 304 path.
        if if_none_match and if_none_match == etag:
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, max-age=2"})
        if summary_only:
            body = _summary_from_full(snapshot)
        else:
            body = snapshot
        content = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
        # gzip the payload ourselves when the client accepts it and the
        # response is large enough to benefit.  Starlette's GZipMiddleware
        # would otherwise handle it, but explicit control lets us keep the
        # 304 path cheap and only compress full snapshots.
        accepts_gzip = "gzip" in (request.headers.get("accept-encoding") or "").lower()
        if accepts_gzip and len(content) > 256:
            compressed = gzip.compress(content, compresslevel=5)
            return Response(
                content=compressed,
                media_type="application/json",
                headers={
                    "Content-Encoding": "gzip",
                    "ETag": etag,
                    "Cache-Control": "private, max-age=2",
                    "Vary": "Accept-Encoding",
                },
            )
        return Response(
            content=content,
            media_type="application/json",
            headers={
                "ETag": etag,
                "Cache-Control": "private, max-age=2",
                "Vary": "Accept-Encoding",
            },
        )

    @app.get("/api/runs/{run_id}/snapshot")
    def snapshot(
        run_id: str,
        request: Request,
        fields: str | None = Query(None),
    ) -> Response:
        state_for_run = _state_or_404(registry, run_id)
        summary_only = fields == "summary"
        return _snapshot_response(request, state_for_run, run_id, summary_only=summary_only)

    @app.get("/api/runs/{run_id}/events")
    def events(
        run_id: str,
        after: str | None = None,
        limit: int = Query(500, ge=1, le=5000),
    ) -> dict[str, Any]:
        after = _bounded_cursor(after)
        state_for_run = _state_or_404(registry, run_id)
        tailer = _event_tailer(state_for_run, run_id)
        items = tailer.read(limit=limit, after=after)
        return {
            "run_id": run_id,
            "events": [item.to_dict() for item in items],
            "last_event_id": items[-1].event_id if items else after,
            "cursor_gap": tailer.last_cursor_gap,
            "resync_required": tailer.last_resync_required,
            "diagnostics": {"warnings": tailer.last_warnings},
        }

    @app.websocket("/api/runs/{run_id}/stream")
    async def stream(
        websocket: WebSocket,
        run_id: str,
        replay: int = Query(100, ge=0, le=5000),
        after: str | None = None,
    ) -> None:
        after = _bounded_cursor(after)

        async def refuse(code: int, reason: str) -> None:
            # A close before accept() reaches a browser as a failed handshake:
            # it sees 1006, cannot tell "bad token" from a network blip, and
            # reconnects forever.  Accept first so the code is delivered.
            await websocket.accept()
            await websocket.close(code=code, reason=reason)

        origin = websocket.headers.get("origin")
        host = websocket.headers.get("host", "")
        if _is_loopback_host(bind_host) and not _host_header_allowed(host, bind_host):
            await refuse(4403, "host is not allowed")
            return
        authenticated, selected_subprotocol = _websocket_auth(websocket, token)
        if not authenticated:
            await refuse(4401, "invalid or missing bearer token")
            return
        if not _origin_allowed(origin, host, origins):
            await refuse(4403, "origin is not allowed")
            return
        # Everything below reads the run from disk.  Keep it off the event
        # loop: one slow snapshot here used to stall every other request.
        state_for_run = await asyncio.to_thread(registry.state_for, run_id)
        if state_for_run is None:
            await refuse(4404, "run not found")
            return
        await websocket.accept(subprotocol=selected_subprotocol)
        initial_snapshot = await asyncio.to_thread(_cached_snapshot_for, state_for_run, run_id)
        await websocket.send_json({"kind": "snapshot", "data": initial_snapshot})
        last_projection_signature = _stream_projection_signature(initial_snapshot)
        tailer = _event_tailer(state_for_run, run_id)
        cursor = after
        initial = await asyncio.to_thread(tailer.read, limit=max(1, replay), after=after) if replay else []
        if tailer.last_resync_required:
            await websocket.send_json({
                "kind": "resync_required",
                "cursor": after,
                "diagnostics": {"warnings": tailer.last_warnings},
            })
            # A gap invalidates deltas.  Start the live cursor at the current
            # tail so subsequent frames are contiguous after the snapshot.
            current_tail = await asyncio.to_thread(tailer.read, limit=1)
            cursor = current_tail[-1].event_id if current_tail else None
            initial = []
        if not replay and after is None:
            existing = await asyncio.to_thread(tailer.read, limit=5000)
            cursor = existing[-1].event_id if existing else None
        for item in initial:
            await websocket.send_json({"kind": "event", "data": item.to_dict()})
            cursor = item.event_id
        idle_ticks = 0
        try:
            while True:
                fresh = await asyncio.to_thread(tailer.read, limit=5000, after=cursor)
                if tailer.last_resync_required:
                    await websocket.send_json({
                        "kind": "resync_required",
                        "cursor": cursor,
                        "diagnostics": {"warnings": tailer.last_warnings},
                    })
                    # The requested cursor is absent, so last_last_event_id is
                    # that same missing value.  Move to the retained tail after
                    # sending a fresh snapshot; otherwise every poll repeats
                    # the same gap forever and no future event can be emitted.
                    current_tail = await asyncio.to_thread(tailer.read, limit=1)
                    cursor = current_tail[-1].event_id if current_tail else None
                    await websocket.send_json({
                        "kind": "snapshot",
                        "data": await asyncio.to_thread(_cached_snapshot_for, state_for_run, run_id),
                    })
                    fresh = []
                if fresh:
                    idle_ticks = 0
                    for item in fresh:
                        await websocket.send_json({"kind": "event", "data": item.to_dict()})
                        cursor = item.event_id
                    # Round files, approvals, and active-role state change beside
                    # the event log. Refresh the projection after each batch so
                    # clients do not need to independently poll every file.
                    updated_snapshot = await asyncio.to_thread(_cached_snapshot_for, state_for_run, run_id)
                    await websocket.send_json({"kind": "snapshot", "data": updated_snapshot})
                    last_projection_signature = _stream_projection_signature(updated_snapshot)
                else:
                    idle_ticks += 1
                    # Lifecycle and operator commands live outside the role
                    # event log. Poll their projection once per second in both
                    # supervised and attached (`lh-harness run`) modes.
                    if idle_ticks % 4 == 0:
                        updated_snapshot = await asyncio.to_thread(_cached_snapshot_for, state_for_run, run_id)
                        projection_signature = _stream_projection_signature(updated_snapshot)
                        if projection_signature != last_projection_signature:
                            await websocket.send_json({"kind": "snapshot", "data": updated_snapshot})
                            last_projection_signature = projection_signature
                    if idle_ticks >= 40:
                        await websocket.send_json({"kind": "heartbeat"})
                        idle_ticks = 0
                # Observe client/server close frames instead of only finding
                # out on the next heartbeat send. Otherwise idle WebSocket
                # loops can hold Uvicorn's graceful Ctrl-C shutdown open for
                # up to ten seconds (or indefinitely with reconnecting tabs).
                try:
                    message = await asyncio.wait_for(websocket.receive(), timeout=0.25)
                    if message.get("type") == "websocket.disconnect":
                        return
                except asyncio.TimeoutError:
                    pass
        except (WebSocketDisconnect, asyncio.CancelledError):
            return

    @app.get("/api/runs/{run_id}/rounds/{round_index}/artifacts")
    def artifacts(run_id: str, round_index: int) -> dict[str, Any]:
        state_for_run = _state_or_404(registry, run_id)
        return {
            "run_id": run_id,
            "round_index": round_index,
            "artifacts": state_for_run.list_round_artifacts(round_index),
        }

    @app.get("/api/runs/{run_id}/rounds/{round_index}/artifacts/{name}", response_class=PlainTextResponse)
    def artifact(run_id: str, round_index: int, name: str) -> PlainTextResponse:
        state_for_run = _state_or_404(registry, run_id)
        target = state_for_run.resolve_round_artifact(round_index, name)
        if target is None:
            raise HTTPException(status_code=404, detail="artifact not found")
        size = state_for_run.round_artifact_size(round_index, name)
        if size is None:
            raise HTTPException(status_code=404, detail="artifact not found")
        max_bytes = _max_artifact_bytes()
        if size > max_bytes:
            raise HTTPException(status_code=413, detail="artifact is too large")
        content = state_for_run.read_round_artifact(round_index, name)
        if content is None:
            raise HTTPException(status_code=413 if size >= max_bytes else 404, detail="artifact changed during read")
        return PlainTextResponse(
            content,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )

    @app.get("/api/runs/{run_id}/rounds/{round_index}/artifacts/{name}/raw")
    def raw_artifact(run_id: str, round_index: int, name: str) -> Response:
        artifact_state = _state_or_404(registry, run_id)
        target = artifact_state.resolve_round_artifact(round_index, name)
        if target is None:
            raise HTTPException(status_code=404, detail="artifact not found")
        size = artifact_state.round_artifact_size(round_index, name)
        if size is None:
            raise HTTPException(status_code=404, detail="artifact not found") from None
        max_bytes = _max_artifact_bytes()
        if size > max_bytes:
            raise HTTPException(status_code=413, detail="artifact is too large")
        content = artifact_state.read_round_artifact_bytes(round_index, name)
        if content is None:
            # Never hand a path to FileResponse after a separate stat: the
            # worker can replace/grow the file during that window.
            raise HTTPException(status_code=413 if size >= max_bytes else 404, detail="artifact changed during read")
        suffix = target.suffix.lower()
        # Never let an agent-produced document execute in the dashboard
        # origin.  Only explicitly allow-listed raster formats are rendered
        # inline for screenshot/evidence previews; PDFs, SVG/SVGZ, XHTML,
        # scripts and all unknown binary formats are downloads.
        media_type = _INLINE_RASTER_TYPES.get(suffix)
        if media_type is not None:
            disposition = "inline"
            content_security_policy = "default-src 'none'"
        else:
            disposition = "attachment"
            media_type = "text/plain" if suffix in _TEXT_ARTIFACT_SUFFIXES else "application/octet-stream"
            content_security_policy = "default-src 'none'; sandbox"
        return Response(
            content=content,
            media_type=media_type,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": content_security_policy,
                "Content-Disposition": _artifact_content_disposition(disposition, name),
            },
        )

    @app.post("/api/runs/{run_id}/rounds/{round_index}/artifact-chunks")
    async def artifact_chunk(run_id: str, round_index: int, request: Request) -> dict[str, Any]:
        """Receive one chunk of a chunked (gzip+base64) artifact/transcript upload.

        The fleet reporter emits these envelopes for run files over the inline
        artifact cap, one POST per chunk.  Chunks are spooled to disk as they
        arrive and assembled incrementally on completion; the web process never
        holds a whole transcript in memory (the middleware already bounds this
        body to ``_MAX_CONTROL_BODY_BYTES`` and each chunk inflates under
        ``_MAX_CHUNK_INFLATE_BYTES``).  The configured hard cap
        (``LH_HARNESS_MAX_TRANSCRIPT_BYTES``) is enforced before any write.
        """
        effect_lease_wire.check_effect(request, caller=None, tool="artifact_chunk")
        state_for_run = _state_or_404(registry, run_id)
        envelope = await request.json()
        if round_index < 0 or round_index > 999_999:
            raise HTTPException(status_code=400, detail="round index out of range")
        return _store_upload_chunk(
            state_for_run.log_dir, round_index, envelope, hard_cap=_max_transcript_bytes()
        )

    @app.get("/api/runs/{run_id}/rounds/{round_index}/trajectory/{role}")
    def trajectory(run_id: str, round_index: int, role: str) -> dict[str, Any]:
        trajectory_state = _state_or_404(registry, run_id)
        result = trajectory_state.read_trajectory(round_index, role)
        if result is None:
            raise HTTPException(status_code=404, detail="trajectory not found")
        # Normalized trajectories use OSWorld-style screenshot_file references
        # rather than multi-megabyte data URLs. Resolve only artifacts that pass
        # the same no-follow boundary checks as the raw artifact endpoint.
        for step in result.get("steps", []):
            if not isinstance(step, dict):
                continue
            names = step.get("screenshot_files")
            if not isinstance(names, list):
                single = step.get("screenshot_file")
                names = [single] if isinstance(single, str) else []
            safe_names = [
                name
                for name in names
                if isinstance(name, str)
                and trajectory_state.resolve_round_artifact(round_index, name) is not None
            ]
            if safe_names:
                step["images"] = [
                    f"/api/runs/{quote(run_id, safe='')}/rounds/{round_index}/artifacts/{quote(name, safe='')}/raw"
                    for name in safe_names
                ]
                step["has_image"] = True
        return result

    @app.post("/api/runs/{run_id}/instructions")
    def instructions(
        run_id: str,
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
    ) -> dict[str, Any]:
        effect_lease_wire.check_effect(request, caller=None, tool="send_instructions")
        state_for_run = _state_or_404(registry, run_id)
        if supervisor is not None and not supervisor.can_control(run_id):
            raise HTTPException(status_code=409, detail="run is not accepting instructions")
        text = _body_text(body.get("instructions", body.get("text", "")), field="instructions", required=True, max_chars=50_000)
        expected_revision_int = _strict_optional_revision(body.get("expected_revision"))
        try:
            accepted = state_for_run.add_injection(
                text,
                command_id=_bounded_command_id(request.headers.get("Idempotency-Key")),
                expected_revision=expected_revision_int,
            )
        except (RevisionConflict, CommandConflict) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not accepted:
            raise HTTPException(status_code=409, detail="run is not accepting instructions")
        # Operator interactions change operator_messages and possibly approvals,
        # so the next REST/WS snapshot must not reuse a stale cache.
        snapshot_cache.invalidate(run_id)
        # Form-like feedback (2026-10-11): tell the client WHEN the message will
        # be consumed. Injections ride the control bus and are read by the
        # worker at the next role/round boundary — the active role never pauses
        # mid-episode (the fleet window used to clear the composer with zero
        # feedback, so operators sent the same message repeatedly).
        try:
            snap = _snapshot_for(registry, state_for_run, run_id)
        except Exception:
            snap = {}
        active_role = None
        if isinstance(snap, dict):
            active_role = snap.get("active_role")
        return {
            "ok": True,
            "status": "accepted",
            "idempotency_key": _bounded_command_id(request.headers.get("Idempotency-Key")),
            "revision": state_for_run.control_bus.revision(),
            "delivery": {
                "consumed_at": "next_stage_boundary",
                "active_role": active_role,
                "note": (
                    "operator messages are read by the worker at the next role/round "
                    "boundary; the active role does not pause mid-episode"
                ),
            },
        }

    @app.post("/api/runs/{run_id}/approvals/{approval_id}/resolve")
    def resolve_approval(
        run_id: str,
        approval_id: str,
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
    ) -> dict[str, Any]:
        # Task 174: gate resolution follows the harness_resolve_gate allowlist
        # entry -- the single bearer is no longer sufficient (a leaked bearer
        # must not be able to resolve gates, migration doc 3.4).
        _scoped_caller(request, RESOLVE_TOOL, run_id=run_id)
        state_for_run = _state_or_404(registry, run_id)
        if supervisor is not None and not supervisor.can_control(run_id):
            raise HTTPException(status_code=409, detail="run is not accepting approvals")
        expected_revision_int = _strict_optional_revision(body.get("expected_revision"))
        user_input = _body_text(body.get("user_input", body.get("instructions", "")), field="user_input", max_chars=50_000)
        # Fleet/chat gateways cannot safely carry non-ASCII bytes in tool args,
        # so the resolve gate enforces ASCII-only operator input.  One exception:
        # an answer this very approval offered.  The harness wrote that text, and
        # refusing it leaves a zh run stuck at its own buttons (easybutt0n-493).
        offered = {
            str(answer).strip()
            for item in (state_for_run.list_approvals() if user_input else [])
            if item.get("approval_id") == approval_id
            for answer in (item.get("answers") or [])
        }
        if user_input and user_input.strip() not in offered:
            try:
                user_input.encode("ascii")
            except UnicodeEncodeError:
                raise HTTPException(status_code=422, detail="user_input must be ASCII-only") from None
        try:
            ok = state_for_run.resolve_approval(
                approval_id,
                action=_body_text(body.get("action", body.get("decision", "continue")), field="action", required=True, max_chars=128),
                reason=_body_text(body.get("reason", body.get("note", "")), field="reason", max_chars=10_000),
                user_input=user_input,
                extra_rounds=_optional_extra_rounds(body.get("extra_rounds")),
                command_id=_bounded_command_id(request.headers.get("Idempotency-Key")),
                expected_revision=expected_revision_int,
            )
        except (RevisionConflict, CommandConflict) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not ok:
            raise HTTPException(status_code=409, detail="approval is missing, resolved, or read-only")
        snapshot_cache.invalidate(run_id)
        return {
            "ok": True,
            "approval_id": approval_id,
            "status": "accepted",
            "idempotency_key": _bounded_command_id(request.headers.get("Idempotency-Key")),
            "revision": state_for_run.control_bus.revision(),
        }

    @app.post("/api/runs/{run_id}/approvals/{approval_id}/annotate")
    def annotate_gate_approval(
        run_id: str,
        approval_id: str,
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
    ) -> dict[str, Any]:
        # LHH-GATE-OWNER-NOTE: set or update the gate's decision-maker
        # badge (``owner``) and free-form description (``owner_note``)
        # WITHOUT resolving the gate.  This route lives on its own MCP-tool
        # allowlist (``harness_annotate_run_gate``) so a caller may be
        # granted the ability to label pending gates without being granted
        # the ability to decide them.  The pre-check below keeps the
        # "resolved gate is read-only on the writer surface" rule: once the
        # decision is in, the badge is frozen, which is why we answer 409
        # even if the storage layer is happy to persist the row for the
        # historical record.
        caller = _scoped_caller(request, ANNOTATE_TOOL, run_id=run_id)
        state_for_run = _state_or_404(registry, run_id)
        if supervisor is not None and not supervisor.can_control(run_id):
            raise HTTPException(status_code=409, detail="run is not accepting approvals")

        existing = state_for_run.get_approval(approval_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="approval not found")
        if existing.status == "resolved":
            raise HTTPException(status_code=409, detail="approval is already resolved")

        owner_raw = body.get("owner")
        note_raw = body.get("owner_note")
        if owner_raw is None and note_raw is None:
            raise HTTPException(
                status_code=422,
                detail="at least one of 'owner' or 'owner_note' is required",
            )
        if owner_raw is not None and not isinstance(owner_raw, str):
            raise HTTPException(status_code=422, detail="owner must be a string")
        if note_raw is not None and not isinstance(note_raw, str):
            raise HTTPException(status_code=422, detail="owner_note must be a string")

        actor = caller or "overseer1"
        snapshot = state_for_run.annotate_gate(
            approval_id,
            owner=owner_raw,
            owner_note=note_raw,
            actor=actor,
        )
        if snapshot is None:
            # _refresh_approval_from_disk raced the in-memory store: the
            # approval disappeared between the pre-check above and the
            # annotate call.  Surface that as 404 so callers can retry.
            raise HTTPException(status_code=404, detail="approval not found")
        snapshot_cache.invalidate(run_id)
        return {
            "ok": True,
            "approval_id": approval_id,
            "status": "accepted",
            "owner": snapshot.get("owner"),
            "owner_note": snapshot.get("owner_note", ""),
            "owner_set_by": snapshot.get("owner_set_by", ""),
            "owner_set_at": snapshot.get("owner_set_at"),
        }

    @app.post("/api/runs/{run_id}/abort")
    def abort(run_id: str, request: Request) -> dict[str, Any]:
        _run_control_caller(request)
        _state_or_404(registry, run_id)
        if supervisor is None:
            raise HTTPException(status_code=501, detail="abort requires the standalone Web supervisor")
        try:
            return {"ok": True, **supervisor.abort(run_id)}
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/stop")
    def stop(run_id: str, request: Request) -> dict[str, Any]:
        _run_control_caller(request)
        _state_or_404(registry, run_id)
        if supervisor is None:
            raise HTTPException(status_code=501, detail="stop requires the standalone Web supervisor")
        try:
            return {"ok": True, **supervisor.stop(run_id)}
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/time_limit")
    def set_time_limit(
        run_id: str,
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
    ) -> dict[str, Any]:
        """Set or clear the wall-clock limit of the queue entry behind a run (fc-H2).

        Body ``{"minutes": int 1..1440 | null, "rationale": str (>= 10 chars)}``;
        ``null`` clears the per-entry limit. 404 when no queue entry launched
        this run. The launcher enforces the new value on its next pass.
        """

        _run_control_caller(request)
        if queue_store is None:
            raise HTTPException(status_code=501, detail="time limits require a configured queue")
        if "minutes" not in body:
            raise HTTPException(status_code=422, detail="minutes is required (an integer or null)")
        try:
            minutes = validate_time_limit_minutes(body.get("minutes"))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        rationale = body.get("rationale")
        if not isinstance(rationale, str) or len(rationale.strip()) < 10:
            raise HTTPException(status_code=422, detail="rationale is required (at least 10 characters)")
        rationale = rationale.strip()[:1000]
        matches = [entry for entry in queue_store.list() if entry.run_id == run_id]
        if not matches:
            raise HTTPException(status_code=404, detail="run has no queue entry")
        entry = max(matches, key=lambda item: float(item.launched_at or 0.0))
        previous = entry.time_limit_minutes
        entry.time_limit_minutes = minutes
        updated = queue_store.update(entry)
        try:
            role_dir = registry.supervisor._run_logs_dir(run_id) / "role_orchestration" if registry.supervisor is not None else None
        except Exception:
            role_dir = None
        if role_dir is not None and role_dir.is_dir():
            _append_jsonl(
                role_dir / "events.jsonl",
                {
                    "schema_version": 2,
                    "event_id": f"{run_id}:time-limit-{time.time():.6f}",
                    "type": "run.time_limit_set",
                    "ts": time.time(),
                    "run_id": run_id,
                    "payload": {
                        "queue_id": updated.queue_id,
                        "minutes": minutes,
                        "previous_minutes": previous,
                        "rationale": rationale,
                    },
                },
            )
        link = _queue_run_map(queue_store, queue_config.get("default_time_limit_minutes")).get(run_id) or {}
        return {
            "ok": True,
            "run_id": run_id,
            "queue_id": updated.queue_id,
            "time_limit_minutes": updated.time_limit_minutes,
            "previous_minutes": previous,
            "time_limit": _time_limit_view(link, time.time()),
        }

    @app.post("/api/runs/{run_id}/resume")
    def resume(
        run_id: str,
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
    ) -> dict[str, Any]:
        _run_control_caller(request)
        _state_or_404(registry, run_id)
        if supervisor is None or bool(getattr(supervisor, "attached_only", False)):
            raise HTTPException(status_code=501, detail="resume requires the standalone Web supervisor")
        mode = _body_text(body.get("mode", "continue"), field="mode", max_chars=16) or "continue"
        if mode not in {"continue", "retry"}:
            raise HTTPException(status_code=422, detail="mode must be continue or retry")
        # Cancelled runs may only be resumed after the operator explicitly
        # acknowledges the cancellation reason.  The acknowledgement is supplied as
        # a short operator note so it can be recorded in the run history.
        cancel_reason_ack = _body_text(
            body.get("cancelReasonAck") or body.get("cancel_reason_ack"),
            field="cancelReasonAck",
            max_chars=10_000,
        )
        try:
            run_status = canonical_lifecycle_status(supervisor.status(run_id).get("status"))
            if run_status == "cancelled":
                if not cancel_reason_ack:
                    raise HTTPException(
                        status_code=409,
                        detail="cancelled run requires a cancelReasonAck note to resume",
                    )
                try:
                    bus = supervisor._bus(run_id)
                    bus.append(
                        "resume",
                        {
                            "mode": mode,
                            "cancel_reason_ack": cancel_reason_ack,
                            "acknowledged_at": time.time(),
                        },
                        created_by="web",
                        command_id="resume-cancel-ack",
                    )
                except Exception:
                    pass
            # easybutt0n-440 (PR 286 review, B-2): a run whose owner record
            # carries no mcp_profile (a pre-PR record) consults, on resume, the
            # queue entry it came from -- the entry this API owns.  The entry's
            # profile (its trio's, by the launcher's own per-role precedence)
            # is used for BOTH the reservation and the worker argv, never the
            # default; an entry naming a nonexistent profile is refused with
            # the reason (the ValueError below -> 409).  A record that carries
            # a profile never reaches this hook.  The hook itself is installed
            # once in ``create_app`` (next to the Launcher), so it is in place
            # here and on the maintenance resume alike.
            created = supervisor.resume(
                run_id,
                mode=mode,
                extra_rounds=_optional_extra_rounds(body.get("extra_rounds")),
                idempotency_key=_bounded_command_id(request.headers.get("Idempotency-Key")),
            )
            if isinstance(created.get("owner"), dict):
                created = _public_created(created)
            return {"ok": True, "run": created}
        except IdempotencyConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (TypeError, ValueError, OSError, RevisionConflict) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/status")
    def run_status(run_id: str, request: Request) -> dict[str, Any]:
        # Task 174: the REST twin of harness_run_status follows the tool
        # allowlist (chat-agent's third queue tool).
        _scoped_caller(request, "harness_run_status", run_id=run_id)
        _state_or_404(registry, run_id)
        if supervisor is None:
            return {"run_id": run_id, "status": "attached", "managed": False}
        managed_status = supervisor.status(run_id)
        return {
            "run_id": run_id,
            "managed": managed_status.get("managed") is not False,
            **managed_status,
            "owner": _public_owner(supervisor.owner(run_id)),
        }

    @app.get("/api/runs/{run_id}/commands/{command_id}")
    def command_receipt(run_id: str, command_id: str) -> dict[str, Any]:
        _state_or_404(registry, run_id)
        if supervisor is None:
            raise HTTPException(status_code=404, detail="command receipts are available for supervised runs")
        receipt = supervisor.command_receipt(run_id, command_id)
        if receipt is None:
            raise HTTPException(status_code=404, detail="command receipt not found")
        return receipt

    # Compress JSON API responses when the client accepts gzip.  The snapshot
    # route handles compression explicitly for large payloads; this covers the
    # rest of the API (events, runs list, queue).
    app.add_middleware(GZipMiddleware, minimum_size=512, compresslevel=5)

    # Embedded settings store: admin settings screen and key restriction view
    # (/api/admin/*). Admins only; secret values are never returned.
    from ..config import PROJECT_CONFIG_PATH as _SETTINGS_PROJECT_CONFIG
    from .settings_routes import register_settings_routes

    register_settings_routes(
        app,
        token=token,
        bearer_matches=_bearer_matches,
        settings_runtime=settings_runtime,
        caller_specs=caller_specs,
        ask_runtime=ask_runtime,
        project_config_path=_runs_root_config_path(runs_root) or _SETTINGS_PROJECT_CONFIG,
    )

    if _STATIC_DIR.is_dir():
        # Starlette's FileResponse delegates MIME detection to Python.  A
        # Windows registry entry can incorrectly map JavaScript to text/plain,
        # which browsers reject for module scripts when nosniff is enabled.
        for suffix, media_type in _DASHBOARD_MIME_TYPES.items():
            mimetypes.add_type(media_type, suffix)
        index_html = _STATIC_DIR / "index.html"

        # Run deep links (/runs/<id>, /runs/<id>/gates/<approvalId>, built by hydra's
        # get_run_deep_link) are Workbench pages: serve the app shell, which opens the
        # run named in the path.  Registered before the static mount so it wins.
        @app.get("/runs/{run_id}", include_in_schema=False)
        @app.get("/runs/{run_id}/{rest:path}", include_in_schema=False)
        def _run_page(run_id: str, rest: str = "") -> FileResponse:
            return FileResponse(index_html, media_type="text/html")

        # The admin screens (/admin, /admin/keys, /admin/audit) are app pages too.
        @app.get("/admin", include_in_schema=False)
        @app.get("/admin/{rest:path}", include_in_schema=False)
        def _admin_page(rest: str = "") -> FileResponse:
            return FileResponse(index_html, media_type="text/html")

        app.mount("/", StaticFiles(directory=str(_STATIC_DIR), html=True), name="dashboard-static")
    return app


def run_web_server(
    *,
    runs_root: str | Path | None = None,
    log_dir: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8799,
    workspace_root: str | Path | None = None,
    auth_token: str | None = None,
    allowed_origins: set[str] | list[str] | tuple[str, ...] | None = None,
) -> int:
    """Run the optional control API in the foreground."""

    import uvicorn

    from ..safe_subprocess import seal_process_environment

    token = _configured_token(auth_token)
    if not _is_loopback_host(host) and not token:
        raise ValueError(
            "refusing to expose the Web control API beyond localhost without "
            "LH_HARNESS_WEB_TOKEN (or --auth-token)"
        )
    # Task A3d review H-B / M-A: the bearer and the caller HMAC secrets move
    # from os.environ into memory (no child process inherits them) and the
    # service becomes non-dumpable (a same-uid worker cannot read
    # /proc/<pid>/environ or ptrace it). Unconditional, every start.
    moved = seal_process_environment()
    if moved:
        logger.info("moved %d secret variable(s) out of the environment: %s", len(moved), ", ".join(moved))

    # LHH-WEB-LEAK-FIX c3 (ticket easybutt0n-17): opt-in live memory
    # measurement.  When the operator sets ``LH_HARNESS_MEM_DEBUG=1`` the
    # web process starts ``tracemalloc`` with 25 frames of traceback depth
    # so the ``/api/debug/memory`` family can report what is growing.  With
    # the flag unset this is a complete no-op and the process pays nothing.
    if memory_debug.maybe_start_tracemalloc():
        logger.info(
            "memory debug enabled: tracemalloc started with %d frames",
            memory_debug.TRACEMALLOC_FRAMES,
        )

    run_id = Path(log_dir).expanduser().resolve().parent.name if log_dir else None
    effective_root = None if log_dir else runs_root
    supervisor = RunSupervisor(effective_root, workspace_root=workspace_root) if effective_root else None
    app = create_app(
        log_dir=log_dir,
        runs_root=effective_root,
        run_id=run_id,
        workspace_root=workspace_root,
        supervisor=supervisor,
        auth_token=token,
        allowed_origins=allowed_origins,
        bind_host=host,
        bind_port=port,
    )
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


class WebServerHandle:
    """Handle for an in-process API used by ``lh-harness run --dashboard``."""

    def __init__(self, server: Any, thread: threading.Thread, state: DashboardState, *, host: str) -> None:
        self._server = server
        self._thread = thread
        self.state = state
        self.host = host

    @property
    def port(self) -> int:
        configured = int(self._server.config.port)
        if configured:
            return configured
        for server in getattr(self._server, "servers", []) or []:
            sockets = getattr(server, "sockets", None) or []
            if sockets:
                return int(sockets[0].getsockname()[1])
        return configured

    @property
    def url(self) -> str:
        display_host = "127.0.0.1" if self.host in {"0.0.0.0", "::"} else self.host
        if ":" in display_host and not display_host.startswith("["):
            display_host = f"[{display_host}]"
        return f"http://{display_host}:{self.port}/"

    def shutdown(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            self._server.force_exit = True
            self._thread.join(timeout=1)

    def serve_forever_blocking(self) -> None:
        try:
            self._thread.join()
        except KeyboardInterrupt:
            self.shutdown()


def start_web_server(
    *,
    state: DashboardState | None = None,
    log_dir: str | Path | None = None,
    runs_root: str | Path | None = None,
    run_id: str | None = None,
    task: str = "",
    control_enabled: bool = False,
    workspace_root: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8799,
    supervisor: RunSupervisor | None = None,
    auth_token: str | None = None,
    allowed_origins: set[str] | list[str] | tuple[str, ...] | None = None,
) -> WebServerHandle:
    """Start the FastAPI server in a daemon thread and return its shared state."""

    import uvicorn

    token = _configured_token(auth_token)
    if not _is_loopback_host(host) and not token:
        raise ValueError(
            "refusing to expose the Web control API beyond localhost without "
            "LH_HARNESS_WEB_TOKEN (or --auth-token)"
        )

    dashboard_state = state or DashboardState(
        log_dir,
        task=task,
        runs_root=runs_root,
        control_enabled=control_enabled,
    )
    app = create_app(
        state=dashboard_state,
        runs_root=runs_root,
        run_id=run_id,
        workspace_root=workspace_root,
        supervisor=supervisor,
        auth_token=token,
        allowed_origins=allowed_origins,
        bind_host=host,
    )
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="lh-harness-web", daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    if not server.started:
        server.should_exit = True
        thread.join(timeout=1)
        raise RuntimeError("Web API server did not start")
    return WebServerHandle(server, thread, dashboard_state, host=host)
