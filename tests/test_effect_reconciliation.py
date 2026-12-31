"""The offline decision table for a claimed effect (easybutt0n-177, T5.4-A)."""
from __future__ import annotations
import copy
from collections.abc import Mapping
import pytest
from lh_harness.effect_reconciliation import (
    APPLIED, FAILED, HOLD, PARTIAL, Decision, reconcile_effect)
FAMILY = "infraops"
CALLER = "infraops1-op"
ACTION_ID = "a" * 32
UNKNOWN = ("unknown", None)
CONFLICT = "outcome_live_conflict"
BY_STATE = {"applied": (APPLIED, "live_applied"),
            "not_applied": (FAILED, "live_not_applied"),
            "partial": (PARTIAL, "live_partial")}
def claim(outcome="done", repeatable=True, **overrides):
    """One lease_action projection plus the repeatability declaration."""
    base = {"family": FAMILY, "caller": CALLER, "action_id": ACTION_ID,
            "outcome": outcome, "repeatable": repeatable}
    base.update(overrides)
    return base
def receipt(**overrides):
    """The acceptance receipt minted by LeaseGate.check."""
    base = {"ok": True, "action_id": ACTION_ID, "family": FAMILY,
            "holder": CALLER, "epoch": 1, "accepted_at": 0.0}
    base.update(overrides)
    return base
def live(state, **overrides):
    """One adapter-produced exact read for the same claim."""
    base = {"family": FAMILY, "caller": CALLER, "action_id": ACTION_ID, "state": state}
    base.update(overrides)
    return base
class Boom(Mapping):
    """A mapping whose every access raises."""
    def __getitem__(self, key):
        raise RuntimeError("evidence accessor exploded")
    def __iter__(self):
        return iter(())
    def __len__(self):
        return 0
CONSISTENT = {"done": {"applied": (APPLIED, "live_applied")},
              "failed": {"not_applied": (FAILED, "live_not_applied"),
                         "partial": (PARTIAL, "live_partial")}}
KNOWN = [(o, r, st, *CONSISTENT[o].get(st, (HOLD, CONFLICT)))
         for o in CONSISTENT for r in (True, False)
         for st in ("applied", "not_applied", "partial")]
UNKNOWN_ROWS = [("not_applied", FAILED, "live_not_applied"),
                ("applied", APPLIED, "live_applied"),
                ("partial", PARTIAL, "live_partial")]
RECEIPT_BAD = [("family", "overseer", "receipt-family"),
               ("action_id", "b" * 32, "receipt-action-id"),
               ("holder", "someone-else", "receipt-holder")]
LIVE_BAD = [("family", "overseer", "live-family"),
            ("caller", "someone-else", "live-caller"),
            ("action_id", "b" * 32, "live-action-id")]
LIVE_WRONG = [("weird", "live-weird"), ("APPLIED", "live-upper"),
              ("", "live-empty"), ("done", "live-done")]
NOT_MAPPING = [["nope"], "nope", 5]
EVIDENCE = [pytest.param(receipt(**{k: v}), live("applied"), "receipt_mismatch", id=i)
            for k, v, i in RECEIPT_BAD]
EVIDENCE += [pytest.param({"ok": True}, live("applied"), "receipt_mismatch", id="opaque-receipt")]
EVIDENCE += [pytest.param(receipt(), live("applied", **{k: v}), "live_mismatch", id=i)
             for k, v, i in LIVE_BAD]
EVIDENCE += [pytest.param(o, live("applied"), "invalid_receipt", id=f"receipt-{i}")
             for i, o in enumerate(NOT_MAPPING)]
EVIDENCE += [pytest.param(receipt(), o, "invalid_live", id=f"live-{i}")
             for i, o in enumerate(NOT_MAPPING)]
EVIDENCE += [pytest.param(receipt(), live(s), "invalid_live", id=i) for s, i in LIVE_WRONG]
EVIDENCE += [pytest.param(Boom(), live("applied"), "invalid_evidence", id="receipt-raises"),
             pytest.param(receipt(), Boom(), "invalid_evidence", id="live-raises")]
EVIDENCE += [pytest.param(["nope"], Boom(), "invalid_receipt", id="receipt-before-live"),
             pytest.param(Boom(), Boom(), "invalid_evidence", id="receipt-accessor-first")]
EVIDENCE += [pytest.param(receipt(), live("weird", family="overseer"), "live_mismatch", id="live-correlation-before-state"),
             pytest.param(receipt(holder="x"), live("applied", family="overseer"), "receipt_mismatch", id="receipt-before-live-mismatch"),
             pytest.param(receipt(holder="x"), live("weird"), "receipt_mismatch", id="receipt-before-invalid-state")]
ROW7_RECEIPTS = [pytest.param(None, id="absent"), pytest.param(receipt(), id="matching"),
                 pytest.param(receipt(family="overseer"), id="mismatched"),
                 pytest.param(["not", "a", "mapping"], id="non-mapping"),
                 pytest.param(Boom(), id="accessor-raising")]
ROW7_LIVES = [pytest.param(None, id="absent"), pytest.param(live("applied"), id="applied"),
              pytest.param(live("not_applied"), id="not_applied"),
              pytest.param(live("partial"), id="partial"),
              pytest.param(live("weird"), id="malformed"),
              pytest.param(live("applied", family="overseer"), id="mismatched"),
              pytest.param(["not", "a", "mapping"], id="non-mapping"),
              pytest.param(Boom(), id="accessor-raising")]
BAD_VALUES = (("family", ("", 7)), ("caller", ("", None)),
              ("action_id", ("", ["x"])), ("outcome", ("maybe", 1)),
              ("repeatable", ("yes", 1, None)))
BAD_CLAIMS = [pytest.param({}, id="empty")]
BAD_CLAIMS += [pytest.param(claim(**{k: v}), id=f"{k}-{v}")
               for k, vs in BAD_VALUES for v in vs]
BAD_CLAIMS += [pytest.param({k: v for k, v in claim().items() if k != key},
                id=f"missing-{key}") for key in ("outcome", "repeatable")]
@pytest.mark.parametrize("outcome,repeatable,state,status,reason", KNOWN)
@pytest.mark.parametrize("with_receipt", [True, False])
def test_known_outcome_rows(outcome, repeatable, state, status, reason, with_receipt):
    """Rows 1 to 3, 8 to 10 and 13: a receipt is optional."""
    got = reconcile_effect(claim(outcome, repeatable),
                           receipt() if with_receipt else None, live(state))
    assert got == Decision(status, reason)
@pytest.mark.parametrize("outcome", UNKNOWN)
@pytest.mark.parametrize("state,status,reason", UNKNOWN_ROWS)
@pytest.mark.parametrize("with_receipt", [True, False])
def test_unknown_repeatable_rows(outcome, state, status, reason, with_receipt):
    """Rows 4 to 6 are the three crashes; each is a status, never a retry."""
    got = reconcile_effect(claim(outcome, True),
                           receipt() if with_receipt else None, live(state))
    assert got == Decision(status, reason)
@pytest.mark.parametrize("outcome", ["done", "failed", "unknown", None])
def test_row11_12_live_unavailable(outcome):
    assert reconcile_effect(claim(outcome, True), receipt(), None) == Decision(HOLD, "live_unavailable")
@pytest.mark.parametrize("state,status,reason", UNKNOWN_ROWS)
def test_the_three_crashes(state, status, reason):
    """Rows 4 to 6 are the three crashes; each is a status, never a retry."""
    assert reconcile_effect(claim("unknown", True), receipt(), live(state)) == Decision(status, reason)
@pytest.mark.parametrize("rec,liv,reason", EVIDENCE)
def test_evidence_rows(rec, liv, reason):
    """Rows 14 to 19 and both precedence cases."""
    assert reconcile_effect(claim("done", True), rec, liv) == Decision(HOLD, reason)
@pytest.mark.parametrize("outcome", UNKNOWN)
@pytest.mark.parametrize("rec", ROW7_RECEIPTS)
@pytest.mark.parametrize("liv", ROW7_LIVES)
def test_row7_unknown_non_idempotent_overrides_everything(outcome, rec, liv):
    """The early guard: no receipt and no live evidence can be inspected."""
    assert reconcile_effect(claim(outcome, False), rec, liv) == Decision(HOLD, "unknown_non_idempotent")
@pytest.mark.parametrize("bad", BAD_CLAIMS)
def test_invalid_claim(bad):
    assert reconcile_effect(bad, receipt(), live("applied")) == Decision(HOLD, "invalid_claim")
def test_claim_outcome_unknown_and_none_are_equivalent():
    a = reconcile_effect(claim("unknown", True), receipt(), live("applied"))
    assert a == reconcile_effect(claim(None, True), receipt(), live("applied")) == Decision(APPLIED, "live_applied")
def test_claim_accessor_failure_is_invalid_evidence():
    assert reconcile_effect(Boom(), receipt(), live("applied")) == Decision(HOLD, "invalid_evidence")
def test_equal_inputs_give_equal_decisions():
    args = (claim("unknown", True), receipt(), live("applied"))
    assert reconcile_effect(*args) == reconcile_effect(*args)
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
    assert reconcile_effect(claim("done", True), rec, live("applied")) == Decision(APPLIED, "live_applied")
def test_no_reason_message_contains_an_evidence_value():
    got = reconcile_effect(claim("unknown", False), receipt(), live("applied"))
    assert CALLER not in got.reason
    assert ACTION_ID not in got.reason
    assert FAMILY not in got.reason
def test_decision_is_a_frozen_dataclass_with_two_fields():
    d = Decision(HOLD, "invalid_claim")
    assert d.status == HOLD and d.reason == "invalid_claim"
    assert set(Decision.__dataclass_fields__) == {"status", "reason"}
    with pytest.raises(Exception):
        d.status = "other"
@pytest.mark.parametrize("flag", [None, "1"])
def test_the_lease_flag_does_not_change_the_decision(monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv("LH_HARNESS_EFFECT_LEASE_ENABLED", raising=False)
    else:
        monkeypatch.setenv("LH_HARNESS_EFFECT_LEASE_ENABLED", flag)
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
    assert set(mod.__all__) == {"APPLIED", "FAILED", "PARTIAL", "HOLD", "Decision", "reconcile_effect"}
class _Liar(str):
    """A str subclass: its own ``__eq__`` runs before ``str.__eq__``."""
    def __eq__(self, other):
        return True
    def __hash__(self):
        return 0
class _DoneNotUnknown(_Liar):
    """Textually ``unknown``, but equal to ``done`` and not to ``unknown``."""
    def __eq__(self, other):
        return other == "done"
class _NotStr:
    """No ``str`` at all: equal to one chosen word, hashes like it."""
    def __init__(self, word):
        self.word = word
    def __eq__(self, other):
        return other == self.word
    def __hash__(self):
        return hash(self.word)
# A str subclass is an accessor error; a non-str is masked, so a wrong value
# keeps its plain reason.
def _reason(klass, plain):
    return "invalid_evidence" if klass is _Liar else plain
@pytest.mark.parametrize("klass", [_Liar, _NotStr])
def test_only_exact_types_are_compared_outcome(klass):
    """8254480107 c1 / 8254698078 r1: an outcome that claims to be done."""
    liar = _DoneNotUnknown("unknown") if klass is _Liar else _NotStr("done")
    got = reconcile_effect(claim(outcome=liar, repeatable=False), receipt(), live("applied"))
    assert got == Decision(HOLD, _reason(klass, "invalid_claim"))
@pytest.mark.parametrize("klass", [_Liar, _NotStr])
def test_only_exact_types_are_compared_state(klass):
    """8254480107 c2 / 8254698078 r2: a state equal to a state must not raise."""
    got = reconcile_effect(claim("failed"), receipt(), live(klass("applied")))
    assert got == Decision(HOLD, _reason(klass, "invalid_live"))
@pytest.mark.parametrize("klass", [_Liar, _NotStr])
@pytest.mark.parametrize("where,key", [("claim", "action_id"), ("claim", "family"),
                                       ("receipt", "action_id"), ("receipt", "holder"), ("receipt", "family"),
                                       ("live", "action_id"), ("live", "family"), ("live", "caller")])
def test_only_exact_types_are_compared_correlation(klass, where, key):
    """8254480107 c3 / 8254698078 r3: a foreign key that lies must not correlate."""
    good = {"holder": CALLER, "caller": CALLER}.get(key, FAMILY if key == "family" else ACTION_ID)
    poisoned = {where: {key: klass(good)}}
    c, r, l = claim(**poisoned.get("claim", {})), receipt(**poisoned.get("receipt", {})), \
        live("applied", **poisoned.get("live", {}))
    plain = {"claim": "invalid_claim", "receipt": "receipt_mismatch", "live": "live_mismatch"}[where]
    assert reconcile_effect(c, r, l) == Decision(HOLD, _reason(klass, plain))
@pytest.mark.parametrize("where,key,value,reason", [
    ("claim", "outcome", 1, "invalid_claim"), ("claim", "family", ["x"], "invalid_claim"),
    ("claim", "action_id", b"a" * 32, "invalid_claim"), ("live", "state", b"applied", "invalid_live")])
def test_plain_wrong_values_keep_their_reason(where, key, value, reason):
    """int, list and bytes keep the reasons they had before this change."""
    c, l = (claim(**{key: value}), live("applied")) if where == "claim" else (claim(), live(value))
    assert reconcile_effect(c, receipt(), l) == Decision(HOLD, reason)
def test_a_recorded_failure_never_authorizes_a_retry():
    """FAILED is accounting only."""
    assert reconcile_effect(claim("failed", True), receipt(), live("not_applied")) == Decision(FAILED, "live_not_applied")
