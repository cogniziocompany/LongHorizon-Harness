"""The offline decision table for a claimed effect (easybutt0n-177, T5.4-A).

Pure: no lease is acquired, no effect is invoked, no replay happens and no
environment is read.  The module under test only turns three evidence
mappings into a decision, so every case here is a plain function call.
"""

from __future__ import annotations

import copy

import pytest

from lh_harness.effect_reconciliation import (
    APPLIED,
    FAILED,
    HOLD,
    PARTIAL,
    Decision,
    reconcile_effect,
)

FAMILY = "infraops"
CALLER = "infraops1-op"
ACTION_ID = "a" * 32
UNKNOWN = ("unknown", None)


def claim(outcome="done", repeatable=True, **overrides):
    """One lease_action projection plus the repeatability declaration."""
    base = {
        "family": FAMILY,
        "caller": CALLER,
        "action_id": ACTION_ID,
        "outcome": outcome,
        "repeatable": repeatable,
    }
    base.update(overrides)
    return base


def receipt(**overrides):
    """The acceptance receipt minted by LeaseGate.check."""
    base = {
        "ok": True,
        "action_id": ACTION_ID,
        "family": FAMILY,
        "holder": CALLER,
        "epoch": 1,
        "accepted_at": 0.0,
    }
    base.update(overrides)
    return base


def live(state, **overrides):
    """One adapter-produced exact read for the same claim."""
    base = {
        "family": FAMILY,
        "caller": CALLER,
        "action_id": ACTION_ID,
        "state": state,
    }
    base.update(overrides)
    return base


class Boom:
    """A mapping whose every access raises."""

    def __getitem__(self, key):
        raise RuntimeError("evidence accessor exploded")

    def get(self, key, default=None):
        raise RuntimeError("evidence accessor exploded")

    def __contains__(self, key):
        raise RuntimeError("evidence accessor exploded")


# --------------------------------------------------------------- the table --

# Row 1: done + applied.
ROW1 = (APPLIED, "live_applied")
# Row 2: failed + not_applied.
ROW2 = (FAILED, "live_not_applied")
# Row 3: failed + partial.
ROW3 = (PARTIAL, "live_partial")
# Rows 4-6: unknown outcome, repeatable, live says what happened.
ROW456 = {
    "not_applied": (FAILED, "live_not_applied"),
    "applied": (APPLIED, "live_applied"),
    "partial": (PARTIAL, "live_partial"),
}
# Rows 8-10: a recorded outcome that contradicts the exact live read.
CONFLICT = "outcome_live_conflict"


@pytest.mark.parametrize("repeatable", [True, False])
def test_row1_done_applied(repeatable):
    got = reconcile_effect(claim("done", repeatable), receipt(), live("applied"))
    assert got == Decision(APPLIED, "live_applied")


@pytest.mark.parametrize("repeatable", [True, False])
@pytest.mark.parametrize("state", ["not_applied", "partial"])
def test_row2_and_3_failed(repeatable, state):
    got = reconcile_effect(claim("failed", repeatable), receipt(), live(state))
    expected = {"not_applied": ROW2, "partial": ROW3}[state]
    assert got == Decision(*expected)


@pytest.mark.parametrize("repeatable", [True, False])
def test_row8_9_10_outcome_live_conflict(repeatable):
    # done + not_applied, failed + applied, done + partial.
    for outcome, state in (("done", "not_applied"), ("failed", "applied"), ("done", "partial")):
        got = reconcile_effect(claim(outcome, repeatable), receipt(), live(state))
        assert got == Decision(HOLD, CONFLICT), (outcome, state)


@pytest.mark.parametrize("outcome", UNKNOWN)
@pytest.mark.parametrize("state", ["not_applied", "applied", "partial"])
def test_row4_5_6_unknown_repeatable(outcome, state):
    got = reconcile_effect(claim(outcome, True), receipt(), live(state))
    assert got == Decision(*ROW456[state])


@pytest.mark.parametrize("outcome", UNKNOWN)
@pytest.mark.parametrize("state", ["not_applied", "applied", "partial"])
def test_row4_5_6_unknown_repeatable_without_receipt(outcome, state):
    got = reconcile_effect(claim(outcome, True), None, live(state))
    assert got == Decision(*ROW456[state])


@pytest.mark.parametrize("outcome", ["done", "failed"])
@pytest.mark.parametrize("state", ["applied", "not_applied", "partial"])
def test_row13_receipt_absent_uses_the_same_rows(outcome, state):
    got = reconcile_effect(claim(outcome, True), None, live(state))
    if outcome == "done":
        expected = ROW1 if state == "applied" else None
    else:
        expected = {ROW2: "not_applied", ROW3: "partial"}.get(state)
    if expected is None:
        assert got == Decision(HOLD, CONFLICT)
    else:
        assert got == Decision(*expected)


@pytest.mark.parametrize("outcome", ["done", "failed", "unknown", None])
def test_row11_12_live_unavailable(outcome):
    got = reconcile_effect(claim(outcome, True), receipt(), None)
    assert got == Decision(HOLD, "live_unavailable")


# -------------------------------------------------------- row 7: the guard --

_ROW7_RECEIPTS = [
    pytest.param(None, id="absent"),
    pytest.param(receipt(), id="matching"),
    pytest.param(receipt(family="overseer"), id="mismatched"),
    pytest.param(["not", "a", "mapping"], id="non-mapping"),
    pytest.param(Boom(), id="accessor-raising"),
]

_ROW7_LIVES = [
    pytest.param(None, id="absent"),
    pytest.param(live("applied"), id="applied"),
    pytest.param(live("not_applied"), id="not_applied"),
    pytest.param(live("partial"), id="partial"),
    pytest.param(live("weird"), id="malformed"),
    pytest.param(live("applied", family="overseer"), id="mismatched"),
    pytest.param(["not", "a", "mapping"], id="non-mapping"),
    pytest.param(Boom(), id="accessor-raising"),
]


@pytest.mark.parametrize("outcome", UNKNOWN)
@pytest.mark.parametrize("rec", _ROW7_RECEIPTS)
@pytest.mark.parametrize("liv", _ROW7_LIVES)
def test_row7_unknown_non_idempotent_overrides_everything(outcome, rec, liv):
    """The early guard: no receipt and no live evidence can be inspected."""
    got = reconcile_effect(claim(outcome, False), rec, liv)
    assert got == Decision(HOLD, "unknown_non_idempotent")


# ------------------------------------------------------- malformed inputs --


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param({}, id="empty"),
        pytest.param({"family": "", "caller": CALLER, "action_id": ACTION_ID,
                      "outcome": "done", "repeatable": True}, id="empty-family"),
        pytest.param(claim(family=""), id="empty-family-2"),
        pytest.param(claim(caller=""), id="empty-caller"),
        pytest.param(claim(action_id=""), id="empty-action-id"),
        pytest.param(claim(family=7), id="non-string-family"),
        pytest.param(claim(caller=None), id="none-caller"),
        pytest.param(claim(action_id=["x"]), id="non-string-action-id"),
        pytest.param(claim(outcome="maybe"), id="bad-outcome"),
        pytest.param(claim(outcome=1), id="non-string-outcome"),
        pytest.param(claim(repeatable="yes"), id="repeatable-not-bool"),
        pytest.param(claim(repeatable=1), id="repeatable-int"),
        pytest.param(claim(repeatable=None), id="repeatable-none"),
        pytest.param({k: v for k, v in claim().items() if k != "repeatable"},
                     id="missing-repeatable"),
        pytest.param({k: v for k, v in claim().items() if k != "outcome"},
                     id="missing-outcome"),
    ],
)
def test_invalid_claim(bad):
    assert reconcile_effect(bad, receipt(), live("applied")) == Decision(HOLD, "invalid_claim")


def test_claim_outcome_unknown_and_none_are_equivalent():
    a = reconcile_effect(claim("unknown", True), receipt(), live("applied"))
    b = reconcile_effect(claim(None, True), receipt(), live("applied"))
    assert a == b == Decision(APPLIED, "live_applied")


@pytest.mark.parametrize("rec", [["nope"], "nope", 5, object()])
def test_invalid_receipt(rec):
    got = reconcile_effect(claim("done", True), rec, live("applied"))
    assert got == Decision(HOLD, "invalid_receipt")


@pytest.mark.parametrize(
    "rec",
    [
        pytest.param(receipt(family="overseer"), id="family"),
        pytest.param(receipt(action_id="b" * 32), id="action-id"),
        pytest.param(receipt(holder="someone-else"), id="holder"),
        pytest.param({"ok": True}, id="opaque"),
    ],
)
def test_receipt_mismatch(rec):
    got = reconcile_effect(claim("done", True), rec, live("applied"))
    assert got == Decision(HOLD, "receipt_mismatch")


@pytest.mark.parametrize("liv", [["nope"], "nope", 5, object()])
def test_invalid_live_non_mapping(liv):
    got = reconcile_effect(claim("done", True), receipt(), liv)
    assert got == Decision(HOLD, "invalid_live")


@pytest.mark.parametrize(
    "liv",
    [
        pytest.param(live("applied", family="overseer"), id="family"),
        pytest.param(live("applied", caller="someone-else"), id="caller"),
        pytest.param(live("applied", action_id="b" * 32), id="action-id"),
    ],
)
def test_live_mismatch(liv):
    got = reconcile_effect(claim("done", True), receipt(), liv)
    assert got == Decision(HOLD, "live_mismatch")


@pytest.mark.parametrize("state", ["weird", "APPLIED", "", "done"])
def test_invalid_live_state(state):
    got = reconcile_effect(claim("done", True), receipt(), live(state))
    assert got == Decision(HOLD, "invalid_live")


# ------------------------------------------------------------ precedence --


def test_receipt_error_wins_over_live_error():
    got = reconcile_effect(claim("done", True), ["nope"], Boom())
    assert got == Decision(HOLD, "invalid_receipt")


def test_live_correlation_wins_over_invalid_live_state():
    got = reconcile_effect(claim("done", True), receipt(), live("weird", family="overseer"))
    assert got == Decision(HOLD, "live_mismatch")


def test_receipt_mismatch_wins_over_live_mismatch():
    got = reconcile_effect(claim("done", True), receipt(holder="x"), live("applied", family="overseer"))
    assert got == Decision(HOLD, "receipt_mismatch")


def test_receipt_mismatch_wins_over_invalid_live_state():
    got = reconcile_effect(claim("done", True), receipt(holder="x"), live("weird"))
    assert got == Decision(HOLD, "receipt_mismatch")


# ------------------------------------------------------- accessor failures --


def test_receipt_accessor_failure_is_invalid_evidence():
    assert reconcile_effect(claim("done", True), Boom(), live("applied")) == Decision(
        HOLD, "invalid_evidence")


def test_live_accessor_failure_is_invalid_evidence():
    assert reconcile_effect(claim("done", True), receipt(), Boom()) == Decision(
        HOLD, "invalid_evidence")


def test_claim_accessor_failure_is_invalid_evidence():
    assert reconcile_effect(Boom(), receipt(), live("applied")) == Decision(
        HOLD, "invalid_evidence")


def test_claim_accessor_failure_is_invalid_claim():
    assert reconcile_effect(Boom(), receipt(), live("applied")) == Decision(
        HOLD, "invalid_claim")


# -------------------------------------------------------------- purity --


def test_equal_inputs_give_equal_decisions():
    args = (claim("unknown", True), receipt(), live("applied"))
    first = reconcile_effect(*args)
    second = reconcile_effect(*args)
    assert first == second


def test_inputs_are_not_mutated():
    c, r, l = claim("unknown", True), receipt(), live("partial")
    before = (copy.deepcopy(c), copy.deepcopy(r), copy.deepcopy(l))
    reconcile_effect(c, r, l)
    assert (c, r, l) == before


def test_a_raising_callable_receipt_value_is_never_invoked():
    def must_not_run():
        raise AssertionError("the receipt value was invoked")

    rec = receipt()
    rec["extra"] = must_not_run
    got = reconcile_effect(claim("done", True), rec, live("applied"))
    assert got == Decision(APPLIED, "live_applied")


def test_no_reason_message_contains_an_evidence_value():
    got = reconcile_effect(claim("unknown", False), receipt(), live("applied"))
    assert "infraops1-op" not in got.reason
    assert ACTION_ID not in got.reason
    assert FAMILY not in got.reason


def test_decision_is_a_frozen_dataclass_with_two_fields():
    d = Decision(HOLD, "invalid_claim")
    assert d.status == HOLD and d.reason == "invalid_claim"
    assert set(Decision.__dataclass_fields__) == {"status", "reason"}
    with pytest.raises(Exception):
        d.status = "other"


# ------------------------------------------------- the effect lease stays off --


def test_lease_flag_absent_does_not_change_the_decision(monkeypatch):
    monkeypatch.delenv("LH_HARNESS_EFFECT_LEASE_ENABLED", raising=False)
    got = reconcile_effect(claim("unknown", True), receipt(), live("applied"))
    assert got == Decision(APPLIED, "live_applied")


def test_lease_flag_set_does_not_change_the_decision(monkeypatch):
    monkeypatch.setenv("LH_HARNESS_EFFECT_LEASE_ENABLED", "1")
    got = reconcile_effect(claim("unknown", True), receipt(), live("applied"))
    assert got == Decision(APPLIED, "live_applied")


def test_is_enabled_is_never_called(monkeypatch):
    import lh_harness.effect_lease as effect_lease

    def must_not_run():
        raise AssertionError("effect_lease.is_enabled was called")

    monkeypatch.setattr(effect_lease, "is_enabled", must_not_run)
    got = reconcile_effect(claim("unknown", True), receipt(), live("applied"))
    assert got == Decision(APPLIED, "live_applied")


def test_the_module_does_not_import_the_lease_stack():
    import lh_harness.effect_reconciliation as mod

    source = open(mod.__file__, encoding="ascii").read()
    for forbidden in ("effect_lease", "restart_recovery", "lost_processes",
                      "import os", "environ", "getenv"):
        assert forbidden not in source, forbidden


def test_exports_exactly_the_public_names():
    import lh_harness.effect_reconciliation as mod

    assert set(mod.__all__) == {"APPLIED", "FAILED", "PARTIAL", "HOLD",
                                "Decision", "reconcile_effect"}


# ------------------------------------------------------------ the crashes --


def test_crash_before_the_effect():
    """The effect never ran and the outcome was never written."""
    got = reconcile_effect(claim("unknown", True), receipt(), live("not_applied"))
    assert got == Decision(FAILED, "live_not_applied")


def test_crash_after_the_effect_before_the_outcome_write():
    """The effect ran, then the process died before recording the outcome."""
    got = reconcile_effect(claim("unknown", True), receipt(), live("applied"))
    assert got == Decision(APPLIED, "live_applied")


def test_crash_between_partial_work_and_completion():
    got = reconcile_effect(claim("unknown", True), receipt(), live("partial"))
    assert got == Decision(PARTIAL, "live_partial")


def test_a_recorded_failure_never_authorizes_a_retry():
    """FAILED is accounting only; the answer is a status, never a retry."""
    got = reconcile_effect(claim("failed", True), receipt(), live("not_applied"))
    assert got == Decision(FAILED, "live_not_applied")
