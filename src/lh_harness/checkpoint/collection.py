"""V1.5 T4.2 F1: durable occurrence journal and acknowledgement cursor.

A single-writer, local-only journal below one root; reference-only records
never inline content or claim a reference was fetched or restored.  No
multi-writer, multi-process or Fleet guarantee is claimed.
"""

import json
import os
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


#: The five reference fields; a stored record adds a self-sealing digest.
OCCURRENCE_FIELDS = frozenset(
    {"occurrence_id", "sequence", "content_ref", "content_digest", "evidence_refs"}
)

#: The closed field set of one stored record.
RECORD_FIELDS = OCCURRENCE_FIELDS | {"digest"}

#: The closed field set of the durable ``ack.json`` cursor document.
ACK_FIELDS = frozenset({"sequence", "occurrence_id", "record_digest"})

#: The closed field set of one ``quarantine.jsonl`` conflict record.
QUARANTINE_FIELDS = frozenset({"reason", "occurrence_id", "stored_digest", "offered"})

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
    """Enforce the exact occurrence contract; raise before any write."""
    if not isinstance(occurrence, Mapping):
        raise CollectionError("an occurrence must be a mapping of the five reference fields")
    if any(not isinstance(k, str) for k in occurrence):
        raise CollectionError("occurrence mapping keys must be strings")
    unknown = sorted(set(occurrence) - OCCURRENCE_FIELDS)
    if unknown:
        raise CollectionError(f"unknown occurrence field(s): {', '.join(unknown)}")
    missing = sorted(OCCURRENCE_FIELDS - set(occurrence))
    if missing:
        raise CollectionError(f"missing occurrence field(s): {', '.join(missing)}")

    occurrence_id = occurrence["occurrence_id"]
    if not isinstance(occurrence_id, str) or _ID.fullmatch(occurrence_id) is None:
        raise CollectionError("occurrence_id must be 1 to 128 characters of [A-Za-z0-9._:-]")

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
        raise CollectionError("content_digest must be 'sha256:' plus 64 lowercase hex characters")

    evidence_refs = occurrence["evidence_refs"]
    if not isinstance(evidence_refs, list) or not evidence_refs:
        raise CollectionError("evidence_refs must be a nonempty list")
    for ref in evidence_refs:
        if not isinstance(ref, str) or not ref or not _printable_ascii(ref):
            raise CollectionError("each evidence_ref must be a nonempty printable ASCII string")
    if len(set(evidence_refs)) != len(evidence_refs):
        raise CollectionError("evidence_refs must be unique")

    out = {key: occurrence[key] for key in OCCURRENCE_FIELDS}
    out["evidence_refs"] = list(evidence_refs)
    return out


def _validate_quarantine_entry(entry: Any) -> tuple[str, int]:
    """Validate one quarantine record; fail closed on any damage."""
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
    validated = _validate_occurrence({key: offered[key] for key in OCCURRENCE_FIELDS})
    digest = offered["digest"]
    if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
        raise CollectionError("quarantine offered digest is malformed")
    if document_digest(validated) != digest:
        raise CollectionError("offered record digest does not match its content")
    return occurrence_id, validated["sequence"]


def _read_jsonl_lines(path: Path) -> list[str]:
    """Finished lines of a journal component; a torn tail fails closed."""
    raw = path.read_bytes()
    if raw and not raw.endswith(b"\n"):
        raise CollectionError(f"{path.name} has a partial final line; refusing to discard it")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CollectionError(f"{path.name} is not valid UTF-8") from exc
    return [] if not raw else text.split("\n")[:-1]


class OccurrenceJournal:
    """The F1 single-writer occurrence journal and acknowledgement cursor.

    Below ``root`` live ``occurrences.jsonl``, ``quarantine.jsonl`` and
    ``ack.json``, each a regular file or absent; a symlink, folder or device
    is refused before any content is read.  The cursor starts at zero or is
    reloaded from ``ack.json``; a malformed cursor fails closed.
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
        # Construction is a reload: every journal file, the quarantine
        # included, must validate before the cursor can be trusted.
        self.cursor, ack_occurrence_id, ack_record_digest = self._load_ack()
        self._conflict_marks()
        records = self._read_records()
        if self.cursor:
            record = next((r for r in records if r["sequence"] == self.cursor), None)
            if (record is None or record["occurrence_id"] != ack_occurrence_id
                    or record["digest"] != ack_record_digest):
                raise CollectionError("ack cursor references a record that is not stored")

    def _guard_component(self, name: str) -> Path | None:
        """Regular file or absent, else CollectionError; lstat, no content read."""
        try:
            st = os.lstat(self.root / name)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise CollectionError(f"journal component {name} is unreadable") from exc
        if (st.st_mode & 0o170000) != 0o100000:
            raise CollectionError(f"journal component {name} is not a regular file")
        return Path(self.root / name)

    def _conflict_marks(self) -> tuple[frozenset[str], frozenset[int]]:
        """Validate the quarantine; return its tainted ids and sequences."""
        path = self._guard_component("quarantine.jsonl")
        if path is None:
            return frozenset(), frozenset()
        conflict_ids, conflict_sequences = set(), set()
        for line in _read_jsonl_lines(path):
            if not line:
                raise CollectionError("quarantine journal holds a blank line")
            try:
                entry = json.loads(line)
            except ValueError as exc:
                raise CollectionError(f"quarantine record is not valid JSON: {exc}") from exc
            occurrence_id, sequence = _validate_quarantine_entry(entry)
            conflict_ids.add(occurrence_id)
            conflict_sequences.add(sequence)
        return frozenset(conflict_ids), frozenset(conflict_sequences)

    def _load_ack(self) -> tuple[int, str | None, str | None]:
        """Reload the durable cursor; fail closed on anything malformed."""
        path = self._guard_component("ack.json")
        if path is None:
            return 0, None, None
        raw = path.read_bytes()
        if not raw:
            raise CollectionError("ack cursor is empty")
        try:
            ack = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise CollectionError(f"ack cursor is not valid JSON: {exc}") from exc
        if not isinstance(ack, Mapping) or set(ack) != ACK_FIELDS:
            raise CollectionError("ack cursor must carry the three cursor fields")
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
        path = self._guard_component("occurrences.jsonl")
        if path is None:
            return []
        records: list[dict[str, Any]] = []
        seen_ids, seen_sequences = set(), set()
        for line in _read_jsonl_lines(path):
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise CollectionError(f"occurrence record is not valid JSON: {exc}") from exc
            if not isinstance(record, Mapping) or set(record) != RECORD_FIELDS:
                raise CollectionError("stored occurrence records carry the closed six-field set")
            validated = _validate_occurrence({key: record[key] for key in OCCURRENCE_FIELDS})
            digest = record["digest"]
            if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
                raise CollectionError("occurrence record digest is malformed")
            if document_digest(validated) != digest:
                raise CollectionError("stored record digest does not match its content")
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
            "occurrence_id", "sequence", "content_ref", "content_digest",
            "evidence_refs",
        )
        ordered = sorted(self._read_records(), key=lambda record: record["sequence"])
        return [{field: record[field] for field in fields} for record in ordered]

    def append(self, occurrence: Mapping[str, Any]) -> CollectionReceipt:
        """Validate one occurrence, then durably journal it.

        A retry of the stored record is ``existing``; an id or sequence reuse
        with different content quarantines the offer (``conflict``); a new
        record at capacity is ``backpressure`` and writes nothing.
        """
        validated = _validate_occurrence(occurrence)
        record_digest = document_digest(validated)
        # Before any write: components must be regular files and the quarantine sound.
        for name in ("occurrences.jsonl", "quarantine.jsonl", "ack.json"):
            self._guard_component(name)
        conflict_ids, conflict_sequences = self._conflict_marks()
        records = self._read_records()
        by_id = {r["occurrence_id"]: r for r in records}
        by_seq = {r["sequence"]: r for r in records}
        stored_by_id = by_id.get(validated["occurrence_id"])
        stored_by_seq = by_seq.get(validated["sequence"])
        stored = stored_by_id or stored_by_seq
        if stored is not None:
            if stored["digest"] == record_digest:
                return self._receipt("existing", validated, record_digest)
            reason = (
                "occurrence_id reuse with different content"
                if stored_by_id is not None
                else "sequence reuse with different content"
            )
            self._quarantine(reason, validated, record_digest, stored["digest"])
            return self._receipt("conflict", validated, record_digest)
        # Capacity counts only stored records above the cursor not in conflict.
        unacknowledged = sum(
            1 for r in records
            if r["sequence"] > self.cursor
            and r["occurrence_id"] not in conflict_ids
            and r["sequence"] not in conflict_sequences
        )
        if unacknowledged >= self.max_pending:
            return self._receipt("backpressure", validated, record_digest)
        self._append_record({**validated, "digest": record_digest})
        return self._receipt("appended", validated, record_digest)

    def _receipt(
        self, status: str, validated: dict[str, Any], record_digest: str
    ) -> CollectionReceipt:
        return CollectionReceipt(
            status, validated["occurrence_id"], record_digest, self.cursor
        )

    def _quarantine(
        self, reason: str, validated: dict[str, Any], offered_digest: str, stored_digest
    ) -> None:
        try:
            _append_jsonl(
                self.root / "quarantine.jsonl",
                {
                    "reason": reason,
                    "occurrence_id": validated["occurrence_id"],
                    "stored_digest": stored_digest,
                    "offered": {**validated, "digest": offered_digest},
                },
            )
        except OSError as exc:
            raise CollectionError("quarantine write failed") from exc

    def _append_record(self, record: dict[str, Any]) -> None:
        try:
            _append_jsonl(self.root / "occurrences.jsonl", record)
        except OSError as exc:
            raise CollectionError("occurrence write failed") from exc

    def acknowledge(self, occurrence_id: str, record_digest: str) -> AckReceipt:
        """Advance the cursor over the exact next stored record.

        Only the stored record at ``sequence == cursor + 1`` is accepted;
        failures leave the prior ``ack.json`` byte-identical.  ``ack.json``
        is replaced atomically on every forward acknowledgement, file first,
        then the cursor; an exact repeat is idempotent with ``repeated=True``.
        """
        self._guard_component("ack.json")
        records = self._read_records()
        conflict_ids, conflict_sequences = self._conflict_marks()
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
            # The file is replaced first; the cursor advances only after.
            try:
                _atomic_bytes_write(
                    self.root / "ack.json",
                    canonical_bytes(
                        {
                            "occurrence_id": occurrence_id,
                            "record_digest": record_digest,
                            "sequence": target_sequence,
                        }
                    ),
                )
            except OSError as exc:
                raise CollectionError("ack cursor write failed") from exc
            self.cursor = target_sequence
            return AckReceipt(occurrence_id, target_sequence, record_digest, False)
        previous = next(
            (
                r for r in records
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
            raise CollectionError("record digest does not match the current acknowledgement")
        raise CollectionError(
            f"sequence {target_sequence} holds no matching record to acknowledge"
        )
