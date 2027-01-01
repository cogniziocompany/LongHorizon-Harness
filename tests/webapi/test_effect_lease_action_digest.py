"""An accepted action is bound to the digest of its arguments (T5.3, part A).

Cases a-i pin the T5.3 part-A contract on ``effect_lease``:

* case a pins the four defects measured on main (D1-D4) of
  ``record_action``;
* cases b and c pin the argument-digest replay / conflict contract;
* case d pins 16-way concurrency on one action id;
* case e pins every refused value of point 5 of the build, as
  arguments and as a receipt, with no marker in the error chain and no
  database change;
* case f pins the depth bound (64 allowed, 65 refused), the flat long
  list, and six distinct digests for None/False/0/""/[]/{};
* cases g and h pin the old-schema upgrade and a second store on the
  same path;
* case i pins the gate's ``arguments`` keyword.

On the base commit, ``record_action`` has no ``arguments`` keyword and
``effect_lease`` exposes neither ``ActionConflict`` nor
``UnreadableArguments``; the round-1 raw output preserved in scratch is
the red-before evidence.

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


def _content(path: Path) -> tuple[Any, ...]:
    """The logical content of a store file, read-only: the schema,
    ``sqlite_master`` ordered by name, ``PRAGMA user_version`` and every
    row of every table, ordered -- never the raw bytes."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        master = tuple(sorted(conn.execute(
            "SELECT type, name, sql FROM sqlite_master")))
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        rows = {t: tuple(sorted((tuple(r) for r in conn.execute(
            f'SELECT * FROM "{t}"')), key=repr)) for t in tables}
    finally:
        conn.close()
    return master, version, tuple(sorted(rows.items()))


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
# nor anywhere in the whole error chain; and the refusal writes nothing to
# the database: the store's CONTENT is unchanged, and no row exists.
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
    before = _content(Path(store.path))

    value = make()
    # As arguments, through the public entry point.
    _assert_refused(effect_lease.argument_digest, value, marker)
    # As a receipt, through the shared walk/check that record_action runs
    # before the store is opened.
    _assert_refused(effect_lease._check_receipt, value, marker)

    assert _content(Path(store.path)) == before
    with sqlite3.connect(Path(store.path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM lease_action").fetchone()[0] == 0


def test_e_content_comparison_notices_a_written_row(tmp_path: Path) -> None:
    """The content comparison must SEE a write and must NOT see one
    where there is none: a written row differs, other bytes do not."""
    path = Path(_store(tmp_path).path)
    before = _content(path)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO lease_action (family, caller, action_id, accepted_at, "
            "receipt_json) VALUES (?, ?, ?, ?, ?)",
            (FAMILY, CALLER, _action_id(), 100.0, json.dumps(_receipt(1), sort_keys=True)))
        conn.commit()
    after = _content(path)
    assert after != before, "a written row must be noticed"
    # The change counter alone differs: the bytes are not the identity.
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    raw = bytearray(path.read_bytes())
    raw[24:28] = (int.from_bytes(raw[24:28], "big") + 1).to_bytes(4, "big")
    skewed = Path(tmp_path / "skewed.db")
    skewed.write_bytes(bytes(raw))
    assert skewed.read_bytes() != path.read_bytes(), "the bytes differ"
    assert _content(skewed) == after, "other bytes, same content: equal"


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


# ============================================================== case d --
# 16 threads on one action id: same arguments replay cleanly; different
# arguments leave exactly one receipt and fifteen conflicts.


def _record(store: effect_lease.LeaseStore, aid: str, receipt: dict[str, object],
            arguments: dict[str, object] | None) -> dict[str, object]:
    return store.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=receipt, arguments=arguments, now=100.0,
    )


def test_d_16_threads_same_arguments_no_exception_one_row(tmp_path: Path) -> None:
    """12 trials of 16 threads, ONE action_id, the SAME arguments, all
    starting at once behind a barrier: no exception of any kind, exactly
    one row, and every answer the same (the stored) receipt."""
    store = _store(tmp_path)
    for trial in range(12):
        aid = _action_id()
        args = {"trial": trial}
        receipts = [_receipt(trial * 16 + i) for i in range(16)]
        results = _concurrent([
            (lambda r=r, a=args: _record(store, aid, r, a))
            for r in receipts
        ])
        for res in results:
            assert not isinstance(res, BaseException), f"trial {trial}: {res!r}"
        # Every answer is the SAME receipt: whichever thread won the
        # insert, its receipt is what all sixteen calls returned.
        answers = [json.dumps(r, sort_keys=True) for r in results]
        submitted = {json.dumps(r, sort_keys=True) for r in receipts}
        assert len(set(answers)) == 1, f"trial {trial}: answers diverged"
        assert set(answers) <= submitted, f"trial {trial}: answer is no submitted receipt"
        assert _count(store, aid) == 1


def test_d_16_threads_different_arguments_one_receipt_fifteen_conflicts(
    tmp_path: Path,
) -> None:
    """16 threads, ONE action_id, DIFFERENT arguments per thread: exactly
    one thread inserts and gets its own receipt back, the other fifteen
    get ``ActionConflict`` (never a raw sqlite error), and there is one
    row holding exactly that one receipt."""
    store = _store(tmp_path)
    aid = _action_id()
    receipts = [_receipt(i) for i in range(16)]
    args = [{"slot": i} for i in range(16)]
    results = _concurrent([
        (lambda r=r, a=a: _record(store, aid, r, a))
        for r, a in zip(receipts, args)
    ])
    ok = [r for r in results if not isinstance(r, BaseException)]
    conflicts = [r for r in results if isinstance(r, effect_lease.ActionConflict)]
    other = [r for r in results if r not in ok and not isinstance(r, effect_lease.ActionConflict)]
    assert not other, f"unexpected exceptions: {other!r}"
    assert len(ok) == 1 and len(conflicts) == 15
    row = _row(store, FAMILY, CALLER, aid)
    assert row is not None
    assert json.loads(row[4]) == ok[0]
    winner = results.index(ok[0])
    assert row[8] == effect_lease.argument_digest(args[winner])
    assert _count(store, aid) == 1


# ============================================================== case g --
# A store file created before the arg_digest column: it opens, the old
# row keeps its receipt and NULL, and points 15/16 hold on it.


def _legacy_store(tmp_path: Path) -> effect_lease.LeaseStore:
    """Create a store file WITHOUT the arg_digest column (the old schema)
    and hand back a store opened on it; the constructor's upgrade then
    adds the column, exactly as _upgrade_schema does for real old files."""
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE lease_action ("
            "family TEXT NOT NULL, caller TEXT NOT NULL, action_id TEXT NOT NULL, "
            "accepted_at REAL NOT NULL, receipt_json TEXT NOT NULL, "
            "outcome TEXT, finished_at REAL, outcome_reason TEXT, "
            "PRIMARY KEY (family, caller, action_id))"
        )
        conn.commit()
    finally:
        conn.close()
    return effect_lease.LeaseStore(path)


def _columns(store: effect_lease.LeaseStore) -> list[str]:
    with sqlite3.connect(Path(store.path)) as conn:
        return [r[1] for r in conn.execute("PRAGMA table_info(lease_action)")]


def test_g_old_file_opens_and_old_row_keeps_receipt_and_null(
    tmp_path: Path,
) -> None:
    store = _legacy_store(tmp_path)
    # The upgrade ran: the column exists now.
    assert "arg_digest" in _columns(store)
    # A row recorded by the OLD code: receipt intact, arg_digest NULL.
    aid = _action_id()
    with sqlite3.connect(Path(store.path)) as conn:
        conn.execute(
            "INSERT INTO lease_action "
            "(family, caller, action_id, accepted_at, receipt_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (FAMILY, CALLER, aid, 100.0, json.dumps(_receipt(7), sort_keys=True)),
        )
        conn.commit()
    row = _row(store, FAMILY, CALLER, aid)
    assert row is not None
    assert json.loads(row[4]) == _receipt(7)
    assert row[8] is None  # arg_digest: NULL on an old row
    # Point 15: arguments=None returns the STORED receipt of the old row.
    back = store.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=_receipt(99), now=200.0,
    )
    assert back == _receipt(7)
    # Point 15: ANY other arguments raise ActionConflict ...
    with pytest.raises(effect_lease.ActionConflict):
        store.record_action(
            family=FAMILY, caller=CALLER, action_id=aid,
            receipt=_receipt(99), arguments={"x": 1}, now=300.0,
        )
    # ... and the old row is NEVER filled in afterwards.
    row_after = _row(store, FAMILY, CALLER, aid)
    assert row_after == row
    assert row_after[8] is None  # still NULL: never backfilled


def test_g_old_row_with_unreadable_stored_receipt(tmp_path: Path) -> None:
    """Point 16 on an old (NULL digest) row: a stored receipt that does
    not parse to a JSON mapping raises LeaseError reason
    unreadable_receipt code 409 even for arguments=None; the caller's
    receipt is never returned in its place."""
    store = _legacy_store(tmp_path)
    aid = _action_id()
    with sqlite3.connect(Path(store.path)) as conn:
        conn.execute(
            "INSERT INTO lease_action "
            "(family, caller, action_id, accepted_at, receipt_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (FAMILY, CALLER, aid, 100.0, "[1, 2, not a mapping"),
        )
        conn.commit()
    with pytest.raises(effect_lease.LeaseError) as excinfo:
        store.record_action(
            family=FAMILY, caller=CALLER, action_id=aid,
            receipt={"ok": True, "seq": 99}, now=200.0,
        )
    assert excinfo.value.reason == "unreadable_receipt"
    assert excinfo.value.code == 409


# ============================================================== case h --
# A second LeaseStore on the same path sees the same rows.


def test_h_second_store_on_same_path_replay_and_conflict(tmp_path: Path) -> None:
    first = _store(tmp_path)
    aid = _action_id()
    args = {"who": "first"}
    stored = first.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=_receipt(1), arguments=args, now=100.0,
    )
    second = effect_lease.LeaseStore(first.path)
    # Same arguments: the second store returns the stored receipt.
    replay = second.record_action(
        family=FAMILY, caller=CALLER, action_id=aid,
        receipt=_receipt(2), arguments=args, now=200.0,
    )
    assert replay == stored
    # Other arguments: the second store conflicts, nothing is written.
    with pytest.raises(effect_lease.ActionConflict):
        second.record_action(
            family=FAMILY, caller=CALLER, action_id=aid,
            receipt=_receipt(3), arguments={"who": "second"}, now=300.0,
        )
    assert _count(second, aid) == 1
    row = _row(second, FAMILY, CALLER, aid)
    assert row is not None
    assert json.loads(row[4]) == stored


# ============================================================== case i --
# The gate's arguments keyword: replay and conflict with arguments, as
# today without them.


def _gate(tmp_path: Path, **kwargs: Any) -> effect_lease.LeaseGate:
    return effect_lease.LeaseGate(_store(tmp_path), **kwargs)


def test_i_gate_check_with_arguments_replay_and_conflict(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    aid = _action_id()
    args = {"effect": "one"}
    first = gate.check(
        caller="overseer1", family="overseer", observed_epoch=1,
        action_id=aid, arguments=args,
    )
    assert first.accept is True
    assert first.receipt is not None
    # Same action_id, same arguments: the gate replays and returns the
    # STORED receipt, not a freshly minted one.
    replay = gate.check(
        caller="overseer1", family="overseer", observed_epoch=1,
        action_id=aid, arguments=args,
    )
    assert replay.accept is True
    assert replay.receipt == first.receipt
    # Same action_id, different arguments: ActionConflict, nothing else
    # in the gate changes.
    with pytest.raises(effect_lease.ActionConflict):
        gate.check(
            caller="overseer1", family="overseer", observed_epoch=1,
            action_id=aid, arguments={"effect": "other"},
        )
    # And a second action id with the same arguments records fine.
    other = gate.check(
        caller="overseer1", family="overseer", observed_epoch=1,
        action_id=_action_id(), arguments=args,
    )
    assert other.accept is True
    assert other.receipt is not None


def test_i_gate_check_without_arguments_behaves_as_today(tmp_path: Path) -> None:
    """Callers that pass nothing behave as today: the row gets the digest
    of null and a replay without arguments returns the stored receipt."""
    gate = _gate(tmp_path)
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    aid = _action_id()
    first = gate.check(
        caller="overseer1", family="overseer", observed_epoch=1, action_id=aid,
    )
    assert first.accept is True
    assert first.receipt is not None
    row = _row(gate.store, FAMILY, "overseer1", aid)
    assert row is not None
    assert row[8] == effect_lease.argument_digest(None)
    replay = gate.check(
        caller="overseer1", family="overseer", observed_epoch=1, action_id=aid,
    )
    assert replay.accept is True
    assert replay.receipt == first.receipt
    # A different digest still conflicts through the gate.
    with pytest.raises(effect_lease.ActionConflict):
        gate.check(
            caller="overseer1", family="overseer", observed_epoch=1,
            action_id=aid, arguments={"new": 1},
        )


# ============================================================== case e2 --
# easybutt0n-529: the refusal is pinned on record_action ITSELF.  Case e
# calls the two helpers; this case goes through the public method, so a
# record_action that opens the store and writes BEFORE it checks the
# arguments turns red here while case e stays green.


@pytest.mark.parametrize("name", sorted(_REFUSED_CASES))
def test_e2_record_action_refuses_arguments_and_writes_nothing(tmp_path: Path, name: str) -> None:
    marker, make = _REFUSED_CASES[name]
    store = _store(tmp_path)
    before = _content(Path(store.path))
    action_id = _action_id()
    with pytest.raises(effect_lease.UnreadableArguments) as info:
        store.record_action(family=FAMILY, caller=CALLER, action_id=action_id,
                            receipt=_receipt(1), arguments=make())
    assert info.value.reason == "unreadable_arguments"
    assert info.value.code == 400
    assert marker not in str(info.value)
    assert _content(Path(store.path)) == before
    assert _row(store, FAMILY, CALLER, action_id) is None


@pytest.mark.parametrize("name", sorted(_REFUSED_CASES))
def test_e2_record_action_refuses_a_receipt_and_writes_nothing(tmp_path: Path, name: str) -> None:
    marker, make = _REFUSED_CASES[name]
    store = _store(tmp_path)
    before = _content(Path(store.path))
    action_id = _action_id()
    with pytest.raises(effect_lease.UnreadableArguments) as info:
        store.record_action(family=FAMILY, caller=CALLER, action_id=action_id,
                            receipt=make(), arguments=None)
    assert info.value.reason == "unreadable_arguments"
    assert marker not in str(info.value)
    assert _content(Path(store.path)) == before
    assert _row(store, FAMILY, CALLER, action_id) is None


def test_e2_record_action_still_records_a_good_call(tmp_path: Path) -> None:
    """CONTROL: the same method, called well, writes the row.  Without this
    the two tests above would pass on a record_action that refuses
    everything."""
    store = _store(tmp_path)
    action_id = _action_id()
    out = store.record_action(family=FAMILY, caller=CALLER, action_id=action_id,
                              receipt=_receipt(7), arguments={"a": 1})
    assert out == _receipt(7)
    assert _row(store, FAMILY, CALLER, action_id) is not None
