"""V1.5 T4.2 F1: durable occurrence journal and acknowledgement cursor.

A single-writer, local-only journal below one root: ``occurrences.jsonl``
holds reference-only occurrence records (never inlined content, and never
a claim that an external reference was fetched or restored),
``quarantine.jsonl`` holds conflict records, and ``ack.json`` holds the
acknowledgement cursor.  One process owns the root; F1 claims no
multi-writer, multi-process or Fleet guarantee.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..supervisor.control_bus import _append_jsonl, _atomic_bytes_write
from .manifest import canonical_bytes, document_digest

__all__ = ["AckReceipt", "CollectionError", "CollectionReceipt", "OccurrenceJournal"]


class CollectionError(ValueError):
    """The occurrence journal refused an input or a corrupted durable state."""


@dataclass(frozen=True)
class CollectionReceipt:
    """The outcome of one ``append``: status, id, record digest and cursor."""

    status: str
    occurrence_id: str
    record_digest: str
    cursor: int


@dataclass(frozen=True)
class AckReceipt:
    """The outcome of one ``acknowledge`` call."""

    occurrence_id: str
    sequence: int
    record_digest: str
    repeated: bool


#: The five reference fields an occurrence carries; a stored record adds a
#: sixth, self-sealing ``digest`` field.
OCCURRENCE_FIELDS = frozenset(
    {
        "occurrence_id",
        "sequence",
        "content_ref",
        "content_digest",
        "evidence_refs",
    }
)

#: The closed field set of one stored ``occurrences.jsonl`` record.
RECORD_FIELDS = OCCURRENCE_FIELDS | {"digest"}

#: The closed field set of the durable ``ack.json`` cursor document.
ACK_FIELDS = frozenset({"sequence", "occurrence_id", "record_digest"})

#: The closed field set of one ``quarantine.jsonl`` conflict record.
QUARANTINE_FIELDS = frozenset(
    {"reason", "occurrence_id", "stored_digest", "offered"}
)

#: The only reasons under which an offered record is quarantined.
CONFLICT_REASONS = (
    "occurrence_id reuse with different content",
    "sequence reuse with different content",
)

_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def _printable_ascii(value: str) -> bool:
    """True when every character is printable ASCII (0x20 through 0x7E)."""
    return all(0x20 <= ord(ch) <= 0x7E for ch in value)


def _validate_occurrence(occurrence: Any) -> dict[str, Any]:
    """Enforce the exact occurrence contract; raise before any write.

    Unknown fields, inline payload/state, NaN and invalid types all fail
    here, so a rejected occurrence never reaches a file.
    """
    if not isinstance(occurrence, Mapping):
        raise CollectionError(
            "an occurrence must be a mapping of the five reference fields"
        )
    unknown = sorted(set(occurrence) - OCCURRENCE_FIELDS)
    if unknown:
        raise CollectionError(f"unknown occurrence field(s): {', '.join(unknown)}")
    missing = sorted(OCCURRENCE_FIELDS - set(occurrence))
    if missing:
        raise CollectionError(f"missing occurrence field(s): {', '.join(missing)}")

    occurrence_id = occurrence["occurrence_id"]
    if not isinstance(occurrence_id, str) or _ID.fullmatch(occurrence_id) is None:
        raise CollectionError(
            "occurrence_id must be 1 to 128 characters of [A-Za-z0-9._:-]"
        )

    sequence = occurrence["sequence"]
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
        raise CollectionError("sequence must be a positive int")

    content_ref = occurrence["content_ref"]
    if (
        not isinstance(content_ref, str)
        or not 1 <= len(content_ref) <= 512
        or not _printable_ascii(content_ref)
    ):
        raise CollectionError("content_ref must be 1 to 512 printable ASCII characters")

    content_digest = occurrence["content_digest"]
    if not isinstance(content_digest, str) or _DIGEST.fullmatch(content_digest) is None:
        raise CollectionError(
            "content_digest must be 'sha256:' plus 64 lowercase hex characters"
        )

    evidence_refs = occurrence["evidence_refs"]
    if not isinstance(evidence_refs, list) or not evidence_refs:
        raise CollectionError("evidence_refs must be a nonempty list")
    for ref in evidence_refs:
        if not isinstance(ref, str) or not ref or not _printable_ascii(ref):
            raise CollectionError(
                "each evidence_ref must be a nonempty printable ASCII string"
            )
    if len(set(evidence_refs)) != len(evidence_refs):
        raise CollectionError("evidence_refs must be unique")

    return {
        "occurrence_id": occurrence_id,
        "sequence": sequence,
        "content_ref": content_ref,
        "content_digest": content_digest,
        "evidence_refs": list(evidence_refs),
    }


def _validate_quarantine_entry(entry: Any) -> tuple[str, int]:
    """Validate one quarantine record; fail closed on any damage.

    The record carries exactly ``reason``, ``occurrence_id``,
    ``stored_digest`` and ``offered``; the offered record is the five
    reference fields plus its own ``digest``, which must recompute to
    match (a self-digest, never the caller's content digest).
    """
    if not isinstance(entry, Mapping) or set(entry) != QUARANTINE_FIELDS:
        raise CollectionError(
            "quarantine records carry exactly reason, occurrence_id, "
            "stored_digest and offered"
        )
    if entry["reason"] not in CONFLICT_REASONS:
        raise CollectionError("quarantine record reason is not a known conflict")
    occurrence_id = entry["occurrence_id"]
    if not isinstance(occurrence_id, str) or not _ID.fullmatch(occurrence_id):
        raise CollectionError("quarantine record occurrence_id is malformed")
    stored_digest = entry["stored_digest"]
    if not isinstance(stored_digest, str) or _DIGEST.fullmatch(stored_digest) is None:
        raise CollectionError("quarantine stored_digest is malformed")
    offered = entry["offered"]
    if not isinstance(offered, Mapping) or set(offered) != RECORD_FIELDS:
        raise CollectionError("quarantine offered records carry six fields")
    validated = _validate_occurrence(
        {key: offered[key] for key in OCCURRENCE_FIELDS}
    )
    digest = offered["digest"]
    if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
        raise CollectionError("quarantine offered digest is malformed")
    if document_digest(validated) != digest:
        raise CollectionError("offered record digest does not match its content")
    return occurrence_id, validated["sequence"]


class OccurrenceJournal:
    """The F1 single-writer occurrence journal and acknowledgement cursor.

    ``root`` must be an existing directory; below it live
    ``occurrences.jsonl``, ``quarantine.jsonl`` and ``ack.json``.  The
    cursor starts at zero or is reloaded from the durable ``ack.json``;
    a malformed cursor fails closed instead of being fabricated.
    """

    def __init__(self, root: Path | str, max_pending: int = 100) -> None:
        self.root = Path(root)
        if not self.root.is_dir():
            raise CollectionError(f"journal root is not a directory: {self.root}")
        if (
            isinstance(max_pending, bool)
            or not isinstance(max_pending, int)
            or not 1 <= max_pending <= 10000
        ):
            raise CollectionError("max_pending must be an int from 1 to 10000")
        self.max_pending = max_pending
        self.cursor, ack_occurrence_id, ack_record_digest = self._load_ack()
        # Construction is a reload: every journal file, the quarantine
        # included, must validate before any caller can trust the cursor
        # or append on top.
        self._conflict_marks()
        records = self._read_records()
        if self.cursor:
            record = next(
                (r for r in records if r["sequence"] == self.cursor), None
            )
            if (
                record is None
                or record["occurrence_id"] != ack_occurrence_id
                or record["digest"] != ack_record_digest
            ):
                raise CollectionError(
                    "ack cursor references a record that is not stored"
                )

    def _conflict_marks(self) -> tuple[frozenset[str], frozenset[int]]:
        """Validate the quarantine; return its tainted ids and sequences.

        Every line is validated, so a damaged quarantine fails closed at
        construction and before every write, and a conflicted pair stays
        ineligible for acknowledgement across restarts.
        """
        path = self.root / "quarantine.jsonl"
        if not path.exists():
            return frozenset(), frozenset()
        raw = path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            raise CollectionError(
                "quarantine journal ends in a partial line: refusing to discard it"
            )
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CollectionError("quarantine journal is not valid UTF-8") from exc
        conflict_ids: set[str] = set()
        conflict_sequences: set[int] = set()
        for line in text.split("\n")[:-1]:
            if not line:
                raise CollectionError("quarantine journal holds a blank line")
            try:
                entry = json.loads(line)
            except ValueError as exc:
                raise CollectionError(
                    f"quarantine record is not valid JSON: {exc}"
                ) from exc
            occurrence_id, sequence = _validate_quarantine_entry(entry)
            conflict_ids.add(occurrence_id)
            conflict_sequences.add(sequence)
        return frozenset(conflict_ids), frozenset(conflict_sequences)

    def _load_ack(self) -> tuple[int, str | None, str | None]:
        """Reload the durable cursor; fail closed on anything malformed."""
        path = self.root / "ack.json"
        if not path.exists():
            return 0, None, None
        raw = path.read_bytes()
        if not raw:
            raise CollectionError("ack cursor is empty")
        try:
            ack = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise CollectionError(f"ack cursor is not valid JSON: {exc}") from exc
        if not isinstance(ack, Mapping) or set(ack) != ACK_FIELDS:
            raise CollectionError(
                "ack cursor must carry exactly sequence, occurrence_id and record_digest"
            )
        sequence = ack["sequence"]
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise CollectionError("ack cursor sequence must be a positive int")
        occurrence_id = ack["occurrence_id"]
        if not isinstance(occurrence_id, str) or _ID.fullmatch(occurrence_id) is None:
            raise CollectionError("ack cursor occurrence_id is malformed")
        record_digest = ack["record_digest"]
        if not isinstance(record_digest, str) or _DIGEST.fullmatch(record_digest) is None:
            raise CollectionError("ack cursor record_digest is malformed")
        return sequence, occurrence_id, record_digest

    def _read_records(self) -> list[dict[str, Any]]:
        """Read ``occurrences.jsonl``; fail closed on any malformed record."""
        path = self.root / "occurrences.jsonl"
        if not path.exists():
            return []
        raw = path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            raise CollectionError(
                "occurrences journal ends in a partial line: refusing to discard it"
            )
        records: list[dict[str, Any]] = []
        if not raw:
            return records
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CollectionError("occurrences journal is not valid UTF-8") from exc
        lines = text.split("\n")
        lines.pop()  # the empty tail after the required final newline
        seen_ids: set[str] = set()
        seen_sequences: set[int] = set()
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise CollectionError(f"occurrence record is not valid JSON: {exc}") from exc
            if not isinstance(record, Mapping) or set(record) != RECORD_FIELDS:
                raise CollectionError(
                    "stored occurrence records carry the closed six-field set"
                )
            validated = _validate_occurrence(
                {key: record[key] for key in OCCURRENCE_FIELDS}
            )
            digest = record["digest"]
            if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
                raise CollectionError("occurrence record digest is malformed")
            recomputed = document_digest(validated)
            if recomputed != digest:
                raise CollectionError(
                    "stored occurrence record digest does not match its content"
                )
            validated["digest"] = digest
            if validated["occurrence_id"] in seen_ids:
                raise CollectionError("duplicate occurrence_id in journal")
            if validated["sequence"] in seen_sequences:
                raise CollectionError("duplicate sequence in journal")
            seen_ids.add(validated["occurrence_id"])
            seen_sequences.add(validated["sequence"])
            records.append(validated)
        return records

    def occurrences(self) -> list[dict[str, Any]]:
        """The stored records in sequence order, five reference fields only."""
        fields = (
            "occurrence_id",
            "sequence",
            "content_ref",
            "content_digest",
            "evidence_refs",
        )
        ordered = sorted(self._read_records(), key=lambda record: record["sequence"])
        return [{field: record[field] for field in fields} for record in ordered]

    def append(self, occurrence: Mapping[str, Any]) -> CollectionReceipt:
        """Validate one occurrence, then durably journal it.

        The stored record is the five reference fields plus its self
        ``digest`` (``document_digest`` over the fields, so the digest
        excludes itself).  A retry of an already stored record with the
        identical ``content_digest`` is ``existing`` and changes no file;
        reusing an id or sequence with different content is a ``conflict``
        that quarantines the offered record and never overwrites the
        original; a new record at the ``max_pending`` capacity is
        ``backpressure`` and writes nothing.  The journal stores
        references only: it never inlines content and never claims a
        reference was fetched or restored.
        """
        validated = _validate_occurrence(occurrence)
        record_digest = document_digest(validated)
        # Before any write: a damaged quarantine is refused here.
        conflict_ids, conflict_sequences = self._conflict_marks()
        records = self._read_records()
        by_id = {record["occurrence_id"]: record for record in records}
        by_sequence = {record["sequence"]: record for record in records}
        stored_by_id = by_id.get(validated["occurrence_id"])
        stored_by_seq = by_sequence.get(validated["sequence"])
        if stored_by_id is not None or stored_by_seq is not None:
            stored = stored_by_id if stored_by_id is not None else stored_by_seq
            if stored["digest"] == record_digest:
                return CollectionReceipt(
                    "existing",
                    validated["occurrence_id"],
                    record_digest,
                    self.cursor,
                )
            reason = (
                "occurrence_id reuse with different content"
                if stored_by_id is not None
                else "sequence reuse with different content"
            )
            _append_jsonl(
                self.root / "quarantine.jsonl",
                {
                    "reason": reason,
                    "occurrence_id": validated["occurrence_id"],
                    "stored_digest": stored["digest"],
                    "offered": {**validated, "digest": record_digest},
                },
            )
            return CollectionReceipt(
                "conflict",
                validated["occurrence_id"],
                record_digest,
                self.cursor,
            )
        # Capacity counts only stored records above the cursor that are not
        # in conflict; a conflicted id or sequence is ineligible.
        unacknowledged = sum(
            1
            for record in records
            if record["sequence"] > self.cursor
            and record["occurrence_id"] not in conflict_ids
            and record["sequence"] not in conflict_sequences
        )
        if unacknowledged >= self.max_pending:
            return CollectionReceipt(
                "backpressure",
                validated["occurrence_id"],
                record_digest,
                self.cursor,
            )
        _append_jsonl(
            self.root / "occurrences.jsonl",
            {**validated, "digest": record_digest},
        )
        return CollectionReceipt(
            "appended",
            validated["occurrence_id"],
            record_digest,
            self.cursor,
        )

    def acknowledge(self, occurrence_id: str, record_digest: str) -> AckReceipt:
        """Advance the cursor over the exact next stored record.

        Only the stored record at ``sequence == cursor + 1`` is accepted,
        with a matching digest, valid evidence and no conflict on its id
        or sequence; gaps, regressions, wrong digests, unknown ids and
        conflicted records all fail with ``CollectionError`` and leave the
        prior ``ack.json`` byte-identical.  The first acknowledgement of a
        journal creates ``ack.json`` atomically as exactly ``sequence``,
        ``occurrence_id`` and ``record_digest``; later acknowledgements
        advance the durable cursor and change no file, and repeating the
        current exact acknowledgement is idempotent with ``repeated=True``.
        """
        records = self._read_records()
        conflict_ids, conflict_sequences = self._conflict_marks()
        ack_path = self.root / "ack.json"
        target_sequence = self.cursor + 1
        record = next(
            (r for r in records if r["sequence"] == target_sequence), None
        )
        if (
            record is not None
            and record["occurrence_id"] == occurrence_id
            and record["digest"] == record_digest
            and record["occurrence_id"] not in conflict_ids
            and record["sequence"] not in conflict_sequences
        ):
            # The file is always replaced first; only then does the in-memory
            # cursor advance, so a reload after any acknowledgement finds it.
            _atomic_bytes_write(
                ack_path,
                canonical_bytes(
                    {
                        "occurrence_id": occurrence_id,
                        "record_digest": record_digest,
                        "sequence": target_sequence,
                    }
                ),
            )
            self.cursor = target_sequence
            return AckReceipt(occurrence_id, target_sequence, record_digest, False)
        previous = next(
            (
                r
                for r in records
                if r["occurrence_id"] == occurrence_id and r["sequence"] == self.cursor
            ),
            None,
        )
        if (
            previous is not None
            and previous["digest"] == record_digest
            and previous["occurrence_id"] not in conflict_ids
            and previous["sequence"] not in conflict_sequences
        ):
            return AckReceipt(occurrence_id, self.cursor, record_digest, True)
        if previous is not None:
            raise CollectionError(
                "record digest does not match the current acknowledgement"
            )
        raise CollectionError(
            "sequence %d holds no matching record to acknowledge" % target_sequence
        )
