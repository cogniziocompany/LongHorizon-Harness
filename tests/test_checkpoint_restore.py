"""R1 (eb174-restore-20261229): tests-first red proof for ``restore_checkpoint``.

Every test in this file is red on the exact base commit because
``src/lh_harness/checkpoint/restore.py`` does not exist yet: the bare
top-level import of ``restore_checkpoint``/``RestoredContext`` from the
package fails collection.  This import-red is NOT the independent proof; the
behaviours asserted here are the behavioural contract, written from the
specification (points 1-8), not from any implementation output or the
auditor's proof.  Fixtures are fresh local helpers building raw documents
(plain dicts); the only manifest-plane imports used are the public
``document_digest`` (fixture digests) and the package exports.

Local, pure, single-attempt restoration: restore a trusted base plus ordered
deltas into a full state dict and bind the result to an authenticated
destination handoff.  No runtime authority, multi-process or Fleet
guarantee.
"""

from __future__ import annotations

import copy
import threading

import pytest

from lh_harness.checkpoint import (
    ChainSummary,
    IncompleteContext,
    RestoredContext,
    TrustedHandoff,
    document_digest,
    restore_checkpoint,
)

SCOPE = {"tenant_id": "t-1", "task_id": "task-9", "policy_revision": "pol-7"}
CONFIG = {"mode": "guarded", "max_retries": 2}
ALT_CONFIG = {"mode": "open", "max_retries": 3}
ACCEPTED = ["w3-f12-manifest/v1"]
EPOCH = 7
MARKER = "LEAK-MARKER-eb174-restore-r1"
FALSY = [None, False, 0, "", []]
_UNSET = object()

REQUIRED_SCHEMAS = {
    "instructions": {"type": "string", "min_length": 1},
    "evidence.receipt": {"type": "string", "min_length": 1},
    "budget": {"type": "number"},
    "status": {"type": "string", "enum": ["active", "done"]},
    "task.requirement_ids": {"type": "array"},
}


# --------------------------------------------------------------------------
# fresh raw-document helpers (never shared mutable objects)
# --------------------------------------------------------------------------


def _fresh_state():
    return {
        "task": {
            "task_id": "task-9",
            "attempt_id": "attempt-1",
            "requirement_ids": ["r-1", "r-2"],
        },
        "revision": {
            "policy_revision": "pol-7",
            "schema_version": "w3-f12-manifest/v1",
            "source_revision": "src-3",
        },
        "config": dict(CONFIG),
        "instructions": "do the guarded thing",
        "evidence": {"receipt": "sha256:base-receipt"},
        "budget": 5,
        "status": "active",
        "note": "removable by an explicit delta",
    }


def _fresh_cursor():
    return {"scope": "dest-1", "position": 0, "epoch": EPOCH}


def _base_doc(*, state=None, cursor=None, tenant_id="t-1", task_id="task-9",
              policy_revision="pol-7"):
    doc = {
        "checkpoint_id": "cp-base",
        "sequence": 0,
        "state": _fresh_state() if state is None else state,
        "cursor": _fresh_cursor() if cursor is None else cursor,
        "tenant_id": tenant_id,
        "task_id": task_id,
        "policy_revision": policy_revision,
    }
    doc["digest"] = document_digest(doc)
    return doc


def _delta_doc(delta_id, seq, prev_id, prev_digest, *, changes=None,
               removals=None, scope=None):
    sc = dict(scope) if scope is not None else dict(SCOPE)
    doc = {
        "delta_id": delta_id,
        "sequence": seq,
        "base_checkpoint_id": prev_id,
        "predecessor_digest": prev_digest,
    }
    if changes is not None:
        doc["changes"] = changes
    if removals is not None:
        doc["removals"] = removals
    doc.update(sc)
    doc["digest"] = document_digest(doc)
    return doc


def _handoff_doc(base, terminal, *, scope=None, handoff_mut=None):
    doc = {
        "schema": "trusted-handoff/v2",
        "scope": dict(scope) if scope is not None else dict(SCOPE),
        "required_state_schemas": {k: dict(v) for k, v in REQUIRED_SCHEMAS.items()},
        "expected_base": {
            "checkpoint_id": base["checkpoint_id"],
            "sequence": base["sequence"],
            "digest": base["digest"],
        },
        "expected_terminal": {
            "delta_id": terminal.get("delta_id", terminal.get("checkpoint_id")),
            "sequence": terminal["sequence"],
            "digest": terminal["digest"],
        },
        "config_in_force": dict(CONFIG),
        "accepted_schema_versions": list(ACCEPTED),
        "epoch_in_force": EPOCH,
    }
    if handoff_mut is not None:
        handoff_mut(doc)
    return doc


def _d1_changes():
    return {"instructions": "updated instruction", "evidence.note": "added"}


def _d2_changes():
    return {"budget": 8, "evidence.receipt": "sha256:final"}


def _chain(*, mutate=None, scope=None, cursor=None, handoff_mut=None,
           d1_changes=_UNSET, d1_removals=_UNSET, d2_changes=_UNSET,
           d2_removals=_UNSET):
    """A fresh, fully linked, digest-consistent base+d1+d2 chain and its
    raw trusted handoff.  ``None`` for a delta key means the key is ABSENT
    (defaults to unchanged); ``_UNSET`` means use the standard fixture."""
    state = _fresh_state()
    if mutate is not None:
        mutate(state)
    sc = dict(scope) if scope is not None else dict(SCOPE)
    base = _base_doc(
        state=state,
        cursor=_fresh_cursor() if cursor is None else cursor,
        tenant_id=sc["tenant_id"],
        task_id=sc["task_id"],
        policy_revision=sc["policy_revision"],
    )
    d1 = _delta_doc(
        "d-1", 1, "cp-base", base["digest"],
        changes=_d1_changes() if d1_changes is _UNSET else d1_changes,
        removals=["note"] if d1_removals is _UNSET else d1_removals,
        scope=sc,
    )
    d2 = _delta_doc(
        "d-2", 2, "d-1", d1["digest"],
        changes=_d2_changes() if d2_changes is _UNSET else d2_changes,
        removals=[] if d2_removals is _UNSET else d2_removals,
        scope=sc,
    )
    return base, [d1, d2], _handoff_doc(base, d2, scope=sc, handoff_mut=handoff_mut)


def _expected_final():
    state = _fresh_state()
    state.pop("note")
    state["instructions"] = "updated instruction"
    state["evidence"]["note"] = "added"
    state["evidence"]["receipt"] = "sha256:final"
    state["budget"] = 8
    return state


class _Pinned:
    """A pristine-check pin for a value not stable under ``==`` (e.g. an
    iterator): its identity plus type, in place of a value snapshot."""

    __slots__ = ("typename", "obj_id")

    def __init__(self, obj):
        self.typename = type(obj).__name__
        self.obj_id = id(obj)


def _deepcopy_stable(doc):
    try:
        return copy.deepcopy(doc) == doc
    except Exception:
        return False


def _snapshot(doc):
    """A full value snapshot of *doc*, or a :class:`_Pinned` identity pin
    when the document is not stable under ``==`` (an iterator compares by
    identity and ``copy.deepcopy`` yields a fresh, non-equal object, so a
    snapshot-equality assertion would be unsatisfiable for it)."""
    if _deepcopy_stable(doc):
        return copy.deepcopy(doc)
    return _Pinned(doc)


def _refuse(base, deltas, handoff):
    """IncompleteContext, no partial context, and every input left pristine.

    An input not stable under ``==`` (the ``iter(())`` member) is pinned by
    ``(type, id)`` instead of snapshotted by value: the same live object
    passed through unmutated keeps both, while replacement, reification or a
    JSON round-trip of the argument fails the pin.  Every other input keeps
    the full value snapshot.
    """
    snaps = [_snapshot(d) for d in (base, deltas, handoff)]
    with pytest.raises(IncompleteContext):
        restore_checkpoint(base, deltas, trusted_handoff=handoff)
    for snap, after in zip(snaps, (base, deltas, handoff)):
        if isinstance(snap, _Pinned):
            assert (type(after).__name__, id(after)) == (snap.typename, snap.obj_id)
        else:
            assert snap == after


# --------------------------------------------------------------------------
# a) positive round-trip, zero-delta, deep-copy independence
# --------------------------------------------------------------------------


def test_full_round_trip_with_nested_change_removal_omission_and_shuffle():
    base, (d1, d2), handoff = _chain()
    ctx = restore_checkpoint(base, [d2, d1], trusted_handoff=handoff)
    assert isinstance(ctx, RestoredContext)
    assert ctx.state == _expected_final()
    assert ctx.cursor == _fresh_cursor()
    assert ctx.scope == dict(SCOPE)
    assert isinstance(ctx.chain, ChainSummary)
    assert ctx.chain.base_digest == base["digest"]
    assert ctx.chain.terminal_id == "d-2"
    assert ctx.chain.terminal_sequence == 2
    assert ctx.chain.terminal_digest == d2["digest"]
    assert ctx.chain.delta_ids == ("d-1", "d-2")


def test_zero_delta_base_terminal_restore():
    base = _base_doc()
    handoff = _handoff_doc(base, base)
    ctx = restore_checkpoint(base, (), trusted_handoff=handoff)
    assert ctx.state == _fresh_state()
    assert ctx.cursor == _fresh_cursor()
    assert ctx.scope == dict(SCOPE)
    assert ctx.chain.terminal_id == "cp-base"
    assert ctx.chain.terminal_sequence == 0
    assert ctx.chain.terminal_digest == base["digest"]
    assert ctx.chain.delta_ids == ()


@pytest.mark.parametrize("deltas", [[], ()])
def test_empty_list_and_tuple_delta_collections_are_valid(deltas):
    base = _base_doc()
    handoff = _handoff_doc(base, base)
    ctx = restore_checkpoint(base, deltas, trusted_handoff=handoff)
    assert ctx.state == _fresh_state()
    assert ctx.chain.delta_ids == ()


def test_no_op_delta_with_empty_changes_and_removals_mapping():
    base = _base_doc()
    d1 = _delta_doc("d-1", 1, "cp-base", base["digest"], changes={}, removals=[])
    handoff = _handoff_doc(base, d1)
    ctx = restore_checkpoint(base, [d1], trusted_handoff=handoff)
    assert ctx.state == _fresh_state()
    assert ctx.chain.delta_ids == ("d-1",)


def test_absent_changes_and_removals_default_to_unchanged():
    base = _base_doc()
    d1 = _delta_doc("d-1", 1, "cp-base", base["digest"])
    assert "changes" not in d1 and "removals" not in d1
    handoff = _handoff_doc(base, d1)
    ctx = restore_checkpoint(base, [d1], trusted_handoff=handoff)
    assert ctx.state == _fresh_state()


def test_returned_context_is_deep_copied_from_inputs():
    base, deltas, handoff = _chain()
    snap = (copy.deepcopy(base), copy.deepcopy(deltas), copy.deepcopy(handoff))
    ctx = restore_checkpoint(base, (deltas[1], deltas[0]), trusted_handoff=handoff)
    assert ctx.state is not base["state"]
    assert ctx.cursor is not base["cursor"]
    ctx.state["budget"] = 1234
    ctx.state["task"]["attempt_id"] = "hacked"
    ctx.cursor["position"] = 99
    ctx.scope["tenant_id"] = "hacked"
    for before, after in zip(snap, (base, deltas, handoff)):
        assert before == after
    again = restore_checkpoint(base, deltas, trusted_handoff=handoff)
    assert again.state == _expected_final()
    assert again.cursor == _fresh_cursor()
    assert again.scope == dict(SCOPE)


# --------------------------------------------------------------------------
# b) chain-shape refusals
# --------------------------------------------------------------------------


def test_missing_base_refused():
    base, deltas, handoff = _chain()
    handoff["expected_base"] = {
        "checkpoint_id": "cp-missing", "sequence": 0, "digest": "sha256:" + "0" * 64,
    }
    _refuse(base, deltas, handoff)


def test_orphan_delta_refused():
    base, (d1, d2), handoff = _chain()
    d1["base_checkpoint_id"] = "cp-ghost"
    d1["digest"] = document_digest(d1)
    d2["predecessor_digest"] = d1["digest"]
    d2["digest"] = document_digest(d2)
    handoff = _handoff_doc(base, d2)
    _refuse(base, [d1, d2], handoff)


def test_truncated_tail_refused():
    base, (d1, d2), handoff = _chain()
    _refuse(base, [d1], handoff)


def test_missing_intermediate_refused():
    base, (d1, d2), handoff = _chain()
    _refuse(base, [d2], handoff)


def test_duplicate_delta_identity_refused():
    base, (d1, d2), handoff = _chain()
    d1b = _delta_doc("d-1", 2, "d-1", d1["digest"], changes={"budget": 6})
    _refuse(base, [d1, d1b], _handoff_doc(base, d1b))


def test_conflicting_same_sequence_refused():
    base, (d1, d2), handoff = _chain()
    d1alt = _delta_doc("d-1x", 1, "cp-base", base["digest"], changes={"budget": 6})
    d2alt = _delta_doc("d-2x", 2, "d-1x", d1alt["digest"], changes={"budget": 7})
    _refuse(base, [d1, d1alt, d2alt], _handoff_doc(base, d2alt))


def test_wrong_predecessor_digest_refused():
    base, (d1, d2), handoff = _chain()
    d1["predecessor_digest"] = "sha256:" + "0" * 64
    d1["digest"] = document_digest(d1)
    _refuse(base, [d1, d2], handoff)


def test_wrong_self_digest_refused():
    base, (d1, d2), handoff = _chain()
    d1["digest"] = "sha256:" + "0" * 64
    _refuse(base, [d1, d2], handoff)


def test_wrong_trusted_base_digest_refused():
    base, deltas, handoff = _chain()
    handoff["expected_base"]["digest"] = "sha256:" + "0" * 64
    _refuse(base, deltas, handoff)


def test_wrong_trusted_terminal_refused():
    base, (d1, d2), handoff = _chain()
    handoff["expected_terminal"] = {
        "delta_id": "d-3", "sequence": 3, "digest": "sha256:" + "0" * 64,
    }
    _refuse(base, [d1, d2], handoff)


def test_recomputed_tamper_refused_by_trusted_terminal():
    # Content tampered and the WHOLE chain re-digested: self-consistent, but
    # the trusted terminal (built from the untampered chain) still refuses.
    base, (d1, d2), _ = _chain()
    tampered = _delta_doc("d-1", 1, "cp-base", base["digest"],
                          changes={"budget": 99})
    tail = _delta_doc("d-2", 2, "d-1", tampered["digest"], changes={"status": "done"})
    handoff = _handoff_doc(base, d2)
    _refuse(base, [tampered, tail], handoff)


@pytest.mark.parametrize("field, value", [
    ("tenant_id", "t-2"), ("task_id", "task-404"), ("policy_revision", "pol-9"),
])
def test_wrong_scope_on_documents_refused(field, value):
    base, deltas, handoff = _chain()
    base[field] = value
    _refuse(base, deltas, handoff)


# --------------------------------------------------------------------------
# c) mandatory state: baseline and every-delta negatives
# --------------------------------------------------------------------------


@pytest.mark.parametrize("mutate", [
    lambda s: s.pop("instructions"),
    lambda s: s.pop("evidence", None) or s.update(evidence={"note": "x"}),
    lambda s: s.update(budget=True),
    lambda s: s.update(status=5),
    lambda s: s["task"].update(requirement_ids="r-1"),
])
def test_baseline_mandatory_missing_null_retyped_refused(mutate):
    base, deltas, handoff = _chain(mutate=mutate)
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("d1, d2", [
    ({"instructions": None}, _UNSET),
    ({"budget": True}, _UNSET),
    ({"status": "paused"}, _UNSET),
    ({"instructions": ""}, _UNSET),
    ({"evidence": 3}, _UNSET),
    ({"task.requirement_ids": ("r-1",)}, _UNSET),
    ({"budget.left": 1}, _UNSET),
    ({"notes": "x"}, {"instructions": None}),
    ({"notes": "x"}, {"budget": "five"}),
    ({"notes": "x"}, {"status": "paused"}),
])
def test_every_delta_mandatory_null_retyped_traversal_refused(d1, d2):
    base, deltas, handoff = _chain(d1_changes=d1, d2_changes=d2)
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("d1r, d2r", [
    (["budget"], _UNSET),
    (["budget.left"], _UNSET),
    (["notes"], ["instructions"]),
    (["notes"], ["evidence.receipt"]),
])
def test_every_delta_mandatory_removal_parent_removal_refused(d1r, d2r):
    base, deltas, handoff = _chain(d1_removals=d1r, d2_removals=d2r)
    _refuse(base, deltas, handoff)


# --------------------------------------------------------------------------
# d) scope/revision/task/cursor bindings and the new-attempt rebind
# --------------------------------------------------------------------------


@pytest.mark.parametrize("field, value", [
    ("tenant_id", "t-2"), ("task_id", "task-404"), ("policy_revision", "pol-9"),
])
def test_foreign_destination_handoff_over_unchanged_bytes_refused(field, value):
    base, deltas, handoff = _chain()
    handoff["scope"][field] = value
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("mutate", [
    lambda s: s["task"].__setitem__("task_id", "task-404"),
    lambda s: s["task"].__setitem__("attempt_id", ""),
    lambda s: s["task"].__setitem__("requirement_ids", "r-1"),
    lambda s: s["revision"].__setitem__("policy_revision", "pol-9"),
    lambda s: s["revision"].__setitem__("schema_version", "w3-f12-manifest/v2"),
    lambda s: s["revision"].__setitem__("source_revision", ""),
    lambda s: s["revision"].__setitem__("schema_version", "other-version"),
])
def test_bad_task_revision_attempt_accepted_schema_binding_refused(mutate):
    base, deltas, handoff = _chain(mutate=mutate)
    _refuse(base, deltas, handoff)


def test_revision_mismatching_trusted_accepted_versions_refused():
    base, deltas, handoff = _chain(
        handoff_mut=lambda h: h.update(accepted_schema_versions=["other-version"]))
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("cursor", [
    {"scope": "dest-1", "position": 0, "epoch": 8},
    {"scope": "dest-1", "position": 0, "epoch": True},
    {"scope": "dest-1", "position": 0, "epoch": -1},
    {"scope": "dest-1", "epoch": 7},
    {"position": 0, "epoch": 7},
    {"scope": "dest-1", "position": 0},
])
def test_bad_cursor_scope_position_epoch_binding_refused(cursor):
    base, deltas, handoff = _chain(cursor=cursor)
    _refuse(base, deltas, handoff)


def test_new_attempt_with_its_own_trusted_handoff_succeeds_untouched():
    base, deltas, handoff = _chain()
    snap = (copy.deepcopy(base), copy.deepcopy(deltas), copy.deepcopy(handoff))
    scope2 = {"tenant_id": "t-2", "task_id": "task-10", "policy_revision": "pol-8"}
    state2 = _fresh_state()
    state2["task"] = {"task_id": "task-10", "attempt_id": "attempt-2",
                      "requirement_ids": ["r-9"]}
    state2["revision"] = {"policy_revision": "pol-8",
                          "schema_version": "w3-f12-manifest/v1",
                          "source_revision": "src-4"}
    state2["config"] = dict(ALT_CONFIG)
    base2 = _base_doc(state=state2,
                      cursor={"scope": "dest-2", "position": 0, "epoch": 9},
                      tenant_id="t-2", task_id="task-10", policy_revision="pol-8")
    nd = _delta_doc("n-1", 1, "cp-base", base2["digest"],
                    changes={"instructions": "second attempt"}, scope=scope2)
    handoff2 = _handoff_doc(base2, nd, scope=scope2)
    handoff2["config_in_force"] = dict(ALT_CONFIG)
    handoff2["epoch_in_force"] = 9
    ctx = restore_checkpoint(base2, [nd], trusted_handoff=handoff2)
    assert ctx.scope == dict(scope2)
    assert ctx.state["task"]["attempt_id"] == "attempt-2"
    assert ctx.state["config"] == dict(ALT_CONFIG)
    assert ctx.chain.terminal_id == "n-1"
    for before, after in zip(snap, (base, deltas, handoff)):
        assert before == after


# --------------------------------------------------------------------------
# e) config immutability and binding re-checks after every delta
# --------------------------------------------------------------------------


def test_missing_config_on_baseline_refused():
    base, deltas, handoff = _chain(mutate=lambda s: s.pop("config"))
    _refuse(base, deltas, handoff)


def test_mismatched_config_on_baseline_refused():
    base, deltas, handoff = _chain(mutate=lambda s: s.update(config=dict(ALT_CONFIG)))
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("d1, d2", [
    ({"config": ALT_CONFIG}, {"config": dict(CONFIG)}),
    ({"task.attempt_id": "attempt-9"}, {}),
    ({"revision.policy_revision": "pol-9"}, {"revision.policy_revision": "pol-7"}),
    ({"revision.schema_version": "w3-f12-manifest/v2"}, {}),
    ({"config.mode": "open"}, {}),
    ({"task.requirement_ids": ["r-9"]}, {}),
])
def test_immutable_binding_change_then_restore_refused_at_offending_delta(d1, d2):
    base, deltas, handoff = _chain(d1_changes=d1, d2_changes=d2)
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("d1r", [
    ["config"], ["task"], ["revision"], ["config.mode"], ["revision.policy_revision"],
])
def test_immutable_binding_removal_refused(d1r):
    base, deltas, handoff = _chain(d1_removals=d1r)
    _refuse(base, deltas, handoff)


# --------------------------------------------------------------------------
# f) point-6 present-but-falsy / wrong-type matrix, by name
# --------------------------------------------------------------------------


@pytest.mark.parametrize("bad", FALSY)
def test_checkpoint_present_but_falsy_refused(bad):
    _, deltas, handoff = _chain()
    _refuse(bad, deltas, handoff)


@pytest.mark.parametrize("bad", FALSY)
def test_trusted_handoff_present_but_falsy_refused(bad):
    base, deltas, _ = _chain()
    _refuse(base, deltas, bad)


def test_trusted_handoff_typed_object_instead_of_raw_mapping_refused():
    base, deltas, handoff = _chain()
    _refuse(base, deltas, TrustedHandoff.from_document(handoff))


@pytest.mark.parametrize("bad", [None, False, 0, "", {}, b"", set(), iter(())])
def test_deltas_present_but_falsy_refused(bad):
    base, deltas, handoff = _chain()
    _refuse(base, bad, handoff)


@pytest.mark.parametrize("member", ["x", 42, {"unrelated": True}])
def test_deltas_non_document_member_refused(member):
    base, (d1, d2), handoff = _chain()
    _refuse(base, [d1, member], handoff)


@pytest.mark.parametrize("field", ["tenant_id", "task_id", "policy_revision"])
@pytest.mark.parametrize("bad", FALSY)
def test_handoff_scope_field_present_but_falsy_refused(field, bad):
    base, deltas, handoff = _chain()
    handoff["scope"][field] = bad
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("bad", [
    None, False, 0, "", [], {}, {"task.requirement_ids": "not-a-mapping"},
])
def test_required_state_schemas_wrong_refused(bad):
    base, deltas, handoff = _chain()
    handoff["required_state_schemas"] = bad
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("bad", [None, False, 0, "", [], {}, {1: "x"}])
def test_config_in_force_wrong_refused(bad):
    base, deltas, handoff = _chain()
    handoff["config_in_force"] = bad
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("bad", [
    None, False, 0, "", {}, [], ("w3-f12-manifest/v1",), [""], [5],
])
def test_accepted_schema_versions_wrong_refused(bad):
    base, deltas, handoff = _chain()
    handoff["accepted_schema_versions"] = bad
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("bad", [None, False, -1, "7"])
def test_epoch_in_force_wrong_refused(bad):
    base, deltas, handoff = _chain()
    handoff["epoch_in_force"] = bad
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("field", ["task", "revision", "config", "cursor"])
@pytest.mark.parametrize("bad", FALSY)
def test_state_or_cursor_field_present_but_falsy_refused(field, bad):
    base, deltas, handoff = _chain()
    (base["state"] if field in base["state"] else base)[field] = bad
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("where, key", [
    ("state", "task"), ("state", "revision"), ("document", "cursor"),
])
def test_missing_task_revision_or_cursor_member_refused(where, key):
    base, deltas, handoff = _chain()
    del (base["state"] if where == "state" else base)[key]
    base["digest"] = document_digest(base)
    _refuse(base, deltas, handoff)


@pytest.mark.parametrize("bad", [None, False, 0, "", []])
def test_delta_changes_present_but_falsy_refused(bad):
    base, (d1, d2), handoff = _chain()
    d1["changes"] = bad
    d1["digest"] = document_digest(d1)
    d2["predecessor_digest"] = d1["digest"]
    d2["digest"] = document_digest(d2)
    handoff = _handoff_doc(base, d2)
    _refuse(base, [d1, d2], handoff)


def test_delta_changes_non_string_key_refused():
    base, (d1, d2), handoff = _chain()
    d1["changes"] = {1: "x"}
    d1["digest"] = document_digest(d1)
    d2["predecessor_digest"] = d1["digest"]
    d2["digest"] = document_digest(d2)
    handoff = _handoff_doc(base, d2)
    _refuse(base, [d1, d2], handoff)


@pytest.mark.parametrize("bad", [None, False, 0, "", {}, [5], [""], ["a..b"]])
def test_delta_removals_wrong_refused(bad):
    base, (d1, d2), handoff = _chain()
    d1["removals"] = bad
    d1["digest"] = document_digest(d1)
    d2["predecessor_digest"] = d1["digest"]
    d2["digest"] = document_digest(d2)
    handoff = _handoff_doc(base, d2)
    _refuse(base, [d1, d2], handoff)


def test_refusal_never_leaks_a_state_value():
    base = _base_doc()
    base["state"]["config"] = {"mode": MARKER}
    base["digest"] = document_digest(base)
    handoff = _handoff_doc(base, base)
    with pytest.raises(IncompleteContext) as excinfo:
        restore_checkpoint(base, (), trusted_handoff=handoff)
    assert MARKER not in str(excinfo.value)


# --------------------------------------------------------------------------
# g) non-canonical inputs and pristine refused documents
# --------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_in_state_refused(bad):
    base = _base_doc()
    base["state"]["budget"] = bad
    handoff = _handoff_doc(base, base)
    _refuse(base, [], handoff)


def test_non_string_mapping_key_in_state_refused():
    base = _base_doc()
    state = base["state"]
    state[1.5] = "x"
    handoff = _handoff_doc(base, base)
    _refuse(base, [], handoff)


def test_non_serializable_value_in_state_refused():
    base = _base_doc()
    # A bytes value is not canonical-json/v1 (json refuses it, allow_nan or
    # not), so it is refused before any digest is produced -- the same
    # non-serializable path the test names -- while staying deepcopy-stable:
    # unlike the original opaque object(), the _refuse snapshot equality below
    # holds, so the no-leak and no-mutation assertions are both satisfiable.
    base["state"]["notes"] = b"NONSER-LEAK-MARKER-eb174-restore-r1-not-json-serializable"
    handoff = _handoff_doc(base, base)
    _refuse(base, [], handoff)


def test_refused_documents_stay_byte_for_byte_value_unchanged():
    base, deltas, handoff = _chain()
    base["state"]["instructions"] = float("nan")
    handoff["config_in_force"] = {1: "x"}
    raw = (base, deltas, handoff)
    snap = copy.deepcopy(raw)
    with pytest.raises(IncompleteContext):
        restore_checkpoint(base, deltas, trusted_handoff=handoff)
    for before, after in zip(snap, raw):
        assert before == after


# --------------------------------------------------------------------------
# correction by overseer1: values that Python calls equal, inputs that leaked
# --------------------------------------------------------------------------


@pytest.mark.parametrize("trusted, claimed", [(1, True), (1, 1.0), (0, False), (True, 1)])
def test_config_equal_in_python_only_refuses(trusted, claimed):
    chain = _chain(
        mutate=lambda state: state["config"].__setitem__("max_retries", claimed),
        handoff_mut=lambda doc: doc["config_in_force"].__setitem__("max_retries", trusted),
    )
    with pytest.raises(IncompleteContext, match="config_in_force"):
        restore_checkpoint(chain[0], chain[1], trusted_handoff=chain[2])


@pytest.mark.parametrize("path, before, after", [("config.max_retries", 1, True), ("task.priority", 0, False)])
def test_a_delta_may_not_retype_a_binding_value(path, before, after):
    field, leaf = path.split(".")

    def handoff(doc):
        if field == "config":
            doc["config_in_force"][leaf] = before

    chain = _chain(
        mutate=lambda state: state[field].__setitem__(leaf, before),
        handoff_mut=handoff,
        d1_changes={path: after},
        d2_changes={path: before},
    )
    with pytest.raises(IncompleteContext, match="immutable"):
        restore_checkpoint(chain[0], chain[1], trusted_handoff=chain[2])


def test_an_unlisted_scope_field_refuses():
    chain = _chain(handoff_mut=lambda doc: doc["scope"].__setitem__("extra", "x"))
    with pytest.raises(IncompleteContext, match="unlisted"):
        restore_checkpoint(chain[0], chain[1], trusted_handoff=chain[2])


def _deep():
    value = []
    for _ in range(100_000):
        value = [value]
    return value


def _cycle():
    value = {}
    value["me"] = value
    return value


@pytest.mark.parametrize("where", ["checkpoint", "delta", "handoff"])
@pytest.mark.parametrize("make", [threading.Lock, lambda: (i for i in ()), _deep, _cycle], ids=["lock", "generator", "deep", "cycle"])
def test_what_is_no_document_refuses_and_never_leaks_a_raw_error(where, make):
    base, deltas, handoff = _chain()
    {"checkpoint": base["state"], "delta": deltas[0]["changes"], "handoff": handoff}[where]["odd"] = make()
    with pytest.raises(IncompleteContext, match="not a canonical document"):
        restore_checkpoint(base, deltas, trusted_handoff=handoff)


def _hostile(kind, method):
    def refuse(self, *args):
        raise TypeError(MARKER)

    return type("Hostile", (kind,), {method: refuse})


@pytest.mark.parametrize("where, kind, method", [
    ("checkpoint", dict, "get"), ("checkpoint", dict, "__contains__"), ("checkpoint", dict, "__getitem__"),
    ("delta", dict, "get"), ("delta", dict, "__getitem__"), ("delta", dict, "__contains__"),
    ("deltas", list, "__iter__"), ("deltas", tuple, "__iter__"),
    ("handoff", dict, "get"), ("handoff", dict, "__getitem__"), ("handoff", dict, "keys"),
])
def test_an_argument_that_raises_when_it_is_read_refuses(where, kind, method):
    """Review 8203793945: the argument itself, not a value inside it."""
    base, deltas, handoff = _chain()
    hostile = _hostile(kind, method)
    if where == "checkpoint":
        base = hostile(base)
    elif where == "delta":
        deltas = [hostile(deltas[0]), deltas[1]]
    elif where == "deltas":
        deltas = hostile(deltas)
    else:
        handoff = hostile(handoff)
    with pytest.raises(IncompleteContext) as caught:
        restore_checkpoint(base, deltas, trusted_handoff=handoff)
    seen, error = [], caught.value
    while error is not None:
        seen.append(str(error))
        error = error.__cause__ or error.__context__
    assert MARKER not in " ".join(seen)


@pytest.mark.parametrize("order", [("evidence", "evidence.receipt"), ("evidence.receipt", "evidence")])
def test_paths_that_contain_each_other_refuse_in_either_order(order):
    """One digest for both orders, but two restored states: neither is accepted."""
    values = {"evidence": {"receipt": "PARENT"}, "evidence.receipt": "CHILD"}
    chain = _chain(d1_changes={path: values[path] for path in order})
    with pytest.raises(IncompleteContext, match="contain each other"):
        restore_checkpoint(chain[0], chain[1], trusted_handoff=chain[2])


def test_paths_that_only_look_alike_are_accepted():
    chain = _chain(d1_changes={"evidence.note": "a", "evidence.notes": "b"})
    restored = restore_checkpoint(chain[0], chain[1], trusted_handoff=chain[2])
    assert restored.state["evidence"]["note"] == "a" and restored.state["evidence"]["notes"] == "b"
