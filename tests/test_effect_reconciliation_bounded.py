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

def _foreign(**fields: str) -> str:
    """A receipt naming ANOTHER family, action and holder: a changed receipt.  ``fields`` REPLACES a field with the row's OWN value, so a test can change exactly one and leave the other two the row's."""
    base = {"family": "infraops", "action_id": str(uuid.uuid4()), "holder": "someoneelse"}
    return json.dumps({"ok": True, **(base | fields)})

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

_KEEPERS: dict[str, sqlite3.Connection] = {}

@pytest.fixture(autouse=True)
def _release_keepers():
    yield                                   # close the held read connections: no handle outlives its store
    for conn in _KEEPERS.values():
        conn.close()
    _KEEPERS.clear()

def _durable(store: effect_lease.LeaseStore) -> tuple:
    """The WHOLE durable state of the store: the bytes of the main file and of the WAL, then a complete logical copy of every table and column.  A write in WAL mode lands in the WAL and leaves the main file byte-identical, so the main file alone proves nothing; the ``-shm`` index moves on a plain read and is left out.  A missing WAL is a defined state, read as empty.  CHECKPOINT STABILITY: SQLite checkpoints and TRUNCATES the WAL when the LAST connection to the file closes, and the bounded path opens and closes one connection per statement, so on honest code that close can move every frame from the WAL into the main file with no logical change at all (measured: 29 of 60 honest runs before this).  So one read connection per store is HELD OPEN for the whole test, opened BEFORE anything is read and closed only at teardown: the path's connections are then never the last, and no checkpoint can run between two fingerprints.  ``wal_autocheckpoint`` is also switched off on the held connection.  Measured with it: 360 of 360 honest comparisons move no byte; a real write still moves the WAL."""
    path = store.path
    if path not in _KEEPERS:                # opened BEFORE anything is read; closed only at teardown
        _KEEPERS[path] = held = sqlite3.connect(path)
        held.execute("PRAGMA wal_autocheckpoint = 0")
        held.execute("SELECT count(*) FROM sqlite_master").fetchone()
    def _file(suffix: str) -> bytes:
        target = Path(path + suffix)
        return target.read_bytes() if target.exists() else b""
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        logical = {t: sorted(map(repr, conn.execute(f"SELECT * FROM {t}"))) for (t,) in
                   conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    return (_file(""), _file("-wal"), tuple(sorted(logical.items())))

class _NoWriter:
    """Wraps a store and FAILS the test when an outcome writer or a replay is called through it.  The bounded path is handed THIS wrapper, never the bare store, so its only two reads (``undecided_page``, ``look_up_action``) and any write it might attempt all pass the gate.  A write that bypassed the store's methods would be caught by ``_durable``, not here: the two witnesses are independent."""
    def __init__(self, store: effect_lease.LeaseStore) -> None:
        self._store = store
        self.path = store.path
        self.reads: list[str] = []
    def __getattr__(self, name: str):
        if name in ("record_outcome", "replay", "run_effect", "record_action", "acquire", "release", "takeover", "renew"):
            def _refused(*args, **kwargs):
                pytest.fail(f"the bounded path called {name}")
            return _refused
        if name in ("undecided_page", "look_up_action"):
            self.reads.append(name)
        return getattr(self._store, name)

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

@pytest.mark.parametrize("changed", ["family", "action_id", "holder"])
def test_a_receipt_wrong_in_one_field_alone_holds_and_names_the_mismatch(tmp_path: Path, changed: str) -> None:
    """Exact identity, one field at a time.  The stored receipt is changed in exactly ONE of family, action id or holder and the other two stay the row's own: the SAME row then holds as ``receipt_mismatch``.  A decider that compared only the other two fields would let this row through as ``live_unavailable``, so each case is red under a decider that ignores exactly that field."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    _correlating(store, action_id)
    assert _reason(_walk(store, max_pages=4, page_size=2), 0) == ("HOLD", "live_unavailable")
    own = {"family": "overseer", "action_id": action_id, "holder": "overseer1"}
    _plant(store, action_id, _foreign(**{k: v for k, v in own.items() if k != changed}))
    with contextlib.closing(sqlite3.connect(store.path)) as conn:
        stored = json.loads(conn.execute("SELECT receipt_json FROM lease_action").fetchone()[0])
    assert [k for k in own if stored[k] != own[k]] == [changed]      # exactly one field is wrong
    result = _walk(store, max_pages=4, page_size=2)
    assert (_ids(result), _reason(result, 0)) == ([action_id], ("HOLD", "receipt_mismatch"))

def test_the_real_gate_refuses_a_non_holder_and_leaves_no_row_to_decide(tmp_path: Path) -> None:
    """The REAL gate refuses a caller that is not the holder, and the refusal leaves nothing to decide: ``NotHolder`` is raised BEFORE the action is recorded, so the bounded walk finds no row of the refused call and the store is unchanged.  The HOLDER's own call is accepted, and THAT row is the one a walk decides."""
    store = _store(tmp_path)
    gate = effect_lease.LeaseGate(store)
    record = store.acquire("overseer", "overseer1", reason="c3b")
    watched, before = _NoWriter(store), _durable(store)
    refused = str(uuid.uuid4())
    with pytest.raises(effect_lease.NotHolder) as caught:
        gate.check(caller="someoneelse", family="overseer", observed_epoch=record.epoch, action_id=refused, now=100.0)
    assert caught.value.reason == "not_holder"
    assert store.look_up_action(family="overseer", caller="someoneelse", action_id=refused) is None
    assert (_ids(_walk(watched, max_pages=4, page_size=2)), _durable(store)) == ([], before)
    held = str(uuid.uuid4())
    assert gate.check(caller="overseer1", family="overseer", observed_epoch=record.epoch, action_id=held, now=100.0).accept is True
    result = _walk(watched, max_pages=4, page_size=2)
    assert (_ids(result), _reason(result, 0)) == ([held], ("HOLD", "live_unavailable"))
    assert watched.reads and set(watched.reads) <= {"undecided_page", "look_up_action"}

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
    """The same action id recorded with DIFFERENT arguments raises ``ActionConflict``: one row, no second.  The bounded call decides that ONE row, reads its status AND reason, and the row count does not move."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    store.record_action(family="overseer", caller="overseer1", action_id=action_id, now=100.0, receipt={"ok": True}, arguments={"x": 1})
    before = len(store.undecided_actions())
    assert before == 1
    with pytest.raises(effect_lease.ActionConflict):
        store.record_action(family="overseer", caller="overseer1", action_id=action_id, now=100.0, receipt={"ok": True}, arguments={"x": 2})
    assert len(store.undecided_actions()) == before == 1
    result = _walk(store, max_pages=4, page_size=2)
    assert [_ids(result), _reason(result, 0)] == [[action_id], ("HOLD", "receipt_mismatch")]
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
    """One bounded call is ``pages`` page SELECTs plus ONE ``look_up_action`` SELECT per returned row.  The statements grow with PAGES and ROWS, never with the STORE: the SAME small caps on a 1200-row store and on a 6-row store cost the SAME 9 statements."""
    def _filled(store, count):
        for i in range(count):
            store.record_action(family="overseer", caller="overseer1", action_id=str(uuid.uuid4()), now=100.0 + i, receipt={"ok": True})
    def _capped(store, stop: str):
        statements = _statements(store)
        result = _walk(store, max_pages=3, page_size=2)
        # the SAME 9 statements whatever the store holds; ``stop`` is the list's own answer
        assert (result.pages, result.stop, len(result.verdicts), statements[0]) == (3, stop, 6, 9)
        return result
    big = _store(tmp_path / "big")
    _filled(big, 1200)
    statements = _statements(big)
    result = _walk(big, max_pages=8, page_size=500)
    assert (result.pages, len(result.verdicts), statements[0]) == (3, 1200, 1203)
    # the 1200-row store under the SAME small caps as the 6-row store: 9 statements, cut at the cap
    capped_big = _capped(big, "page_cap")
    small = _store(tmp_path / "small")
    _filled(small, 6)
    capped_small = _capped(small, "complete")
    # the big store's walk was cut on a cursor and its other 1194 rows were never touched
    assert (capped_big.complete, capped_big.next is not None, capped_small.next) == (False, True, None)
    assert len(big.undecided_actions(limit=5000)) == 1200

def test_nothing_is_written_on_any_path(tmp_path: Path) -> None:
    """Every path of the bounded caller runs through a store that FAILS on any outcome writer or replay, with the WHOLE durable state (main bytes, WAL bytes, every table and column) compared before and after EACH path, and the reasons read.  A decider that wrote ``outcome_reason`` and left ``outcome`` NULL would pass a NULL/count check; it does not pass this one."""
    store = _store(tmp_path)
    good, corrupt, other, late = (str(uuid.uuid4()) for _ in range(4))
    for i, action_id in enumerate((good, corrupt, other)):
        _correlating(store, action_id, now=100.0 + i)
    _plant(store, corrupt, "not json")
    watched = _NoWriter(store)
    before = _durable(store)
    def _run(label: str, **kwargs) -> list[tuple[str, str]]:
        result = _walk(watched, **kwargs)
        assert _durable(store) == before, f"{label}: the bounded path wrote to the store"
        return [_reason(result, i) for i in range(len(result.verdicts))]
    # the three reasons, in store order, on a whole walk and on a cut one
    expect = [("HOLD", "live_unavailable"), ("HOLD", "live_unavailable"), ("HOLD", "live_unavailable")]
    assert _run("complete", repeatable_of=_YES, max_pages=4, page_size=2) == expect
    assert _run("page cap", repeatable_of=_YES, max_pages=1, page_size=2) == expect[:2]
    assert _run("non repeatable", repeatable_of=lambda row: False, max_pages=4, page_size=2) == [("HOLD", "unknown_non_idempotent")] * 3
    # the time cap: before the first page (nothing read) and between pages (a partial answer)
    after = (100.0, "overseer", "overseer1", good)
    assert _run("time cap, nothing read", max_pages=4, max_seconds=5.0, page_size=2, after=after, clock=_Clock(10.0, step=100.0)) == []
    assert _run("time cap, between pages", repeatable_of=_YES, max_pages=4, max_seconds=5.0, page_size=2, clock=_Clock(0.0, step=3.0)) == expect[:2]
    # a row inserted BEHIND the cursor by the caller, then a fresh walk: the insert is the caller's, the walk still writes nothing
    _correlating(store, late, now=1.0)
    before = _durable(store)
    assert _run("fresh walk after the caller's own insert", repeatable_of=_YES, max_pages=8, page_size=2) == [("HOLD", "live_unavailable")] * 4
    # the store's refusal reaches the caller as itself, and writes nothing on the way
    with pytest.raises(ValueError):
        _walk(watched, page_size=0)
    assert _durable(store) == before
    # every store call the bounded path made was one of its two reads: no writer, no replay
    assert set(watched.reads) == {"undecided_page", "look_up_action"}
    assert watched.reads.count("undecided_page") < watched.reads.count("look_up_action")
    assert _outcomes(store) == [None] * 4 and len(store.undecided_actions()) == 4
