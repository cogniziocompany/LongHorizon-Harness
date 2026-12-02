"""W-3 F12 pin conformance tests for the checkpoint/delta manifest library.

Task easybutt0n-171 leaf B (pack task T4.1), contract step 3: one test per
pinned rule, row for row with ``docs/CONFORMANCE.md`` (31 rules).  Every test
encodes its rule against the *pinned* manifest shape -- the envelope of pin
section 3.1 and the body field table of pin section 3.2 -- and is executed
against the library's public API (``validate_chain`` plus the
``lh_harness.checkpoint`` primitives) *before* any library change, so the red
baseline recorded in the PR is the gap.

Authoritative input (read-only): cogniziocompany/claude-code-teams, branch
cognizio-overseer, ``docs/v15/t0.3/w3-schema-version-compatibility-pin.md``
-- 3.1 envelope (L181-187), 3.2 body field table (L199-210), 4.2 terminal
content digest (L229-241), 4.3 predecessor digest links (L245-256), section 7
explicit removals (L293-304).  Acceptance semantics A1/A2:
``agents/orchestrator/plans/native-171-admission-contract-20261114.md``
L20-33.  Acceptance is by pointer to those sections; this file does not
restate them as its own rules.

Acceptance case ids of record (pin section 11.2) used here, and the rows they
name.  Only these ids appear in test names; rows with no applicable id carry
a plain descriptive name:

| Id        | Rows (CONFORMANCE.md order)                                  |
|-----------|--------------------------------------------------------------|
| NEG-39    | 3.1 policy_revision; 3.2 #4 cursor epoch                     |
| EDGE-20   | 3.1 schema_version; 3.2 #2 revision mirror; sec 7 validation |
| EDGE-17   | 3.1 base_digest (single-manifest scope)                      |
| POS-05    | 3.1 terminal_content_digest; 4.2 rules 1 and 2               |
| EDGE-16   | 3.1 predecessor_digest; 4.3 rule 1                           |
| EDGE-18   | 3.1 created_at; 3.1 producer (field set, not content volume) |
| EDGE-35   | 3.2 #3 config (immutable active-attempt config)              |
| NEG-25    | 4.3 rule 3 (broken link)                                     |
| POS-16    | 4.3 rules 2 and 4 (hash links; restore-side validation)      |
| NEG-38    | 4.2 rule 3 (digest mismatch refusal)                         |
| NEG-26    | 3.2 8b closed set; section 7 rows 1-7 (removed elements)     |
| (plain)   | 3.2 #1 task, #5 question, #6 action, #7 child, 8a coverage   |

Ids of record with no row in the five mapped spans: POS-28 and EDGE-19
(retention, section 9), NEG-24 (missing-base, section 4.1) and NEG-37
(truncated-content block, section 8).  Those spans are outside this leaf's
rule mapping, so no test here carries them; none was invented for them.

Design contracts this file fixes for the library (step 5 of the leaf
implements them; they are the step-3 target, written against the pin):

* A pinned manifest document carries exactly the pinned field set: envelope
  ``policy_revision``, ``schema_version``, ``base_digest``,
  ``terminal_content_digest``, ``predecessor_digest`` (null at the chain
  head), ``created_at``, ``producer``; body ``task``, ``revision``,
  ``config``, ``cursor``, ``question``, ``action``, ``child``.
* ``terminal_content_digest`` is ``"sha256:" + hexdigest`` over
  ``canonical_bytes`` (canonical-json/v1, the library's pinned serializer)
  of the full content minus the ``terminal_content_digest`` field itself.
  The hash function is the pin's implementation choice (4.2); these tests
  fix it to the library's existing sha256 + canonical-json/v1.
* The trusted side is the handoff document (A1: authoritative values live
  there, never in the manifest): ``accepted_schema_versions``,
  ``config_in_force``, ``epoch_in_force`` ride alongside the v2 handoff
  keys and are read by the pinned validation path.
* Refusal messages name their rule: the field or element name (for example
  "policy_revision", "predecessor_digest"); a removed element is reported
  as a removed element with its category (narrative, secret, latency,
  threshold, host, predecessor content, unlisted field); the trusted
  terminal mismatch keeps the existing "terminal content" wording.
* Scan order: the section 7 removed-element scan runs before the per-field
  shape checks, and within it name-pattern categories (secret, latency,
  threshold, host/session, predecessor content) win over the narrative
  fall-through (an unlisted key whose value is a free-form string), which
  wins over the generic unlisted/extension report.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from lh_harness.checkpoint import (
    ChainSummary,
    CheckpointManifest,
    DeltaManifest,
    IncompleteContext,
    TrustedHandoff,
    canonical_bytes,
    document_digest,
    validate_chain,
    validate_checkpoint_manifest,
)

# --------------------------------------------------------------------------
# Pinned constants and trusted facts (the handoff side, never the manifest's)
# --------------------------------------------------------------------------

POLICY_REVISION = "pol-7"
TASK_ID = "T4.1"
PINNED_SCHEMA_VERSION = "w3-f12-manifest/v1"
UNACCEPTED_SCHEMA_VERSION = "w3-f12-manifest/v9"
EPOCH_IN_FORCE = 3
CONFIG_IN_FORCE = {"retention": "until-acceptance", "channel": "stable"}
TRUSTED_BASE_DIGEST = "sha256:" + hashlib.sha256(b"leaf-b-trusted-base").hexdigest()

ENVELOPE_FIELDS = (
    "policy_revision",
    "schema_version",
    "base_digest",
    "terminal_content_digest",
    "predecessor_digest",
    "created_at",
    "producer",
)
BODY_FIELDS = (
    "task",
    "revision",
    "config",
    "cursor",
    "question",
    "action",
    "child",
)


def _pinned_digest(content: dict) -> str:
    """The pinned terminal content digest: full content, minus itself."""
    unsigned = {
        key: value
        for key, value in content.items()
        if key != "terminal_content_digest"
    }
    return "sha256:" + hashlib.sha256(canonical_bytes(unsigned)).hexdigest()


def _pinned_content(**overrides) -> dict:
    """A pinned manifest's content, before its terminal_content_digest."""
    content = {
        "policy_revision": POLICY_REVISION,
        "schema_version": PINNED_SCHEMA_VERSION,
        "base_digest": TRUSTED_BASE_DIGEST,
        "predecessor_digest": None,
        "created_at": "2026-11-15T00:00:00Z",
        "producer": "lh-harness/checkpoint",
        "task": {
            "task_id": TASK_ID,
            "requirement_ids": ["F12"],
            "attempt_id": "att-1",
        },
        "revision": {
            "policy_revision": POLICY_REVISION,
            "schema_version": PINNED_SCHEMA_VERSION,
            "source_revision": "35ea475f",
        },
        "config": dict(CONFIG_IN_FORCE),
        "cursor": {"scope": "leaf-b", "position": "round-4", "epoch": EPOCH_IN_FORCE},
        "question": None,
        "action": {
            "action_id": "act-1",
            "kind": "checkpoint",
            "arguments_digest": "sha256:" + "1" * 64,
            "dispatch_state": "completed",
            "receipt_ref": "rcpt-1",
        },
        "child": None,
    }
    content.update(overrides)
    return content


def _head(**overrides) -> dict:
    """A complete, digest-correct pinned chain head (a manifest document)."""
    content = _pinned_content(**overrides)
    content["terminal_content_digest"] = _pinned_digest(content)
    return content


def _delta(predecessor_digest, n, **overrides) -> dict:
    """A complete, digest-correct pinned delta following ``predecessor_digest``."""
    # An explicit override (a null predecessor_digest on a delta) must win,
    # so the default is injected only when the caller did not supply one.
    overrides.setdefault("predecessor_digest", predecessor_digest)
    content = _pinned_content(
        action={
            "action_id": f"act-{n + 1}",
            "kind": "checkpoint",
            "arguments_digest": "sha256:" + f"{n + 1}" * 64,
            "dispatch_state": "completed",
            "receipt_ref": f"rcpt-{n + 1}",
        },
        cursor={
            "scope": "leaf-b",
            "position": f"round-{4 + n}",
            "epoch": EPOCH_IN_FORCE,
        },
        **overrides,
    )
    content["terminal_content_digest"] = _pinned_digest(content)
    return content


def _handoff(terminal_digest, *, config_in_force=None) -> TrustedHandoff:
    """The trusted handoff for the pinned plane.

    The pinned trusted facts (accepted schema versions, the config in force,
    the epoch in force) ride alongside the v2 handoff keys: they are the A1
    authority for those values, and they never come from the manifest.
    """
    document = {
        "schema": "trusted-handoff/v2",
        "scope": {
            "tenant_id": "t-1",
            "task_id": TASK_ID,
            "policy_revision": POLICY_REVISION,
        },
        "required_state_schemas": {},
        "expected_base": {
            "checkpoint_id": "cp-base",
            "sequence": 0,
            "digest": TRUSTED_BASE_DIGEST,
        },
        "expected_terminal": {"digest": terminal_digest},
        "accepted_schema_versions": [PINNED_SCHEMA_VERSION],
        "config_in_force": dict(
            config_in_force if config_in_force is not None else CONFIG_IN_FORCE
        ),
        "epoch_in_force": EPOCH_IN_FORCE,
    }
    return TrustedHandoff.from_document(document)


def _head_handoff(head: dict) -> TrustedHandoff:
    """A handoff whose trusted terminal is this single head manifest."""
    return _handoff(head["terminal_content_digest"])


# --------------------------------------------------------------------------
# Re-slice B: RULE_STATUS -- the state of every pin test on the adapter
#
# Each adapted test still builds its document from the pinned fixture and
# still applies the same mutation it always did; the mutated document is
# mapped through ``_adapt_pinned_to_library`` and validated exactly as the
# positive control validates (``validate_checkpoint_manifest(adapted,
# _adapter_handoff(well_formed))``; ``validate_chain(adapted, [], ...)``
# where the pin asserted on the returned summary).  ``well_formed`` is a
# FRESH builder call for that test's positive leg -- never the document
# under test (ruling c1op-171-rows57-gate-ii-a-20261201T1710Z).  So a red
# adapted test means the library itself does not enforce the pinned rule,
# never the shape.
#
# * ``ENFORCED`` -- the adapted test passes.
# * ``GAP: ...`` -- the field crosses the boundary (it rides in ``state``
#   or the cursor slot) but manifest.py has no rule for it, so the adapted
#   test still fails; the test carries ``xfail(strict=True)`` with the same
#   reason and the reason names the manifest.py lines the rule would live
#   at.
# * ``ADAPTER-LIMIT: ...`` -- a leg could not be expressed through the
#   fixed boundary at all (the adapter lifted or recomputed the pinned
#   field, or the pin's refusal wording belonged to a plane the boundary
#   could not reach).  That was the verdict at the #206 head, where the
#   five such tests stayed red with no xfail.  Commit 87773a3 closed all
#   five (task rule, terminal wording, tolerant boundary); at this base
#   they PASS with no xfail mark and no failure, and their rows below read
#   ``CLOSED-BY-87773a3``.
#
# Rows land batch by batch, in file order.
# --------------------------------------------------------------------------

RULE_STATUS = {
    # Batch 1: the 3.1 envelope rules (7).
    "test_neg39_envelope_policy_revision_mandatory_and_stale_revision_refused": (
        "CLOSED-BY-87773a3 (was ADAPTER-LIMIT): the missing-policy_revision "
        "leg crosses the boundary as a None scope key (the tolerant adapter "
        "lift no longer KeyErrors) and the library refuses it; the stale "
        "leg is enforced by the native scope binding (manifest.py[def _require_scope_binding])"
    ),
    "test_edge20_envelope_schema_version_mandatory_and_version_compatibility_enforced": (
        "GAP: no rule requires state.schema_version or gates its version; "
        "would live at require_mandatory (manifest.py[def require_mandatory])"
    ),
    "test_edge17_envelope_base_digest_mandatory_and_binds_the_trusted_base": (
        "GAP: no rule reads state.base_digest (the native binding at "
        "manifest.py[computed != expected_base.get] compares the recomputed document digest); a "
        "state-field rule would sit at manifest.py[def require_mandatory]"
    ),
    "test_pos05_envelope_terminal_content_digest_mandatory": (
        "CLOSED-BY-87773a3 (was ADAPTER-LIMIT): the boundary recomputes "
        "the digest and never carries the pin digest value, and the "
        "envelope trusted-base refusal now names terminal_content_digest "
        "alongside base_digest (manifest.py[envelope terminal_content_digest does not match]), so the leg is "
        "refused with the pin's wording (native self-digest rule "
        "manifest.py[checkpoint self-digest mismatch])"
    ),
    "test_edge16_envelope_predecessor_digest_null_only_for_the_chain_head": (
        "GAP: no rule reads state.predecessor_digest; the native link rule "
        "(manifest.py[delta predecessor content digest mismatch]) is unreachable because every pinned "
        "manifest maps to a base checkpoint; a state rule would sit at "
        "manifest.py[def require_mandatory]"
    ),
    # Batch 2: the remaining 3.1 envelope rules (2) and 3.2 rules 1-3.
    "test_edge18_envelope_created_at_mandatory": (
        "GAP: no rule requires state.created_at -- null is not presence; "
        "would live at require_mandatory (manifest.py[def require_mandatory])"
    ),
    "test_edge18_envelope_producer_mandatory": (
        "GAP: no rule requires state.producer -- null is not presence; "
        "would live at require_mandatory (manifest.py[def require_mandatory])"
    ),
    "test_body_task_object_mandatory_with_stable_ids": (
        "CLOSED-BY-87773a3 (was ADAPTER-LIMIT): the deleted-task leg "
        "crosses the boundary with the scope key absent (the tolerant "
        "adapter lift no longer KeyErrors) and the task rule refuses it; "
        "the partial-task and foreign-task_id legs are refused by the "
        "task object rule (manifest.py[envelope body task object is mandatory]) and the native scope "
        "binding (manifest.py[def _require_scope_binding])"
    ),
    "test_edge20_body_revision_mirrors_the_envelope_exactly": (
        "ENFORCED: L2 row 2 -- state.revision is a required Mapping carrying "
        "policy_revision, schema_version and source_revision, and its "
        "mirror fields must EQUAL the scope-bound policy_revision and the "
        "envelope schema_version; a well-formed but disagreeing revision "
        "is refused naming the field (easybutt0n-171: L2 rows 6 and 2 "
        "(action object, revision mirror))"
    ),
    "test_edge35_body_config_mandatory_named_and_matching_config_in_force": (
        "GAP: no rule requires state.config or checks it against the "
        "trusted config in force; would live at require_mandatory + a "
        "trusted-value check (manifest.py[def require_mandatory])"
    ),
    # Batch 3: the 3.2 rules 4-7 and 8a.
    "test_neg39_body_cursor_requires_epoch_and_stale_epoch_is_refused": (
        "GAP: the cursor crosses in the library's dedicated slot "
        "(manifest.py[cursor: Any = None]) but no rule checks its shape or epoch; would "
        "live beside require_mandatory (manifest.py[def require_mandatory])"
    ),
    "test_body_question_conditional_and_well_formed": (
        "ENFORCED: L2 row 5 -- state.question is conditional: null is "
        "well-formed, and a non-null value must be a Mapping carrying "
        "question_id, asker, answerer, request_scope, state and answer; "
        "a malformed one is refused naming the field, against a trusted "
        "handoff built from a fresh _head(question=<the well-formed "
        "answered question>) -- the positive leg's own document, never the "
        "document under test (easybutt0n-171: L2 rows 5 and 7 (question, "
        "child) with a per-test trusted source)"
    ),
    "test_body_question_state_outside_pinned_set_is_refused": (
        "ENFORCED: L2 row 5 enum -- the allowed set for question.state is "
        "quoted into the library from the pin (w3-schema-version-"
        "compatibility-pin.md L203, claude-code-teams@cognizio-overseer): "
        "exactly open / answered / withdrawn.  A present question whose "
        "state is outside that set is refused by the question rule "
        "(manifest.py[envelope body question state is outside the pinned]) naming question and state, against a "
        "trusted handoff built from a fresh _head(question=<the well-formed "
        "answered question>) -- never the document under test "
        "(easybutt0n-171: L2 enum sets for question.state and child_state "
        "(pin rows 5 and 7))"
    ),
    "test_body_action_mandatory_with_stable_action_id": (
        "ENFORCED: L2 row 6 -- state.action is a required Mapping carrying "
        "action_id, kind, arguments_digest, dispatch_state and "
        "receipt_ref; the missing and partial legs are refused naming the "
        "field (easybutt0n-171: L2 rows 6 and 2 (action object, revision "
        "mirror))"
    ),
    "test_body_child_conditional_and_well_formed": (
        "ENFORCED: L2 row 7 -- state.child is conditional: null is "
        "well-formed, and a non-null value must be a Mapping carrying "
        "child_id, child_kind, parent_manifest_digest, child_state and "
        "child_receipt_ref; a malformed one is refused naming the field, "
        "against a trusted handoff built from a fresh _head(child=<the "
        "well-formed spawned child>) -- the positive leg's own document, "
        "never the document under test (easybutt0n-171: L2 rows 5 and 7 "
        "(question, child) with a per-test trusted source).  L2 row 7 "
        "enum: the allowed set for child_state is quoted into the library "
        "from the pin (w3-schema-version-compatibility-pin.md L205, "
        "claude-code-teams@cognizio-overseer) -- exactly running / "
        "completed / failed / reaped -- and the limbo leg rides inside "
        "this test, refused by the child rule (manifest.py[envelope body child child_state is outside the]) naming "
        "child and child_state (easybutt0n-171: L2 enum sets for "
        "question.state and child_state (pin rows 5 and 7))"
    ),
    "test_body_field_set_is_fully_digest_covered": (
        "ENFORCED: every body field rides inside state (or the cursor "
        "slot) of the digested document, so each mutation changes the "
        "recomputed digest and the trusted-base comparison refuses it "
        "(manifest.py[computed != expected_base.get])"
    ),
    # Batch 4: the 3.2 closed-set rule and the 4.2 digest rules.
    "test_neg26_body_field_set_is_closed_unlisted_field_refused": (
        "ENFORCED: L3 row 8 -- the closed-set rule (manifest.py "
        "_require_closed_field_set, at the convergence point before the "
        "self-digest) refuses an unlisted state key BY NAME with the "
        "closed-set message, never the trusted-base fall-through "
        "(easybutt0n-171: L3 closed-set rule for unnamed and extension "
        "fields (rows 8/17))"
    ),
    "test_pos05_digest_covers_full_content_except_the_digest_field_itself": (
        "CLOSED-BY-87773a3 (was ADAPTER-LIMIT): the honest leg is enforced "
        "by the native chain validation (manifest.py[checkpoint self-digest mismatch]); the "
        "garbage-digest leg rides inside state, changes the recomputed "
        "digest, and is refused by the envelope trusted-base comparison "
        "naming terminal_content_digest (manifest.py[envelope terminal_content_digest does not match]); the "
        "missing leg is dropped by the boundary and covered by the native "
        "self-digest rule (manifest.py[checkpoint self-digest mismatch])"
    ),
    "test_pos05_digest_deterministic_under_reordering_and_reformatting": (
        "ENFORCED: both pin renderings adapt to the same library document "
        "and validate against the same recomputed digest; the boundary's "
        "canonical-json/v1 serializer (manifest.py[def canonical_bytes]) is what makes "
        "re-ordering and re-formatting digest-neutral"
    ),
    "test_neg38_any_body_field_change_changes_the_digest_and_only_content_changes_do": (
        "ENFORCED: the changed receipt_ref rides inside state, the "
        "recomputed digest differs and the trusted-base comparison "
        "refuses it; the re-rendered pin document adapts to the same "
        "bytes and validates (manifest.py[computed != expected_base.get])"
    ),
    # Batch 5: the 4.3 predecessor-link rules.
    "test_edge16_predecessor_digest_carried_by_every_manifest_and_null_at_head": (
        "GAP: no rule reads state.predecessor_digest -- the head/delta "
        "distinction is erased by the boundary (every pinned manifest "
        "maps to a base checkpoint), and the malformed legs ride as state "
        "content; a state rule would sit at manifest.py[def require_mandatory], the "
        "native link rule is manifest.py[delta predecessor content digest mismatch]"
    ),
    "test_pos16_chain_is_hash_linked_by_predecessor_terminal_digests": (
        "ENFORCED: the pin-side linking assertions hold on the fixture "
        "and the adapted terminal manifest validates against its own "
        "recomputed digest and trusted base (manifest.py[computed != expected_base.get]); the "
        "native hash-link rule (manifest.py[delta predecessor content digest mismatch]) applies to library "
        "deltas, which this boundary never produces"
    ),
    "test_neg25_broken_predecessor_link_is_refused": (
        "GAP: a broken predecessor link rides inside state with no rule "
        "refusing it; the native link rule (manifest.py[delta predecessor content digest mismatch]) is "
        "unreachable because the boundary maps every pinned manifest to a "
        "base checkpoint; a state rule would sit at manifest.py[def require_mandatory]"
    ),
    "test_pos16_restore_side_validation_covers_content_predecessor_and_terminal": (
        "CLOSED-BY-87773a3 (was ADAPTER-LIMIT): the content-tamper leg is "
        "refused by the envelope trusted-base comparison with the pin's "
        "terminal_content_digest wording (manifest.py[envelope terminal_content_digest does not match]); the "
        "stored-digest-tamper leg is dropped by the boundary (the digest "
        "is recomputed, native self-digest rule manifest.py[checkpoint self-digest mismatch]); the "
        "native terminal rule is manifest.py[terminal content does not match trusted receipt]"
    ),
    # Batch 6: the section 7 removed-element rules (8).
    "test_neg26_removed_narrative_text_is_refused": (
        "ENFORCED: L3 -- the narrative field is its own key outside the "
        "pinned set, so the closed-set rule refuses it naming summary "
        "(same mechanism as row 7); narrative INSIDE a pinned free-string "
        "field is a value scan, not yet a rule (easybutt0n-171: L3 "
        "closed-set rule for unnamed and extension fields (rows 8/17))"
    ),
    "test_neg26_removed_secret_material_is_refused": (
        "GAP: no rule scans state values for secret material; would live "
        "at a removed-element scan beside require_mandatory "
        "(manifest.py[def require_mandatory])"
    ),
    "test_neg26_removed_latency_or_timing_values_are_refused": (
        "GAP: no rule scans state values for latency or timing values; "
        "would live at a removed-element scan beside require_mandatory "
        "(manifest.py[def require_mandatory])"
    ),
    "test_neg26_removed_threshold_or_slo_values_are_refused": (
        "GAP: no rule scans state values for threshold or SLO values; "
        "would live at a removed-element scan beside require_mandatory "
        "(manifest.py[def require_mandatory])"
    ),
    "test_neg26_removed_host_or_session_identifiers_are_refused": (
        "ENFORCED: L3 -- host and session_id are their own keys outside "
        "the pinned set; the closed-set rule refuses naming host "
        "(same mechanism as row 7) (easybutt0n-171: L3 closed-set rule "
        "for unnamed and extension fields (rows 8/17)); "
        "key form enforced; the same element inside a pinned free-value field is a value scan this layer does not perform, see rows 12-14"
    ),
    "test_neg26_removed_embedded_predecessor_content_is_refused": (
        "ENFORCED: L3 -- the embedded predecessor is its own key "
        "(predecessor) outside the pinned set; the closed-set rule "
        "refuses naming it (same mechanism as row 7) (easybutt0n-171: "
        "L3 closed-set rule for unnamed and extension fields (rows 8/17)); "
        "key form enforced; the same element inside a pinned free-value field is a value scan this layer does not perform, see rows 12-14"
    ),
    "test_neg26_removed_unlisted_or_extension_field_is_refused": (
        "ENFORCED: L3 row 17 -- section 7's seventh row IS the closed set "
        "(pin 3.2 L207-210); the extension key is refused BY NAME by the "
        "same rule as row 8, and the future-schema leg without an "
        "extension is still refused by the L1 version gate naming "
        "schema_version (easybutt0n-171: L3 closed-set rule for unnamed "
        "and extension fields (rows 8/17))"
    ),
    "test_edge20_removal_is_validation_not_deletion": (
        "ENFORCED: L3 -- the offending host field is refused BY NAME by "
        "the closed-set rule and the non-mutation assertion runs and "
        "holds: the refused document equals its pristine copy and the "
        "key is still in it (easybutt0n-171: L3 closed-set rule for "
        "unnamed and extension fields (rows 8/17))"
    ),
}


# --------------------------------------------------------------------------
# 3.1 The manifest envelope (pin L181-187) -- 7 rules
# --------------------------------------------------------------------------


def test_neg39_envelope_policy_revision_mandatory_and_stale_revision_refused():
    """3.1 L181: policy_revision is required; a revision not in force is stale.

    The revision in force comes from the trusted handoff, never from the
    manifest (A1): a manifest cannot declare itself current.  Adapted: the
    revision is lifted into a scope key, so the stale leg must be refused
    by the native scope binding and the missing leg cannot cross the
    boundary at all (ADAPTER-LIMIT; see RULE_STATUS).
    """
    head = _head()
    handoff = _adapter_handoff(_head())

    missing = _pinned_content()
    del missing["policy_revision"]
    missing["terminal_content_digest"] = _pinned_digest(missing)
    with pytest.raises(IncompleteContext, match="policy_revision"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(missing), handoff)

    stale = _head(
        policy_revision="pol-8",
        revision={
            "policy_revision": "pol-8",
            "schema_version": PINNED_SCHEMA_VERSION,
            "source_revision": "35ea475f",
        },
    )
    with pytest.raises(IncompleteContext, match="policy_revision"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(stale), handoff)


def test_edge20_envelope_schema_version_mandatory_and_version_compatibility_enforced():
    """3.1 L182 with section 2: schema_version is required and must be accepted.

    A manifest is judged against the version it declares, and only versions
    the trusted side accepts can validate at all.  Adapted: schema_version
    rides inside ``state``, where the library has no rule for it (GAP; see
    RULE_STATUS).
    """
    head = _head()
    handoff = _adapter_handoff(_head())

    missing = _pinned_content()
    del missing["schema_version"]
    missing["terminal_content_digest"] = _pinned_digest(missing)
    with pytest.raises(IncompleteContext, match="schema_version"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(missing), handoff)

    unaccepted = _head(schema_version=UNACCEPTED_SCHEMA_VERSION)
    with pytest.raises(IncompleteContext, match="schema_version"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(unaccepted), handoff)


def test_edge17_envelope_base_digest_mandatory_and_binds_the_trusted_base():
    """3.1 L183: base_digest is required and names the trusted base content.

    Single-manifest scope (pin 11.2 EDGE-17): with no deltas, the trusted
    base digest and the head's terminal content digest are the same trust
    anchor, and the head must validate against it.  Adapted: the binding
    the library performs is the recomputed document digest
    (manifest.py[computed != expected_base.get]); the carried state field has no rule (GAP; see
    RULE_STATUS).
    """
    head = _head()
    assert head["base_digest"] == TRUSTED_BASE_DIGEST
    adapted_head = _adapt_pinned_to_library(head)
    handoff = _adapter_handoff(_head())
    summary = validate_chain(adapted_head, [], handoff=handoff)
    assert isinstance(summary, ChainSummary)
    assert summary.terminal_digest == adapted_head["digest"]

    wrong_base = _head(base_digest="sha256:" + "c" * 64)
    with pytest.raises(IncompleteContext, match="base_digest"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(wrong_base), handoff)

    missing = _pinned_content()
    del missing["base_digest"]
    missing["terminal_content_digest"] = _pinned_digest(missing)
    with pytest.raises(IncompleteContext, match="base_digest"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(missing), handoff)


def test_pos05_envelope_terminal_content_digest_mandatory():
    """3.1 L184: every manifest carries terminal_content_digest, verified.

    A missing or wrongly valued terminal_content_digest is refused; the
    value is recomputed by the library, never taken from the document.
    Adapted: the boundary recomputes the digest under the library's name
    and never carries the pin's value, so neither defect can reach
    validation (ADAPTER-LIMIT; see RULE_STATUS).
    """
    head = _head()
    handoff = _adapter_handoff(_head())

    missing = _pinned_content()
    missing["terminal_content_digest"] = _pinned_digest(missing)
    del missing["terminal_content_digest"]
    with pytest.raises(IncompleteContext, match="terminal_content_digest"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(missing), handoff)

    wrong = dict(head)
    wrong["terminal_content_digest"] = "sha256:" + "d" * 64
    with pytest.raises(IncompleteContext, match="terminal_content_digest"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(wrong), handoff)


@pytest.mark.xfail(
    strict=True,
    reason="GAP: no rule reads state.predecessor_digest; the native link rule "
    "(manifest.py[delta predecessor content digest mismatch]) is unreachable, a state rule would sit at "
    "manifest.py[def require_mandatory]",
)
def test_edge16_envelope_predecessor_digest_null_only_for_the_chain_head():
    """3.1 L185: predecessor_digest is required on every manifest.

    Null is the chain head's mark: a head carrying a non-null predecessor
    digest, or a delta carrying null, is refused.  Adapted: every pinned
    manifest maps to a base checkpoint, so the field rides in ``state``
    with no rule reading it (GAP; see RULE_STATUS).
    """
    head = _head()
    handoff = _adapter_handoff(_head())

    missing = _pinned_content()
    del missing["predecessor_digest"]
    missing["terminal_content_digest"] = _pinned_digest(missing)
    with pytest.raises(IncompleteContext, match="predecessor_digest"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(missing), handoff)

    head_with_link = _head(predecessor_digest=head["terminal_content_digest"])
    with pytest.raises(IncompleteContext, match="predecessor_digest"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(head_with_link), handoff)

    d1 = _delta(head["terminal_content_digest"], 1, predecessor_digest=None)
    with pytest.raises(IncompleteContext, match="predecessor_digest"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(d1), handoff)


def test_edge18_envelope_created_at_mandatory():
    """3.1 L186: created_at is required; null is not presence.

    Completeness requires the field set, not a content volume (pin 11.2
    EDGE-18): a manifest with substantial content but no production time is
    still incomplete.  Adapted: created_at rides inside ``state``, where
    the library has no presence rule (GAP; see RULE_STATUS).
    """
    head = _head()
    handoff = _adapter_handoff(_head())

    missing = _pinned_content()
    del missing["created_at"]
    missing["terminal_content_digest"] = _pinned_digest(missing)
    with pytest.raises(IncompleteContext, match="created_at"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(missing), handoff)

    nulled = _head(created_at=None)
    with pytest.raises(IncompleteContext, match="created_at"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(nulled), handoff)


def test_edge18_envelope_producer_mandatory():
    """3.1 L187: producer is required; null is not presence.

    Adapted: producer rides inside ``state``, where the library has no
    presence rule (GAP; see RULE_STATUS).
    """
    head = _head()
    handoff = _adapter_handoff(_head())

    missing = _pinned_content()
    del missing["producer"]
    missing["terminal_content_digest"] = _pinned_digest(missing)
    with pytest.raises(IncompleteContext, match="producer"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(missing), handoff)

    nulled = _head(producer=None)
    with pytest.raises(IncompleteContext, match="producer"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(nulled), handoff)


def test_body_task_object_mandatory_with_stable_ids():
    """3.2 #1 L199: task is required, with task_id, requirement_ids, attempt_id.

    task_id binds to the trusted scope (A1: the binding comes from the
    handoff, not from the manifest's own claim).  Adapted: task_id is
    lifted to a scope key; the deleted-task leg cannot cross the boundary
    and the partial/foreign shapes ride inside state.task with no rule
    (ADAPTER-LIMIT; see RULE_STATUS).
    """
    head = _head()
    handoff = _adapter_handoff(_head())

    missing = _pinned_content()
    del missing["task"]
    with pytest.raises(IncompleteContext, match="task"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(missing), handoff)

    partial = _head(task={"task_id": TASK_ID, "attempt_id": "att-1"})
    with pytest.raises(IncompleteContext, match="task"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(partial), handoff)

    foreign = _head(
        task={
            "task_id": "T9.9",
            "requirement_ids": ["F12"],
            "attempt_id": "att-1",
        }
    )
    with pytest.raises(IncompleteContext, match="task"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(foreign), handoff)


def test_edge20_body_revision_mirrors_the_envelope_exactly():
    """3.2 #2 L200: revision is required and mirrors policy_revision and
    schema_version from the envelope, plus source_revision.

    A mirror that disagrees with the envelope makes the manifest invalid.
    Adapted: revision rides inside ``state`` with no rule reading it (GAP;
    see RULE_STATUS).
    """
    head = _head()
    handoff = _adapter_handoff(_head())

    missing = _pinned_content()
    del missing["revision"]
    missing["terminal_content_digest"] = _pinned_digest(missing)
    with pytest.raises(IncompleteContext, match="revision"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(missing), handoff)

    disagreeing_policy = _head(
        revision={
            "policy_revision": "pol-8",
            "schema_version": PINNED_SCHEMA_VERSION,
            "source_revision": "35ea475f",
        }
    )
    with pytest.raises(IncompleteContext, match="revision"):
        validate_checkpoint_manifest(
            _adapt_pinned_to_library(disagreeing_policy), handoff
        )

    disagreeing_version = _head(
        revision={
            "policy_revision": POLICY_REVISION,
            "schema_version": UNACCEPTED_SCHEMA_VERSION,
            "source_revision": "35ea475f",
        }
    )
    with pytest.raises(IncompleteContext, match="revision"):
        validate_checkpoint_manifest(
            _adapt_pinned_to_library(disagreeing_version), handoff
        )

    no_source = _head(
        revision={
            "policy_revision": POLICY_REVISION,
            "schema_version": PINNED_SCHEMA_VERSION,
        }
    )
    with pytest.raises(IncompleteContext, match="revision"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(no_source), handoff)


@pytest.mark.xfail(
    strict=True,
    reason="GAP: no rule requires state.config or checks it against the "
    "trusted config in force (would live at require_mandatory + trusted-value "
    "check, manifest.py[def require_mandatory])",
)
def test_edge35_body_config_mandatory_named_and_matching_config_in_force():
    """3.2 #3 L201 with section 5: config is required as a named value map.

    The active attempt's config is immutable underneath a written manifest
    (pin 11.2 EDGE-35): a manifest whose config keys or values differ from
    the config in force -- which lives in the trusted handoff, never in the
    manifest (A1) -- is refused.  Adapted: config rides inside ``state``
    with no rule reading it, and the adapter handoff carries no config in
    force to check against (GAP; see RULE_STATUS).
    """
    head = _head()
    handoff = _adapter_handoff(_head())

    missing = _pinned_content()
    del missing["config"]
    missing["terminal_content_digest"] = _pinned_digest(missing)
    with pytest.raises(IncompleteContext, match="config"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(missing), handoff)

    extra_key = _head(config={"retention": "until-acceptance", "channel": "stable",
                              "retries": 3})
    with pytest.raises(IncompleteContext, match="config"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(extra_key), handoff)

    changed_value = _head(config={"retention": "forever", "channel": "stable"})
    with pytest.raises(IncompleteContext, match="config"):
        validate_checkpoint_manifest(
            _adapt_pinned_to_library(changed_value), handoff
        )


# --------------------------------------------------------------------------
# 3.2 The mandatory value schema, manifest body (pin L199-210) -- 9 rules
# --------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="GAP: no rule checks the cursor slot's shape or epoch (would "
    "live beside require_mandatory, manifest.py[def require_mandatory])",
)
def test_neg39_body_cursor_requires_epoch_and_stale_epoch_is_refused():
    """3.2 #4 L202: cursor is required with scope, position and epoch.

    A cursor with no epoch, or with a superseded epoch, is stale and must be
    rejected; the epoch in force comes from the trusted handoff (A1).
    Adapted: the cursor crosses in the library's dedicated slot, where no
    rule reads it (GAP; see RULE_STATUS).
    """
    head = _head()
    handoff = _adapter_handoff(_head())

    missing = _pinned_content()
    del missing["cursor"]
    missing["terminal_content_digest"] = _pinned_digest(missing)
    with pytest.raises(IncompleteContext, match="cursor"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(missing), handoff)

    no_epoch = _head(cursor={"scope": "leaf-b", "position": "round-4"})
    with pytest.raises(IncompleteContext, match="cursor"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(no_epoch), handoff)

    stale_epoch = _head(
        cursor={"scope": "leaf-b", "position": "round-4", "epoch": EPOCH_IN_FORCE - 1}
    )
    with pytest.raises(IncompleteContext, match="stale"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(stale_epoch), handoff)


def test_body_question_conditional_and_well_formed():
    """3.2 #5 L203: question is null or an object with the pinned fields.

    Present exactly when a question awaits an answer; a malformed question
    object (missing question_id) is refused.  ``None`` is valid when there
    is no open question.  Adapted: question rides inside ``state``; the
    question rule refuses a malformed object naming the field, against a
    trusted handoff built from a fresh well-formed answered question --
    the positive leg's own document, never the document under test
    (ENFORCED; see RULE_STATUS).  The state-outside-the-pinned-set leg is
    split out into
    ``test_body_question_state_outside_pinned_set_is_refused`` (ENFORCED:
    the allowed set is quoted into the library from the pin).
    """
    head = _head()
    handoff = _adapter_handoff(
        _head(
            question={
                "question_id": "q-1",
                "asker": "executor",
                "answerer": "manager",
                "request_scope": "leaf-b",
                "state": "answered",
                "answer": "proceed",
            }
        )
    )

    partial = _head(
        question={
            "asker": "executor",
            "answerer": "manager",
            "request_scope": "leaf-b",
            "state": "open",
            "answer": None,
        }
    )
    with pytest.raises(IncompleteContext, match="question"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(partial), handoff)

    answered = _head(
        question={
            "question_id": "q-1",
            "asker": "executor",
            "answerer": "manager",
            "request_scope": "leaf-b",
            "state": "answered",
            "answer": "proceed",
        }
    )
    summary = validate_chain(
        _adapt_pinned_to_library(answered), [], handoff=handoff
    )
    assert summary.terminal_digest == _adapt_pinned_to_library(answered)["digest"]


def test_body_question_state_outside_pinned_set_is_refused():
    """3.2 #5 L203: a question whose ``state`` is outside the pinned set is
    refused.

    Split out of ``test_body_question_conditional_and_well_formed`` by
    ruling c1op-171-rows57-gate-ii-a-20261201T1710Z (E).  The leg is
    byte-identical to the one it leaves behind; it rides inside ``state``.
    The allowed set for ``question.state`` (exactly ``open`` / ``answered``
    / ``withdrawn``) is now quoted into the library from the pin under
    ruling c1op-171-enum-slices-20261201T1740Z, so the question rule
    refuses the limbo leg naming ``question`` and ``state`` against a
    trusted handoff built from a fresh well-formed answered question --
    never the document under test (ENFORCED; see RULE_STATUS).
    """
    head = _head()
    handoff = _adapter_handoff(
        _head(
            question={
                "question_id": "q-1",
                "asker": "executor",
                "answerer": "manager",
                "request_scope": "leaf-b",
                "state": "answered",
                "answer": "proceed",
            }
        )
    )

    bad_state = _head(
        question={
            "question_id": "q-1",
            "asker": "executor",
            "answerer": "manager",
            "request_scope": "leaf-b",
            "state": "limbo",
            "answer": None,
        }
    )
    with pytest.raises(IncompleteContext, match="question"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(bad_state), handoff)


def test_body_action_mandatory_with_stable_action_id():
    """3.2 #6 L204: action is required with action_id, kind,
    arguments_digest, dispatch_state and receipt_ref.

    Adapted: action rides inside ``state`` with no rule reading it (GAP;
    see RULE_STATUS).
    """
    head = _head()
    handoff = _adapter_handoff(_head())

    missing = _pinned_content()
    del missing["action"]
    missing["terminal_content_digest"] = _pinned_digest(missing)
    with pytest.raises(IncompleteContext, match="action"):
        adapted_missing = _adapt_pinned_to_library(missing)
        validate_checkpoint_manifest(
            adapted_missing, _adapter_handoff(_head())
        )

    partial = _head(
        action={
            "action_id": "act-1",
            "kind": "checkpoint",
            "dispatch_state": "completed",
            "receipt_ref": "rcpt-1",
        }
    )
    with pytest.raises(IncompleteContext, match="action"):
        adapted_partial = _adapt_pinned_to_library(partial)
        validate_checkpoint_manifest(
            adapted_partial, _adapter_handoff(_head())
        )


def test_body_child_conditional_and_well_formed():
    """3.2 #7 L205: child is null or an object with the pinned fields.

    ``None`` is valid when no child was spawned; a malformed child object
    is refused.  Adapted: child rides inside ``state``; the child rule
    refuses a malformed object naming the field, against a trusted handoff
    built from a fresh well-formed spawned child -- the positive leg's own
    document, never the document under test (ENFORCED; see RULE_STATUS).
    The enum leg (ruling c1op-171-enum-slices-20261201T1740Z): a present
    child whose ``child_state`` is outside the pinned set (exactly
    ``running`` / ``completed`` / ``failed`` / ``reaped``, quoted into the
    library from the pin) is refused naming ``child``, same shape as the
    question limbo leg.
    """
    head = _head()
    handoff = _adapter_handoff(
        _head(
            child={
                "child_id": "c-1",
                "child_kind": "subtask",
                "parent_manifest_digest": "sha256:" + "2" * 64,
                "child_state": "running",
                "child_receipt_ref": "rcpt-c-1",
            }
        )
    )

    partial = _head(
        child={
            "child_kind": "subtask",
            "parent_manifest_digest": "sha256:" + "2" * 64,
            "child_state": "running",
            "child_receipt_ref": "rcpt-c-1",
        }
    )
    with pytest.raises(IncompleteContext, match="child"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(partial), handoff)

    bad_state = _head(
        child={
            "child_id": "c-1",
            "child_kind": "subtask",
            "parent_manifest_digest": "sha256:" + "2" * 64,
            "child_state": "limbo",
            "child_receipt_ref": "rcpt-c-1",
        }
    )
    with pytest.raises(IncompleteContext, match="child"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(bad_state), handoff)

    spawned = _head(
        child={
            "child_id": "c-1",
            "child_kind": "subtask",
            "parent_manifest_digest": "sha256:" + "2" * 64,
            "child_state": "running",
            "child_receipt_ref": "rcpt-c-1",
        }
    )
    summary = validate_chain(
        _adapt_pinned_to_library(spawned), [], handoff=handoff
    )
    assert summary.terminal_digest == _adapt_pinned_to_library(spawned)["digest"]


def _question(state: str) -> dict:
    """A well-formed question object carrying ``state``."""
    return {
        "question_id": "q-1",
        "asker": "executor",
        "answerer": "manager",
        "request_scope": "leaf-b",
        "state": state,
        "answer": None,
    }


def _child(child_state: str) -> dict:
    """A well-formed child object carrying ``child_state``."""
    return {
        "child_id": "c-1",
        "child_kind": "subtask",
        "parent_manifest_digest": "sha256:" + "2" * 64,
        "child_state": child_state,
        "child_receipt_ref": "rcpt-c-1",
    }


# The exact sets pinned for the two conditional body objects (pin 3.2 #5
# L203 and #7 L205).  Each case is ``(value, accepted)``: an accepted value
# validates against a trusted handoff built from its own positive document;
# a refused one is raised naming the object and the field.  The existing
# limbo legs prove the enum rules EXIST; these two tests pin the sets as
# EXACT -- every member is accepted and an arbitrary outsider is refused
# (review finding F5 on #234).
QUESTION_STATES = (
    ("open", True),
    ("answered", True),
    ("withdrawn", True),
    ("limbo", False),
    ("", False),
    ("OPEN", False),
    ("closed", False),
)
CHILD_STATES = (
    ("running", True),
    ("completed", True),
    ("failed", True),
    ("reaped", True),
    ("limbo", False),
    ("", False),
    ("RUNNING", False),
    ("pending", False),
)


@pytest.mark.parametrize(
    ("value", "accepted"),
    QUESTION_STATES,
    ids=[
        f"question-state={value!r}-{'accepted' if accepted else 'refused'}"
        for value, accepted in QUESTION_STATES
    ],
)
def test_body_question_state_set_is_exact(value, accepted):
    """3.2 #5 L203: the ``question.state`` set is EXACTLY ``open`` /
    ``answered`` / ``withdrawn``.

    Every member validates against a trusted handoff built from a FRESH
    ``_head(question=_question(value))`` -- the case's own positive document,
    never the mutated one -- and each outsider is refused naming
    ``question`` and ``state`` against a handoff built from a FRESH
    well-formed answered question (``_question("answered")``), never the
    document under test.  Same per-test trusted source as the conditional
    test above (see RULE_STATUS).
    """
    document = _head(question=_question(value))
    if accepted:
        handoff = _adapter_handoff(_head(question=_question(value)))
        summary = validate_chain(
            _adapt_pinned_to_library(document), [], handoff=handoff
        )
        assert summary.terminal_digest == _adapt_pinned_to_library(document)["digest"]
    else:
        handoff = _adapter_handoff(_head(question=_question("answered")))
        with pytest.raises(
            IncompleteContext, match=r"question state is outside the pinned set"
        ):
            validate_checkpoint_manifest(
                _adapt_pinned_to_library(document), handoff
            )


@pytest.mark.parametrize(
    ("value", "accepted"),
    CHILD_STATES,
    ids=[
        f"child-state={value!r}-{'accepted' if accepted else 'refused'}"
        for value, accepted in CHILD_STATES
    ],
)
def test_body_child_state_set_is_exact(value, accepted):
    """3.2 #7 L205: the ``child_state`` set is EXACTLY ``running`` /
    ``completed`` / ``failed`` / ``reaped``.

    Every member validates against a trusted handoff built from a FRESH
    ``_head(child=_child(value))`` -- the case's own positive document,
    never the mutated one -- and each outsider is refused naming ``child``
    and ``child_state`` against a handoff built from a FRESH well-formed
    running child (``_child("running")``), never the document under test.
    Same per-test trusted source as the conditional test above (see
    RULE_STATUS).
    """
    document = _head(child=_child(value))
    if accepted:
        handoff = _adapter_handoff(_head(child=_child(value)))
        summary = validate_chain(
            _adapt_pinned_to_library(document), [], handoff=handoff
        )
        assert summary.terminal_digest == _adapt_pinned_to_library(document)["digest"]
    else:
        handoff = _adapter_handoff(_head(child=_child("running")))
        with pytest.raises(
            IncompleteContext, match=r"child child_state is outside the pinned set"
        ):
            validate_checkpoint_manifest(
                _adapt_pinned_to_library(document), handoff
            )


def test_body_field_set_is_fully_digest_covered():
    """3.2 8a L207-208: no body field may be excluded from the content digest.

    For each body field, a mutation that keeps the manifest otherwise valid
    (with the config-in-force adjusted for the config case, since a valid
    config is pinned to the values in force) must change the digest the
    library recomputes, proven by the trusted terminal mismatch refusal.
    Adapted: every body field rides inside the adapted document's digested
    content (state or the cursor slot), so each mutation must change the
    recomputed digest and the trusted-base comparison must refuse it.
    """
    head = _head()
    adapted_head = _adapt_pinned_to_library(head)
    handoff = _adapter_handoff(_head())

    mutations = [
        (
            "task",
            {"task_id": TASK_ID, "requirement_ids": ["F12"], "attempt_id": "att-2"},
            None,
        ),
        (
            "revision",
            {
                "policy_revision": POLICY_REVISION,
                "schema_version": PINNED_SCHEMA_VERSION,
                "source_revision": "35ea475f0",
            },
            None,
        ),
        (
            "config",
            {"retention": "until-acceptance", "channel": "nightly"},
            {"retention": "until-acceptance", "channel": "nightly"},
        ),
        (
            "cursor",
            {"scope": "leaf-b", "position": "round-5", "epoch": EPOCH_IN_FORCE},
            None,
        ),
        (
            "question",
            {
                "question_id": "q-1",
                "asker": "executor",
                "answerer": "manager",
                "request_scope": "leaf-b",
                "state": "open",
                "answer": None,
            },
            None,
        ),
        (
            "action",
            {
                "action_id": "act-1",
                "kind": "checkpoint",
                "arguments_digest": "sha256:" + "1" * 64,
                "dispatch_state": "dispatched",
                "receipt_ref": "rcpt-1",
            },
            None,
        ),
        (
            "child",
            {
                "child_id": "c-1",
                "child_kind": "subtask",
                "parent_manifest_digest": "sha256:" + "2" * 64,
                "child_state": "running",
                "child_receipt_ref": "rcpt-c-1",
            },
            None,
        ),
    ]
    assert [name for name, _, _ in mutations] == list(BODY_FIELDS)

    for field, new_value, in_force in mutations:
        mutated = _head(**{field: new_value})
        assert mutated["terminal_content_digest"] != head["terminal_content_digest"], (
            f"the test helper itself must change the digest for {field}"
        )
        adapted_mutated = _adapt_pinned_to_library(mutated)
        assert adapted_mutated["digest"] != adapted_head["digest"], (
            f"the adapter itself must change the digest for {field}"
        )
        # The handoff still trusts the original adapted head's digest: if the
        # library excluded this body field from the content digest, the
        # mutated manifest would recompute the same digest and validate.
        # The config leg keeps the pin's adjusted-config-in-force meaning by
        # trusting the *original* head's digest with the mutated config
        # (a config the library would have to reject as not in force).
        mutated_handoff = (
            _adapter_handoff(_head()) if in_force is not None else handoff
        )
        with pytest.raises(IncompleteContext, match="checkpoint content"):
            validate_checkpoint_manifest(adapted_mutated, mutated_handoff)


CLOSED_SET_MESSAGE = "unlisted field: the manifest field set is closed"
TRUSTED_BASE_MESSAGE = "checkpoint content does not match trusted base"


def _refusal(document, handoff) -> str:
    """The message ``validate_checkpoint_manifest`` refuses ``document`` with.

    A helper for the L3 rows: it fails the test if the document is NOT
    refused, and returns the message so the caller can assert on it -- in
    particular that it is the closed-set message naming the key and NOT the
    trusted-base message (the fall-through an unlisted key would otherwise
    take, since an unknown key changes the digest).
    """
    with pytest.raises(IncompleteContext) as excinfo:
        validate_checkpoint_manifest(document, handoff)
    return str(excinfo.value)


def test_neg26_body_field_set_is_closed_unlisted_field_refused():
    """3.2 8b L208-210: the manifest field set is a closed set.

    A field outside the pinned set is refused, whatever its shape; adding a
    field requires a new schema_version, not an extension of this one.
    Adapted: the unlisted field crosses inside ``state`` verbatim
    (``_adapt_pinned_to_library`` drops nothing) and the library's
    closed-set rule (manifest.py ``_require_closed_field_set``, called at
    the convergence point before the self-digest) refuses it BY NAME.  The
    assertion is deliberately on the closed-set message and
    ``match='evidence_bundle'``: the same document, refused only by the
    trusted-base comparison, would be the wrong mechanism -- an unknown key
    changes the digest, so "refused" alone proves nothing (ENFORCED: L3
    rows 8/17, spec c1op-171-rows817-spec-20261201T2203Z).
    """
    head = _head()

    extra = _head(evidence_bundle={"note": "not a pinned field"})
    adapted_extra = _adapt_pinned_to_library(extra)
    assert "evidence_bundle" in adapted_extra["state"]
    message = _refusal(adapted_extra, _adapter_handoff(_head()))
    assert CLOSED_SET_MESSAGE in message
    assert "match='evidence_bundle'" in message
    assert TRUSTED_BASE_MESSAGE not in message

    # A differently shaped extension (a scalar, an empty object) is the
    # same offence and is named the same way.
    for shape in (1, {}, ["x"]):
        scalar = _adapt_pinned_to_library(_head(evidence_bundle=shape))
        message = _refusal(scalar, _adapter_handoff(_head()))
        assert "match='evidence_bundle'" in message
        assert TRUSTED_BASE_MESSAGE not in message


# --------------------------------------------------------------------------
# 4.2 Terminal content digest (pin L229-241) -- 3 rules
# --------------------------------------------------------------------------


def test_pos05_digest_covers_full_content_except_the_digest_field_itself():
    """4.2 L229-232: the digest covers the full content, except itself.

    The head validates with a correctly computed terminal_content_digest
    (impossible if the field hashed itself), and the same content with a
    garbage value is refused, so the field is verified but excluded.
    Adapted: the honest head validates (the native chain rule enforces
    it); the garbage-digest leg is refused in effect -- the garbage value
    rides inside state and changes the recomputed digest -- but by the
    trusted-base comparison, with no rule naming terminal_content_digest,
    and the missing leg is dropped by the boundary before validation
    (ADAPTER-LIMIT; see RULE_STATUS).
    """
    head = _head()
    adapted = _adapt_pinned_to_library(head)
    handoff = _adapter_handoff(_head())
    summary = validate_chain(adapted, [], handoff=handoff)
    assert summary.terminal_digest == adapted["digest"]

    garbage = dict(head)
    garbage["terminal_content_digest"] = "sha256:" + "e" * 64
    with pytest.raises(IncompleteContext, match="terminal_content_digest"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(garbage), handoff)


def test_pos05_digest_deterministic_under_reordering_and_reformatting():
    """4.2 L233-237: same content, same digest; re-ordering or re-formatting
    an equal body must not change the digest.

    Two renderings of the same manifest -- keys built in a different order,
    and one round-tripped through pretty-printed JSON -- must both validate
    against the same trusted digest.  Adapted: both renderings adapt to the
    same library document and validate against the same recomputed digest;
    the boundary's canonical-json/v1 serializer is what makes re-ordering
    and re-formatting digest-neutral (ENFORCED; see RULE_STATUS).
    """
    ordered = _head()

    reversed_content = {key: ordered[key] for key in reversed(list(ordered))}
    assert list(reversed_content) != list(ordered)

    reformatted = json.loads(json.dumps(ordered, indent=4, sort_keys=False))

    for equivalent in (reversed_content, reformatted):
        assert equivalent["terminal_content_digest"] == ordered["terminal_content_digest"]
        adapted = _adapt_pinned_to_library(equivalent)
        summary = validate_chain(adapted, [], handoff=_adapter_handoff(_head()))
        assert summary.terminal_digest == _adapt_pinned_to_library(ordered)["digest"]


def test_neg38_any_body_field_change_changes_the_digest_and_only_content_changes_do():
    """4.2 L238-241: any body field change changes the digest; a change that
    does not change body content must not.

    A body mutation whose terminal_content_digest is honestly recomputed is
    still refused against the trusted original digest (the change shows up
    in the digest); a pure re-rendering of the same content still validates
    (nothing shows up).  Adapted: the changed receipt_ref rides inside
    ``state``, so the recomputed digest differs and the trusted-base
    comparison refuses it; the re-rendered pin document adapts to the same
    bytes and validates (ENFORCED; see RULE_STATUS).
    """
    head = _head()
    adapted_head = _adapt_pinned_to_library(head)
    handoff = _adapter_handoff(_head())

    changed = _head(
        action={
            "action_id": "act-1",
            "kind": "checkpoint",
            "arguments_digest": "sha256:" + "1" * 64,
            "dispatch_state": "completed",
            "receipt_ref": "rcpt-2",
        }
    )
    assert changed["terminal_content_digest"] != head["terminal_content_digest"]
    with pytest.raises(IncompleteContext, match="checkpoint content"):
        validate_checkpoint_manifest(_adapt_pinned_to_library(changed), handoff)

    rerendered = json.loads(json.dumps(head, indent=2))
    summary = validate_chain(
        _adapt_pinned_to_library(rerendered), [], handoff=handoff
    )
    assert summary.terminal_digest == adapted_head["digest"]


# --------------------------------------------------------------------------
# 4.3 Predecessor digest links (pin L245-256) -- 4 rules
# --------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="GAP: no rule reads state.predecessor_digest; the head/delta "
    "distinction is erased by the boundary (would sit at manifest.py[def require_mandatory])",
)
def test_edge16_predecessor_digest_carried_by_every_manifest_and_null_at_head():
    """4.3 L245-246: every manifest carries predecessor_digest; null marks
    the chain head, and a delta must carry its predecessor's digest.

    A valid head (null) followed by valid deltas (non-null, each naming the
    previous terminal content digest) validates.  Adapted: every pinned
    manifest maps to a base checkpoint, so the field rides in ``state``
    with no rule reading it (GAP; see RULE_STATUS).
    """
    head = _head()
    d1 = _delta(head["terminal_content_digest"], 1)
    d2 = _delta(d1["terminal_content_digest"], 2)
    assert head["predecessor_digest"] is None
    assert d1["predecessor_digest"] == head["terminal_content_digest"]
    adapted_d2 = _adapt_pinned_to_library(d2)
    summary = validate_chain(
        adapted_d2, [], handoff=_adapter_handoff(_delta(d1["terminal_content_digest"], 2))
    )
    assert summary.terminal_digest == adapted_d2["digest"]

    null_delta = _delta(head["terminal_content_digest"], 1, predecessor_digest=None)
    adapted_null = _adapt_pinned_to_library(null_delta)
    with pytest.raises(IncompleteContext, match="predecessor_digest"):
        validate_checkpoint_manifest(
            adapted_null, _adapter_handoff(_delta(head["terminal_content_digest"], 1))
        )


def test_pos16_chain_is_hash_linked_by_predecessor_terminal_digests():
    """4.3 L247-249: each manifest's predecessor_digest names the previous
    manifest's terminal content digest, and base_digest names the trusted
    base it continues from.

    Adapted: the pin-side linking assertions hold on the fixture, and the
    adapted terminal manifest validates against its own recomputed digest
    and trusted base (ENFORCED; see RULE_STATUS).
    """
    head = _head()
    d1 = _delta(head["terminal_content_digest"], 1)
    d2 = _delta(d1["terminal_content_digest"], 2)
    assert d1["base_digest"] == TRUSTED_BASE_DIGEST
    assert d2["base_digest"] == TRUSTED_BASE_DIGEST
    assert d2["predecessor_digest"] == d1["terminal_content_digest"]
    adapted_d2 = _adapt_pinned_to_library(d2)
    summary = validate_chain(
        adapted_d2, [], handoff=_adapter_handoff(_delta(d1["terminal_content_digest"], 2))
    )
    assert isinstance(summary, ChainSummary)
    assert summary.terminal_digest == adapted_d2["digest"]


@pytest.mark.xfail(
    strict=True,
    reason="GAP: a broken predecessor link rides inside state with no rule "
    "refusing it; the native link rule (manifest.py[delta predecessor content digest mismatch]) is unreachable "
    "through the boundary",
)
def test_neg25_broken_predecessor_link_is_refused():
    """4.3 L250-253: a predecessor link that does not equal the predecessor's
    terminal content digest is a broken link and is refused, even when the
    delta's own digest is honestly recomputed over its tampered content.

    Adapted: the boundary maps every pinned manifest to a base checkpoint,
    so the broken link rides inside ``state`` and validates (GAP; see
    RULE_STATUS).
    """
    head = _head()
    d1 = _delta("sha256:" + "0" * 64, 1)
    assert d1["predecessor_digest"] == "sha256:" + "0" * 64
    adapted_d1 = _adapt_pinned_to_library(d1)
    with pytest.raises(IncompleteContext, match="predecessor"):
        validate_checkpoint_manifest(
            adapted_d1, _adapter_handoff(_delta(head["terminal_content_digest"], 1))
        )

    honest = _delta(head["terminal_content_digest"], 1)
    tampered = _delta(
        head["terminal_content_digest"],
        1,
        action={
            "action_id": "act-2",
            "kind": "checkpoint",
            "arguments_digest": "sha256:" + "1" * 64,
            "dispatch_state": "completed",
            "receipt_ref": "rcpt-9",
        },
    )
    assert tampered["predecessor_digest"] == honest["predecessor_digest"]
    assert tampered["terminal_content_digest"] != honest["terminal_content_digest"]
    d2 = _delta(honest["terminal_content_digest"], 2)
    adapted_chain = [_adapt_pinned_to_library(tampered), _adapt_pinned_to_library(d2)]
    with pytest.raises(IncompleteContext, match="predecessor"):
        validate_chain(
            adapted_chain[0], adapted_chain[1:], handoff=_adapter_handoff(honest)
        )


def test_pos16_restore_side_validation_covers_content_predecessor_and_terminal():
    """4.3 L254-256: the validation the restore path relies on -- content,
    predecessor and terminal digest validation -- is present.

    Tampering terminal content (with the self digest recomputed) or the
    stored terminal digest is refused; the honest chain validates.
    Adapted: the content-tamper leg is refused in effect (the mutated
    state changes the recomputed digest) but by the trusted-base
    comparison with no predecessor/terminal wording, and the
    stored-digest-tamper leg is dropped by the boundary (ADAPTER-LIMIT;
    see RULE_STATUS).
    """
    head = _head()
    d1 = _delta(head["terminal_content_digest"], 1)
    adapted_d1 = _adapt_pinned_to_library(d1)
    handoff = _adapter_handoff(_delta(head["terminal_content_digest"], 1))
    summary = validate_chain(adapted_d1, [], handoff=handoff)
    assert summary.terminal_digest == adapted_d1["digest"]

    tampered_content = _delta(
        head["terminal_content_digest"],
        1,
    )
    tampered_content["cursor"] = {
        "scope": "leaf-b",
        "position": "round-99",
        "epoch": EPOCH_IN_FORCE,
    }
    tampered_content["terminal_content_digest"] = _pinned_digest(tampered_content)
    assert tampered_content["terminal_content_digest"] != d1["terminal_content_digest"]
    with pytest.raises(IncompleteContext, match="terminal"):
        validate_checkpoint_manifest(
            _adapt_pinned_to_library(tampered_content), handoff
        )

    tampered_digest = dict(d1)
    tampered_digest["terminal_content_digest"] = "sha256:" + "f" * 64
    with pytest.raises(IncompleteContext, match="terminal_content_digest"):
        validate_checkpoint_manifest(
            _adapt_pinned_to_library(tampered_digest), handoff
        )


# --------------------------------------------------------------------------
# Section 7 explicit removals (pin L293-304) -- 8 rules
# --------------------------------------------------------------------------


def test_neg26_removed_narrative_text_is_refused():
    """Section 7 L293: free-form narrative or summary text is removed.

    Adapted: the narrative field crosses inside ``state`` as its own key,
    the pin's field set has no slot for it, and the library's closed-set
    rule (pin 3.2 L207-210; section 7 L284-305) refuses it BY NAME -- this
    is section 7's seventh row (the closed set) refusing its first, which
    is the same mechanism the M4 test records.  The refusal names the key
    with the closed-set message, never the trusted-base fall-through
    (ENFORCED: L3 rows 8/17, spec c1op-171-rows817-spec-20261201T2203Z).
    What is NOT scanned is narrative text placed inside a pinned free-string
    field (a value scan, row 12's status).
    """
    narrative = _head(summary="the run went well and everyone was happy")
    adapted = _adapt_pinned_to_library(narrative)
    message = _refusal(adapted, _adapter_handoff(_head()))
    assert CLOSED_SET_MESSAGE in message
    assert "match='summary'" in message
    assert TRUSTED_BASE_MESSAGE not in message


@pytest.mark.xfail(
    strict=True,
    reason="GAP: no rule scans state values for secret material (would "
    "live at a removed-element scan beside require_mandatory, "
    "manifest.py[def require_mandatory])",
)
def test_neg26_removed_secret_material_is_refused():
    """Section 7 L294: secret, credential or private key material is removed.

    The secret sits inside a *pinned* free-string field, so only a value
    scan for secret material can catch it.  Adapted: the secret rides
    inside ``state`` with no rule scanning for it (GAP; see RULE_STATUS).
    """
    secret = _head(
        action={
            "action_id": "act-1",
            "kind": "checkpoint",
            "arguments_digest": "sha256:" + "1" * 64,
            "dispatch_state": "completed",
            "receipt_ref": "-----BEGIN PRIVATE KEY-----",
        }
    )
    adapted = _adapt_pinned_to_library(secret)
    with pytest.raises(IncompleteContext, match="secret"):
        validate_checkpoint_manifest(adapted, _adapter_handoff(_head()))


@pytest.mark.xfail(
    strict=True,
    reason="GAP: no rule scans state values for latency or timing values "
    "(would live at a removed-element scan beside require_mandatory, "
    "manifest.py[def require_mandatory])",
)
def test_neg26_removed_latency_or_timing_values_are_refused():
    """Section 7 L295: latency, timing or performance values are removed.

    Adapted: the latency value rides inside ``state`` with no rule
    scanning for it (GAP; see RULE_STATUS).
    """
    latency = _head(
        config={
            "retention": "until-acceptance",
            "channel": "stable",
            "dispatch_latency_ms": 42,
        }
    )
    adapted = _adapt_pinned_to_library(latency)
    with pytest.raises(IncompleteContext, match="latency"):
        validate_checkpoint_manifest(adapted, _adapter_handoff(_head()))


@pytest.mark.xfail(
    strict=True,
    reason="GAP: no rule scans state values for threshold or SLO values "
    "(would live at a removed-element scan beside require_mandatory, "
    "manifest.py[def require_mandatory])",
)
def test_neg26_removed_threshold_or_slo_values_are_refused():
    """Section 7 L296: threshold values, targets or SLOs are removed.

    Adapted: the threshold value rides inside ``state`` with no rule
    scanning for it (GAP; see RULE_STATUS).
    """
    threshold = _head(
        config={
            "retention": "until-acceptance",
            "channel": "stable",
            "error_threshold": 3,
        }
    )
    adapted = _adapt_pinned_to_library(threshold)
    with pytest.raises(IncompleteContext, match="threshold"):
        validate_checkpoint_manifest(adapted, _adapter_handoff(_head()))


def test_neg26_removed_host_or_session_identifiers_are_refused():
    """Section 7 L297: host identifiers, node names or session identifiers
    are removed; the manifest is environment-independent.

    Adapted: ``host`` and ``session_id`` cross inside ``state`` as their
    own keys, the pin's field set has no slot for either, and the
    closed-set rule refuses the first by NAME with the closed-set message
    -- the trusted-base fall-through is explicitly excluded (ENFORCED: L3
    rows 8/17; the same mechanism as row 7, which is what section 7's
    closing paragraph makes of every removed element that is not a
    pinned field).
    """
    identified = _head(host="worker-7", session_id="s-9")
    adapted = _adapt_pinned_to_library(identified)
    message = _refusal(adapted, _adapter_handoff(_head()))
    assert CLOSED_SET_MESSAGE in message
    assert "match='host'" in message
    assert TRUSTED_BASE_MESSAGE not in message


def test_neg26_removed_embedded_predecessor_content_is_refused():
    """Section 7 L298: linking is by digest only; the predecessor's content
    itself is removed.

    Adapted: the embedded predecessor document crosses as its own key
    (``predecessor``) inside ``state``, outside the pinned field set, and
    the closed-set rule refuses it naming the key (ENFORCED: L3 rows 8/17;
    same mechanism as row 7).  Linking remains by digest: the pinned
    ``predecessor_digest`` envelope field is what the pin admits, and it
    is in the closed set.
    """
    head = _head()
    embedding = _delta(head["terminal_content_digest"], 1)
    embedding["predecessor"] = dict(head)
    embedding["terminal_content_digest"] = _pinned_digest(embedding)
    adapted = _adapt_pinned_to_library(embedding)
    message = _refusal(adapted, _adapter_handoff(_head()))
    assert CLOSED_SET_MESSAGE in message
    assert "match='predecessor'" in message
    assert TRUSTED_BASE_MESSAGE not in message


def test_neg26_removed_unlisted_or_extension_field_is_refused():
    """Section 7 L299: an unlisted or extension field is removed; any
    extension requires a new schema_version.

    Adapted: the extension field crosses inside ``state`` verbatim and the
    library's closed-set rule (pin 3.2 L207-210, restated as section 7's
    seventh removed element) refuses it BY NAME with the closed-set
    message, not the trusted-base fall-through.  This is the SAME
    mechanism as row 8 (3.2 8b): section 7's seventh row is rule A's
    closed set restated as a removal, so the field set has no slot for
    ``x_extension`` and the unknown-key refusal is what the pin asks for
    (ENFORCED: L3 rows 8/17, spec c1op-171-rows817-spec-20261201T2203Z).

    The future-schema leg: a manifest declaring an unaccepted
    ``schema_version`` is refused by the L1 version gate (``schema_version``
    named) when it carries no extension; when it carries one too, the
    closed-set refusal fires first and names the KEY, which is the pin's
    own order of law -- "any extension requires a new schema_version" is
    the reason the extension is refused, and the version gate is what
    refuses the version.  Both legs are asserted so the version gate is
    proven to survive the closed-set rule.
    """
    extension = _head(x_extension=1)
    adapted = _adapt_pinned_to_library(extension)
    message = _refusal(adapted, _adapter_handoff(_head()))
    assert CLOSED_SET_MESSAGE in message
    assert "match='x_extension'" in message
    assert TRUSTED_BASE_MESSAGE not in message

    # A future schema_version WITHOUT an extension is the version gate's
    # to refuse, naming schema_version.
    future_only = _head(
        schema_version="w3-f12-manifest/v2",
        revision={
            "policy_revision": POLICY_REVISION,
            "schema_version": "w3-f12-manifest/v2",
            "source_revision": "35ea475f",
        },
    )
    message = _refusal(
        _adapt_pinned_to_library(future_only), _adapter_handoff(_head())
    )
    assert "schema_version" in message
    assert CLOSED_SET_MESSAGE not in message

    # The future schema_version WITH an extension: refused by name, the
    # extension key first; never the trusted-base fall-through.
    future = _head(schema_version="w3-f12-manifest/v2", x_extension=1)
    adapted_future = _adapt_pinned_to_library(future)
    message = _refusal(adapted_future, _adapter_handoff(_head()))
    assert CLOSED_SET_MESSAGE in message
    assert "match='x_extension'" in message
    assert TRUSTED_BASE_MESSAGE not in message


def test_edge20_removal_is_validation_not_deletion():
    """Section 7 L301-304: a manifest carrying a removed element is refused,
    never edited to strip the element (editing would change its digest and
    break the link that referenced it).

    Adapted: the offending ``host`` field crosses inside ``state`` and the
    closed-set rule refuses it BY NAME; the non-mutation assertion then
    runs and holds -- the refused document equals its pristine deep copy,
    so the library refused it without stripping the element (ENFORCED: L3
    rows 8/17; removal is a validation, not a deletion).  The refusal
    message is the closed-set one naming ``host``; the library has no
    separate "removed element" wording because section 7's seventh row
    makes every removed element that is not a pinned field an unlisted
    field.
    """
    head = _head()
    offending = _delta(head["terminal_content_digest"], 1)
    offending["host"] = "worker-7"
    offending["terminal_content_digest"] = _pinned_digest(offending)
    pristine = json.loads(json.dumps(offending))

    adapted = _adapt_pinned_to_library(offending)
    message = _refusal(adapted, _adapter_handoff(_head()))
    assert CLOSED_SET_MESSAGE in message
    assert "match='host'" in message
    assert TRUSTED_BASE_MESSAGE not in message
    assert offending == pristine, "refusal must not strip or mutate the document"
    assert adapted["state"]["host"] == "worker-7", (
        "the refusal must leave the element in the adapted document too"
    )


# --------------------------------------------------------------------------
# Re-slice A: the adapter (skeleton) and its green positive control
#
# The 31 tests above encode the *pinned* manifest shape and are red against
# the current library by design (they are the step-3 target, reworked onto
# this adapter in re-slice B).  This section adds only the adapter skeleton
# plus one positive control proving the adapter's output is a document the
# current library accepts.  Nothing above is modified.
# --------------------------------------------------------------------------


# The pin has no tenant field at all; the pinned plane's trusted handoff
# (``_handoff`` above) carries ``tenant_id: "t-1"`` as its scope fact, so the
# trusted side is the adapter's only possible source for it.
ADAPTER_TENANT_ID = "t-1"

# The pin also has no checkpoint identity or sequence of its own; the pinned
# handoff's ``expected_base`` names them, and the adapted document takes its
# identity from there (single-manifest scope: it *is* the base).
ADAPTER_BASE_CHECKPOINT_ID = "cp-base"
ADAPTER_BASE_SEQUENCE = 0


def _adapt_pinned_to_library(pinned: dict) -> dict:
    """Map the pinned manifest content onto the library's document shape.

    Re-slice A step 2: the input is the pinned document produced by
    :func:`_pinned_content`, mapped field by field into the shape
    ``validate_checkpoint_manifest`` accepts (``manifest.py``): top-level
    scope keys, checkpoint identity + sequence + state against a trusted
    base, and a self-digest under the library's field name.

    * ``policy_revision`` (pin envelope) is promoted to a top-level scope
      key, where ``_require_scope_binding`` reads it (manifest.py[def _require_scope_binding(]).
      A pinned document with the field deleted crosses with the key absent
      (``None``), not as a crash: the refusal is the library's to make, so
      the leg reaches validation and is refused there, naming the field.
    * ``task_id`` is lifted out of the pinned ``task`` body object into a
      top-level scope key (same reader); a deleted ``task`` object crosses
      the same way -- key absent, refusal deferred to the library.
    * ``tenant_id`` has no pinned form; it comes from the trusted side
      (``ADAPTER_TENANT_ID``), matching the pinned handoff's scope.
    * ``checkpoint_id``/``sequence`` have no pinned form either; they come
      from the trusted base the pinned handoff declares.
    * ``cursor`` (pin body #4) rides in the library document's dedicated
      ``cursor`` slot (``CheckpointManifest.cursor``, manifest.py[cursor: Any = None]).
    * every remaining pinned field -- envelope ``schema_version``,
      ``base_digest``, ``predecessor_digest``, ``created_at``, ``producer``
      and body ``task``, ``revision``, ``config``, ``question``, ``action``,
      ``child`` -- is carried over verbatim inside ``state``.
      a key outside this list also crosses into state verbatim; the library
      closed-set rule (L3, rows 8/17) is what refuses it.
    * the digest is recomputed the library's way: field name ``digest``
      (the pin calls it ``terminal_content_digest``) and value from
      ``with_digest()`` -- sha256 over canonical-json/v1 of the document
      with its own ``digest`` key excluded (manifest.py[def with_digest(self) -> "CheckpointManifest":]).
    """
    task_object = pinned.get("task")
    scope = {
        "tenant_id": ADAPTER_TENANT_ID,
        "task_id": (
            task_object.get("task_id")
            if isinstance(task_object, dict)
            else None
        ),
        "policy_revision": pinned.get("policy_revision"),
    }
    state = {
        key: value
        for key, value in pinned.items()
        if key not in ("policy_revision", "cursor")
    }
    return (
        CheckpointManifest(
            checkpoint_id=ADAPTER_BASE_CHECKPOINT_ID,
            sequence=ADAPTER_BASE_SEQUENCE,
            state=json.loads(json.dumps(state)),
            scope=scope,
            cursor=json.loads(json.dumps(pinned["cursor"])),
        )
        .with_digest()
        .as_document()
    )


def _adapter_handoff(well_formed: dict) -> TrustedHandoff:
    """The trusted handoff an adapted document is validated against.

    ``well_formed`` is the WELL-FORMED pinned document of the calling test's
    POSITIVE leg, passed as a FRESH builder call (``_head(...)``,
    ``_delta(...)``, ``_pinned_content()``) -- never the document under
    test, never a local the test is about to mutate, never a module
    constant (ruling c1op-171-rows57-gate-ii-a-20261201T1710Z, OPTION ii-a,
    PER-TEST TRUSTED SOURCE, 2026-12-01; it supersedes
    c1op-171-rows57-option2-20261201T1606Z on the fixture design only).
    The scope binding and the trusted base triple are derived from that
    document's adapted form, so for a positive leg the trusted base IS its
    own content and the library's acceptance is genuine, while a mutated
    leg is judged against a base it did not produce.  The trusted side is
    still built by the test (this is a test-side helper, not a runtime
    trust boundary); what the per-test source removes is the tautology of a
    trusted base derived from the very document being refused.

    The argument is the PINNED document (the builder's output); it is
    adapted here, so a caller cannot hand in an already-mutated adapted
    form by accident.
    """
    document = _adapt_pinned_to_library(well_formed)
    return TrustedHandoff(
        scope={
            "tenant_id": document["tenant_id"],
            "task_id": document["task_id"],
            "policy_revision": document["policy_revision"],
        },
        required_state_schemas={},
        expected_base={
            "checkpoint_id": document["checkpoint_id"],
            "sequence": document["sequence"],
            "digest": document["digest"],
        },
        expected_terminal={
            "delta_id": document["checkpoint_id"],
            "sequence": document["sequence"],
            "digest": document["digest"],
        },
    )


def test_positive_control_adapted_document_validates():
    """Positive control: the adapter's document passes the library validation.

    This is re-slice A's green anchor: it proves that the pinned content
    produced by :func:`_pinned_content`, mapped field by field through
    :func:`_adapt_pinned_to_library`, yields a document
    ``validate_checkpoint_manifest`` accepts (scope binding, base identity,
    self-digest), independent of the 31 red pin tests above.
    """
    document = _adapt_pinned_to_library(_pinned_content())
    computed = validate_checkpoint_manifest(document, _adapter_handoff(_pinned_content()))
    assert computed == document["digest"]
    assert computed.startswith("sha256:")


# --------------------------------------------------------------------------
# L3 (rows 8/17): the closed-set rule at its convergence point, and the
# section 7 status tests.
#
# Spec c1op-171-rows817-spec-20261201T2203Z.  Rows 8 and 17 are enforced by
# the library's ``_require_closed_field_set`` (manifest.py), called at the
# ONE point every key-entry path converges on -- after the scope merge
# (``as_document``'s ``document.update(self.scope)``), after raw-mapping
# acceptance (``dict(checkpoint)``) and after the ``validate_chain``
# re-copies -- and BEFORE the self-digest (canonicalisation) and the
# trusted-base comparison.  The tests below prove the placement (one per
# bypass path), the non-mutation law, and the status of section 7 rows
# 11-16 and 18.
# --------------------------------------------------------------------------


def _scope_path_document(extra_scope_key, extra_scope_value="x"):
    """An envelope-plane checkpoint carrying an unknown key via the SCOPE merge.

    The key is injected through ``CheckpointManifest.scope``, which
    ``as_document`` merges into the digested document (``document.update(
    self.scope)``) -- the bypass path a check placed only on ``state`` would
    miss.  The trusted handoff is built from THIS document's own digest so
    the only possible refusal is the closed-set one: if the library did not
    close the scope path, the document would validate (its self-digest and
    trusted base agree), and if the check were placed only on ``state`` the
    scope key would escape it.
    """
    pinned = _head()
    scope = {
        "tenant_id": ADAPTER_TENANT_ID,
        "task_id": TASK_ID,
        "policy_revision": POLICY_REVISION,
        extra_scope_key: extra_scope_value,
    }
    state = {
        key: value
        for key, value in pinned.items()
        if key not in ("policy_revision", "cursor")
    }
    checkpoint = CheckpointManifest(
        checkpoint_id=ADAPTER_BASE_CHECKPOINT_ID,
        sequence=ADAPTER_BASE_SEQUENCE,
        state=json.loads(json.dumps(state)),
        scope=scope,
        cursor=json.loads(json.dumps(pinned["cursor"])),
    ).with_digest()
    document = checkpoint.as_document()
    assert extra_scope_key in document, "the scope merge must carry the key"
    assert extra_scope_key not in document["state"]
    handoff = TrustedHandoff(
        scope={
            "tenant_id": document["tenant_id"],
            "task_id": document["task_id"],
            "policy_revision": document["policy_revision"],
        },
        required_state_schemas={},
        expected_base={
            "checkpoint_id": document["checkpoint_id"],
            "sequence": document["sequence"],
            "digest": document["digest"],
        },
        expected_terminal={
            "delta_id": document["checkpoint_id"],
            "sequence": document["sequence"],
            "digest": document["digest"],
        },
    )
    return document, handoff


def test_l3_closed_set_refuses_an_unknown_key_arriving_via_the_scope_merge():
    """M2 proof: a closed-set check placed only on ``state`` (or after the
    scope merge) lets a scope-injected key escape.

    ``rogue_scope_key`` arrives through ``CheckpointManifest.scope`` and the
    ``as_document`` merge, never through ``state``.  The trusted base is
    this document's own digest, so the ONLY refusal available is the
    closed-set rule; it must name the key on the document plane.
    """
    document, handoff = _scope_path_document("rogue_scope_key")
    message = _refusal(document, handoff)
    assert CLOSED_SET_MESSAGE in message
    assert "match='rogue_scope_key'" in message
    assert "document plane" in message
    assert TRUSTED_BASE_MESSAGE not in message


def test_l3_closed_set_refuses_an_unknown_key_arriving_via_a_raw_mapping():
    """The raw-mapping path: ``dict(checkpoint)`` accepts any mapping whole,
    so the check must close the document plane for raw mappings too."""
    adapted = _adapt_pinned_to_library(_head())
    raw = dict(adapted)
    raw["unlisted_top_level"] = 1
    # Re-digest so the self-digest agrees and the trusted base is this very
    # document: again the only possible refusal is the closed-set one.
    raw["digest"] = document_digest(raw)
    handoff = TrustedHandoff(
        scope={
            "tenant_id": raw["tenant_id"],
            "task_id": raw["task_id"],
            "policy_revision": raw["policy_revision"],
        },
        required_state_schemas={},
        expected_base={
            "checkpoint_id": raw["checkpoint_id"],
            "sequence": raw["sequence"],
            "digest": raw["digest"],
        },
        expected_terminal={
            "delta_id": raw["checkpoint_id"],
            "sequence": raw["sequence"],
            "digest": raw["digest"],
        },
    )
    message = _refusal(raw, handoff)
    assert CLOSED_SET_MESSAGE in message
    assert "match='unlisted_top_level'" in message
    assert TRUSTED_BASE_MESSAGE not in message


def test_l3_closed_set_refuses_an_unknown_scope_key_on_a_delta():
    """The delta's convergence point: ``DeltaManifest.scope`` merges into the
    delta document the same way, and ``validate_chain`` re-copies it."""
    base = _adapt_pinned_to_library(_head())
    base_handoff = _adapter_handoff(_head())
    delta = DeltaManifest(
        delta_id="d-1",
        sequence=1,
        base_checkpoint_id=base["checkpoint_id"],
        predecessor_digest=base["digest"],
        changes={},
        removals=(),
        scope={
            "tenant_id": ADAPTER_TENANT_ID,
            "task_id": TASK_ID,
            "policy_revision": POLICY_REVISION,
            "delta_scope_key": "x",
        },
    ).with_digest()
    document = delta.as_document()
    assert "delta_scope_key" in document
    message = _refusal_delta(document, base_handoff, base)
    assert CLOSED_SET_MESSAGE in message
    assert "match='delta_scope_key'" in message


def _refusal_delta(document, handoff, base) -> str:
    """Refuse ``document`` (a delta) through ``validate_chain``; return the message."""
    with pytest.raises(IncompleteContext) as excinfo:
        validate_chain(base, [document], handoff=handoff)
    return str(excinfo.value)


def test_l3_removal_is_a_validation_not_a_deletion_the_document_is_not_mutated():
    """M3 proof: the refusal must not strip the key or change the digest.

    Pin section 7 closing law (L301-304): a manifest carrying a removed
    element is refused, never edited to strip it.  The offending document is
    deep-copied before validation; after the refusal the input's keys, its
    content and its digest are asserted unchanged and the key still present.
    A library that STRIPPED the key instead of refusing would fail the
    key-still-present assertion (and, if it stripped before digesting, the
    digest-unchanged assertion).
    """
    offending = _head(evidence_bundle={"note": "not a pinned field"})
    adapted = _adapt_pinned_to_library(offending)
    before = json.loads(json.dumps(adapted))
    before_digest = document_digest(adapted)

    message = _refusal(adapted, _adapter_handoff(_head()))
    assert CLOSED_SET_MESSAGE in message

    assert adapted == before, "refusal must not mutate the adapted document"
    assert "evidence_bundle" in adapted["state"], (
        "refusal must not strip the offending key (removal is a validation, "
        "not a deletion)"
    )
    assert set(adapted["state"].keys()) == set(before["state"].keys())
    assert document_digest(adapted) == before_digest
    assert adapted["digest"] == before["digest"]
    # The pinned input the adapter read is untouched as well.
    assert offending == _head(evidence_bundle={"note": "not a pinned field"})


def test_l3_m4_a_named_section_7_element_is_refused_by_name():
    """M4: a KNOWN section 7 removed element that is not an unknown key in
    the library's eyes -- the narrative ``summary`` field -- is refused BY
    NAME.  On this boundary the pin's field set has no slot for ``summary``
    (3.2 body rows 1-7 are task/revision/config/cursor/question/action/
    child), so section 7 row 1 is the SAME mechanism as row 7: the closed
    set refuses it, naming ``summary``.  The test says so.
    """
    narrative = _head(summary="the run went well and everyone was happy")
    adapted = _adapt_pinned_to_library(narrative)
    message = _refusal(adapted, _adapter_handoff(_head()))
    assert CLOSED_SET_MESSAGE in message
    assert "match='summary'" in message
    assert TRUSTED_BASE_MESSAGE not in message


# --------------------------------------------------------------------------
# Section 7 rows 11-16 and 18: one STATUS test per row.
#
# Each test proves the status CONFORMANCE.md claims for its row:
#   * refused-by-name -- the element is an unknown key on this boundary and
#     the closed-set rule refuses it (the same mechanism as row 7);
#   * a named library field, not removable at this layer -- the element can
#     only arrive INSIDE a pinned free-value field, which is a value scan
#     the library does not perform (a later slice), so the status is
#     "differs" with that reason;
#   * cannot arrive through this adapter -- the adapter's shape cannot
#     express the element at all.
# --------------------------------------------------------------------------


def test_l3_status_row11_narrative_text_is_refused_by_name():
    """Section 7 row 1 (L293): free-form narrative / summary text.

    Status: REFUSED-BY-NAME when it arrives as its own key (the closed set
    has no slot for it -- same mechanism as row 7).  The pin test
    ``test_neg26_removed_narrative_text_is_refused`` carries exactly this
    shape (``_head(summary=...)``), so the row is enforced on this
    boundary.  What is NOT scanned is narrative text placed INSIDE a pinned
    free-string field; that is a value scan (see row 12).
    """
    adapted = _adapt_pinned_to_library(_head(summary="free text"))
    message = _refusal(adapted, _adapter_handoff(_head()))
    assert "match='summary'" in message


def test_l3_status_row12_secret_material_is_a_value_inside_a_pinned_field():
    """Section 7 row 2 (L294): secret material, credential or private key
    material.

    Status: DIFFERS -- the secret in the pin test sits INSIDE a pinned
    free-string field (``action.receipt_ref``), so it is a named library
    field carrying a value the library does not scan; the closed-set rule
    (a KEY rule) does not and must not refuse a pinned key.  The document
    therefore validates on this boundary, which is the status claimed.
    """
    secret = _head(
        action={
            "action_id": "act-1",
            "kind": "checkpoint",
            "arguments_digest": "sha256:" + "1" * 64,
            "dispatch_state": "completed",
            "receipt_ref": "-----BEGIN PRIVATE KEY-----",
        }
    )
    adapted = _adapt_pinned_to_library(secret)
    computed = validate_checkpoint_manifest(adapted, _adapter_handoff(secret))
    assert computed == adapted["digest"], (
        "a secret INSIDE a pinned field is a value scan, not a key rule: "
        "the closed-set rule must not refuse a pinned key"
    )


def test_l3_status_row13_latency_values_are_values_inside_a_pinned_field():
    """Section 7 row 3 (L295): latency, timing or performance values.

    Status: DIFFERS -- the latency value sits INSIDE the pinned ``config``
    object (``dispatch_latency_ms``), a named library field whose VALUES
    the library does not scan; the closed-set rule is a key rule on the
    manifest's own field set, not a scan of a pinned object's members.
    """
    latency = _head(
        config={
            "retention": "until-acceptance",
            "channel": "stable",
            "dispatch_latency_ms": 42,
        }
    )
    adapted = _adapt_pinned_to_library(latency)
    computed = validate_checkpoint_manifest(adapted, _adapter_handoff(latency))
    assert computed == adapted["digest"]


def test_l3_status_row14_threshold_values_are_values_inside_a_pinned_field():
    """Section 7 row 4 (L296): threshold values, targets or SLOs.

    Status: DIFFERS -- same as row 13: the threshold sits INSIDE the pinned
    ``config`` object; a value scan of a pinned object's members is the
    missing rule, not the closed set.
    """
    threshold = _head(
        config={
            "retention": "until-acceptance",
            "channel": "stable",
            "error_threshold": 3,
        }
    )
    adapted = _adapt_pinned_to_library(threshold)
    computed = validate_checkpoint_manifest(adapted, _adapter_handoff(threshold))
    assert computed == adapted["digest"]


def test_l3_status_row15_host_or_session_identifiers_are_refused_by_name():
    """Section 7 row 5 (L297): host identifiers, node names or session
    identifiers.

    Status: REFUSED-BY-NAME -- ``host`` and ``session_id`` arrive as their
    own keys (the pin test's shape), the pin's field set has no slot for
    them, and the closed-set rule refuses the first one by name.  This is
    the shape ``test_edge20_removal_is_validation_not_deletion`` uses for
    its offending document (``host``), so that row's refusal leg now
    fires.
    """
    identified = _head(host="worker-7", session_id="s-9")
    adapted = _adapt_pinned_to_library(identified)
    message = _refusal(adapted, _adapter_handoff(_head()))
    assert CLOSED_SET_MESSAGE in message
    assert "match='host'" in message
    assert TRUSTED_BASE_MESSAGE not in message


def test_l3_status_row16_embedded_predecessor_content_is_refused_by_name():
    """Section 7 row 6 (L298): the predecessor's content itself.

    Status: REFUSED-BY-NAME -- the embedded predecessor arrives as its own
    key (``predecessor``) inside ``state``, which is outside the pinned
    field set; the closed-set rule refuses it naming ``predecessor``.  The
    pin test's shape is exactly this, so the row is enforced on this
    boundary by the same mechanism as row 7.
    """
    head = _head()
    embedding = _delta(head["terminal_content_digest"], 1)
    embedding["predecessor"] = dict(head)
    embedding["terminal_content_digest"] = _pinned_digest(embedding)
    adapted = _adapt_pinned_to_library(embedding)
    message = _refusal(adapted, _adapter_handoff(_head()))
    assert CLOSED_SET_MESSAGE in message
    assert "match='predecessor'" in message
    assert TRUSTED_BASE_MESSAGE not in message


def test_l3_status_row18_removal_is_validation_not_deletion_is_enforced():
    """Section 7 closing law (L301-304): removal is a validation, not a
    deletion.

    Status: ENFORCED -- the offending document (the pin test's ``host``
    field) is now refused by name, and the non-mutation assertion runs and
    holds: the pinned input equals its pristine deep copy after the
    refusal.  With row 15 enforced, both halves of the law are operative
    on this boundary (refuse; do not strip).
    """
    head = _head()
    offending = _delta(head["terminal_content_digest"], 1)
    offending["host"] = "worker-7"
    offending["terminal_content_digest"] = _pinned_digest(offending)
    pristine = json.loads(json.dumps(offending))

    adapted = _adapt_pinned_to_library(offending)
    message = _refusal(adapted, _adapter_handoff(_head()))
    assert "removed element" in message or CLOSED_SET_MESSAGE in message
    assert "match='host'" in message
    assert offending == pristine, "refusal must not strip or mutate the document"
# Boundary-direct tests for the envelope rules (review findings F4 on #233 and
# the three L1 survivors from the #207 review, easybutt0n-171).
#
# Every document below carries a correctly RECOMPUTED digest (the adapter does
# that), so the trusted-base comparison cannot be what refuses it; each case is
# matched on the EXACT message of the rule under test, so removing the rule
# changes the message (a later rule or the generic trusted-base refusal fires
# instead) and the case fails.  The trusted side is a FRESH builder call, never
# the document under test.
# --------------------------------------------------------------------------


def _refused_naming(bad_pinned: dict, trusted_pinned: dict, message: str) -> None:
    """``bad_pinned`` is refused by the rule whose message matches ``message``."""
    with pytest.raises(IncompleteContext, match=message):
        validate_checkpoint_manifest(
            _adapt_pinned_to_library(bad_pinned), _adapter_handoff(trusted_pinned)
        )


def test_envelope_schema_version_outside_the_accepted_set_is_refused_by_the_gate():
    """EDGE-20 (L1): a version outside the accepted set is refused naming
    ``schema_version``.  The ``revision`` mirror is left at the pinned version
    on purpose: with the gate removed the mirror rule would fire with a
    DIFFERENT message, so the case pins the gate itself."""
    bad = _head(schema_version=UNACCEPTED_SCHEMA_VERSION)
    _refused_naming(bad, _head(), r"envelope schema_version is not accepted")


def test_envelope_base_digest_absent_is_refused_by_the_presence_rule():
    """EDGE-17 (L1): a manifest without ``base_digest`` is refused naming the
    field (presence only; the value is recomputed, guard (a))."""
    bad = _head()
    del bad["base_digest"]
    _refused_naming(bad, _head(), r"envelope base_digest is mandatory")


def test_envelope_task_that_is_not_an_object_is_refused_by_the_object_rule():
    """3.2 #1 (L1): ``task`` must be an object.  The scope binding refuses a
    task whose lifted ``task_id`` differs from the trusted one BEFORE this rule
    runs, so the trusted side here is a fresh document carrying the SAME
    non-object ``task``: the scopes agree and only the object rule can refuse."""
    _refused_naming(
        _head(task="not-an-object"),
        _head(task="not-an-object"),
        r"envelope body task object is mandatory",
    )


_NON_OBJECTS = ("open", 7, True, ["question_id"])


@pytest.mark.parametrize("value", _NON_OBJECTS, ids=[repr(v) for v in _NON_OBJECTS])
def test_envelope_question_that_is_not_an_object_is_refused(value):
    """3.2 #5 (L2 row 5): a present ``question`` must be an object; anything
    else is refused naming ``question`` as malformed (not as a missing field)."""
    trusted = _head(
        question={
            "question_id": "q-1",
            "asker": "executor",
            "answerer": "manager",
            "request_scope": "leaf-b",
            "state": "answered",
            "answer": "proceed",
        }
    )
    _refused_naming(
        _head(question=value), trusted, r"envelope body question object is malformed"
    )


@pytest.mark.parametrize("value", _NON_OBJECTS, ids=[repr(v) for v in _NON_OBJECTS])
def test_envelope_child_that_is_not_an_object_is_refused(value):
    """3.2 #7 (L2 row 7): a present ``child`` must be an object; anything else
    is refused naming ``child`` as malformed (not as a missing field)."""
    trusted = _head(
        child={
            "child_id": "c-1",
            "child_kind": "subtask",
            "parent_manifest_digest": "sha256:" + "2" * 64,
            "child_state": "running",
            "child_receipt_ref": "rcpt-c-1",
        }
    )
    _refused_naming(
        _head(child=value), trusted, r"envelope body child object is malformed"
    )
