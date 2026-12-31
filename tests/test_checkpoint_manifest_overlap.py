"""T4.1 overlap: the chain check refuses changes that contain each other.

Two ``changes`` keys where one prefixes the other in whole path parts
(``a``/``a.b``) make one sorted digest stand for two states; ``restore_checkpoint``
refuses such a delta (``restore.py`` lines 234-237), now the chain check does
too.  Whole path parts count: ``a`` and ``ab`` contain nothing.  Test a is red
on the base commit; the raw failure stays in the run record.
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
    restore_checkpoint,
    validate_chain,
)

SCOPE = {"tenant_id": "t-1", "task_id": "task-9", "policy_revision": "pol-7"}
CONFIG = {"mode": "guarded", "max_retries": 2}
ACCEPTED = ["w3-f12-manifest/v1"]
EPOCH = 7
SCHEMAS = {"instructions": {"type": "string", "min_length": 1}}


# --- helpers: fresh raw documents (never shared mutable objects) ----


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


def _base_doc():
    doc = {
        "checkpoint_id": "cp-base",
        "sequence": 0,
        "state": _state(),
        "cursor": {"scope": "dest-1", "position": 0, "epoch": EPOCH},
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
    """The raw trusted-handoff/v2 mapping binding base and terminal."""
    expected_base = {k: base[k] for k in ("checkpoint_id", "sequence", "digest")}
    expected_terminal = {k: terminal[k] for k in ("delta_id", "sequence", "digest")}
    return {
        "schema": "trusted-handoff/v2",
        "scope": dict(SCOPE),
        "required_state_schemas": {k: dict(v) for k, v in SCHEMAS.items()},
        "expected_base": expected_base,
        "expected_terminal": expected_terminal,
        "config_in_force": dict(CONFIG),
        "accepted_schema_versions": list(ACCEPTED),
        "epoch_in_force": EPOCH,
    }


def _chain(d1_changes):
    """A fully linked base + one delta, whose terminal is that delta."""
    base = _base_doc()
    d1 = _delta_doc("d-1", 1, "cp-base", base["digest"], changes=d1_changes)
    return base, [d1], _handoff_doc(base, d1)


def _link(base, specs):
    """Link ``specs`` ((delta_id, changes-or-None), ...) after ``base``."""
    base = dict(base)
    documents, previous_id, previous_digest = [], "cp-base", base["digest"]
    for delta_id, changes in specs:
        document = _delta_doc(
            delta_id, len(documents) + 1, previous_id, previous_digest, changes=changes
        )
        documents.append(document)
        previous_id, previous_digest = delta_id, document["digest"]
    return base, documents, _handoff_doc(base, documents[-1])


# --- (a) red on the base: an overlapping-changes chain validates today ---


def test_a_overlapping_changes_are_refused_by_the_chain_check():
    """Red on the base commit: the chain validated; raw failure preserved."""
    base, deltas, handoff = _chain(d1_changes={"a": {}, "a.b": 1})
    with pytest.raises(IncompleteContext):
        validate_chain(base, deltas, handoff=TrustedHandoff.from_document(handoff))


# --- (b) refused: both orders, three levels, first/middle/last delta ---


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


# --- (c) still accepted: prefix letters, siblings, paths, removals ----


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


# --- (d) agreement: ten chains, check and restore agree on every one ---

# (name, delta specs, expected verdict): good accepts, bad (overlap) refuses.
TEN = [
    ("g1", (("d-1", {"b": 1}),), True),
    ("g2", (("d-1", {"a": {}, "ab": 1}),), True),
    ("g3", (("d-1", {"a.b": 1, "a.c": 2}),), True),
    ("g4", (("d-1", {"a": {}}), ("d-2", {"a": 1})), True),
    ("g5", (("d-1", None),), True),
    # Middle delta empty; the terminal one rewrites a base leaf.
    ("g6", (("d-1", None), ("d-2", {"a.b": 7})), True),
    ("g7", (("d-1", {"a.y": 3}), ("d-2", {"a.z": 4})), True),
    ("b1", (("d-1", {"a": {}, "a.b": 1}),), False),  # overlap first
    ("b2", (("d-1", {"b": 1}), ("d-2", {"a": {}, "a.b": 1})), False),  # middle
    ("b3", (("d-1", {"b": 1}), ("d-2", {"c": 1}), ("d-3", {"a": {}, "a.b": 1})), False),
]


def _outcomes(base, deltas, handoff):
    try:
        validate_chain(base, deltas, handoff=TrustedHandoff.from_document(handoff))
        chain_verdict = "accept"
    except IncompleteContext:
        chain_verdict = "refuse"
    try:
        restore_checkpoint(base, deltas, trusted_handoff=handoff)
        restore_verdict = "accept"
    except IncompleteContext:
        restore_verdict = "refuse"
    return chain_verdict, restore_verdict


@pytest.mark.parametrize(("name", "specs", "good"), TEN)
def test_d_chain_check_and_restore_agree_on_every_one(name, specs, good):
    base, deltas, handoff = _link(_base_doc(), specs)
    chain_verdict, restore_verdict = _outcomes(base, deltas, handoff)
    assert chain_verdict == restore_verdict
    assert chain_verdict == ("accept" if good else "refuse")


# --- (e) the refusal names the rule only -- never a path or value ----


def test_e_no_path_or_value_appears_in_the_error_or_its_chain():
    base, deltas, handoff = _chain({"a": {}, "a.b": 1})
    with pytest.raises(IncompleteContext) as caught:
        validate_chain(base, deltas, handoff=TrustedHandoff.from_document(handoff))
    text = str(caught.value)
    assert "a.b" not in text
    assert "cp-" not in text  # no checkpoint/delta id either
    assert "1" not in text
