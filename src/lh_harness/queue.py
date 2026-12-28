"""Service-side task queue for fleet-triggered long-horizon runs.

Queue entries live as atomic JSON files under the configured runs root at
``queue/<queue_id>.json`` so they survive API restarts and remain visible to
any client with the bearer token.  The launcher (slice 2) evaluates capacity
from config and promotes the highest-priority eligible entry through the
same code path as ``POST /api/runs``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import socket
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any

from .supervisor.control_bus import _atomic_bytes_write
from .types import DEFAULT_MAX_ROUNDS, MAX_ROUNDS, ON_LOST_EXECUTOR_CHOICES

logger = logging.getLogger(__name__)

try:  # Imported lazily so PgQueueStore is optional for the file store.
    from .pg_queue import PgQueueStore  # noqa: F401
except Exception:  # pragma: no cover - driver or schema missing
    PgQueueStore = None  # type: ignore[assignment]

_QUEUE_DIR = "queue"
# easybutt0n-176: the enqueue lock file lives NEXT TO the entries and is named
# so no reader can mistake it for an entry (``list`` takes only ``*.json``).
_ENQUEUE_LOCK_FILE = ".enqueue.lock"
_ENQUEUE_LOCK_TIMEOUT_SECONDS = 10.0
_MAX_QUEUE_ID_CHARS = 128
_MAX_QUEUE_TASK_CHARS = 100_000
_MAX_QUEUE_REASON_CHARS = 4_000
_MAX_QUEUE_DEDUP_CHARS = 256
# ``blocked`` is the PC queue's fifth state: an entry is parked while it waits on
# something outside the launcher (a missing dependency, a gate, a resource). It
# is a non-terminal state -- a blocked entry is still parked work, so its dedup
# key stays "in use" and a fresh enqueue with the same key does not fork a second
# entry. It resumes through ``blocked`` -> ``pending`` (record_unblock) or
# ``blocked`` -> ``launched`` (mark_launched).
_VALID_STATUS = frozenset({"pending", "launched", "done", "failed", "blocked"})
# Non-terminal entries are still waiting to be, or being, launched, or parked. A
# dedup key is considered "in use" only while its entry is in one of these states;
# once an entry reaches a terminal state (``done``/``failed``) the key is free for
# a fresh (retry) entry.
_NON_TERMINAL_STATUS = frozenset({"pending", "launched", "blocked"})
# Trios every config carries (a missing one gets a safe fallback spec) and
# trios that exist only when the config defines them (glm, zai, zaiq).
_REQUIRED_TRIOS = frozenset({"kimi", "qwen"})
_OPTIONAL_TRIOS = frozenset({"glm", "zai", "zaiq", "minimax", "mm31f"})
# The hardcoded set: what every install knows without reading the store.
# The effective valid set (see ``valid_trios``) is this union the enabled
# ``queue_trio`` rows of the settings store.
_VALID_TRIOS = _REQUIRED_TRIOS | _OPTIONAL_TRIOS

# LHH-TRIOS-FROM-SETTINGS-DB: a trio defined only in the settings store
# (``queue_trio``) is accepted at enqueue.  The read is cached for a short
# window so a burst of enqueues does not hit the store once per entry, and a
# store that cannot be read falls back to the hardcoded set instead of
# refusing the enqueue.
_TRIO_SET_CACHE_TTL_SECONDS = 30.0
_trio_set_cache: frozenset[str] | None = None
_trio_set_cache_at = 0.0
_trio_set_cache_lock = Lock()

# The requester identity block (task 300).  A JSON object on the entry body
# (key "requester", stored on QueueEntry as a plain dict) that mechanically
# records who asked for a task and how to reach them for updates.
_REQUESTER_KINDS = frozenset({"user", "ai", "service"})
_REQUESTER_MAX_NAME_CHARS = 128
_REQUESTER_MAX_HOST_CHARS = 128
_REQUESTER_MAX_ADDRESS_CHARS = 128
_REQUESTER_MAX_CWD_CHARS = 4096
_REQUESTER_MAX_AGENT_CHARS = 64
_REQUESTER_AGENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_REQUESTER_MAX_SESSION_ID_CHARS = 128
_REQUESTER_MAX_SESSION_REF_CHARS = 64
_REQUESTER_MAX_NOTIFY_CHARS = 512

# The work-origin block (task easybutt0n-17).  A JSON object on the entry body
# (key "work_origin", stored on QueueEntry as a plain dict) that mechanically
# records WHERE the work came from: a YouTrack ticket, a goal-board item, or
# an operations chore.  It is RECORD-ONLY: the block is stored, copied to the
# run and projected into the summaries, but nothing reads it to decide whether
# work may start.  The Harness queue stays the only execution store and
# YouTrack the only ticket store; this block is a pointer, never a second
# copy of the work and never an authorization.
#
# ``kind`` is the discriminant: "ticket" (the work is a YouTrack issue),
# "goal" (the work is a goal-board item) or "ops" (operational chores with no
# ticket and no goal).  ``ticket`` names the YouTrack id, ``goal_ref`` names
# the goal id.  Both are strings or null; neither is required, so an "ops"
# chore may carry neither.
_WORK_ORIGIN_KINDS = frozenset({"ticket", "goal", "ops"})
_WORK_ORIGIN_MAX_TICKET_CHARS = 128
_WORK_ORIGIN_MAX_GOAL_REF_CHARS = 128


_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _looks_like_hex(value: str) -> bool:
    """True when ``value`` is a plausible opaque hex/UUID token.

    Used only to decide whether a caller-supplied ``session_ref`` can be
    shortened to its first six hex chars.  A strict ``[0-9a-fA-F]+`` scan is
    enough: it accepts the UUID form ``8f14...`` and rejects names that carry
    any non-hex character, so a "user" named "Sven" never collapses.  A canonical
    UUID (``8-4-4-4-12`` hex groups) is accepted even though the group dashes are
    not hex chars, so a Claude Code / Codex session id derives a ref.
    """
    if bool(value):
        if _UUID_RE.match(value):
            return True
        return all(char in "0123456789abcdefABCDEF" for char in value)
    return False

# Body keys accepted by _normalize_request (task 233).  Anything else is
# rejected with the offending key names in the message instead of being
# dropped silently.  ``task_file`` and ``roles`` are alternative input keys
# for ``task`` and ``trio`` respectively -- the ``roles`` alias applies to
# the STRING form only; an object form carries per-role configuration
# (LHH-QUEUE-HOTRELOAD R6), and ``model`` is a per-task model override.
KNOWN_REQUEST_KEYS = frozenset(
    {
        "name",
        "task",
        "task_file",
        "workspace",
        "max_rounds",
        "trio",
        "roles",
        "model",
        "priority",
        "branch",
        "continue_branch",
        "base_check",
        "requested_by",
        "dedup_key",
        "requester",
        "time_limit_minutes",
        "gtm_manager",
        "work_origin",
        "on_finish",
        "result_files",
        "on_lost_executor",
    }
)

# Per-task wall-clock limit (task fc-H2): minutes from launch after which the
# launcher stops the run.  Optional; ``None`` means no limit.
TIME_LIMIT_MIN_MINUTES = 1
TIME_LIMIT_MAX_MINUTES = 1440

# The go-to-market manager (GTM-MANAGER-G1-a, 2026-10-22): the overseer that
# owns the task.  Exactly two values -- the two overseers that are active at
# the same time.  A task created by anyone else (codex, continuity1-op,
# Paxton's own sessions, CFO1 ...) belongs to ``overseer1`` until it is
# reassigned, so the default is that manager, never "nobody".
GTM_MANAGERS = frozenset({"overseer1", "overseer1-op"})
DEFAULT_GTM_MANAGER = "overseer1"


def validate_work_origin(value: Any) -> dict[str, Any] | None:
    """The optional, record-only ``work_origin`` block.

    ``None`` (the field was not supplied) means "this work has no recorded
    origin" and is what a legacy entry carries.  A supplied block is an
    object with exactly three keys:

    ``kind``      "ticket" | "goal" | "ops" -- required, and anything else
                  is refused with an ``UnknownQueueFieldError`` -> the
                  enqueue path's 400 mapping, the same one an unknown body
                  key gets.  The message names the three valid kinds so a
                  caller can fix the body without guessing.
    ``ticket``    the YouTrack issue id, a string or null.
    ``goal_ref``  the goal-board item id, a string or null.

    Unknown keys inside the block are refused the same way an unknown body
    key is: with the offending names, so a caller never has a typo silently
    dropped.  The refusal keeps the same spirit as the body-level
    unknown-field rejection (task 233).

    This function is shared by the enqueue body of both stores
    (``_normalize_request``), so the file store and the Postgres store accept
    and refuse exactly the same blocks.

    RECORD-ONLY: the returned block is stored and projected, never enforced.
    Nothing in the launcher, the gate, or the queue state machine reads it.
    """

    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, dict):
        raise UnknownQueueFieldError("work_origin must be an object")

    unknown = sorted(set(value) - {"kind", "ticket", "goal_ref"})
    if unknown:
        raise UnknownQueueFieldError(
            "unknown field(s): " + ", ".join(unknown)
        )

    if "kind" not in value:
        raise UnknownQueueFieldError("work_origin.kind is required")
    kind = value["kind"]
    if isinstance(kind, bool) or not isinstance(kind, str) or kind.strip() not in _WORK_ORIGIN_KINDS:
        # An invalid kind is the same class of client error as an unknown
        # field -- a value outside the accepted set -- so it is refused with
        # the same 400 that names the offending field, not with the 422 the
        # free-form validation errors use.  The message names the three
        # valid kinds so the caller can fix the body without guessing.
        raise UnknownQueueFieldError(
            "work_origin.kind must be one of: " + ", ".join(sorted(_WORK_ORIGIN_KINDS))
        )
    kind = kind.strip()

    # ``ticket`` and ``goal_ref`` are both optional strings; a null stays null
    # (an "ops" chore names neither a ticket nor a goal).  A non-string,
    # non-null value is refused rather than coerced.
    ticket = _bounded(
        value.get("ticket"),
        field="work_origin.ticket",
        max_chars=_WORK_ORIGIN_MAX_TICKET_CHARS,
    ) or None
    goal_ref = _bounded(
        value.get("goal_ref"),
        field="work_origin.goal_ref",
        max_chars=_WORK_ORIGIN_MAX_GOAL_REF_CHARS,
    ) or None

    return {"kind": kind, "ticket": ticket, "goal_ref": goal_ref}


def validate_gtm_manager(value: Any) -> str:
    """The task's manager: ``overseer1`` or ``overseer1-op``.

    ``None`` (the field was not supplied) means the default manager.  Any
    other value raises ``ValueError`` so the enqueue path's existing 422
    mapping refuses it -- an unknown manager is never stored, and the message
    names the two valid ones.

    Shared by the enqueue body of both stores (``_normalize_request``), so the
    file store and the Postgres store accept and refuse exactly the same
    values.
    """

    if value is None:
        return DEFAULT_GTM_MANAGER
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            "gtm_manager must be one of: " + ", ".join(sorted(GTM_MANAGERS))
        )
    text = value.strip()
    if text not in GTM_MANAGERS:
        raise ValueError(
            "gtm_manager must be one of: " + ", ".join(sorted(GTM_MANAGERS))
        )
    return text


def validate_time_limit_minutes(value: Any) -> int | None:
    """``None`` or an int in 1..1440; anything else raises ValueError.

    Shared by the enqueue body, ``[queue] default_time_limit_minutes`` and
    ``POST /api/runs/{run_id}/time_limit``.
    """

    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"time_limit_minutes must be an integer between {TIME_LIMIT_MIN_MINUTES} "
            f"and {TIME_LIMIT_MAX_MINUTES} (or null)"
        )
    if not TIME_LIMIT_MIN_MINUTES <= value <= TIME_LIMIT_MAX_MINUTES:
        raise ValueError(
            f"time_limit_minutes must be between {TIME_LIMIT_MIN_MINUTES} and "
            f"{TIME_LIMIT_MAX_MINUTES}"
        )
    return value


# ------------------------------------------------------------- on_finish --
# easybutt0n-440: what happens when a run finishes.  "ask" (the default, and
# the value a missing field takes) opens the "Task complete. Continue the
# run?" approval and waits for a person -- today's behavior, unchanged.
# "end" closes the run itself, without an approval.
ON_FINISH_VALUES = ("ask", "end")
DEFAULT_ON_FINISH = "ask"
# result_files: a list of 1..10 workspace-relative paths the run must have
# produced when it finishes with "end".
RESULT_FILES_MIN = 1
RESULT_FILES_MAX = 10
RESULT_FILES_MAX_CHARS = 200
# The reasons a run that finished WITHOUT asking can fail with
# (easybutt0n-440).  They are spelled out HERE rather than imported from
# ``on_finish`` because that module imports this one: the queue store must be
# able to recognise a non-retryable end reason without an import cycle.
# ``on_finish.END_REASONS`` holds the same list and the tests assert that
# the two agree.
#
# ``policy_unreadable`` is the FIXED WORD of a finish policy that could not
# be read (the store was down, the record was broken, or the entry was
# gone).  The text that explains it travels AFTER a colon, so the classifier
# reads the word and never the text -- a free-text reason that said
# "timeout" or carried a queue id with a "429" in it used to be classified
# as a RETRYABLE provider fault, and the finished run was queued again as a
# second paid run.
ON_FINISH_END_REASONS = (
    "result_missing",
    "result_invalid",
    "max_rounds",
    "needs_input",
    "needs_human",
    "repeated_failure",
    "policy_unreadable",
)


def _end_reason_word(cause: Any) -> str:
    """The end-reason word of a failure text, or "" when it is not one.

    The end reasons (easybutt0n-440) are the closed set of ways a run
    that finished without asking can fail.  The text may carry the offending
    FILE NAME after a colon (``result_missing: out/report.json``), so the
    word of a segment must be matched EXACTLY -- a file name that happens to
    read like a reason (``max_rounds.json``) is not one.

    The text may also be the JOINED text the launcher builds out of the
    reasons a failed run carries (``abort_reason | failure_reason |
    <runtime signals> | run <status>``, see
    ``launcher.py::_reconcile_failure_cause``).  In that text the end reason
    is in ONE of the pipe-separated parts, not in the first one: a run that
    stalled once and then ran out of rounds ends with ``max_rounds |
    max_rounds | NO_OUTPUT_STALL | run failed``, and the end reason must
    still be found there -- otherwise the run looks like a provider stall
    and gets retried, which the contract forbids.

    So the text is split on the PIPE sign, and each part is then split on
    the COLON: every segment of every part is a candidate.  That also
    covers a text that carries a prefix of its own (``run failed:
    result_missing: rate_limit_429.json``), where the end reason is the
    SECOND colon-segment of the FIRST pipe-part.
    """
    text = str(cause or "").strip().lower()
    if not text:
        return ""
    for part in text.split("|"):
        for segment in part.split(":"):
            word = segment.strip()
            if word in ON_FINISH_END_REASONS:
                return word
    return ""


def _is_end_reason(cause: Any) -> bool:
    """True when a failure text is one of the end reasons."""
    return bool(_end_reason_word(cause))


def validate_on_finish(value: Any) -> str:
    """``"ask"`` or ``"end"``; a missing field means ``"ask"``.

    Any other value raises ``ValueError`` so the enqueue path's existing 422
    mapping refuses it -- an unknown value is never stored, and the message
    names the allowed values.
    """

    if value is None:
        return DEFAULT_ON_FINISH
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            "on_finish must be one of: " + ", ".join(ON_FINISH_VALUES)
        )
    text = value.strip()
    if text not in ON_FINISH_VALUES:
        raise ValueError(
            "on_finish must be one of: " + ", ".join(ON_FINISH_VALUES)
        )
    return text


# --------------------------------------------------- on_lost_executor --
# easybutt0n-493 (slice B2): what happens when a run's executor is LOST.
# "continue" (the default, and the value a missing field takes) keeps
# today's behavior byte for byte; "ask" asks the human before a lost
# executor is started again.  The two values are ``ON_LOST_EXECUTOR_CHOICES``
# in ``types.py`` -- the ONE source the CLI parser, the dataclass validation
# and this queue option all read (no second list); the default mirrors the
# dataclass default in ``types.py`` the same way ``DEFAULT_ON_FINISH``
# mirrors ``ON_FINISH_VALUES``.
DEFAULT_ON_LOST_EXECUTOR = "continue"


def validate_on_lost_executor(value: Any) -> str:
    """``"continue"`` or ``"ask"``; a missing field means ``"continue"``.

    Any other value raises ``ValueError`` so the enqueue path's existing 422
    mapping refuses it -- an unknown value is never stored, and the message
    names the allowed values.

    Unlike an ``on_finish = "end"`` enqueue, this field needs NO caller
    permission: asking is the STRICTER way, so no ``end_allowed``-style gate
    may keep a caller from choosing it.
    """

    if value is None:
        return DEFAULT_ON_LOST_EXECUTOR
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            "on_lost_executor must be one of: " + ", ".join(ON_LOST_EXECUTOR_CHOICES)
        )
    text = value.strip()
    if text not in ON_LOST_EXECUTOR_CHOICES:
        raise ValueError(
            "on_lost_executor must be one of: " + ", ".join(ON_LOST_EXECUTOR_CHOICES)
        )
    return text


def validate_result_files(value: Any) -> list[str]:
    """Validate the optional ``result_files`` list.

    ``None`` means the field was not supplied.  A supplied list holds 1..10
    workspace-RELATIVE paths, each at most 200 characters.  An absolute
    path, a path containing ``..``, an empty path, a doubled separator (of
    either kind: ``a//b`` and ``a\\b``), a path that names a FOLDER rather
    than a file (a trailing separator, ``.``, ``./`` or a ``.`` segment),
    a too-long path, a too-long list or a non-string entry is refused with
    a message that names the problem -- never silently dropped.

    The list is REQUIRED when ``on_finish`` is ``"end"``; that check lives in
    :func:`_normalize_request`, where both fields are visible together.
    """

    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("result_files must be a list of workspace-relative paths")
    if not value:
        raise ValueError(
            "result_files must hold between "
            f"{RESULT_FILES_MIN} and {RESULT_FILES_MAX} paths"
        )
    if len(value) > RESULT_FILES_MAX:
        raise ValueError(
            f"result_files holds at most {RESULT_FILES_MAX} paths, got {len(value)}"
        )
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError("result_files entries must be strings")
        text = item.strip()
        if not text:
            raise ValueError("result_files entries must not be empty")
        if len(text) > RESULT_FILES_MAX_CHARS:
            raise ValueError(
                f"result_files entries must be at most {RESULT_FILES_MAX_CHARS} characters"
            )
        if text.startswith("/") or text.startswith("\\") or os.path.isabs(text):
            raise ValueError(
                f"result_files entry {text!r} must be relative to the workspace"
            )
        if len(text) > 1 and text[1] == ":":
            # A Windows drive letter ("C:\\out") is absolute too.
            raise ValueError(
                f"result_files entry {text!r} must be relative to the workspace"
            )
        parts = text.replace("\\", "/").split("/")
        if any(part == ".." for part in parts):
            raise ValueError(
                f"result_files entry {text!r} must not contain '..'"
            )
        # A DOUBLED separator of EITHER kind is refused: "a//b" and "a\\b"
        # both name an empty path segment, and an empty segment is a path
        # that resolves ambiguously (the workspace guard would then have to
        # guess which directory was meant).  Checking the raw text for both
        # separators -- not only the normalized one -- is what makes a
        # doubled BACKSLASH visible here.
        if "//" in text or "\\\\" in text:
            raise ValueError(
                f"result_files entry {text!r} must not contain an empty path segment "
                "(a doubled path separator)"
            )
        # A result_files entry names a FILE.  A path that ends in a path
        # separator ("out/", "a/b/") can only name a FOLDER, and a path that
        # is "." or "./" -- or that holds a "." segment ("a/./b", "out/.") --
        # names no file at all.  Such a path used to be accepted here and to
        # fail only at RUN time, after the paid rounds: the run-time check
        # finds no file and ends the run "result_invalid", so the rounds were
        # paid for and the answer was lost.  A shape error is refused at
        # enqueue, like every other shape error.
        #
        # "parts" was built above from the text with BOTH separators folded
        # to "/", so a trailing separator of either kind leaves an empty
        # LAST segment, and a "." segment is visible as it is.
        if parts[-1] == "":
            raise ValueError(
                f"result_files entry {text!r} must name a file, not a folder "
                "(a trailing path separator)"
            )
        if any(part == "." for part in parts):
            raise ValueError(
                f"result_files entry {text!r} must name a file, not a folder "
                "(a '.' path segment)"
            )
        result.append(text)
    return result


class UnknownQueueFieldError(ValueError):
    """An enqueue body carried keys outside ``KNOWN_REQUEST_KEYS``.

    Subclasses ``ValueError`` so every existing caller (both stores, the
    requeue path, the MCP tool) treats it as a validation failure; the REST
    route (server.py ``create_queue_entry``) re-raises it as HTTP 400 with
    the key names in the message.
    """


class DuplicateQueueEntryError(ValueError):
    """A non-terminal entry with the same normalized task name already exists.

    Raised by ``create`` when the request carries no ``dedup_key`` (or the key
    did not collide) but a ``pending``/``launched``/``blocked`` entry with the
    same normalized name is already parked in the queue. The enqueue is refused
    — NOT silently deduplicated — so the caller learns the work is already
    queued and can decide: cancel the old entry, wait for it to finish, or
    enqueue under a new name (the re-slice convention: ``<task>-a``, ``-b`` …).
    Carries the existing entry as ``existing`` for the API's 409 body.
    """

    def __init__(self, existing: "QueueEntry"):
        super().__init__(
            f"non-terminal entry {existing.queue_id} already exists with name {existing.name!r}"
        )
        self.existing = existing


def normalize_task_name(name: Any) -> str:
    """Canonical form of a task name for duplicate detection.

    Whitespace collapsed, case-folded, capped at 120 chars — so
    ``# E2E-QUAR-EXPIRY-1013`` and ``e2e-quar-expiry-1013`` collide but
    ``TASK-a`` / ``TASK-b`` re-slices never do.
    """
    return " ".join(str(name or "").split()).strip().lower()[:120]


# Allowed queue-entry state transitions. Keyed by (from, to); the value is the
# operation that performs the move. Read-only edges ("update (record_...)") are
# not a first-class QueueStore method: they are applied by the launcher by
# mutating the entry's status and calling ``update``. The terminal edges (done,
# failed) have no outgoing edge -- a terminal entry cannot leave its state.
_QUEUE_TRANSITIONS: dict[tuple[str, str], str] = {
    ("pending", "launched"): "mark_launched",
    ("pending", "done"): "mark_done",
    ("pending", "failed"): "mark_failed",
    ("pending", "blocked"): "update (record_block)",
    ("launched", "done"): "mark_done",
    ("launched", "failed"): "mark_failed",
    ("blocked", "pending"): "update (record_unblock)",
    ("blocked", "launched"): "mark_launched",
}


def _valid_transition(from_status: str, to_status: str) -> bool:
    """Return True if ``from_status`` -> ``to_status`` is an allowed transition."""
    return (from_status, to_status) in _QUEUE_TRANSITIONS


def _safe_queue_id(value: str) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if len(value) > _MAX_QUEUE_ID_CHARS:
        return False
    if value in {".", ".."} or "/" in value or "\\" in value:
        return False
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        return False
    return True


def _queue_dir(runs_root: str | Path) -> Path:
    path = Path(runs_root).expanduser().resolve() / _QUEUE_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _select_queue_store(
    runs_root: str | Path | None, project: dict[str, Any] | None
) -> QueueStore | PgQueueStore | None:
    """Pick the queue store backend.

    The file store is the default and stays hermetic. Only ``queue_backend="postgres"``
    plus a ``database_url`` in the project config reaches ``PgQueueStore``; every
    other configuration (including no config at all) yields the file-backed store.
    """
    if runs_root is None:
        return None
    if project is None:
        return QueueStore(runs_root)
    queue = project.get("queue", {})
    if not isinstance(queue, dict):
        return QueueStore(runs_root)
    backend = str(queue.get("backend", "file")).strip().lower()
    if backend not in {"file", "postgres"}:
        raise ValueError(f"unknown queue backend: {backend!r}")
    if backend != "postgres":
        return QueueStore(runs_root)
    database_url = str(queue.get("database_url", "")).strip()
    if not database_url:
        raise ValueError("queue_backend=postgres requires queue.database_url")
    return PgQueueStore(database_url)


def _queue_path(runs_root: str | Path, queue_id: str) -> Path:
    return _queue_dir(runs_root) / f"{queue_id}.json"


@dataclass
class QueueEntry:
    """One durable task waiting to be launched by the service."""

    queue_id: str
    name: str
    task: str
    workspace: str
    max_rounds: int
    trio: str
    priority: int
    requested_by: str
    # easybutt0n-440: the CLIENT's own ``requested_by`` text, kept when the
    # server stamped a VERIFIED identity into ``requested_by`` instead.  It
    # happens for exactly one case: an enqueue with ``on_finish = "end"``
    # whose signature verified as a caller listed in
    # ``[on_finish].end_allowed``.  ``requested_by`` then holds the VERIFIED
    # name (the ownership proof) and this field holds what the client
    # claimed, so the claim is still visible but can never be mistaken for
    # the proof.  Empty on every other entry, including every entry without
    # an ``on_finish`` end.
    requested_by_claimed: str = ""
    # Workspace-guard continuation opt-in (task 201).  ``branch`` names a
    # specific branch to use as-is; ``continue_branch`` accepts whatever branch
    # the workspace currently has checked out.  When either is set the
    # launcher's workspace guard leaves the workspace untouched (mode
    # "continuation"): no relocation, no stash, and no open-PR refusal.  The
    # default (both unset) keeps the guard's full protection.
    branch: str = ""
    continue_branch: bool = False
    base_check: str = ""
    status: str = "pending"
    run_id: str | None = None
    reason: str | None = None
    skip_reasons: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    launched_at: float | None = None
    last_checked_at: float | None = None
    dedup_key: str | None = None
    # Requester identity block (task 300).  ``None`` when the entry predates the
    # requirement (old JSON without "requester" loads as None) or when it was
    # synthesized in legacy mode (``legacy: true``).  A plain dict otherwise.
    requester: dict[str, Any] | None = None
    # Retry/requeue fields
    retry_of: str | None = None
    attempt: int = 1
    failure_cause: str | None = None
    # Restart-recovery lineage (task easybutt0n-17).  ``interrupted_run`` is
    # the run id whose worker died with the service; it is set on the
    # successor and names WHAT the successor continues.  ``successor`` is the
    # reverse link, set on the ORIGINAL entry and naming the one successor
    # created for it -- so the lineage is readable from either end.
    interrupted_run: str | None = None
    successor: str | None = None
    # Set on an entry whose restart recovery could not decide safely (the
    # interrupted run's effects could not be determined).  A ``needs_review``
    # entry gets NO successor: a human looks at it.  This is a field, not a
    # status, so the queue's status machine is untouched.
    needs_review: bool = False
    # Provider-quota backoff: a retry of a quota / rate-limit failure is not
    # launchable before ``not_before`` (epoch seconds); ``wait_reason`` names
    # why (``provider_quota`` / ``provider_rate_limit``).  Both optional, both
    # ``None`` on every other entry, so old JSON and old callers are unchanged.
    # Waiting is a launcher skip, never a new attempt.
    not_before: float | None = None
    wait_reason: str | None = None
    # Per-task wall-clock limit (task fc-H2), minutes from ``launched_at``.
    # ``None`` = no per-entry limit ([queue] default_time_limit_minutes may
    # still apply in the launcher).
    time_limit_minutes: int | None = None
    # Per-task launch overrides (LHH-QUEUE-HOTRELOAD R6).  ``model`` is one
    # model id, validated against the backend's live model list at enqueue;
    # ``roles`` is a create_fleet_run-shaped per-role configuration dict
    # (only the pins the caller supplied -- the trio's agent and defaults
    # still flow at launch into every field the dict did not pin).  Both are
    # None on legacy entries (old JSON loads them as the default) and both
    # stay editable while the entry is pending; at launch the resolved model
    # is written onto the run and locked -- a running run keeps the model it
    # started with even if the trio default changes later (R7 wires the edit
    # surface and the launch lock).  PgQueueStore has no columns for them
    # yet (same in-memory-only gap as ``requester``; the file store, CT110's
    # backend, persists them fully).
    model: str | None = None
    roles: dict[str, dict[str, Any]] | None = None
    # The go-to-market manager (GTM-MANAGER-G1-a): the overseer that owns the
    # task.  ``overseer1`` or ``overseer1-op``; the default is ``overseer1``
    # (a task created by anyone else belongs to it until it is reassigned).
    # A legacy entry -- an old JSON file written before the field existed, or
    # a Postgres row written before migration 007 -- loads as the default too.
    gtm_manager: str = DEFAULT_GTM_MANAGER
    # The optional, record-only work-origin block (task easybutt0n-17):
    # ``{"kind": "ticket"|"goal"|"ops", "ticket": <str>|None,
    # "goal_ref": <str>|None}``.  ``None`` on every legacy entry (an old JSON
    # file written before the field existed, or a Postgres row written before
    # the column).  RECORD-ONLY: it says where the work came from; it never
    # decides whether the work may run.
    work_origin: dict[str, Any] | None = None
    # What happens when the run finishes (easybutt0n-440).  ``"ask"`` (the
    # default, and the value a missing field takes) opens the "Task complete.
    # Continue the run?" approval and waits for a person -- today's behavior,
    # unchanged.  ``"end"`` closes the run itself, without an approval.
    # A legacy entry (an old JSON file written before the field existed, or a
    # Postgres row written before the column) reads back as ``"ask"``.
    on_finish: str = DEFAULT_ON_FINISH
    # The result files the run must have produced when it finishes with
    # ``on_finish = "end"`` (easybutt0n-440): workspace-relative paths, 1..10
    # of them, each at most 200 characters.  Empty on every entry that does
    # not use "end" (and on every legacy entry).
    result_files: list[str] = field(default_factory=list)
    # What happens when the run's executor is lost (easybutt0n-493, slice
    # B2).  ``"continue"`` (the default, and the value a missing field
    # takes) keeps today's behavior byte for byte; ``"ask"`` asks the human
    # before a lost executor is started again.  A legacy entry (an old JSON
    # file written before the field existed, or a Postgres row written
    # before the column) reads back as ``"continue"``.
    on_lost_executor: str = DEFAULT_ON_LOST_EXECUTOR
    # The digest of the normalized request this entry was created from
    # (easybutt0n-176): 64 hex characters over the fields that decide the work
    # (see ``compute_arg_digest``).  ``None`` on a LEGACY entry: it reads back
    # as None, is never an error, and is NEVER rewritten.
    arg_digest: str | None = None
    # Whether the wire projection carries the digest: a SINGLE entry read shows
    # it, the list projection does not.  A plain class attribute, not a field.
    _project_arg_digest = True

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["created_at"] = self.created_at
        data["updated_at"] = self.updated_at
        data["launched_at"] = self.launched_at
        if not (self._project_arg_digest and self.arg_digest):  # easybutt0n-176
            data.pop("arg_digest", None)
        # easybutt0n-440: the ONE short line that says why a run will not ask
        # when it finishes.  It travels with the entry, so the queue view, the
        # run snapshot and the web run view all show the same thing without
        # each of them rebuilding it.  The import is lazy: ``on_finish``
        # imports this module, so a module-level import would be a cycle.
        from .on_finish import finish_policy_from_entry

        data["finish_policy"] = finish_policy_from_entry(self).summary()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QueueEntry:
        kwargs: dict[str, Any] = {}
        for key in (
            "queue_id",
            "name",
            "task",
            "workspace",
            "max_rounds",
            "trio",
            "priority",
            "requested_by",
            "requested_by_claimed",
            "branch",
            "continue_branch",
            "base_check",
            "status",
            "run_id",
            "reason",
            "skip_reasons",
            "created_at",
            "updated_at",
            "launched_at",
            "last_checked_at",
            "dedup_key",
            "requester",
            "retry_of",
            "attempt",
            "failure_cause",
            "interrupted_run",
            "successor",
            "needs_review",
            "not_before",
            "wait_reason",
            "time_limit_minutes",
            "model",
            "roles",
            "gtm_manager",
            "work_origin",
            "on_finish",
            "result_files",
            "on_lost_executor",
            "arg_digest",  # easybutt0n-176: a legacy entry reads back as None
        ):
            if key in data:
                kwargs[key] = data[key]
        # A legacy entry carries no manager (old JSON without the key) or a
        # NULL one (a Postgres row written before migration 007); both read
        # back as the default manager, never as "nobody".
        if kwargs.get("gtm_manager") is None:
            kwargs["gtm_manager"] = DEFAULT_GTM_MANAGER
        # Same for the finish policy (easybutt0n-440): an entry written before
        # the field existed reads back as "ask" -- today's behavior -- never
        # as "end" and never as a value that ends the run by accident.
        if kwargs.get("on_finish") is None:
            kwargs["on_finish"] = DEFAULT_ON_FINISH
        if kwargs.get("result_files") is None:
            kwargs["result_files"] = []
        # Same for the lost-executor option (easybutt0n-493): an entry
        # written before the field existed reads back as "continue" --
        # today's behavior -- never as "ask".
        if kwargs.get("on_lost_executor") is None:
            kwargs["on_lost_executor"] = DEFAULT_ON_LOST_EXECUTOR
        # Same for the client's own claimed text (easybutt0n-440): an entry
        # written before the field existed (old JSON without the key) or a
        # Postgres row written before the column reads back as "no claim was
        # kept", never as None.
        if kwargs.get("requested_by_claimed") is None:
            kwargs["requested_by_claimed"] = ""
        return cls(**kwargs)


def _now() -> float:
    return time.time()


def _validate_task(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("task must be a string")
    text = value.strip()
    if not text:
        raise ValueError("task is required")
    if len(text) > _MAX_QUEUE_TASK_CHARS:
        raise ValueError("task is too large")
    if "\x00" in text:
        raise ValueError("task contains a NUL byte")
    return text


def _validate_name(value: Any) -> str:
    if value is None:
        raise ValueError("name is required")
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("name must be a string")
    text = value.strip()
    if not text:
        raise ValueError("name is required")
    if len(text) > 256:
        raise ValueError("name is too long")
    if "\x00" in text:
        raise ValueError("name contains a NUL byte")
    return text


def _validate_workspace(value: Any) -> str:
    if value is None:
        raise ValueError("workspace is required")
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("workspace must be a string")
    text = value.strip()
    if not text:
        raise ValueError("workspace is required")
    if len(text) > 4096:
        raise ValueError("workspace is too long")
    if "\x00" in text:
        raise ValueError("workspace contains a NUL byte")
    return text


def _store_enabled_trio_names(store: Any) -> set[str]:
    """The names of the enabled ``queue_trio`` rows, read through the store.

    The store owns the table, so the row list comes from its own accessor
    (``SettingsStore.queue_trios``) rather than a second connection to the
    database.  A row without a usable name is skipped; the store already
    reports ``enabled`` as a bool.
    """

    names: set[str] = set()
    for row in store.queue_trios():
        if not isinstance(row, dict):
            continue
        if not row.get("enabled"):
            continue
        name = row.get("name")
        if isinstance(name, str) and name.strip():
            names.add(name.strip().lower())
    return names


def valid_trios(*, settings_runtime: Any = None, force: bool = False) -> frozenset[str]:
    """The effective valid-trio set: hardcoded names plus the store's.

    The hardcoded required/optional names are always valid.  Every *enabled*
    ``queue_trio`` row in the settings store adds its name, so an admin who
    defines a new trio in the store can enqueue against it without a code
    change.  The store read is cached for
    ``_TRIO_SET_CACHE_TTL_SECONDS``; ``force`` bypasses the cache.

    ``settings_runtime`` is the same injectable seam
    ``_enqueue_audit_store`` uses: an explicit runtime wins, otherwise the
    process-wide ``settings_store.active_runtime()`` is read (the web process
    wires it at boot).

    A store that cannot be read (unconfigured, unreadable file, broken
    database) never breaks an enqueue: the failure is logged and the
    hardcoded set is used on its own.  A failed read is not cached, so the
    next call tries the store again.
    """

    global _trio_set_cache, _trio_set_cache_at

    now = time.monotonic()
    with _trio_set_cache_lock:
        if (
            not force
            and _trio_set_cache is not None
            and now - _trio_set_cache_at < _TRIO_SET_CACHE_TTL_SECONDS
        ):
            return _trio_set_cache

    names = set(_VALID_TRIOS)
    try:
        if settings_runtime is None:
            from .settings_store import active_runtime  # lazy: the web process wires this at boot

            settings_runtime = active_runtime()
        store = getattr(settings_runtime, "store", None)
        if store is not None:
            names |= _store_enabled_trio_names(store)
    except Exception as exc:  # a broken store must not refuse an enqueue
        logger.warning(
            "could not read queue trios from the settings store; "
            "falling back to the built-in trio set: %s: %s",
            type(exc).__name__,
            exc,
        )
        return frozenset(_VALID_TRIOS)

    resolved = frozenset(names)
    with _trio_set_cache_lock:
        _trio_set_cache = resolved
        _trio_set_cache_at = time.monotonic()
    return resolved


def _validate_trio(value: Any, *, settings_runtime: Any = None) -> str:
    if value is None:
        # Optional (task 233): no default is invented here.  Persisting unset
        # is safe because the launcher defers such an entry: remaining
        # capacity exists only for configured trios (launcher.py
        # _remaining_capacity), so _check_eligibility records an " at
        # capacity" skip each pass and the entry stays pending, unlaunched;
        # _launch/_shadow_launch_decision guard the same condition with an
        # "unknown trio ..." skip.
        return ""
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("trio/roles must be a string")
    text = value.strip().lower()
    if not text:
        # An explicitly empty trio is the same "not supplied" state as an
        # omitted key (MCP clients may fill a declared default of "").
        return ""
    valid = valid_trios(settings_runtime=settings_runtime)
    if text not in valid:
        raise ValueError(f"trio must be one of: {', '.join(sorted(valid))}")
    return text


# ---------------------------------------------------------------- R6 fields --
# LHH-QUEUE-HOTRELOAD: per-task ``model`` override and per-role ``roles``
# configuration on enqueue (persisted on the entry, editable while pending,
# resolved and locked onto the run at launch).

_MAX_MODEL_CHARS = 256

# Refusal wording mirrors the R4 routes / R5 tools ("... refusing to write
# unvalidated trios") so every enqueue surface reads the same.
_LIVE_LIST_UNAVAILABLE = (
    "the live model list is unavailable; refusing to enqueue an unvalidated model override"
)


def _validate_model_override(value: Any) -> str | None:
    """The per-task ``model`` override: a bounded non-empty model id, or None.

    Absent (``None`` or blank) carries no override -- the trio's model/launch
    defaults apply exactly as before.  Live-list membership is checked
    separately (``_validate_model_live``) so this shape check matches
    ``POST /api/runs``' ``model`` bounds offline.
    """

    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("model must be a string")
    text = value.strip()
    if not text:
        return None
    if len(text) > _MAX_MODEL_CHARS:
        raise ValueError("model is too long")
    if "\x00" in text:
        raise ValueError("model contains a NUL byte")
    return text


def _validate_roles_config(value: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
    """Validate a dict-form ``roles`` against create_fleet_run's roles semantics.

    Genuine reuse: the supervisor's ``_normalise_role_configs`` performs the
    full validation the create-run API applies (object shape, role-key
    allowlist, per-role field allowlist, agent choices, model/effort/profile
    shapes, and the auditor read-only MCP rule), so a malformed dict is
    refused at enqueue with the exact ``ValueError`` wording a direct
    ``POST /api/runs`` would raise (422 on every enqueue surface).  A
    placeholder global agent -- create_run's own documented default,
    ``codex`` -- stands in for the trio's agent, which is only resolved at
    launch: roles that omit ``agent`` inherit the launch-time agent exactly
    like /api/runs roles inherit the request agent, and anything genuinely
    agent-dependent is re-checked at launch through the same function.

    Returns the caller's pins, cleaned (trimmed strings, empty entries
    dropped), NOT the resolved output: storing resolved defaults here would
    freeze today's trio/default values onto the entry and defeat the
    hot-reload this work adds.  An empty dict (or one whose entries all
    resolve to no pins) normalizes to None.
    """

    from .supervisor.service import _normalise_role_configs  # lazy: supervisor stack

    _normalise_role_configs(value, agent="codex", model=None)
    cleaned: dict[str, dict[str, Any]] = {}
    for role, raw in value.items():
        if not isinstance(raw, dict):
            continue  # unreachable: _normalise_role_configs rejects non-objects
        keep: dict[str, Any] = {}
        for key in ("agent", "model", "reasoning_effort", "mcp_profile"):
            item = raw.get(key)
            if isinstance(item, str) and item.strip():
                keep[key] = item.strip()
        if keep:
            cleaned[role] = keep
    return cleaned or None


def _live_models(model_fetch: Any) -> dict[str, Any] | None:
    """The backend's live model list per agent, or ``None`` when unknown.

    Same injectable seam as the R4 routes' ``live_models()`` and the R5
    tools' ``_queue_admin_live_models``: ``model_fetch`` when given, else the
    real catalog discovery.  The lazy import re-reads the module attribute
    at call time, so tests patch ``model_catalog.discover_model_catalog``
    (or pass a fake) and never touch the network; a broken provider yields
    ``None`` (503 below), never an exception.
    """

    fetch = model_fetch
    if fetch is None:
        from .model_catalog import discover_model_catalog

        fetch = discover_model_catalog
    try:
        catalogue = fetch()
    except Exception:  # noqa: BLE001 - a broken provider must refuse writes, not crash
        return None
    if not isinstance(catalogue, dict):
        return None
    models = catalogue.get("models")
    return models if isinstance(models, dict) else None


def _service_unavailable(detail: str) -> Any:
    """Carry the R4/R5 provider-down 503 through the existing enqueue surfaces.

    The REST enqueue route maps ``ValueError`` to 422 and propagates
    exceptions it does not know; an ``HTTPException`` here therefore answers
    503 with no server.py change, and the MCP dispatcher maps the same
    exception to an identical code-503 result.
    """

    from fastapi import HTTPException  # lazy: keeps the core module web-free at import

    return HTTPException(status_code=503, detail=detail)


@contextmanager
def _enqueue_lock(root: Path) -> Any:
    """The file store's ONE exclusive enqueue lock (easybutt0n-176).

    An ``fcntl.flock`` on ``<queue dir>/.enqueue.lock``, OPENED ANEW for every
    lock so it holds between threads AND processes; the kernel frees it when the
    holder dies; the wait is BOUNDED: past the limit the enqueue is refused.
    """
    import fcntl

    handle = open(root / _ENQUEUE_LOCK_FILE, "a+b")
    deadline = time.monotonic() + _ENQUEUE_LOCK_TIMEOUT_SECONDS
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise _service_unavailable(
                        f"the queue is busy; the enqueue lock could not be taken "
                        f"within {_ENQUEUE_LOCK_TIMEOUT_SECONDS:g}s") from None
                time.sleep(0.01)
        yield
    finally:
        handle.close()  # closing the descriptor releases the flock


def _validate_model_live(model: str, model_fetch: Any) -> None:
    """Refuse a per-task ``model`` the backend's live model list does not know.

    Membership is taken across every agent bucket: which agent will own the
    model is decided at launch (the trio's agent), so enqueue can only ask
    "is this id on the live list at all".
    """

    models = _live_models(model_fetch)
    if models is None:
        raise _service_unavailable(_LIVE_LIST_UNAVAILABLE)
    known: set[str] = set()
    for entries in models.values():
        if isinstance(entries, list):
            known.update(
                str(entry.get("id")) for entry in entries if isinstance(entry, dict)
            )
    if model not in known:
        raise ValueError(f"unknown model {model!r} in the live model list")


def _enqueue_audit_store(settings_runtime: Any) -> tuple[Any, Any]:
    """(settings store, error) for the enqueue-override audit row.

    Defaults to the process-wide settings runtime exactly like the R4 admin
    routes; an explicit ``settings_runtime`` (the MCP dispatcher's injectable
    seam) wins.  A ``(None, error)`` result refuses the write (all-or-nothing
    -- an override the audit log cannot record is never persisted).
    """

    if settings_runtime is not None:
        return getattr(settings_runtime, "store", None), getattr(settings_runtime, "error", None)
    from .settings_store import active_runtime  # lazy: the web process wires this at boot

    runtime = active_runtime()
    return getattr(runtime, "store", None), getattr(runtime, "error", None)


_AUDIT_STORE_UNAVAILABLE = (
    "the settings store is not configured; refusing to enqueue unaudited model/roles overrides"
)


def _audit_enqueue_overrides(
    store: Any, *, actor: str, queue_id: str, model: Any, roles: Any
) -> None:
    """One settings-audit row per override-carrying enqueue.

    Follows the R4/R5 convention: a single ``_audit`` write inside the
    store's own ``_db`` transaction, keyed to the actor (the verified caller
    stamp when one exists, else the entry's ``requested_by``), with the
    before/after shape in the detail payload.
    """

    after = {
        key: value
        for key, value in {"model": model, "roles": roles}.items()
        if value is not None
    }
    with store._db() as db:
        store._audit(db, actor, "enqueue", f"queue_entry:{queue_id}", before=None, after=after)


def _validate_max_rounds(value: Any) -> int:
    if value is None:
        return DEFAULT_MAX_ROUNDS
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("max_rounds must be an integer")
    if not 1 <= value <= MAX_ROUNDS:
        raise ValueError(f"max_rounds must be from 1 to {MAX_ROUNDS}")
    return value


def _validate_priority(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("priority must be an integer")
    return value


def _validate_requested_by(value: Any) -> str:
    if value is None:
        raise ValueError("requested_by is required")
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("requested_by must be a string")
    text = value.strip()
    if not text:
        raise ValueError("requested_by is required")
    if len(text) > 256:
        raise ValueError("requested_by is too long")
    return text


def _validate_claimed_requested_by(value: Any) -> str:
    """Bound the CLIENT's own ``requested_by`` text (easybutt0n-440).

    Unlike ``requested_by`` this field is OPTIONAL and may be empty: it
    holds what a client claimed, and a client that claimed nothing leaves
    it empty.  It is bounded by the same 256 characters as the name it
    shadows, so the stored claim can never be bigger than the field it
    was moved out of.
    """
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("requested_by_claimed must be a string")
    text = value.strip()
    if len(text) > 256:
        raise ValueError("requested_by_claimed is too long")
    return text


def _bounded(value: Any, *, field: str, max_chars: int, required: bool = False) -> str:
    """Bound a string field to ``max_chars`` (mcp_tools-style, local copy).

    Reuses the same contract as ``mcp_tools._bounded`` so the requester block is
    validated with the surrounding code's conventions: a required field that is
    missing/empty raises ``<field> is required``, an oversized value raises
    ``<field> is too long``, and a NUL byte raises ``<field> contains a NUL
    byte``.
    """
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise ValueError(f"{field} must be a string")
    if required and not text:
        raise ValueError(f"{field} is required")
    if len(text) > max_chars:
        raise ValueError(f"{field} is too long")
    if "\x00" in text:
        raise ValueError(f"{field} contains a NUL byte")
    return text


def _validate_requester(value: Any) -> dict[str, Any] | None:
    """Validate the ``requester`` identity block.

    Returns the normalized block as a plain dict (``None`` stays ``None``).
    Only callers may set the fields below; ``legacy`` and ``observed_addr``
    are store/API-set only and rejected from a client-supplied block with a
    ``ValueError("requester.<key> …")`` so the existing 422 paths work.  The
    caller-identity stamp ``verified_caller`` (task 174) is recorded inside the
    block as ``verified_caller`` (store-set, never caller-supplied).

    The ``legacy`` flag is stamped by the store, not returned here: it marks a
    block synthesized in legacy mode, and is applied uniformly to both a
    synthesized block and a supplied block by ``_normalize_request``.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, dict):
        raise ValueError("requester must be an object")

    # Store/API-set-only keys: a client may not set them.  Naming the key keeps
    # the same spirit as task 233's unknown-field rejection.
    for key in ("legacy", "observed_addr", "verified_caller"):
        if key in value:
            raise ValueError(f"requester.{key} is set by the store or the API, not by the caller")

    unknown = sorted(set(value) - {"kind", "name", "host", "address", "cwd", "agent", "session_id", "session_ref", "notify"})
    if unknown:
        raise UnknownQueueFieldError(
            "unknown field(s): " + ", ".join(unknown)
        )

    if "kind" not in value:
        raise ValueError("requester.kind is required")
    kind = value["kind"]
    if isinstance(kind, bool) or not isinstance(kind, str) or kind.strip() not in _REQUESTER_KINDS:
        raise ValueError("requester.kind must be one of: user, ai, service")
    kind = kind.strip()

    if "name" not in value:
        raise ValueError("requester.name is required")
    name = _bounded(value["name"], field="requester.name", max_chars=_REQUESTER_MAX_NAME_CHARS, required=True)

    if "host" not in value:
        raise ValueError("requester.host is required")
    host = _bounded(value["host"], field="requester.host", max_chars=_REQUESTER_MAX_HOST_CHARS, required=True)

    address = value.get("address")
    if address is not None:
        address = _bounded(address, field="requester.address", max_chars=_REQUESTER_MAX_ADDRESS_CHARS)

    is_ai = kind == "ai"

    if is_ai:
        if "agent" not in value:
            raise ValueError("requester.agent is required when kind is ai")
        agent = _bounded(value["agent"], field="requester.agent", max_chars=_REQUESTER_MAX_AGENT_CHARS, required=True)
        if not _REQUESTER_AGENT_RE.match(agent):
            raise ValueError("requester.agent must match [A-Za-z0-9._-]")
        if "session_id" not in value:
            raise ValueError("requester.session_id is required when kind is ai")
        session_id = _bounded(value["session_id"], field="requester.session_id", max_chars=_REQUESTER_MAX_SESSION_ID_CHARS, required=True)
        if "cwd" not in value:
            raise ValueError("requester.cwd is required when kind is ai")
        cwd = _bounded(value["cwd"], field="requester.cwd", max_chars=_REQUESTER_MAX_CWD_CHARS, required=True)
        if "\x00" in cwd:
            raise ValueError("requester.cwd contains a NUL byte")
    else:
        agent = None
        session_id = None
        cwd = None

    session_ref = value.get("session_ref")
    if session_ref is not None:
        session_ref = _bounded(session_ref, field="requester.session_ref", max_chars=_REQUESTER_MAX_SESSION_REF_CHARS)
        # A supplied session_ref is trusted as-is (bounded only).
        block_session_ref = session_ref
    elif is_ai and session_id and _looks_like_hex(session_id):
        # Derive the short ref only when absent and the session id looks like a
        # UUID/hex token; otherwise the AI block carries no session_ref.
        block_session_ref = session_id[:6]
    else:
        block_session_ref = None

    notify = value.get("notify")
    if notify is None:
        block_notify = "none"
    else:
        block_notify = _bounded(notify, field="requester.notify", max_chars=_REQUESTER_MAX_NOTIFY_CHARS)

    block = {
        "kind": kind,
        "name": name,
        "host": host,
        "address": address,
        "cwd": cwd,
        "agent": agent,
        "session_id": session_id,
        "session_ref": block_session_ref,
        "notify": block_notify,
    }
    return block


def _derive_requested_by_from_requester(block: dict[str, Any]) -> str:
    """Build ``{name}@{host}`` (+ ``[{session_ref}]``) from the requester block.

    Only used when scoping is OFF (no verified caller stamp) -- the caller stamp
    is the ownership proof and never derived (task 174).  When the block carries
    a ``session_ref`` the derived stamp appends ``[{session_ref}]``; a bare
    ``host`` stamp omits it.  The block's own ``session_ref`` is preserved here,
    not re-derived: the derived stamp is a human-facing pointer, not the stored
    identity.
    """
    ref = block.get("session_ref")
    if ref:
        return f"{block['name']}@{block['host']} [{_bounded(ref, field='requester.session_ref', max_chars=_REQUESTER_MAX_SESSION_REF_CHARS)}]"
    return f"{block['name']}@{block['host']}"


def _stamp_requester(block: dict[str, Any], *, observed_addr: str | None = None, verified_caller: str | None = None) -> dict[str, Any]:
    """Store/API-side stamping for the requester block.

    Both stamping keys are store/API-set only: the caller never set them, so
    the block records the harness's own observation of the client host and the
    task-174 verified caller as immutable evidence.  A ``None`` stamp is left
    absent (nothing to record), a value overwrites whatever the caller block
    carried (the store is authoritative about the address the API saw).
    """
    stamped = dict(block)
    if observed_addr is not None:
        stamped["observed_addr"] = str(observed_addr)
    if verified_caller is not None:
        stamped["verified_caller"] = str(verified_caller)
    return stamped


def _validate_base_check(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("base_check must be a string")
    return value.strip()


def _validate_dedup_key(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("dedup_key must be a string")
    text = value.strip()
    if not text:
        return None
    if len(text) > _MAX_QUEUE_DEDUP_CHARS:
        raise ValueError("dedup_key is too long")
    if "\x00" in text:
        raise ValueError("dedup_key contains a NUL byte")
    return text


def _validate_branch(value: Any) -> str:
    """Validate the continuation opt-in ``branch`` name (task 201)."""

    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("branch must be a string")
    text = value.strip()
    if not text:
        return ""
    if len(text) > 256:
        raise ValueError("branch is too long")
    if "\x00" in text or ".." in text:
        raise ValueError("branch contains an invalid sequence")
    if text.startswith("-"):
        raise ValueError("branch must not start with '-'")
    return text


def _validate_continue_branch(value: Any) -> bool:
    """Validate the continuation opt-in ``continue_branch`` flag (task 201)."""

    if value is None:
        return False
    if not isinstance(value, bool):
        raise ValueError("continue_branch must be a boolean")
    return value


def _queue_requester_mode() -> str:
    """Return the rollout mode for the requester block, read at call time.

    The ``LH_HARNESS_QUEUE_REQUESTER`` env var selects ``strict`` (default) or
    ``legacy``.  It is read here (not at import time) so tests can monkeypatch
    the environment around a ``create`` call and the mode still applies to the
    entry being built.
    """
    raw = os.environ.get("LH_HARNESS_QUEUE_REQUESTER", "strict").strip().lower()
    if raw not in {"strict", "legacy"}:
        raw = "strict"
    return raw


# The fields that are deliberately NOT covered: they differ between two
# identical requests, so covering them would give the two different digests.
# The last four are requester-block keys: the SESSION and the server's stamps.
_ARG_DIGEST_EXCLUDED = frozenset({
    "queue_id", "created_at", "updated_at", "launched_at", "last_checked_at", "status",
    "session_id", "session_ref", "observed_addr", "verified_caller",
})


def compute_arg_digest(request: dict[str, Any]) -> str:
    """The 64-hex-character digest of a normalized queue request.

    COVERED -- every field of the normalized request that decides the work: ``name``, ``task``,
    ``workspace``, ``max_rounds``, ``trio``, ``model``, ``roles``, ``priority``, ``branch``,
    ``continue_branch``, ``base_check``, ``requested_by``, ``requested_by_claimed``, ``dedup_key``,
    ``requester`` (minus its session and observation keys; an ``address`` the caller sent IS covered), ``time_limit_minutes``, ``gtm_manager``,
    ``work_origin``, ``on_finish``, ``result_files``.  There is no ``node`` field in the request: the node
    is where the entry runs, not what was asked.

    NOT COVERED -- ``queue_id``, the four timestamps (``created_at``, ``updated_at``, ``launched_at``,
    ``last_checked_at``), ``status``, the requester's session (``session_id`` / ``session_ref``) and the
    server's own observation stamps (``observed_addr`` / ``verified_caller``).

    The server computes it over the request it actually normalized, so a caller can never lie about what
    it asked for.  The form is the ONE the run supervisor uses for its idempotency fingerprint
    (``supervisor/service.py::create_run``): a sha256 over ``json.dumps(request, ensure_ascii=False,
    sort_keys=True, default=str)``, so key order never matters.
    """
    covered: dict[str, Any] = {}
    for key, value in request.items():
        if key in _ARG_DIGEST_EXCLUDED:
            continue
        if key == "requester" and isinstance(value, dict):
            value = {k: v for k, v in value.items() if k not in _ARG_DIGEST_EXCLUDED}
        # easybutt0n-493: "continue" is the DEFAULT -- it is dropped from the
        # digest so every existing digest stays equal to what it was before
        # the field existed; only "ask" (the non-default) is covered.
        if key == "on_lost_executor" and value == DEFAULT_ON_LOST_EXECUTOR:
            continue
        covered[key] = value
    payload = json.dumps(covered, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _normalize_request(
    body: dict[str, Any],
    *,
    settings_runtime: Any = None,
    requested_by_claimed: str = "",
) -> dict[str, Any]:
    """Convert a POST /api/queue body into validated launch parameters.

    Unknown body keys are rejected (task 233) with an error naming every
    offending key -- they were previously dropped silently, which filed
    continuation tasks as fresh ones when ``continue_branch``/``branch`` went
    missing. ``KNOWN_REQUEST_KEYS`` is also the allowlist behind the MCP tool
    schema and the REST 400 mapping (server.py ``create_queue_entry``).

    ``legacy`` selects the requester-block rollout mode (task 300); when
    omitted it reads ``LH_HARNESS_QUEUE_REQUESTER`` at call time.  The value is
    read here, not at import, so the mode is the live environment at enqueue,
    not the environment the process started with.

    ``requested_by`` stays required and its caller stamp wins over the block --
    the two are independent proofs.

    ``requested_by_claimed`` (easybutt0n-440, finding 4) is the CLIENT's own
    ``requested_by`` text, kept aside when the server stamped the VERIFIED
    identity into ``requested_by`` (an ``on_finish = "end"`` enqueue).  It
    arrives as a PARAMETER, not as a body key, so a client can never assert
    it -- the same store-set-only rule ``observed_addr`` and
    ``verified_caller`` follow.

    LHH-QUEUE-HOTRELOAD (R6): ``roles`` as a string keeps its exact legacy
    trio-alias behaviour; a dict form is a per-role configuration validated
    with the create-run API's own normalizer.  ``model`` (shape-checked here)
    and a roles dict persist on the entry; live-list membership for ``model``
    and the settings-audit write happen in the store's ``create``.
    """
    # Rollout mode is read from the environment at call time (task 300).
    legacy = _queue_requester_mode() == "legacy"

    unknown = sorted(set(body) - KNOWN_REQUEST_KEYS)
    if unknown:
        raise UnknownQueueFieldError(
            "unknown field(s): " + ", ".join(unknown)
        )

    task = body.get("task")
    task_file = body.get("task_file")
    if task is not None and task_file is not None:
        raise ValueError("supply task or task_file, not both")
    if task_file is not None:
        path = Path(str(task_file))
        if not path.is_file():
            raise ValueError("task_file does not exist")
        task = path.read_text(encoding="utf-8")
    task_text = _validate_task(task)

    # ``roles``: a STRING is the legacy trio alias (the branch below is
    # byte-identical to the pre-R6 behaviour, including the null shadowing
    # of ``trio``); a DICT is a per-role configuration validated against
    # create_fleet_run's roles semantics (LHH-QUEUE-HOTRELOAD R6) and does
    # not alias the trio.
    roles_raw = body.get("roles")
    if isinstance(roles_raw, dict):
        roles_config = _validate_roles_config(roles_raw)
        trio = body.get("trio")
    else:
        roles_config = None
        trio = body.get("roles") if "roles" in body else body.get("trio")
    branch = _validate_branch(body.get("branch"))
    continue_branch = _validate_continue_branch(body.get("continue_branch"))
    if branch and continue_branch:
        # Both opt-ins name the same decision ("use the existing branch as-is")
        # at different specificity; accepting both would leave the launcher's
        # behaviour ambiguous, so the enqueue is rejected instead.
        raise ValueError("set branch or continue_branch, not both")

    # Requester identity block (task 300).  ``requested_by`` stays required and
    # its caller stamp wins over the block -- the two are independent proofs.
    requester_raw = body.get("requester")
    requested_by_value = body.get("requested_by")
    if legacy:
        # Legacy mode: a missing/null block is synthesized (kind unknown,
        # legacy true) but a supplied block is still fully validated below.
        # The synthesized block borrows the caller's ``requested_by`` as its
        # name (task 174 stamps requested_by from the verified caller, so it is
        # always present here) and flags itself as synthesized.
        if requester_raw is None:
            requester_block = {
                "kind": "unknown",
                "name": _validate_requested_by(requested_by_value),
                "host": "unknown",
                "notify": "none",
                "legacy": True,
            }
        else:
            requester_block = _validate_requester(requester_raw)
    else:
        # Strict mode: a missing/null block is a hard rejection.
        if requester_raw is None:
            raise ValueError("requester is required (kind, name, host; agent, session_id, cwd when kind=ai)")
        requester_block = _validate_requester(requester_raw)

    # requested_by: a supplied value (or the task-174 caller stamp, which the
    # REST/MCP layers write into the body) always wins.  Only when it is absent
    # and a real requester block was supplied is it derived from the block.
    if requested_by_value is None and requester_raw is not None:
        requested_by = _derive_requested_by_from_requester(requester_block)
    else:
        requested_by = _validate_requested_by(requested_by_value)

    # easybutt0n-440: the CLIENT's own ``requested_by`` text, kept aside when
    # the server stamped the VERIFIED identity into ``requested_by`` (an
    # ``on_finish = "end"`` enqueue).  Server-set like ``requested_by``
    # itself, so a client may not assert it: it arrives as a PARAMETER, not
    # as a body key, and only the layer that stamped the verified name fills
    # it.  Empty means "no claim was kept" -- the common case, and the case
    # for every entry without an ``on_finish`` end.
    claimed_text = _validate_claimed_requested_by(requested_by_claimed)

    # easybutt0n-440: the finish policy.  A missing ``on_finish`` means "ask"
    # (today's behavior, unchanged); any value other than "ask"/"end" is
    # refused by ``validate_on_finish`` with the allowed values named.
    on_finish = validate_on_finish(body.get("on_finish"))
    result_files = validate_result_files(body.get("result_files"))
    # easybutt0n-493 (slice B2): the lost-executor option.  A missing field
    # means "continue" (today's behavior, unchanged); any other value is
    # refused by ``validate_on_lost_executor`` with the allowed values named
    # (a plain ValueError -> the enqueue path's 422).  Unlike an
    # ``on_finish = "end"`` enqueue it needs NO caller permission: asking is
    # the stricter way.
    on_lost_executor = validate_on_lost_executor(body.get("on_lost_executor"))
    # "end" is the one mode that needs the result files: a run that closes
    # itself has to say WHAT it produced, otherwise "finished" would be
    # unfalsifiable.  The list is REQUIRED here and refused with a message
    # that names the field -- never stored as an empty list.
    if on_finish == "end" and not result_files:
        raise ValueError(
            "result_files is required when on_finish is 'end' "
            "(1-10 workspace-relative paths)"
        )
    # With "ask" the list is ALLOWED and IGNORED: it is validated (so a
    # client learns about a bad path either way) and then dropped, so the
    # stored entry says exactly what will happen -- an "ask" run never looks
    # at result files.
    if on_finish != "end":
        result_files = []

    return {
        "name": _validate_name(body.get("name")),
        "task": task_text,
        "workspace": _validate_workspace(body.get("workspace")),
        "max_rounds": _validate_max_rounds(body.get("max_rounds")),
        "trio": _validate_trio(trio, settings_runtime=settings_runtime),
        "model": _validate_model_override(body.get("model")),
        "roles": roles_config,
        "priority": _validate_priority(body.get("priority")),
        "branch": branch,
        "continue_branch": continue_branch,
        "base_check": _validate_base_check(body.get("base_check")),
        "requested_by": requested_by,
        # easybutt0n-440: the client's own text, kept aside when the server
        # stamped the VERIFIED identity into ``requested_by`` above.
        "requested_by_claimed": claimed_text,
        "dedup_key": _validate_dedup_key(body.get("dedup_key")),
        "requester": requester_block,
        "time_limit_minutes": validate_time_limit_minutes(body.get("time_limit_minutes")),
        # The go-to-market manager (GTM-MANAGER-G1-a): absent means the
        # default manager, anything but the two known ones is refused by
        # ``validate_gtm_manager`` (a plain ValueError -> the enqueue path's
        # 422 mapping).
        "gtm_manager": validate_gtm_manager(body.get("gtm_manager")),
        # The optional, record-only work-origin block (task easybutt0n-17):
        # where the work came from (a YouTrack ticket, a goal-board item, an
        # ops chore).  Absent means "no recorded origin"; a supplied block is
        # validated by ``validate_work_origin``.  It is STORED and PROJECTED
        # only -- no gate, no store, no write path reads it.
        "work_origin": validate_work_origin(body.get("work_origin")),
        # easybutt0n-440: the finish policy and the files it must produce.
        # "ask" (the default) keeps today's approval-and-wait behavior;
        # "end" closes the run itself.
        "on_finish": on_finish,
        "result_files": result_files,
        # easybutt0n-493 (slice B2): the lost-executor option ("continue" is
        # the default and the value a missing field takes; only "ask" differs
        # from today's behavior).
        "on_lost_executor": on_lost_executor,
    }


def _trio_profile_value(
    spec: dict[str, Any], key: str, *, trio: object, project_config_path: object = None
) -> str | None:
    """One trio profile field through the ONE parser (easybutt0n-440, B1/B2).

    An absent key or a null is unset (``None``); anything else somebody wrote
    is a known profile name, returned byte for byte as written, or the
    parser's ``ValueError`` carrying the reason -- never trimmed, never
    blank-as-unset, never coerced from another type.  ``project_config_path``
    is the config file whose known names apply (the one the trios came from).
    """
    from .mcp_profiles import _UNSET, parse_profile_value

    return parse_profile_value(
        "trio",
        spec.get(key, _UNSET),
        source=f"queue trio {trio!r} {key}",
        project_config_path=project_config_path,  # type: ignore[arg-type]
    )


def queue_config_from_config(config: dict[str, Any]) -> dict[str, Any]:
    """Extract queue sections from a loaded project config."""

    queue = config.get("queue", {}) if isinstance(config, dict) else {}
    trios = queue.get("trios", {}) if isinstance(queue, dict) else {}
    # easybutt0n-440 (B5): ``load_run_defaults`` records the file it parsed the
    # trios from (``queue._source``); the trio profiles are checked against
    # THAT file's known names, so a profile the config defines itself
    # (``[run.mcp_profiles.<name>]``) is known here exactly as it was there.
    # Without it (a hand-built dict) the ambient project config decides.
    queue_source = queue.get("_source") if isinstance(queue, dict) else None
    capacity = queue.get("capacity", {}) if isinstance(queue, dict) else {}
    # Paxton's standing rule (2026-10-12): the kimi (synthetic) and glm
    # (cloud) trios and the auditor model are never modified at runtime.
    # Writes to a protected trio refuse with HTTP 409 unless ``force: true``
    # arrives from a verified SSO admin. Capacity edits stay allowed. The
    # default mirrors ``config.DEFAULT_PROTECTED_TRIOS`` so an unset key
    # still protects the legacy trio set; an empty list disables the rule.
    from .config import DEFAULT_PROTECTED_TRIOS

    protected_raw = queue.get("protected_trios", list(DEFAULT_PROTECTED_TRIOS))
    if not isinstance(protected_raw, list) or not all(
        isinstance(item, str) and item.strip() for item in protected_raw
    ):
        protected_trios: tuple[str, ...] = tuple(DEFAULT_PROTECTED_TRIOS)
    else:
        protected_trios = tuple(dict.fromkeys(item.strip() for item in protected_raw))
    observe = queue.get("observe", False) if isinstance(queue, dict) else False
    if not isinstance(observe, bool):
        observe = False
    occupancy_ignore_dirty = (
        queue.get("occupancy_ignore_dirty", False) if isinstance(queue, dict) else False
    )
    if not isinstance(occupancy_ignore_dirty, bool):
        occupancy_ignore_dirty = False
    if not isinstance(trios, dict):
        trios = {}
    if not isinstance(capacity, dict):
        capacity = {}
    normalized_trios: dict[str, dict[str, Any]] = {}
    for name, spec in trios.items():
        if not isinstance(spec, dict):
            continue
        agent = str(spec.get("agent", "")).strip()
        model = str(spec.get("model", "")).strip() or None
        # easybutt0n-440 (PR 286 review, B1/B2): a trio's profile is a WRITTEN
        # value like every other; it goes through the ONE parser
        # (``mcp_profiles.parse_profile_value``) -- never trimmed here, never
        # read as "not set" because it is blank, never stringified from a list
        # or a number.  Only an absent key or a null is unset.  A refusal
        # raises out of this function (a ``ValueError``): the web API re-raises
        # it at startup instead of quietly scheduling on the default config,
        # and the launcher's own config load never reaches a launch with it.
        mcp_profile = _trio_profile_value(spec, "mcp_profile", trio=name, project_config_path=queue_source)
        auditor_mcp_profile = _trio_profile_value(spec, "auditor_mcp_profile", trio=name, project_config_path=queue_source)
        if not agent:
            continue
        normalized_trios[name] = {
            "agent": agent,
            "model": model,
            "mcp_profile": mcp_profile,
            "auditor_mcp_profile": auditor_mcp_profile,
        }
        # Per-role overrides (<role>_agent / <role>_model) ride along so the
        # launcher can build a mixed trio such as zaiq (z.ai manager and
        # auditor, local qwen executor). Blank values are dropped.
        for role in ("manager", "executor", "auditor"):
            for key in ("agent", "model"):
                role_value = str(spec.get(f"{role}_{key}", "")).strip()
                if role_value:
                    normalized_trios[name][f"{role}_{key}"] = role_value
    for required in _REQUIRED_TRIOS:
        if required not in normalized_trios:
            # Keep a safe fallback so the API can still report config shape.
            normalized_trios[required] = {
                "agent": "claude_code" if required == "kimi" else "codex",
                "model": None,
                "mcp_profile": None,
            }
    normalized_capacity = {
        "kimi_max": 3,
        "qwen_max": 1,
        # Only consulted when [queue.trios.glm] is defined (Ollama Cloud glm-5.3).
        "glm_max": 1,
        # Only consulted when [queue.trios.zai] is defined (direct z.ai coding plan).
        "zai_max": 5,
        # Only consulted when [queue.trios.zaiq] is defined (mixed z.ai + local qwen).
        "zaiq_max": 1,
        # Only consulted when [queue.trios.minimax] is defined (MiniMax M Plan).
        "minimax_max": 2,
        "min_healthy_keys": 2,
        "key_health_url": "",
        "poll_seconds": 15,
        "max_retries": 2,
        "quota_backoff_minutes": list(DEFAULT_QUOTA_BACKOFF_MINUTES),
    }
    if isinstance(capacity.get("kimi_max"), int):
        normalized_capacity["kimi_max"] = max(0, capacity["kimi_max"])
    if isinstance(capacity.get("qwen_max"), int):
        normalized_capacity["qwen_max"] = max(0, capacity["qwen_max"])
    if isinstance(capacity.get("glm_max"), int):
        normalized_capacity["glm_max"] = max(0, capacity["glm_max"])
    if isinstance(capacity.get("zai_max"), int):
        normalized_capacity["zai_max"] = max(0, capacity["zai_max"])
    if isinstance(capacity.get("zaiq_max"), int):
        normalized_capacity["zaiq_max"] = max(0, capacity["zaiq_max"])
    if isinstance(capacity.get("minimax_max"), int):
        normalized_capacity["minimax_max"] = max(0, capacity["minimax_max"])
    if isinstance(capacity.get("min_healthy_keys"), int):
        normalized_capacity["min_healthy_keys"] = max(0, capacity["min_healthy_keys"])
    if isinstance(capacity.get("key_health_url"), str):
        normalized_capacity["key_health_url"] = capacity["key_health_url"]
    if isinstance(capacity.get("poll_seconds"), (int, float)):
        normalized_capacity["poll_seconds"] = max(1.0, float(capacity["poll_seconds"]))
    if isinstance(capacity.get("max_retries"), int):
        # `requeue` reads this so a configured cap actually bounds retries;
        # dropping it here would silently reset every deployment to the default.
        normalized_capacity["max_retries"] = max(0, capacity["max_retries"])
    if isinstance(capacity.get("quota_fallbacks"), dict):
        normalized_capacity["quota_fallbacks"] = dict(capacity["quota_fallbacks"])
    backoff = normalize_quota_backoff_minutes(capacity.get("quota_backoff_minutes"))
    if backoff is not None:
        normalized_capacity["quota_backoff_minutes"] = backoff
    default_time_limit = queue.get("default_time_limit_minutes") if isinstance(queue, dict) else None
    try:
        default_time_limit = validate_time_limit_minutes(default_time_limit)
    except ValueError:
        default_time_limit = None
    # NODE-level active-run ceiling, read from ``[queue] node_max_runs`` (NOT
    # from ``[queue.capacity]``: those are per-trio caps).  Mirrors
    # ``config._flatten_queue_table`` so both loaders agree; a value that is
    # not a positive integer falls back to the default rather than raising,
    # because this loader is also the API's read-only shape helper.
    from .config import DEFAULT_NODE_MAX_RUNS

    node_max_runs = queue.get("node_max_runs") if isinstance(queue, dict) else None
    if isinstance(node_max_runs, bool) or not isinstance(node_max_runs, int) or node_max_runs < 1:
        node_max_runs = DEFAULT_NODE_MAX_RUNS
    return {
        "trios": normalized_trios,
        "capacity": normalized_capacity,
        "node_max_runs": node_max_runs,
        "observe": observe,
        "occupancy_ignore_dirty": occupancy_ignore_dirty,
        "default_time_limit_minutes": default_time_limit,
        "protected_trios": protected_trios,
    }


# Provider-quota retry backoff (minutes), indexed by the failed attempt: the
# first retry waits 30 min, the second 90 min, any later one the last value.
# A quota window is typically an hour or a few; retrying at once just burns
# every attempt inside the same window.
DEFAULT_QUOTA_BACKOFF_MINUTES: tuple[float, ...] = (30.0, 90.0)


def normalize_quota_backoff_minutes(value: Any) -> list[float] | None:
    """A non-empty list of non-negative minutes, or None when unusable."""

    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        value = [value]
    if not isinstance(value, (list, tuple)) or not value:
        return None
    minutes: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or item < 0:
            return None
        minutes.append(float(item))
    return minutes


def default_queue_config() -> dict[str, Any]:
    return queue_config_from_config({})


# ----------------------------------------------------------------------
# Cross-process launcher lease — task 173, scope 5 / migration doc §4.2
# ("single-orchestrator guarantee" at the file-store level).
#
# ``runs_root/queue/.lease`` holds one JSON object ``{pid, host, ts}`` naming
# the single launcher process that may run passes against this runs root.  It
# is created with O_EXCL (exactly one process can mint it), refreshed with a
# fresh ``ts`` on every pass the holder runs, and considered stale after
# ``LEASE_STALE_INTERVALS`` missed intervals (interval = the launcher's poll
# interval) so a crashed holder's lease is reclaimable.  A second launcher
# that finds a live lease it does not own logs and idles for that pass.
#
# Residual (documented, accepted): this is the file-store floor.  The
# unlink-and-O_EXCL reclaim has a tiny race window, and there is no fencing
# token on ``mark_launched``; the store's pending-guard and the eligibility
# gate still bound the damage of a lost race.  The Postgres backend mirrors
# the guarantee with a row lock instead (task 134).
# ----------------------------------------------------------------------

_LEASE_FILE = ".lease"
_LEASE_STALE_INTERVALS = 3


def _lease_path(runs_root: str | Path) -> Path:
    """Return ``runs_root/queue/.lease`` for a runs root."""

    path = Path(runs_root).expanduser().resolve() / _QUEUE_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path / _LEASE_FILE


def _lease_stale_after(interval_seconds: float) -> float:
    """Seconds after which an unrefreshed lease is stale (3 missed intervals)."""

    return max(float(interval_seconds), 0.0) * _LEASE_STALE_INTERVALS


def read_lease(runs_root: str | Path) -> dict[str, Any] | None:
    """Read the current lease record, or None when absent/unreadable."""

    path = Path(runs_root).expanduser().resolve() / _QUEUE_DIR / _LEASE_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _lease_record(pid: int, host: str, ts: float) -> dict[str, Any]:
    return {"pid": int(pid), "host": str(host), "ts": float(ts)}


def _lease_held_by(record: dict[str, Any], pid: int, host: str) -> bool:
    try:
        return int(record.get("pid", -1)) == int(pid) and str(record.get("host", "")) == host
    except (TypeError, ValueError):
        return False


def _lease_stale(record: dict[str, Any], now: float, interval_seconds: float) -> bool:
    """True when ``record`` has not been refreshed for 3 missed intervals.

    An unparseable/missing ``ts`` reads as maximally stale: a lease whose
    timestamp cannot be trusted cannot defend its holder.
    """

    try:
        ts = float(record.get("ts"))
    except (TypeError, ValueError):
        return True
    return (now - ts) >= _lease_stale_after(interval_seconds)


def _create_lease_excl(path: Path, record: dict[str, Any]) -> None:
    """Create the lease file with O_EXCL so exactly one contender wins."""

    payload = json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def acquire_lease(
    runs_root: str | Path,
    *,
    interval_seconds: float = 15.0,
    pid: int | None = None,
    host: str | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Take or refresh the launcher lease for ``runs_root``.

    Returns the caller's lease record when this process may run the pass
    (freshly minted, refreshed because it already owned the lease, or
    reclaimed from a stale holder), and ``None`` when a live lease owned by
    another process blocks it — the caller must log and idle.

    Refreshes rewrite the record atomically (``_atomic_bytes_write``); only a
    first take or a stale reclaim goes through O_EXCL, so exactly one
    contender can mint a lease out of nothing.
    """

    path = _lease_path(runs_root)
    effective_pid = os.getpid() if pid is None else int(pid)
    effective_host = socket.gethostname() if host is None else str(host)
    now_ts = time.time() if now is None else float(now)
    record = _lease_record(effective_pid, effective_host, now_ts)

    existing = read_lease(runs_root)
    if existing is not None and not _lease_stale(existing, now_ts, interval_seconds):
        if _lease_held_by(existing, effective_pid, effective_host):
            # Ours: refresh the timestamp for this pass.
            _atomic_bytes_write(path, json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8"))
            return record
        return None

    if existing is None:
        # No readable lease: mint one with O_EXCL.  Losing the race to a
        # simultaneous contender is re-read and re-evaluated once.
        try:
            _create_lease_excl(path, record)
            return record
        except FileExistsError:
            existing = read_lease(runs_root)
            if existing is not None and not _lease_stale(existing, now_ts, interval_seconds):
                return None

    # Stale (or unreadable-timestamp) lease: reclaim it.  Only unlink when the
    # record on disk is still stale at the moment of the unlink, so a holder
    # that managed a refresh in between keeps its lease; the O_EXCL re-create
    # serializes two simultaneous reclaimers.
    current = read_lease(runs_root)
    if current is not None and not _lease_stale(current, now_ts, interval_seconds):
        return None
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        # Un-unlinkable (permissions, read-only root): refuse rather than
        # assume exclusivity we could not establish.
        return None
    try:
        _create_lease_excl(path, record)
        return record
    except FileExistsError:
        return None
    except OSError:
        return None


class QueueStore:
    """Atomic file-backed store for queue entries below a runs root."""

    def __init__(self, runs_root: str | Path, config: dict[str, Any] | None = None) -> None:
        self.runs_root = Path(runs_root).expanduser().resolve()
        self._root = _queue_dir(self.runs_root)
        self._config = config

    def _path(self, queue_id: str) -> Path:
        if not _safe_queue_id(queue_id):
            raise ValueError("invalid queue id")
        return self._root / f"{queue_id}.json"

    def _refuse_bad_trio_profile(self, trio: object) -> None:
        """Refuse an enqueue against a configured trio whose profile the ONE
        parser refuses (easybutt0n-440, B1/B2).  See ``create``."""
        if self._config is None or not isinstance(trio, str):
            return
        trios = self._config.get("trios") if isinstance(self._config, dict) else None
        spec = trios.get(trio) if isinstance(trios, dict) else None
        if not isinstance(spec, dict):
            return
        # A config that came through ``queue_config_from_config`` already had
        # every trio profile parsed against its own file's known names; what
        # reaches the store unparsed is a hand-built / hand-edited dict, for
        # which the ambient project-config resolution is the one source.
        for key in ("mcp_profile", "auditor_mcp_profile"):
            if key in spec:
                _trio_profile_value(spec, key, trio=trio)

    def _write(self, entry: QueueEntry) -> None:
        data = entry.to_dict()  # easybutt0n-176: the persisted entry ALWAYS
        if entry.arg_digest:  # carries the digest, even from a list
            data["arg_digest"] = entry.arg_digest
        payload = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2)
        _atomic_bytes_write(self._path(entry.queue_id), payload.encode("utf-8"))

    def create(
        self,
        body: dict[str, Any],
        *,
        observed_addr: str | None = None,
        verified_caller: str | None = None,
        requested_by_claimed: str = "",
        model_fetch: Any = None,
        settings_runtime: Any = None,
    ) -> QueueEntry:
        """Create a queue entry, de-duplicating by ``dedup_key`` when supplied.

        LHH-QUEUE-HOTRELOAD (R6): a body carrying a ``model`` override is
        validated against the backend's live model list through the
        injectable ``model_fetch`` seam (defaulting to the real catalog,
        exactly like the R4 admin routes; a provider that is down refuses
        with a 503-shaped ``HTTPException``, an unknown id with
        ``ValueError`` -> 422).  An override-carrying enqueue (``model``
        and/or a ``roles`` dict) additionally writes one settings-audit row
        after a successful write, and is refused up front when no settings
        store can record it (all-or-nothing -- the audit row is part of the
        change).  Enqueues without either override take none of these paths
        and behave exactly as before: no fetch, no settings-store read, no
        audit row.

        Idempotent-enqueue semantics: when ``dedup_key`` is a non-empty string
        and a non-terminal entry (``pending`` or ``launched``) with the same key
        already exists, that existing entry is returned unchanged instead of
        creating a second one. Two orchestrators (or a retrying client) asking
        for the same work therefore resolve to a single entry, and the
        launcher's ``mark_launched`` pending-guard still ensures that entry is
        launched at most once. A key is freed once its entry reaches a terminal
        state (``done``/``failed``), so reusing the key afterwards creates a
        fresh entry -- a retry. Enqueues without a key behave exactly as before,
        each minting a unique ``q-<hex>`` id.

        ``observed_addr`` and ``verified_caller`` stamp the requester block from
        the server side (task 300): ``observed_addr`` is the client host the REST
        API saw (store-set only), ``verified_caller`` is the task-174 caller the
        API stamped as a proof. Both are store/API-set only -- a caller may not
        supply them, so the block they land in is never the caller's own
        assertion.

        ``requested_by_claimed`` (easybutt0n-440, finding 4) is the CLIENT's own
        ``requested_by`` text, kept aside when the server stamped the VERIFIED
        identity into ``requested_by`` (an ``on_finish = "end"`` enqueue).  It
        is store/API-set only, exactly like the two above: a caller may not
        supply it, so the claim it holds is never the caller's own assertion
        about the proof.

        The requester-block rollout mode (strict vs legacy) is read from
        ``LH_HARNESS_QUEUE_REQUESTER`` at call time (``_queue_requester_mode``),
        so a deploy behind the legacy flag synthesizes the block until the
        external enqueue path sends one; the flag is the documented rollout aid.

        """
        params = _normalize_request(
            body,
            settings_runtime=settings_runtime,
            requested_by_claimed=requested_by_claimed,
        )
        requester = params.get("requester")
        if requester is not None:
            requester = _stamp_requester(requester, observed_addr=observed_addr, verified_caller=verified_caller)
        # R6 preflight, before anything exists: live-list membership for the
        # model override, and a settings store able to record the audit row.
        # Both refusals happen before the dedup lookup too, so an override a
        # caller could never use never resolves to an existing entry.
        model = params.get("model")
        roles = params.get("roles")
        if model is not None:
            _validate_model_live(model, model_fetch)
        audit_store = None
        if model is not None or roles is not None:
            audit_store, store_error = _enqueue_audit_store(settings_runtime)
            if audit_store is None:
                raise _service_unavailable(store_error or _AUDIT_STORE_UNAVAILABLE)
        dedup_key = params.get("dedup_key")
        # Form-like intake (2026-10-11): with no dedup_key collision, a
        # non-terminal entry with the SAME normalized task name is a refused
        # duplicate — the fleet window showed the same task parked twice on
        # different trios because nothing enforced one-live-copy-per-name.
        # Terminal entries never collide (retries/re-slices re-enqueue freely);
        # distinct names never collide even when they share a prefix.
        # An EXPLICIT (non-empty) dedup_key marks deliberate orchestrator work
        # (task 233): after the key check above passes, the name check is
        # skipped — distinct keys on one name are intentional parallel work.
        name = params.get("name")
        # easybutt0n-440 (PR 286 review, B1/B2): an entry is accepted against a
        # trio whose profile somebody wrote only if the ONE parser accepts that
        # profile.  A padded, blank, wrongly typed or unknown trio profile is
        # refused HERE, before the entry exists -- the queue never parks work
        # on a trio that could not launch it, and the refusal carries the
        # reason (a ``ValueError`` -> 422 on the API).  A trio the config does
        # not name is left to the launcher's own "unknown trio" skip, as before;
        # an absent or null profile field is unset, as before.
        self._refuse_bad_trio_profile(params.get("trio"))
        # The entry's fields are pure functions of the request: minted BEFORE the lock.
        queue_id = f"q-{uuid.uuid4().hex[:16]}"
        now = _now()
        arg_digest = compute_arg_digest({**params, "requester": requester})  # easybutt0n-176
        entry = QueueEntry(
            queue_id=queue_id,
            created_at=now,
            updated_at=now,
            requester=requester,
            arg_digest=arg_digest,
            **{key: value for key, value in params.items() if key != "requester"},
        )
        # easybutt0n-176: the lookup, the name check and the write are ONE
        # critical section, so two callers that both missed the lookup mint ONE
        # entry, not two.  The lock covers only these three steps.
        with _enqueue_lock(self._root):
            if dedup_key:
                existing = self._find_non_terminal_by_dedup(dedup_key)
                if existing is not None:
                    # The early return ends the lock too: the second equal one
                    return existing
            if name and not dedup_key:
                dup = self._find_non_terminal_by_name(name)
                if dup is not None:
                    raise DuplicateQueueEntryError(dup)
            self._write(entry)
        # The audit row is OUTSIDE the lock: the settings store is slow and can fail.
        if audit_store is not None:
            _audit_enqueue_overrides(
                audit_store,
                actor=verified_caller or entry.requested_by or "enqueue",
                queue_id=queue_id,
                model=model,
                roles=roles,
            )
        return entry

    def _find_non_terminal_by_dedup(self, dedup_key: str) -> QueueEntry | None:
        """Return the non-terminal entry currently holding ``dedup_key``, if any."""
        for entry in self.list():
            if entry.dedup_key == dedup_key and entry.status in _NON_TERMINAL_STATUS:
                return entry
        return None

    def _find_non_terminal_by_name(self, name: str) -> QueueEntry | None:
        """Return the non-terminal entry whose normalized name matches, if any."""
        wanted = normalize_task_name(name)
        if not wanted:
            return None
        for entry in self.list():
            if entry.status in _NON_TERMINAL_STATUS and normalize_task_name(entry.name) == wanted:
                return entry
        return None

    def list(self) -> list[QueueEntry]:
        entries: list[QueueEntry] = []
        try:
            paths = list(self._root.iterdir())
        except OSError:
            return entries
        for path in paths:
            if not path.is_file() or path.suffix != ".json":
                continue
            entry = self._read_path(path)
            if entry is not None:
                entry._project_arg_digest = False  # easybutt0n-176: the LIST
                entries.append(entry)
        entries.sort(key=lambda item: (-item.priority, item.created_at))
        return entries

    def get(self, queue_id: str) -> QueueEntry | None:
        path = self._path(queue_id)
        return self._read_path(path)

    def get_for_resume(self, queue_id: str) -> QueueEntry | None:
        """Read for a pre-PR resume without hiding an entry's read failure.

        Ordinary queue lookups retain their historical soft-failure behaviour;
        resuming a run whose profile depends on this entry must instead refuse
        when a persisted entry cannot be decoded (easybutt0n-440, B-2).
        """
        path = self._path(queue_id)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise OSError(f"unreadable queue entry {queue_id!r}") from exc
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("queue entry must be a JSON object")
            entry = QueueEntry.from_dict(data)
            if entry.status not in _VALID_STATUS:
                raise ValueError("unknown queue entry status")
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError(f"unreadable queue entry {queue_id!r}") from exc
        return entry

    def _read_path(self, path: Path) -> QueueEntry | None:
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        try:
            entry = QueueEntry.from_dict(data)
        except (TypeError, ValueError):
            return None
        if entry.status not in _VALID_STATUS:
            # Log unknown status instead of dropping
            import logging
            logging.getLogger(__name__).warning(
                f"Ignoring queue entry {path.name} with unknown status: {entry.status}"
            )
            return None
        return entry

    def _is_valid_transition(self, from_status: str, to_status: str) -> bool:
        """Check if a status transition is valid according to the transition table."""
        return (from_status, to_status) in _QUEUE_TRANSITIONS

    def update(self, entry: QueueEntry) -> QueueEntry:
        entry.updated_at = _now()
        self._write(entry)
        return entry

    def delete(self, queue_id: str) -> QueueEntry | None:
        entry = self.get(queue_id)
        if entry is None:
            return None
        try:
            self._path(queue_id).unlink()
        except OSError:
            return None
        return entry

    def set_priority(self, queue_id: str, priority: int) -> QueueEntry | None:
        entry = self.get(queue_id)
        if entry is None:
            return None
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValueError("priority must be an integer")
        entry.priority = priority
        return self.update(entry)

    def mark_launched(self, queue_id: str, run_id: str) -> QueueEntry | None:
        entry = self.get(queue_id)
        if entry is None:
            return None
        if entry.status != "pending":
            raise ValueError("entry is not pending")
        entry.status = "launched"
        entry.run_id = run_id
        entry.launched_at = _now()
        return self.update(entry)

    def mark_done(self, queue_id: str, *, reason: str | None = None) -> QueueEntry | None:
        entry = self.get(queue_id)
        if entry is None:
            return None
        if not self._is_valid_transition(entry.status, "done"):
            raise ValueError(f"invalid transition from {entry.status} to done")
        entry.status = "done"
        if reason is not None:
            entry.reason = reason[:_MAX_QUEUE_REASON_CHARS]
        return self.update(entry)

    def mark_failed(self, queue_id: str, reason: str, *, owed: str | None = None) -> QueueEntry | None:
        """Fail an entry; ``owed`` is the note of a successor still to be made.

        One write for both: a process that dies after it leaves the note, and a
        later pass makes the successor.
        """
        entry = self.get(queue_id)
        if entry is None:
            return None
        if not self._is_valid_transition(entry.status, "failed"):
            raise ValueError(f"invalid transition from {entry.status} to failed")
        entry.status = "failed"
        entry.reason = reason[:_MAX_QUEUE_REASON_CHARS]
        if owed:
            entry.skip_reasons.append(owed)
        return self.update(entry)

    def record_skip(self, queue_id: str, reason: str) -> QueueEntry | None:
        entry = self.get(queue_id)
        if entry is None:
            return None
        # Allow recording skips on pending and failed entries
        if entry.status not in ("pending", "failed"):
            return None
        entry.skip_reasons.append(str(reason)[:_MAX_QUEUE_REASON_CHARS])
        return self.update(entry)

    def record_block(self, queue_id: str) -> QueueEntry | None:
        """Transition an entry from pending to blocked.

        Args:
            queue_id: The ID of the entry to block

        Returns:
            The updated QueueEntry, or None if the entry not found
            or if the transition is invalid
        """
        entry = self.get(queue_id)
        if entry is None:
            return None
        if not self._is_valid_transition(entry.status, "blocked"):
            return None
        entry.status = "blocked"
        return self.update(entry)

    def record_unblock(self, queue_id: str) -> QueueEntry | None:
        """Transition an entry from blocked to pending.

        Args:
            queue_id: The ID of the entry to unblock

        Returns:
            The updated QueueEntry, or None if the entry not found
            or if the transition is invalid
        """
        entry = self.get(queue_id)
        if entry is None:
            return None
        if not self._is_valid_transition(entry.status, "pending"):
            return None
        entry.status = "pending"
        return self.update(entry)

    def requeue(
        self,
        queue_id: str,
        cause: str,
        *,
        not_before: float | None = None,
        wait_reason: str | None = None,
        fallback_trio: str | None = None,
        name_suffix: str = "",
        interrupted_run: str | None = None,
        continue_branch: bool | None = None,
    ) -> QueueEntry | None:
        """Create a successor pending entry for a failed entry.

        Args:
            queue_id: The ID of the failed entry to retry
            cause: The failure cause that triggered the retry
            not_before: Optional epoch seconds before which the launcher must
                not launch the successor (provider-quota backoff)
            wait_reason: Optional label for the wait, shown in the skip reason
            name_suffix: Optional suffix appended to the successor's name, so
                a retry that must be distinguishable from the original task
                (the restart second chance's ``-r1``) is visible in the queue
            interrupted_run: The run id whose worker died with the service, so
                the successor records the lineage of what it continues (task
                easybutt0n-17).  ``None`` on every other retry.
            continue_branch: Force the successor's continuation opt-in on (or
                leave it carrying the original's).  The restart second chance
                sets it when the interrupted run left a pushed branch or an
                open PR behind: the successor must CONTINUE that work rather
                than start a fresh branch (task easybutt0n-17).

        Returns:
            The new successor QueueEntry, or None if the original entry not found

        Raises:
            ValueError: If the original entry is not failed, or if attempt would exceed max_retries
        """
        entry = self.get(queue_id)
        if entry is None:
            return None

        # Load config to get max_retries. `queue_config_from_config` (and
        # `_flatten_queue_table` in config.py) both normalize [queue.capacity]
        # into a dict that always carries `max_retries`, so the default only
        # applies when the store was built with no config at all.
        max_retries = 2  # default
        capacity = self._config.get("capacity") if isinstance(self._config, dict) else None
        if isinstance(capacity, dict):
            max_retries = int(capacity.get("max_retries", 2))

        # An entry's own attempt counts toward the cap: original=attempt 1,
        # first retry=attempt 2, ... so the highest allowed attempt is
        # max_retries + 1.  Refuse when the successor would exceed that cap.
        # Checked before the status guard so a retry loop that keeps asking
        # after exhaustion learns it hit the cap, not just that the successor
        # is (still) pending.
        if entry.attempt > max_retries:
            raise ValueError(f"exceeded max_retries ({max_retries})")

        if entry.status != "failed":
            raise ValueError("can only requeue failed entries")

        # easybutt0n-440: a run that ended WITHOUT asking (on_finish="end")
        # and did not succeed is never retried.  The refusal lives HERE, in
        # the store, so it holds no matter who asks for the successor: the
        # launcher's own classification, the Postgres backend's requeue and
        # any future caller all go through this one place.
        #
        # The reason may carry the offending FILE NAME after a colon
        # ("result_missing: rate_limit_429.json").  Only the leading word
        # of a part counts, so a file that happens to be named like a
        # provider rate limit can never make this end look retryable.
        #
        # The reason the launcher hands over is the JOINED text
        # ("abort_reason | failure_reason | <signals> | run <status>"), so
        # the end reason sits in ONE of the pipe-separated parts, not
        # necessarily in the first one: a run that stalled once and then
        # ran out of rounds ends with "max_rounds | max_rounds |
        # NO_OUTPUT_STALL | run failed" and must not get a successor.
        if _is_end_reason(cause):
            raise ValueError(
                f"not retryable: the run ended without asking ({_end_reason_word(cause)})"
            )

        # Create successor entry. The continuation opt-ins (branch /
        # continue_branch) carry over (task 233): a retried continuation
        # task stays a continuation task, not a fresh one.  The R6 per-task
        # overrides carry over too -- a retry of a task enqueued with a
        # specific model/roles must not silently fall back to trio defaults.
        successor = QueueEntry(
            queue_id=f"q-{uuid.uuid4().hex[:16]}",
            name=f"{entry.name}{name_suffix}" if name_suffix else entry.name,
            task=entry.task,
            workspace=entry.workspace,
            max_rounds=entry.max_rounds,
            trio=fallback_trio or entry.trio,
            priority=entry.priority,
            requested_by=entry.requested_by,
            # easybutt0n-440 (finding 4): the client's own claimed text
            # carries over like the verified name it sits beside -- a retry
            # of an "end" task keeps both halves of who asked.
            requested_by_claimed=entry.requested_by_claimed,
            branch=entry.branch,
            continue_branch=(
                entry.continue_branch if continue_branch is None else bool(continue_branch)
            ),
            interrupted_run=interrupted_run,
            base_check=entry.base_check,
            status="pending",
            retry_of=entry.queue_id,
            attempt=entry.attempt + 1,
            failure_cause=cause,
            created_at=_now(),
            updated_at=_now(),
            dedup_key=None,  # retries must not collide with original dedup_key
            requester=entry.requester,  # the retry carries the same requester identity
            time_limit_minutes=entry.time_limit_minutes,
            model=entry.model,
            roles=copy.deepcopy(entry.roles),
            # The manager carries over: a retry of a task owned by
            # ``overseer1-op`` must not silently fall back to the default
            # manager (GTM-MANAGER-G1-a).
            gtm_manager=entry.gtm_manager,
            # The work-origin block carries over: a retry of work that came
            # from a ticket is still that ticket's work, and the duplicate
            # view must still see it (task easybutt0n-17).  Copied, not
            # shared, so a later edit of one never mutates the other.
            work_origin=copy.deepcopy(entry.work_origin),
            # The finish policy carries over (easybutt0n-440): a retry of a
            # run that was told to finish without asking must not fall back
            # to the approval-and-wait behavior, and a retry must not lose the
            # result files it has to produce.  Copied, not shared.
            on_finish=entry.on_finish,
            result_files=list(entry.result_files),
            # The lost-executor option carries over (easybutt0n-493, slice
            # B2): a retry of a run that was told to ASK before a lost
            # executor restarts must not silently fall back to "continue" --
            # the weaker way.
            on_lost_executor=entry.on_lost_executor,
            not_before=float(not_before) if not_before is not None else None,
            wait_reason=str(wait_reason)[:64] if (not_before is not None and wait_reason) else None,
            arg_digest=entry.arg_digest,  # easybutt0n-176: a retry is the SAME work
        )

        # easybutt0n-176: one failed entry has at most ONE live successor.  The
        # look and the write share the enqueue lock, so callers that ask at the
        # same moment all get the same successor.
        with _enqueue_lock(self._root):
            for other in self.list():
                if other.retry_of == entry.queue_id and other.status in _NON_TERMINAL_STATUS:
                    return self.get(other.queue_id) or other
            self._write(successor)
        return successor

    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {status: 0 for status in _VALID_STATUS}
        for entry in self.list():
            counts[entry.status] = counts.get(entry.status, 0) + 1
        return counts

    # ------------------------------------------------------------------
    # Drain flag — task 242.
    #
    # One JSON file at ``runs_root/queue/drain.json``.  While ``enabled`` is
    # true the launcher launches NOTHING new (the eligibility gate returns a
    # "queue drained" skip for every pending entry) but live runs are never
    # touched — they keep running and keep being promoted to done/failed by
    # the normal reconciliation pass.  The flag lives next to the entries so
    # it survives a service restart: a deploy comes back up drained (new
    # launches still blocked) until an operator explicitly clears it.
    # ``since`` records when the current drain period started and is kept
    # across repeat enable calls so an operator flipping the reason does not
    # re-age an open maintenance window.
    # ------------------------------------------------------------------

    _DRAIN_FILE = "drain.json"

    def _drain_path(self) -> Path:
        return self._root / self._DRAIN_FILE

    def get_drain(self) -> dict[str, Any]:
        """Return the persisted drain state; disabled defaults when absent."""

        state: dict[str, Any] = {"enabled": False, "reason": None, "since": None}
        try:
            raw = self._drain_path().read_text(encoding="utf-8")
        except OSError:
            return state
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return state
        if not isinstance(data, dict):
            return state
        if data.get("enabled") is True:
            reason = data.get("reason")
            since = data.get("since")
            state["enabled"] = True
            state["reason"] = str(reason) if reason is not None else None
            state["since"] = float(since) if isinstance(since, (int, float)) else None
        return state

    def set_drain(self, enabled: bool, reason: str | None = None) -> dict[str, Any]:
        """Persist the drain flag and return the resulting state.

        ``reason`` is operator-facing text bounded to the queue reason limit.
        Disabling clears ``reason``/``since``; a fresh enable starts a new
        ``since`` while a re-enable of an already-drained queue keeps it.
        """

        now = _now()
        bounded_reason = str(reason)[:_MAX_QUEUE_REASON_CHARS] if reason else None
        if enabled:
            previous = self.get_drain()
            since = (
                float(previous["since"])
                if previous.get("enabled") and isinstance(previous.get("since"), (int, float))
                else now
            )
            payload = {
                "enabled": True,
                "reason": bounded_reason,
                "since": since,
                "updated_at": now,
            }
        else:
            payload = {"enabled": False, "reason": None, "since": None, "updated_at": now}
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
        _atomic_bytes_write(self._drain_path(), text.encode("utf-8"))
        return self.get_drain()

    # ------------------------------------------------------------------
    # Shadow (observe) log — task 173.
    #
    # One JSON line per shadow decision, appended to
    # ``runs_root/queue/shadow.jsonl``, rotated daily: once the current day
    # rolls over, the previous day's full file is renamed to
    # ``shadow-<YYYYMMDD>.jsonl`` (UTC, the log is a fleet-wide evidence
    # stream, not a local one) and a fresh ``shadow.jsonl`` starts. The
    # rename happens on append by whichever launcher process observes the
    # day change; the only failure mode is an extra record on the old file,
    # never data loss.
    # ------------------------------------------------------------------

    _SHADOW_LOG = "shadow.jsonl"

    def _rotate_shadow_log(self, today: str) -> None:
        """Rename yesterday's ``shadow.jsonl`` to ``shadow-<day>.jsonl``."""

        current = self._root / self._SHADOW_LOG
        if not current.exists():
            return
        stamp = time.strftime("%Y%m%d", time.gmtime(os.path.getmtime(current)))
        if stamp == today:
            return
        rotated = self._root / f"shadow-{stamp}.jsonl"
        if rotated.exists():
            # A rotated file for that day already exists: append instead of
            # clobbering an evidence stream.
            with current.open("rb") as src, rotated.open("ab") as dst:
                dst.write(src.read())
            current.unlink()
            return
        os.replace(current, rotated)

    def append_shadow_record(self, record: dict[str, Any]) -> None:
        """Append one shadow decision as a single JSON line, rotating daily."""

        today = time.strftime("%Y%m%d", time.gmtime())
        try:
            self._rotate_shadow_log(today)
            line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
            path = self._root / self._SHADOW_LOG
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
        except OSError:
            pass

    def read_shadow_records(self, since: float | None = None) -> list[dict[str, Any]]:
        """Return shadow records with ``ts >= since`` (today's + rotated files).

        Rotated files are named ``shadow-<YYYYMMDD>.jsonl`` and are ordered
        oldest-first by name; today's ``shadow.jsonl`` is last.
        """

        records: list[dict[str, Any]] = []
        candidates = sorted(self._root.glob("shadow-*.jsonl")) + [self._root / self._SHADOW_LOG]
        for path in candidates:
            if not path.is_file():
                continue
            try:
                with path.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            record = json.loads(line)
                        except (json.JSONDecodeError, ValueError):
                            continue
                        if not isinstance(record, dict):
                            continue
                        if since is not None and float(record.get("ts", 0.0)) < since:
                            continue
                        records.append(record)
            except OSError:
                continue
        return records
