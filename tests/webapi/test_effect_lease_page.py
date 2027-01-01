"""The lease store's undecided PAGE: a list that says whether it was cut (easybutt0n-177, T5.4-C1).

``undecided_actions`` (part B) answers a plain list, so a caller that gets
exactly ``limit`` rows cannot tell a whole list from a cut one (review
8271919066: 500 of 501).  ``undecided_page`` answers the same rows AND
whether more exist, read in ONE statement with them.

A real ``LeaseStore`` on a temporary file, as in ``tests/webapi/test_effect_lease.py``.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from lh_harness import effect_lease


def _store(tmp_path: Path) -> effect_lease.LeaseStore:
    return effect_lease.LeaseStore(tmp_path / "lease.db")


def _rows(store: effect_lease.LeaseStore, count: int, *, now: float = 100.0) -> list[str]:
    """``count`` accepted actions, one after another in time."""
    ids = [str(uuid.uuid4()) for _ in range(count)]
    for i, action_id in enumerate(ids):
        store.record_action(family="overseer", caller="overseer1", action_id=action_id,
                            now=now + i, receipt={"ok": True})
    return ids


def _ids(page: dict[str, object]) -> list[str]:
    return [r["action_id"] for r in page["rows"]]


def test_a_page_says_whether_more_rows_exist(tmp_path: Path) -> None:
    """One page and its completeness, from one read.  ``next`` is the key
    of the page's last row: where the next page starts."""
    store = _store(tmp_path)
    assert store.undecided_page() == {"rows": [], "more": False, "next": None}
    ids = _rows(store, 3)
    page = store.undecided_page(limit=2)
    assert _ids(page) == ids[:2]
    assert page["more"] is True
    assert page["next"] == (page["rows"][-1]["accepted_at"], "overseer", "overseer1", ids[1])
    assert page["rows"][0] == {"family": "overseer", "caller": "overseer1", "action_id": ids[0],
                               "accepted_at": 100.0, "outcome": None, "repeatable": True}
    last = store.undecided_page(limit=2, after=page["next"])
    assert _ids(last) == ids[2:]
    assert last["more"] is False and last["next"] is None


def test_a_list_exactly_at_the_limit_is_whole(tmp_path: Path) -> None:
    """The case a plain list cannot answer: exactly ``limit`` rows and NO
    more.  ``more`` is False, so a full page is not mistaken for a cut."""
    store = _store(tmp_path)
    ids = _rows(store, 4)
    page = store.undecided_page(limit=4)
    assert _ids(page) == ids and page["more"] is False and page["next"] is None


def test_more_is_right_at_the_largest_limit(tmp_path: Path) -> None:
    """``limit + 1`` is asked INTERNALLY, so ``more`` is right at the
    store's largest limit.  A reader asking for one more itself would be
    refused there: 5001 is over ``_UNDECIDED_LIMIT_MAX``."""
    store = _store(tmp_path)
    _rows(store, 5001)
    assert effect_lease._UNDECIDED_LIMIT_MAX == 5000
    with pytest.raises(ValueError):
        store.undecided_page(limit=5001)
    page = store.undecided_page(limit=5000)
    assert len(page["rows"]) == 5000 and page["more"] is True
    rest = store.undecided_page(limit=5000, after=page["next"])
    assert len(rest["rows"]) == 1 and rest["more"] is False


def test_a_row_between_two_pages_is_found_once_by_keyset(tmp_path: Path) -> None:
    """The order ends on the primary key, so ``after`` names exactly one
    row.  A row accepted between two pages, with a timestamp between them,
    is on the next page exactly once: none skipped, none twice."""
    store = _store(tmp_path)
    ids = _rows(store, 4)                       # 100, 101, 102, 103
    first = store.undecided_page(limit=2)
    late = str(uuid.uuid4())
    store.record_action(family="overseer", caller="overseer1", action_id=late, now=101.5,
                        receipt={"ok": True})
    second = store.undecided_page(limit=2, after=first["next"])
    assert _ids(first) + _ids(second) == [ids[0], ids[1], late, ids[2]]
    third = store.undecided_page(limit=2, after=second["next"])
    assert _ids(third) == [ids[3]] and third["more"] is False


def test_equal_accepted_at_at_the_edge_cuts_on_a_total_order(tmp_path: Path) -> None:
    """Many rows with ONE accepted_at, a page size that divides no tie: the
    cut lands inside the tie, and the walk over every page equals the
    store's own one-shot ordered list, each row once."""
    store = _store(tmp_path)
    ids = sorted(str(uuid.uuid4()) for _ in range(6))
    for action_id in reversed(ids):
        store.record_action(family="overseer", caller="overseer1", action_id=action_id, now=7.0,
                            receipt={"ok": True})
    seen, after = [], None
    for _ in range(4):                          # a FIXED cap, never an open loop
        page = store.undecided_page(limit=2, after=after)
        seen += _ids(page)
        after = page["next"]
        if not page["more"]:
            assert after is None
            break
    assert seen == ids == [r["action_id"] for r in store.undecided_actions(limit=5000)]


def test_a_page_refuses_what_undecided_actions_refuses(tmp_path: Path) -> None:
    """The same refusals as ``undecided_actions``, plus a malformed ``after``:
    a key is the ``next`` of a page, never a free tuple that widens the read.
    Refused BEFORE and AFTER: the family filter and the cut still hold."""
    store = _store(tmp_path)
    _rows(store, 2)
    other = str(uuid.uuid4())
    store.record_action(family="infraops", caller="infraops1", action_id=other, now=1.0,
                        receipt={"ok": True})
    with pytest.raises(effect_lease.UnknownFamily):
        store.undecided_page(family="nobody")
    with pytest.raises(ValueError):
        store.undecided_page(repeatable=1)
    for bad in (0, 5001, True, 2.0, "2"):
        with pytest.raises(ValueError):
            store.undecided_page(limit=bad)
    for bad in ((), (1.0, "overseer", "overseer1"), (1.0, "overseer", "overseer1", "x", "y"),
                ("1.0", "overseer", "overseer1", "x"), (1.0, "overseer", 1, "x"),
                [1.0, "overseer", "overseer1", "x"]):
        with pytest.raises(ValueError):
            store.undecided_page(after=bad)
    page = store.undecided_page(family="overseer", repeatable=False)
    assert _ids(page) and all(r["repeatable"] is False for r in page["rows"])
    assert all(r["family"] == "overseer" for r in page["rows"])
    store.record_outcome(family="overseer", caller="overseer1", action_id=page["rows"][0]["action_id"],
                         outcome="done")
    assert store.undecided_page()["more"] is False
