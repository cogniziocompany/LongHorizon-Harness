"""The bounded caller over the undecided walk (easybutt0n-177, T5.4-C3a).

The walk (part C2b) reads ONE page and says whether the list was cut.  This
is the caller that uses it: it walks every page it is ALLOWED to read, stops
at an explicit page or time cap, and hands back a cursor to resume from.
Nothing here writes: every row stays undecided and every outcome unknown.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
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
# Part C3b: the bounded path decides a row HONESTLY, end to end.  C3a proved
# that the caller walks every allowed page; it did not say WHAT comes back for
# a row: its receipts are ``{"ok": True}``, which correlate with nothing, so
# every row it reads is a mismatch, and no test of its own reads a reason.
# These nine drive the SAME path over REAL stores and read status and reason.

def _correlating(store: effect_lease.LeaseStore, action_id: str, *, family: str = "overseer",
                caller: str = "overseer1", now: float = 100.0) -> None:
    """Plant the receipt the GATE writes: its own family, action id, holder."""
    store.record_action(family=family, caller=caller, action_id=action_id, now=now, receipt={"ok": True, "action_id": action_id, "family": family, "holder": caller, "accepted_at": now})

def _plant(store: effect_lease.LeaseStore, action_id: str, receipt_json: str) -> None:
    """Write ``receipt_json`` into the row through sqlite3 on the CLOSED file: the store has no writer for a changed receipt and this job adds none."""
    with contextlib.closing(sqlite3.connect(store.path)) as conn:
        conn.execute("UPDATE lease_action SET receipt_json = ? WHERE action_id = ?", (receipt_json, action_id))
        conn.commit()

def _reason(result, index: int) -> tuple[str, str]:
    """The ``(status, reason)`` of one verdict."""
    decision = result.verdicts[index].decision
    return (decision.status, decision.reason)

def _foreign() -> str:
    """A receipt naming ANOTHER family, action and holder: a changed receipt."""
    return json.dumps({"ok": True, "action_id": str(uuid.uuid4()), "family": "infraops", "holder": "someoneelse"})

def _statements(store: effect_lease.LeaseStore) -> list[int]:
    """Count the store's own statements: its connection is wrapped to count every ``execute``."""
    counter = [0]
    real = store._conn
    class _Counting:
        def __init__(self, conn):
            self._conn = conn
        def execute(self, sql, *args, **kwargs):
            counter[0] += 1
            return self._conn.execute(sql, *args, **kwargs)
        def __getattr__(self, name):
            return getattr(self._conn, name)
    @contextlib.contextmanager
    def _conn():
        with real() as conn:
            yield _Counting(conn)
    store._conn = _conn
    return counter

def test_a_real_accepted_action_holds_as_live_unavailable(tmp_path: Path) -> None:
    """The PRODUCTION shape: the real gate accepts an action and the bounded verdict for that row is ``HOLD`` / ``live_unavailable``."""
    store = _store(tmp_path)
    gate = effect_lease.LeaseGate(store)
    record = store.acquire("overseer", "overseer1", reason="c3b")
    action_id = str(uuid.uuid4())
    checked = gate.check(caller="overseer1", family="overseer", observed_epoch=record.epoch, action_id=action_id, now=100.0)
    assert checked.accept is True and checked.receipt is not None
    result = _walk(store, max_pages=4, page_size=2)
    assert (_ids(result), _reason(result, 0)) == ([action_id], ("HOLD", "live_unavailable"))
    assert _outcomes(store) == [None]

def test_a_non_repeatable_unknown_row_holds_by_the_tickets_rule(tmp_path: Path) -> None:
    """A row that may not be repeated, whose outcome is unknown, holds by the ticket's OWN rule: ``unknown_non_idempotent``.  Its receipt does not correlate, but the early guard fires FIRST, so the reason is NOT a mismatch -- and the same row, declared repeatable, IS a mismatch."""
    store = _store(tmp_path)
    _rows(store, 1)                            # a receipt of {"ok": True}: no correlation
    result = _walk(store, repeatable_of=lambda row: False, max_pages=4, page_size=2)
    assert (len(result.verdicts), _reason(result, 0)) == (1, ("HOLD", "unknown_non_idempotent"))
    other = _walk(store, repeatable_of=_YES, max_pages=4, page_size=2)
    assert _reason(other, 0) == ("HOLD", "receipt_mismatch")

def test_a_receipt_of_another_action_holds_and_names_the_mismatch(tmp_path: Path) -> None:
    """A correlating receipt reads ``live_unavailable``.  Change the STORED receipt on disk to name another family, action and holder: the SAME row then holds as ``receipt_mismatch``.  That is a fault, and it surfaces."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    _correlating(store, action_id)
    first = _walk(store, max_pages=4, page_size=2)
    assert _reason(first, 0) == ("HOLD", "live_unavailable")
    _plant(store, action_id, _foreign())
    second = _walk(store, max_pages=4, page_size=2)
    assert (_ids(second), _reason(second, 0)) == ([action_id], ("HOLD", "receipt_mismatch"))

def test_a_corrupt_receipt_is_masked_as_live_unavailable(tmp_path: Path) -> None:
    """A corrupt stored receipt is NEVER seen by the decider: ``look_up_action`` answers None on a ``json.loads`` failure, so the fault reads exactly like an honest row and the verdict is ``live_unavailable``, never an invalid receipt.  This test FIXES the masking so the holder knows it; this job does not fix the store."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    _correlating(store, action_id)
    _plant(store, action_id, "not json")
    assert store.look_up_action(family="overseer", caller="overseer1", action_id=action_id) is None
    result = _walk(store, max_pages=4, page_size=2)
    assert _reason(result, 0) == ("HOLD", "live_unavailable") and _reason(result, 0)[1] != "invalid_receipt"

def test_the_reasons_stay_apart_row_by_row_in_one_walk(tmp_path: Path) -> None:
    """Three rows in ONE bounded call, three DIFFERENT reasons, in store order: a repeatable row with a correlating receipt, a non-repeatable one, and one whose stored receipt was changed."""
    store = _store(tmp_path)
    first, second, third = (str(uuid.uuid4()) for _ in range(3))
    for i, action_id in enumerate((first, second, third)):
        _correlating(store, action_id, now=100.0 + i)
    _plant(store, third, _foreign())
    result = _walk(store, repeatable_of=lambda row: row["action_id"] != second, max_pages=4, page_size=2)
    assert _ids(result) == [first, second, third]
    assert [_reason(result, i) for i in range(3)] == [("HOLD", "live_unavailable"), ("HOLD", "unknown_non_idempotent"), ("HOLD", "receipt_mismatch")]
    assert result.complete is True

def test_a_digest_conflict_never_makes_a_second_undecided_row(tmp_path: Path) -> None:
    """The same action id recorded with DIFFERENT arguments raises ``ActionConflict``: one row, no second.  The bounded call decides that one row and the row count does not move."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    store.record_action(family="overseer", caller="overseer1", action_id=action_id, now=100.0, receipt={"ok": True}, arguments={"x": 1})
    before = len(store.undecided_actions())
    assert before == 1
    with pytest.raises(effect_lease.ActionConflict):
        store.record_action(family="overseer", caller="overseer1", action_id=action_id, now=100.0, receipt={"ok": True}, arguments={"x": 2})
    assert len(store.undecided_actions()) == before == 1
    result = _walk(store, max_pages=4, page_size=2)
    assert (len(result.verdicts), result.verdicts[0].action_id) == (1, action_id)
    assert len(store.undecided_actions()) == before == 1

def test_family_is_the_rows_own_and_the_caller_cannot_choose_one(tmp_path: Path) -> None:
    """The bounded call has NO family argument: the caller cannot choose the family it reads.  The store's own page asked for ``infraops`` lists no ``overseer`` row; asked for ``overseer`` it lists it."""
    bounded = _bounded()
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    _correlating(store, action_id)
    with pytest.raises(TypeError):
        bounded.reconcile_undecided_bounded(store, repeatable_of=_YES, family="overseer")
    assert store.undecided_page(family="infraops", limit=10)["rows"] == []
    assert [r["action_id"] for r in store.undecided_page(family="overseer", limit=10)["rows"]] == [action_id]

def test_the_sql_work_of_one_call_is_pages_plus_rows(tmp_path: Path) -> None:
    """One bounded call is ``pages`` page SELECTs plus ONE ``look_up_action`` SELECT per returned row.  The statements grow with PAGES and ROWS, never with the STORE: a 1200-row store and a 6-row store cost the same."""
    def _filled(store, count):
        for i in range(count):
            store.record_action(family="overseer", caller="overseer1", action_id=str(uuid.uuid4()), now=100.0 + i, receipt={"ok": True})
    big = _store(tmp_path / "big")
    _filled(big, 1200)
    statements = _statements(big)
    result = _walk(big, max_pages=8, page_size=500)
    assert (result.pages, len(result.verdicts), statements[0]) == (3, 1200, 1203)
    small = _store(tmp_path / "small")
    _filled(small, 6)
    statements = _statements(small)
    result = _walk(small, max_pages=3, page_size=2)
    assert (result.pages, len(result.verdicts), statements[0]) == (3, 6, 9)

def test_nothing_is_written_on_any_path(tmp_path: Path) -> None:
    """Every path of the bounded caller is run here, with a corrupt row among them: every outcome stays NULL, every row's outcome is ``unknown``, and the row count is exactly what was recorded."""
    store = _store(tmp_path)
    good, corrupt, other = (str(uuid.uuid4()) for _ in range(3))
    for i, action_id in enumerate((good, corrupt, other)):
        _correlating(store, action_id, now=100.0 + i)
    _plant(store, corrupt, "not json")
    recorded = len(store.undecided_actions())
    assert recorded == 3
    for repeatable in (_YES, lambda row: row["action_id"] == other):
        result = _walk(store, repeatable_of=repeatable, max_pages=4, page_size=2)
        assert len(result.verdicts) == 3
    assert _outcomes(store) == [None, None, None]
    for action_id in (good, corrupt, other):
        assert store.outcome_of(family="overseer", caller="overseer1", action_id=action_id) == "unknown"
    assert len(store.undecided_actions()) == recorded == 3
