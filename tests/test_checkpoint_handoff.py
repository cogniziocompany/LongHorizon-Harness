"""H1: handoff packet, receiver acknowledgement, source release decision.

Tests for ``lh_harness.checkpoint.handoff`` written against the contract
before the module exists: on the exact base commit every behavioural test
here fails at its per-test import helper (``_mod``), exactly like the F2
evidence tests -- red by construction, never skipped.  Digests are
recomputed independently in ``_digest`` (``sha256:`` over sorted compact
JSON of the document with its own ``digest`` key excluded), never trusted
from a document.  Contract sections 1 through 7 live in this file.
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



# --------------------------------------------------------------------------
# Section 5: the falsy and wrong-type matrix, parametrized by field name
# --------------------------------------------------------------------------

#: Present-but-falsy values: refused by name for every argument and field,
#: except the two packet lists that may be empty and an ``evidence_digest``
#: ``None`` where its state asks for it.
FALSY = [None, False, 0, "", [], {}]

#: An epoch or a sequence is an int: not a bool, not a float, not negative.
INT_STRICT = [True, 1.0, -1]

#: Values for a field whose value must be a nonempty string.
NON_STRING_ID = [7, 1.0, b"x", {"k": 1}, (1, 2), {"x"}, object()]

#: Well-formed digest strings are legal as content; these are not digests at
#: all: wrong prefix, uppercase, short, long, or not a string.
BAD_DIGEST_FORMAT = ["sha256:" + "AB" * 32, "sha256:" + "0" * 63,
                     "sha256:" + "0" * 65, "abc:" + "0" * 64, None, 12]
#: A self-consistent digest is recomputed, never trusted: a well-formed hex
#: that does not match the content is refused as well.
BAD_SELF_DIGEST = BAD_DIGEST_FORMAT + ["sha256:" + "9" * 64]

#: The closed effect-state vocabulary, violated one way or another.
BAD_EFFECT_STATE = ["", "done ", "Done", "pending", "DONE", "not-started",
                    0, 1.0, [], {}]

#: The closed decision vocabulary, violated one way or another.
BAD_DECISION = ["", "accept ", "Accept", "accepted", "declined", 0, 1.0, [], {}]

#: Values that are not a mapping, for the closed-mapping fields.
_NON_MAPPING = [None, "", 0, False, 1.0, "rt", [], (), b"x", {"k": 1},
                {"x"}, (1, 2), object()]


def _set_field(target, dotted, value):
    """Set ``dotted`` (int segments index into lists) to ``value``."""
    if dotted in target:
        # A container-level argument (``packet``, ``acks``): replace itself.
        target[dotted] = value
        return
    parts = dotted.split(".")
    node = target
    for part in parts[:-1]:
        node = node[int(part)] if part.isdigit() else node[part]
    last = parts[-1]
    if last.isdigit():
        node[int(last)] = value
    else:
        node[last] = value


def _packet_arg_kwargs():
    return dict(
        packet_id="pkt-172", scope=copy.deepcopy(SCOPE),
        sender=copy.deepcopy(SENDER), receiver=copy.deepcopy(RECEIVER),
        checkpoint=copy.deepcopy(CHECKPOINT),
        outstanding_effects=copy.deepcopy(EFFECTS_DONE),
        open_work=list(OPEN_WORK), next_action=copy.deepcopy(NEXT_ACTION))


def _packet_arg_cases():
    cases = [("packet_id", v) for v in FALSY + NON_STRING_ID]
    for sub in ("tenant_id", "task_id", "policy_revision"):
        cases += [(f"scope.{sub}", v) for v in FALSY + NON_STRING_ID]
    for parent in ("sender", "receiver"):
        cases += [(parent, v) for v in FALSY + _NON_MAPPING]
        cases += [(f"{parent}.runtime_id", v) for v in FALSY + NON_STRING_ID]
        # A non-negative int is a legal epoch; bool, float and negative are not.
        cases += [(f"{parent}.epoch", v) for v in (False, 1.0, -1)]
    cases += [("checkpoint", v) for v in FALSY + _NON_MAPPING]
    cases += [("checkpoint.terminal_id", v) for v in FALSY + NON_STRING_ID]
    cases += [("checkpoint.sequence", v) for v in (False, 1.0, -1)]
    cases += [("checkpoint.digest", v) for v in FALSY + _NON_MAPPING + BAD_DIGEST_FORMAT]
    # The two lists may be empty; every other falsy value refuses.
    cases += [("outstanding_effects", v) for v in (None, False, 0, "", {}, "x", b"x")]
    cases += [("outstanding_effects.0.effect_id", v) for v in FALSY + NON_STRING_ID]
    cases += [("outstanding_effects.0.state", v) for v in FALSY + _NON_MAPPING + BAD_EFFECT_STATE]
    cases += [("outstanding_effects.0.evidence_digest", v)
              for v in [False, 1.0, ""] + _NON_MAPPING + BAD_DIGEST_FORMAT + ["x"]]
    cases += [("open_work", v) for v in (None, False, 0, "", {}, "x", b"x")]
    cases += [("open_work.0", v) for v in FALSY + NON_STRING_ID]
    cases += [("next_action", v) for v in FALSY + _NON_MAPPING]
    cases += [("next_action.action_id", v) for v in FALSY + NON_STRING_ID]
    cases += [("next_action.kind", v) for v in FALSY + NON_STRING_ID]
    return cases


@pytest.mark.parametrize("field, value", _packet_arg_cases())
def test_5a_build_packet_argument_matrix(field, value):
    mod = _mod()
    kwargs = _packet_arg_kwargs()
    _set_field(kwargs, field, value)
    _expect_refusal(lambda: mod.build_packet(**kwargs))


def _ack_arg_kwargs():
    return dict(receiver=copy.deepcopy(RECEIVER),
                effects=[{"effect_id": "efx-1", "state": "done"}],
                decision="accept")


def _ack_arg_cases():
    cases = [("packet", v) for v in FALSY + _NON_MAPPING]
    cases += [("packet.schema", "handoff-packet/v2")]
    cases += [("packet.digest", BAD_SELF_DIGEST[-1])]
    cases += [(f"packet.sender.epoch", v) for v in (True, 1.0)]
    cases += [(f"packet.receiver.epoch", v) for v in (True, 1.0)]
    cases += [(f"packet.checkpoint.sequence", v) for v in (True, 1.0)]
    cases += [("receiver", v) for v in FALSY + _NON_MAPPING]
    cases += [("receiver.runtime_id", v) for v in FALSY + NON_STRING_ID]
    cases += [("receiver.epoch", v) for v in (False, 1.0, -1)]
    cases += [("effects", v) for v in FALSY + _NON_MAPPING]
    cases += [("effects.0", v) for v in FALSY + _NON_MAPPING]
    cases += [("effects.0.effect_id", v) for v in FALSY + NON_STRING_ID]
    cases += [("effects.0.state", v) for v in FALSY + _NON_MAPPING + BAD_EFFECT_STATE]
    cases += [("decision", v) for v in FALSY + _NON_MAPPING + BAD_DECISION]
    return cases


@pytest.mark.parametrize("field, value", _ack_arg_cases())
def test_5b_build_ack_argument_matrix(field, value):
    mod = _mod()
    packet = _packet_doc()
    kwargs = _ack_arg_kwargs()
    if field == "packet":
        packet = value
    elif field.startswith("packet."):
        _set_field(packet, field[len("packet."):], value)
    else:
        _set_field(kwargs, field, value)
    _expect_refusal(lambda: mod.build_ack(packet, **kwargs))


def _raw_ack_cases():
    cases = [("schema", v) for v in FALSY + _NON_MAPPING + ["handoff-ack/v2"]]
    cases += [("packet_id", v) for v in FALSY + NON_STRING_ID]
    cases += [("packet_digest", v) for v in FALSY + _NON_MAPPING + BAD_SELF_DIGEST]
    cases += [("checkpoint_digest", v) for v in FALSY + _NON_MAPPING + BAD_SELF_DIGEST]
    cases += [("next_action_id", v) for v in FALSY + NON_STRING_ID]
    cases += [("decision", v) for v in FALSY + _NON_MAPPING + BAD_DECISION]
    cases += [("digest", v) for v in FALSY + _NON_MAPPING + BAD_SELF_DIGEST]
    cases += [("receiver", v) for v in FALSY + _NON_MAPPING]
    cases += [("receiver.runtime_id", v) for v in FALSY + NON_STRING_ID]
    cases += [("receiver.epoch", v) for v in (False, 1.0, -1)]
    cases += [("effects", v) for v in FALSY + _NON_MAPPING]
    cases += [("effects.0", v) for v in FALSY + _NON_MAPPING]
    cases += [("effects.0.effect_id", v) for v in FALSY + NON_STRING_ID]
    cases += [("effects.0.state", v) for v in FALSY + _NON_MAPPING + BAD_EFFECT_STATE]
    return cases


@pytest.mark.parametrize("field, value", _raw_ack_cases())
def test_5c_ack_document_field_matrix(field, value):
    mod = _mod()
    packet = _packet_doc()
    ack = _ack_doc(packet)
    _set_field(ack, field, value)
    _expect_refusal(
        lambda: mod.decide_release(packet, [ack], trusted=_trusted()))


def _raw_packet_cases():
    cases = [("schema", v) for v in FALSY + _NON_MAPPING + ["handoff-packet/v2"]]
    cases += [("digest", v) for v in FALSY + _NON_MAPPING + BAD_SELF_DIGEST]
    cases += [("packet", v) for v in FALSY + _NON_MAPPING]
    return cases


@pytest.mark.parametrize("field, value", _raw_packet_cases())
def test_5d_packet_document_field_matrix(field, value):
    mod = _mod()
    if field == "packet":
        _expect_refusal(
            lambda: mod.decide_release(value, [_ack_doc(_packet_doc())],
                                       trusted=_trusted()))
        return
    packet = _packet_doc()
    ack = _ack_doc(packet)
    _set_field(packet, field, value)
    _expect_refusal(
        lambda: mod.decide_release(packet, [ack], trusted=_trusted()))


def _int_position_cases():
    return [("packet.sender.epoch", "packet"), ("packet.receiver.epoch", "packet"),
            ("packet.checkpoint.sequence", "packet"),
            ("trusted.sender.epoch", "trusted"), ("trusted.receiver.epoch", "trusted"),
            ("build.sender.epoch", "build"), ("build.receiver.epoch", "build"),
            ("build.checkpoint.sequence", "build")]


@pytest.mark.parametrize("position, kind", _int_position_cases())
@pytest.mark.parametrize("value", [True, 1.0])
def test_5e_int_positions_reject_bool_and_float(position, kind, value):
    mod = _mod()
    if kind == "build":
        kwargs = _packet_arg_kwargs()
        _set_field(kwargs, position[len("build."):], value)
        _expect_refusal(lambda: mod.build_packet(**kwargs))
    elif kind == "packet":
        packet = _packet_doc()
        ack = _ack_doc(packet)
        _set_field(packet, position[len("packet."):], value)
        _expect_refusal(
            lambda: mod.decide_release(packet, [ack], trusted=_trusted()))
    else:
        packet = _packet_doc()
        ack = _ack_doc(packet)
        trusted = _trusted()
        _set_field(trusted, position[len("trusted."):], value)
        _expect_refusal(
            lambda: mod.decide_release(packet, [ack], trusted=trusted))


def _spent_iterator():
    iterator = iter([1])
    next(iterator)
    return iterator


def _two_acks_second_malformed():
    packet = _packet_doc()
    return [_ack_doc(packet), {"schema": "handoff-ack/v1"}]


def _single_ack_not_list():
    return _ack_doc(_packet_doc())


def _self_referencing_acks():
    document = {"ack": None}
    document["self"] = document
    return document


ACKS_BAD_CONTAINERS = [
    ("list-of-non-mapping", lambda: ["x"]),
    ("dict", lambda: {"ack": 1}),
    ("set", lambda: {"a"}),
    ("bytes", lambda: b"ack"),
    ("bytearray", lambda: bytearray(b"ack")),
    ("tuple-of-non-mapping", lambda: (1,)),
    ("none", lambda: None),
    ("string", lambda: "ack"),
    ("int", lambda: 5),
    ("float", lambda: 5.0),
    ("bool", lambda: True),
    ("generator", lambda: (1 for _ in range(1))),
    ("spent-iterator", _spent_iterator),
    ("single-ack-not-list", _single_ack_not_list),
    ("second-entry-malformed", _two_acks_second_malformed),
    ("self-reference", _self_referencing_acks),
]


@pytest.mark.parametrize("label, factory", ACKS_BAD_CONTAINERS)
def test_5f_acks_container_matrix(label, factory):
    mod = _mod()
    packet = _packet_doc()
    value = factory()
    _expect_refusal(
        lambda: mod.decide_release(packet, value, trusted=_trusted()))


def test_5g_missing_and_unlisted_fields():
    mod = _mod()
    packet_fields = ("schema", "packet_id", "scope", "sender", "receiver",
                     "checkpoint", "outstanding_effects", "open_work",
                     "next_action", "digest")
    for missing in packet_fields:
        packet = _packet_doc()
        del packet[missing]
        _expect_refusal(
            lambda packet=packet: mod.decide_release(
                packet, [_ack_doc(_packet_doc())], trusted=_trusted()))
    unlisted = _packet_doc()
    unlisted["extra"] = 1
    _expect_refusal(
        lambda: mod.decide_release(unlisted, [_ack_doc(unlisted)],
                                   trusted=_trusted()))
    for missing in ("task_id", "policy_revision", "tenant_id"):
        packet = _packet_doc()
        del packet["scope"][missing]
        _expect_refusal(
            lambda packet=packet: mod.decide_release(
                packet, [_ack_doc(_packet_doc())], trusted=_trusted()))
    for missing in ("runtime_id", "epoch"):
        packet = _packet_doc()
        del packet["sender"][missing]
        _expect_refusal(
            lambda packet=packet: mod.decide_release(
                packet, [_ack_doc(_packet_doc())], trusted=_trusted()))
    for missing in ("terminal_id", "sequence", "digest"):
        packet = _packet_doc()
        del packet["checkpoint"][missing]
        _expect_refusal(
            lambda packet=packet: mod.decide_release(
                packet, [_ack_doc(_packet_doc())], trusted=_trusted()))
    for missing in ("action_id", "kind"):
        packet = _packet_doc()
        del packet["next_action"][missing]
        _expect_refusal(
            lambda packet=packet: mod.decide_release(
                packet, [_ack_doc(_packet_doc())], trusted=_trusted()))
    packet = _packet_doc()
    del packet["outstanding_effects"][0]["evidence_digest"]
    _expect_refusal(
        lambda: mod.decide_release(packet, [_ack_doc(_packet_doc())],
                                   trusted=_trusted()))
    packet = _packet_doc()
    packet["scope"]["extra"] = "x"
    _expect_refusal(
        lambda: mod.decide_release(packet, [_ack_doc(_packet_doc())],
                                   trusted=_trusted()))
    packet = _packet_doc()
    packet["outstanding_effects"][0]["extra"] = 1
    _expect_refusal(
        lambda: mod.decide_release(packet, [_ack_doc(_packet_doc())],
                                   trusted=_trusted()))
    ack_fields = ("schema", "packet_id", "packet_digest", "receiver",
                  "checkpoint_digest", "effects", "next_action_id",
                  "decision", "digest")
    for missing in ack_fields:
        packet = _packet_doc()
        ack = _ack_doc(packet)
        del ack[missing]
        _expect_refusal(
            lambda packet=packet, ack=ack: mod.decide_release(
                packet, [ack], trusted=_trusted()))
    unlisted = _ack_doc(_packet_doc())
    unlisted["extra"] = 1
    _expect_refusal(
        lambda: mod.decide_release(_packet_doc(), [unlisted],
                                   trusted=_trusted()))
    for missing in ("runtime_id", "epoch"):
        packet = _packet_doc()
        ack = _ack_doc(packet)
        del ack["receiver"][missing]
        _expect_refusal(
            lambda packet=packet, ack=ack: mod.decide_release(
                packet, [ack], trusted=_trusted()))
    packet = _packet_doc()
    ack = _ack_doc(packet)
    del ack["effects"][0]["state"]
    _expect_refusal(
        lambda: mod.decide_release(packet, [ack], trusted=_trusted()))
    packet = _packet_doc()
    ack = _ack_doc(packet)
    ack["effects"][0]["extra"] = 1
    _expect_refusal(
        lambda: mod.decide_release(packet, [ack], trusted=_trusted()))
    packet = _packet_doc()
    ack = _ack_doc(packet)
    ack["receiver"]["extra"] = 1
    _expect_refusal(
        lambda: mod.decide_release(packet, [ack], trusted=_trusted()))
    for missing in ("scope", "sender", "receiver", "checkpoint"):
        trusted = _trusted()
        del trusted[missing]
        packet = _packet_doc()
        _expect_refusal(
            lambda packet=packet, trusted=trusted: mod.decide_release(
                packet, [_ack_doc(packet)], trusted=trusted))
    trusted = _trusted()
    trusted["extra"] = 1
    packet = _packet_doc()
    _expect_refusal(
        lambda: mod.decide_release(packet, [_ack_doc(packet)],
                                   trusted=trusted))


# --------------------------------------------------------------------------
# Section 6: hostile inputs at every argument yield only HandoffError, and
# the marker rides neither in the message nor the exception chain
# --------------------------------------------------------------------------

import threading

MARKER = "EB172-MARKER-3F9C"


class _RaisingDict(dict):
    """A dict subclass whose method raises, carrying the marker."""

    def __getitem__(self, key):
        raise RuntimeError(MARKER)


class _RaisingList(list):
    """A list subclass whose methods raise, carrying the marker."""

    def __getitem__(self, index):
        raise RuntimeError(MARKER)

    def __iter__(self):
        raise RuntimeError(MARKER)


def _deep_nest(levels):
    value = [MARKER]
    for _ in range(levels):
        value = [value]
    return value


def _self_reference():
    document = {MARKER: None}
    document["self"] = document
    return document


def _lock():
    return threading.Lock()


def _generator():
    def gen():
        yield MARKER

    return gen()


def _spent_iterator_marked():
    iterator = iter([MARKER])
    next(iterator)
    return iterator


HOSTILE_PAYLOADS = [
    ("marker-dict", lambda: {MARKER: {MARKER: MARKER}}),
    ("marker-list", lambda: [MARKER, {MARKER: MARKER}]),
    ("marker-bytes", lambda: MARKER.encode("utf-8")),
    ("deep-nesting", lambda: _deep_nest(100000)),
    ("self-reference", _self_reference),
    ("raising-dict-subclass", lambda: _RaisingDict({MARKER: MARKER})),
    ("raising-list-subclass", lambda: _RaisingList([MARKER])),
    ("lock", _lock),
    ("generator", _generator),
    ("spent-iterator", _spent_iterator_marked),
    ("nan", lambda: float("nan")),
]


def _hostile_entry_cases():
    for position in ("packet_id", "scope", "sender", "receiver", "checkpoint",
                     "outstanding_effects", "open_work", "next_action"):
        yield ("build_packet", position)
    for position in ("packet", "receiver", "effects", "decision"):
        yield ("build_ack", position)
    for position in ("packet", "acks", "trusted"):
        yield ("decide_release", position)


def _assert_marker_absent(error, marker):
    seen, stack, chain = set(), [error], []
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        chain.append(current)
        stack.append(current.__cause__)
        stack.append(current.__context__)
    for current in chain:
        assert marker not in str(current)


@pytest.mark.parametrize("entry, position", list(_hostile_entry_cases()))
@pytest.mark.parametrize("label, factory", HOSTILE_PAYLOADS,
                         ids=[label for label, _ in HOSTILE_PAYLOADS])
def test_6a_hostile_inputs_yield_only_handoff_error(entry, position, label,
                                                    factory):
    mod = _mod()
    value = factory()
    packet = _packet_doc()
    ack = _ack_doc(packet)
    trusted = _trusted()
    if entry == "build_packet":
        kwargs = _packet_arg_kwargs()
        kwargs[position] = value
        call = lambda: mod.build_packet(**kwargs)
    elif entry == "build_ack":
        kwargs = _ack_arg_kwargs()
        if position == "packet":
            call = lambda: mod.build_ack(value, **kwargs)
        else:
            kwargs[position] = value
            call = lambda: mod.build_ack(_packet_doc(), **kwargs)
    else:
        if position == "packet":
            call = lambda: mod.decide_release(value, [ack], trusted=trusted)
        elif position == "acks":
            call = lambda: mod.decide_release(packet, value, trusted=trusted)
        else:
            call = lambda: mod.decide_release(packet, [ack], trusted=value)
    with pytest.raises(mod.HandoffError) as excinfo:
        call()
    _assert_marker_absent(excinfo.value, MARKER)


# --------------------------------------------------------------------------
# Section 7: inputs stay untouched after success and after every refusal
# --------------------------------------------------------------------------


def test_7a_inputs_unchanged_after_success():
    mod = _mod()
    packet = _packet_doc()
    ack = _ack_doc(packet)
    trusted = _trusted()
    pristine = [copy.deepcopy(v) for v in (packet, ack, trusted)]
    receipt = mod.decide_release(packet, [ack], trusted=trusted)
    assert (receipt.may_release, receipt.reason) == (True, "accepted")
    assert [packet, ack, trusted] == pristine
    scope = copy.deepcopy(SCOPE)
    sender = copy.deepcopy(SENDER)
    receiver = copy.deepcopy(RECEIVER)
    checkpoint = copy.deepcopy(CHECKPOINT)
    effects = copy.deepcopy(EFFECTS_DONE)
    work = list(OPEN_WORK)
    action = copy.deepcopy(NEXT_ACTION)
    pristine_b = [copy.deepcopy(v) for v in (scope, sender, receiver,
                                             checkpoint, effects, work, action)]
    built = mod.build_packet(
        packet_id="pkt-172", scope=scope, sender=sender, receiver=receiver,
        checkpoint=checkpoint, outstanding_effects=effects, open_work=work,
        next_action=action)
    assert [scope, sender, receiver, checkpoint, effects, work, action] == pristine_b
    # The returned document shares nothing with the inputs: mutating an
    # input afterwards moves nothing the builder returned.
    scope["tenant_id"] = "t-late"
    effects[0]["state"] = "unknown"
    work.append("work-late")
    action["kind"] = "late"
    assert built["scope"]["tenant_id"] == "t-172"
    assert built["outstanding_effects"][0]["state"] == "done"
    assert built["open_work"] == ["work-1", "work-2"]
    assert built["next_action"]["kind"] == "resume"
    b_receiver = copy.deepcopy(RECEIVER)
    b_effects = [{"effect_id": "efx-1", "state": "done"}]
    pristine_c = [copy.deepcopy(v) for v in (built, b_receiver, b_effects)]
    built_ack = mod.build_ack(built, receiver=b_receiver, effects=b_effects,
                              decision="accept")
    assert [built, b_receiver, b_effects] == pristine_c
    # The returned document shares nothing with the inputs: late mutation
    # moves nothing it carries.
    built["open_work"].append("work-after-ack")
    b_receiver["runtime_id"] = "rt-late"
    b_effects[0]["state"] = "unknown"
    assert built_ack["receiver"]["runtime_id"] == "rt-receiver-b"
    assert built_ack["effects"][0]["state"] == "done"
    assert built_ack["packet_digest"] == built["digest"]


def test_7b_inputs_unchanged_after_refusal():
    mod = _mod()

    def check(call, *inputs):
        pristine = [copy.deepcopy(v) for v in inputs]
        with pytest.raises(mod.HandoffError):
            call()
        for original, before in zip(inputs, pristine):
            assert original == before

    sender = copy.deepcopy(SENDER)
    sender["epoch"] = True
    kwargs = _packet_arg_kwargs()
    kwargs["sender"] = sender
    check(lambda: mod.build_packet(**kwargs), sender)

    work = ["work-1", "work-1"]
    kwargs = _packet_arg_kwargs()
    kwargs["open_work"] = work
    check(lambda: mod.build_packet(**kwargs), work)

    checkpoint = copy.deepcopy(CHECKPOINT)
    checkpoint["sequence"] = -3
    kwargs = _packet_arg_kwargs()
    kwargs["checkpoint"] = checkpoint
    check(lambda: mod.build_packet(**kwargs), checkpoint)

    scope = copy.deepcopy(SCOPE)
    scope["policy_revision"] = ""
    kwargs = _packet_arg_kwargs()
    kwargs["scope"] = scope
    check(lambda: mod.build_packet(**kwargs), scope)

    packet = _packet_doc()
    effects = []
    check(lambda: mod.build_ack(packet, receiver=copy.deepcopy(RECEIVER),
                                effects=effects, decision="accept"),
          packet, effects)

    packet = _packet_doc()
    receiver = copy.deepcopy(RECEIVER)
    receiver["runtime_id"] = ""
    check(lambda: mod.build_ack(packet, receiver=receiver,
                                effects=[{"effect_id": "efx-1",
                                          "state": "done"}],
                                decision="accept"),
          packet, receiver)

    packet = _packet_doc()
    ack = _ack_doc(packet)
    self_ack = copy.deepcopy(ack)
    self_ack["receiver"] = copy.deepcopy(packet["sender"])
    self_ack["digest"] = _digest(self_ack)
    trusted = _trusted()
    check(lambda: mod.decide_release(packet, [self_ack], trusted=trusted),
          packet, self_ack, trusted)

    packet = _packet_doc()
    ack = _ack_doc(packet)
    acks = {"ack": ack}
    trusted = _trusted()
    check(lambda: mod.decide_release(packet, acks, trusted=trusted),
          packet, acks, trusted)

    packet = _packet_doc()
    ack = _ack_doc(packet)
    trusted = _trusted()
    del trusted["sender"]
    check(lambda: mod.decide_release(packet, [ack], trusted=trusted),
          packet, ack, trusted)

    packet = _packet_doc()
    ack = _ack_doc(packet)
    stale = copy.deepcopy(ack)
    stale["receiver"] = {"runtime_id": RECEIVER["runtime_id"], "epoch": 2}
    stale["digest"] = _digest(stale)
    trusted = _trusted()
    check(lambda: mod.decide_release(packet, [stale], trusted=trusted),
          packet, stale, trusted)

    accept = _ack_doc(packet)
    decline = _ack_doc(packet, decision="decline")
    acks = [accept, decline]
    trusted = _trusted()
    check(lambda: mod.decide_release(packet, acks, trusted=trusted),
          packet, accept, decline, acks, trusted)

    # Every acknowledgement is validated completely before the conflict
    # check, so a malformed one is refused even with a conflict present.
    packet = _packet_doc()
    accept = _ack_doc(packet)
    malformed = _ack_doc(packet)
    malformed["digest"] = "sha256:" + "9" * 64
    acks = [accept, malformed]
    trusted = _trusted()
    check(lambda: mod.decide_release(packet, acks, trusted=trusted),
          packet, accept, malformed, acks, trusted)

    trusted = _trusted()
    trusted["receiver"]["epoch"] = 1.0
    packet = _packet_doc()
    ack = _ack_doc(packet)
    check(lambda: mod.decide_release(packet, [ack], trusted=trusted),
          packet, ack, trusted)


# --------------------------------------------------------------------------
# correction by overseer1: values that lie when they are compared
# --------------------------------------------------------------------------


class _Yes(str):
    """Equal to everything, different from nothing."""

    __hash__ = str.__hash__

    def __eq__(self, other):
        return True

    def __ne__(self, other):
        return False


class _NeverNegative(int):
    __hash__ = int.__hash__

    def __eq__(self, other):
        return True

    def __lt__(self, other):
        return False


def _lying_cases():
    tampered = _packet_doc()
    ack = _ack_doc(tampered)
    tampered["open_work"] = ["other work"]
    tampered["digest"] = _Yes(tampered["digest"])
    yield "a tampered packet", tampered, ack, _trusted()
    packet = _packet_doc()
    ack = _ack_doc(packet, decision="decline")
    ack["decision"], ack["digest"] = "accept", _Yes("sha256:" + "0" * 64)
    yield "a decline turned into an accept", packet, ack, _trusted()
    packet = _packet_doc()
    ack = _ack_doc(packet)
    ack["schema"] = _Yes("something else")
    ack["digest"] = _digest(ack)
    yield "another schema", packet, ack, _trusted()
    packet = _packet_doc()
    packet["sender"]["epoch"] = _NeverNegative(-5)
    packet["digest"] = _digest(packet)
    yield "a negative epoch", packet, _ack_doc(packet), _trusted(packet)


@pytest.mark.parametrize("name, packet, ack, trusted", list(_lying_cases()), ids=lambda v: v if isinstance(v, str) else "")
def test_a_value_that_equals_everything_never_releases(name, packet, ack, trusted):
    mod = _mod()
    with pytest.raises(mod.HandoffError):
        mod.decide_release(packet, [ack], trusted=trusted)
