"""H1: handoff packet, receiver acknowledgement, source release decision.

The packet (``handoff-packet/v1``) is what the sender hands over; the
acknowledgement (``handoff-ack/v1``) is the receiver's own statement for
every outstanding effect; ``decide_release`` applies rules a through h to a
packet, its acknowledgements and the caller's own trusted facts, and returns
the decision whether a source may be released -- it returns the decision;
nothing in this module releases or deletes anything.  A digest is always
recomputed with ``document_digest``, never trusted, and no derived hash
enters a comparison: identity runs on canonical bytes alone, so ``1``,
``1.0`` and ``True`` stay three different values.  Every public entry copies
its inputs first -- the ``deepcopy`` sits inside the one outer handler
because it itself can raise on a hostile input -- and works on the copies:
an input is never mutated and a returned document shares nothing with an
input.  That handler converts every error (a lock, a generator, a cycle,
deep nesting, a subclass method that raises) into ``HandoffError`` raised
outside the ``except`` block, so neither ``__cause__`` nor ``__context__``
carries a value of the caller; refusals name the field, never a value from
a document.  Pure: no I/O, network, clock, cache, global state or logging.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .manifest import canonical_bytes, document_digest

__all__ = [
    "HandoffError",
    "ReleaseDecision",
    "build_ack",
    "build_packet",
    "decide_release",
]


class HandoffError(ValueError):
    """A handoff document or argument was refused.

    The message names the field that failed and never carries a value from
    a document, so a hostile document cannot smuggle its content in here.
    """


@dataclass(frozen=True)
class ReleaseDecision:
    """The decision whether a source may be released; this module releases nothing.

    ``may_release`` is ``True`` only on reason ``"accepted"`` -- the single
    value that permits a release; every other reason keeps the source.
    It rests on the receiver's statement, not on a restored checkpoint.
    ``ack_digest`` is the digest of the one surviving acknowledgement, or
    ``None`` when there was none.
    """

    may_release: bool
    reason: str
    packet_digest: str
    ack_digest: str | None


class _Refusal(Exception):
    """An internal refusal carrying a fixed-vocabulary field name only."""

    def __init__(self, field: str) -> None:
        super().__init__(field)
        self.field = field


#: The exact schema id of each closed document.
PACKET_SCHEMA = "handoff-packet/v1"
ACK_SCHEMA = "handoff-ack/v1"
#: The closed top-level field sets; a missing or unlisted field is refused.
PACKET_FIELDS = frozenset(
    {"schema", "packet_id", "scope", "sender", "receiver", "checkpoint",
     "outstanding_effects", "open_work", "next_action", "digest"})
ACK_FIELDS = frozenset(
    {"schema", "packet_id", "packet_digest", "receiver", "checkpoint_digest",
     "effects", "next_action_id", "decision", "digest"})
SCOPE_FIELDS = frozenset({"tenant_id", "task_id", "policy_revision"})
RUNTIME_FIELDS = frozenset({"runtime_id", "epoch"})
CHECKPOINT_FIELDS = frozenset({"terminal_id", "sequence", "digest"})
EFFECT_FIELDS = frozenset({"effect_id", "state", "evidence_digest"})
ACK_EFFECT_FIELDS = frozenset({"effect_id", "state"})
NEXT_ACTION_FIELDS = frozenset({"action_id", "kind"})
#: The only effect states a packet may state and an ack may confirm.
EFFECT_STATES = ("done", "not_started", "unknown")
#: The only decisions an acknowledgement may carry.
DECISIONS = ("accept", "decline")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


# Exact types below, no subclasses: a ``str`` or ``int`` subclass can answer
# every comparison with yes, and a digest or a state that does so would pass.
def _nonempty_string(value: Any, field: str) -> str:
    if type(value) is not str or not value:
        raise _Refusal(field)
    return value


def _epoch(value: Any, field: str) -> int:
    # An int that is not a bool, not a float and not negative.
    if type(value) is not int or value < 0:
        raise _Refusal(field)
    return value


def _digest_string(value: Any, field: str) -> str:
    if type(value) is not str or _DIGEST.fullmatch(value) is None:
        raise _Refusal(field)
    return value


def _closed_mapping(value: Any, fields: frozenset[str], field: str) -> dict[str, Any]:
    # A mapping carrying exactly ``fields``: a missing or unlisted key refuses.
    if not isinstance(value, Mapping) or set(value) != fields:
        raise _Refusal(field)
    return value


def _scope(value: Any) -> dict[str, Any]:
    value = _closed_mapping(value, SCOPE_FIELDS, "scope")
    return {"tenant_id": _nonempty_string(value["tenant_id"], "scope.tenant_id"),
            "task_id": _nonempty_string(value["task_id"], "scope.task_id"),
            "policy_revision": _nonempty_string(value["policy_revision"], "scope.policy_revision")}


def _runtime(value: Any, field: str) -> dict[str, Any]:
    value = _closed_mapping(value, RUNTIME_FIELDS, field)
    return {"runtime_id": _nonempty_string(value["runtime_id"], f"{field}.runtime_id"),
            "epoch": _epoch(value["epoch"], f"{field}.epoch")}


def _checkpoint(value: Any) -> dict[str, Any]:
    value = _closed_mapping(value, CHECKPOINT_FIELDS, "checkpoint")
    return {"terminal_id": _nonempty_string(value["terminal_id"], "checkpoint.terminal_id"),
            "sequence": _epoch(value["sequence"], "checkpoint.sequence"),
            "digest": _digest_string(value["digest"], "checkpoint.digest")}


def _next_action(value: Any) -> dict[str, Any]:
    value = _closed_mapping(value, NEXT_ACTION_FIELDS, "next_action")
    return {"action_id": _nonempty_string(value["action_id"], "next_action.action_id"),
            "kind": _nonempty_string(value["kind"], "next_action.kind")}


def _packet_effects(value: Any) -> list[dict[str, Any]]:
    """The packet's effect list: may be empty; effect_ids unique."""
    if not isinstance(value, (list, tuple)):
        raise _Refusal("outstanding_effects")
    seen: set[str] = set()
    effects: list[dict[str, Any]] = []
    for entry in value:
        entry = _closed_mapping(entry, EFFECT_FIELDS, "outstanding_effects")
        effect_id = _nonempty_string(entry["effect_id"], "outstanding_effects.effect_id")
        state = entry["state"]
        if type(state) is not str or state not in EFFECT_STATES:
            raise _Refusal("outstanding_effects.state")
        evidence = entry["evidence_digest"]
        if state == "done":
            evidence = _digest_string(evidence, "outstanding_effects.evidence_digest")
        elif evidence is not None:
            raise _Refusal("outstanding_effects.evidence_digest")
        if effect_id in seen:
            raise _Refusal("outstanding_effects.effect_id")
        seen.add(effect_id)
        effects.append({"effect_id": effect_id, "state": state, "evidence_digest": evidence})
    return effects


def _open_work(value: Any) -> list[str]:
    """The packet's open work: unique nonempty strings; may be empty."""
    if not isinstance(value, (list, tuple)):
        raise _Refusal("open_work")
    seen: set[str] = set()
    work: list[str] = []
    for entry in value:
        entry = _nonempty_string(entry, "open_work")
        if entry in seen:
            raise _Refusal("open_work")
        seen.add(entry)
        work.append(entry)
    return work


def _ack_effects(value: Any, packet_effects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The receiver's statement: every packet effect exactly once, any order."""
    if not isinstance(value, (list, tuple)):
        raise _Refusal("effects")
    packet_ids = [entry["effect_id"] for entry in packet_effects]
    seen: list[str] = []
    effects: list[dict[str, Any]] = []
    for entry in value:
        entry = _closed_mapping(entry, ACK_EFFECT_FIELDS, "effects")
        effect_id = _nonempty_string(entry["effect_id"], "effects.effect_id")
        state = entry["state"]
        if type(state) is not str or state not in EFFECT_STATES:
            raise _Refusal("effects.state")
        seen.append(effect_id)
        effects.append({"effect_id": effect_id, "state": state})
    # Packet ids are unique, so length plus set equality is multiset
    # equality: no more, no fewer, no duplicates.
    if len(seen) != len(packet_ids) or set(seen) != set(packet_ids):
        raise _Refusal("effects")
    return effects


def _decision(value: Any) -> str:
    if type(value) is not str or value not in DECISIONS:
        raise _Refusal("decision")
    return value


def _packet_document(packet_id: Any, scope: Any, sender: Any, receiver: Any,
                     checkpoint: Any, outstanding_effects: Any, open_work: Any,
                     next_action: Any) -> dict[str, Any]:
    """The closed packet document from eight parts, with its recomputed digest."""
    packet: dict[str, Any] = {
        "schema": PACKET_SCHEMA,
        "packet_id": _nonempty_string(packet_id, "packet_id"),
        "scope": _scope(scope),
        "sender": _runtime(sender, "sender"),
        "receiver": _runtime(receiver, "receiver"),
        "checkpoint": _checkpoint(checkpoint),
        "outstanding_effects": _packet_effects(outstanding_effects),
        "open_work": _open_work(open_work),
        "next_action": _next_action(next_action),
    }
    packet["digest"] = document_digest(packet)
    return packet


def _validate_packet(document: Any) -> dict[str, Any]:
    """Validate a whole packet document; its digest is recomputed, never trusted."""
    document = _closed_mapping(document, PACKET_FIELDS, "packet")
    if _nonempty_string(document["schema"], "schema") != PACKET_SCHEMA:
        raise _Refusal("schema")
    packet = _packet_document(document["packet_id"], document["scope"],
                              document["sender"], document["receiver"],
                              document["checkpoint"],
                              document["outstanding_effects"], document["open_work"],
                              document["next_action"])
    digest = _digest_string(document["digest"], "digest")
    if packet["digest"] != digest:
        raise _Refusal("digest")
    packet["digest"] = digest
    return packet


def _ack_document(packet: Any, receiver: Any, effects: Any, decision: Any) -> dict[str, Any]:
    """The closed ack document; its identity comes from the packet alone."""
    packet = _validate_packet(packet)
    ack: dict[str, Any] = {
        "schema": ACK_SCHEMA,
        "packet_id": packet["packet_id"],
        "packet_digest": packet["digest"],
        "receiver": _runtime(receiver, "receiver"),
        "checkpoint_digest": packet["checkpoint"]["digest"],
        "effects": _ack_effects(effects, packet["outstanding_effects"]),
        "next_action_id": packet["next_action"]["action_id"],
        "decision": _decision(decision),
    }
    ack["digest"] = document_digest(ack)
    return ack


def build_packet(*, packet_id: Any, scope: Any, sender: Any, receiver: Any,
                 checkpoint: Any, outstanding_effects: Any, open_work: Any,
                 next_action: Any) -> dict[str, Any]:
    """Build a validated ``handoff-packet/v1`` document with its digest.

    Every argument is deep-copied before it is read; the returned document
    shares nothing with the arguments and carries a digest recomputed from
    its own content.  A refusal raises ``HandoffError`` naming the field.
    """
    reason: str | None = None
    packet: dict[str, Any] | None = None
    try:
        # The copy sits inside the handler on purpose: ``deepcopy`` itself
        # can raise on a hostile input and must be converted like any error.
        packet_id, scope, sender, receiver, checkpoint, outstanding_effects, \
            open_work, next_action = copy.deepcopy(
                [packet_id, scope, sender, receiver, checkpoint,
                 outstanding_effects, open_work, next_action])
        packet = _packet_document(packet_id, scope, sender, receiver, checkpoint,
                                  outstanding_effects, open_work, next_action)
    except _Refusal as exc:
        reason = exc.field
    except Exception as exc:  # a lock, a generator, a cycle, depth, a subclass
        reason = type(exc).__name__
    if reason is not None:
        # Raised outside the handler: neither ``__cause__`` nor ``__context__``
        # carries the original error or any value of the caller.
        raise HandoffError(reason)
    return packet


def build_ack(packet: Any, *, receiver: Any, effects: Any,
              decision: Any) -> dict[str, Any]:
    """Build a validated ``handoff-ack/v1`` document for an already-built packet.

    The packet is validated first, as if it had just been built.  The
    acknowledgement's ``packet_id``, ``packet_digest``, ``checkpoint_digest``
    and ``next_action_id`` are taken from the packet, never from the caller;
    ``effects`` must state every packet effect exactly once, in any order.
    Inputs are deep-copied inside the one outer handler, as in
    ``build_packet``.
    """
    reason: str | None = None
    ack: dict[str, Any] | None = None
    try:
        # The copy sits inside the handler on purpose, as in ``build_packet``.
        packet, receiver, effects, decision = copy.deepcopy(
            [packet, receiver, effects, decision])
        ack = _ack_document(packet, receiver, effects, decision)
    except _Refusal as exc:
        reason = exc.field
    except Exception as exc:  # a lock, a generator, a cycle, depth, a subclass
        reason = type(exc).__name__
    if reason is not None:
        # Raised outside the handler: neither ``__cause__`` nor ``__context__``
        # carries the original error or any value of the caller.
        raise HandoffError(reason)
    return ack


def _validate_ack(document: Any, packet: dict[str, Any]) -> dict[str, Any]:
    """Validate a whole ack document; its digest is recomputed, never trusted.

    The receiver's statement must name every effect of ``packet`` exactly
    once -- no more, no fewer, no duplicates -- and nothing else.
    """
    document = _closed_mapping(document, ACK_FIELDS, "ack")
    if _nonempty_string(document["schema"], "schema") != ACK_SCHEMA:
        raise _Refusal("schema")
    # The carried identity names this packet alone: the packet id, its
    # digest, the checkpoint digest and the next action -- each compared as
    # canonical documents against the packet, never trusted from the
    # document.
    if not _canonical_equal(document["packet_id"], packet["packet_id"]):
        raise _Refusal("packet_id")
    if not _canonical_equal(document["packet_digest"], packet["digest"]):
        raise _Refusal("packet_digest")
    if not _canonical_equal(document["checkpoint_digest"],
                            packet["checkpoint"]["digest"]):
        raise _Refusal("checkpoint_digest")
    if not _canonical_equal(document["next_action_id"],
                            packet["next_action"]["action_id"]):
        raise _Refusal("next_action_id")
    ack = _ack_document(
        packet, document["receiver"], document["effects"], document["decision"])
    digest = _digest_string(document["digest"], "digest")
    if ack["digest"] != digest:
        raise _Refusal("digest")
    ack["digest"] = digest
    return ack


def _trusted_facts(trusted: Any) -> dict[str, Any]:
    """The caller's own authenticated facts: exactly scope, sender, receiver,
    checkpoint, in the packet shapes -- never a document, never a digest."""
    trusted = _closed_mapping(trusted, {"scope", "sender", "receiver", "checkpoint"},
                              "trusted")
    return {"scope": _scope(trusted["scope"]),
            "sender": _runtime(trusted["sender"], "trusted.sender"),
            "receiver": _runtime(trusted["receiver"], "trusted.receiver"),
            "checkpoint": _checkpoint(trusted["checkpoint"])}


def _canonical_equal(a: Any, b: Any) -> bool:
    # Values compare as canonical documents: ``1``, ``1.0`` and ``True`` stay
    # three different values, and the serialization is refused before it can
    # leak into a comparison.
    return canonical_bytes(a) == canonical_bytes(b)


def _effect_states(packet: dict[str, Any], ack: dict[str, Any]) -> str:
    """Rule g: the refusal reason on the effect statements, or ``""``."""
    # The ack names every packet effect exactly once (rule a), so both lists
    # cover the same ids -- only the order may differ.
    by_packet = {entry["effect_id"]: entry["state"]
                 for entry in packet["outstanding_effects"]}
    for entry in ack["effects"]:
        if entry["state"] != by_packet[entry["effect_id"]]:
            return "effect_disagreement"
    return ""


def _validate_ack_list(acks: Any, packet: dict[str, Any]) -> list[dict[str, Any]]:
    """Rule a for the acknowledgements: a list or a tuple, each entry a fully
    validated ack document for this packet; anything else refuses."""
    if not isinstance(acks, (list, tuple)):
        raise _Refusal("acks")
    return [_validate_ack(ack, packet) for ack in acks]


def _decide_release(packet: Any, acks: Any, trusted: Any) -> ReleaseDecision:
    """The rule bodies a through h over deep copies; the caller's one outer
    handler converts whatever here raises into ``HandoffError``."""
    # Rule a: the packet, every acknowledgement and the trusted facts are
    # validated completely; anything malformed is a refusal even when an
    # earlier rule would already hold.
    packet = _validate_packet(packet)
    acks = _validate_ack_list(acks, packet)
    trusted = _trusted_facts(trusted)
    # Rule b: the packet must restate the caller's own facts -- compared as
    # canonical documents, never with ``==`` -- and nobody hands off to
    # themselves, whatever the epochs.
    for field in ("scope", "sender", "receiver", "checkpoint"):
        if not _canonical_equal(packet[field], trusted[field]):
            raise _Refusal(field)
    if packet["sender"]["runtime_id"] == packet["receiver"]["runtime_id"]:
        raise _Refusal("sender.runtime_id")
    # Rule c: nobody but the exact trusted receiver, with its epoch, may
    # acknowledge; the sender's identity, a third runtime, an older or newer
    # epoch all refuse.
    for ack in acks:
        if ack["packet_id"] != packet["packet_id"]:
            raise _Refusal("packet_id")
        if ack["packet_digest"] != packet["digest"]:
            raise _Refusal("packet_digest")
        if ack["checkpoint_digest"] != packet["checkpoint"]["digest"]:
            raise _Refusal("checkpoint_digest")
        if ack["next_action_id"] != packet["next_action"]["action_id"]:
            raise _Refusal("next_action_id")
        if not _canonical_equal(ack["receiver"], trusted["receiver"]):
            raise _Refusal("receiver")
    # Rule d: without an acknowledgement the source is kept.
    if not acks:
        return ReleaseDecision(False, "no_acknowledgement", packet["digest"], None)
    # Rule e: exact repeats of one acknowledgement count once; two different
    # ones for one packet conflict, even when both accept.  Documents compare
    # as canonical bytes -- never with ``==`` and never via a derived hash --
    # so ``1``, ``1.0`` and ``True`` inside an acknowledgement stay three
    # different acknowledgements.
    first = canonical_bytes(acks[0])
    for ack in acks[1:]:
        if canonical_bytes(ack) != first:
            raise _Refusal("conflicting acknowledgements")
    ack = acks[0]
    # Rule f: a declined handoff keeps the source.
    if ack["decision"] == "decline":
        return ReleaseDecision(False, "declined", packet["digest"], ack["digest"])
    # Rule g: an unknown effect anywhere is reported first; any effect whose
    # state differs between the two statements is a disagreement.
    if any(entry["state"] == "unknown" for entry in packet["outstanding_effects"]) \
            or any(entry["state"] == "unknown" for entry in ack["effects"]):
        return ReleaseDecision(False, "unknown_effect", packet["digest"], ack["digest"])
    reason = _effect_states(packet, ack)
    if reason:
        return ReleaseDecision(False, reason, packet["digest"], ack["digest"])
    # Rule h: only this path permits release, and it decides -- nothing here
    # releases or deletes anything.
    return ReleaseDecision(True, "accepted", packet["digest"], ack["digest"])


def decide_release(packet: Any, acks: Any, *, trusted: Any) -> ReleaseDecision:
    """Decide whether a source may be released, applying rules a through h.

    ``may_release`` True means that the receiver STATED that it holds this
    checkpoint and that both sides agree on every effect.  It does NOT prove
    that the checkpoint can be restored; nothing here reads or validates it.

    Every input is deep-copied before it is read -- the ``deepcopy`` sits
    inside the one outer handler, as in ``build_packet`` -- and the module
    works on the copies: an input is never mutated and nothing returned
    shares an object with an input.  The handler converts every error (a
    lock, a generator, a cycle, deep nesting, a subclass method that raises)
    into ``HandoffError`` raised outside the ``except`` block, so neither
    ``__cause__`` nor ``__context__`` carries a value of the caller; a
    refusal names the field, never a value from a document.
    """
    reason: str | None = None
    decision: ReleaseDecision | None = None
    try:
        packet, acks, trusted = copy.deepcopy([packet, acks, trusted])
        decision = _decide_release(packet, acks, trusted)
    except _Refusal as exc:
        reason = exc.field
    except Exception as exc:  # a lock, a generator, a cycle, depth, a subclass
        reason = type(exc).__name__
    if reason is not None:
        # Raised outside the handler: neither ``__cause__`` nor ``__context__``
        # carries the original error or any value of the caller.
        raise HandoffError(reason)
    return decision
