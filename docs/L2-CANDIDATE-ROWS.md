# L2 candidate rows: which strict-xfail pin rows could become enforcing next

Task easybutt0n-171 (V1.5 T4.1 trusted checkpoint/delta manifests), slice L2
candidate set. This file is a PROPOSAL for continuity1-op, who rules on the
quoted lines; it changes no source, no test and no xfail mark. Every claim
below cites `file:line` at the base it was measured on, or the command and
sha that produced it. Where a file does not say something, this says
`not stated` rather than inferring it.

Base for every file:line in this document: `src/lh_harness/checkpoint/manifest.py`,
`tests/test_checkpoint_manifest_pin.py`, `docs/CONFORMANCE.md` as they exist at
commit `87773a36a456a4ae5d1b9412d7419629f5924085` (head of
`easybutt0n-171/impl-L1-envelope-mandatory`, the branch of OPEN PR #207, stacked
on `easybutt0n-171/leaf-b-manifest-pin-conformance` at `224a5696cb94e728a7f7d46cc0f973f87a2bcbb3`,
the branch of OPEN PR #206). "pin Lnnn" means line nnn of the W-3 F12 pin
document; that document lives in a different repository
(`docs/CONFORMANCE.md:14-17`: cogniziocompany/claude-code-teams, branch
cognizio-overseer, `docs/v15/t0.3/w3-schema-version-compatibility-pin.md`,
commit f345141aad6d0a1bcbe68e44b98549493b782487). The pin text is NOT in this
repository (grep of `docs/`, `tests/`, `src/` for
`w3-schema-version-compatibility-pin` and `W-3 F12` finds only pointers in
`docs/CONFORMANCE.md` and `tests/test_checkpoint_manifest_pin.py:1-18`), so
every pin clause quoted below is quoted from the CONFORMANCE.md row that
restates it, never from the pin itself; where only the pin would say it, this
file writes `not stated`.

Line-number convention for manifest.py. The 18 xfail reason strings in
`tests/test_checkpoint_manifest_pin.py` cite manifest.py lines as they were at
the #206 head `224a5696` (verified with `git show 224a5696:src/lh_harness/checkpoint/manifest.py`:
lines 481-484 there are the `state = document.get("state")` /
`require_mandatory(state, ...)` tail of `validate_checkpoint_manifest`). PR #207
added +82/-3 lines to manifest.py (`git diff --numstat 224a5696..87773a3 --
src/lh_harness/checkpoint/manifest.py`), so at the base of this document those
coordinates have moved. Every table row below
gives BOTH: the verbatim reason string (which carries the #206 coordinate) and
the function + line at HEAD `87773a3` that would have to change. The map,
verified at HEAD:

| #206-head coordinate (as quoted in the reasons) | HEAD `87773a3` | What lives there |
|---|---|---|
| manifest.py:268-272 | 268-272 | `_require_scope_binding` key loop (unchanged) |
| manifest.py:475-477 | 478-480 | self-digest recompute + compare in `validate_checkpoint_manifest` |
| manifest.py:475-479 | 478-480, 544 | self-digest + trusted-base comparison |
| manifest.py:478-479 | 544-559 | trusted-base comparison (envelope wording branch 545-558) |
| manifest.py:481-484 | 489-499, 561-563 | `state` read + envelope detection (489-499); state-object check + `require_mandatory` call (561-563) |
| (L1 block, added by #207) | 500-542 | `if envelope:` block: schema_version 503-510, base_digest 514-515, created_at 519-520, producer 524-525, task object 534-542 |
| manifest.py:516-519 | 595-598 | `validate_delta_manifest` predecessor identity + link rule |
| manifest.py:518-519 | 597-598 | delta `predecessor_digest` link rule |
| manifest.py:632-633 | 711-712 | `validate_chain` terminal-triple rule |

One more drift, surfaced because it is in the authoritative gap map:
`docs/CONFORMANCE.md:145` and `:147` cite the L1 block as `manifest.py:497-523`
and the trusted-base comparison as `manifest.py:525`. Those coordinates are
exact at commit `63858e9` (verified with `git show 63858e9:src/lh_harness/checkpoint/manifest.py`:
`if envelope:` at 497, last L1 raise at 522, `if computed != expected_base.get("digest")`
at 524-525) but at HEAD `87773a3` the same code is at 500-525 and 544, because
commit `87773a3` added the task-object rule (HEAD 527-542) and one docstring
line. This document does not fix CONFORMANCE.md; it only notes that the next
slice should re-cite those two lines when it touches the L1 paragraph.

## 1. BASELINE (measured on this base)

Command, run on the working tree at HEAD `87773a36a456a4ae5d1b9412d7419629f5924085`
on branch `easybutt0n-171/l2-candidate-rows`, with a clean `git status --porcelain`:

```
PYTHONDONTWRITEBYTECODE=1 python3 -m pytest tests/test_checkpoint_manifest_pin.py -q -p no:cacheprovider
```

Summary line, verbatim (first run):

```
14 passed, 18 xfailed in 0.25s
```

Second run of the same command, verbatim: `14 passed, 18 xfailed in 0.26s`.
The auditor of round 1 independently reproduced `14 passed, 18 xfailed` on the
same commit. 32 tests collected (`grep -c "^def test_"` on the test file = 32).

**Failing tests on this base: none.** 0 failed. The `-v` run
(`-v -p no:cacheprovider`, same env) shows 14 PASSED and 18 XFAIL, no FAILED,
no XPASS, no ERROR; the 18 XFAIL names are exactly the 18 rows of the table in
section 3.

Environment note for reproducibility. The run above needs one environment
adjustment on this host, and none of it touches the repository: the ambient
venv (`/home/harness/venv`) carries an installed `lh_harness-0.1.7` in its
site-packages, so `tests/conftest.py:36-48` removes every `sys.path` entry
that contains `site-packages` and an `lh_harness` directory, which is also
where `fastapi` lives; the conftest's own `import fastapi.testclient` at
`tests/conftest.py:75` then raises `ModuleNotFoundError: No module named
'fastapi'` and collection stops before any test runs. Setting `PYTHONPATH` to a
symlink alias of that site-packages directory whose path does not contain the
literal `site-packages` (here `/tmp/lhh-e171-pydeps/sp`) lets the run proceed;
`tests/conftest.py:16-18` still inserts this checkout's `src/` at `sys.path[0]`
so `lh_harness` resolves to the working tree (verified: `lh_harness.checkpoint.manifest.__file__`
= `<checkout>/src/lh_harness/checkpoint/manifest.py`). No file under the
repository was created or changed by the run (`PYTHONDONTWRITEBYTECODE=1` plus
conftest's `sys.dont_write_bytecode = True` at `tests/conftest.py:72`).

Provenance of the other counts in circulation (none of them is the baseline):

| Figure | Where it is stated | What it measures |
|---|---|---|
| `5 failed, 5 passed, 22 xfailed in 0.31s` | PR #206 body (`gh pr view 206 --json body`), "Re-slice B" section: "Final full-file summary after all 31 pin tests were moved onto `_adapt_pinned_to_library`" | the pin file at the #206 head, as recorded by the #206 author; not reproduced on this host this round |
| `5 failed, 2681 passed, 50 skipped, 23 xfailed, 4 warnings, 5 subtests passed in 169.96s (0:02:49)` | PR Gate run 43933296443, job 133531143395, `headSha` `224a5696cb94e728a7f7d46cc0f973f87a2bcbb3` (`gh run view 43933296443 --json headSha`; job log via `gh api repos/cogniziocompany/LongHorizon-Harness/actions/jobs/133531143395/logs`) | the WHOLE suite in CI at the #206 head; the 23 xfailed are 18 pin-file rows plus 5 elsewhere in the suite (exact files of the other 5: not stated in that log line) |
| `6 failed, 8 passed, 18 xfailed` | round-1 executor measurement of the #206 head `224a5696`, as recorded in the round-1 report | executor-captured; method and exact command: not stated in the round-1 record available to this round; NOT auditor-reproduced; NOT used anywhere in this document as a measurement |
| `5 failed, 9 passed, 18 xfailed` | PR #207 body, "Pin-file run at the final head (63858e9)" | the pin file at the intermediate L1 head `63858e9`, BEFORE commit `87773a3` |
| `2690 passed, 50 skipped, 19 xfailed, 4 warnings, 5 subtests passed in 168.22s (0:02:48)` | PR Gate run 44460170333, job 135344741093, on `87773a3` (`gh pr checks 207`) | the WHOLE suite in CI at this base; 0 `FAILED tests/test_checkpoint_manifest_pin.py` lines in that job log |

Discrepancies, noted and NOT resolved here:

* The request's figures ("5 fail / 5 pass / 22 xfail" and "the 5 ADAPTER-LIMIT
  failures") match the PR #206 body and the #206-head CI job (5 FAILED lines,
  all in the pin file). They do NOT match the base of this document, where the
  pin file is 0 failed / 14 passed / 18 xfailed (this section) and CI is green
  (run 44460170333). The request's figures are a #206-head snapshot, not a
  base measurement.
* The round-1 executor figure `6 failed, 8 passed, 18 xfailed` for the #206
  head differs from both the #206 body (`5/5/22`) and the #206 CI job (5
  pin-file FAILED lines). Which of 6 or 5 is right at `224a5696` is not
  determined by this round; this document uses the CI job log (5 names, quoted
  in section 2) as the #206-head failing list because it is the only record
  with a run id and a head sha attached.
* The 22 (at #206 head) vs 18 (at this base) strict-xfail count is explained
  by L1: PR #207 de-xfailed exactly 4 rows (PR #207 body, "L1 closes exactly
  four GAP rows"; commit subjects `e2e0c64`, `ecc9735`, `b76016d`, `b60e0b2`
  in `git log --oneline 224a5696..87773a3`), and 22 - 4 = 18.

## 2. WHY #206's PR Gate is red

Failing job: **`build + test (pytest)`** in workflow **`PR Gate`**
(`gh pr checks 206`: `build + test (pytest)	fail	3m6s`; `gh pr view 206
--json statusCheckRollup` names the workflow). Run id **43933296443**, job id
**133531143395**, `event` `pull_request`, `headBranch`
`easybutt0n-171/leaf-b-manifest-pin-conformance`, `headSha`
`224a5696cb94e728a7f7d46cc0f973f87a2bcbb3`, `conclusion` `failure`
(`gh run view 43933296443 --json ...`). The sibling job `secret-scan
(gitleaks, blocking)` (job 133531142738) passed. All of this is
executor-captured this round from the GitHub API, read-only.

CI command (from the job log): `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python
-m pytest -p no:cacheprovider -q -rf` over the whole suite. Job-log summary
line, verbatim:

```
5 failed, 2681 passed, 50 skipped, 23 xfailed, 4 warnings, 5 subtests passed in 169.96s (0:02:49)
```

Exact failing tests, verbatim from the job log's `short test summary info`
block (all five are in `tests/test_checkpoint_manifest_pin.py`), with each
one's RULE_STATUS classification at the #206 head and its outcome at this base
from the section-1 `-v` run:

| # | CI FAILED test (PR Gate 43933296443) | RULE_STATUS at `224a5696` | Outcome at base `87773a3` | Turned green by |
|---|---|---|---|---|
| 1 | `test_neg39_envelope_policy_revision_mandatory_and_stale_revision_refused` | ADAPTER-LIMIT (reason at HEAD `tests/test_checkpoint_manifest_pin.py:260-265`) | PASSED | #207 commit `87773a3` (tolerant adapter lift; see below) |
| 2 | `test_pos05_envelope_terminal_content_digest_mandatory` | ADAPTER-LIMIT (`:275-280`) | PASSED | #207 commit `87773a3` |
| 3 | `test_body_task_object_mandatory_with_stable_ids` | ADAPTER-LIMIT (`:296-302`) | PASSED | #207 commit `87773a3` (new task rule, `manifest.py:534-542`) |
| 4 | `test_pos05_digest_covers_full_content_except_the_digest_field_itself` | ADAPTER-LIMIT (`:346-355`) | PASSED | #207 commit `87773a3` (refusal wording, `manifest.py:553-558`) |
| 5 | `test_pos16_restore_side_validation_covers_content_predecessor_and_terminal` | ADAPTER-LIMIT (`:389-396`) | PASSED | #207 commit `87773a3` (refusal wording, `manifest.py:553-558`) |

So all 5 of #206's red tests are green at this base, and #207 turned them
green. Within #207, the PR body records that at the intermediate head
`63858e9` the pin file was still `5 failed, 9 passed, 18 xfailed` ("failed
unchanged"); the four rule commits (`e2e0c64`..`b60e0b2`) and the CONFORMANCE
line (`63858e9`) moved 4 GAP rows from xfail to pass and left the 5 failures
in place. The single commit `87773a3` ("easybutt0n-171: L1 closes the 5
ADAPTER-LIMIT rows - task rule, terminal wording, tolerant boundary", `git log
-1 --format=%s 87773a3`) is the one that turned the 5 red. Its commit body
(`git log -1 --format=%b 87773a3`) states: "The five PR Gate failures were the
gap map's ADAPTER-LIMIT rows, and both sides of the boundary were at fault",
and attributes the fix to (a) a new rule for the pin 3.2 #1 `task` object in
`manifest.py`, (b) the envelope trusted-base refusal now naming
`terminal_content_digest` alongside `base_digest`, and (c) a tolerant test
adapter ("the pin test adapter crashed with KeyError before validation when a
leg deleted policy_revision or task ... The lifts are tolerant now"). Item (c)
is a change to the test file's adapter, `tests/test_checkpoint_manifest_pin.py:1541-1550`
(`_adapt_pinned_to_library` now uses `.get(...)`/`None` instead of indexing;
`git show 87773a3 -- tests/test_checkpoint_manifest_pin.py` shows
`pinned["task"]["task_id"]` -> `task_object.get("task_id")` and
`pinned["policy_revision"]` -> `pinned.get("policy_revision")`, +12/-3 in that
file per `git show --numstat --format= 87773a3`); the same commit body says
"No assertion, regex, expected message or RULE_STATUS row changed".

PR #207's own PR Gate at `87773a3` is green: run **44460170333**, job
**135344741093** `build + test (pytest)` pass, job 135344740568 `secret-scan`
pass (`gh pr checks 207`), job-log summary `2690 passed, 50 skipped, 19
xfailed, 4 warnings, 5 subtests passed in 168.22s (0:02:48)`, 0 pin-file
FAILED lines.

## 3. Every remaining strict-xfail row (18)

Scope: every test in `tests/test_checkpoint_manifest_pin.py` that carries
`@pytest.mark.xfail(`. There are exactly 18 such marks (grep `xfail` on the
file: decorator lines 554, 660, 716, 758, 791, 849, 888, 1028, 1149, 1205,
1299, 1317, 1344, 1368, 1392, 1411, 1433, 1460; lines 247 and 253 are comments).
Strictness source: every one of the 18 marks passes `strict=True` as its own
keyword argument (e.g. `:555`, `:661`, `:717`, ...); `pyproject.toml:65-69`
(`[tool.pytest.ini_options]`) sets no `xfail_strict`, so a pass would be an
XPASS failure solely because of the per-mark argument. The 18 XFAIL outcomes
of the section-1 `-v` run are exactly these 18 names.

Column notes. "xfail reason (verbatim)" is the `reason=` string of the
decorator, joined across its source lines with no other change; the
`RULE_STATUS` dict entry for the same test (`tests/test_checkpoint_manifest_pin.py:258-441`)
is a separate string and is NOT quoted as the reason. "CONFORMANCE.md row"
quotes the row's leading identifier verbatim from `docs/CONFORMANCE.md`
(that file has no id column; rows are identified by section + rule number +
pin line). "Would change" names the function and HEAD line; every row's rule
would sit in the same place L1 put its rules, the `if envelope:` block of
`validate_checkpoint_manifest` (`manifest.py:500-542`), unless the row says
otherwise. "Size" is this author's estimate (S = one presence/shape check in
the L1 block; M = a rule plus a helper or a per-subfield loop; L = a new
trusted-side carrier, a new scan over state, or a change to the boundary
itself); it is not a ruling.

| # | Test name | xfail mark | xfail reason (verbatim) | CONFORMANCE.md row | Would change (name + HEAD line) | Size |
|---|---|---|---|---|---|---|
| 1 | `test_edge16_envelope_predecessor_digest_null_only_for_the_chain_head` | `:554` (`strict=True` `:555`) | GAP: no rule reads state.predecessor_digest; the native link rule (manifest.py:518-519) is unreachable, a state rule would sit at manifest.py:481-484 | 3.1 `predecessor_digest`: string or null, required; digest of the immediately preceding manifest, null for the chain head (L185) -- `docs/CONFORMANCE.md:55` | new rule in `validate_checkpoint_manifest` L1 block (`manifest.py:500-542`): `state.predecessor_digest` present (missing leg `:571-575`), and non-null refused because the adapter maps every pinned manifest to a base checkpoint (`:1556-1558`, `ADAPTER_BASE_CHECKPOINT_ID` at `:1505`), which covers the head-with-link leg `:577-579` and the null-delta leg `:581-583` | M |
| 2 | `test_edge20_body_revision_mirrors_the_envelope_exactly` | `:660` (`:661`) | GAP: no rule reads state.revision or checks its mirror fields (would live at require_mandatory + mirror check, manifest.py:481-484) | 3.2 rule 2 `revision`: object, required; `policy_revision` and `schema_version` mirrored from the envelope, plus `source_revision`; mirrored fields disagreeing with the envelope make the manifest invalid (L200) -- `docs/CONFORMANCE.md:64` | new rule in L1 block: `state.revision` is a Mapping with `policy_revision`, `schema_version`, `source_revision`; `revision.policy_revision` == the scope-bound `policy_revision` (reader `manifest.py:268-272`); `revision.schema_version` == `state.schema_version` (`manifest.py:505`); 4 legs at `tests/test_checkpoint_manifest_pin.py:676-713` | M |
| 3 | `test_edge35_body_config_mandatory_named_and_matching_config_in_force` | `:716` (`:717`) | GAP: no rule requires state.config or checks it against the trusted config in force (would live at require_mandatory + trusted-value check, manifest.py:481-484) | 3.2 rule 3 `config`: object, required; immutable, named, digest-covered value map; key set fixed by the W-2 store inventory, shape pinned here (L201) -- `docs/CONFORMANCE.md:65` | new rule in L1 block: `state.config` is a Mapping (missing leg `:735-739`); the extra-key and changed-value legs (`:741-750`) need the config in force from the trusted side, and `TrustedHandoff` (`manifest.py:218-234`) has no such field, `from_document` (`:237-250`) drops `config_in_force` from the document built at `tests/test_checkpoint_manifest_pin.py:220-222`, and `_adapter_handoff` (`:1569-1594`) passes none | L |
| 4 | `test_neg39_body_cursor_requires_epoch_and_stale_epoch_is_refused` | `:758` (`:759`) | GAP: no rule checks the cursor slot's shape or epoch (would live beside require_mandatory, manifest.py:481-484) | 3.2 rule 4 `cursor`: object, required; `scope`, `position`, `epoch`; a cursor with no epoch or a superseded epoch is stale and must be rejected (L202) -- `docs/CONFORMANCE.md:66` | new rule reading `document["cursor"]` (slot `manifest.py:121`, serialized `:129`) in `validate_checkpoint_manifest`, before `manifest.py:561-563`: object with `scope`/`position`/`epoch` (legs `:774-782`); the stale leg (`:784-788`) needs `epoch_in_force` on the trusted side, which `TrustedHandoff` (`manifest.py:218-234`) does not carry (same gap as row 3) | L |
| 5 | `test_body_question_conditional_and_well_formed` | `:791` (`:792`) | GAP: no rule reads state.question (would live at require_mandatory + shape check, manifest.py:481-484) | 3.2 rule 5 `question`: object or null, conditional; present exactly when the work item has an open question; `question_id`, `asker`, `answerer`, `request_scope`, `state`, `answer` (L203) -- `docs/CONFORMANCE.md:67` | new rule in L1 block: `state.question` is None or a Mapping with the six pinned keys; `state` in a pinned set ("limbo" refused, leg `:820-831`); the "answered" object must still validate (`:833-846`); the "present exactly when" predicate has no trusted-side signal to test against in this file (whether it is in scope: `not stated` in CONFORMANCE.md:67 beyond "No `question` field and no conditional-presence predicate") | M |
| 6 | `test_body_action_mandatory_with_stable_action_id` | `:849` (`:850`) | GAP: no rule requires state.action or its pinned subfields (would live at require_mandatory, manifest.py:481-484) | 3.2 rule 6 `action`: object, required; `action_id`, `kind`, `arguments_digest`, `dispatch_state`, `receipt_ref`; stable action ids (L204) -- `docs/CONFORMANCE.md:68` | new rule in L1 block, same shape as the task rule `manifest.py:534-542`: `state.action` is a Mapping carrying the five pinned subfields (legs `:864-885`); "stable action ids" beyond presence: `not stated` in the test body | S |
| 7 | `test_body_child_conditional_and_well_formed` | `:888` (`:889`) | GAP: no rule reads state.child (would live at require_mandatory + shape check, manifest.py:481-484) | 3.2 rule 7 `child`: object or null, conditional; present exactly when a child is spawned; `child_id`, `child_kind`, `parent_manifest_digest`, `child_state`, `child_receipt_ref` (L205) -- `docs/CONFORMANCE.md:69` | new rule in L1 block: `state.child` is None or a Mapping with the five pinned keys (partial leg `:903-912`); the spawned object must still validate (`:914-926`); `parent_manifest_digest` binding to an actual parent: `not stated` in the test body | M |
| 8 | `test_neg26_body_field_set_is_closed_unlisted_field_refused` | `:1028` (`:1029`) | GAP: the closed-set scan is not native -- an unlisted field crosses inside state and validates (would live at a state-field allowlist beside require_mandatory, manifest.py:481-484) | 3.2 rule 8b closed set, closure: the manifest field set is a closed set; a manifest may not carry a field outside it; adding a field requires a new `schema_version` (L208-210) -- `docs/CONFORMANCE.md:71` | new state-key allowlist check in `validate_checkpoint_manifest` after envelope detection (`manifest.py:489-499`): any `state` key outside the pinned set (`tests/test_checkpoint_manifest_pin.py:102-119` names the 14 pinned fields; the adapter copies every non-`policy_revision`/`cursor` key into `state` at `:1551-1555`) refused with "unlisted" in the message (`:1045-1050`) | M |
| 9 | `test_edge16_predecessor_digest_carried_by_every_manifest_and_null_at_head` | `:1149` (`:1150`) | GAP: no rule reads state.predecessor_digest; the head/delta distinction is erased by the boundary (would sit at manifest.py:481-484) | 4.3 row 1 Every manifest carries `predecessor_digest`: the terminal content digest of the manifest it follows, or null for the chain head (L245-246) -- `docs/CONFORMANCE.md:85` | same rule as row 1 of this table (presence of `state.predecessor_digest`); the null-delta leg (`:1174-1179`) is refused by the same presence check because the boundary maps a delta to a base checkpoint; the honest-head legs (`:1163-1172`) must keep validating | M (shares row 1's rule) |
| 10 | `test_neg25_broken_predecessor_link_is_refused` | `:1205` (`:1206`) | GAP: a broken predecessor link rides inside state with no rule refusing it; the native link rule (manifest.py:518-519) is unreachable through the boundary | 4.3 row 3 A predecessor link resolving to a manifest whose stored terminal content digest does not equal the linking value is a broken link and makes the whole chain segment from that point untrusted (L250-253) -- `docs/CONFORMANCE.md:87` | a rule that compares `state.predecessor_digest` to a trusted predecessor digest; `validate_checkpoint_manifest` receives only the base triple (`manifest.py:450-453`, `handoff.expected_base` `:472`), and the native link rule at `manifest.py:597-598` is in `validate_delta_manifest`, which the boundary never reaches because every pinned manifest is adapted to a `CheckpointManifest` (`tests/test_checkpoint_manifest_pin.py:1556-1565`); legs `:1220-1248` | L |
| 11 | `test_neg26_removed_narrative_text_is_refused` | `:1299` (`:1300`) | GAP: no rule scans state values for narrative text (would live at a removed-element scan beside require_mandatory, manifest.py:481-484) | section 7 row 1 Free-form narrative / summary text removed (L293) -- `docs/CONFORMANCE.md:99` | new removed-element scan over `state` values in `validate_checkpoint_manifest` (beside `manifest.py:561-563`): what "narrative text" recognises is `not stated` in CONFORMANCE.md:99; the test's leg is `summary="the run went well and everyone was happy"` (`:1311`) | L |
| 12 | `test_neg26_removed_secret_material_is_refused` | `:1317` (`:1318`) | GAP: no rule scans state values for secret material (would live at a removed-element scan beside require_mandatory, manifest.py:481-484) | section 7 row 2 Secret material, credential values or private key material removed (L294) -- `docs/CONFORMANCE.md:100` | same scan: recognition rule for "secret material" is `not stated` in CONFORMANCE.md:100 ("No rule rejects secret-looking keys or values") | L |
| 13 | `test_neg26_removed_latency_or_timing_values_are_refused` | `:1344` (`:1345`) | GAP: no rule scans state values for latency or timing values (would live at a removed-element scan beside require_mandatory, manifest.py:481-484) | section 7 row 3 Latency, timing or performance values removed (L295) -- `docs/CONFORMANCE.md:101` | same scan: recognition rule `not stated` in CONFORMANCE.md:101 ("No rejection rule.") | L |
| 14 | `test_neg26_removed_threshold_or_slo_values_are_refused` | `:1368` (`:1369`) | GAP: no rule scans state values for threshold or SLO values (would live at a removed-element scan beside require_mandatory, manifest.py:481-484) | section 7 row 4 Threshold values, targets or SLOs removed (L296) -- `docs/CONFORMANCE.md:102` | same scan: recognition rule `not stated` in CONFORMANCE.md:102 ("No rejection rule.") | L |
| 15 | `test_neg26_removed_host_or_session_identifiers_are_refused` | `:1392` (`:1393`) | GAP: no rule scans state keys/values for host or session identifiers (would live at a removed-element scan beside require_mandatory, manifest.py:481-484) | section 7 row 5 Host identifiers, node names or session identifiers removed (L297) -- `docs/CONFORMANCE.md:103` | same scan over keys AND values: recognition rule `not stated` in CONFORMANCE.md:103 ("Nothing forbids environment-identifying keys") | L |
| 16 | `test_neg26_removed_embedded_predecessor_content_is_refused` | `:1411` (`:1412`) | GAP: no rule refuses an embedded predecessor document inside state (would live at a removed-element scan beside require_mandatory, manifest.py:481-484) | section 7 row 6 The predecessor's content itself removed; linking is by digest only (L298) -- `docs/CONFORMANCE.md:104` | same scan: a `state` value that is itself a manifest-shaped Mapping refused; CONFORMANCE.md:104 says only that raw-mapping validation "does not reject a document that embeds predecessor content" | L |
| 17 | `test_neg26_removed_unlisted_or_extension_field_is_refused` | `:1433` (`:1434`) | GAP: the closed-set scan is not native and there is no version gate (would live at a state-field allowlist beside require_mandatory, manifest.py:481-484) | section 7 row 7 An unlisted or extension field removed; any extension requires a new `schema_version` (L299) -- `docs/CONFORMANCE.md:105` | shares row 8's state-key allowlist (`manifest.py:489-499`); the "future-schema leg" needs the version gate that L1 already added at `manifest.py:503-510` to also fire for an unlisted `schema_version` when an extension key is present; whether that is the intended interaction is `not stated` in CONFORMANCE.md:105 | M (shares row 8's allowlist) |
| 18 | `test_edge20_removal_is_validation_not_deletion` | `:1460` (`:1461`) | GAP: no removed-element rule fires, so the offending document is not refused and the non-mutation check never runs (would live beside require_mandatory, manifest.py:481-484) | section 7 row 8 Removal is a validation, not a deletion: a manifest carrying a removed element is invalid and must be refused, never edited to strip the element, because editing would change its digest and break the link that referenced it (L301-304) -- `docs/CONFORMANCE.md:106` | no new check of its own: the test (`:1474-1483`) adds a top-level `host` key to a delta (the adapter carries it into `state` at `:1551-1555`), expects `IncompleteContext` with `match="removed element"` (`:1481`), and then asserts the document was not mutated (`:1483`); so it needs a section-7 detection rule (rows 11-16) to fire first, with "removed element" in the message; CONFORMANCE.md:106 already records the refuse-not-repair half as `conforms` (`manifest.py:34-36`, `:53-59`); the rule "would live beside require_mandatory" | M (blocked by the scan) |

Count check: 18 rows, one per xfail decorator line listed above, one per XFAIL
in the section-1 `-v` run.

## 4. PROPOSED L2 SET (proposal only -- the ruling belongs to continuity1-op)

Selection rule applied: the smallest coherent step after L1 that stays inside
the block L1 opened. L1 enforced the envelope mandatory fields and then, in
its last commit, the first body object (`task`) with a presence-plus-subfield
rule (`manifest.py:527-542`). The natural next step is the rest of the 3.2
body objects that need only presence and shape on the manifest side, with no
new trusted-side carrier and no new scan: the rows whose reason says "would
live at require_mandatory" or "require_mandatory + shape check" and whose test
refuses with the field's own name.

### Rows to take (4)

| Row (section-3 #) | Test that flips xfail -> pass | Reason (one sentence) |
|---|---|---|
| 6 | `test_body_action_mandatory_with_stable_action_id` | It is the exact shape of the `task` rule L1 just added (`manifest.py:534-542`): one required Mapping with a fixed subfield list, refused with "action" in the message, and it needs nothing from the trusted side. |
| 5 | `test_body_question_conditional_and_well_formed` | Same block, one step richer: None-or-Mapping with a fixed key set plus a pinned enum on `state`, and the "answered" object must keep validating, so it exercises the allow-list style the slice needs. |
| 7 | `test_body_child_conditional_and_well_formed` | Same shape as row 5 (None-or-Mapping, five pinned keys), so taking it with 5 and 6 makes the three body objects one rule pattern applied three times. |
| 2 | `test_edge20_body_revision_mirrors_the_envelope_exactly` | It closes the 3.2 body-object group with the only mirror rule, and both of its mirror targets are already in hand at HEAD: the scope-bound `policy_revision` (`manifest.py:268-272`) and the L1-validated `state.schema_version` (`manifest.py:505`). |

Tests that would flip: `test_body_action_mandatory_with_stable_action_id`,
`test_body_question_conditional_and_well_formed`,
`test_body_child_conditional_and_well_formed`,
`test_edge20_body_revision_mirrors_the_envelope_exactly` (4 xfail -> 4 pass;
expected pin-file summary after such a slice: `18 passed, 14 xfailed`, 0
failed -- a prediction, not a measurement).

Where the change would live, for all four: new rules inside the
`if envelope:` block of `validate_checkpoint_manifest`, between the existing
producer rule (`manifest.py:524-525`) and the trusted-base comparison
(`manifest.py:544`), in the same style as the task rule (`manifest.py:534-542`).
No change to `TrustedHandoff` (`manifest.py:218-250`), to the adapter
(`tests/test_checkpoint_manifest_pin.py:1509-1566`) or to `_adapter_handoff`
(`:1569-1594`) is needed for these four; the test's own handoff already
carries everything they read (row 2 reads `document["policy_revision"]` via
the scope binding and `state["schema_version"]` via the L1 gate).

Each row would also have its `@pytest.mark.xfail(` decorator removed when
enforced (that is how L1 de-xfailed its four rows; PR #207 body: "each
de-xfailed with its library enforcement"). That removal is part of the
enforcing slice, NOT of this proposal.

### Rows NOT taken next, and why

| Row (section-3 #) | Test | Why not next |
|---|---|---|
| 3 | `test_edge35_body_config_mandatory_named_and_matching_config_in_force` | Two of its three legs need the config in force from the trusted side (`tests/test_checkpoint_manifest_pin.py:741-750`), and `TrustedHandoff` has no field for it (`manifest.py:218-234`); that is a trusted-schema change, a different area of manifest.py than the body-object block. |
| 4 | `test_neg39_body_cursor_requires_epoch_and_stale_epoch_is_refused` | The stale-epoch leg (`:784-788`) needs `epoch_in_force` on the trusted side, same gap as row 3; the shape legs alone would leave the test red, so it cannot be a partial take. |
| 1, 9 | `test_edge16_envelope_predecessor_digest_null_only_for_the_chain_head`, `test_edge16_predecessor_digest_carried_by_every_manifest_and_null_at_head` | Both are the same presence rule, but they are the first half of the predecessor-link group whose second half (row 10) needs a design decision about how a base checkpoint learns its predecessor through the boundary; taking 1+9 alone would enforce "present" while "correct" stays open, and the two halves belong in one slice. |
| 10 | `test_neg25_broken_predecessor_link_is_refused` | Needs a trusted predecessor digest that `validate_checkpoint_manifest` does not receive (`manifest.py:450-453`) and the native link rule is unreachable through the boundary (`manifest.py:597-598`); a boundary change, not an L1-block rule. |
| 8, 17 | `test_neg26_body_field_set_is_closed_unlisted_field_refused`, `test_neg26_removed_unlisted_or_extension_field_is_refused` | The state-key allowlist is a real rule and self-contained, but it is the entry point of the section-7 scan family (rows 11-18 depend on the same "what is allowed in `state`" decision) and its interaction with the L1 version gate is `not stated` in CONFORMANCE.md:105; it should be sliced deliberately, with its own decision, after the body objects. |
| 11-16, 18 | the seven `test_neg26_removed_*` / `test_edge20_removal_is_validation_not_deletion` rows | They all need a new removed-element scan whose recognition rules (narrative, secret, latency, threshold, host/session) are `not stated` in CONFORMANCE.md:99-104; the scan is a new area of manifest.py and the largest single step in the table, so it is the last slice, not the next one. |

Order this proposal implies (not part of the proposal's ruling): L2 = rows
6, 5, 7, 2 (this section); then the closed-set allowlist (8, 17); then a
trusted-side slice for `config`/`cursor` (3, 4); then the predecessor group
(1, 9, 10); then the removed-element scan (11-16, 18). Whether that order is
right is continuity1-op's call.

## 5. The 5 ADAPTER-LIMIT failures: in scope for an enforcement slice, or permanent by design?

Historical verdict first, because that is what the evidence supports. At the
#206 head `224a5696` the five tests were red by design, and the repository
says so in three places:

* `docs/CONFORMANCE.md:140-143`: "Re-slice B (2026-11-16) moved the 31 pin
  tests onto the adapter. As a REPORT, not a pass: 4 ENFORCED, 22 GAP (strict
  xfail naming the rule), 5 ADAPTER-LIMIT (left red with the reason). No
  manifest.py change is part of this decision; library changes for the GAP
  rows are separate work."
* `tests/test_checkpoint_manifest_pin.py:250-253`: "``ADAPTER-LIMIT: ...`` --
  a leg cannot be expressed through the fixed boundary at all (the adapter
  lifts or recomputes the pinned field, or the pin's refusal wording belongs
  to a plane the boundary cannot reach).  The test stays red with no xfail."
* PR #206 body (`gh pr view 206 --json body`, Re-slice B): "The 5 failures
  are exactly the 5 ADAPTER-LIMIT rows (each stays red by design: a leg cannot
  be expressed through the fixed boundary)."

And the shape contract that makes the boundary itself permanent is DECIDED:
`docs/CONFORMANCE.md:132-134` -- "Status: DECIDED -- decided continuity1-op
2026-11-16, one round, evidence PR #206 body table at cc34ae96. The LIBRARY
is the decided native shape; the PIN stays the pinned exchange contract; the
ADAPTER is a permanent named boundary, not scaffolding." So "by design" at the
#206 head meant: the five tests were expected to stay red with no xfail mark,
and closing them was not part of #206.

They are no longer red. At this base `87773a3` all five PASS (section 1,
`-v` run), and PR #207's commit `87773a3` is titled "easybutt0n-171: L1 closes
the 5 ADAPTER-LIMIT rows - task rule, terminal wording, tolerant boundary"
(`git log -1 --format=%s 87773a3`). Its body says both sides were at fault and
names what changed: a `task` rule in manifest.py, refusal wording that now
names `terminal_content_digest`, and a tolerant adapter lift. So the honest
statement is: the five rows were a permanent-by-design verdict about #206's
head, and #207 revised that verdict by changing both the library and the
adapter; whether the result is still an "ADAPTER-LIMIT" is a question the files
do not answer (`not stated`).

Tension to surface, not resolve:

* `docs/CONFORMANCE.md:144-149` (the L1 paragraph PR #207 added in commit
  `63858e9`) ends: "so their four pin tests pass; the other 18 GAP rows and the
  5 ADAPTER-LIMIT rows are unchanged." That sentence was true at `63858e9`
  (PR #207 body: `5 failed, 9 passed, 18 xfailed` at that head).
* Commit `87773a3`'s subject says "L1 closes the 5 ADAPTER-LIMIT rows", and
  the five tests pass at HEAD; `docs/CONFORMANCE.md:149` was not updated by
  that commit (`git show 87773a3 --stat` lists exactly two files,
  `src/lh_harness/checkpoint/manifest.py` +34/-7 and
  `tests/test_checkpoint_manifest_pin.py` +12/-3 -- the tolerant adapter
  lift -- and no doc), so at HEAD the gap map and the commit subject disagree.
* `tests/test_checkpoint_manifest_pin.py:258-441` (`RULE_STATUS`) still
  classifies the five as `ADAPTER-LIMIT: ...` with the #206-era reasons, and
  `:250-253` still says "The test stays red with no xfail", which at HEAD is
  not what happens (they pass). The `87773a3` commit body says "No assertion,
  regex, expected message or RULE_STATUS row changed", which is consistent
  with the file but means the RULE_STATUS report now overstates the red set.

For the next slice this means: the 5 ADAPTER-LIMIT rows are NOT candidates
for an enforcement slice, because there is nothing left to enforce -- they
already pass at this base and carry no xfail mark. What they need is a
documentation decision, outside this proposal's scope: either
`docs/CONFORMANCE.md:144-149` and `RULE_STATUS` (`tests/test_checkpoint_manifest_pin.py:260-265`,
`:275-280`, `:296-302`, `:346-355`, `:389-396`) are updated to record that
the five were closed by `87773a3`, or someone rules that the tolerant-adapter
change (`tests/test_checkpoint_manifest_pin.py:1541-1550`) altered the fixed
boundary the DECIDED shape contract describes (`docs/CONFORMANCE.md:133-139`,
guard (c): "the adapter fails on unnamed fields in both directions (closed
set, no silent drops)"). Whether the tolerant lift is compatible with guard
(c) is `not stated` anywhere in the repository.

## Provenance of this file

* Written on branch `easybutt0n-171/l2-candidate-rows` at base `87773a3`; the
  only file added; no source, test or xfail mark changed; pin-file pytest
  before and after this file: `14 passed, 18 xfailed`.
* Every `file:line` was re-read from the working tree at `87773a3` in the
  round this file was written; every `git show`/`git diff`/`git log` and every
  `gh` query named above was run read-only in that round. GitHub job-log
  lines are executor-captured from the API and are labelled as such where
  quoted.
* The request's "5 fail / 5 pass / 22 xfail" and the round-1 executor's
  "6 failed, 8 passed, 18 xfailed" are both #206-head figures and are quoted
  only as records with their provenance; neither is a measurement of this
  base.
