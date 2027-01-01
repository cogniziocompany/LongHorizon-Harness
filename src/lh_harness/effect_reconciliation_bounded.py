"""The BOUNDED caller over the undecided walk (easybutt0n-177, T5.4-C3a).
The walk (``effect_reconciliation_walk``) reads ONE page and says whether
the list was cut.  This is the caller that uses it: it keeps reading pages
until the walk says the list is whole, or until a CAP stops it, and it
answers with what it read plus a cursor to resume from.  Two caps, both the
caller's own: ``max_pages`` is how many pages this call may start, and
``max_seconds`` is a COOPERATIVE deadline, checked BEFORE each page, so it
bounds how many pages are STARTED.  It is NOT a hard interrupt: one stuck
synchronous SQLite/walk call cannot be killed by this function.  There is no
thread, no signal and no subprocess here on purpose.  ``stop`` is exactly
"``complete``", "``page_cap``" or "``time_cap``": a partial answer is never
dressed up as a whole one, and a whole answer is ``complete=True`` with
``next=None``.  The verdicts are APPENDED, never replaced, and nothing is
cleared globally.  Nothing is written: no outcome, no replay, no delete, no
run held and no adapter called.  Store, cursor, clock and ``repeatable_of``
errors are NOT caught: only an explicit cap returns a partial answer.
"""
from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .effect_reconciliation_walk import UndecidedVerdict, reconcile_undecided

__all__ = ["BoundedUndecided", "reconcile_undecided_bounded"]


@dataclass(frozen=True)
class BoundedUndecided:
    """What the bounded caller read, and why it stopped.

    ``verdicts`` holds EVERY verdict read by this call, in order, across all
    of its pages, and ``pages`` counts the real walk calls made.  ``complete``
    is True only when the walk said the list was whole (then ``next`` is
    None); ``next`` is the cursor to resume from otherwise, and ``stop``
    names the cap that stopped the walk."""
    verdicts: tuple[UndecidedVerdict, ...]
    complete: bool
    next: tuple[float, str, str, str] | None
    pages: int
    stop: str


def _check_caps(max_pages: int, max_seconds: float) -> None:
    """Refuse a cap that is not a cap, BEFORE the store is read at all."""
    if type(max_pages) is not int or max_pages < 1:
        raise ValueError("max_pages must be an int from 1")
    if type(max_seconds) is bool or not isinstance(max_seconds, (int, float)):
        raise ValueError("max_seconds must be a finite number above 0")
    if not math.isfinite(max_seconds) or max_seconds <= 0:
        raise ValueError("max_seconds must be a finite number above 0")


def reconcile_undecided_bounded(
    store: Any, *, repeatable_of: Callable[[Mapping[str, object]], bool],
    max_pages: int = 8, max_seconds: float = 5.0, page_size: int = 500,
    after: tuple[float, str, str, str] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> BoundedUndecided:
    """Walk the undecided actions of ``store`` within the caller's caps.
    The walk is called ONCE PER PAGE, with the caller's ``page_size`` and the
    current ``after``; its verdicts are appended to this call's own.  ``after``
    is where to start and is handed back as the cursor when a cap stops the
    walk; the page size and the cursor are the STORE's to validate, so this
    caller adds no second authority on them.  The deadline is computed ONCE,
    from ``clock``, and checked before every page including the first.  Only a
    cap returns a partial answer; store, cursor, clock and ``repeatable_of``
    errors propagate unchanged.
    """
    _check_caps(max_pages, max_seconds)
    deadline = clock() + max_seconds
    verdicts: list[UndecidedVerdict] = []
    pages = 0
    cursor = after
    for _ in range(max_pages):
        if clock() >= deadline:
            return BoundedUndecided(tuple(verdicts), False, cursor, pages, "time_cap")
        page = reconcile_undecided(
            store, repeatable_of=repeatable_of, page_size=page_size, after=cursor)
        pages += 1
        verdicts.extend(page.verdicts)
        if page.complete:
            return BoundedUndecided(tuple(verdicts), True, None, pages, "complete")
        if page.next is None:
            raise RuntimeError("the walk cut the list but named no cursor")
        cursor = page.next
    return BoundedUndecided(tuple(verdicts), False, cursor, pages, "page_cap")
