"""V1.5 T4.2 F2: evidence-bound acknowledgement over the F1 journal.

``EvidenceBoundJournal`` composes an existing ``OccurrenceJournal`` gated by
the T4.1 ``validate_chain``: an acknowledgement succeeds only when the stored
occurrence's ``content_digest`` equals the trusted terminal of a fully
validated chain.  Every failure leaves all three F1 files byte-identical; F1's
cursor, conflict, quarantine and idempotency rules stay authoritative.  All
handoffs and chains come from fresh local helpers written against the contract;
every behavioural test imports the F2 API per test, so unmodified main is red.
"""

from __future__ import annotations

import json

import pytest

from lh_harness.checkpoint import (
    AckReceipt,
    CheckpointManifest,
    CollectionError,
    DeltaManifest,
    OccurrenceJournal,
    TrustedHandoff,
    document_digest,
)


def _ebj():
    # Imported per test on purpose: against unmodified origin/main every
    # behavioural test below fails on this import, not be skipped.
    from lh_harness.checkpoint import EvidenceBoundJournal

    return EvidenceBoundJournal


SCOPE = {"tenant_id": "t-2", "task_id": "task-7", "policy_revision": "pol-3"}
SCHEMAS = {
    "instructions": {"type": "string", "min_length": 1},
    "evidence.receipt": {"type": "string", "min_length": 1},
    "budget": {"type": "number"},
    "status": {"type": "string", "enum": ["active", "done"]},
}
BASE_STATE = {
    "instructions": "run the guarded step",
    "evidence": {"receipt": "sha256:base-receipt"},
    "budget": 10,
    "status": "active",
}


def _base(**overrides) -> CheckpointManifest:
    fields = {"checkpoint_id": "cp-base", "sequence": 0,
              "state": json.loads(json.dumps(BASE_STATE)), "scope": dict(SCOPE),
              "cursor": {"round": 0}}
    fields.update(overrides)
    return CheckpointManifest(**fields).with_digest()


def _delta(previous, sequence, **overrides) -> DeltaManifest:
    # ``base_checkpoint_id`` names the immediate predecessor's identity.
    fields = {"delta_id": f"d-{sequence}", "sequence": sequence,
              "base_checkpoint_id": f"d-{sequence - 1}" if sequence > 1 else "cp-base",
              "predecessor_digest": previous, "changes": {}, "removals": (),
              "scope": dict(SCOPE)}
    fields.update(overrides)
    return DeltaManifest(**fields).with_digest()


def _handoff(base, terminal=None, *, expected_terminal=None) -> TrustedHandoff:
    # ``terminal`` defaults to the base itself (a zero-delta base terminal).
    if terminal is None:
        terminal = base
    terminal_id = terminal.delta_id if hasattr(terminal, "delta_id") else terminal.checkpoint_id
    return TrustedHandoff(
        scope=dict(SCOPE), required_state_schemas=dict(SCHEMAS),
        expected_base={"checkpoint_id": base.checkpoint_id, "sequence": base.sequence,
                       "digest": base.digest},
        expected_terminal=expected_terminal
        or {"delta_id": terminal_id, "sequence": terminal.sequence, "digest": terminal.digest},
    )


def _chain(changes2):
    base = _base()
    d1 = _delta(base.digest, 1, changes={"status": "done"})
    d2 = _delta(d1.digest, 2, changes=changes2)
    return base, [d1, d2], _handoff(base, d2), d2.digest


def _occ(content_digest, occurrence_id="occ-1", sequence=1, content_ref="ref://trusted/step",
         evidence_refs=("ev://trusted/receipt",)):
    return {"occurrence_id": occurrence_id, "sequence": sequence, "content_ref": content_ref,
            "content_digest": content_digest, "evidence_refs": list(evidence_refs)}



def _record_digest(occurrence):
    """The spec record digest: ``document_digest`` over the five fields."""
    return document_digest(dict(occurrence))


def _snapshot(root):
    paths = (root / "occurrences.jsonl", root / "quarantine.jsonl", root / "ack.json")
    return {p.name: (p.read_bytes() if p.exists() else None) for p in paths}


def _journal(tmp_path, name="j"):
    root = tmp_path / name
    root.mkdir()
    return OccurrenceJournal(root), root


def _delta_doc_without_sequence():
    # Self-consistent delta document missing "sequence": the chain sorter itself fails (KeyError).
    doc = json.loads(json.dumps(_delta(_base().digest, 1).as_document()))
    del doc["sequence"]
    doc["digest"] = document_digest(doc)
    return doc


def _nan_checkpoint():
    # Scope-valid baseline whose state is not canonical-json/v1: self-digest raises ValueError.
    doc = dict(_base().as_document())
    doc["state"] = {"v": float("nan")}
    return doc


# (a) success: bound ack, restart survival, idempotent repeat, zero-delta


def test_a_bound_ack_succeeds_restarts_and_repeats(tmp_path):
    EBJ = _ebj()
    base, deltas, handoff, terminal = _chain({"instructions": "run the guarded step, v2"})
    journal, root = _journal(tmp_path)
    occ = _occ(terminal)
    assert journal.append(occ).status == "appended"
    rd = _record_digest(occ)
    before = _snapshot(root)
    receipt = EBJ(journal, handoff).acknowledge("occ-1", rd, base, deltas)
    assert isinstance(receipt, AckReceipt)
    assert (receipt.occurrence_id, receipt.sequence, receipt.repeated) == ("occ-1", 1, False)
    assert receipt.record_digest == rd
    after = _snapshot(root)
    assert after["occurrences.jsonl"] == before["occurrences.jsonl"]
    assert after["quarantine.jsonl"] is None
    assert json.loads(after["ack.json"].decode("utf-8")) == {
        "sequence": 1, "occurrence_id": "occ-1", "record_digest": rd}
    restarted = EBJ(OccurrenceJournal(root), handoff)  # fresh journal and wrapper
    repeat = restarted.acknowledge("occ-1", rd, base, deltas)
    assert (repeat.repeated, repeat.sequence, repeat.record_digest) == (True, 1, rd)
    assert _snapshot(root)["ack.json"] == after["ack.json"]
    # Zero-delta case: a base terminal is its own trusted terminal.
    journal2, root2 = _journal(tmp_path, "z")
    occ2 = _occ(base.digest)
    journal2.append(occ2)
    receipt2 = EBJ(journal2, _handoff(base)).acknowledge("occ-1", _record_digest(occ2), base, [])
    assert (receipt2.sequence, receipt2.repeated) == (1, False)


# (b) mandatory state at baseline or after a delta


@pytest.mark.parametrize("label", ["missing", "null", "retyped",
                                   "delta-removal", "delta-null", "delta-retyped"])
def test_b_mandatory_state_negatives_refuse(tmp_path, label):
    EBJ = _ebj()
    if label == "missing":
        # The trusted baseline is missing a required path: no delta can cure it.
        state = json.loads(json.dumps(BASE_STATE))
        del state["budget"]
        base, deltas, handoff = _base(state=state), [], _handoff(_base(state=state))
        terminal = base.digest
    else:
        base, deltas, handoff, terminal = _chain({"instructions": "run the guarded step, v2"})
    if label == "null":
        base = _base(state={**json.loads(json.dumps(BASE_STATE)), "budget": None})
        deltas, handoff, terminal = [], _handoff(base), base.digest
    elif label == "retyped":
        base = _base(state={**json.loads(json.dumps(BASE_STATE)), "budget": "ten"})
        deltas, handoff, terminal = [], _handoff(base), base.digest
    elif label == "delta-removal":
        d1 = _delta(base.digest, 1, removals=("evidence.receipt",))
        deltas, handoff, terminal = [d1], _handoff(base, d1), d1.digest
    elif label == "delta-null":
        d1 = _delta(base.digest, 1, changes={"evidence.receipt": None})
        deltas, handoff, terminal = [d1], _handoff(base, d1), d1.digest
    elif label == "delta-retyped":
        d1 = _delta(base.digest, 1, changes={"evidence.receipt": 42})
        deltas, handoff, terminal = [d1], _handoff(base, d1), d1.digest
    journal, root = _journal(tmp_path)
    occ = _occ(terminal)
    journal.append(occ)
    before = _snapshot(root)
    with pytest.raises(CollectionError):
        EBJ(journal, handoff).acknowledge("occ-1", _record_digest(occ), base, deltas)
    assert _snapshot(root) == before
    assert not (root / "ack.json").exists()


# (c) chain shape: the occurrence id and record digest are correct, the chain is not


@pytest.mark.parametrize("label", ["truncated", "missing-intermediate", "wrong-terminal",
                                   "foreign-scope", "bad-predecessor", "recomputed-self-digest"])
def test_c_chain_shape_negatives_refuse(tmp_path, label):
    EBJ = _ebj()
    base = _base()
    d1 = _delta(base.digest, 1, changes={"status": "done"})
    d2 = _delta(d1.digest, 2, changes={"instructions": "run the guarded step, v2"})
    if label == "truncated":
        deltas, handoff, terminal = [d1], _handoff(base, d2), d2.digest
    elif label == "missing-intermediate":
        deltas, handoff, terminal = [d2], _handoff(base, d2), d2.digest
    elif label == "wrong-terminal":
        deltas = [d1, d2]
        handoff = _handoff(base, d2, expected_terminal={
            "delta_id": d2.delta_id, "sequence": d2.sequence, "digest": "sha256:" + "0" * 64})
        terminal = d2.digest
    elif label == "foreign-scope":
        d1x = _delta(base.digest, 1, changes={"status": "done"},
                     scope={"tenant_id": "t-9", "task_id": "task-7", "policy_revision": "pol-3"})
        deltas, handoff, terminal = [d1x], _handoff(base, d1x), d1x.digest
    elif label == "bad-predecessor":
        d2x = _delta(d1.digest, 2, changes={"instructions": "run the guarded step, v2"},
                     base_checkpoint_id="cp-base")
        deltas, handoff, terminal = [d1, d2x], _handoff(base, d2x), d2x.digest
    else:  # recomputed-self-digest: tampered content, self-digest redone
        doc = json.loads(json.dumps(d2.as_document()))
        doc["changes"] = {"instructions": "tampered and re-digested"}
        doc["digest"] = document_digest(doc)
        deltas, handoff, terminal = [d1, doc], _handoff(base, d2), d2.digest
    journal, root = _journal(tmp_path)
    occ = _occ(terminal)
    journal.append(occ)
    before = _snapshot(root)
    with pytest.raises(CollectionError):
        EBJ(journal, handoff).acknowledge("occ-1", _record_digest(occ), base, deltas)
    assert _snapshot(root) == before
    assert not (root / "ack.json").exists()


# (d) a valid chain proves only its own terminal


def test_d_valid_chain_for_other_content_refuses(tmp_path):
    EBJ = _ebj()
    base, deltas, handoff, terminal = _chain({"instructions": "run the guarded step, v2"})
    _, _, _, other_terminal = _chain({"instructions": "different work"})
    assert other_terminal != terminal
    journal, root = _journal(tmp_path)
    occ = _occ(other_terminal)  # bound to other, valid content
    journal.append(occ)
    before = _snapshot(root)
    with pytest.raises(CollectionError):
        EBJ(journal, handoff).acknowledge("occ-1", _record_digest(occ), base, deltas)
    assert _snapshot(root) == before
    assert not (root / "ack.json").exists()


# (e) F1 failure modes stay authoritative through the wrapper


def test_e_f1_failures_stay_authoritative(tmp_path):
    EBJ = _ebj()
    base, deltas, handoff, terminal = _chain({"instructions": "run the guarded step, v2"})
    journal, root = _journal(tmp_path)
    good, gap, nxt = _occ(terminal), _occ(terminal, "occ-2", 2), _occ(terminal, "occ-3", 3)
    journal.append(good)
    journal.append(gap)
    journal.append(nxt)
    rd_good, rd_gap, rd_nxt = _record_digest(good), _record_digest(gap), _record_digest(nxt)
    wrapper = EBJ(journal, handoff)
    before = _snapshot(root)
    with pytest.raises(CollectionError):  # valid evidence cannot skip a gap
        wrapper.acknowledge("occ-2", rd_gap, base, deltas)
    with pytest.raises(CollectionError):  # wrong record digest: F1 stays authoritative
        wrapper.acknowledge("occ-1", "sha256:" + "0" * 64, base, deltas)
    assert _snapshot(root) == before
    assert wrapper.acknowledge("occ-1", rd_good, base, deltas).repeated is False
    assert wrapper.acknowledge("occ-2", rd_gap, base, deltas).repeated is False
    before = _snapshot(root)
    with pytest.raises(CollectionError):  # a regression is not revived by evidence
        wrapper.acknowledge("occ-1", rd_good, base, deltas)
    clash = _occ(terminal, "occ-3", 3, evidence_refs=("ev://clash",))
    assert journal.append(clash).status == "conflict"
    before = _snapshot(root)
    with pytest.raises(CollectionError):  # a quarantined record stays un-ackable
        wrapper.acknowledge("occ-3", rd_nxt, base, deltas)
    assert _snapshot(root) == before
    restarted = EBJ(OccurrenceJournal(root), handoff)
    with pytest.raises(CollectionError):  # an exact repeat also needs valid evidence
        restarted.acknowledge("occ-2", rd_gap, base, [_delta(base.digest, 1)])
    assert _snapshot(root) == before


# (f) malformed evidence is converted, never leaked


@pytest.mark.parametrize("checkpoint,deltas", [
    (None, []),
    ("junk", None),
    ({}, [{}]),
    (_base(), [_delta_doc_without_sequence()]),
    (_nan_checkpoint(), []),
], ids=["none-checkpoint", "string-checkpoint", "empty-documents",
        "delta-without-sequence", "nan-state"])
def test_f_malformed_evidence_never_leaks(tmp_path, checkpoint, deltas):
    EBJ = _ebj()
    journal, root = _journal(tmp_path)
    occ = _occ("sha256:" + "11" * 32)
    journal.append(occ)
    before = _snapshot(root)
    with pytest.raises(CollectionError):
        EBJ(journal, _handoff(_base())).acknowledge("occ-1", _record_digest(occ), checkpoint, deltas)
    assert _snapshot(root) == before


# (g) the journal remains reference-only after a successful bound ack


def test_g_storage_stays_reference_only(tmp_path):
    EBJ = _ebj()
    base, deltas, handoff, terminal = _chain({"instructions": "run the guarded step, v2"})
    journal, root = _journal(tmp_path)
    occ = _occ(terminal)
    journal.append(occ)
    before = _snapshot(root)
    receipt = EBJ(journal, handoff).acknowledge("occ-1", _record_digest(occ), base, deltas)
    after = _snapshot(root)
    assert set(p.name for p in root.iterdir()) == {"occurrences.jsonl", "ack.json"}
    assert after["occurrences.jsonl"] == before["occurrences.jsonl"]
    record = json.loads(after["occurrences.jsonl"].decode("utf-8").splitlines()[0])
    assert set(record) == {"occurrence_id", "sequence", "content_ref", "content_digest",
                           "evidence_refs", "digest"}
    assert record["content_ref"] == "ref://trusted/step"
    assert record["evidence_refs"] == ["ev://trusted/receipt"]
    assert json.loads(after["ack.json"].decode("utf-8")) == {
        "sequence": 1, "occurrence_id": "occ-1", "record_digest": receipt.record_digest}


def test_h_list_changes_refused(tmp_path):
    base, journal, root = _base(), *_journal(tmp_path)
    doc = {**_delta(base.digest, 1).as_document(), "changes": [1]}
    doc["digest"] = document_digest(doc)
    journal.append(occ := _occ(base.digest))
    before = _snapshot(root)
    with pytest.raises(CollectionError):
        _ebj()(journal, _handoff(base)).acknowledge("occ-1", _record_digest(occ), base, [doc])
    assert _snapshot(root) == before


_CHANGES = [[], None, False, 0, "", [1], "status", {1: "x"}]
_REMOVALS = [None, False, 0, "", {}, "status", [1], [["status"]]]


@pytest.mark.parametrize("field,value", [("changes", v) for v in _CHANGES] + [("removals", v) for v in _REMOVALS])
def test_i_wrong_shape_is_never_no_change(tmp_path, field, value):
    # Digest, terminal and occurrence all agree; only the shape is wrong.
    base, journal, root = _base(), *_journal(tmp_path)
    doc = {**_delta(base.digest, 1).as_document(), field: value}
    try:
        doc["digest"] = document_digest(doc)
    except ValueError:
        doc["digest"] = "sha256:" + "0" * 64
    handoff = _handoff(base, expected_terminal={"delta_id": "d-1", "sequence": 1, "digest": doc["digest"]})
    journal.append(occ := _occ(doc["digest"]))
    before = _snapshot(root)
    with pytest.raises(CollectionError):
        _ebj()(journal, handoff).acknowledge("occ-1", _record_digest(occ), base, [doc])
    assert _snapshot(root) == before


@pytest.mark.parametrize("deltas", ["", {}, b"", bytearray(), memoryview(b""), set(), frozenset(), range(0),
                                    iter(()), {}.keys(), None, 0, False, [None], ["d"], [[]]])
def test_j_wrong_container_is_never_an_empty_chain(tmp_path, deltas):
    base, journal, root = _base(), *_journal(tmp_path)
    journal.append(occ := _occ(base.digest))
    before = _snapshot(root)
    with pytest.raises(CollectionError):
        _ebj()(journal, _handoff(base)).acknowledge("occ-1", _record_digest(occ), base, deltas)
    assert _snapshot(root) == before


def test_k_manifest_object_with_a_string_as_removals_refused(tmp_path):
    base, journal, root = _base(), *_journal(tmp_path)
    delta = _delta(base.digest, 1, removals="xy")
    journal.append(occ := _occ(delta.digest))
    before = _snapshot(root)
    with pytest.raises(CollectionError):
        _ebj()(journal, _handoff(base, delta)).acknowledge("occ-1", _record_digest(occ), base, [delta])
    assert _snapshot(root) == before


def test_l_absent_fields_still_mean_unchanged(tmp_path):
    base, journal, _ = _base(), *_journal(tmp_path)
    doc = {k: v for k, v in _delta(base.digest, 1).as_document().items() if k not in ("changes", "removals")}
    doc["digest"] = document_digest(doc)
    handoff = _handoff(base, expected_terminal={"delta_id": "d-1", "sequence": 1, "digest": doc["digest"]})
    journal.append(occ := _occ(doc["digest"]))
    assert _ebj()(journal, handoff).acknowledge("occ-1", _record_digest(occ), base, [doc]).sequence == 1


def test_m_no_state_value_reaches_a_rendered_error(tmp_path):
    import traceback

    marker = "STATE-VALUE-7c1e"
    base, journal, _ = _base(), *_journal(tmp_path)
    journal.append(occ := _occ(base.digest))
    seen = 0
    for state in ({**BASE_STATE, "status": marker}, {**BASE_STATE, "producer": marker, "question": {"state": marker}},
                  {**BASE_STATE, marker: object()}):
        doc = {"checkpoint_id": "cp-base", "sequence": 0, "state": state, "cursor": {"round": 0}, **SCOPE, marker: 1}
        with pytest.raises(CollectionError) as caught:
            _ebj()(journal, _handoff(base)).acknowledge("occ-1", _record_digest(occ), doc, [])
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        assert marker not in "".join(traceback.format_exception_only(caught.value)) + str(caught.value)
        seen += 1
    assert seen == 3
