"""H1: handoff packet, receiver acknowledgement, source release decision.

Tests for ``lh_harness.checkpoint.handoff`` written against the contract
before the module exists: on the exact base commit every behavioural test
here fails at its per-test import helper (``_mod``), exactly like the F2
evidence tests -- red by construction, never skipped.  Digests are
recomputed independently in ``_digest`` (``sha256:`` over sorted compact
JSON of the document with its own ``digest`` key excluded), never trusted
from a document.  Only contract sections 1 through 4 live in this file;
sections 5 through 7 are a separate slice.
"""

from __future__ import annotations

import copy
import hashlib
import json

import pytest


def _mod():
    # Imported per test on purpose: against unmodified origin/main every
    # behavioural test below fails on this import, not skipped.
    from lh_harness.checkpoint import handoff

    return handoff


def _digest(doc):
    # The test's own content digest: the document's ``digest`` key excluded,
    # sorted keys, compact separators, non-finite numbers refused.
    unsigned = {key: value for key, value in doc.items() if key != "digest"}
    payload = json.dumps(
        unsigned, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


SCOPE = {
    "tenant_id": "t-172",
    "task_id": "task-172",
    "policy_revision": "pol-9",
}
SENDER = {"runtime_id": "rt-sender-a", "epoch": 1}
RECEIVER = {"runtime_id": "rt-receiver-b", "epoch": 3}
THIRD = {"runtime_id": "rt-third-c", "epoch": 3}
CHECKPOINT = {
    "terminal_id": "terminal-42",
    "sequence": 7,
    "digest": "sha256:" + "ab" * 32,
}
EVIDENCE = "sha256:" + "cd" * 32
EFFECTS_DONE = [
    {"effect_id": "efx-1", "state": "done", "evidence_digest": EVIDENCE},
]
EFFECTS_MIXED = [
    {"effect_id": "efx-1", "state": "done", "evidence_digest": EVIDENCE},
    {"effect_id": "efx-2", "state": "not_started", "evidence_digest": None},
]
OPEN_WORK = ["work-1", "work-2"]
NEXT_ACTION = {"action_id": "act-9", "kind": "resume"}


def _packet_doc(**overrides):
    """A handoff-packet/v1 document with a self-consistent recomputed digest."""
    doc = {
        "schema": "handoff-packet/v1",
        "packet_id": "pkt-172",
        "scope": copy.deepcopy(SCOPE),
        "sender": copy.deepcopy(SENDER),
        "receiver": copy.deepcopy(RECEIVER),
        "checkpoint": copy.deepcopy(CHECKPOINT),
        "outstanding_effects": copy.deepcopy(EFFECTS_DONE),
        "open_work": list(OPEN_WORK),
        "next_action": copy.deepcopy(NEXT_ACTION),
    }
    doc.update(overrides)
    doc["digest"] = _digest(doc)
    return doc


def _ack_doc(packet, *, decision="accept", effects=None):
    """A handoff-ack/v1 document whose identity comes from ``packet`` only."""
    if effects is None:
        effects = [
            {"effect_id": entry["effect_id"], "state": entry["state"]}
            for entry in packet["outstanding_effects"]
        ]
    doc = {
        "schema": "handoff-ack/v1",
        "packet_id": packet["packet_id"],
        "packet_digest": packet["digest"],
        "receiver": copy.deepcopy(packet["receiver"]),
        "checkpoint_digest": packet["checkpoint"]["digest"],
        "effects": copy.deepcopy(effects),
        "next_action_id": packet["next_action"]["action_id"],
        "decision": decision,
    }
    doc["digest"] = _digest(doc)
    return doc


def _trusted(packet=None):
    """The caller's own authenticated facts, never read from a packet.

    With no argument these are the canonical facts of the fixture packet;
    pass the packet under test to keep its identity facts aligned so a test
    isolates exactly the violation it names.
    """
    if packet is None:
        packet = _packet_doc()
    return {
        "scope": copy.deepcopy(packet["scope"]),
        "sender": copy.deepcopy(packet["sender"]),
        "receiver": copy.deepcopy(packet["receiver"]),
        "checkpoint": copy.deepcopy(packet["checkpoint"]),
    }


def _expect_refusal(fn):
    """One call must be refused with HandoffError, nothing else."""
    mod = _mod()
    with pytest.raises(mod.HandoffError):
        fn()


# --------------------------------------------------------------------------
# Section 1: complete accepted handoffs, exact repeats, independence
# --------------------------------------------------------------------------


def test_1a_full_accept_with_effects():
    mod = _mod()
    packet = _packet_doc()
    ack = _ack_doc(packet)
    receipt = mod.decide_release(packet, [ack], trusted=_trusted())
    assert receipt.may_release is True
    assert receipt.reason == "accepted"
    assert receipt.packet_digest == packet["digest"]
    assert receipt.ack_digest == ack["digest"]


def test_1b_accept_without_effects_or_open_work():
    mod = _mod()
    packet = _packet_doc(outstanding_effects=[], open_work=[])
    ack = _ack_doc(packet)
    receipt = mod.decide_release(packet, [ack], trusted=_trusted())
    assert (receipt.may_release, receipt.reason) == (True, "accepted")
    assert receipt.packet_digest == packet["digest"]
    assert receipt.ack_digest == ack["digest"]


def test_1c_exact_ack_repeats_count_once():
    mod = _mod()
    packet = _packet_doc()
    ack = _ack_doc(packet)
    receipts = [
        mod.decide_release(
            copy.deepcopy(packet),
            [copy.deepcopy(ack), copy.deepcopy(ack)],
            trusted=copy.deepcopy(_trusted()),
        )
        for _ in range(3)
    ]
    assert all(r.may_release is True and r.reason == "accepted" for r in receipts)
    assert {r.ack_digest for r in receipts} == {ack["digest"]}
    assert receipts[0].packet_digest == packet["digest"]


def test_1d_result_independent_of_input_objects():
    mod = _mod()
    packet_a, packet_b = _packet_doc(), _packet_doc()
    assert packet_a == packet_b
    ack_a, ack_b = _ack_doc(packet_a), _ack_doc(packet_b)
    trusted_a, trusted_b = _trusted(), _trusted()
    first = mod.decide_release(packet_a, [ack_a], trusted=trusted_a)
    second = mod.decide_release(packet_b, [ack_b], trusted=trusted_b)
    assert (first.may_release, first.reason, first.packet_digest, first.ack_digest) == (
        second.may_release, second.reason, second.packet_digest, second.ack_digest
    )
    # Later mutation of the first batch's inputs must not move either the
    # already-returned decision or a decision computed from the untouched
    # batch: no object is shared with the inputs.
    snapshot = (
        first.may_release, first.reason, first.packet_digest, first.ack_digest
    )
    packet_a["open_work"].append("work-99")
    ack_a["effects"].append({"effect_id": "efx-9", "state": "done"})
    third = mod.decide_release(packet_b, [ack_b], trusted=trusted_b)
    assert (
        first.may_release, first.reason, first.packet_digest, first.ack_digest
    ) == snapshot
    assert (third.may_release, third.reason) == (True, "accepted")
    assert third.ack_digest == ack_b["digest"]


def test_1e_builders_match_independent_digest_and_decide():
    mod = _mod()
    packet = mod.build_packet(
        packet_id="pkt-172",
        scope=copy.deepcopy(SCOPE),
        sender=copy.deepcopy(SENDER),
        receiver=copy.deepcopy(RECEIVER),
        checkpoint=copy.deepcopy(CHECKPOINT),
        outstanding_effects=copy.deepcopy(EFFECTS_DONE),
        open_work=list(OPEN_WORK),
        next_action=copy.deepcopy(NEXT_ACTION),
    )
    assert packet["digest"] == _digest(packet)
    assert set(packet) == {
        "schema", "packet_id", "scope", "sender", "receiver", "checkpoint",
        "outstanding_effects", "open_work", "next_action", "digest",
    }
    ack = mod.build_ack(
        packet,
        receiver=copy.deepcopy(RECEIVER),
        effects=[{"effect_id": "efx-1", "state": "done"}],
        decision="accept",
    )
    assert ack["digest"] == _digest(ack)
    # Identities are taken from the packet, not from the caller.
    assert (
        ack["packet_id"], ack["packet_digest"],
        ack["checkpoint_digest"], ack["next_action_id"],
    ) == ("pkt-172", packet["digest"], CHECKPOINT["digest"], "act-9")
    receipt = mod.decide_release(packet, [ack], trusted=_trusted())
    assert (receipt.may_release, receipt.reason) == (True, "accepted")


# --------------------------------------------------------------------------
# Section 2: each refusal reason; unknown is reported before disagreement
# --------------------------------------------------------------------------


def test_2a_no_acknowledgement_keeps_the_source():
    mod = _mod()
    packet = _packet_doc()
    receipt = mod.decide_release(packet, [], trusted=_trusted())
    assert receipt.may_release is False
    assert receipt.reason == "no_acknowledgement"
    assert receipt.packet_digest == packet["digest"]
    assert receipt.ack_digest is None


def test_2b_decline_keeps_the_source():
    mod = _mod()
    packet = _packet_doc()
    ack = _ack_doc(packet, decision="decline")
    receipt = mod.decide_release(packet, [ack], trusted=_trusted())
    assert (receipt.may_release, receipt.reason) == (False, "declined")
    assert receipt.ack_digest == ack["digest"]


def test_2c_unknown_effect_in_the_packet_keeps_the_source():
    mod = _mod()
    packet = _packet_doc(outstanding_effects=[
        {"effect_id": "efx-1", "state": "unknown", "evidence_digest": None},
    ])
    ack = _ack_doc(packet)  # the receiver's own statement is "unknown" too
    receipt = mod.decide_release(packet, [ack], trusted=_trusted())
    assert (receipt.may_release, receipt.reason) == (False, "unknown_effect")


def test_2d_unknown_effect_in_the_acknowledgement_keeps_the_source():
    mod = _mod()
    packet = _packet_doc()  # the packet itself says efx-1 is done
    ack = _ack_doc(packet, effects=[{"effect_id": "efx-1", "state": "unknown"}])
    receipt = mod.decide_release(packet, [ack], trusted=_trusted())
    assert (receipt.may_release, receipt.reason) == (False, "unknown_effect")


def test_2e_effect_disagreement_keeps_the_source():
    mod = _mod()
    packet = _packet_doc()  # the packet says efx-1 is done
    ack = _ack_doc(packet, effects=[{"effect_id": "efx-1", "state": "not_started"}])
    receipt = mod.decide_release(packet, [ack], trusted=_trusted())
    assert (receipt.may_release, receipt.reason) == (False, "effect_disagreement")


def test_2f_unknown_wins_over_disagreement():
    mod = _mod()
    # efx-1 is unknown; efx-2 disagrees.  The unknown effect is reported
    # first, whatever the disagreement.
    packet = _packet_doc(outstanding_effects=[
        {"effect_id": "efx-1", "state": "unknown", "evidence_digest": None},
        {"effect_id": "efx-2", "state": "done", "evidence_digest": EVIDENCE},
    ])
    ack = _ack_doc(packet, effects=[
        {"effect_id": "efx-1", "state": "unknown"},
        {"effect_id": "efx-2", "state": "not_started"},
    ])
    receipt = mod.decide_release(packet, [ack], trusted=_trusted())
    assert (receipt.may_release, receipt.reason) == (False, "unknown_effect")


# --------------------------------------------------------------------------
# Section 3: identity and binding refusals, all HandoffError
# --------------------------------------------------------------------------


def test_3a_self_acknowledgement_refused():
    mod = _mod()
    packet = _packet_doc()
    ack = _ack_doc(packet)
    self_ack = copy.deepcopy(ack)
    self_ack["receiver"] = copy.deepcopy(packet["sender"])
    self_ack["digest"] = _digest(self_ack)
    _expect_refusal(
        lambda: mod.decide_release(packet, [self_ack], trusted=_trusted())
    )


def test_3b_sender_equal_receiver_other_epoch_refused():
    mod = _mod()
    packet = _packet_doc(
        sender={"runtime_id": "rt-same", "epoch": 1},
        receiver={"runtime_id": "rt-same", "epoch": 2},
    )
    _expect_refusal(
        lambda: mod.decide_release(packet, [_ack_doc(packet)], trusted=_trusted(packet))
    )


def test_3c_third_runtime_refused():
    mod = _mod()
    packet = _packet_doc()
    ack = copy.deepcopy(_ack_doc(packet))
    ack["receiver"] = copy.deepcopy(THIRD)
    ack["digest"] = _digest(ack)
    _expect_refusal(
        lambda: mod.decide_release(packet, [ack], trusted=_trusted())
    )


def test_3d_stale_receiver_epoch_refused():
    mod = _mod()
    packet = _packet_doc()
    ack = copy.deepcopy(_ack_doc(packet))
    ack["receiver"] = {"runtime_id": RECEIVER["runtime_id"], "epoch": 2}
    ack["digest"] = _digest(ack)
    _expect_refusal(
        lambda: mod.decide_release(packet, [ack], trusted=_trusted())
    )


def test_3e_future_receiver_epoch_refused():
    mod = _mod()
    packet = _packet_doc()
    ack = copy.deepcopy(_ack_doc(packet))
    ack["receiver"] = {"runtime_id": RECEIVER["runtime_id"], "epoch": 4}
    ack["digest"] = _digest(ack)
    _expect_refusal(
        lambda: mod.decide_release(packet, [ack], trusted=_trusted())
    )


def test_3f_another_scope_refused():
    mod = _mod()
    packet = _packet_doc(scope={
        "tenant_id": "t-999", "task_id": "task-172", "policy_revision": "pol-9",
    })
    _expect_refusal(
        lambda: mod.decide_release(packet, [_ack_doc(packet)], trusted=_trusted())
    )


def test_3g_another_checkpoint_refused():
    mod = _mod()
    packet = _packet_doc(checkpoint={
        "terminal_id": "terminal-42",
        "sequence": 7,
        "digest": "sha256:" + "00" * 32,
    })
    _expect_refusal(
        lambda: mod.decide_release(packet, [_ack_doc(packet)], trusted=_trusted())
    )


def test_3h_tampered_packet_with_recomputed_own_digest_refused():
    mod = _mod()
    packet = _packet_doc()
    tampered = copy.deepcopy(packet)
    tampered["checkpoint"]["sequence"] = CHECKPOINT["sequence"] + 1
    tampered["digest"] = _digest(tampered)  # self-consistent over the tamper
    ack = _ack_doc(packet)  # issued for the untampered packet
    _expect_refusal(
        lambda: mod.decide_release(tampered, [ack], trusted=_trusted())
    )


def test_3i_acknowledgement_for_another_packet_refused():
    mod = _mod()
    packet = _packet_doc()
    other = _packet_doc(packet_id="pkt-other", open_work=[])
    _expect_refusal(
        lambda: mod.decide_release(packet, [_ack_doc(other)], trusted=_trusted())
    )


def test_3j_two_different_acknowledgements_conflict():
    mod = _mod()
    packet = _packet_doc()
    accept = _ack_doc(packet, decision="accept")
    decline = _ack_doc(packet, decision="decline")
    _expect_refusal(
        lambda: mod.decide_release(packet, [accept, decline], trusted=_trusted())
    )
    # Even two accepting acknowledgements conflict when their digests differ.
    packet2 = _packet_doc(outstanding_effects=[
        {"effect_id": "efx-1", "state": "done", "evidence_digest": EVIDENCE},
        {"effect_id": "efx-2", "state": "done", "evidence_digest": EVIDENCE},
    ])
    ordered = _ack_doc(packet2)
    shuffled = _ack_doc(packet2, effects=[
        {"effect_id": "efx-2", "state": "done"},
        {"effect_id": "efx-1", "state": "done"},
    ])
    assert ordered["digest"] != shuffled["digest"]
    _expect_refusal(
        lambda: mod.decide_release(packet2, [ordered, shuffled], trusted=_trusted())
    )


# --------------------------------------------------------------------------
# Section 4: the effect statement and the evidence_digest binding
# --------------------------------------------------------------------------


def test_4a_acknowledgement_missing_an_effect_refused():
    mod = _mod()
    packet = _packet_doc(outstanding_effects=copy.deepcopy(EFFECTS_MIXED))
    ack = _ack_doc(packet, effects=[{"effect_id": "efx-1", "state": "done"}])
    _expect_refusal(
        lambda: mod.decide_release(packet, [ack], trusted=_trusted())
    )


def test_4b_acknowledgement_with_an_extra_effect_refused():
    mod = _mod()
    packet = _packet_doc()
    ack = _ack_doc(packet, effects=[
        {"effect_id": "efx-1", "state": "done"},
        {"effect_id": "efx-ghost", "state": "done"},
    ])
    _expect_refusal(
        lambda: mod.decide_release(packet, [ack], trusted=_trusted())
    )


def test_4c_acknowledgement_with_a_duplicated_effect_refused():
    mod = _mod()
    packet = _packet_doc()
    ack = _ack_doc(packet, effects=[
        {"effect_id": "efx-1", "state": "done"},
        {"effect_id": "efx-1", "state": "done"},
    ])
    _expect_refusal(
        lambda: mod.decide_release(packet, [ack], trusted=_trusted())
    )


def test_4d_acknowledgement_effects_in_another_order_accepted():
    mod = _mod()
    packet = _packet_doc(outstanding_effects=copy.deepcopy(EFFECTS_MIXED))
    ack = _ack_doc(packet, effects=[
        {"effect_id": "efx-2", "state": "not_started"},
        {"effect_id": "efx-1", "state": "done"},
    ])
    receipt = mod.decide_release(packet, [ack], trusted=_trusted())
    assert (receipt.may_release, receipt.reason) == (True, "accepted")


def test_4e_packet_with_duplicated_effect_id_refused():
    mod = _mod()
    packet = _packet_doc(outstanding_effects=[
        {"effect_id": "efx-1", "state": "done", "evidence_digest": EVIDENCE},
        {"effect_id": "efx-1", "state": "unknown", "evidence_digest": None},
    ])
    _expect_refusal(
        lambda: mod.decide_release(packet, [_ack_doc(packet)], trusted=_trusted())
    )


def test_4f_done_effect_without_evidence_digest_refused():
    mod = _mod()
    packet = _packet_doc(outstanding_effects=[
        {"effect_id": "efx-1", "state": "done", "evidence_digest": None},
    ])
    _expect_refusal(
        lambda: mod.decide_release(packet, [_ack_doc(packet)], trusted=_trusted())
    )


def test_4g_not_started_effect_with_evidence_digest_refused():
    mod = _mod()
    packet = _packet_doc(outstanding_effects=[
        {"effect_id": "efx-1", "state": "not_started", "evidence_digest": EVIDENCE},
    ])
    _expect_refusal(
        lambda: mod.decide_release(packet, [_ack_doc(packet)], trusted=_trusted())
    )


def test_4h_unknown_effect_with_evidence_digest_refused():
    mod = _mod()
    packet = _packet_doc(outstanding_effects=[
        {"effect_id": "efx-1", "state": "unknown", "evidence_digest": EVIDENCE},
    ])
    _expect_refusal(
        lambda: mod.decide_release(packet, [_ack_doc(packet)], trusted=_trusted())
    )
