"""V1.5 T4.2 F2: evidence-bound acknowledgement over the F1 journal.

``EvidenceBoundJournal`` composes an existing :class:`OccurrenceJournal`
(single writer, reference-only): an acknowledgement succeeds only when the
stored occurrence's ``content_digest`` equals the trusted terminal of a fully
validated chain under the caller's pinned :class:`TrustedHandoff`.  Scope,
required schemas and trusted terminal facts come from that handoff alone --
never from an occurrence or checkpoint.  Every call re-validates, so an exact
repeat after restart still gates on the evidence; no validation result is
cached.  F1's cursor, conflict, quarantine and idempotency rules stay
authoritative: this wrapper adds no receipt type, file, setting, route or
database, and a failure leaves all three F1 files byte-identical.  It resolves
or fetches nothing: opaque references stay opaque and chain content is never
written below the journal root.  Local and single-writer; no multi-process,
Fleet or registry guarantee is claimed.
"""

from __future__ import annotations

from typing import Any

from .collection import AckReceipt, CollectionError, OccurrenceJournal
from .manifest import ChainSummary, IncompleteContext, TrustedHandoff, document_digest, validate_chain

__all__ = ["EvidenceBoundJournal"]


class EvidenceBoundJournal:
    """F2 local gate: an F1 ``OccurrenceJournal`` bound to one validated chain."""

    def __init__(self, journal: OccurrenceJournal, handoff: TrustedHandoff) -> None:
        self.journal = journal
        self.handoff = handoff

    def acknowledge(self, occurrence_id: str, record_digest: str,
                    checkpoint: Any, deltas: Any) -> AckReceipt:
        """Acknowledge only against a fully validated chain for this record."""
        match = next(
            (r for r in self.journal.occurrences() if r["occurrence_id"] == occurrence_id),
            None,
        )
        if match is None or document_digest(match) != record_digest:
            # No exact stored record: F1's unknown-id / wrong-digest failure
            # stays authoritative; evidence never makes such a call succeed.
            return self.journal.acknowledge(occurrence_id, record_digest)
        try:
            summary: ChainSummary = validate_chain(checkpoint, deltas, handoff=self.handoff)
        except (IncompleteContext, KeyError, TypeError, ValueError, AttributeError) as exc:
            # Convert without printing or embedding any state or evidence value.
            raise CollectionError("evidence chain failed validation") from exc
        if summary.terminal_digest != match["content_digest"]:
            raise CollectionError("chain terminal does not bind this occurrence")
        return self.journal.acknowledge(occurrence_id, record_digest)
