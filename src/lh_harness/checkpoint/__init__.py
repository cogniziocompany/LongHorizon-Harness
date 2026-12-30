"""V1.5 T4.1: trusted checkpoint and delta manifests (``trusted-handoff/v2``).

This package owns the *manifest* half of the V1.5 checkpoint/delta plane:

1. ``manifest.py`` -- ``canonical_bytes`` (``canonical-json/v1``),
   ``document_digest`` (the document's own ``digest`` key excluded),
   ``CheckpointManifest`` (the base) and ``DeltaManifest`` (predecessor
   digest plus contiguous sequence), the pinned ``TrustedHandoff``, and the
   validation library that checks a baseline and then every delta against
   that handoff.

2. ``collection.py`` -- the T4.2 F1 single-writer occurrence journal
   (``OccurrenceJournal``): reference-only occurrences under one root with
   their durable acknowledgement cursor.  It is local and single-writer;
   it claims no multi-process or Fleet guarantee.

Scope boundary: the R1 slice (eb174-restore-20261229) adds
``restore.py`` -- the local, pure, single-attempt ``restore_checkpoint`` /
``RestoredContext`` (the T4.3 slice): it turns a validated chain into a
restored context bound to an authenticated destination handoff, carrying no
runtime authority, no multi-process guarantee and no Fleet guarantee.  Full
restoration orchestration (multi-process/Fleet) and acknowledgement (T4.4)
remain deliberately absent.  The manifest validation itself never
materializes or mutates restored state; it proves that the manifest chain is
complete and trusted, which is the prerequisite the restore consumes.

Source of record: ``cognizioware`` ``design/factory-specs/v1.5`` at
``f4d8b2a9c7f4fc37b532d921ad956b33e937862b`` --
``06-solution-snippets.md`` section 5, ``02-code-structure.md``
(``CheckpointService``), and ``03-task-breakdown.md`` T4.1.  The trusted
requirements (tenant/task/policy revision, mandatory value schemas and the
trusted base/terminal identities, sequences and content digests) come from
the authenticated handoff and never from the checkpoint itself.
"""

from __future__ import annotations

from .collection import (
    AckReceipt,
    CollectionError,
    CollectionReceipt,
    OccurrenceJournal,
)
from .evidence import EvidenceBoundJournal
from .manifest import (
    CANONICAL_JSON_VERSION,
    SCHEMA_ID,
    ChainSummary,
    CheckpointManifest,
    DeltaManifest,
    IncompleteContext,
    TrustedHandoff,
    canonical_bytes,
    document_digest,
    validate_chain,
    validate_checkpoint_manifest,
    validate_delta_manifest,
)
from .restore import RestoredContext, restore_checkpoint

__all__ = [
    "CANONICAL_JSON_VERSION",
    "SCHEMA_ID",
    "AckReceipt",
    "ChainSummary",
    "CheckpointManifest",
    "CollectionError",
    "CollectionReceipt",
    "DeltaManifest",
    "EvidenceBoundJournal",
    "IncompleteContext",
    "OccurrenceJournal",
    "RestoredContext",
    "TrustedHandoff",
    "canonical_bytes",
    "document_digest",
    "restore_checkpoint",
    "validate_chain",
    "validate_checkpoint_manifest",
    "validate_delta_manifest",
]
