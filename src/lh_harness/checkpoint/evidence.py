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

BOUNDARY: this gates only calls made through the wrapper.  The composed F1
journal stays callable -- by whoever holds it, and as ``.journal`` here -- and
its own ``acknowledge`` asks for no evidence.  A caller that needs the gate
must hand out the wrapper only.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .collection import AckReceipt, CollectionError, OccurrenceJournal
from .manifest import (
    DeltaManifest,
    IncompleteContext,
    TrustedHandoff,
    document_digest,
    validate_chain,
)

__all__ = ["EvidenceBoundJournal"]


def _well_formed(deltas: Any) -> list[Any]:
    """The deltas as a list, or ``TypeError``: a wrong shape is never "no change".

    ``validate_chain`` reads a falsy ``changes`` or ``removals`` as empty, so a
    wrongly typed one has to be refused here.  An absent field still means
    unchanged, as T4.1 defines it.
    """
    # A closed list, not a list of exclusions: any other iterable that happens
    # to be empty (bytearray, a spent iterator) would read as a zero-delta chain.
    if not isinstance(deltas, (list, tuple)):
        raise TypeError("deltas")
    items = list(deltas)
    for item in items:
        if isinstance(item, DeltaManifest):
            changes, removals = item.changes, item.removals
        elif isinstance(item, Mapping):
            changes, removals = item.get("changes", {}), item.get("removals", [])
        else:
            raise TypeError("delta")
        if not isinstance(changes, Mapping) or not all(isinstance(key, str) for key in changes):
            raise TypeError("changes")
        if not isinstance(removals, (list, tuple)) or not all(isinstance(path, str) for path in removals):
            raise TypeError("removals")
    return items


class EvidenceBoundJournal:
    """F2 local gate: an F1 ``OccurrenceJournal`` bound to one validated chain.

    The gate is this wrapper, not the journal: ``self.journal`` can still be
    acknowledged directly, without evidence.
    """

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
        reason, terminal = "", None
        try:
            terminal = validate_chain(
                checkpoint, _well_formed(deltas), handoff=self.handoff
            ).terminal_digest
        except (IncompleteContext, KeyError, TypeError, ValueError, AttributeError) as exc:
            reason = type(exc).__name__
        if terminal is None:
            # Raised outside the handler: the original error can quote state
            # values, so neither ``__cause__`` nor ``__context__`` carries it.
            raise CollectionError(f"evidence chain failed validation ({reason})")
        if terminal != match["content_digest"]:
            raise CollectionError("chain terminal does not bind this occurrence")
        return self.journal.acknowledge(occurrence_id, record_digest)
