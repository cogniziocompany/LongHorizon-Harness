"""The bounded caller over the undecided walk (easybutt0n-177, T5.4-C3a).

The walk (part C2b) reads ONE page and says whether the list was cut.  This
is the caller that uses it: it walks every page it is ALLOWED to read, stops
at an explicit page or time cap, and hands back a cursor to resume from.
Nothing here writes: every row stays undecided and every outcome unknown.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from lh_harness import effect_lease

_YES = lambda row: True
def _bounded():
    """Imported inside each test, so at the base each test fails on the module."""
    from lh_harness import effect_reconciliation_bounded
    return effect_reconciliation_bounded

def _store(tmp_path: Path) -> effect_lease.LeaseStore:
    return effect_lease.LeaseStore(tmp_path / "lease.db")

def _rows(store: effect_lease.LeaseStore, count: int, *, now: float = 100.0) -> list[str]:
    ids = [str(uuid.uuid4()) for _ in range(count)]
    for i, action_id in enumerate(ids):
        store.record_action(family="overseer", caller="overseer1", action_id=action_id,
                            now=now + i, receipt={"ok": True})
    return ids

def _outcomes(store: effect_lease.LeaseStore) -> list[str | None]:
    return [r["outcome"] for r in store.undecided_actions()]
def _ids(result) -> list[str]:
    return [v.action_id for v in result.verdicts]

def _insert(store, action_id: str, now: float) -> None:
    store.record_action(family="overseer", caller="overseer1", action_id=action_id,
                        now=now, receipt={"ok": True})

def _walk(store, repeatable_of=_YES, **kwargs):
    bounded = _bounded()
    return bounded.reconcile_undecided_bounded(store, repeatable_of=repeatable_of, **kwargs)

class _CountingStore:
    def __init__(self, store: effect_lease.LeaseStore) -> None:
        self._store = store
        self.pages = 0
    def undecided_page(self, **kwargs):
        self.pages += 1
        return self._store.undecided_page(**kwargs)
    def look_up_action(self, **kwargs):
        return self._store.look_up_action(**kwargs)

class _Clock:
    # Advances a step on EVERY reading, so the deadline passes.
    def __init__(self, now: float = 0.0, step: float = 0.0) -> None:
        self.now = now
        self.step = step
    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value

def test_complete_walk_accumulates_pages_and_writes_nothing(tmp_path: Path) -> None:
    """Five rows over three pages of two: every verdict arrives, in store order, and nothing is written."""
    store = _store(tmp_path)
    ids = _rows(store, 5)
    result = _walk(store, max_pages=4, page_size=2)
    assert _ids(result) == ids
    assert (result.complete, result.stop, result.pages, result.next) == (True, "complete", 3, None)
    # nothing was written: every outcome stays NULL/unknown
    assert _outcomes(store) == [None] * 5
    assert store.outcome_of(family="overseer", caller="overseer1", action_id=ids[0]) == "unknown"

def test_page_cap_returns_a_cursor_and_resume_does_not_repeat(tmp_path: Path) -> None:
    """The cap cuts the walk and names where to continue; the resumed walk finds the rest exactly once."""
    store = _store(tmp_path)
    ids = _rows(store, 5)
    first = _walk(store, max_pages=1, page_size=2)
    assert len(first.verdicts) == 2
    assert (first.stop, first.complete, first.pages) == ("page_cap", False, 1)
    assert first.next is not None
    assert _ids(first) == ids[:2]
    # the resumed walk keeps ITS OWN rows and starts after the cursor
    second = _walk(store, max_pages=8, page_size=2, after=first.next)
    seen = _ids(first) + _ids(second)
    assert seen == ids
    assert len(seen) == len(set(seen))
    assert (second.complete, second.stop, second.next) == (True, "complete", None)
    assert len(second.verdicts) == 3
    # neither call cleared anything globally
    assert _outcomes(store) == [None] * 5

def test_time_cap_between_pages_keeps_partial_verdicts_and_cursor(tmp_path: Path) -> None:
    """The deadline passes between pages: the rows already read are kept, with the cursor, and a resume finishes."""
    store = _store(tmp_path)
    ids = _rows(store, 5)
    clock = _Clock(0.0)
    def repeatable(row):
        clock.now = 10.0            # the deadline passes once page one is read
        return True
    result = _walk(store, repeatable, max_pages=8, max_seconds=5.0, page_size=2, clock=clock)
    assert len(result.verdicts) == 2
    assert _ids(result) == ids[:2]
    assert (result.pages, result.stop, result.complete) == (1, "time_cap", False)
    assert result.next is not None
    # a later resume can finish, and keeps the rows the first call found
    rest = _walk(store, max_pages=8, page_size=2, after=result.next, clock=_Clock(0.0))
    seen = _ids(result) + _ids(rest)
    assert seen == ids
    assert len(seen) == len(set(seen))

def test_time_cap_before_first_page_reads_nothing(tmp_path: Path) -> None:
    """Already at the deadline: no page is read, the incoming cursor is handed back, the store untouched."""
    store = _store(tmp_path)
    _rows(store, 3)
    counting = _CountingStore(store)
    after = (100.0, "overseer", "overseer1", str(uuid.uuid4()))
    result = _walk(counting, max_pages=4, max_seconds=5.0, page_size=2, after=after,
                   clock=_Clock(10.0, step=100.0))
    assert result.verdicts == ()
    assert (result.pages, result.complete, result.stop) == (0, False, "time_cap")
    assert result.next == after
    assert counting.pages == 0

def test_concurrent_insert_after_the_cursor_is_found_once(tmp_path: Path) -> None:
    """A row accepted BETWEEN the pages, after the cursor, is found exactly once, in keyset order."""
    store = _store(tmp_path)
    ids = _rows(store, 4)                      # accepted_at 100, 101, 102, 103
    late = str(uuid.uuid4())
    state = {"seen": 0}
    def repeatable(row):
        state["seen"] += 1
        if state["seen"] == 2:
            # accepted at 101.5: AFTER page one's last row and BEFORE 102
            _insert(store, late, 101.5)
        return True
    result = _walk(store, repeatable, max_pages=8, page_size=2)
    seen = _ids(result)
    assert seen == [ids[0], ids[1], late, ids[2], ids[3]]
    assert len(seen) == len(set(seen))
    assert (result.complete, result.stop) == (True, "complete")

def test_insert_behind_the_cursor_requires_a_fresh_walk(tmp_path: Path) -> None:
    """A row accepted BEHIND the cursor is not repeated: it stays undecided and a fresh walk finds it."""
    store = _store(tmp_path)
    ids = _rows(store, 3)                      # 100, 101, 102
    early = str(uuid.uuid4())
    state = {"seen": 0}
    def repeatable(row):
        state["seen"] += 1
        if state["seen"] == 2:
            _insert(store, early, 1.0)
        return True
    result = _walk(store, repeatable, max_pages=8, page_size=2)
    seen = _ids(result)
    assert early not in seen
    assert len(seen) == len(set(seen)) == 3
    assert result.complete is True
    # the row behind the cursor is still undecided and is found from the start
    fresh = _walk(store, max_pages=8, page_size=2, after=None)
    assert early in _ids(fresh)
    assert store.outcome_of(family="overseer", caller="overseer1", action_id=early) == "unknown"
    assert all(o is None for o in _outcomes(store))

def test_store_and_repeatability_errors_are_not_swallowed(tmp_path: Path) -> None:
    """The store's refusals and a caller's exception reach the caller as themselves, never as a cap."""
    store = _store(tmp_path)
    _rows(store, 2)
    class _Sentinel(Exception):
        pass
    sentinel = _Sentinel("repeatable_of refused")
    def repeatable(row):
        raise sentinel
    with pytest.raises(ValueError):
        _walk(store, page_size=0)
    with pytest.raises(ValueError):
        _walk(store, after=())
    with pytest.raises(_Sentinel) as caught:
        _walk(store, repeatable)
    assert caught.value is sentinel
    assert _outcomes(store) == [None, None]

def test_bad_caps_are_refused_before_any_store_read(tmp_path: Path) -> None:
    """A cap that is not a cap is refused BEFORE the store is read: the counting store proves it."""
    store = _store(tmp_path)
    _rows(store, 2)
    counting = _CountingStore(store)
    for bad in (0, -1, True, 1.5, "2"):
        with pytest.raises(ValueError):
            _walk(counting, max_pages=bad)
    for bad in (0, -1, True, float("nan"), float("inf"), "1"):
        with pytest.raises(ValueError):
            _walk(counting, max_seconds=bad)
    assert counting.pages == 0
    # finite positive seconds are accepted, int or float
    for good in (1, 0.5, 5.0):
        assert _walk(store, max_seconds=good, page_size=2).complete is True

def test_every_reported_page_uses_the_existing_walk(tmp_path: Path, monkeypatch) -> None:
    """A direct-page copy can build identical verdicts, but cannot satisfy this spy."""
    bounded = _bounded()
    store = _store(tmp_path)
    ids = _rows(store, 5)
    real_walk = bounded.reconcile_undecided
    calls = 0
    def spy(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_walk(*args, **kwargs)
    monkeypatch.setattr(bounded, "reconcile_undecided", spy)
    result = bounded.reconcile_undecided_bounded(
        store, repeatable_of=_YES, max_pages=4, page_size=2)
    assert calls == result.pages == 3
    assert _ids(result) == ids
