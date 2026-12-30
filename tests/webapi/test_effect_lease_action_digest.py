"""An accepted action is bound to the digest of its arguments (T5.3, part A).

Round-1 slice: cases a-c.  These are RED on the exact base commit and
green once points 1-19 land in ``src/lh_harness/effect_lease.py``:

* case a pins the four defects measured on main (D1-D4) of
  ``record_action``;
* cases b and c pin the argument-digest replay / conflict contract.

On the base, ``record_action`` has no ``arguments`` keyword and
``effect_lease`` exposes neither ``ActionConflict`` nor
``UnreadableArguments``; every test below fails for that reason (plus
the defect-specific failures), which is the preserved red output.

The lease layer stays OFF throughout; no wire layer or caller is
exercised here.  Only ``tmp_path`` and this module's own helpers are
used.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest

from lh_harness import effect_lease


FAMILY = "overseer"
CALLER = "overseer1"


# ----------------------------------------------------------------- helpers --


def _store(tmp_path: Path) -> effect_lease.LeaseStore:
    return effect_lease.LeaseStore(tmp_path / "lease.db")


def _action_id() -> str:
    return str(uuid.uuid4())


def _receipt(seq: int) -> dict[str, object]:
    return {"ok": True, "seq": seq}


def _row(
    store: effect_lease.LeaseStore, family: str, caller: str, action_id: str
) -> tuple[Any, ...] | None:
    """The full ``lease_action`` row (or None) for the action id."""
    with sqlite3.connect(store.path) as conn:
        row = conn.execute(
            "SELECT * FROM lease_action "
            "WHERE family = ? AND caller = ? AND action_id = ?",
            (family, caller, action_id),
        ).fetchone()
    return tuple(row) if row is not None else None


def _count(store: effect_lease.LeaseStore, action_id: str) -> int:
    with sqlite3.connect(store.path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM lease_action WHERE action_id = ?",
            (action_id,),
        ).fetchone()[0]


def _concurrent(callables: list[Any]) -> list[Any]:
    """Run ``callables`` in parallel threads behind a barrier, in
    submission order.  Exceptions are recorded as the result for that
    thread (NOT raised) so a test can inspect the mix.
    """
    results: list[Any] = [None] * len(callables)
    barrier = threading.Barrier(len(callables))

    def _runner(idx: int, fn: Any) -> None:
        try:
            barrier.wait(timeout=10)
            results[idx] = fn()
        except BaseException as exc:  # noqa: BLE001 - captured as-is
            results[idx] = exc

    threads = [threading.Thread(target=_runner, args=(i, fn)) for i, fn in enumerate(callables)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


# ============================================================== case a --
# The four defects on main, each red on the exact base.


def test_a1_d1_same_action_id_different_arguments(tmp_path: Path) -> None:
    """D1: the base returns the first receipt when the arguments differ, so
    a second, different effect is believed done.  The contract: a
    different argument digest for the same action_id raises
    ``ActionConflict``; nothing is written.
    """
    store = _store(tmp_path)
    aid = _action_id()
    store.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=_receipt(1), arguments={"effect": 1}, now=100.0,
    )
    with pytest.raises(effect_lease.ActionConflict):
        store.record_action(
            family=FAMILY, caller=CALLER, action_id=aid,
            receipt=_receipt(2), arguments={"effect": 2}, now=200.0,
        )


def test_a2_d2_concurrent_duplicates_no_raw_integrity_error(tmp_path: Path) -> None:
    """D2: concurrent duplicates of one action id raise a raw
    ``sqlite3.IntegrityError`` in some trials (the base opens no
    transaction).  The contract: one row, no exception, every answer the
    same stored receipt.
    """
    store = _store(tmp_path)
    for burst in range(4):
        aid = _action_id()
        receipts = [_receipt(burst * 16 + i) for i in range(16)]
        results = _concurrent([
            (lambda r=r: store.record_action(
                family=FAMILY, caller=CALLER, action_id=aid,
                receipt=r, now=100.0 + burst,
            ))
            for r in receipts
        ])
        for res in results:
            assert not isinstance(res, sqlite3.IntegrityError), (
                f"raw IntegrityError leaked to a caller: {res!r}"
            )
        ok = [r for r in results if not isinstance(r, BaseException)]
        assert len(ok) == 16, f"{len(ok)}/16 answers returned"
        assert len({json.dumps(r, sort_keys=True) for r in ok}) == 1
        assert _count(store, aid) == 1


def test_a3_d3_unparseable_stored_receipt_never_returns_callers(tmp_path: Path) -> None:
    """D3: a stored receipt that does not parse makes the base's
    ``record_action`` return the CALLER's receipt, hiding a broken row.
    The contract: ``LeaseError`` with reason ``unreadable_receipt``, code
    409; the caller's receipt is never returned in its place.
    """
    store = _store(tmp_path)
    aid = _action_id()
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "INSERT INTO lease_action "
            "(family, caller, action_id, accepted_at, receipt_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (FAMILY, CALLER, aid, 100.0, "{definitely not json"),
        )
        conn.commit()
    caller_receipt = {"ok": True, "seq": 99}
    with pytest.raises(effect_lease.LeaseError) as excinfo:
        store.record_action(
            family=FAMILY, caller=CALLER, action_id=aid,
            receipt=caller_receipt, now=200.0,
        )
    assert excinfo.value.reason == "unreadable_receipt"
    assert excinfo.value.code == 409


def test_a4_d4_receipt_that_is_no_json_document(tmp_path: Path) -> None:
    """D4: a receipt that is no JSON document, e.g. ``{"a": object()}``,
    raises a raw ``TypeError`` on the base.  The contract:
    ``UnreadableArguments`` (reason ``unreadable_arguments``, code 400),
    refused before the store is opened.
    """
    store = _store(tmp_path)
    with pytest.raises(effect_lease.UnreadableArguments) as excinfo:
        store.record_action(
            family=FAMILY, caller=CALLER, action_id=_action_id(),
            receipt={"a": object()}, now=100.0,
        )
    assert excinfo.value.reason == "unreadable_arguments"
    assert excinfo.value.code == 400


# ============================================================== case b --
# Same arguments replay; any change conflicts and leaves the row alone.


def test_b_same_arguments_twice_first_receipt_one_row(tmp_path: Path) -> None:
    store = _store(tmp_path)
    aid = _action_id()
    args = {"flag": True, "items": [1, 2], "level": {"two": {"three": 7}}}
    first = store.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=_receipt(1), arguments=args, now=100.0,
    )
    # A different receipt object, same arguments: the STORED receipt comes
    # back, and there is still exactly one row.
    second = store.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=_receipt(2), arguments=args, now=200.0,
    )
    assert second == first
    assert _count(store, aid) == 1


@pytest.mark.parametrize(
    "mutation",
    ["value_changed", "key_added", "key_removed", "three_levels_deep"],
)
def test_b_changed_arguments_conflict_and_leave_the_row(
    tmp_path: Path, mutation: str
) -> None:
    store = _store(tmp_path)
    aid = _action_id()
    base = {"flag": True, "keep": "yes", "drop": "me", "level": {"two": {"three": 7}}}
    store.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=_receipt(1), arguments=base, now=100.0,
    )
    before = _row(store, FAMILY, CALLER, aid)
    assert before is not None
    if mutation == "value_changed":
        other = dict(base, flag=False)
    elif mutation == "key_added":
        other = dict(base, added=1)
    elif mutation == "key_removed":
        other = {k: v for k, v in base.items() if k != "drop"}
    else:  # three_levels_deep: level.two.three 7 -> 8
        other = {"flag": True, "keep": "yes", "drop": "me",
                 "level": {"two": {"three": 8}}}
    with pytest.raises(effect_lease.ActionConflict):
        store.record_action(
            family=FAMILY, caller=CALLER, action_id=aid,
            receipt=_receipt(2), arguments=other, now=200.0,
        )
    # Nothing was written: the row is byte-for-byte the original row.
    assert _row(store, FAMILY, CALLER, aid) == before
    assert _count(store, aid) == 1


# ============================================================== case c --
# 1 / 1.0 / True are three digests; key order and list-vs-tuple are not.


@pytest.mark.parametrize(
    "first_args, second_args",
    [
        ({"n": 1}, {"n": 1.0}),
        ({"n": 1}, {"n": True}),
        ({"n": 1.0}, {"n": True}),
    ],
)
def test_c_number_and_bool_types_conflict_pairwise(
    tmp_path: Path, first_args: dict[str, object], second_args: dict[str, object]
) -> None:
    store = _store(tmp_path)
    aid = _action_id()
    store.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=_receipt(1), arguments=first_args, now=100.0,
    )
    with pytest.raises(effect_lease.ActionConflict):
        store.record_action(
            family=FAMILY, caller=CALLER, action_id=aid,
            receipt=_receipt(2), arguments=second_args, now=200.0,
        )


def test_c_key_order_does_not_change_the_digest(tmp_path: Path) -> None:
    store = _store(tmp_path)
    aid = _action_id()
    first = store.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=_receipt(1), arguments={"b": 2, "a": 1}, now=100.0,
    )
    second = store.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=_receipt(2), arguments={"a": 1, "b": 2}, now=200.0,
    )
    assert second == first
    assert _count(store, aid) == 1


def test_c_tuple_and_list_share_one_digest(tmp_path: Path) -> None:
    store = _store(tmp_path)
    aid = _action_id()
    first = store.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=_receipt(1), arguments={"items": [1, 2, 3]}, now=100.0,
    )
    second = store.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=_receipt(2), arguments={"items": (1, 2, 3)}, now=200.0,
    )
    assert second == first
    assert _count(store, aid) == 1
