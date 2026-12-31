"""Offline reconciliation of a claimed effect (easybutt0n-177, T5.4-A).

A pure decision module: it consults no switch, does no I/O, acquires no
lease, invokes no effect and replays nothing.  ``claim`` is a projection
of one ``lease_action`` row plus a repeatability declaration, ``receipt``
the optional acceptance receipt minted by ``LeaseGate.check`` and ``live``
an adapter-produced exact read for the same claim.  The function is total:
bad evidence returns a ``HOLD`` with a named reason, never an exception,
and no reason contains an evidence value.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Mapping
APPLIED = "applied"
FAILED = "failed"
PARTIAL = "partial"
HOLD = "HOLD"
__all__ = ["APPLIED", "FAILED", "PARTIAL", "HOLD", "Decision", "reconcile_effect"]
_LIVE_STATES = ("applied", "not_applied", "partial")
_CLAIM_OUTCOMES = ("done", "failed", "unknown")
_BY_STATE = {"applied": (APPLIED, "live_applied"),
             "not_applied": (FAILED, "live_not_applied"),
             "partial": (PARTIAL, "live_partial")}
class _Opaque:
    """Stands in for any other type: equal to nothing, holds no evidence."""
    __slots__ = ()
    def __eq__(self, other):
        return False
    __hash__ = staticmethod(lambda: 0)  # defining __eq__ would else unset it
_OPAQUE = _Opaque()
_EXACT_TYPES = (str, bool, type(None))
@dataclass(frozen=True)
class Decision:
    """The reconciled outcome of one claimed effect."""
    status: str
    reason: str
def _keys(mapping: object, names: tuple[str, ...]) -> tuple[object, ...] | None:
    """The named keys, or ``None`` when one is missing."""
    try:
        values = tuple(mapping[name] for name in names)  # type: ignore[index]
    except KeyError:
        return None
    # Every string field must be exactly ``str``: a subclass brings its own
    # ``__eq__``, so one value could be "done" at a check and "unknown" at
    # the guard, or pass the correlation of a foreign key (review 8254480107).
    if any(type(v) is not str and isinstance(v, str) for v in values):
        raise ValueError("string field is not exactly str")
    # Only exact ``str``, ``bool`` and ``None`` are ever compared.  Any other
    # value becomes a private marker that equals nothing, so an object with a
    # lying ``__eq__`` cannot pass a check or a correlation (comment 8254698078).
    return tuple(v if type(v) in _EXACT_TYPES else _OPAQUE for v in values)
def _validate_claim(claim: object) -> tuple[tuple[str, str, str, str, bool] | None, str | None]:
    """``(fields, reason)``: one is ``None``; bad data is ``invalid_claim``."""
    if not isinstance(claim, Mapping):
        return None, "invalid_claim"
    try:
        values = _keys(claim, ("family", "caller", "action_id", "outcome", "repeatable"))
    except Exception:
        return None, "invalid_evidence"
    if values is None:
        return None, "invalid_claim"
    family, caller, action_id, outcome, repeatable = values
    if not all(isinstance(v, str) and v for v in (family, caller, action_id)):
        return None, "invalid_claim"
    if outcome is not None and outcome not in _CLAIM_OUTCOMES:
        return None, "invalid_claim"
    if type(repeatable) is not bool:
        return None, "invalid_claim"
    return (family, caller, action_id, outcome, repeatable), None
def _receipt_matches(receipt: object, family: str, caller: str, action_id: str) -> str | None:
    """``None`` when the receipt correlates, else the reason it does not."""
    if not isinstance(receipt, Mapping):
        return "invalid_receipt"
    try:
        values = _keys(receipt, ("family", "action_id", "holder"))
    except Exception:
        return "invalid_evidence"
    if values != (family, action_id, caller):
        return "receipt_mismatch"
    return None
def _live_state(live: object, family: str, caller: str, action_id: str) -> tuple[str | None, str | None]:
    """``(state, reason)``: exactly one of the two is ``None``."""
    if live is None:
        return None, "live_unavailable"
    if not isinstance(live, Mapping):
        return None, "invalid_live"
    try:
        values = _keys(live, ("family", "caller", "action_id", "state"))
    except Exception:
        return None, "invalid_evidence"
    if values is None:
        return None, "live_mismatch"
    l_family, l_caller, l_action_id, state = values
    if (l_family, l_caller, l_action_id) != (family, caller, action_id):
        return None, "live_mismatch"
    if state not in _LIVE_STATES:
        return None, "invalid_live"
    return state, None
def reconcile_effect(claim: Mapping[str, object], receipt: Mapping[str, object] | None,
                     live: Mapping[str, object] | None) -> Decision:
    """Decide what happened to one claimed effect.  Never raises.

    The claim is validated first, then an unknown outcome of a
    non-repeatable action holds whatever the receipt or the live read
    says, then the receipt is checked, then the live read, and a recorded
    outcome that contradicts the live read holds rather than relabelling.
    """
    fields, reason = _validate_claim(claim)
    if fields is None:
        return Decision(HOLD, reason or "invalid_claim")
    family, caller, action_id, outcome, repeatable = fields
    # Row 7: the early guard, checked before any evidence is inspected.
    if (outcome is None or outcome == "unknown") and not repeatable:
        return Decision(HOLD, "unknown_non_idempotent")
    # The receipt is inspected before the live read.
    if receipt is not None:
        reason = _receipt_matches(receipt, family, caller, action_id)
        if reason is not None:
            return Decision(HOLD, reason)
    state, reason = _live_state(live, family, caller, action_id)
    if reason is not None:
        return Decision(HOLD, reason)
    if outcome == "done":
        if state == "applied":
            return Decision(APPLIED, "live_applied")
        return Decision(HOLD, "outcome_live_conflict")
    if outcome == "failed":
        if state in ("not_applied", "partial"):
            return Decision(*_BY_STATE[state])
        return Decision(HOLD, "outcome_live_conflict")
    return Decision(*_BY_STATE[state])  # type: ignore[index]
