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
        self.cursor = self._load_cursor()

    def _load_cursor(self) -> int:
        """Reload the durable cursor; fail closed on anything malformed."""
        path = self.root / "ack.json"
        if not path.exists():
            return 0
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
        return sequence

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
            # The self-digest is recomputed and compared in the next F1 slice.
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
        """Validate one occurrence before any write.

        The durable write (the canonical self-digested record under
        ``occurrences.jsonl``) lands in the next F1 slice; until then a
        fully valid occurrence is refused rather than dropped.
        """
        validated = _validate_occurrence(occurrence)
        raise CollectionError(
            f"occurrence {validated['occurrence_id']!r} cannot be written yet: "
            "the F1 durable write path lands in the next slice"
        )

    def acknowledge(self, occurrence_id: str, record_digest: str) -> AckReceipt:
        """Advance the cursor over the exact next stored record.

        Lands in the next F1 slice; until then no acknowledgement is
        possible and ``ack.json`` is never written.
        """
        raise CollectionError("the F1 acknowledgement path lands in the next slice")
