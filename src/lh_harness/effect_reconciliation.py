"""Offline reconciliation of a claimed effect (easybutt0n-177, T5.4-A).

A pure decision module: it consults no switch, does no I/O, acquires no
lease, invokes no effect and replays nothing.  It turns three evidence
mappings into a decision about one claimed effect:

* ``claim``  -- a projection of one ``lease_action`` row plus an explicit
  repeatability declaration;
* ``receipt`` -- the optional acceptance receipt minted by
  ``LeaseGate.check`` and returned unchanged by ``look_up_action``;
* ``live``   -- an adapter-produced exact read for the same claim, or
  ``None`` when no dependable read exists.

The function is total: bad evidence returns a ``HOLD`` with a named
reason, never an exception, and no reason contains an evidence value.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

APPLIED = "applied"
FAILED = "failed"
PARTIAL = "partial"
HOLD = "HOLD"

__all__ = ["APPLIED", "FAILED", "PARTIAL", "HOLD", "Decision", "reconcile_effect"]

#: The states an adapter's exact read may report.
_LIVE_STATES = ("applied", "not_applied", "partial")
#: The outcomes a claim row may carry.  ``None`` is SQL NULL.
_CLAIM_OUTCOMES = ("done", "failed", "unknown")


@dataclass(frozen=True)
class Decision:
    """The reconciled outcome of one claimed effect."""

    status: str
    reason: str


def _is_text(value: object) -> bool:
    """A nonempty string."""
    return isinstance(value, str) and bool(value)


def _validate_claim(claim: object) -> tuple[tuple[str, str, str, str, bool] | None, str | None]:
    """``(fields, reason)``: exactly one of the two is ``None``.

    Missing or malformed claim data is ``invalid_claim``; a claim whose
    accessor raises is ``invalid_evidence``.
    """
    if not isinstance(claim, Mapping):
        return None, "invalid_claim"
    try:
        family = claim["family"]
        caller = claim["caller"]
        action_id = claim["action_id"]
        outcome = claim["outcome"]
        repeatable = claim["repeatable"]
    except KeyError:
        return None, "invalid_claim"
    except Exception:
        return None, "invalid_evidence"
    if not (_is_text(family) and _is_text(caller) and _is_text(action_id)):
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
        r_family = receipt["family"]
        r_action_id = receipt["action_id"]
        r_holder = receipt["holder"]
    except KeyError:
        # A missing correlation key is a mismatch, not a broken accessor.
        return "receipt_mismatch"
    except Exception:
        return "invalid_evidence"
    if r_family != family or r_action_id != action_id or r_holder != caller:
        return "receipt_mismatch"
    return None


def _live_state(live: object, family: str, caller: str, action_id: str) -> tuple[str | None, str | None]:
    """``(state, reason)``: exactly one of the two is ``None``."""
    if live is None:
        return None, "live_unavailable"
    if not isinstance(live, Mapping):
        return None, "invalid_live"
    try:
        l_family = live["family"]
        l_caller = live["caller"]
        l_action_id = live["action_id"]
    except KeyError:
        # A missing correlation key is a mismatch, not a broken accessor.
        return None, "live_mismatch"
    except Exception:
        return None, "invalid_evidence"
    # Correlation is checked before the state, so a mismatch wins.
    if l_family != family or l_caller != caller or l_action_id != action_id:
        return None, "live_mismatch"
    try:
        state = live["state"]
    except KeyError:
        return None, "invalid_live"
    except Exception:
        return None, "invalid_evidence"
    if state not in _LIVE_STATES:
        return None, "invalid_live"
    return state, None


def reconcile_effect(
    claim: Mapping[str, object],
    receipt: Mapping[str, object] | None,
    live: Mapping[str, object] | None,
) -> Decision:
    """Decide what happened to one claimed effect.  Never raises.

    The claim is validated first.  Then an unknown outcome of a
    non-repeatable action holds, whatever the receipt or the live read
    says: the guard is checked before any evidence is inspected.  For
    every other claim the receipt is checked, then the live read, and a
    recorded outcome that contradicts the live read holds rather than
    relabelling success or failure.
    """
    fields, reason = _validate_claim(claim)
    if fields is None:
        return Decision(HOLD, reason or "invalid_claim")
    family, caller, action_id, outcome, repeatable = fields

    unknown = outcome is None or outcome == "unknown"
    if unknown and not repeatable:
        # The early guard: no receipt and no live read is inspected here.
        return Decision(HOLD, "unknown_non_idempotent")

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
        if state == "not_applied":
            return Decision(FAILED, "live_not_applied")
        if state == "partial":
            return Decision(PARTIAL, "live_partial")
        return Decision(HOLD, "outcome_live_conflict")
    # Unknown outcome, repeatable: the live read says what happened.
    if state == "applied":
        return Decision(APPLIED, "live_applied")
    if state == "not_applied":
        return Decision(FAILED, "live_not_applied")
    return Decision(PARTIAL, "live_partial")
