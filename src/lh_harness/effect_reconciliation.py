"""Offline reconciliation of a claimed effect (easybutt0n-177, T5.4-A).

Pure decision module: no I/O, no environment, no lease, no effect.  It only
turns three evidence mappings into a decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

APPLIED = "applied"
FAILED = "failed"
PARTIAL = "partial"
HOLD = "HOLD"

__all__ = ["APPLIED", "FAILED", "PARTIAL", "HOLD", "Decision", "reconcile_effect"]


@dataclass(frozen=True)
class Decision:
    """The outcome of reconciling one claimed effect."""

    status: str
    reason: str


def reconcile_effect(
    claim: Mapping[str, object],
    receipt: Mapping[str, object] | None,
    live: Mapping[str, object] | None,
) -> Decision:
    """Decide what happened to one claimed effect.  Never raises."""
    return Decision(HOLD, "unimplemented")
