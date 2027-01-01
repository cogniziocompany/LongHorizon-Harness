"""Single-family writer lease enforced at the harness effect boundary.

The three paired-runtime families (overseer / infraops / devspecops) share
one lease per family.  Within a family exactly one runtime may cause
mutating effects through the harness at a time.  A quota-exhausted or
stalled holder hands the role to its pair by ``takeover``.  See
``docs/effect-lease.md`` for the model.

This module is the storage + CAS surface, not the wire-level gate.  The
gate is wired in ``webapi/server.py`` for REST and ``mcp_tools.dispatch``
for MCP.  The lease layer is OFF by default; the
``LH_HARNESS_EFFECT_LEASE_ENABLED`` setting must be true for any
mutation to require a lease.

Lease state lives in a small SQLite file the harness creates next to the
settings DB (``<settings.db>.lease.db``).  Every CAS is one
``UPDATE ... WHERE epoch = :observed`` so the race semantics are exactly
the SQL guarantees.

The module is deliberately hermetic: it knows nothing about FastAPI, MCP
JSON-RPC, or HTTP.  Tests inject a path; the wire layer injects a
``LeaseGate`` per app.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Mapping as _MappingABC
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .credential_mask import mask_credentials
from .experience.redact import redact_text

logger = logging.getLogger(__name__)

# The three family names Paxton defined.  Anything else is rejected.
FAMILIES: tuple[str, ...] = ("overseer", "infraops", "devspecops")
_FAMILY_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")

# Default TTL for acquire / renew / takeover.  The pair launches after 2*TTL
# without a renew.
DEFAULT_TTL_SECONDS = 60.0
# Action-id format: a v4 UUID (hex + dashes).  Tight enough to keep client
# bugs out, loose enough to accept any RFC-4122 v4 producer.
_ACTION_ID_RE = re.compile(r"^[0-9a-fA-F-]{32,64}$")
_REASON_MAX = 128

# An undecided action is read in pages of at most this many rows.
_UNDECIDED_LIMIT_MAX = 5000
# The two outcomes an accepted action can have once its effect is over.  A
# NULL outcome means UNKNOWN: the process may have died between the effect and
# the record, so the effect may or may not have happened.
OUTCOMES: frozenset[str] = frozenset({"done", "failed"})
OUTCOME_UNKNOWN = "unknown"
_OUTCOME_REASON_MAX = 200  # the short reason, kept on the same row

# Nesting bound for argument digests: the outermost value is depth 1 and
# every contained mapping, list or tuple adds one.  64 nested containers
# are allowed; a 65th is refused before the store is opened.
_ARGUMENT_DEPTH_MAX = 64

LEASE_DB_SUFFIX = ".lease.db"

ENABLED_ENV = "LH_HARNESS_EFFECT_LEASE_ENABLED"


# ---------------------------------------------------------------- exceptions --


class LeaseError(Exception):
    """Base for the lease layer.  ``code`` is the HTTP-ish status the wire
    layer translates into a response.  ``reason`` is the public tag
    (``stale_epoch``, ``not_holder``, ``unknown_family``, etc.)."""

    code: int = 409

    def __init__(self, reason: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.detail = detail


class UnknownFamily(LeaseError):
    code = 422

    def __init__(self, family: str) -> None:
        super().__init__(
            "unknown_family",
            f"family {family!r} is not one of {sorted(FAMILIES)}",
            family=family,
        )


class MalformedActionId(LeaseError):
    code = 422

    def __init__(self, action_id: Any) -> None:
        super().__init__(
            "malformed_action_id",
            f"action_id must match {_ACTION_ID_RE.pattern}",
            action_id=str(action_id)[:64],
        )


class NotHolder(LeaseError):
    code = 409

    def __init__(self, family: str, expected_holder: str, observed_holder: str) -> None:
        super().__init__(
            "not_holder",
            f"caller {expected_holder!r} is not the holder of family {family!r} "
            f"(observed holder: {observed_holder!r})",
            family=family,
            expected_holder=expected_holder,
            observed_holder=observed_holder,
        )


class StaleEpoch(LeaseError):
    code = 409

    def __init__(self, family: str, observed_epoch: int, current_epoch: int) -> None:
        super().__init__(
            "stale_epoch",
            f"caller presented epoch {observed_epoch} for family {family!r} "
            f"but the current epoch is {current_epoch}",
            family=family,
            observed_epoch=observed_epoch,
            current_epoch=current_epoch,
        )


class ExpiredLease(LeaseError):
    code = 409

    def __init__(self, family: str, observed_epoch: int, expires_at: float) -> None:
        super().__init__(
            "expired_lease",
            f"lease for family {family!r} expired",
            family=family,
            observed_epoch=observed_epoch,
            expires_at=expires_at,
        )


class MissingLease(LeaseError):
    code = 409

    def __init__(self, family: str) -> None:
        super().__init__(
            "missing_lease",
            f"no lease is held for family {family!r}; the holder must acquire first",
            family=family,
        )


class LeaseTaken(LeaseError):
    """An acquire found the slot held by someone who is not the caller."""

    code = 409

    def __init__(self, family: str, observed_holder: str, observed_epoch: int) -> None:
        super().__init__(
            "lease_taken",
            f"family {family!r} is held by {observed_holder!r} (epoch {observed_epoch})",
            family=family,
            observed_holder=observed_holder,
            observed_epoch=observed_epoch,
        )


class PairOnly(LeaseError):
    """A takeover from outside the holder/pair relationship."""

    code = 409

    def __init__(self, family: str, caller: str, holder: str, reason: str) -> None:
        super().__init__(
            "pair_only",
            f"only the pair of {holder!r} may take over family {family!r} for {reason!r}",
            family=family,
            caller=caller,
            holder=holder,
            reason=reason,
        )


class EvidenceRequired(LeaseError):
    code = 409

    def __init__(self, family: str, reason: str) -> None:
        super().__init__(
            "evidence_required",
            f"takeover of family {family!r} for reason {reason!r} requires evidence",
            family=family,
            reason=reason,
        )


class ActionConflict(LeaseError):
    """An action id was recorded before with a DIFFERENT argument digest.
    The first receipt stands; nothing is written on the conflict."""

    code = 409

    def __init__(self, action_id: str) -> None:
        super().__init__(
            "action_conflict",
            "this action_id was already accepted with different arguments",
            action_id=action_id,
        )


class UnreadableArguments(LeaseError):
    """The arguments (or a receipt) are not a value the digest walk
    accepts.  The message names no value and the exception carries no
    chain back into the caller's data."""

    code = 400

    def __init__(self) -> None:
        super().__init__(
            "unreadable_arguments",
            "arguments are not a JSON-safe value",
        )


# ----------------------------------------------------------------- the record --


@dataclass(frozen=True)
class LeaseRecord:
    family: str
    holder: str
    epoch: int
    acquired_at: float
    expires_at: float
    reason: str

    def public_dict(self) -> dict[str, object]:
        return {
            "family": self.family,
            "holder": self.holder,
            "epoch": self.epoch,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "reason": self.reason,
        }


# ---------------------------------------------------------------- the store --


class LeaseStore:
    """SQLite-backed lease storage.  One row per family.

    The CAS contract on every mutator: ``UPDATE family SET ... WHERE
    family = :family AND epoch = :observed``.  Concurrent CAS attempts
    race on the same row; SQLite serializes writers, the second one
    sees ``rowcount == 0`` and fails.  There is no application-level
    lock.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = os.fspath(path)
        self._init()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self) -> None:
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(parent, 0o700)
        new = not os.path.exists(self.path)
        if new:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
        with contextlib.suppress(OSError):
            os.chmod(self.path, 0o600)
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lease (
                    family TEXT PRIMARY KEY,
                    holder TEXT NOT NULL,
                    epoch INTEGER NOT NULL,
                    acquired_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    reason TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS lease_action (
                    family TEXT NOT NULL,
                    caller TEXT NOT NULL,
                    action_id TEXT NOT NULL,
                    accepted_at REAL NOT NULL,
                    receipt_json TEXT NOT NULL,
                    outcome TEXT,
                    finished_at REAL,
                    outcome_reason TEXT,
                    arg_digest TEXT,
                    PRIMARY KEY (family, caller, action_id)
                    );
                CREATE INDEX IF NOT EXISTS idx_lease_action_accepted
                    ON lease_action (accepted_at);
                """
            )
            self._upgrade_schema(conn)

    @staticmethod
    def _upgrade_schema(conn: sqlite3.Connection) -> None:
        """Add the outcome columns and ``arg_digest`` to a store file
        created before them.  ``ALTER TABLE ... ADD COLUMN`` keeps the
        rows (NULL = unknown; for ``arg_digest`` NULL marks a row
        recorded before arguments were bound)."""
        present = {r["name"] for r in conn.execute("PRAGMA table_info(lease_action)")}
        for column, decl in (
            ("outcome", "TEXT"),
            ("finished_at", "REAL"),
            ("outcome_reason", "TEXT"),
            ("arg_digest", "TEXT"),
        ):
            if column in present:
                continue
            try:
                conn.execute(f"ALTER TABLE lease_action ADD COLUMN {column} {decl}")
            except sqlite3.OperationalError as exc:
                # Another process added it between our read and our ALTER.
                if "duplicate column name" not in str(exc).lower():
                    raise

    # ------------------------------------------------------ read helpers --
    def get(self, family: str, *, now: float | None = None) -> LeaseRecord | None:
        if family not in FAMILIES:
            raise UnknownFamily(family)
        cur = time.time() if now is None else now
        with self._conn() as conn:
            row = conn.execute(
                "SELECT family, holder, epoch, acquired_at, expires_at, reason "
                "FROM lease WHERE family = ?",
                (family,),
            ).fetchone()
        if row is None:
            return None
        return LeaseRecord(
            family=row["family"],
            holder=row["holder"],
            epoch=row["epoch"],
            acquired_at=row["acquired_at"],
            expires_at=row["expires_at"],
            reason=row["reason"],
        )

    # ------------------------------------------------------ write helpers --
    def acquire(
        self,
        family: str,
        holder: str,
        *,
        reason: str,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        now: float | None = None,
    ) -> LeaseRecord:
        if family not in FAMILIES:
            raise UnknownFamily(family)
        _validate_holder(holder)
        _validate_reason(reason)
        cur = time.time() if now is None else now
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT family, holder, epoch, expires_at FROM lease WHERE family = ?",
                    (family,),
                ).fetchone()
                if row is None:
                    new_epoch = 1
                    conn.execute(
                        "INSERT INTO lease(family, holder, epoch, acquired_at, expires_at, reason) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (family, holder, new_epoch, cur, cur + ttl_seconds, reason),
                    )
                    return LeaseRecord(
                        family=family,
                        holder=holder,
                        epoch=new_epoch,
                        acquired_at=cur,
                        expires_at=cur + ttl_seconds,
                        reason=reason,
                    )
                if row["expires_at"] > cur:
                    raise LeaseTaken(
                        family=family,
                        observed_holder=row["holder"],
                        observed_epoch=row["epoch"],
                    )
                # Expired slot: bump the epoch and take it.
                new_epoch = row["epoch"] + 1
                conn.execute(
                    "UPDATE lease SET holder = ?, epoch = ?, acquired_at = ?, "
                    "expires_at = ?, reason = ? "
                    "WHERE family = ? AND epoch = ?",
                    (holder, new_epoch, cur, cur + ttl_seconds, reason, family, row["epoch"]),
                )
            finally:
                conn.execute("COMMIT")
        return LeaseRecord(
            family=family,
            holder=holder,
            epoch=new_epoch,
            acquired_at=cur,
            expires_at=cur + ttl_seconds,
            reason=reason,
        )

    def renew(
        self,
        family: str,
        holder: str,
        *,
        observed_epoch: int,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        now: float | None = None,
    ) -> LeaseRecord:
        if family not in FAMILIES:
            raise UnknownFamily(family)
        _validate_holder(holder)
        _validate_epoch(observed_epoch)
        cur = time.time() if now is None else now
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT family, holder, epoch, expires_at FROM lease WHERE family = ?",
                    (family,),
                ).fetchone()
                if row is None:
                    raise MissingLease(family)
                if row["holder"] != holder:
                    raise NotHolder(
                        family=family,
                        expected_holder=holder,
                        observed_holder=row["holder"],
                    )
                if row["epoch"] != observed_epoch:
                    raise StaleEpoch(
                        family=family,
                        observed_epoch=observed_epoch,
                        current_epoch=row["epoch"],
                    )
                if row["expires_at"] <= cur:
                    raise ExpiredLease(
                        family=family,
                        observed_epoch=observed_epoch,
                        expires_at=row["expires_at"],
                    )
                new_expires = cur + ttl_seconds
                conn.execute(
                    "UPDATE lease SET acquired_at = ?, expires_at = ?, reason = 'renew' "
                    "WHERE family = ? AND epoch = ?",
                    (cur, new_expires, family, observed_epoch),
                )
            finally:
                conn.execute("COMMIT")
        return LeaseRecord(
            family=family,
            holder=holder,
            epoch=observed_epoch,
            acquired_at=cur,
            expires_at=new_expires,
            reason="renew",
        )

    def release(
        self,
        family: str,
        holder: str,
        *,
        observed_epoch: int,
        now: float | None = None,
    ) -> None:
        if family not in FAMILIES:
            raise UnknownFamily(family)
        _validate_holder(holder)
        _validate_epoch(observed_epoch)
        cur = time.time() if now is None else now
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT family, holder, epoch, expires_at FROM lease WHERE family = ?",
                    (family,),
                ).fetchone()
                if row is None:
                    raise MissingLease(family)
                if row["holder"] != holder:
                    raise NotHolder(
                        family=family,
                        expected_holder=holder,
                        observed_holder=row["holder"],
                    )
                if row["epoch"] != observed_epoch:
                    raise StaleEpoch(
                        family=family,
                        observed_epoch=observed_epoch,
                        current_epoch=row["epoch"],
                    )
                conn.execute("DELETE FROM lease WHERE family = ? AND epoch = ?", (family, observed_epoch))
            finally:
                conn.execute("COMMIT")

    def takeover(
        self,
        family: str,
        new_holder: str,
        *,
        observed_epoch: int,
        reason: str,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        now: float | None = None,
    ) -> LeaseRecord:
        """Take the lease for the pair runtime.

        ``observed_epoch`` MUST equal the holder's current epoch at the
        moment the takeover started.  Concurrent takeover attempts race
        on the same row and the second one fails with ``StaleEpoch`` --
        exactly one wins.

        The pair is determined by ``[callers].<name>.pair``; the gate
        calls this only after that policy is checked.  ``reason`` MUST
        be one of ``expired``, ``quota``, ``timeout``, ``operator``.
        Evidence is supplied as the boolean ``quota_evidence`` /
        ``timeout_evidence`` kwargs and the gate decides whether the
        threshold is met.
        """
        if family not in FAMILIES:
            raise UnknownFamily(family)
        _validate_holder(new_holder)
        _validate_reason(reason)
        _validate_epoch(observed_epoch)
        cur = time.time() if now is None else now
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT family, holder, epoch, expires_at FROM lease WHERE family = ?",
                    (family,),
                ).fetchone()
                if row is None:
                    raise MissingLease(family)
                if row["epoch"] != observed_epoch:
                    raise StaleEpoch(
                        family=family,
                        observed_epoch=observed_epoch,
                        current_epoch=row["epoch"],
                    )
                new_epoch = observed_epoch + 1
                cur_row = conn.execute(
                    "UPDATE lease SET holder = ?, epoch = ?, acquired_at = ?, "
                    "expires_at = ?, reason = ? "
                    "WHERE family = ? AND epoch = ?",
                    (
                        new_holder,
                        new_epoch,
                        cur,
                        cur + ttl_seconds,
                        reason,
                        family,
                        observed_epoch,
                    ),
                )
                if cur_row.rowcount != 1:
                    raise StaleEpoch(
                        family=family,
                        observed_epoch=observed_epoch,
                        current_epoch=row["epoch"],
                    )
            finally:
                conn.execute("COMMIT")
        return LeaseRecord(
            family=family,
            holder=new_holder,
            epoch=new_epoch,
            acquired_at=cur,
            expires_at=cur + ttl_seconds,
            reason=reason,
        )

    # ----------------------------------------------------- idempotency --
    def record_action(
        self,
        *,
        family: str,
        caller: str,
        action_id: str,
        receipt: dict[str, object],
        now: float | None = None,
        arguments: Any = None,
    ) -> dict[str, object]:
        """Record one accepted action, bound to the digest of its
        arguments, and return the ORIGINAL receipt if
        ``(family, caller, action_id)`` was previously recorded with the
        SAME digest.

        ``arguments`` defaults to ``None``, which is a valid value: its
        digest is the digest of ``null``.  Callers that pass nothing
        behave as before.  The digest is computed, and the receipt is
        checked with the same walk, BEFORE the store is opened: an
        unreadable argument or receipt (``UnreadableArguments``) never
        touches the database file.

        Inside ONE transaction (``BEGIN IMMEDIATE``) the row is read and
        decided:

        * absent: insert it with ``arg_digest`` and return the receipt;
        * present, same digest: return the STORED receipt, not the
          caller's;
        * present, another digest: ``ActionConflict`` -- nothing is
          written, the stored receipt stands;
        * present, ``arg_digest`` NULL (a row recorded before arguments
          were bound): ``arguments=None`` returns the stored receipt,
          any other ``arguments`` raises ``ActionConflict``; the old row
          is never filled in afterwards.

        A stored ``receipt_json`` that no longer parses to a JSON mapping
        (the defects D3/D4) raises ``LeaseError``, reason
        ``unreadable_receipt``, code 409, in every case above; the
        caller's receipt is never returned in its place.  Digests are
        compared as strings; arguments and receipts are never compared
        with ``==``.
        """
        if family not in FAMILIES:
            raise UnknownFamily(family)
        if not _ACTION_ID_RE.match(action_id or ""):
            raise MalformedActionId(action_id)
        # BEFORE the store is opened: the digest of the arguments and the
        # same-walk check of the receipt.  ``arguments=None`` is valid and
        # has the digest of null.
        digest = argument_digest(arguments)
        _check_receipt(receipt)
        cur = time.time() if now is None else now
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT receipt_json, arg_digest FROM lease_action "
                    "WHERE family = ? AND caller = ? AND action_id = ?",
                    (family, caller, action_id),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO lease_action"
                        "(family, caller, action_id, accepted_at, receipt_json, arg_digest) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            family,
                            caller,
                            action_id,
                            cur,
                            json.dumps(receipt, sort_keys=True),
                            digest,
                        ),
                    )
                    return receipt
                try:
                    stored = json.loads(existing["receipt_json"])
                except (TypeError, ValueError):
                    stored = None
                if not isinstance(stored, dict):
                    # D3/D4: a stored receipt that does not parse to a JSON
                    # mapping.  The caller's receipt is never returned in
                    # its place; the row is left alone.
                    raise LeaseError(
                        "unreadable_receipt",
                        "the stored receipt is not a JSON mapping",
                        action_id=action_id,
                    )
                if existing["arg_digest"] is None:
                    # An old row, recorded before arguments were bound.
                    if arguments is None:
                        return stored
                    raise ActionConflict(action_id)
                if existing["arg_digest"] == digest:
                    return stored
                raise ActionConflict(action_id)
            finally:
                conn.execute("COMMIT")

    def look_up_action(
        self,
        *,
        family: str,
        caller: str,
        action_id: str,
    ) -> dict[str, object] | None:
        """Return the previously recorded receipt, or None."""
        if family not in FAMILIES:
            raise UnknownFamily(family)
        if not _ACTION_ID_RE.match(action_id or ""):
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM lease_action "
                "WHERE family = ? AND caller = ? AND action_id = ?",
                (family, caller, action_id),
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["receipt_json"])
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------ outcome --
    def record_outcome(
        self, *, family: str, caller: str, action_id: str, outcome: str,
        reason: str | None = None, now: float | None = None,
    ) -> str:
        """Record the outcome of one accepted action, after its effect.
        The row is written *before* the effect, so a crash between the
        effect and the record could not say whether it happened.
        ``outcome`` MUST be ``"done"`` or ``"failed"``; ``reason`` is an
        optional note of at most 200 characters, kept on the same row so
        the outcome column holds exactly "done", "failed" or NULL.
        Only the row of that ``(family, caller, action_id)`` is touched,
        and only from a NULL outcome: the *same* outcome again is accepted
        and changes nothing, a *different* one is refused (``LeaseError``,
        reason ``outcome_conflict``).
        WHO MUST CALL THIS: whoever ran the effect -- the gate when it
        runs the effect itself (``LeaseGate.run_effect``), otherwise the
        caller that ran the effect, which MUST call this afterwards or
        the outcome stays UNKNOWN.
        """
        if family not in FAMILIES:
            raise UnknownFamily(family)
        if not _ACTION_ID_RE.match(action_id or ""):
            raise MalformedActionId(action_id)
        if outcome not in OUTCOMES:
            raise LeaseError("unknown_outcome", f"outcome {outcome!r} must be one of {sorted(OUTCOMES)}")
        if reason is not None and (not isinstance(reason, str) or len(reason) > _OUTCOME_REASON_MAX):
            raise ValueError(f"reason must be a string of at most {_OUTCOME_REASON_MAX} characters")
        cur = time.time() if now is None else now
        detail = {"family": family, "caller": caller, "action_id": action_id}
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT outcome FROM lease_action WHERE family = ? AND caller = ? AND action_id = ?",
                    (family, caller, action_id)).fetchone()
                if row is None:
                    raise LeaseError("unknown_action", f"no accepted action {action_id!r}", **detail)
                recorded = row["outcome"]
                if recorded is not None and recorded != outcome:
                    raise LeaseError(
                        "outcome_conflict",
                        f"action {action_id!r} already has outcome {recorded!r}; refusing {outcome!r}",
                        recorded=recorded, offered=outcome, **detail)
                if recorded is None:
                    conn.execute(
                        "UPDATE lease_action SET outcome = ?, finished_at = ?, outcome_reason = ? "
                        "WHERE family = ? AND caller = ? AND action_id = ? AND outcome IS NULL",
                        (outcome, cur, reason, family, caller, action_id))
            finally:
                conn.execute("COMMIT")
        return outcome

    def outcome_of(self, *, family: str, caller: str, action_id: str) -> str:
        """Return the recorded outcome, or ``"unknown"``: never recorded
        means the process may have died between effect and record."""
        value = self._outcome_column("outcome", family, caller, action_id)
        return OUTCOME_UNKNOWN if value is None else value

    def reason_of(self, *, family: str, caller: str, action_id: str) -> str | None:
        """Return the short reason recorded with the outcome, or None."""
        return self._outcome_column("outcome_reason", family, caller, action_id)

    def _outcome_column(self, column: str, family: str, caller: str, action_id: str) -> str | None:
        if family not in FAMILIES:
            raise UnknownFamily(family)
        if not _ACTION_ID_RE.match(action_id or ""):
            return None
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {column} FROM lease_action WHERE family = ? AND caller = ? AND action_id = ?",
                (family, caller, action_id)).fetchone()
        return None if row is None else row[column]

    # ------------------------------------------------------- reconciliation --
    def undecided_actions(
        self, *, family: str | None = None, repeatable: bool = True,
        limit: int = 500,
    ) -> list[dict[str, object]]:
        """List the accepted actions whose outcome was never written,
        oldest first: what a process that died between an effect and its
        record leaves behind.  Every other reader needs the action id
        first; this one answers "which actions are open at all".

        Each row IS the ``claim`` shape of
        ``effect_reconciliation.reconcile_effect`` (easybutt0n-177): the
        recorded outcome (``None`` here, by construction) and the caller's
        repeatability declaration, which the STORE does not know and must
        be given.  It reads, decides nothing and replays nothing.  A row
        is not a fault: a live effect may still be running.
        """
        if family is not None and family not in FAMILIES:
            raise UnknownFamily(family)
        if type(repeatable) is not bool:
            raise ValueError("repeatable must be exactly bool")
        if type(limit) is not int or not 1 <= limit <= _UNDECIDED_LIMIT_MAX:
            raise ValueError(f"limit must be an int from 1 to {_UNDECIDED_LIMIT_MAX}")
        sql = ("SELECT family, caller, action_id, accepted_at, outcome FROM lease_action "
               "WHERE outcome IS NULL")
        params: tuple[object, ...] = ()
        if family is not None:
            sql += " AND family = ?"
            params = (family,)
        sql += " ORDER BY accepted_at, family, caller, action_id LIMIT ?"
        with self._conn() as conn:
            rows = conn.execute(sql, params + (limit,)).fetchall()
        return [{"family": r["family"], "caller": r["caller"], "action_id": r["action_id"],
                 "accepted_at": r["accepted_at"], "outcome": r["outcome"],
                 "repeatable": repeatable} for r in rows]

    def undecided_page(
        self, *, family: str | None = None, repeatable: bool = True,
        limit: int = 500, after: tuple[float, str, str, str] | None = None,
    ) -> dict[str, object]:
        """One PAGE of ``undecided_actions``, with whether the list was cut.

        ``undecided_actions`` answers a plain list, so a caller that gets
        exactly ``limit`` rows cannot tell a whole list from a cut one
        (review 8271919066: 500 of 501).  This reader asks for ``limit + 1``
        in the SAME statement that returns the page and drops the extra
        row, so ``more`` is right at every limit, the largest included:
        a reader that asked for one more itself would be refused there.
        It is ONE read: the page and ``more`` cannot disagree.

        ``after`` is the ``next`` key of the page before it.  The order
        ends on the primary key, so that key names exactly one row and the
        next page starts at its neighbour: a row accepted between two pages
        is neither skipped nor read twice, whatever its timestamp.  The
        rows are the ``claim`` shape, as ``undecided_actions`` returns them.
        It reads, decides nothing and replays nothing.
        """
        if family is not None and family not in FAMILIES:
            raise UnknownFamily(family)
        if type(repeatable) is not bool:
            raise ValueError("repeatable must be exactly bool")
        if type(limit) is not int or not 1 <= limit <= _UNDECIDED_LIMIT_MAX:
            raise ValueError(f"limit must be an int from 1 to {_UNDECIDED_LIMIT_MAX}")
        if after is not None and (
                not isinstance(after, tuple) or len(after) != 4
                or type(after[0]) not in (int, float)
                or not all(type(part) is str for part in after[1:])):
            raise ValueError("after must be the next key of the page before it")
        sql = ("SELECT family, caller, action_id, accepted_at, outcome FROM lease_action "
               "WHERE outcome IS NULL")
        params: list[object] = []
        if family is not None:
            sql += " AND family = ?"
            params.append(family)
        if after is not None:
            sql += (" AND (accepted_at, family, caller, action_id) > (?, ?, ?, ?)")
            params.extend(after)
        sql += " ORDER BY accepted_at, family, caller, action_id LIMIT ?"
        params.append(limit + 1)
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        page = [{"family": r["family"], "caller": r["caller"], "action_id": r["action_id"],
                 "accepted_at": r["accepted_at"], "outcome": r["outcome"],
                 "repeatable": repeatable} for r in rows]
        last = rows[-1] if more and rows else None
        return {"rows": page, "more": more,
                "next": None if last is None else (
                    last["accepted_at"], last["family"], last["caller"], last["action_id"])}


# ----------------------------------------------------------------- the gate --


@dataclass(frozen=True)
class CheckResult:
    """Result of a gate check on a mutating call."""

    accept: bool
    family: str
    holder: str
    epoch: int
    action_id: str
    receipt: dict[str, object] | None = None
    reason: str | None = None
    http_status: int = 200
    deny_reason: str | None = None
    outcome: str = OUTCOME_UNKNOWN  # "done", "failed", or "unknown"


class LeaseGate:
    """The wire-level gate.  Holds a ``LeaseStore`` and the runtime-id
    ↔ family ↔ pair mapping.  Stateless apart from the store."""

    def __init__(
        self,
        store: LeaseStore,
        *,
        family_map: Mapping[str, str] | None = None,
        pair_map: Mapping[str, str] | None = None,
    ) -> None:
        self.store = store
        self._family_map: dict[str, str] = dict(family_map or {})
        self._pair_map: dict[str, str] = dict(pair_map or {})
        self._lock = threading.Lock()

    # ------------------------------------------------------------- mapping --
    def declare_caller(
        self,
        caller: str,
        *,
        family: str,
        pair: str | None = None,
    ) -> None:
        """Bind a runtime id to its family (and optionally its pair)."""
        if family not in FAMILIES:
            raise UnknownFamily(family)
        if not _CALLER_RE.match(caller):
            raise ValueError(f"caller {caller!r} must match {_CALLER_RE.pattern}")
        with self._lock:
            self._family_map[caller] = family
            if pair is not None:
                if not _CALLER_RE.match(pair):
                    raise ValueError(f"pair {pair!r} must match {_CALLER_RE.pattern}")
                self._pair_map[caller] = pair

    def family_for(self, caller: str) -> str | None:
        return self._family_map.get(caller)

    def pair_for(self, caller: str) -> str | None:
        return self._pair_map.get(caller)

    # ----------------------------------------------------------- check --
    def check(
        self,
        *,
        caller: str,
        family: str,
        observed_epoch: int | None,
        action_id: str | None,
        arguments: Any = None,
        now: float | None = None,
    ) -> CheckResult:
        """Check whether ``caller`` may cause an effect in ``family``.

        ``observed_epoch`` and ``action_id`` may be None (legacy callers
        that have not yet been upgraded).  When they are None and the
        caller's family does not match ``family``, the call is refused
        with ``stale_epoch`` (``epoch=0``).  When ``action_id`` is
        missing we mint a fresh UUID v4 so the call is still recorded.
        """
        cur = time.time() if now is None else now
        if family not in FAMILIES:
            raise UnknownFamily(family)
        if observed_epoch is not None and not _validate_epoch_value(observed_epoch):
            raise StaleEpoch(
                family=family,
                observed_epoch=observed_epoch,
                current_epoch=0,
            )
        record = self.store.get(family)
        if record is None:
            raise MissingLease(family)
        if record.holder != caller:
            raise NotHolder(
                family=family,
                expected_holder=caller,
                observed_holder=record.holder,
            )
        if observed_epoch is None or observed_epoch != record.epoch:
            raise StaleEpoch(
                family=family,
                observed_epoch=observed_epoch or 0,
                current_epoch=record.epoch,
            )
        if record.expires_at <= cur:
            raise ExpiredLease(
                family=family,
                observed_epoch=record.epoch,
                expires_at=record.expires_at,
            )
        receipt_id = action_id or str(uuid.uuid4())
        if action_id and not _ACTION_ID_RE.match(action_id):
            raise MalformedActionId(action_id)
        receipt = {
            "ok": True,
            "action_id": receipt_id,
            "family": family,
            "holder": record.holder,
            "epoch": record.epoch,
            "accepted_at": cur,
        }
        receipt = self.store.record_action(
            family=family,
            caller=caller,
            action_id=receipt_id,
            receipt=receipt,
            arguments=arguments,
            now=cur,
        )
        return CheckResult(
            accept=True,
            family=family,
            holder=record.holder,
            epoch=record.epoch,
            action_id=receipt_id,
            receipt=receipt,
            outcome=self.store.outcome_of(family=family, caller=caller, action_id=receipt_id),
        )

    def run_effect(
        self, *, caller: str, family: str, observed_epoch: int | None,
        action_id: str | None, effect: Callable[[], Any],
        reason: str | None = None, now: float | None = None,
    ) -> tuple[CheckResult, Any]:
        """Accept the action, run the effect, then record its outcome.
        An exception raised by the effect is recorded as ``failed`` and
        re-raised, never swallowed.  A failed WRITE of the outcome never
        hides the effect's result: it is logged, and the result stands.
        """
        result = self.check(
            caller=caller, family=family, observed_epoch=observed_epoch,
            action_id=action_id, now=now)

        def write(outcome: str, why: str | None) -> None:
            try:
                self.store.record_outcome(
                    family=family, caller=caller, action_id=result.action_id,
                    outcome=outcome, reason=why, now=now)
            except Exception:  # noqa: BLE001 - the effect's result must stand
                logger.exception("effect-lease outcome write failed family=%s caller=%s "
                                 "action_id=%s outcome=%s", family, caller, result.action_id, outcome)

        try:
            value = effect()
        except BaseException as exc:
            write("failed", _failure_reason(exc))
            raise
        write("done", reason)
        return result, value

    def replay(
        self,
        *,
        caller: str,
        family: str,
        action_id: str,
    ) -> dict[str, object] | None:
        """Return the original receipt for a known action id, or None."""
        return self.store.look_up_action(family=family, caller=caller, action_id=action_id)


# --------------------------------------------------------------------- env --


def is_enabled() -> bool:
    """The single switch consulted by every gate path."""
    return os.environ.get(ENABLED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


# ------------------------------------------------------------------ helpers --


_CALLER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def _failure_reason(exc: BaseException) -> str:
    """The stored reason of a failed effect: masked, on one line, cut last.

    Cutting first could leave the front half of a key that no rule matches.
    """
    name = type(exc).__name__
    try:
        text = " ".join(redact_text(mask_credentials(str(exc))).split())
    except Exception:  # noqa: BLE001 - the effect's own exception must arrive
        text = "message not readable"
    return f"{name}: {text}"[:_OUTCOME_REASON_MAX]


def _validate_holder(holder: str) -> None:
    if not isinstance(holder, str) or not _CALLER_RE.fullmatch(holder):
        raise ValueError(f"holder {holder!r} must match {_CALLER_RE.pattern}")


def _validate_epoch(epoch: int) -> None:
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 1:
        raise ValueError(f"epoch {epoch!r} must be a positive integer")


def _validate_epoch_value(epoch: Any) -> bool:
    return isinstance(epoch, int) and not isinstance(epoch, bool) and epoch >= 1


def _validate_reason(reason: str) -> None:
    if not isinstance(reason, str) or not reason or len(reason) > _REASON_MAX or "\n" in reason:
        raise ValueError(f"reason must be 1..{_REASON_MAX} characters on one line")


# ------------------------------------------------------- argument digest --


def _check_argument(value: Any, depth: int, on_path: set[int]) -> None:
    """Walk one value and prove it is digestable, or raise.

    Allowed: None, str, bool, int, a finite float, a mapping whose keys
    are all str, a list, a tuple.  The scalars are checked by EXACT type
    (``type(value) is str`` and friends, never ``isinstance``) because a
    subclass may lie when it is compared or encoded.  The outermost value
    is depth 1; each contained mapping, list or tuple adds one, and a
    container found deeper than ``_ARGUMENT_DEPTH_MAX`` refuses.  A
    container whose ``id`` is already on the path is a cycle.  Every
    refusal is a plain ``ValueError``; ``argument_digest`` turns EVERY
    error of this walk into one ``UnreadableArguments``.
    """
    if value is None:
        return
    t = type(value)
    if t is str:
        # A lone surrogate would make json.dumps raise a raw error;
        # refuse it in the walk instead.
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            raise ValueError("string contains a lone surrogate")
        return
    if t is bool or t is int:
        return
    if t is float:
        if not math.isfinite(value):
            raise ValueError("float is not finite")
        return
    if t in (list, tuple) or isinstance(value, _MappingABC):
        if depth > _ARGUMENT_DEPTH_MAX:
            raise ValueError("nesting is too deep")
        ident = id(value)
        if ident in on_path:
            raise ValueError("value contains a cycle")
        on_path.add(ident)
        try:
            if t in (list, tuple):
                for item in value:
                    _check_argument(item, depth + 1, on_path)
            else:
                for key, item in value.items():
                    if type(key) is not str:
                        raise ValueError("mapping key is not a str")
                    _check_argument(item, depth + 1, on_path)
        finally:
            on_path.discard(ident)
        return
    raise ValueError(f"type {t.__name__} is not allowed")


def argument_digest(arguments: Any) -> str:
    """64 lowercase hex: the sha256 of the canonical JSON of a checked
    value.

    The value is checked first (``_check_argument``) and then dumped with
    ``sort_keys=True, separators=(",", ":"), allow_nan=False``: a list and
    a tuple with the same items share one digest, key order does not
    matter, and 1 / 1.0 / True have three different digests.  A single
    outer place turns EVERY error of the check or of the dump into
    ``UnreadableArguments`` -- a lock, a generator, a spent iterator, a
    set, bytes, a cycle, nesting deeper than 64, a non-str key, NaN,
    infinity, a mapping whose methods raise, a lone surrogate.  The
    error is noted in one place and the ``UnreadableArguments`` is
    raised AFTER the except block, so neither ``__cause__`` nor
    ``__context__`` carries anything of the caller and the message
    names no value.
    """
    unreadable = False
    try:
        _check_argument(arguments, 1, set())
        canonical = json.dumps(
            arguments, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except Exception:
        unreadable = True
    if unreadable:
        raise UnreadableArguments()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _check_receipt(receipt: Any) -> None:
    """Check a receipt with the same walk as the arguments: it must be a
    mapping and its contents must be digestable.  Like
    ``argument_digest``, one outer place turns every error into
    ``UnreadableArguments``, raised AFTER the except block so neither
    ``__cause__`` nor ``__context__`` carries anything of the caller.
    """
    unreadable = False
    try:
        if not isinstance(receipt, _MappingABC):
            raise ValueError("receipt is not a mapping")
        _check_argument(receipt, 1, set())
        json.dumps(receipt, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except Exception:
        unreadable = True
    if unreadable:
        raise UnreadableArguments()


__all__ = [
    "FAMILIES",
    "DEFAULT_TTL_SECONDS",
    "LEASE_DB_SUFFIX",
    "ENABLED_ENV",
    "LeaseError",
    "UnknownFamily",
    "MalformedActionId",
    "NotHolder",
    "StaleEpoch",
    "ExpiredLease",
    "MissingLease",
    "LeaseTaken",
    "PairOnly",
    "EvidenceRequired",
    "ActionConflict",
    "UnreadableArguments",
    "LeaseRecord",
    "LeaseStore",
    "LeaseGate",
    "CheckResult",
    "OUTCOMES",
    "OUTCOME_UNKNOWN",
    "argument_digest",
    "is_enabled",
]