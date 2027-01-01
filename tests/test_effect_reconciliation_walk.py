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
