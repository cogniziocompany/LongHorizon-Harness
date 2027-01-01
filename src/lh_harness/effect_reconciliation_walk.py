"""The walk over the undecided actions when nothing can be asked (easybutt0n-177, T5.4-C).

``effect_reconciliation`` decides ONE claimed effect and is sealed: it takes
no store and its public names are pinned by its own test.  This module is
the piece beside it.  It reads the accepted actions whose outcome was never
written (``LeaseStore.undecided_page``, part B), reads each row's stored
receipt, and asks ``reconcile_effect`` for the case the ticket names first:
the process died between the effect and the record and NO live read exists.

So every verdict is a ``HOLD``.  What the walk adds is WHICH hold each row
needs, one row at a time: a repeatable action waits for a live read (the
next slice), an action that may not be repeated is the ticket's own rule and
never asks for one.  Part B takes ONE repeatability flag for the whole list;
here it is a declaration per row, because a non-idempotent unknown effect
must hold whatever its neighbours declare.

The walk reads ONE page.  Its answer says whether that page is the whole
list: a caller that gets exactly a page of rows must not read it as all of
them (review 8271919066).  ``complete`` is the store's own answer, read in
the same statement as the page; the walk does not infer it.  ``next`` is
the key the next page starts after, or ``None`` on a whole list.  Nothing
here walks on by itself: how far to go is the caller's decision, and it is
made knowing whether the list was cut.

It writes no outcome, records nothing, replays nothing and holds no run.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .effect_reconciliation import HOLD, Decision, reconcile_effect

__all__ = ["HOLD", "Decision", "UndecidedVerdict", "UndecidedPage", "reconcile_undecided"]


@dataclass(frozen=True)
class UndecidedVerdict:
    """The decision on one undecided action, with the row it names."""

    action_id: str
    decision: Decision


@dataclass(frozen=True)
class UndecidedPage:
    """One page of verdicts, and whether it is the whole list.

    ``complete`` is False exactly when undecided actions exist beyond this
    page; ``next`` then names where the next page starts.  A page is a
    sequence of its verdicts, so ``len(page)`` counts rows, never the list.

    It is NOT a list: ``==`` against a plain sequence of verdicts is False,
    on purpose.  A cut page must not read as the whole list, so equality
    speaks only page to page, completeness included.
    """

    verdicts: tuple[UndecidedVerdict, ...]
    complete: bool
    next: tuple[float, str, str, str] | None

    def __iter__(self):
        return iter(self.verdicts)

    def __len__(self) -> int:
        return len(self.verdicts)

    def __getitem__(self, index):
        return self.verdicts[index]

    def __eq__(self, other: object) -> bool:
        if type(other) is not UndecidedPage:
            return NotImplemented
        return (self.verdicts == other.verdicts and self.complete == other.complete
                and self.next == other.next)

    def __hash__(self) -> int:
        return hash((self.verdicts, self.complete, self.next))

    @property
    def more(self) -> bool:
        """True when undecided actions exist beyond this page."""
        return not self.complete


def reconcile_undecided(
    store: Any, *, repeatable_of: Callable[[Mapping[str, object]], bool],
    page_size: int = 500, after: tuple[float, str, str, str] | None = None,
) -> UndecidedPage:
    """Decide one page of the undecided actions of ``store``, no live read.

    ``store`` is a ``LeaseStore`` (duck-typed: ``undecided_page`` and
    ``look_up_action``).  ``repeatable_of`` answers per listed row whether
    that row's action may be repeated; it is the caller's declaration, the
    store does not know it.  ``page_size`` is the store's own limit (at
    most its largest), ``after`` the ``next`` key of the page before.

    The answer names the page AND whether the list was cut.  A verdict is
    never a fault by itself: a live effect may still be running.  A bad
    ``page_size`` or ``after`` is the store's to refuse (``ValueError``):
    the store is the one authority on what a page may be, so the walk
    adds no check of its own that could drift from it.
    """
    page = store.undecided_page(limit=page_size, after=after)
    verdicts: list[UndecidedVerdict] = []
    for row in page["rows"]:
        claim = dict(row)
        claim["repeatable"] = repeatable_of(row)
        receipt = store.look_up_action(
            family=claim["family"], caller=claim["caller"], action_id=claim["action_id"])
        verdicts.append(
            UndecidedVerdict(claim["action_id"], reconcile_effect(claim, receipt, None)))
    return UndecidedPage(tuple(verdicts), not page["more"], page["next"])
