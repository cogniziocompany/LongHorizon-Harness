"""The walk over the undecided actions with no live read (easybutt0n-177, T5.4-C).

A real ``LeaseStore`` on a temporary file, as in ``tests/webapi/test_effect_lease.py``;
the decision table itself is part A's and is not re-tested here.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from lh_harness import effect_lease
from lh_harness.effect_reconciliation import HOLD, Decision


def _walk():
    """Imported inside each test, so at the base each test fails on the
    missing module and not the whole file on its import line."""
    from lh_harness import effect_reconciliation_walk
    return effect_reconciliation_walk


def _store(tmp_path: Path) -> effect_lease.LeaseStore:
    return effect_lease.LeaseStore(tmp_path / "lease.db")


def _accept(store: effect_lease.LeaseStore, action_id: str, **stored: object) -> None:
    """Record one accepted action for ``overseer1``.  ``stored`` overrides
    fields of the STORED receipt (``receipt_action_id`` names its action_id),
    so one row can hold a receipt that does not correlate with the row."""
    base = {"ok": True, "action_id": stored.pop("receipt_action_id", action_id),
            "family": "overseer", "holder": "overseer1", "epoch": 1, "accepted_at": 1.0}
    base.update(stored)
    store.record_action(family="overseer", caller="overseer1", action_id=action_id, receipt=base)


def _verdicts(store, repeatable_of):
    walk = _walk()
    return {v.action_id: v.decision
            for v in walk.reconcile_undecided(store, repeatable_of=repeatable_of)}


def _rows(store: effect_lease.LeaseStore, count: int, *, now: float = 100.0) -> list[str]:
    """``count`` accepted actions, one after another in time."""
    ids = [str(uuid.uuid4()) for _ in range(count)]
    for i, action_id in enumerate(ids):
        store.record_action(family="overseer", caller="overseer1", action_id=action_id,
                            now=now + i, receipt={"ok": True})
    return ids


def test_the_walk_holds_every_row_and_names_which_hold(tmp_path: Path) -> None:
    """With no live read every undecided action holds.  The walk says WHICH:
    a repeatable row waits for a live read, a non-repeatable one is the
    ticket's own rule and never asks for one."""
    store = _store(tmp_path)
    repeatable, non_idempotent = str(uuid.uuid4()), str(uuid.uuid4())
    _accept(store, repeatable)
    _accept(store, non_idempotent)
    verdicts = _verdicts(store, lambda row: row["action_id"] != non_idempotent)
    assert verdicts == {repeatable: Decision(HOLD, "live_unavailable"),
                        non_idempotent: Decision(HOLD, "unknown_non_idempotent")}


def test_the_walk_decides_per_row_not_by_one_flag_for_the_list(tmp_path: Path) -> None:
    """Part B takes ONE flag for the whole list.  Asked with repeatable=True,
    a non-idempotent unknown effect answers live_unavailable (it would wait
    for a live read); the ticket's GATE rule is that it always HOLDS."""
    store = _store(tmp_path)
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    _accept(store, a)
    _accept(store, b)
    (one_flag,) = [r for r in store.undecided_actions() if r["action_id"] == b]
    from lh_harness.effect_reconciliation import reconcile_effect
    assert reconcile_effect(dict(one_flag, repeatable=True), None, None) == Decision(HOLD, "live_unavailable")
    verdicts = _verdicts(store, lambda row: row["action_id"] != b)
    assert verdicts == {a: Decision(HOLD, "live_unavailable"),
                        b: Decision(HOLD, "unknown_non_idempotent")}


def test_the_walk_reads_the_stored_receipt_and_names_a_mismatch(tmp_path: Path) -> None:
    """The stored receipt is the evidence.  A row whose stored receipt does
    not correlate is a fault the walk names, not a row waiting for a read."""
    store = _store(tmp_path)
    good, other = str(uuid.uuid4()), str(uuid.uuid4())
    _accept(store, good)
    _accept(store, other, family="infraops", holder="infraops1")
    verdicts = _verdicts(store, lambda row: True)
    assert verdicts == {good: Decision(HOLD, "live_unavailable"),
                        other: Decision(HOLD, "receipt_mismatch")}


def test_the_walk_reads_the_row_a_killed_process_left(tmp_path: Path) -> None:
    """The ticket's own case: the worker was killed between the effect and
    the record.  A NEW process walks what the dead one left, through the
    store's own readers, and the row is named by its action id."""
    import signal, subprocess, sys, textwrap
    db_path = tmp_path / "lease.db"
    action_id = str(uuid.uuid4())
    child = textwrap.dedent(
        f"""
        import os, signal, sys
        from lh_harness import effect_lease
        gate = effect_lease.LeaseGate(effect_lease.LeaseStore({str(db_path)!r}))
        gate.declare_caller("overseer1", family="overseer")
        gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=300.0)
        gate.check(caller="overseer1", family="overseer", observed_epoch=1, action_id={action_id!r})
        os.kill(os.getpid(), signal.SIGKILL)
        """
    )
    proc = subprocess.run([sys.executable, "-c", child], capture_output=True, timeout=120)
    assert proc.returncode == -signal.SIGKILL
    verdicts = _verdicts(effect_lease.LeaseStore(db_path), lambda row: True)
    assert verdicts == {action_id: Decision(HOLD, "live_unavailable")}


def test_the_walk_is_empty_on_a_decided_store_and_writes_nothing(tmp_path: Path) -> None:
    """Before and after: nothing else is loosened.  No outcome is written."""
    store = _store(tmp_path)
    walk = _walk()
    empty = walk.UndecidedPage((), True, None)
    assert walk.reconcile_undecided(store, repeatable_of=lambda row: True) == empty
    action_id = str(uuid.uuid4())
    _accept(store, action_id)
    assert walk.reconcile_undecided(store, repeatable_of=lambda row: False) == walk.UndecidedPage(
        (walk.UndecidedVerdict(action_id, Decision(HOLD, "unknown_non_idempotent")),), True, None)
    assert store.outcome_of(family="overseer", caller="overseer1", action_id=action_id) == "unknown"
    assert [r["outcome"] for r in store.undecided_actions()] == [None]
    store.record_outcome(family="overseer", caller="overseer1", action_id=action_id, outcome="done")
    assert walk.reconcile_undecided(store, repeatable_of=lambda row: True) == empty


def test_the_walk_keeps_the_list_order_and_the_row_identity(tmp_path: Path) -> None:
    """Oldest first, as part B lists; each verdict names its own row."""
    store = _store(tmp_path)
    ids = [str(uuid.uuid4()) for _ in range(3)]
    for i, action_id in enumerate(ids):
        store.record_action(family="overseer", caller="overseer1", action_id=action_id, now=100.0 + i,
                            receipt={"ok": True})
    walk = _walk()
    seen: list[str] = []
    verdicts = walk.reconcile_undecided(
        store, repeatable_of=lambda row: seen.append(row["action_id"]) or True)
    assert [v.action_id for v in verdicts] == ids == seen
    assert all(v.decision.status == HOLD for v in verdicts)
# ------------------------------------------- easybutt0n-177 part C, ORDER 5 --
# A page of undecided actions must not be readable as the whole list
# (review 8271919066: 500 of 501 rows come back with no sign that there are
# more).  The completeness answer is the STORE's, in ONE statement with the
# page; the walk uses it, so the two facts cannot disagree.


def _page(store, repeatable_of=lambda row: True, **kwargs):
    """The walk's answer WITH its completeness, as a caller must read it."""
    walk = _walk()
    return walk.reconcile_undecided(store, repeatable_of=repeatable_of, **kwargs)


def test_a_list_exactly_at_the_limit_is_whole_and_says_so(tmp_path: Path) -> None:
    """Exactly ``limit`` rows: the walk decides every one and answers that
    the list is whole.  This is the case a bare full page cannot tell from
    a cut one."""
    store = _store(tmp_path)
    ids = _rows(store, 4)
    result = _page(store, page_size=4)
    assert [v.action_id for v in result] == ids
    assert result.more is False and result.complete is True and result.next is None


def test_one_row_over_the_limit_is_a_cut_list_and_never_reads_as_whole(tmp_path: Path) -> None:
    """``limit + 1`` rows: the first page holds ``limit`` and the walk SAYS
    the list is cut.  A caller must be unable to read it as the whole."""
    store = _store(tmp_path)
    ids = _rows(store, 5)
    result = _page(store, page_size=4)
    assert [v.action_id for v in result] == ids[:4]
    assert result.more is True and result.complete is False and result.next is not None
    # The left-over row is still undecided and is found by the NEXT page.
    second = _page(store, page_size=4, after=result.next)
    assert [v.action_id for v in second] == ids[4:]
    assert second.complete is True and second.next is None
    assert store.outcome_of(family="overseer", caller="overseer1", action_id=ids[4]) == "unknown"


def test_a_cut_page_is_not_equal_to_the_list_of_its_rows(tmp_path: Path) -> None:
    """The fault of part B, closed at the TYPE: a page of 500 rows is not
    ``==`` to a list of those 500 verdicts, so no caller can compare a cut
    page into a whole one.  Nor is a cut page equal to a whole one holding
    the same rows: completeness is part of equality."""
    store = _store(tmp_path)
    walk = _walk()
    ids = _rows(store, 3)
    cut = _page(store, page_size=2)
    whole = _page(store, page_size=3)
    assert [v.action_id for v in cut] == ids[:2]
    assert list(cut) != [] and cut != [] and cut != list(cut)
    assert cut != whole                       # same first rows, other completeness
    assert whole == walk.UndecidedPage(tuple(whole), True, None)
    assert len(cut) == 2 and len(whole) == 3


def test_the_default_page_size_never_answers_whole_over_the_stores_cut(tmp_path: Path) -> None:
    """501 rows at the walk's default page size (the store's 500): the walk
    decides 500 and SAYS the list is cut.  The 501st is reached by ONE more
    page with the key the first page named - never by re-asking with a
    bigger number, which is not completeness proof."""
    store = _store(tmp_path)
    ids = _rows(store, 501)
    assert len(store.undecided_actions()) == 500            # the fault, on the base
    first = _page(store)
    assert len(first) == 500 and first.complete is False
    assert [v.action_id for v in first] == ids[:500]
    rest = _page(store, after=first.next)
    assert [v.action_id for v in rest] == ids[500:]
    assert rest.complete is True and rest.next is None


def test_a_row_that_arrives_between_two_pages_is_not_lost(tmp_path: Path) -> None:
    """Between page 1 and page 2 a new action is accepted.  Walked by
    KEYSET (after the last row of the page) it is found exactly once: no
    row is skipped and none is decided twice."""
    store = _store(tmp_path)
    ids = _rows(store, 4)                        # accepted_at 100, 101, 102, 103
    first = _page(store, page_size=2)
    assert first.more is True
    # arrives BETWEEN the pages.  Its own timestamp places it AFTER page 1's
    # last row (101.0) and BEFORE page 2's first (102.0), so it is a row the
    # key passes and the next page must find.
    late = str(uuid.uuid4())
    store.record_action(family="overseer", caller="overseer1", action_id=late, now=101.5,
                        receipt={"ok": True})
    second = _page(store, page_size=2, after=first.next)
    seen = [v.action_id for v in first] + [v.action_id for v in second]
    assert seen == [ids[0], ids[1], late, ids[2]]
    assert len(seen) == len(set(seen))            # decided once each
    assert second.complete is False               # ids[3] is still ahead
    third = _page(store, page_size=2, after=second.next)
    assert [v.action_id for v in third] == [ids[3]] and third.complete is True


def test_a_row_that_arrives_behind_the_key_is_not_counted_as_more(tmp_path: Path) -> None:
    """A row accepted between two pages with a timestamp BEFORE the key
    sorts behind it: the next page does not repeat it and does not report
    it as more.  It stays undecided and is found by a walk that starts
    over - which is why a whole list is ``complete``, never ``immutable``."""
    store = _store(tmp_path)
    ids = _rows(store, 3)                         # 100, 101, 102
    first = _page(store, page_size=2)
    early = str(uuid.uuid4())
    store.record_action(family="overseer", caller="overseer1", action_id=early, now=1.0,
                        receipt={"ok": True})
    second = _page(store, page_size=2, after=first.next)
    assert [v.action_id for v in second] == [ids[2]]
    assert second.complete is True and second.next is None
    assert store.outcome_of(family="overseer", caller="overseer1", action_id=early) == "unknown"
    assert len(_page(store)) == 4 and _page(store).complete is True


def test_equal_accepted_at_at_the_edge_of_a_page_cuts_on_a_total_order(tmp_path: Path) -> None:
    """Many rows with ONE accepted_at, more than a page: the cut lands
    inside the tie.  The store's order ends on the primary key, so the key
    of the last row names exactly one row and the next page starts at its
    neighbour - nothing skipped, nothing twice."""
    store = _store(tmp_path)
    ids = sorted(str(uuid.uuid4()) for _ in range(6))
    for action_id in reversed(ids):                 # inserted in reverse, one timestamp
        store.record_action(family="overseer", caller="overseer1", action_id=action_id, now=7.0,
                            receipt={"ok": True})
    seen: list[str] = []
    after = None
    for _ in range(4):                              # a FIXED cap, never an open loop
        result = _page(store, page_size=2, after=after)
        assert len(result) == 2                     # a full page is exactly the page size
        seen += [v.action_id for v in result]
        assert result.complete == (len(seen) == 6)   # whole exactly when nothing is left
        after = result.next
        if result.complete:
            break
    assert seen == ids                               # every row once, in order
    assert len(seen) == len(set(seen)) == 6


def test_a_bad_page_size_or_key_decides_nothing(tmp_path: Path) -> None:
    """The store is the one authority on what a page may be; its refusals
    reach the caller through the walk BEFORE any verdict is made, so no
    decision is ever taken on a badly asked page."""
    store = _store(tmp_path)
    _rows(store, 2)
    for bad in (0, -1, True, 2.0, "2", 5001):
        with pytest.raises(ValueError):
            _page(store, page_size=bad)
    for bad in ((), (1.0, "overseer", "overseer1"), ("1.0", "overseer", "overseer1", "x"),
                [1.0, "overseer", "overseer1", "x"]):
        with pytest.raises(ValueError):
            _page(store, after=bad)
    # nothing was written by any refused ask
    assert [r["outcome"] for r in store.undecided_actions()] == [None, None]
