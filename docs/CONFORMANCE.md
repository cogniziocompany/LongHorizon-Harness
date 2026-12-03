# CONFORMANCE: checkpoint/delta manifest library vs the W-3 F12 schema pin

Task: easybutt0n-171 leaf B (pack task T4.1). This file is contract step 2 of
the leaf: a rule-by-rule mapping of the pinned W-3 F12 manifest schema onto
the existing manifest library. It records, for every pinned rule, where the
library implements it (file:line) and a verdict: conforms / differs /
missing. It is documentation only -- it changes no code and claims nothing
about runtime behaviour. The verdicts below describe the library as it
exists at this commit and are the gap list that the pin tests (step 3) and
the library change (step 5) of this same leaf are closed against.

## Provenance

- Pin (read-only authoritative input): repository
  cogniziocompany/claude-code-teams, branch cognizio-overseer, file
  docs/v15/t0.3/w3-schema-version-compatibility-pin.md, commit
  f345141aad6d0a1bcbe68e44b98549493b782487 (fetched fresh this round).
  The branch moved cd34cda93..f345141aa since the round_001 audit;
  `git diff cd34cda93..origin/cognizio-overseer` on the pin file and on the
  admission contract is empty, so the audited line spans are unchanged.
- Acceptance semantics A1/A2: same repository and branch,
  agents/orchestrator/plans/native-171-admission-contract-20261114.md
  lines 20-33.
- Mapped code: src/lh_harness/checkpoint/manifest.py and
  src/lh_harness/checkpoint/__init__.py on branch
  easybutt0n-171/leaf-b-manifest-pin-conformance (base origin/main
  35ea475f). This commit does not touch either file, so every line number
  below resolves identically on origin/main.
- Context for the verdict density: the library's own source of record
  (src/lh_harness/checkpoint/__init__.py:19-25) is the cognizioware
  design/factory-specs/v1.5 extract at f4d8b2a9, written before the W-3 pin
  was merged. Rows marked differs/missing are expected; none is skipped.

Reading the tables: "pin LNNN" means
docs/v15/t0.3/w3-schema-version-compatibility-pin.md line NNN. Verdict
conforms = the pinned rule is enforced at the cited location. differs =
some code enforces a related but not pinned-conformant rule; the note says
what. missing = no enforcing code exists. Every differs/missing row carries
a note.

Row totals: 31 rules mapped -- 7 envelope (3.1), 9 body (3.2 table rows 1-7
plus the two rules of the closing closed-set paragraph), 3 digest rules
(4.2), 4 predecessor rules (4.3), 8 removal rules (section 7 table rows 1-7
plus the removal-is-validation rule). Summary: 15 conforms, 9 differs,
7 missing.

## 3.1 The manifest envelope (pin lines 181-187) -- 7 rules

| Pin rule (ptr) | Where (file:line) | Verdict | Note |
|---|---|---|---|
| `policy_revision`: string, required; join key to section 5 config and section 2 schema version; a manifest not matching the revision in force is stale and must not be consumed (L181) | manifest.py[def _require_scope_binding] (`_require_scope_binding`: a document's `policy_revision` must equal the trusted handoff's), applied at manifest.py[def validate_checkpoint_manifest] and manifest.py[def _require_scope_binding] | differs | Enforced as a handoff-pinned scope key compared for exact equality, not as a typed envelope field on the manifest; no join to any config surface or schema-version rule is performed. |
| `schema_version`: string, required; version of the manifest's own field set, governed by section 2 (L182) | manifest.py[SCHEMA_ID = "trusted-handoff/v2"] (`SCHEMA_ID`), manifest.py[def _require_schema] (`_require_schema`) | missing | The only schema id in the library is the trusted handoff's (`trusted-handoff/v2`); no manifest carries a `schema_version` for its own field set and nothing checks one. |
| `base_digest`: string, required; the trusted base content digest (L183) | manifest.py[expected_base: Mapping] (`TrustedHandoff.expected_base`), manifest.py[checkpoint identity does not match trusted base] and manifest.py[computed != expected_base.get("digest")] (base identity, sequence, self-digest and content vs the trusted base), manifest.py[predecessor_digest: str] and manifest.py[delta predecessor identity mismatch] (each delta continues from the previous link) | differs | The trusted-base relationship is enforced, but as equality against a trusted `{checkpoint_id, sequence, digest}` triple on the handoff plus a per-delta `predecessor_digest`; no manifest envelope field named `base_digest` exists. |
| `terminal_content_digest`: string, required; digest of the manifest's own content (L184) | manifest.py[def document_digest] (`document_digest`), manifest.py[Content digest, recomputed from the unsigned document] and manifest.py[class DeltaManifest] (`computed_digest`), manifest.py[checkpoint self-digest mismatch] and manifest.py[delta self-digest mismatch] (recomputed and compared, never trusted as carried) | differs | The self-excluding content digest exists, but the field is named `digest` and only the `digest` key is excluded; the pinned name and its meaning (covers the pinned 3.1 + 3.2 field set) are absent because most of those fields are themselves missing below. |
| `predecessor_digest`: string or null, required; digest of the immediately preceding manifest, null for the chain head (L185) | manifest.py[predecessor_digest: str] (`DeltaManifest.predecessor_digest`), manifest.py[delta predecessor content digest mismatch] (must equal the predecessor's recomputed content digest) | differs | Enforced for deltas as a non-null string; the chain head is a `CheckpointManifest` (manifest.py[class CheckpointManifest]) that has no `predecessor_digest` field at all, so "string or null, required on every manifest" does not hold. |
| `created_at`: timestamp (UTC), required; when the manifest was produced; not a trust anchor (L186) | none | missing | No manifest field and no validation records or checks production time. |
| `producer`: string, required; logical producing component in stable component/task id form (L187) | none | missing | No manifest field and no validation names the producing component. |

## 3.2 The mandatory value schema, manifest body (pin lines 199-210) -- 9 rules

| Pin rule (ptr) | Where (file:line) | Verdict | Note |
|---|---|---|---|
| 1. `task`: object, required; `task_id`, `requirement_ids`, `attempt_id`; stable ids (L199) | manifest.py[document scope mismatch:] (`task_id` is one of the three scope keys every document must carry and must equal the trusted scope) | missing | Only `task_id` exists, as a scope-binding key; there is no `task` object, no `requirement_ids`, no `attempt_id`. |
| 2. `revision`: object, required; `policy_revision` and `schema_version` mirrored from the envelope, plus `source_revision`; mirrored fields disagreeing with the envelope make the manifest invalid (L200) | none | missing | No `revision` object and no envelope-mirror agreement check anywhere in the library. |
| 3. `config`: object, required; immutable, named, digest-covered value map; key set fixed by the W-2 store inventory, shape pinned here (L201) | none | missing | No `config` field; nothing binds, checks or digests a named configuration map. |
| 4. `cursor`: object, required; `scope`, `position`, `epoch`; a cursor with no epoch or a superseded epoch is stale and must be rejected (L202) | manifest.py[cursor: Any = None] (`CheckpointManifest.cursor`), manifest.py["cursor": self.cursor] (serialized into the digested document) | differs | A `cursor` exists and is digest-covered, but it is typed `Any`: no required `scope`/`position`/`epoch` subfields and no staleness or epoch-supersession rule. |
| 5. `question`: object or null, conditional; present exactly when the work item has an open question; `question_id`, `asker`, `answerer`, `request_scope`, `state` (`open` / `answered` / `withdrawn`), `answer` (L203) | manifest.py[envelope body question is missing required field] (inside the envelope block: null is well-formed; a non-null value must be a Mapping carrying the six pinned subfields, and its `state` must be one of exactly `open` / `answered` / `withdrawn`; either refusal names the field) | conforms | -- |
| 6. `action`: object, required; `action_id`, `kind`, `arguments_digest`, `dispatch_state`, `receipt_ref`; stable action ids (L204) | none | missing | No `action` field of any kind. |
| 7. `child`: object or null, conditional; present exactly when a child is spawned; `child_id`, `child_kind`, `parent_manifest_digest`, `child_state` (`running` / `completed` / `failed` / `reaped`), `child_receipt_ref` (L205) | manifest.py[envelope body child object is malformed] (inside the envelope block: null is well-formed; a non-null value must be a Mapping carrying the five pinned subfields, and its `child_state` must be one of exactly `running` / `completed` / `failed` / `reaped`; either refusal names the field) | conforms | -- |
| 8a. closed set, coverage: every body field is inside the digest-covered content; no body field may be excluded from the content digest (L207-208) | manifest.py[def document_digest] (`document_digest` hashes every key except the digest key itself), manifest.py[class CheckpointManifest] and manifest.py[class DeltaManifest] (every typed field plus any scope keys are serialized into the digested document) | conforms | -- |
| 8b. closed set, closure: the manifest field set is a closed set; a manifest may not carry a field outside it; adding a field requires a new `schema_version` (L208-210) | manifest.py[Quoted from the pin: claude-code-teams@cognizio-overseer,] (the closed sets quoted from the pin with its line numbers: `PINNED_STATE_FIELDS` (manifest.py[PINNED_STATE_FIELDS: frozenset]) = 3.1 envelope L181-187 + 3.2 body L199-205; `PINNED_SCOPE_KEYS` (manifest.py[PINNED_SCOPE_KEYS: tuple]); `CHECKPOINT_DOCUMENT_FIELDS` (manifest.py[CHECKPOINT_DOCUMENT_FIELDS: frozenset]); `DELTA_DOCUMENT_FIELDS` (manifest.py[DELTA_DOCUMENT_FIELDS: frozenset])), manifest.py[def _require_closed_field_set] (`_require_closed_field_set`: reads `keys()`, names the first offending key `match=<key>` with the closed-set message, raises, never edits), called at manifest.py[_require_closed_field_set(document, closed)] (checkpoint: after the scope merge and the raw-mapping copy in manifest.py[def validate_checkpoint_manifest], before the self-digest at manifest.py[checkpoint self-digest mismatch] and the trusted-base comparison at manifest.py[computed != expected_base.get("digest")]; the state set only on the envelope plane, manifest.py[The state set rides only on the envelope plane]) and manifest.py[_require_closed_field_set(document, {"document": DELTA_DOCUMENT_FIELDS})] (delta: the same point on the delta path, before its self-digest at manifest.py[delta self-digest mismatch]) | conforms | L3 (easybutt0n-171, spec c1op-171-rows817-spec-20261201T2203Z). Placed at the ONE point every key-entry path converges on -- the scope merge at manifest.py[class CheckpointManifest:] and manifest.py[class DeltaManifest:] (`document.update(self.scope)`), raw-mapping acceptance (`dict(checkpoint)` in manifest.py[def validate_checkpoint_manifest], `dict(delta)` in manifest.py[def validate_delta_manifest]), and the `validate_chain` re-copies in manifest.py[def validate_chain] -- so none bypasses it (M2 proof: `test_l3_closed_set_refuses_an_unknown_key_arriving_via_the_scope_merge`, `..._via_a_raw_mapping`, `..._on_a_delta`). Raised before `document_digest` so an unlisted key is refused BY NAME, never as a content mismatch naming `base_digest` (M1 proof: without the rule the document falls through to "checkpoint content does not match trusted base", recorded in the PR body). Removal is a validation, not a deletion: the document is never edited (M3 proof: `test_l3_removal_is_a_validation_not_a_deletion_the_document_is_not_mutated`). No `schema_version` is added: the rule refuses the key and says a new version is required; the L1 version gate (manifest.py[envelope schema_version is not accepted]) refuses an unaccepted version on its own. |

## 4.2 Terminal content digest (pin lines 229-241) -- 3 rules

| Pin rule (ptr) | Where (file:line) | Verdict | Note |
|---|---|---|---|
| Every manifest carries a digest over its full content -- the 3.2 body field set and the 3.1 envelope -- except the digest field itself, which cannot contain its own digest (L229-232) | manifest.py[def document_digest] (`document_digest`: the document minus its own `digest` key), computed at manifest.py[Content digest, recomputed from the unsigned document] and manifest.py[class DeltaManifest], enforced at manifest.py[checkpoint self-digest mismatch] and manifest.py[delta self-digest mismatch] | conforms | The digest field is named `digest` (see the 3.1 `terminal_content_digest` row); the exclusion-by-self rule itself is exactly this rule. |
| The digest is computed over a canonical serialization; deterministic -- same content, same digest on every producer; a re-ordered or re-formatted but equal body must not change the digest; the hash function is the implementation's choice (L233-237) | manifest.py[def canonical_bytes] (`canonical_bytes`: sorted keys, compact separators, `allow_nan=False`), manifest.py[CANONICAL_JSON_VERSION] (`CANONICAL_JSON_VERSION` pins the serializer version) | conforms | -- |
| Any change to a body field changes the digest; any change that does not change a body field must not change the digest (L238-241) | manifest.py[unsigned = {key: value for key, value in document.items() if key != "digest"}] (the digest covers the full unsigned document, so any content change changes it), refusals at manifest.py[checkpoint self-digest mismatch] and manifest.py[delta self-digest mismatch] | conforms | -- |

## 4.3 Predecessor digest links (pin lines 245-256) -- 4 rules

| Pin rule (ptr) | Where (file:line) | Verdict | Note |
|---|---|---|---|
| Every manifest carries `predecessor_digest`: the terminal content digest of the manifest it follows, or null for the chain head (L245-246) | manifest.py[predecessor_digest: str] and manifest.py[delta predecessor identity mismatch] (deltas); chain head is `CheckpointManifest` at manifest.py[class CheckpointManifest] | differs | The rule holds for deltas; the head is modelled as a different manifest type with the field absent rather than an envelope field that is null. |
| The chain is a hash-linked sequence: each manifest's `predecessor_digest` names the previous manifest's terminal content digest, and each manifest's `base_digest` names the trusted base it continues from (L247-249) | manifest.py[noncontiguous delta sequence], manifest.py[delta predecessor identity mismatch], manifest.py[delta predecessor content digest mismatch] (contiguity, predecessor identity, predecessor digest), manifest.py["delta predecessor content digest mismatch"] and manifest.py[def validate_checkpoint_manifest] and manifest.py[def validate_chain] (each link validated against the previous link's recomputed digest), manifest.py[checkpoint identity does not match trusted base] (the base continues from the trusted base) | conforms | Under the library's names: `predecessor_digest`, and the trusted base carried as `TrustedHandoff.expected_base` (manifest.py[expected_base: Mapping]) rather than an envelope `base_digest`. |
| A predecessor link resolving to a manifest whose stored terminal content digest does not equal the linking value is a broken link and makes the whole chain segment from that point untrusted (L250-253) | manifest.py[delta predecessor content digest mismatch] (the link value must equal the predecessor's recomputed content digest, not a stored claim), manifest.py[delta self-digest mismatch] (a stored digest disagreeing with recomputed content is refused) | conforms | -- |
| Restore must perform content/predecessor/terminal digest validation (T4.3 wording carried into the pin, L254-256) | manifest.py[delta self-digest mismatch] (content/self digest), manifest.py[delta predecessor content digest mismatch] (predecessor), manifest.py[terminal content does not match trusted receipt] (terminal triple vs the trusted receipt) | conforms | The validation half only: restoration is T4.3 and is deliberately absent from this library (see `__init__.py:12-17`); no restore exists or is claimed here. |

## 7. Explicit removals (pin lines 286-304) -- 8 rules

"A manifest may not carry a field that is not in the pinned field set"
(pin L286). Each row below is a removed element a manifest must not
contain, plus the closing rule that removal is a validation, not a
deletion.

| Pin rule (ptr) | Where (file:line) | Verdict | Note |
|---|---|---|---|
| Free-form narrative / summary text removed (L293) | manifest.py[def _require_closed_field_set] (`_require_closed_field_set`, called at manifest.py[_require_closed_field_set(document, closed)]) | conforms | L3: a narrative field arriving as its own key (the pin test's `summary`) is outside the pinned field set, so the closed-set rule refuses it BY NAME (`match='summary'`); proven by `test_neg26_removed_narrative_text_is_refused` and `test_l3_m4_a_named_section_7_element_is_refused_by_name`. Section 7's first row is enforced through its seventh: the field set has no slot for narrative text. Narrative text placed INSIDE a pinned free-string field is a value scan this layer does not perform (see the secret/latency/threshold rows). Status test: `test_l3_status_row11_narrative_text_is_refused_by_name`. |
| Secret material, credential values or private key material removed (L294) | manifest.py[def _require_closed_field_set] (a KEY rule; `action.receipt_ref` is a pinned key, so the closed set admits it) | differs | The secret in the pin test sits INSIDE a pinned free-string field (`action.receipt_ref`), so it is a named library field carrying a value the library does not scan; the closed-set rule is a key rule and must not refuse a pinned key. The document validates on this boundary; a value scan is a later slice. Status test: `test_l3_status_row12_secret_material_is_a_value_inside_a_pinned_field` (proves the closed-set rule does NOT fire). |
| Latency, timing or performance values removed (L295) | manifest.py[def _require_closed_field_set] (a KEY rule; `config` is a pinned key) | differs | The latency value sits INSIDE the pinned `config` object (`dispatch_latency_ms`), a named library field whose members the library does not scan. Status test: `test_l3_status_row13_latency_values_are_values_inside_a_pinned_field`. |
| Threshold values, targets or SLOs removed (L296) | manifest.py[def _require_closed_field_set] (a KEY rule; `config` is a pinned key) | differs | Same as the latency row: the threshold sits INSIDE the pinned `config` object. Status test: `test_l3_status_row14_threshold_values_are_values_inside_a_pinned_field`. |
| Host identifiers, node names or session identifiers removed (L297) | manifest.py[def _require_closed_field_set] (`_require_closed_field_set`, called at manifest.py[_require_closed_field_set(document, closed)]; the scope keys admitted at the top level are exactly `tenant_id`/`task_id`/`policy_revision`, manifest.py[PINNED_SCOPE_KEYS: tuple], so a host key in the scope merge is refused on the document plane too) | conforms | L3: `host` and `session_id` arrive as their own keys outside the pinned set and the closed-set rule refuses the first BY NAME (`match='host'`); proven by `test_neg26_removed_host_or_session_identifiers_are_refused`. Status test: `test_l3_status_row15_host_or_session_identifiers_are_refused_by_name`. key form enforced; the same element inside a pinned free-value field is a value scan this layer does not perform, see rows 12-14 |
| The predecessor's content itself removed; linking is by digest only (L298) | manifest.py[def _require_closed_field_set] (`_require_closed_field_set`, called at manifest.py[_require_closed_field_set(document, closed)] and manifest.py[_require_closed_field_set(document, {"document": DELTA_DOCUMENT_FIELDS})]) | conforms | L3: an embedded predecessor arrives as its own key (`predecessor`) inside `state`, outside the pinned set, and the closed-set rule refuses it naming the key; on the delta path the typed `DeltaManifest` carries the predecessor digest only (manifest.py[predecessor_digest: str]) and the delta closed set (manifest.py[DELTA_DOCUMENT_FIELDS: frozenset]) admits no body key. Linking remains by digest: `predecessor_digest` is in both closed sets. Status test: `test_l3_status_row16_embedded_predecessor_content_is_refused_by_name`. key form enforced; the same element inside a pinned free-value field is a value scan this layer does not perform, see rows 12-14 |
| An unlisted or extension field removed; any extension requires a new `schema_version` (L299) | manifest.py[def _require_closed_field_set] (`_require_closed_field_set`, called at manifest.py[_require_closed_field_set(document, closed)] and manifest.py[_require_closed_field_set(document, {"document": DELTA_DOCUMENT_FIELDS})]); the L1 version gate at manifest.py[envelope schema_version is mandatory] | conforms | L3 row 17: this row IS rule 3.2 8b restated as a removal, and the SAME mechanism enforces it -- `test_neg26_removed_unlisted_or_extension_field_is_refused` asserts `match='x_extension'` with the closed-set message. A future `schema_version` with no extension is still refused by the version gate naming `schema_version` (asserted in the same test), so no new `schema_version` is introduced. |
| Removal is a validation, not a deletion: a manifest carrying a removed element is invalid and must be refused, never edited to strip the element, because editing would change its digest and break the link that referenced it (L301-304) | manifest.py[def _require_closed_field_set] (`_require_closed_field_set` iterates `keys()` and raises; it never pops, strips or edits), manifest.py[class IncompleteContext(ValueError)] (`IncompleteContext`: visibly incomplete, never partially repaired); the module is pure (manifest.py[The module is pure: no I/O, no network, no clock, no global state]) | conforms | L3: now OPERATIVE, not only in mechanism. With the host row enforced, `test_edge20_removal_is_validation_not_deletion` runs its non-mutation assertion and it holds: the refused pinned document equals its pristine deep copy and the key is still in the adapted document. M3 proof: `test_l3_removal_is_a_validation_not_a_deletion_the_document_is_not_mutated` (digest unchanged, key still present, input keys unchanged). Status test: `test_l3_status_row18_removal_is_validation_not_deletion_is_enforced`. |

## Summary

- 31 pinned rules mapped, none skipped: 15 conforms, 9 differs, 7 missing
  (arithmetic closed: 15 + 9 + 7 = 31).
- The library's digest spine (canonical serialization, self-excluding
  content digest, hash-linked predecessor chain, trusted base and terminal
  triples, refuse-not-repair) already conforms to pin sections 4.2 and 4.3
  in mechanism.
- Leaf L3 (2026-12-01) closes the closed-set rule (3.2 8b) and, through
  it, the section 7 rows whose removed element arrives as its own key:
  8b, section 7 rows 1 (narrative), 5 (host/session), 6 (embedded
  predecessor) and 7 (unlisted/extension) move to conforms, and the
  removal-is-validation row becomes operative (its non-mutation assertion
  now runs). Section 7 rows 2-4 (secret, latency, threshold) move from
  missing to differs: on this boundary each can only arrive INSIDE a
  pinned free-value field, which is a value scan the library does not
  perform; the closed-set rule is a key rule and does not refuse a pinned
  key (one status test per row proves the claimed status).
- The remaining gaps concentrate in the pinned field set: the body objects
  `task` (beyond a scope-bound `task_id`), `config`; the typed shape and
  epoch rule of `cursor`; and the value scans for secret, latency and
  threshold material inside pinned fields.
- These verdicts are the input to step 3 (pin tests, red before the library
  changes) and step 5 (change manifest.py only as far as needed to go
  green) of this leaf. Nothing in this file changes code.

## Shape contract: pin versus library (DECIDED)

Re-slice A (2026-11-16) of ticket easybutt0n-171 records how the pinned
content built by `_pinned_content` (tests/test_checkpoint_manifest_pin.py)
differs from the document shape the manifest library validates. Each row
below is one difference the test-local adapter `_adapt_pinned_to_library`
(tests/test_checkpoint_manifest_pin.py) bridges today.

Status: DECIDED -- decided continuity1-op 2026-11-16, one round, evidence PR #206 body table at cc34ae96.
The LIBRARY is the decided native shape; the PIN stays the pinned exchange
contract; the ADAPTER is a permanent named boundary, not scaffolding.
Four standing guards: (a) digests are recomputed at the boundary on the
native form, never copied across; (b) scope keys are equality-checked
against the trusted handoff, never trusted from the document alone; (c) the adapter fails on a missing REQUIRED field by deferring: the field crosses as None and the LIBRARY refuses it, naming the field. An unnamed or extension field crosses into state verbatim and is refused by the library's closed-set rule (easybutt0n-171, rows 8/17 - L3, ~~OPEN~~ CLOSED 2026-12-01, manifest.py[def _require_closed_field_set] at the convergence point manifest.py[_require_closed_field_set(document, closed)] / manifest.py[_require_closed_field_set(document, {"document": DELTA_DOCUMENT_FIELDS})]). The adapter never drops a field. The test boundary maps PIN->LIBRARY only; no LIBRARY->PIN adapter exists in it.
(d) this section carries the decision receipt above.
Re-slice B (2026-11-16) moved the 31 pin tests onto the adapter. As a REPORT,
not a pass: 4 ENFORCED, 22 GAP (strict xfail naming the rule), 5
ADAPTER-LIMIT (left red with the reason). No manifest.py change is part of
this decision; library changes for the GAP rows are separate work.
Leaf L1 (2026-11-17) closes four of those GAP rows: the library boundary
(manifest.py[def validate_checkpoint_manifest]) now enforces the envelope mandatory-field rules
`schema_version` (with accepted-version compatibility), `base_digest`
(binding the trusted base via the recomputed comparison at manifest.py[computed != expected_base.get("digest")]),
`created_at` and `producer`, so their four pin tests pass; the other 18 GAP
rows and the 5 ADAPTER-LIMIT rows are unchanged.
Leaf L2 (2026-12-01) closes rows 6 and 2 of that GAP set in the same block:
`action` (required object with its five pinned subfields) and the `revision`
mirror (`revision.policy_revision` must equal the scope-bound
`policy_revision`, `revision.schema_version` must equal the envelope
`schema_version`), so `test_body_action_mandatory_with_stable_action_id` and
`test_edge20_body_revision_mirrors_the_envelope_exactly` pass. Guard (b) is
NOT exercised by these two rows: for them `_adapter_handoff` derived the
trusted scope from the adapted document itself, so the scope equality was a
tautology on this boundary. L2 rows 5 and 7 (`question` and `child`: null or
an object carrying the pinned subfields, a malformed one refused naming the
field) are added in the same block under ruling
c1op-171-rows57-gate-ii-a-20261201T1710Z (2026-12-01; it supersedes
c1op-171-rows57-option2-20261201T1606Z on the fixture design only), so
`test_body_question_conditional_and_well_formed` and
`test_body_child_conditional_and_well_formed` pass. Under that ruling
(Option ii-a, per-test trusted source) guard (b) IS exercised by rows 5 and
7 on this boundary: `_adapter_handoff` takes the positive leg's own
well-formed document -- a fresh `_head(...)`/`_delta(...)`/`_pinned_content()`
call and never the document under test --
so the scope equality and the trusted-base digest are checked against a
base the refused document did not derive, and the tautology no longer
holds. It is still not a runtime trust boundary: the trusted side in a test
is built by the test, and this text keeps saying so. The `question` rule
shipped presence + shape only at first; the state-outside-the-pinned-set
leg is split out as `test_body_question_state_outside_pinned_set_is_refused`.
Leaf L2 enum (2026-12-01) closes that leg under ruling
c1op-171-enum-slices-20261201T1740Z: the allowed set for `question.state`
(exactly `open` / `answered` / `withdrawn`, pin 3.2 #5 L203) and for
`child.child_state` (exactly `running` / `completed` / `failed` / `reaped`,
pin 3.2 #7 L205) are quoted into the library inside the same envelope
block, so a present `question` or `child` carrying a value outside its set
is refused naming the field while a MISSING one is still not refused. The
split test passes with no xfail mark, and the child enum leg rides inside
`test_body_child_conditional_and_well_formed`. Row 5 ends with "see section
6.2"; the pin has no section 6.2 (section 6 is one mapping table with no
subsections), so no cross-field rule rides along with the enum.
Leaf L3 (2026-12-01) closes rows 8 and 17 under spec
c1op-171-rows817-spec-20261201T2203Z: the pin's field set is quoted into
the library (manifest.py[Quoted from the pin: claude-code-teams@cognizio-overseer,], with the pin's line numbers -- 3.1
envelope L181-187, 3.2 body L199-205, the 3.2 closing paragraph L207-210
and section 7 L284-305), and `_require_closed_field_set`
(manifest.py[def _require_closed_field_set]) refuses a key outside it BY NAME
(`match=<key>`, closed-set message) at the ONE point every key-entry path
converges on -- after the scope merge (manifest.py[class CheckpointManifest], manifest.py[class DeltaManifest]), the
raw-mapping copy (manifest.py[def validate_checkpoint_manifest], manifest.py[def validate_delta_manifest]) and the `validate_chain`
re-copies (manifest.py[def validate_chain]) -- and BEFORE the self-digest (manifest.py[checkpoint self-digest mismatch], manifest.py[delta self-digest mismatch]) and the
trusted-base comparison (manifest.py[computed != expected_base.get("digest")]), so an unlisted key is never refused as a
content mismatch. The document is never edited (section 7: removal is a
validation, not a deletion). The rule is one mechanism with two texts: pin
3.2's closed set (row 8) and section 7's seventh removed element (row 17).
Through the same mechanism section 7 rows 1, 5 and 6 (narrative as its own
key, host/session identifiers, an embedded predecessor) are refused by
name and the removal-is-validation law becomes operative; rows 2-4
(secret, latency, threshold) can only arrive inside a pinned free-value
field on this boundary, which is a value scan, not a key rule, and they
read differs. `policy_revision` (pin 3.1 L181) is admitted as a top-level
scope key (the scope binding reads it, manifest.py[document scope mismatch:]) and `cursor`
(pin 3.2 #4 L202) as the dedicated slot (manifest.py[cursor: Any = None]); both are pin
fields, not library additions. The adapter docstring's carried list
(schema_version, base_digest, predecessor_digest, created_at, producer,
task, revision, config, question, action, child) cross-checks against the
pin name by name with no difference: the three pin names it does not list
-- policy_revision, cursor, terminal_content_digest -- are exactly the
three the adapter re-homes (scope key, cursor slot, recomputed
digest), each documented in the `_adapt_pinned_to_library` docstring.

Two rows name absences on the pin side, not library defects: the pin has
no tenant field and no checkpoint identity of its own. The library renders
a document's scope keys at the top level because `as_document` merges the
scope mapping into the rendered document (manifest.py[class CheckpointManifest:]).

| Field | Pin form | Library form | file:line in manifest.py |
|---|---|---|---|
| `tenant_id` | absent: the pin has no tenant field; the pinned trusted handoff carries `tenant_id` as a scope fact | top-level scope key; the document's value must equal the trusted handoff scope's value | manifest.py[document scope mismatch:] |
| `task_id` | nested: `task.task_id` inside the pinned `task` body object | top-level scope key; must equal the trusted handoff scope's value | manifest.py[document scope mismatch:] |
| `policy_revision` | envelope field on the manifest (pin 3.1) | top-level scope key read by the scope binding, not as an envelope field; must equal the trusted handoff scope's value | manifest.py[document scope mismatch:] |
| `checkpoint_id`, `sequence` | absent: the pin carries no checkpoint identity or sequence; the pinned handoff's `expected_base` names them | required document fields, compared for identity and sequence against the trusted base triple | manifest.py[class CheckpointManifest:], manifest.py[checkpoint identity does not match trusted base] |
| remaining pinned fields (`schema_version`, `base_digest`, `predecessor_digest`, `created_at`, `producer`, `task`, `revision`, `config`, `question`, `action`, `child`) | top-level fields on the pinned manifest | carried inside `state`, which the validator requires to be present and an object | manifest.py[class CheckpointManifest:], manifest.py[checkpoint state is missing or not] |
| `cursor` | top-level pinned body field (pin 3.2 rule 4) | dedicated `cursor` slot on the rendered document, digest-covered like the rest | manifest.py[cursor: Any = None], manifest.py["cursor": self.cursor] |
| digest field | `terminal_content_digest`: sha256 over the full pinned content minus that key | `digest`: sha256 over the document minus its own `digest` key, recomputed by the validator and only compared as carried | manifest.py[def document_digest], manifest.py[checkpoint self-digest mismatch] |
