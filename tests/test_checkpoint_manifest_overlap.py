"""T4.1 overlap: the chain check refuses changes that contain each other.

A delta whose ``changes`` carry two keys where one is a prefix of the other in
whole path parts (``a`` and ``a.b``) is ambiguous: the digest sorts the keys,
so one digest would stand for two states -- the order in which ``a`` and
``a.b`` were written is lost.  ``restore_checkpoint`` already refuses such a
delta (``restore.py`` lines 234-237); the chain check must refuse it too, so a
chain that validates but cannot be restored is found at the link, not at the
restore.  Whole path parts count: ``a`` and ``ab`` do not contain each other.

Red proof (test a, base commit): the same chain validates under
``validate_chain`` today -- the refusal is missing from the manifest plane.
The raw base-commit failure is preserved in the run record.
"""

from __future__ import annotations

from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(SRC))

from lh_harness.checkpoint import (  # noqa: E402
    IncompleteContext,
    TrustedHandoff,
    document_digest,
    validate_chain,
)

SCOPE = {"tenant_id": "t-1", "task_id": "task-9", "policy_revision": "pol-7"}
CONFIG = {"mode": "guarded", "max_retries": 2}
ACCEPTED = ["w3-f12-manifest/v1"]
EPOCH = 7
SCHEMAS = {"instructions": {"type": "string", "min_length": 1}}


# --------------------------------------------------------------------------
# fresh raw-document helpers (never shared mutable objects)
# --------------------------------------------------------------------------


def _state():
    return {
        "task": {"task_id": "task-9", "attempt_id": "a-1", "requirement_ids": []},
        "revision": {
            "policy_revision": "pol-7",
            "schema_version": "w3-f12-manifest/v1",
            "source_revision": "src-3",
        },
        "config": dict(CONFIG),
        "instructions": "base",
        "a": {"b": 1, "c": 2, "x": 3},
    }


def _cursor():
    return {"scope": "dest-1", "position": 0, "epoch": EPOCH}


def _base_doc():
    doc = {
        "checkpoint_id": "cp-base",
        "sequence": 0,
        "state": _state(),
        "cursor": _cursor(),
        **SCOPE,
    }
    doc["digest"] = document_digest(doc)
    return doc


def _delta_doc(delta_id, seq, prev_id, prev_digest, changes=None, removals=None):
    doc = {
        "delta_id": delta_id,
        "sequence": seq,
        "base_checkpoint_id": prev_id,
        "predecessor_digest": prev_digest,
        **SCOPE,
    }
    if changes is not None:
        doc["changes"] = changes
    if removals is not None:
        doc["removals"] = removals
    doc["digest"] = document_digest(doc)
    return doc


def _handoff_doc(base, terminal):
    return {
        "schema": "trusted-handoff/v2",
        "scope": dict(SCOPE),
        "required_state_schemas": {k: dict(v) for k, v in SCHEMAS.items()},
        "expected_base": {
            "checkpoint_id": base["checkpoint_id"],
            "sequence": base["sequence"],
            "digest": base["digest"],
        },
        "expected_terminal": {
            "delta_id": terminal["delta_id"],
            "sequence": terminal["sequence"],
            "digest": terminal["digest"],
        },
        "config_in_force": dict(CONFIG),
        "accepted_schema_versions": list(ACCEPTED),
        "epoch_in_force": EPOCH,
    }


def _chain(d1_changes):
    """A fully linked base + one delta, whose terminal is that delta."""
    base = _base_doc()
    d1 = _delta_doc("d-1", 1, "cp-base", base["digest"], changes=d1_changes)
    return base, [d1], _handoff_doc(base, d1)


# --------------------------------------------------------------------------
# (a) red on the base: an overlapping-changes chain validates today
# --------------------------------------------------------------------------


def test_a_overlapping_changes_are_refused_by_the_chain_check():
    """A delta whose changes carry both ``a`` and ``a.b`` must be refused.

    Red on the base commit: ``validate_chain`` accepts the chain (the raw
    failure is preserved in the run record); green once the manifest plane
    refuses it at the link with the rule named and no path in the message.
    """
    base, deltas, handoff = _chain(d1_changes={"a": {}, "a.b": 1})
    with pytest.raises(IncompleteContext):
        validate_chain(base, deltas, handoff=TrustedHandoff.from_document(handoff))
