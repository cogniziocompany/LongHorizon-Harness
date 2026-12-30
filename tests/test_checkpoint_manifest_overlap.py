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


def _link(base, specs):
    """Link ``specs`` ((delta_id, changes-or-None), ...) after ``base``.

    The terminal handoff is the last delta, so a refusal anywhere in the
    chain raises before the terminal comparison ever runs.
    """
    base = dict(base)
    documents, previous_id, previous_digest = [], "cp-base", base["digest"]
    for delta_id, changes in specs:
        document = _delta_doc(
            delta_id, len(documents) + 1, previous_id, previous_digest, changes=changes
        )
        documents.append(document)
        previous_id, previous_digest = delta_id, document["digest"]
    return base, documents, _handoff_doc(base, documents[-1])


# --------------------------------------------------------------------------
# (b) refused: both orders, three levels, in the first/middle/last delta
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"a": {}, "a.b": 1},  # parent before child
        {"a.b": 1, "a": {}},  # child before parent
        {"a": {}, "a.b": 1, "a.b.c": 2},  # three levels, every pair related
    ],
)
def test_b_parent_child_and_three_levels_are_refused(changes):
    base, deltas, handoff = _chain(changes)
    with pytest.raises(IncompleteContext):
        validate_chain(base, deltas, handoff=TrustedHandoff.from_document(handoff))


@pytest.mark.parametrize(
    "specs",
    [
        (("d-1", {"a": {}, "a.b": 1}), ("d-2", {"b": 1})),  # overlap first
        (("d-1", {"b": 1}), ("d-2", {"a": {}, "a.b": 1})),  # overlap middle
        (("d-1", {"b": 1}), ("d-2", {"c": 1}), ("d-3", {"a": {}, "a.b": 1})),  # last
    ],
)
def test_b_overlap_in_the_first_middle_and_last_delta(specs):
    base, deltas, handoff = _link(_base_doc(), specs)
    with pytest.raises(IncompleteContext):
        validate_chain(base, deltas, handoff=TrustedHandoff.from_document(handoff))


# --------------------------------------------------------------------------
# (c) still accepted: prefix letters, siblings, repeated paths, removals
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"a": {}, "ab": 1},  # whole path parts count: a is not a prefix of ab
        {"a.b": 1, "a.c": 2},  # siblings share a prefix, contain nothing
    ],
)
def test_c_prefix_letters_and_siblings_stay_accepted(changes):
    base, deltas, handoff = _chain(changes)
    validate_chain(base, deltas, handoff=TrustedHandoff.from_document(handoff))


def test_c_the_same_path_in_two_different_deltas_stays_accepted():
    base, deltas, handoff = _link(_base_doc(), (("d-1", {"a": {}}), ("d-2", {"a": 1})))
    validate_chain(base, deltas, handoff=TrustedHandoff.from_document(handoff))


def test_c_overlapping_removals_stay_accepted_like_restore():
    """restore.py lines 234-237 refuse only the changes case; a chain that
    restore can apply must keep validating, so removals overlap is accepted."""
    base = _base_doc()
    d1 = _delta_doc("d-1", 1, "cp-base", base["digest"], removals=["a", "a.b"])
    base, deltas, handoff = base, [d1], _handoff_doc(base, d1)
    validate_chain(base, deltas, handoff=TrustedHandoff.from_document(handoff))


# --------------------------------------------------------------------------
# (e) the refusal names the rule only -- never a path or a value
# --------------------------------------------------------------------------


def test_e_no_path_or_value_appears_in_the_error_or_its_chain():
    base, deltas, handoff = _chain({"a": {}, "a.b": 1})
    with pytest.raises(IncompleteContext) as caught:
        validate_chain(base, deltas, handoff=TrustedHandoff.from_document(handoff))
    # The message names the rule (the ``changes`` keys); it must carry none
    # of the delta's own paths or values -- only the rule, as restore does.
    text = str(caught.value)
    assert "a.b" not in text
    assert "cp-" not in text  # no checkpoint/delta id either
    assert "1" not in text
