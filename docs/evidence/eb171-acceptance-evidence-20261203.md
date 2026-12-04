# easybutt0n-171 (T4.1 trusted checkpoint and delta manifests) — acceptance evidence packet

Evidence date: 2026-12-03. Evidence only — no code change. Nothing under `src/`,
`tests/`, `docs/CONFORMANCE.md`, or any config was modified to produce this packet.

## 1. Repository, base sha, and the acceptance line

| Item | Value |
|---|---|
| Repository | `cogniziocompany/LongHorizon-Harness` |
| Evidence base sha (main, full 40) | `d61b99ee86e8cb152aac548fda0b611f8bdbfb36` |
| Commit date | `2026-12-03T08:13:19-08:00` |
| Commit subject | `Merge pull request #254 from cogniziocompany/easybutt0n-171/b3j-opening-count-guard` |
| Branch carrying this packet | `easybutt0n-171/acceptance-evidence`, cut from exactly `d61b99ee…` (no reset, no rebase) |
| `git merge-base --is-ancestor d61b99ee <HEAD>` | 0 (HEAD *is* d61b99ee at the time of evidence gathering) |
| Working tree at evidence time | clean (`git status --porcelain` empty; only ignored `.pytest_cache/`, `src/lh_harness/__pycache__/`, `tests/__pycache__/`) |

The ticket's ACCEPTANCE line, quoted verbatim from the request:

> python3 -m pytest tests -q; attach schema fixtures, exact base/head, digest/predecessor/removal/completeness/retention positives and missing/truncated/wrong-policy negatives. Source review, current-main integration, deployed schema read-back, native checkpoint and independent QA are separate required evidence stages.

F3 (citation conformance) is complete (LHH#238–#254) — see section 7.

**Drift note.** `git fetch origin main` immediately before branching showed `origin/main` had
advanced to `0321a4c9b25e483ebcfb1529f7bbc80a96cbe8ce` (2 commits past d61b99ee:
`91f467d0` "easybutt0n-17: mask bare tokens and URL credentials in stored CLI transcripts (v2)" and
its merge `0321a4c9`, PR #255). Those commits touch only `src/lh_harness/adapters/cli_agent.py`
and add `tests/test_cli_agent_redact.py`; nothing under `src/lh_harness/checkpoint/`, its tests,
`docs/CONFORMANCE.md`, or CI changed. The evidence sha and the branch base therefore remain
d61b99ee as the request permits ("d61b99ee or later; record the exact sha"). The PR base is
`main`, so GitHub will show the branch as 2 commits behind main; that is expected and is not a
conflict.

## 2. DO(1) — `python3 -m pytest tests -q` at d61b99ee

Pytest was executed **once per interpreter** at the evidence sha on a clean tree and was **not
re-run** for this packet. Both raw logs are preserved outside the repository (not committed):
`raw/pytest-main-d61b99ee.log` (1799 B, 30 lines) and `raw/pytest-main-d61b99ee-venv.log`
(29736 B, 524 lines) in the harness workspace. Only the summary lines and root-cause lines are
quoted here.

### 2.1 Run A — system interpreter (collection interrupted)

| Item | Value |
|---|---|
| Command | `python3 -m pytest tests -q` |
| Interpreter | system `python3` → `/usr/bin/python3`, Python 3.12.3 |
| Environment | user site-packages `~/.local/lib/python3.12/site-packages/` on `PYTHONPATH`; broken `psycopg` 3.3.9 present there (no `psycopg_c`, no `psycopg_binary`, no libpq) |
| Summary line (verbatim, log line 30) | `6 skipped, 1 error in 4.66s` |
| Interrupted line (verbatim, log line 29) | ` Interrupted: 1 error during collection ` |

Counts: 0 passed, 0 failed, **6 skipped, 1 error**, 0 xfailed. The suite did **not** run past
collection.

Collection-error root cause (verbatim, log lines 3, 10-11, 22-26):

```
_____________ ERROR collecting tests/webapi/test_pg_migrations.py ______________
tests/webapi/test_pg_migrations.py:31: in <module>
    pytest.importorskip("psycopg")
E   ImportError: no pq wrapper available.
E   Attempts made:
E   - couldn't import psycopg 'c' implementation: No module named 'psycopg_c'
E   - couldn't import psycopg 'binary' implementation: No module named 'psycopg_binary'
E   - couldn't import psycopg 'python' implementation: libpq library not found
```

Explanation: `tests/webapi/test_pg_migrations.py:31` calls `pytest.importorskip("psycopg")`.
`importorskip` only skips on `ImportError` raised *at the top level of the import*; the
user-site `psycopg` package exists, so the skip does not fire, and its own `pq/__init__.py`
raises a second `ImportError` during module execution which pytest reports as a collection
**error** rather than a skip. The result is an environment artefact, not a test failure. It is
why run B was performed in an isolated venv.

### 2.2 Run B — isolated venv (complete suite) — the complete-suite result

| Item | Value |
|---|---|
| Command | `python3 -m pytest tests -q` (venv `python3` first on `PATH`) |
| Interpreter | `/home/harness/work/lhh-e171-acceptance-evidence/.venv/bin/python3`, Python 3.12.3 (venv created with `/usr/bin/python3 -m venv`, `include-system-site-packages = false`) |
| pytest | 9.2.0 (venv) |
| psycopg | **absent** from the venv (`import psycopg` → `ModuleNotFoundError`) — so `importorskip("psycopg")` skips cleanly, which is the reason run B collects and run A does not |
| Summary line (verbatim, log line 524) | `6 failed, 2914 passed, 48 skipped, 8 xfailed, 4 warnings, 5 subtests passed in 196.96s (0:03:16)` |

Counts: **2914 passed, 6 failed, 48 skipped, 8 xfailed**, 4 warnings, 5 subtests passed, 0 errors.

The 6 FAILED node ids (verbatim, log lines 518-523):

```
FAILED tests/test_worker_rss_bound.py::test_v8_shaped_reservation_survives_an_rss_bound
FAILED tests/test_worker_rss_bound.py::test_resident_blowup_is_killed_alone_inside_its_own_cgroup
FAILED tests/test_workspace_identity.py::test_identity_resolves_main_branch
FAILED tests/test_workspace_identity.py::test_repo_id_strips_credentials - su...
FAILED tests/test_workspace_identity.py::test_repo_id_for_scp_remote - subpro...
FAILED tests/test_workspace_identity.py::test_worktree_common_dir_is_absolute_and_same_as_primary
```

The two ids truncated by pytest's short summary are `tests/test_workspace_identity.py::test_repo_id_strips_credentials`
and `tests/test_workspace_identity.py::test_repo_id_for_scp_remote`.

Classification of the 6: the 4 `test_workspace_identity` failures are test-order pollution (`tests/overseer/test_tick_notify.py` calls `os.environ.clear()` at 11 sites without a full restore), the 2 `test_worker_rss_bound` failures are host class (cgroup EBUSY); **0 of the 6 is a regression on main**.

None of the 6 failures is in `tests/test_checkpoint_manifest.py`, `tests/test_checkpoint_manifest_pin.py`,
or `tests/test_conformance_citations.py`. Both manifest suites are green at d61b99ee.

Failure cluster 1 — cgroup v2 `Device or resource busy` (2 tests, `tests/test_worker_rss_bound.py`).
Verbatim signature (log lines 49, 90, 94, 137; 4 occurrences):

```
    (base / "cgroup.subtree_control").write_text(enable)
self = PosixPath('/sys/fs/cgroup/system.slice/lh-harness.service/worker-…/cgroup.subtree_control')
E       OSError: [Errno 16] Device or resource busy
```

Root cause: the tests enable controllers on a cgroup the test process did not create
(`lh-harness.service/worker-…`), which the kernel refuses with EBUSY from inside an already
delegate-managed service cgroup. Environment-specific (self-hosted runner inside the harness's
own systemd unit); not a manifest or library defect.

Failure cluster 2 — `git commit` exit 128 (4 tests, `tests/test_workspace_identity.py`).
Verbatim signature (log lines 228, 318, 408, 499; 4 occurrences of `returned non-zero exit status 128`):

```
E               subprocess.CalledProcessError: Command '['git', '-C', '/tmp/pytest-of-harness/pytest-797/test_identity_resolves_main_br0/repo', 'commit', '-q', '--allow-empty', '-m', 'init']' returned non-zero exit status 128.
```

Root cause: test-order dependence on `os.environ`. `tests/overseer/test_tick_notify.py` calls
`os.environ.clear()` at 11 sites (lines 130, 143, 167, 182, 192, 218, 232, 247, 276, 297, 329)
and repopulates only from its `_env()` helper; its `setUp`/`tearDown` (lines 94-108) back up and
restore just 8 named variables (`SEQ_URL`, `SEQ_API_KEY`, `SEQ_MIN_LEVEL`, `MEMORY_URL`,
`MEMORY_TOKEN`, `MEMORY_MCP_URL`, `MEMORY_MCP_KEY`, `MEMORY_MCP_TOOL`). `HOME`, `PATH`,
`GIT_AUTHOR_*`, `EMAIL` and every other variable are wiped for the remainder of the session.
`tests/overseer/` collects alphabetically before `tests/test_workspace_identity.py`, whose
`_run(["git", …, "commit", …])` (line 22) then runs without an identity or HOME → exit 128.
Not a manifest or library defect; not fixed here (evidence only).

The 4 warnings (log lines 502-513) are three `RuntimeWarning`s from
`tests/test_character_limits_config.py::test_harness_config_invalid_environment_values_ignored`
(non-integer `LH_HARNESS_*_CHARS` values deliberately ignored) and one `DeprecationWarning` from
`httpx2/_models.py:436` under `tests/webapi/test_queue.py::test_api_queue_requires_json_content_type`.
The 5 subtests passed belong to `tests/overseer/test_tick_notify.py`.

The **8 xfailed** are exactly the 8 `@pytest.mark.xfail(strict=True)` marks in
`tests/test_checkpoint_manifest_pin.py` (lines 610, 767, 809, 1411, 1467, 1582, 1609, 1633), each
tagged `GAP: …` in its reason and mirrored in the file's `RULE_STATUS` table (lines 267-497).

## 3. DO(2) — schema fixtures for `src/lh_harness/checkpoint/manifest.py`

### 3.1 Fixture files consumed by the tests

**None.** No JSON, YAML, TOML, JSON-Schema, or SQL fixture file is read by any test of
`manifest.py`. There is no `schema/` directory for the manifest, no `*.schema.json` for it, no
migration mentioning `manifest`, and `tests/fixtures/` contains only
`tests/fixtures/claude_long_trajectory.jsonl` (unrelated; a CLI trajectory fixture).

### 3.2 pytest fixture functions

**Zero.** `grep -cE '@pytest\.fixture'` is 0 in each of the three test files that import the
checkpoint package. `tests/conftest.py` (276 lines) defines only autouse fixtures unrelated to
manifests (`host_independent_worker_isolation`, `_auditor_gh_config_dir_isolated`,
`_workspace_neutral_bytecode_scrub`, etc.); `tests/supervisor/conftest.py` is supervisor-only.

### 3.3 What the tests use instead: inline document builders and pinned constants

Every manifest, delta and handoff document is built in-test by plain helper functions. These are
the de-facto schema fixtures; each is listed with path, line range at d61b99ee, and what it pins.

**File `tests/test_checkpoint_manifest.py`** (961 lines; native `trusted-handoff/v2` shape; imports
`CheckpointManifest`, `DeltaManifest`, `IncompleteContext`, `TrustedHandoff`, `canonical_bytes`,
`document_digest`, `validate_chain`, `validate_checkpoint_manifest` at line 16).

| Path:lines | Builder / constant | What it pins |
|---|---|---|
| `tests/test_checkpoint_manifest.py:27` | `SCOPE` | The scope triple `{"tenant_id": "t-1", "task_id": "task-9", "policy_revision": "pol-7"}` — every positive/negative binds to this scope; mismatches are the NEG-26/NEG-39 triggers. |
| `tests/test_checkpoint_manifest.py:29-34` | `REQUIRED_SCHEMAS` | The trusted mandatory value schemas: `instructions` (string, min_length 1), `evidence.receipt` (string, min_length 1), `budget` (number), `status` (string, enum active/done). Authority for presence/type/enum checks; never sourced from the checkpoint. |
| `tests/test_checkpoint_manifest.py:36-41` | `BASE_STATE` | The baseline state document satisfying `REQUIRED_SCHEMAS`: `instructions`, `evidence.receipt`, `budget=5`, `status="active"`. |
| `tests/test_checkpoint_manifest.py:44-53` | `_base(**overrides)` | A `CheckpointManifest` with `checkpoint_id="cp-base"`, `sequence=0`, deep-copied `BASE_STATE`, `dict(SCOPE)`, `cursor={"round": 0}`, then `.with_digest()`. Pins the base document shape. |
| `tests/test_checkpoint_manifest.py:56-71` | `_delta(previous, sequence, *, delta_id, changes, removals, **overrides)` | A `DeltaManifest` whose `base_checkpoint_id` names the *immediate predecessor* (`d-{n-1}` or `cp-base`), `predecessor_digest=previous`, `changes`, `removals`, `dict(SCOPE)`, then `.with_digest()`. Pins the delta document shape and the predecessor-linking rule. |
| `tests/test_checkpoint_manifest.py:74-95` | `_handoff(base, terminal, *, schemas, expected_base, expected_terminal)` | A `TrustedHandoff` carrying `dict(SCOPE)`, `REQUIRED_SCHEMAS` (or override), `expected_base` triple `{checkpoint_id, sequence, digest}` from the base, and `expected_terminal` triple `{delta_id, sequence, digest}` from the terminal. Pins the trusted side's shape; the `delta_id`-vs-`checkpoint_id` key choice pins the terminal-identity spelling rule. |
| `tests/test_checkpoint_manifest.py:746-748` | `_terminal_handoff(base, terminal, expected_terminal)` | A handoff whose trusted terminal triple is supplied literally — used to pin strict whole-dict terminal equality (`id` alias and 4th-key superset refused). |
| `tests/test_checkpoint_manifest.py:510-517`, `527` | literal handoff mappings | Inline `TrustedHandoff.from_document` inputs with `"schema": "trusted-handoff/v1"` / no `schema` key — pin the schema-id gate. |

**File `tests/test_checkpoint_manifest_pin.py`** (2372 lines; W-3 F12 *pin* shape bridged to the
library by `_adapt_pinned_to_library`; same imports at line 80 plus `ChainSummary`).

| Path:lines | Builder / constant | What it pins |
|---|---|---|
| `tests/test_checkpoint_manifest_pin.py:96-102` | `POLICY_REVISION`, `TASK_ID`, `PINNED_SCHEMA_VERSION`, `UNACCEPTED_SCHEMA_VERSION`, `EPOCH_IN_FORCE`, `CONFIG_IN_FORCE`, `TRUSTED_BASE_DIGEST` | The pinned trusted facts: `pol-7`, `T4.1`, `w3-f12-manifest/v1` (accepted) vs `/v9` (unaccepted), epoch 3, config `{"retention": "until-acceptance", "channel": "stable"}`, and the trusted base digest `sha256(sha256("leaf-b-trusted-base"))`. |
| `tests/test_checkpoint_manifest_pin.py:104-112`, `113-121` | `ENVELOPE_FIELDS`, `BODY_FIELDS` | The pinned 7-field envelope (`policy_revision`, `schema_version`, `base_digest`, `terminal_content_digest`, `predecessor_digest`, `created_at`, `producer`) and 7-field body (`task`, `revision`, `config`, `cursor`, `question`, `action`, `child`). The closed-set rule quotes these into the library. |
| `tests/test_checkpoint_manifest_pin.py:124-131` | `_pinned_digest(content)` | The pin's terminal content digest: sha256 over `canonical_bytes` of the full content minus `terminal_content_digest`. |
| `tests/test_checkpoint_manifest_pin.py:134-166` | `_pinned_content(**overrides)` | A complete pinned manifest body+envelope (minus its digest): `created_at="2026-11-15T00:00:00Z"`, `producer="lh-harness/checkpoint"`, `task{task_id, requirement_ids=["F12"], attempt_id}`, `revision{policy_revision, schema_version, source_revision}`, `config=CONFIG_IN_FORCE`, `cursor{scope, position, epoch}`, `question=None`, `action{action_id, kind, arguments_digest, dispatch_state, receipt_ref}`, `child=None`. |
| `tests/test_checkpoint_manifest_pin.py:169-173` | `_head(**overrides)` | `_pinned_content` + its correct `terminal_content_digest` — a complete chain-head manifest. |
| `tests/test_checkpoint_manifest_pin.py:176-197` | `_delta(predecessor_digest, n, **overrides)` | A digest-correct pinned delta: distinct `action_id`/`arguments_digest`/`receipt_ref` per `n`, cursor position advanced, `predecessor_digest` set (an explicit `None` override wins, which is how the null-on-delta negative is built). |
| `tests/test_checkpoint_manifest_pin.py:200-227` | `_handoff(terminal_digest, *, config_in_force)` | `TrustedHandoff.from_document` with the v2 keys plus the pinned trusted facts `accepted_schema_versions=[PINNED]`, `config_in_force`, `epoch_in_force`; `expected_base.digest = TRUSTED_BASE_DIGEST`. |
| `tests/test_checkpoint_manifest_pin.py:230-232` | `_head_handoff(head)` | The handoff trusting a single head's `terminal_content_digest`. |
| `tests/test_checkpoint_manifest_pin.py:1809-1868` | `_adapt_pinned_to_library(pinned)` | The permanent PIN→LIBRARY boundary: lifts envelope fields into scope/state, recomputes digests on the native form (never copies the pin value), never drops a field. |
| `tests/test_checkpoint_manifest_pin.py:1871-1911` | `_adapter_handoff(well_formed)` | Trusted handoff built from a *fresh* well-formed document, never from the document under test. |
| `tests/test_checkpoint_manifest_pin.py:1267-1278`, `2076-2080`, `2298-2303` | `_refusal`, `_refusal_delta`, `_refused_naming` | Helpers that assert `IncompleteContext` is raised and return/match the message so tests can assert the refusal *names the rule*. |
| `tests/test_checkpoint_manifest_pin.py:1039-1048`, `1051-1059`, `1135+` | `_question(state)`, `_child(child_state)`, exact-set cases | The conditional body objects and the EXACT enum sets `question.state ∈ {open, answered, withdrawn}`, `child.child_state ∈ {running, completed, failed, reaped}`. |

**File `tests/test_conformance_citations.py`** (93 lines) — not a manifest-fixture file; it pins
the *citation form* of the other two (see section 7). It states "No fixtures" in its docstring.

## 4. DO(3) — coverage TABLE: required categories vs existing tests

Rule applied: **COVERED** only if a test at d61b99ee has an assertion that actually checks the
category's behaviour and that test is not xfail-marked. xfail(strict=True) tests are listed as
supporting evidence but are never the sole basis for COVERED, because their assertion does not
pass on main today.

| # | Category | Test id(s) at d61b99ee | One-line assertion (quoted) | Status |
|---|---|---|---|---|
| P1 | **POSITIVE digest** | `tests/test_checkpoint_manifest.py::test_document_digest_excludes_its_own_digest_key` (L120) | `assert document_digest(unsigned) == expected` where `expected = "sha256:" + sha256(canonical_bytes(unsigned))` — digest is recomputed from canonical content, never carried (L130). | **COVERED** |
| P1 | (supporting) | `tests/test_checkpoint_manifest.py::test_canonical_bytes_sorts_keys_and_uses_compact_separators` (L103); `::test_positive_base_and_three_deltas_validates` (L138, `assert summary.base_digest == base.digest` L145); `tests/test_checkpoint_manifest_pin.py::test_pos05_digest_covers_full_content_except_the_digest_field_itself` (L1320, `assert summary.terminal_digest == adapted["digest"]` L1337); `::test_pos05_digest_deterministic_under_reordering_and_reformatting` (L1345); `::test_body_field_set_is_fully_digest_covered` (L1164) | canonical-json/v1 pinned byte-for-byte (`b'{"a":2,"b":1}'`); digest excludes itself; reordering/reformatting is digest-neutral; every body field changes the digest. | **COVERED** |
| P2 | **POSITIVE predecessor** | `tests/test_checkpoint_manifest.py::test_positive_base_and_three_deltas_validates` (L138) | `d2 = _delta(d1.digest, 2, …)`; `summary.delta_ids == ("d-1","d-2","d-3")` — each delta's `predecessor_digest` names the previous link's digest and the chain validates (L145-147). | **COVERED** |
| P2 | (supporting) | `tests/test_checkpoint_manifest_pin.py::test_pos16_chain_is_hash_linked_by_predecessor_terminal_digests` (L1444) | `assert d2["predecessor_digest"] == d1["terminal_content_digest"]` (L1458) and `assert summary.terminal_digest == adapted_d2["digest"]` (L1464). | **COVERED** |
| P3 | **POSITIVE removal** | — | No test exercises a removal that is *accepted*. The two change-path tests once cited here (`tests/test_checkpoint_manifest.py::test_positive_parent_replacement_keeping_mandatory_descendant` L258 and `::test_mandatory_scalar_change_inside_an_object_path_is_allowed` L706) both build their delta with `changes` only and the default `removals=()` (the helper's default at L56), and both pass an empty removal list; they prove a change is accepted, never that a removal is. Tree-wide, `removals=` is non-empty at exactly 3 sites — `tests/test_checkpoint_manifest.py` L193, L701, L903 — and all 3 are `pytest.raises(IncompleteContext)` negatives. So at d61b99ee the suite proves only that a *bad* removal is refused; it never proves a *good* removal is accepted. By the rule above (an assertion that actually checks the category's behaviour) this is a GAP, not COVERED. Slice proposed in section 6. | **GAP** |
| P3 | (negative side of removal — supporting only) | `tests/test_checkpoint_manifest.py::test_neg37_delta_removes_mandatory_path` (L185, `match="removes mandatory"` L194); `::test_neg37_parent_replacement_dropping_mandatory_descendant` (L245, L254); `::test_removal_through_a_mandatory_scalar_is_rejected` (L691, `match="removal path traverses a scalar"`); `tests/test_checkpoint_manifest_pin.py::test_edge20_removal_is_validation_not_deletion` (L1754, `assert offending == pristine` L1780) | Removing a mandatory path is refused; removal is validation, never a mutation of the document. Supporting evidence for the negative side of P3 only — none of these is a positive removal and none is a basis for COVERED. | **GAP** (negative side supporting) |
| P4 | **POSITIVE completeness** | `tests/test_checkpoint_manifest.py::test_positive_base_and_three_deltas_validates` (L138); `::test_positive_empty_delta_chain_matches_base_terminal` (L166); `::test_shuffled_input_order_is_valid_because_the_chain_sorts` (L465) | A complete, contiguous chain reaching the trusted terminal validates and reports it (`summary.terminal_id == "d-3"` L146; `assert summary.terminal_id == "cp-base"` L176; `assert summary.delta_ids == ("d-1","d-2","d-3")` L476). | **COVERED** |
| P5 | **POSITIVE retention** | — | No test asserts retention behaviour (POS-28 / EDGE-19). Self-attested GAP at `tests/test_checkpoint_manifest_pin.py:39-43`: "Ids of record with no row in the five mapped spans: POS-28 and EDGE-19 (retention, section 9), NEG-24 (missing-base, section 4.1) and NEG-37 (truncated-content block, section 8). Those spans are outside this leaf's rule mapping, so no test here carries them; none was invented for them." `grep -ri retention src/lh_harness/checkpoint/` → 0 hits. The 10 `retention` hits in the pin file are not retention assertions: 8 are the literal `config_in_force` *value* `"retention": "until-acceptance"` (L101, L792, L1196, L1197, L1623, L1647, L2197, L2216), 1 is a negative test's `"retention": "forever"` value (L797), and 1 is the self-attestation prose itself (L40). `tests/test_disk_retention.py`, `tests/test_lhh_retention.py`, `tests/test_workspace_retention.py` concern disk/workspace retention and import nothing from `checkpoint`. | **GAP** |
| N1 | **NEGATIVE missing field** | `tests/test_checkpoint_manifest_pin.py::test_envelope_base_digest_absent_is_refused_by_the_presence_rule` (L2315) | `_refused_naming(bad, _head(), r"envelope base_digest is mandatory")` after `del bad["base_digest"]` (L2317-2320) — a manifest missing a mandatory envelope field is refused naming the field. | **COVERED** |
| N1 | (supporting) | `tests/test_checkpoint_manifest.py::test_missing_schema_id` (L522, `match="unsupported trusted handoff schema"` L530); `::test_missing_base` (L399, `match="identity does not match trusted base"` L409); `::test_neg37_baseline_missing_mandatory_path` (L230, `match="mandatory state missing"` L241); `tests/test_checkpoint_manifest_pin.py::test_neg39_envelope_policy_revision_mandatory_and_stale_revision_refused` missing leg (L515-520); `::test_pos05_envelope_terminal_content_digest_mandatory` missing leg (L594-601, `match="terminal_content_digest"`); `::test_envelope_task_that_is_not_an_object_is_refused_by_the_object_rule` (L2323) | Missing schema id, missing base, missing mandatory path, missing `policy_revision`, missing `terminal_content_digest` are each refused, not defaulted. | **COVERED** |
| N2 | **NEGATIVE truncated document** | `tests/test_checkpoint_manifest.py::test_truncated_tail_is_incomplete` (L413) | `with pytest.raises(IncompleteContext, match="terminal"): validate_chain(base, [d1], handoff=_handoff(base, d2))` (L425) — a chain missing its terminal delta cannot reproduce the trusted triple. | **COVERED** |
| N2 | (supporting) | `tests/test_checkpoint_manifest.py::test_missing_intermediate_delta` (L429, `match="noncontiguous"` L434); `::test_reordered_tail_is_rejected` (L438); `::test_positive_expected_terminal_hit_and_miss` miss leg (L150, L162); `::test_nan_in_document_is_incomplete` (L806); `::test_inf_reaching_a_manifest_is_incomplete` (L817) | Missing suffix, missing intermediate (sequence gap), reordered tail, and non-canonical (NaN/Inf) documents are refused. | **COVERED** |
| N3 | **NEGATIVE wrong policy** | `tests/test_checkpoint_manifest.py::test_wrong_policy_revision_scope_mismatch` (L534) | `with pytest.raises(IncompleteContext, match="scope mismatch: policy_revision"): validate_chain(base, [d1], …)` where `d1` carries `policy_revision="pol-8"` (L540-545). | **COVERED** |
| N3 | (supporting) | `tests/test_checkpoint_manifest_pin.py::test_neg39_envelope_policy_revision_mandatory_and_stale_revision_refused` stale leg (L523-531, `match="policy_revision"`); `::test_envelope_schema_version_outside_the_accepted_set_is_refused_by_the_gate` (L2306); `tests/test_checkpoint_manifest.py::test_wrong_schema_id` (L505, `match="unsupported trusted handoff schema"` L518); `::test_wrong_mandatory_value_enum` (L549, `match="allowed values"`); `::test_naive_reference_accepts_wrong_policy_revision` (L951) | Stale policy revision, unaccepted schema version, wrong schema id, value outside the trusted enum are refused; a naive reference implementation is proven to accept the wrong policy (negative control). | **COVERED** |

Totals: **6 COVERED, 2 GAP** (P3 positive removal; P5 positive retention). The ROUND-001 audit's
retention = GAP finding is **confirmed** by this re-derivation; the P3 GAP is a correction of the
packet's first cut (P3 was labelled COVERED on two change-path tests that never remove anything — see
the P3 row); no conflict.

Note on what is *not* counted as COVERED: the 8 strict-xfail pin tests
(`test_edge16_envelope_predecessor_digest_null_only_for_the_chain_head`, `test_edge35_body_config_mandatory_named_and_matching_config_in_force`,
`test_neg39_body_cursor_requires_epoch_and_stale_epoch_is_refused`, `test_edge16_predecessor_digest_carried_by_every_manifest_and_null_at_head`,
`test_neg25_broken_predecessor_link_is_refused`, `test_neg26_removed_secret_material_is_refused`,
`test_neg26_removed_latency_or_timing_values_are_refused`, `test_neg26_removed_threshold_or_slo_values_are_refused`)
are pin-level GAPs in the RULE_STATUS sense (`manifest.py` has no rule reading `state.predecessor_digest`,
`state.config`, the cursor epoch, or scanning values for secret/latency/threshold material). They are
outside the eight acceptance categories above — the predecessor *category* is covered by the native
`predecessor_digest` link rule, which those pin tests state is unreachable only through the adapter.

## 5. DO(4) — the five separate evidence stages

Status determined **only** from repository contents at d61b99ee plus read-only GitHub metadata
for this repository (PR list/view). No deployed host was contacted; no remote read-back was performed.

| Stage | Status at d61b99ee | Where the evidence lives |
|---|---|---|
| 1. Source review | **EXISTS** | `docs/CONFORMANCE.md` (rule-by-rule map of the 31 pinned W-3 F12 rules onto `manifest.py`, verdicts conforms/differs/missing with anchor cites; "Provenance" section cites the pin commit `f345141a…`; "Shape contract … (DECIDED)" carries decision receipt PR #206 at `cc34ae96` and the per-leaf closure history L1 2026-11-17, L2 2026-12-01, L3 2026-12-01). `docs/easybutt0n-171-L1-dependency-record-2026-11-17.md` (dated pre-edit dependency read of `manifest.py` validation region). `RULE_STATUS` table at `tests/test_checkpoint_manifest_pin.py:267-497` (ENFORCED / GAP / CLOSED-BY per pin test). PR #206 body ("31 failed … red list is the pinned gap, not a regression"). F3 review series #238-#254 (citation conformance) closed on main. |
| 2. Current-main integration | **EXISTS** | The library and all tests are merged on main: PR #201 "easybutt0n-171: V1.5 T4.1 trusted checkpoint/delta manifests" (merge `e90c405a`, ancestor of d61b99ee), PR #206 (merge `224a5696`, ancestor), PR #207 L1 (merge `0e0fc429`), PRs #232-#237, #238-#254 (all MERGED; #231 is the only 171 PR still OPEN, a proposal-only branch). CI integration gate: `.github/workflows/pr-gate.yml` runs `python -m pytest -p no:cacheprovider -q -rf` on every `pull_request` (job "build + test (pytest)") plus a blocking gitleaks job; `.github/workflows/release.yml:62` runs `pytest -q`. Local integration evidence at the sha: DO(1) run B — both manifest suites green (no FAILED id in either file). |
| 3. Deployed schema read-back | **NOT YET** | No read-back of the trusted-handoff / manifest schema from a deployed service exists in the repo. `.github/workflows/deploy-ct110.yml` has one read-back step ("Read back retention timer state and dry-run total (easybutt0n-304)", lines 390-395) which is unrelated to the manifest schema. No `migrations/*.sql` mentions `manifest`; no JSON-Schema file exists for `trusted-handoff/v2` (the only `*.schema.json` files are under `eval/OSWorldv2-harness/…`, unrelated). `docs/LEDGER.md` has no easybutt0n-171 / T4.1 / manifest entry. Performed: none (no deployed or remote read-back for this packet, by contract). |
| 4. Native checkpoint | **NOT YET** | `git grep -E 'from lh_harness\.checkpoint|import lh_harness\.checkpoint' d61b99ee -- src/` returns nothing outside the package itself: no runtime module consumes the manifest library. `src/lh_harness/checkpoint/__init__.py` states the scope boundary itself ("Restoration orchestration (T4.3) and durable acknowledgement packets (T4.4) are deliberately absent"). The `checkpoint` mentions in `src/lh_harness/manager.py`, `supervisor/service.py`, `webapi/server.py`, `dashboard/state.py`, `experience/reward.py` are the e2b *mid-round run-state* checkpoint (PRs #215/#227, `tests/test_checkpoint_restore_recovery.py` imports `lh_harness.manager`, not `lh_harness.checkpoint`) — a different mechanism. No "native checkpoint" artifact (a real checkpoint written/validated through `validate_chain` on a live run) exists on main. |
| 5. Independent QA | **NOT YET** | No independent QA sign-off artifact exists in the repo (grep for "independent QA/review", "QA sign", "review complete" in `docs/CONFORMANCE.md`, the L1 record, and the pin test → 0 hits). On GitHub, the only reviews on the 171 PRs are automated `copilot-pull-request-reviewer: COMMENTED` entries (#201 2026-11-13, #206 2026-11-16, #254 2026-12-03); `reviewDecision` is empty on each — no approving review, no human QA record. The F3 series was a review-*response* (F3 is a review finding) and is complete, but that is not an independent QA pass of T4.1 acceptance. |

## 6. DO(5) — one bounded test slice per GAP

Two GAPs were found (P3 positive removal; P5 positive retention). One slice is proposed per GAP. **Prose only — no test was
written and no file was created or modified.**

| GAP | Proposed file | Proposed test name | What it asserts (single assertion) |
|---|---|---|---|
| P3 POSITIVE removal | `tests/test_checkpoint_manifest.py` (existing file; add at the end of the POSITIVES section, after L178 and before the NEG-37 banner at L180) | `test_positive_optional_path_removal_validates` | Given `base = _base()` plus a first delta that adds a non-mandatory key (`d1 = _delta(base.digest, 1, changes={"scratch": {"note": "x"}})`), a second delta `d2 = _delta(d1.digest, 2, removals=["scratch.note"])` and `d3 = _delta(d2.digest, 3, changes={"budget": 4})` as the trusted terminal, `validate_chain(base, [d1, d2, d3], handoff=_handoff(base, d3))` returns a `ChainSummary` with `terminal_id == "d-3"` — i.e. a removal of a non-mandatory path is *accepted* and the chain still validates, the positive counterpart to `test_neg37_delta_removes_mandatory_path` (L185). The removed key must be added first because `BASE_STATE` (L36-41) is all-mandatory. |
| P5 POSITIVE retention | `tests/test_checkpoint_manifest.py` (existing file; add alongside the POSITIVES section after L182) | `test_positive_retention_until_acceptance_keeps_chain_validatable` | Given a base + one delta chain whose handoff `config_in_force` is `{"retention": "until-acceptance", "channel": "stable"}` and a manifest whose `config` carries the same values, `validate_chain(base, [d1], handoff=…)` returns a `ChainSummary` with `terminal_id == "d-1"` — i.e. a chain retained under the pinned `until-acceptance` retention value remains validatable (POS-28 / EDGE-19, pin section 9), which is the positive counterpart to the existing `test_edge35_body_config_mandatory…` (xfail) config-in-force negative. |

Rule for both slices: a proposed slice lands as a normal passing test **only if** a rule in `manifest.py` at d61b99ee supports its assertion. If, when written, it is found to require a new `manifest.py` rule (no current rule supports it), it must instead land as `xfail(strict=True)` with a `GAP:` reason mirroring `test_edge35_body_config_mandatory_named_and_matching_config_in_force` (L1609-1614 form: `strict=True, reason="GAP: <what is missing> (would live at <anchor>)"`), consistent with the file's RULE_STATUS convention — it must not be written to pass by asserting on the fixture alone. For P3 the supporting rule exists at source: `_apply` consumes `removals` and refuses only mandatory paths (`manifest.py` L550-559, `"delta removes mandatory state"`), so the P3 slice is expected to pass without a new rule; for P5 no rule reads `config_in_force` (0 hits), so the xfail form is the primary recommendation, not a fallback.

Scope note for the P5 slice (corrected after review): `config_in_force` is NOT carried by the
library. `TrustedHandoff` has no `config_in_force` field - `TrustedHandoff.from_document` accepts
the key and silently drops it - and `manifest.py` never names `config_in_force` (0 hits). The
value exists only on the pin file's INPUT dict (`_handoff`, `tests/test_checkpoint_manifest_pin.py`
L200-227, `config_in_force` at L222-223; `CONFIG_IN_FORCE` at L101). A passing P5 test would
therefore pass identically with any retention value, so the slice MUST land as
`xfail(strict=True)` with a `GAP:` reason mirroring
`test_edge35_body_config_mandatory_named_and_matching_config_in_force`, consistent with the
file's RULE_STATUS convention (landed as LongHorizon-Harness#257).

## 7. F3 — citation conformance

**F3 (citation conformance) is complete (LHH#238–#254)** — request-stated, and confirmed
read-only against this repository: `gh pr list --state all` shows PRs #238, #239, #240, #241,
#242, #243, #244, #246, #247, #248, #250, #252, #253, #254 all with head `easybutt0n-171/*`
(`l4-anchor-cites`, `l4-anchor-cites-docs-a`, `l4-lform-cites`, `l4-bare-ranges-a…ef`,
`l4-last-cites-g`, `l4-colon-form-h`, `l5-row71-lrefs-i`, `d3-anchor-form`, `b2-conformance-test`,
`b3j-opening-count-guard`) and state MERGED. (#245, #249, #251 in that numeric range are
`easybutt0n-406` PRs, not 171.) The executable guard is `tests/test_conformance_citations.py`
(3 tests: pin file, CONFORMANCE.md, and a negative control for the checker), green in run B.
PR #254's merge commit is `d61b99ee86e8cb152aac548fda0b611f8bdbfb36` — the evidence sha.

## 8. Method notes

- Evidence only. No code, test, fixture, config, or documentation file was modified; the only
  file added to the repository is this one.
- Pytest was **not** re-run for this packet; both runs were executed once at d61b99ee on a clean
  tree and are quoted from their raw logs.
- graphify was **not** run (no build, no query, no `graphify-out` directory created or committed).
- No key, token, or credential is printed or committed; the GitHub operations used the existing
  HTTPS remote and the already-authenticated `gh` session (`gh api user --jq .login`), never a
  token command. The only non-local route used was direct HTTPS to `github.com` for
  `cogniziocompany/LongHorizon-Harness` (git fetch/push, gh pr list/view/create); no proxy
  variable was set, no ssh, no remote-exec route.
- Harness-owned run directories were not read, listed, or cited.
- The PR carrying this packet must **not** be merged; it is an evidence record against main at
  d61b99ee.

## 9. Follow-up 2026-12-04 (appended; sections 1-8 above are unchanged and record d61b99ee)

| Category | At d61b99ee (section 4) | On main after the follow-ups | PR |
|---|---|---|---|
| P3 removal (optional path) | GAP | COVERED for the refusal gate and digest coverage of `removals`; NOT shown: that the removal is applied to state (ChainSummary exposes no state) | #259, renamed in #261 |
| P5 retention | GAP | Strict xfail tripwire: fails today, passes only once retention is enforced (no manifest.py rule reads `config_in_force`) | #257 |
| F3 citations | pin test + CONFORMANCE.md scanned | tests/test_checkpoint_manifest.py also scanned | #260, docstring #262 |

Stages in section 5 are unchanged by these PRs: deployed schema read-back, native checkpoint and independent QA are still NOT YET.
