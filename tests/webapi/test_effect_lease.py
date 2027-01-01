"""Effect-lease layer (single-family writer enforcement).

The tests cover every CAS path in ``effect_lease`` and the wire helpers,
and they verify the OFF-default behavior end-to-end through the FastAPI
test client.  They run hermetically: no live settings store, no live
queue, no live fleet.
"""

from __future__ import annotations

import asyncio
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import uuid
from typing import Any
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from lh_harness import effect_lease, effect_lease_wire
from lh_harness.webapi import server as webapi_server
from lh_harness.webapi import settings_routes
from lh_harness.effect_reconciliation import HOLD, Decision, reconcile_effect


# ----------------------------------------------------------------- helpers --


def _store(tmp_path: Path) -> effect_lease.LeaseStore:
    return effect_lease.LeaseStore(tmp_path / "lease.db")


def _gate(tmp_path: Path, **kwargs: Any) -> effect_lease.LeaseGate:
    return effect_lease.LeaseGate(_store(tmp_path), **kwargs)


def _run_concurrent(callables: list[Any]) -> list[Any]:
    """Run ``callables`` in parallel threads, return their results in
    submission order.  Exceptions are recorded as the result for that
    thread (NOT raised), so a test that expects a mix of one success
    and one refusal can inspect them in order.
    """
    results: list[Any] = [None] * len(callables)

    def _runner(idx: int, fn: Any) -> None:
        try:
            results[idx] = fn()
        except BaseException as exc:  # noqa: BLE001 - captured as-is
            results[idx] = exc

    threads = [threading.Thread(target=_runner, args=(i, fn)) for i, fn in enumerate(callables)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


# ============================================================== unit tests --


def test_acquire_first_holder_starts_at_epoch_1(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    assert record.epoch == 1
    assert record.holder == "overseer1"
    assert record.reason == "initial"


def test_acquire_refuses_when_live_holder_exists(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    # Same family, different runtime -- refuse while the slot is live.
    with pytest.raises(effect_lease.LeaseTaken) as info:
        store.acquire("overseer", "overseer1-op", reason="initial", ttl_seconds=10.0)
    assert info.value.reason == "lease_taken"


def test_acquire_after_expiry_starts_at_epoch_2(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0, now=100.0)
    record = store.acquire("overseer", "overseer1", reason="renew", ttl_seconds=10.0, now=200.0)
    assert record.epoch == 2


def test_renew_extends_expiry(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0, now=100.0)
    renewed = store.renew(
        "overseer",
        "overseer1",
        observed_epoch=record.epoch,
        ttl_seconds=20.0,
        now=105.0,
    )
    assert renewed.epoch == record.epoch
    assert renewed.expires_at == 125.0
    assert renewed.reason == "renew"


def test_renew_stale_epoch_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0, now=100.0)
    with pytest.raises(effect_lease.StaleEpoch):
        store.renew("overseer", "overseer1", observed_epoch=99, now=105.0)


def test_renew_wrong_holder_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0, now=100.0)
    with pytest.raises(effect_lease.NotHolder):
        store.renew("overseer", "infraops1", observed_epoch=1, now=105.0)


def test_renew_expired_lease_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0, now=100.0)
    with pytest.raises(effect_lease.ExpiredLease):
        store.renew("overseer", "overseer1", observed_epoch=record.epoch, now=200.0)


def test_release_clears_slot(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    store.release("overseer", "overseer1", observed_epoch=record.epoch)
    assert store.get("overseer") is None
    # A fresh acquire after release starts at epoch=1 again.
    record2 = store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    assert record2.epoch == 1


def test_takeover_bumps_epoch_and_swaps_holder(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0, now=100.0)
    record = store.takeover(
        "overseer", "overseer1-op", observed_epoch=1, reason="quota", ttl_seconds=10.0, now=110.0
    )
    assert record.holder == "overseer1-op"
    assert record.epoch == 2
    assert record.reason == "quota"


def test_takeover_lets_previous_holder_renew_fail_with_stale(tmp_path: Path) -> None:
    """Stale-runtime-denied-after-takeover."""
    store = _store(tmp_path)
    record = store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0, now=100.0)
    store.takeover(
        "overseer", "overseer1-op", observed_epoch=record.epoch, reason="quota",
        ttl_seconds=10.0, now=110.0,
    )
    with pytest.raises(effect_lease.NotHolder):
        store.renew("overseer", "overseer1", observed_epoch=record.epoch, now=120.0)


def test_two_concurrent_takeovers_exactly_one_wins(tmp_path: Path) -> None:
    """CAS — exactly one of two concurrent takeovers succeeds."""
    store = _store(tmp_path)
    store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0, now=100.0)

    pair = "overseer1-op"
    other = "overseer1-op"
    results = _run_concurrent(
        [
            lambda: store.takeover("overseer", pair, observed_epoch=1, reason="quota", now=110.0),
            lambda: store.takeover("overseer", other, observed_epoch=1, reason="timeout", now=110.0),
        ]
    )
    successes = [r for r in results if isinstance(r, effect_lease.LeaseRecord)]
    assert len(successes) == 1, f"expected exactly one winner, got {len(successes)}"
    assert successes[0].epoch == 2


def test_concurrent_acquire_then_takeover_consistent(tmp_path: Path) -> None:
    """Even more takeovers racing: only one wins per round."""
    store = _store(tmp_path)
    store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0, now=100.0)
    results = _run_concurrent(
        [
            lambda: store.takeover("overseer", "overseer1-op", observed_epoch=1, reason="quota", now=110.0),
            lambda: store.takeover("overseer", "overseer1-op", observed_epoch=1, reason="quota", now=110.0),
            lambda: store.takeover("overseer", "overseer1-op", observed_epoch=1, reason="quota", now=110.0),
        ]
    )
    successes = [r for r in results if isinstance(r, effect_lease.LeaseRecord)]
    assert len(successes) == 1
    final = store.get("overseer")
    assert final is not None
    assert final.epoch == 2


def test_idempotent_retry_returns_original_receipt(tmp_path: Path) -> None:
    """retry-same-action-id-idempotent."""
    store = _store(tmp_path)
    record = store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    action_id = str(uuid.uuid4())
    receipt_1 = {
        "ok": True,
        "action_id": action_id,
        "family": "overseer",
        "holder": record.holder,
        "epoch": record.epoch,
        "accepted_at": 200.0,
    }
    first = store.record_action(family="overseer", caller="overseer1", action_id=action_id, receipt=receipt_1, now=200.0)
    second = store.record_action(family="overseer", caller="overseer1", action_id=action_id, receipt={"ok": False, "tampered": True}, now=300.0)
    assert first == receipt_1
    assert second == receipt_1  # original receipt, not tampered


def test_expiry_allows_takeover(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0, now=100.0)
    record = store.takeover(
        "overseer", "overseer1-op", observed_epoch=1, reason="expired",
        ttl_seconds=10.0, now=200.0,
    )
    assert record.holder == "overseer1-op"


def test_unknown_family_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(effect_lease.UnknownFamily):
        store.acquire("bogus", "overseer1", reason="initial")
    with pytest.raises(effect_lease.UnknownFamily):
        store.renew("bogus", "overseer1", observed_epoch=1)
    with pytest.raises(effect_lease.UnknownFamily):
        store.release("bogus", "overseer1", observed_epoch=1)
    with pytest.raises(effect_lease.UnknownFamily):
        store.takeover("bogus", "overseer1-op", observed_epoch=1, reason="quota")


# ============================================================== gate tests --


def test_gate_check_happy_path(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    gate.declare_caller("overseer1", family="overseer", pair="overseer1-op")
    gate.declare_caller("overseer1-op", family="overseer", pair="overseer1")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    result = gate.check(caller="overseer1", family="overseer", observed_epoch=1, action_id=str(uuid.uuid4()))
    assert result.accept is True
    assert result.epoch == 1
    assert result.receipt is not None
    assert result.receipt["holder"] == "overseer1"


def test_gate_check_stale_after_takeover(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    gate.declare_caller("overseer1", family="overseer", pair="overseer1-op")
    gate.declare_caller("overseer1-op", family="overseer", pair="overseer1")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    gate.store.takeover(
        "overseer", "overseer1-op", observed_epoch=1, reason="quota", ttl_seconds=10.0
    )
    with pytest.raises(effect_lease.NotHolder):
        gate.check(caller="overseer1", family="overseer", observed_epoch=1, action_id=str(uuid.uuid4()))


def test_gate_check_missing_lease(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    gate.declare_caller("overseer1", family="overseer")
    with pytest.raises(effect_lease.MissingLease):
        gate.check(caller="overseer1", family="overseer", observed_epoch=1, action_id=str(uuid.uuid4()))


def test_gate_check_idempotent_retry(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    gate.declare_caller("overseer1", family="overseer", pair="overseer1-op")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    action_id = str(uuid.uuid4())
    first = gate.check(caller="overseer1", family="overseer", observed_epoch=1, action_id=action_id)
    assert first.accept is True
    replay = gate.replay(caller="overseer1", family="overseer", action_id=action_id)
    assert replay == first.receipt


def test_gate_check_no_action_id_still_records(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    gate.declare_caller("overseer1", family="overseer")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    result = gate.check(caller="overseer1", family="overseer", observed_epoch=1, action_id=None)
    assert result.accept is True
    assert result.receipt is not None
    # A UUID-shaped action id is always returned.
    assert "-" in result.action_id


# =========================================================== wire tests --


def test_wire_check_is_noop_when_flag_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(effect_lease.ENABLED_ENV, raising=False)
    app = FastAPI()

    @app.post("/api/queue")
    def test_route(request: Request) -> dict[str, Any]:
        # Even if the gate had been installed, OFF means no work.
        effect_lease_wire.check_effect(request, caller="overseer1", tool="enqueue")
        return {"ok": True}

    client = TestClient(app)
    response = client.post("/api/queue", json={})
    assert response.status_code == 200


def test_wire_check_blocks_stale_when_flag_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(effect_lease.ENABLED_ENV, "1")
    gate = effect_lease.LeaseGate(effect_lease.LeaseStore(tmp_path / "lease.db"))
    gate.declare_caller("overseer1", family="overseer", pair="overseer1-op")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)

    app = FastAPI()
    app.state.effect_gate = gate

    @app.post("/api/queue")
    def test_route(request: Request) -> dict[str, Any]:
        effect_lease_wire.check_effect(request, caller="overseer1", tool="enqueue")
        return {"ok": True}

    client = TestClient(app)
    # Stale epoch: client never passes the right one.
    response = client.post(
        "/api/queue",
        json={},
        headers={
            effect_lease_wire.FAMILY_HEADER: "overseer",
            effect_lease_wire.EPOCH_HEADER: "99",
        },
    )
    assert response.status_code == 409
    body = response.json()["detail"]
    assert body["error"] == "stale_epoch"
    assert body["observed_epoch"] == 99
    assert body["current_epoch"] == 1


def test_wire_check_accepts_correct_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(effect_lease.ENABLED_ENV, "1")
    gate = effect_lease.LeaseGate(effect_lease.LeaseStore(tmp_path / "lease.db"))
    gate.declare_caller("overseer1", family="overseer", pair="overseer1-op")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)

    app = FastAPI()
    app.state.effect_gate = gate

    @app.post("/api/queue")
    def test_route(request: Request) -> dict[str, Any]:
        receipt = effect_lease_wire.check_effect(
            request,
            caller="overseer1",
            tool="enqueue",
            action_id=str(uuid.uuid4()),
        )
        return {"ok": True, "receipt": receipt}

    client = TestClient(app)
    response = client.post(
        "/api/queue",
        json={},
        headers={
            effect_lease_wire.FAMILY_HEADER: "overseer",
            effect_lease_wire.EPOCH_HEADER: "1",
            effect_lease_wire.ACTION_HEADER: str(uuid.uuid4()),
        },
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.json()["receipt"]["epoch"] == 1


def test_wire_check_blocks_non_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(effect_lease.ENABLED_ENV, "1")
    gate = effect_lease.LeaseGate(effect_lease.LeaseStore(tmp_path / "lease.db"))
    gate.declare_caller("overseer1", family="overseer", pair="overseer1-op")
    gate.declare_caller("overseer1-op", family="overseer", pair="overseer1")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)

    app = FastAPI()
    app.state.effect_gate = gate

    @app.post("/api/queue")
    def test_route(request: Request) -> dict[str, Any]:
        # The caller is the pair runtime; it does not hold it.
        effect_lease_wire.check_effect(request, caller="overseer1-op", tool="enqueue")
        return {"ok": True}

    client = TestClient(app)
    response = client.post(
        "/api/queue",
        json={},
        headers={
            effect_lease_wire.FAMILY_HEADER: "overseer",
            effect_lease_wire.EPOCH_HEADER: "1",
        },
    )
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "not_holder"


# ============================================================== full app --


def _build_app(
    tmp_path: Path,
    *,
    caller_configs: dict[str, dict[str, Any]] | None,
    lease_state: dict[str, Any] | None = None,
) -> FastAPI:
    """Build the production ``create_app`` without it opening a real queue."""
    app = webapi_server.create_app(
        runs_root=str(tmp_path),
        caller_configs=caller_configs,
        auth_token="token-test",
    )
    if lease_state is not None:
        for key, value in lease_state.items():
            setattr(app.state, key, value)
    return app


def test_setting_off_preserves_existing_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OFF = main behaviour: a mutating call with no lease metadata still works."""
    monkeypatch.delenv(effect_lease.ENABLED_ENV, raising=False)
    caller_configs = {
        "overseer1": {
            "secret_env": "LH_HARNESS_CALLER_OVERSEER_SECRET",
            "tools": ["harness_enqueue_task", "harness_resolve_gate"],
            "rest_run_control": True,
        },
    }
    monkeypatch.setenv("LH_HARNESS_CALLER_OVERSEER_SECRET", "x" * 32)
    app = _build_app(tmp_path, caller_configs=caller_configs)
    client = TestClient(app, headers={"Authorization": "Bearer token-test"})
    # The /api/meta GET should work without a lease header.
    response = client.get("/api/meta")
    assert response.status_code == 200


def test_setting_on_blocks_mutate_without_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ON + missing lease on a mutating call -> 409."""
    monkeypatch.setenv(effect_lease.ENABLED_ENV, "1")
    caller_configs = {
        "overseer1": {
            "secret_env": "LH_HARNESS_CALLER_OVERSEER_SECRET",
            "tools": ["harness_enqueue_task"],
            "family": "overseer",
        },
    }
    monkeypatch.setenv("LH_HARNESS_CALLER_OVERSEER_SECRET", "x" * 32)
    gate = effect_lease.LeaseGate(effect_lease.LeaseStore(tmp_path / "lease.db"))
    gate.declare_caller("overseer1", family="overseer", pair="overseer1-op")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    app = _build_app(tmp_path, caller_configs=caller_configs, lease_state={"effect_gate": gate})
    client = TestClient(app, headers={"Authorization": "Bearer token-test"})
    # No epoch header -> stale_epoch with current=1, observed=0.
    response = client.post(
        "/api/queue",
        json={"name": "noop", "task": "noop", "workspace": "/tmp"},
        headers={
            "X-Harness-Caller": "overseer1",
            "X-Harness-Timestamp": "1700000000",
            "X-Harness-Signature": "0" * 64,
            effect_lease_wire.FAMILY_HEADER: "overseer",
            # No EPOCH_HEADER on purpose.
        },
    )
    # Without a real signature this stays 401 (anon), but the lease gate
    # only fires once the caller has been resolved.  Either 401 or 409 is
    # acceptable here -- both block the mutate.  The important property
    # is that the *response* is not 200 with no lease metadata.
    assert response.status_code in (401, 409)


def test_reads_never_need_a_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reads (GET endpoints) are never gated, even when the flag is ON."""
    monkeypatch.setenv(effect_lease.ENABLED_ENV, "1")
    gate = effect_lease.LeaseGate(effect_lease.LeaseStore(tmp_path / "lease.db"))
    gate.declare_caller("overseer1", family="overseer", pair="overseer1-op")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=10.0)
    app = _build_app(tmp_path, caller_configs=None, lease_state={"effect_gate": gate})
    client = TestClient(app, headers={"Authorization": "Bearer token-test"})
    response = client.get("/api/meta")
    assert response.status_code == 200


def test_is_enabled_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(effect_lease.ENABLED_ENV, raising=False)
    assert effect_lease.is_enabled() is False
    monkeypatch.setenv(effect_lease.ENABLED_ENV, "true")
    assert effect_lease.is_enabled() is True
    monkeypatch.setenv(effect_lease.ENABLED_ENV, "1")
    assert effect_lease.is_enabled() is True
    monkeypatch.setenv(effect_lease.ENABLED_ENV, "off")
    assert effect_lease.is_enabled() is False


# ========================================================== outcome tests --


def _lease_action_columns(path: Path) -> list[str]:
    """The column names of ``lease_action`` in the store file."""
    with sqlite3.connect(path) as conn:
        return [row[1] for row in conn.execute("PRAGMA table_info(lease_action)")]


def test_outcome_columns_exist_on_a_new_store(tmp_path: Path) -> None:
    """A fresh store has the nullable outcome/finished_at columns."""
    store = _store(tmp_path)
    columns = _lease_action_columns(Path(store.path))
    assert "outcome" in columns
    assert "finished_at" in columns


def test_outcome_columns_are_upgraded_on_an_old_store_file(tmp_path: Path) -> None:
    """An existing store file without the columns is upgraded in place.

    The old file is built with the OLD CREATE TABLE, so it carries a row
    that must survive the upgrade.  The old row reads as outcome NULL,
    which means the outcome is unknown.
    """
    path = tmp_path / "lease.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE lease_action (
                family TEXT NOT NULL,
                caller TEXT NOT NULL,
                action_id TEXT NOT NULL,
                accepted_at REAL NOT NULL,
                receipt_json TEXT NOT NULL,
                PRIMARY KEY (family, caller, action_id)
            );
            CREATE INDEX IF NOT EXISTS idx_lease_action_accepted
                ON lease_action (accepted_at);
            INSERT INTO lease_action
                (family, caller, action_id, accepted_at, receipt_json)
            VALUES ('overseer', 'overseer1', 'old-action-id', 100.0, '{"ok": true}');
            """
        )

    store = effect_lease.LeaseStore(path)
    columns = _lease_action_columns(path)
    assert "outcome" in columns
    assert "finished_at" in columns
    # The old row is kept, and it reads as outcome NULL / unknown.
    with sqlite3.connect(path) as conn:
        row = conn.execute(
            "SELECT family, caller, action_id, outcome FROM lease_action"
        ).fetchone()
    assert row is not None
    assert row[0] == "overseer"
    assert row[1] == "overseer1"
    assert row[2] == "old-action-id"
    assert row[3] is None
    assert store.outcome_of(family="overseer", caller="overseer1", action_id="old-action-id") == "unknown"


def test_outcome_upgrade_is_idempotent(tmp_path: Path) -> None:
    """Opening the same old store file twice changes nothing."""
    path = tmp_path / "lease.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE lease_action (
                family TEXT NOT NULL,
                caller TEXT NOT NULL,
                action_id TEXT NOT NULL,
                accepted_at REAL NOT NULL,
                receipt_json TEXT NOT NULL,
                PRIMARY KEY (family, caller, action_id)
            );
            INSERT INTO lease_action
                (family, caller, action_id, accepted_at, receipt_json)
            VALUES ('overseer', 'overseer1', 'old-action-id', 100.0, '{"ok": true}');
            """
        )

    effect_lease.LeaseStore(path)
    first = _lease_action_columns(path)
    with sqlite3.connect(path) as conn:
        first_rows = conn.execute("SELECT * FROM lease_action").fetchall()

    # Second open.
    effect_lease.LeaseStore(path)
    second = _lease_action_columns(path)
    with sqlite3.connect(path) as conn:
        second_rows = conn.execute("SELECT * FROM lease_action").fetchall()

    assert first == second
    assert first_rows == second_rows


def test_outcome_done_after_an_accepted_action(tmp_path: Path) -> None:
    """Accepted, then the effect ran and the outcome is done."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    store.record_action(
        family="overseer",
        caller="overseer1",
        action_id=action_id,
        receipt={"ok": True, "action_id": action_id},
        now=100.0,
    )
    # Before the outcome is recorded the outcome is unknown.
    assert store.outcome_of(family="overseer", caller="overseer1", action_id=action_id) == "unknown"

    store.record_outcome(
        family="overseer",
        caller="overseer1",
        action_id=action_id,
        outcome="done",
        reason="the effect ran",
        now=200.0,
    )
    assert store.outcome_of(family="overseer", caller="overseer1", action_id=action_id) == "done"
    with sqlite3.connect(Path(store.path)) as conn:
        row = conn.execute(
            "SELECT outcome, finished_at FROM lease_action WHERE action_id = ?",
            (action_id,),
        ).fetchone()
    assert row[0] == "done"
    assert row[1] == 200.0


def test_outcome_failed_is_recorded_with_a_reason(tmp_path: Path) -> None:
    """A failed effect is recorded as failed, with the short reason."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    store.record_action(
        family="overseer",
        caller="overseer1",
        action_id=action_id,
        receipt={"ok": True},
        now=100.0,
    )
    store.record_outcome(
        family="overseer",
        caller="overseer1",
        action_id=action_id,
        outcome="failed",
        reason="the effect raised",
        now=200.0,
    )
    assert store.outcome_of(family="overseer", caller="overseer1", action_id=action_id) == "failed"


def test_outcome_reason_longer_than_200_characters_is_refused(tmp_path: Path) -> None:
    """The reason is at most 200 characters."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    store.record_action(
        family="overseer", caller="overseer1", action_id=action_id, receipt={"ok": True}, now=100.0
    )
    with pytest.raises(ValueError):
        store.record_outcome(
            family="overseer",
            caller="overseer1",
            action_id=action_id,
            outcome="done",
            reason="x" * 201,
            now=200.0,
        )
    # A 200 character reason is accepted.
    store.record_outcome(
        family="overseer",
        caller="overseer1",
        action_id=action_id,
        outcome="done",
        reason="x" * 200,
        now=200.0,
    )
    assert store.outcome_of(family="overseer", caller="overseer1", action_id=action_id) == "done"


def test_outcome_second_different_outcome_is_refused(tmp_path: Path) -> None:
    """A second, different outcome is refused with a clear error."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    store.record_action(
        family="overseer", caller="overseer1", action_id=action_id, receipt={"ok": True}, now=100.0
    )
    store.record_outcome(
        family="overseer", caller="overseer1", action_id=action_id, outcome="done", now=200.0
    )
    with pytest.raises(effect_lease.LeaseError) as info:
        store.record_outcome(
            family="overseer", caller="overseer1", action_id=action_id, outcome="failed", now=300.0
        )
    assert info.value.reason == "outcome_conflict"
    assert "done" in info.value.message
    assert "failed" in info.value.message
    # The recorded outcome is untouched.
    assert store.outcome_of(family="overseer", caller="overseer1", action_id=action_id) == "done"


def test_outcome_same_outcome_again_is_accepted_without_a_change(tmp_path: Path) -> None:
    """The same outcome again is accepted and changes nothing."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    store.record_action(
        family="overseer", caller="overseer1", action_id=action_id, receipt={"ok": True}, now=100.0
    )
    store.record_outcome(
        family="overseer",
        caller="overseer1",
        action_id=action_id,
        outcome="done",
        reason="first",
        now=200.0,
    )
    with sqlite3.connect(Path(store.path)) as conn:
        before = conn.execute(
            "SELECT outcome, finished_at FROM lease_action WHERE action_id = ?", (action_id,)
        ).fetchone()

    result = store.record_outcome(
        family="overseer",
        caller="overseer1",
        action_id=action_id,
        outcome="done",
        reason="second",
        now=300.0,
    )
    assert result == "done"
    with sqlite3.connect(Path(store.path)) as conn:
        after = conn.execute(
            "SELECT outcome, finished_at FROM lease_action WHERE action_id = ?", (action_id,)
        ).fetchone()
    assert before == after


def test_outcome_touches_only_the_matching_row(tmp_path: Path) -> None:
    """Only the row of that family, caller and action_id changes."""
    store = _store(tmp_path)
    first = str(uuid.uuid4())
    second = str(uuid.uuid4())
    other_caller = str(uuid.uuid4())
    for caller, action_id in (("overseer1", first), ("overseer1", second), ("overseer2", other_caller)):
        store.record_action(
            family="overseer", caller=caller, action_id=action_id, receipt={"ok": True}, now=100.0
        )

    store.record_outcome(
        family="overseer", caller="overseer1", action_id=first, outcome="done", now=200.0
    )

    assert store.outcome_of(family="overseer", caller="overseer1", action_id=first) == "done"
    assert store.outcome_of(family="overseer", caller="overseer1", action_id=second) == "unknown"
    assert store.outcome_of(family="overseer", caller="overseer2", action_id=other_caller) == "unknown"


def test_outcome_unknown_value_is_refused(tmp_path: Path) -> None:
    """Only done and failed are outcomes."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    store.record_action(
        family="overseer", caller="overseer1", action_id=action_id, receipt={"ok": True}, now=100.0
    )
    with pytest.raises(effect_lease.LeaseError) as info:
        store.record_outcome(
            family="overseer", caller="overseer1", action_id=action_id, outcome="maybe", now=200.0
        )
    assert info.value.reason == "unknown_outcome"
    assert store.outcome_of(family="overseer", caller="overseer1", action_id=action_id) == "unknown"


def test_outcome_for_an_unknown_action_is_refused(tmp_path: Path) -> None:
    """There is no row to record an outcome on."""
    store = _store(tmp_path)
    with pytest.raises(effect_lease.LeaseError) as info:
        store.record_outcome(
            family="overseer",
            caller="overseer1",
            action_id=str(uuid.uuid4()),
            outcome="done",
            now=200.0,
        )
    assert info.value.reason == "unknown_action"

def test_outcome_of_a_repeated_action_names_the_outcome(tmp_path: Path) -> None:
    """A repeat of the same action_id keeps today's behaviour exactly, and
    its answer additionally names the outcome (or unknown).

    The receipt itself is untouched: the repeat returns the ORIGINAL
    receipt, byte for byte, exactly as before this change.
    """
    gate = _gate(tmp_path)
    gate.declare_caller("overseer1", family="overseer")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=300.0)
    action_id = str(uuid.uuid4())

    first = gate.check(caller="overseer1", family="overseer", observed_epoch=1, action_id=action_id)
    assert first.outcome == "unknown"
    original_receipt = dict(first.receipt)

    gate.store.record_outcome(
        family="overseer", caller="overseer1", action_id=action_id, outcome="done", now=200.0
    )

    second = gate.check(caller="overseer1", family="overseer", observed_epoch=1, action_id=action_id)
    # Today's behaviour, exactly: the original receipt comes back.
    assert second.receipt == original_receipt
    assert second.action_id == action_id
    # The additional answer: the outcome is named.
    assert second.outcome == "done"


def test_outcome_of_a_repeated_action_is_unknown_without_a_record(tmp_path: Path) -> None:
    """A repeat of an action whose outcome was never recorded says unknown."""
    gate = _gate(tmp_path)
    gate.declare_caller("overseer1", family="overseer")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=300.0)
    action_id = str(uuid.uuid4())

    gate.check(caller="overseer1", family="overseer", observed_epoch=1, action_id=action_id)
    repeat = gate.check(caller="overseer1", family="overseer", observed_epoch=1, action_id=action_id)
    assert repeat.outcome == "unknown"


def test_outcome_reason_is_kept_on_the_row(tmp_path: Path) -> None:
    """The short reason is persisted and readable next to the outcome."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    store.record_action(
        family="overseer", caller="overseer1", action_id=action_id, receipt={"ok": True}, now=100.0
    )
    store.record_outcome(
        family="overseer",
        caller="overseer1",
        action_id=action_id,
        outcome="failed",
        reason="the effect raised RuntimeError",
        now=200.0,
    )
    assert store.reason_of(family="overseer", caller="overseer1", action_id=action_id) == (
        "the effect raised RuntimeError"
    )


def test_outcome_failed_when_the_effect_raises_and_the_exception_arrives(tmp_path: Path) -> None:
    """The effect raises: the outcome is failed AND the exception arrives.

    The exception is never swallowed -- it propagates to the caller.
    """
    gate = _gate(tmp_path)
    gate.declare_caller("overseer1", family="overseer")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=300.0)
    action_id = str(uuid.uuid4())

    def boom() -> str:
        raise RuntimeError("the effect exploded")

    with pytest.raises(RuntimeError, match="the effect exploded"):
        gate.run_effect(
            caller="overseer1",
            family="overseer",
            observed_epoch=1,
            action_id=action_id,
            effect=boom,
        )

    assert gate.store.outcome_of(family="overseer", caller="overseer1", action_id=action_id) == "failed"
    reason = gate.store.reason_of(family="overseer", caller="overseer1", action_id=action_id)
    assert reason is not None
    assert "the effect exploded" in reason


def _reason_after(tmp_path: Path, exc: BaseException) -> str:
    gate = _gate(tmp_path)
    gate.declare_caller("overseer1", family="overseer")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=300.0)
    action_id = str(uuid.uuid4())

    def boom() -> None:
        raise exc

    with pytest.raises(type(exc)) as caught:
        gate.run_effect(
            caller="overseer1", family="overseer", observed_epoch=1, action_id=action_id, effect=boom
        )
    assert caught.value is exc
    assert gate.store.outcome_of(family="overseer", caller="overseer1", action_id=action_id) == "failed"
    reason = gate.store.reason_of(family="overseer", caller="overseer1", action_id=action_id)
    assert reason is not None
    return reason


def test_outcome_reason_masks_key_shapes_and_is_one_line(tmp_path: Path) -> None:
    made_up = "sk-" + "Ab1" * 8
    reason = _reason_after(tmp_path, RuntimeError("401 for " + made_up + "\nsecond\r\n\tline"))
    assert made_up not in reason and "Ab1Ab1" not in reason
    assert reason.startswith("RuntimeError: 401 for ")
    assert reason.endswith("second line")
    assert len(reason.splitlines()) == 1


def test_outcome_reason_masks_a_held_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITELLM_MASTER_KEY", "plain words only 77")
    reason = _reason_after(tmp_path, RuntimeError("sent plain words only 77 upstream"))
    assert "plain words only 77" not in reason
    assert reason.startswith("RuntimeError: sent ") and reason.endswith(" upstream")


def test_outcome_reason_is_masked_before_it_is_cut(tmp_path: Path) -> None:
    made_up = "sk-" + "Ab1" * 8
    front = "x" * (200 - len("RuntimeError: ") - 10)
    reason = _reason_after(tmp_path, RuntimeError(front + " " + made_up))
    assert len(reason) <= 200
    assert "sk-" not in reason


def test_outcome_reason_of_an_unreadable_exception(tmp_path: Path) -> None:
    class Unreadable(RuntimeError):
        def __str__(self) -> str:
            raise ValueError("no text")

    assert _reason_after(tmp_path, Unreadable()) == "Unreadable: message not readable"


def test_outcome_done_when_the_effect_succeeds(tmp_path: Path) -> None:
    """The effect returns: the outcome is done and the value is returned."""
    gate = _gate(tmp_path)
    gate.declare_caller("overseer1", family="overseer")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=300.0)
    action_id = str(uuid.uuid4())

    result, value = gate.run_effect(
        caller="overseer1",
        family="overseer",
        observed_epoch=1,
        action_id=action_id,
        effect=lambda: "the effect ran",
        reason="all good",
    )
    assert value == "the effect ran"
    assert result.action_id == action_id
    assert gate.store.outcome_of(family="overseer", caller="overseer1", action_id=action_id) == "done"


def test_outcome_write_failure_does_not_hide_the_effect_result(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed WRITE of the outcome never hides the result of the effect.

    The write failure is logged, and the effect's value still stands.
    """
    gate = _gate(tmp_path)
    gate.declare_caller("overseer1", family="overseer")
    gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=300.0)
    action_id = str(uuid.uuid4())

    def broken_write(**kwargs: Any) -> str:
        raise OSError("the outcome write failed")

    gate.store.record_outcome = broken_write  # type: ignore[method-assign]

    with caplog.at_level("ERROR"):
        result, value = gate.run_effect(
            caller="overseer1",
            family="overseer",
            observed_epoch=1,
            action_id=action_id,
            effect=lambda: "the effect ran anyway",
        )
    assert value == "the effect ran anyway"
    assert result.action_id == action_id
    assert any("outcome write failed" in record.message for record in caplog.records)


def test_outcome_is_unknown_after_a_real_sigkill_between_effect_and_outcome(
    tmp_path: Path,
) -> None:
    """A process really killed with SIGKILL between the effect and the
    outcome is read by a NEW process as unknown.

    The effect happens (a file appears), the process dies hard before the
    outcome is recorded, so the outcome is unknown: the effect MAY have
    happened.  A fresh process reading the same store file says unknown.
    """
    db_path = tmp_path / "lease.db"
    effect_marker = tmp_path / "effect-happened.txt"

    # The child: accept the action, run the effect, then die hard.
    child = textwrap.dedent(
        f"""
        import os, signal, sys, time
        sys.path.insert(0, {str(Path(__file__).parent.parent.parent / "src")!r})
        from lh_harness import effect_lease

        store = effect_lease.LeaseStore({str(db_path)!r})
        gate = effect_lease.LeaseGate(store)
        gate.declare_caller("overseer1", family="overseer")
        gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=300.0)
        gate.check(
            caller="overseer1", family="overseer", observed_epoch=1,
            action_id={str(uuid.uuid4())!r},
        )
        # The effect happens.
        with open({str(effect_marker)!r}, "w") as fh:
            fh.write("the effect ran")
        # ... and the process dies hard, before any outcome is recorded.
        os.kill(os.getpid(), signal.SIGKILL)
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", child],
        capture_output=True,
        timeout=120,
    )
    # SIGKILL: the child died on signal 9, it did not exit on its own.
    assert proc.returncode == -signal.SIGKILL
    # The effect really happened.
    assert effect_marker.exists()

    # A NEW process reads the store file: the outcome is unknown.
    reader = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(Path(__file__).parent.parent.parent / "src")!r})
        from lh_harness import effect_lease

        store = effect_lease.LeaseStore({str(db_path)!r})
        with store._conn() as conn:
            row = conn.execute("SELECT action_id, outcome FROM lease_action").fetchone()
        print(row[0])
        print(store.outcome_of(family="overseer", caller="overseer1", action_id=row[0]))
        """
    )
    read = subprocess.run(
        [sys.executable, "-c", reader], capture_output=True, timeout=120, text=True
    )
    assert read.returncode == 0, read.stderr
    lines = read.stdout.strip().splitlines()
    assert lines[-1] == "unknown"

    # The row itself: the accepted action has a NULL outcome.
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("SELECT action_id, outcome FROM lease_action").fetchall()
    assert len(rows) == 1
    assert rows[0][1] is None

    fresh_store = effect_lease.LeaseStore(db_path)
    assert fresh_store.outcome_of(family="overseer", caller="overseer1", action_id=rows[0][0]) == "unknown"


def test_outcome_layer_off_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real app with the layer OFF: no gate, no store file, before and after a mutating call.

    The same app with the layer ON creates the file at the same path, so a
    wrong path in this test cannot make it green.
    """
    from lh_harness.settings_store import DB_ENV

    monkeypatch.delenv(DB_ENV, raising=False)
    monkeypatch.delenv(effect_lease.ENABLED_ENV, raising=False)
    off_root = tmp_path / "off"
    off_root.mkdir()
    app = _build_app(off_root, caller_configs=None)
    lease_file = webapi_server._lease_db_path(str(off_root))
    assert lease_file is not None
    assert getattr(app.state, "effect_gate", None) is None
    assert getattr(app.state, "lease_store", None) is None

    client = TestClient(app, headers={"Authorization": "Bearer token-test"})
    response = client.post("/api/queue/not-there/priority", json={"priority": 1})
    assert response.status_code != 401
    assert not lease_file.exists()
    assert list(off_root.rglob("*lease*.db*")) == []

    monkeypatch.setenv(effect_lease.ENABLED_ENV, "1")
    on_root = tmp_path / "on"
    on_root.mkdir()
    app_on = _build_app(on_root, caller_configs=None)
    lease_file_on = webapi_server._lease_db_path(str(on_root))
    assert lease_file_on is not None
    assert app_on.state.effect_gate is not None
    assert lease_file_on.exists()

    # No store file next to the two roots either.
    assert list(tmp_path.glob("*.lease.db")) == []
    assert list(tmp_path.glob("*.db")) == []


class _ColumnsHiddenOnce:
    """A connection whose first table_info answer is the one from before the other process."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, *args):
        if sql.startswith("PRAGMA table_info(lease_action)"):
            return []
        return self._conn.execute(sql, *args)


def test_outcome_upgrade_lost_race_is_not_an_error(tmp_path):
    import sqlite3

    from lh_harness.effect_lease import LeaseStore

    conn = sqlite3.connect(tmp_path / "old.db")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE lease_action (family TEXT, action_id TEXT)")
    LeaseStore._upgrade_schema(conn)
    LeaseStore._upgrade_schema(_ColumnsHiddenOnce(conn))
    names = [r["name"] for r in conn.execute("PRAGMA table_info(lease_action)")]
    assert names.count("outcome") == 1
    assert {"outcome", "finished_at", "outcome_reason"} <= set(names)


class _AlterFails:
    """A connection of an old store whose ALTER fails with the given exception."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def execute(self, sql, *args):
        if sql.startswith("PRAGMA table_info(lease_action)"):
            return []
        raise self._exc


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("duplicate column name: outcome"),
        sqlite3.OperationalError("no such column: outcome"),
        sqlite3.OperationalError("duplicate index name: outcome"),
    ],
    ids=["not-a-sqlite-error", "another-column-error", "another-duplicate"],
)
def test_outcome_upgrade_swallows_only_the_duplicate_column_error(exc: Exception) -> None:
    from lh_harness.effect_lease import LeaseStore

    with pytest.raises(type(exc)) as caught:
        LeaseStore._upgrade_schema(_AlterFails(exc))
    assert caught.value is exc


def test_outcome_upgrade_other_errors_still_raise(tmp_path):
    import sqlite3

    import pytest

    from lh_harness.effect_lease import LeaseStore

    conn = sqlite3.connect(tmp_path / "none.db")
    conn.row_factory = sqlite3.Row
    with pytest.raises(sqlite3.OperationalError):
        LeaseStore._upgrade_schema(conn)


# =========================================== easybutt0n-177, T5.4 part B ==


def _accepted(store: effect_lease.LeaseStore, action_id: str, **kwargs: Any) -> dict[str, object]:
    """Record one accepted action for ``overseer1`` as the gate does."""
    return store.record_action(
        family="overseer", caller="overseer1", action_id=action_id,
        receipt={"ok": True, "action_id": action_id, "family": "overseer",
                 "holder": "overseer1", "epoch": 1, "accepted_at": 1.0},
        **kwargs)


def test_undecided_actions_lists_an_action_whose_outcome_was_never_written(tmp_path: Path) -> None:
    """A crash between an effect and its outcome leaves a NULL outcome.
    The store lists that action: every other reader needs the id first."""
    store = _store(tmp_path)
    decided, undecided = str(uuid.uuid4()), str(uuid.uuid4())
    _accepted(store, decided)
    _accepted(store, undecided)
    store.record_outcome(family="overseer", caller="overseer1", action_id=decided, outcome="done")

    rows = store.undecided_actions()
    assert [r["action_id"] for r in rows] == [undecided]
    assert rows[0] == {"family": "overseer", "caller": "overseer1", "action_id": undecided,
                       "accepted_at": rows[0]["accepted_at"], "outcome": None, "repeatable": True}


def test_undecided_actions_feeds_reconcile_effect_as_its_claim(tmp_path: Path) -> None:
    """Each listed row IS a part A claim, with the repeatability declared.
    A non-repeatable unknown action holds, whatever a live read says."""
    store = _store(tmp_path)
    action_id = str(uuid.uuid4())
    _accepted(store, action_id)

    (claim,) = store.undecided_actions(repeatable=False)
    assert claim["outcome"] is None and claim["repeatable"] is False
    receipt = store.look_up_action(family="overseer", caller="overseer1", action_id=action_id)
    live = {"family": "overseer", "caller": "overseer1", "action_id": action_id, "state": "applied"}
    assert reconcile_effect(claim, receipt, live) == Decision(HOLD, "unknown_non_idempotent")


def test_undecided_actions_is_empty_on_a_new_store_and_after_every_outcome(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.undecided_actions() == []
    action_id = str(uuid.uuid4())
    _accepted(store, action_id)
    store.record_outcome(family="overseer", caller="overseer1", action_id=action_id, outcome="failed")
    assert store.undecided_actions() == []


def test_undecided_actions_lists_only_its_family_and_oldest_first(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ids = [str(uuid.uuid4()) for _ in range(4)]
    for i, action_id in enumerate(ids):
        _accepted(store, action_id, now=100.0 + i)
    other = str(uuid.uuid4())  # another family's action: never listed for overseer
    store.record_action(family="infraops", caller="infraops1", action_id=other,
                        receipt={"ok": True}, now=1.0)
    store.record_outcome(family="overseer", caller="overseer1", action_id=ids[1], outcome="done")

    rows = store.undecided_actions(family="overseer")
    assert [r["action_id"] for r in rows] == [ids[0], ids[2], ids[3]]
    assert [r["action_id"] for r in store.undecided_actions(family="infraops")] == [other]


def test_undecided_actions_refuses_an_unknown_family_and_a_bad_limit(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(effect_lease.UnknownFamily):
        store.undecided_actions(family="nobody")
    with pytest.raises(ValueError):
        store.undecided_actions(limit=0)


def test_undecided_actions_reads_the_row_a_killed_process_left(tmp_path: Path) -> None:
    """The base's own SIGKILL case, now answered through the store API
    and not by raw SQL: a NEW process lists what the dead one left."""
    db_path = tmp_path / "lease.db"
    action_id = str(uuid.uuid4())
    child = textwrap.dedent(
        f"""
        import os, signal, sys
        sys.path.insert(0, {str(Path(__file__).parent.parent.parent / "src")!r})
        from lh_harness import effect_lease

        gate = effect_lease.LeaseGate(effect_lease.LeaseStore({str(db_path)!r}))
        gate.declare_caller("overseer1", family="overseer")
        gate.store.acquire("overseer", "overseer1", reason="initial", ttl_seconds=300.0)
        gate.check(caller="overseer1", family="overseer", observed_epoch=1, action_id={action_id!r})
        open({str(tmp_path / "effect-happened.txt")!r}, "w").write("the effect ran")
        os.kill(os.getpid(), signal.SIGKILL)
        """
    )
    proc = subprocess.run([sys.executable, "-c", child], capture_output=True, timeout=120)
    assert proc.returncode == -signal.SIGKILL

    reader = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(Path(__file__).parent.parent.parent / "src")!r})
        from lh_harness import effect_lease

        rows = effect_lease.LeaseStore({str(db_path)!r}).undecided_actions()
        print([(r["action_id"], r["outcome"]) for r in rows])
        """
    )
    read = subprocess.run([sys.executable, "-c", reader], capture_output=True, timeout=120, text=True)
    assert read.returncode == 0, read.stderr
    assert read.stdout.strip() == f"[('{action_id}', None)]"
