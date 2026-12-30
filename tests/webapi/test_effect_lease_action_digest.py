"""An accepted action is bound to the digest of its arguments (T5.3, part A).

Round-1 slice: cases a-c.  These are RED on the exact base commit and
green once points 1-19 land in ``src/lh_harness/effect_lease.py``:

* case a pins the four defects measured on main (D1-D4) of
  ``record_action``;
* cases b and c pin the argument-digest replay / conflict contract;
* case e pins every refused value of point 5 of the build, as
  arguments and as a receipt, with no marker in the error chain and no
  database change;
* case f pins the depth bound (64 allowed, 65 refused), the flat long
  list, and six distinct digests for None/False/0/""/[]/{}.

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
import math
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


# ============================================================== case e --
# Every value the point-5 walk refuses, exercised both as arguments (via
# ``argument_digest``) and as a receipt (via the shared walk/check
# ``_check_receipt`` that ``record_action`` runs BEFORE the store is
# opened).  Each refusal must raise ``UnreadableArguments`` (reason
# unreadable_arguments, code 400); the marker text appears neither in str
# nor anywhere in the whole error chain; and the refusal writes nothing
# to the database: the store still holds no row at all, because the
# refusal happens before the store is opened and a write would have left
# a row behind.  (A byte-for-byte pin of the file is deliberately NOT
# used: SQLite checkpoints the WAL into the main file on its own
# schedule, changing the layout without any write, which would make such
# a pin flaky; "no row was written" is the precise statement.)
# Where a value can carry a payload, the marker rides inside the value;
# where it cannot (a lock, a generator, NaN, ...) the case name is the
# marker, which proves no repr of the value is echoed either.


def _nested(depth: int, leaf: str = "L") -> dict[str, object]:
    """``depth`` nested mappings; the outermost mapping is depth 1."""
    value: object = {"leaf": leaf}
    for _ in range(depth - 1):
        value = {"next": value}
    return value  # type: ignore[return-value]


def _raising_mapping() -> dict[str, object]:
    class _RM(dict):
        def items(self):  # type: ignore[no-untyped-def]
            raise KeyError("E_RAISE")

    m: dict[str, object] = _RM()
    m["k"] = 1
    return m


def _cycle() -> dict[str, object]:
    holder: dict[str, object] = {}
    holder["E_CYCLE"] = holder
    return holder


def _spent_iterator() -> Any:
    it = iter([1])
    next(it)
    return it


# name -> (marker, factory).  The marker is embedded in the value when the
# value can hold a string payload; otherwise it is the case name.
_REFUSED_CASES: dict[str, tuple[str, Any]] = {
    "lock": ("E_LOCK", threading.Lock),
    "generator": ("E_GENERATOR", lambda: (x for x in [1])),
    "spent-iterator": ("E_SPENT", _spent_iterator),
    "set": ("E_SET", lambda: {"E_SET"}),
    "bytes": ("E_BYTES", lambda: b"E_BYTES"),
    "cycle": ("E_CYCLE", _cycle),
    "depth-65": ("E_DEEP", lambda: _nested(65, leaf="E_DEEP")),
    "non-str-key": ("E_KEY", lambda: {1: "E_KEY"}),
    "nan": ("E_NAN", lambda: float("nan")),
    "infinity": ("E_INFINITY", lambda: float("inf")),
    "raising-mapping": ("E_RAISE", _raising_mapping),
    "lone-surrogate": ("E_SURR", lambda: "E_SURR-\ud800"),
}


def _error_chain(exc: BaseException) -> list[BaseException]:
    """The exception plus everything reachable through __cause__ and
    __context__, without revisiting."""
    seen: set[int] = set()
    chain: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.__cause__ or cur.__context__
    return chain


def _assert_refused(fn: Any, value: Any, marker: str) -> None:
    try:
        fn(value)
    except effect_lease.UnreadableArguments as exc:
        assert exc.reason == "unreadable_arguments"
        assert exc.code == 400
        # The message names no value and nothing of the caller rides
        # along: the marker appears neither in str nor in the whole chain,
        # and no __cause__/__context__ may be set at all.
        assert exc.__cause__ is None
        assert exc.__context__ is None
        for member in _error_chain(exc):
            assert marker not in str(member)
    else:
        pytest.fail(f"{fn.__name__} accepted a refused value")


@pytest.mark.parametrize("name", sorted(_REFUSED_CASES))
def test_e_refused_value(tmp_path: Path, name: str) -> None:
    marker, make = _REFUSED_CASES[name]
    store = _store(tmp_path)

    value = make()
    # As arguments, through the public entry point.
    _assert_refused(effect_lease.argument_digest, value, marker)
    # As a receipt, through the shared walk/check that record_action runs
    # before the store is opened.
    _assert_refused(effect_lease._check_receipt, value, marker)

    # The refusal precedes the store being opened, so no write happened:
    # the store still holds no row at all.
    with sqlite3.connect(Path(store.path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM lease_action").fetchone()[0] == 0


# ============================================================== case f --
# The depth bound, the flat long list, and six distinct scalar digests.


def test_f_depth_64_allowed_65_refused() -> None:
    assert len(effect_lease.argument_digest(_nested(64))) == 64
    with pytest.raises(effect_lease.UnreadableArguments):
        effect_lease.argument_digest(_nested(65))


def test_f_flat_long_list_allowed() -> None:
    assert len(effect_lease.argument_digest(list(range(100000)))) == 64


def test_f_six_scalars_six_digests() -> None:
    values = [None, False, 0, "", [], {}]
    digests = [effect_lease.argument_digest(v) for v in values]
    assert len(set(digests)) == 6
    assert all(len(d) == 64 and d == d.lower() for d in digests)
    # 1 / 1.0 / True stay three different digests, too (point 4).
    trio = [effect_lease.argument_digest(v) for v in (1, 1.0, True)]
    assert len(set(trio)) == 3


def test_f_finite_floats_allowed_non_finite_refused() -> None:
    assert len(effect_lease.argument_digest(1.5)) == 64
    for bad in (float("nan"), float("inf"), float("-inf")):
        assert math.isnan(bad) or math.isinf(bad)
        with pytest.raises(effect_lease.UnreadableArguments):
            effect_lease.argument_digest(bad)
