"""The BOUNDED caller over the undecided walk (easybutt0n-177, T5.4-C3a).
The walk (``effect_reconciliation_walk``) reads ONE page and says whether the list
was cut.  This caller keeps reading pages until the list is whole or a CAP stops it.
Two caps, both the caller's own: ``max_pages`` is how many pages this call may
start, and ``max_seconds`` is a COOPERATIVE deadline, checked BEFORE each page, so
it bounds how many pages are STARTED -- NOT a hard interrupt: one stuck synchronous
SQLite/walk call cannot be killed by this function, and there is no thread, no
signal and no subprocess here on purpose.  ``stop`` is exactly "``complete``",
"``page_cap``" or "``time_cap``", and a partial answer is never dressed up as a
whole one.  The verdicts are APPENDED, never replaced, nothing cleared globally.
Nothing is written: no outcome, no replay, no delete, no run held, no adapter.
Store, cursor, clock and ``repeatable_of`` errors are NOT caught: only an explicit
cap returns a partial answer."""
from __future__ import annotations

import math
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .effect_reconciliation_walk import UndecidedVerdict, reconcile_undecided

__all__ = ["BoundedUndecided", "reconcile_undecided_bounded"]


@dataclass(frozen=True)
class BoundedUndecided:
    """What the bounded caller read, and why it stopped.
    ``verdicts`` holds EVERY verdict read by this call, in order, across all its
    pages; ``pages`` counts the real walk calls made.  ``complete`` is True only
    when the list was whole (then ``next`` is None); ``next`` is the cursor to
    resume from, and ``stop`` names the cap that stopped the walk."""
    verdicts: tuple[UndecidedVerdict, ...]
    complete: bool
    next: tuple[float, str, str, str] | None
    pages: int
    stop: str


def _check_caps(max_pages: int, max_seconds: float) -> float:
    """Refuse a cap that is not a cap, BEFORE the store is read at all.
    Returns the seconds as a FLOAT for the deadline: a whole number is finite
    whatever its size, so it is converted first, and an overflowing conversion is
    CLAMPED to the largest float, never raised -- a huge cap is accepted, a bad
    one refused with ValueError, never OverflowError."""
    if type(max_pages) is not int or max_pages < 1:
        raise ValueError("max_pages must be an int from 1")
    if type(max_seconds) is bool or not isinstance(max_seconds, (int, float)):
        raise ValueError("max_seconds must be a finite number above 0")
    if max_seconds <= 0:
        raise ValueError("max_seconds must be a finite number above 0")
    if isinstance(max_seconds, float) and not math.isfinite(max_seconds):
        raise ValueError("max_seconds must be a finite number above 0")
    try:
        return float(max_seconds)
    except OverflowError:
        return sys.float_info.max


def reconcile_undecided_bounded(
    store: Any, *, repeatable_of: Callable[[Mapping[str, object]], bool],
    max_pages: int = 8, max_seconds: float = 5.0, page_size: int = 500,
    after: tuple[float, str, str, str] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> BoundedUndecided:
    """Walk the undecided actions of ``store`` within the caller's caps.
    The walk is called ONCE PER PAGE with ``page_size`` and ``after``; its verdicts are
    appended to this call's own.  ``after`` is where to start and is handed back as the
    cursor when a cap stops the walk; the page size and the cursor are the STORE's to
    validate, so this caller adds no second authority.  The deadline is computed ONCE,
    from ``clock``, and checked before every page, the first one included."""
    deadline = clock() + _check_caps(max_pages, max_seconds)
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
