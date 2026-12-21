# easybutt0n-171 stage 4: native checkpoint design

Slice 1 (design only) - 2026-12-04

**Read against:** `cogniziocompany/LongHorizon-Harness` at `cb67dc12480571e189f0a81d3bb4cfc3ce2e4679`
(`origin/main`, a descendant of `9b1f855c`). Every line number below is that commit's.

**Citation format:** `repo::path` plus a function name and/or line, for example
`LongHorizon-Harness::src/lh_harness/manager.py::_record_round` (L2937). "L" is a 1-based
line in the named file at the SHA above. The word "checkpoint" is overloaded in this
repository; unless a cite says otherwise it means the *per-round run-state record* that
`manager.py` writes, not the manifest library.

**Evidence anchors.** `docs/evidence/eb171-acceptance-evidence-20261203.md` section 5
("DO(4) -- the five separate evidence stages", L243) lists stage 4 "Native checkpoint" as
**NOT YET** (L253): no runtime module consumes `src/lh_harness/checkpoint/manifest.py`,
and the `checkpoint` mentions in `manager.py`, `supervisor/service.py`, `webapi/server.py`,
`dashboard/state.py` and `experience/reward.py` are a different mechanism. Section 9
("Follow-up 2026-12-04", L306) closes P3 and F3 and leaves the P5 retention gap as a
strict xfail tripwire (L311), and restates at L314 that native checkpoint is still NOT YET.
This document is the design that follow-up asks for: it names where the existing mechanism
creates and restores run state, where the manifest library plugs in so a real run produces
a base checkpoint and deltas and a resume validates the chain before trusting it, and how
the first integration slice is bounded. No code changes here.

---

## 1. Where the harness creates or restores run state today

All paths below are in `LongHorizon-Harness::src/lh_harness/`. The durable state of a run
lives under `log_dir / "role_orchestration"` (the *role dir*): an append-only ledger
`rounds.jsonl`, an event log `events.jsonl`, and one `rounds/round_NNN/checkpoint.json` per
round.

### 1.1 Run start

| What | Cite | What it does |
|---|---|---|
| Entry point | `manager.py::run` (L134) | Crash/cancellation boundary; delegates to `_run_impl` (L148). |
| Kernel | `manager.py::_run_impl` (L174); `resume: bool = False` (L192) | The four-role management loop. |
| Role dir and ledger paths | `_run_impl` L275-279 | `log_dir = Path(config.log_dir)...resolve()` (L275), `role_dir = log_dir / "role_orchestration"` (L276), `rounds_dir = role_dir / "rounds"` (L277), `_ensure_dir_nofollow(rounds_dir)` (L278), `events_path = role_dir / "events.jsonl"` (L279). This is the first durable state a fresh run creates. |
| Loop state initialised empty | `_run_impl` L284-292 | `rounds: list[ManagedRound] = []` (L284), `round_index = 0` (L288), `mid_round_payload`/`mid_round_resume_phases` (L291-292). |
| First durable run record | `_run_impl` L335-355 | `_append_event(events_path, "role_harness_start", {...})` carries `resumed`, `resumed_rounds`, `max_rounds`, the budgets and the round-zero workspace record. |

On a fresh run there is no "base checkpoint" object; the base state is the empty `rounds`
list plus the task text, and the first durable evidence that the run exists is the
`role_harness_start` event.

### 1.2 Round boundary

| What | Cite | What it does |
|---|---|---|
| Round loop head | `_run_impl` L399-403 | `while round_index < gate.round_budget:` (L399), `round_index += 1` (L400), `round_dir = rounds_dir / f"round_{round_index:03d}"` (L401), `emit("round_start", ...)` (L403). |
| Mid-round phase writer (closure) | `_run_impl::_checkpoint_phase` (L434-473) | Calls `_write_mid_round_checkpoint(role_dir, ManagedRound(...), phase)` (L458-471). Best-effort: an `OSError` is logged and the round continues (L452-454, L472-473). |
| Phase call sites | L476 (`phase="round_start"`), L682 (`phase="manager_done"`, on the line after the `_checkpoint_phase(` call at L681), L981 (`phase="executor_done"`, call at L980), L1175 (`phase="auditor_done"`, call at L1174) | Each is written *after* the phase finished so a resumed worker does not re-issue the round's effect (L977-979). |
| Phase order | `manager.py::_ROUND_PHASES` (L2918) | `("round_start", "manager_done", "executor_done", "auditor_done")`. |
| Round completion | `manager.py::_record_round` (L2937-2965), called from 12 sites L631-L1196 | The round boundary. Appends the ledger `_append_jsonl_nofollow(rounds_jsonl, asdict(record))` (L2948); mirrors `round.json` into the task VM (L2949); writes the completed checkpoint `_round_checkpoint(record)` -> `_write_local(checkpoint_path, ...)` (L2952-2955); emits `managed_round_recorded` (L2956). |
| Checkpoint envelope | `manager.py::_checkpoint_envelope` (L2695-2710); `_round_checkpoint` (L2713); `_write_mid_round_checkpoint` (L2822); `_round_checkpoint_path` (L2682) | A dict of the round's fields plus `schema_version=1`, `checkpoint_kind` (`managed_round` L2687 or `managed_round_mid_round` L2692), `recorded_at` and `fingerprint` = SHA-256 over `json.dumps(sort_keys, compact)` of the fields (L2704-2709). Both kinds share one path: `role_dir/rounds/round_NNN/checkpoint.json` (L2684); completion overwrites the mid-round file in place (L2831-2834). |
| Record type | `types.py::ManagedRound` (L105-117) | 12 fields: `round_index`, `next_step`, `plan_text`, `executor_output`, `auditor_report`, `harness_feedback`, `task_state`, `task_contract`, `related_report_refs`, `manager_status`, `executor_status`, `auditor_status`. |

### 1.3 Resume / restore paths

**Worker side (`manager.py`).** With `resume=True` (`_run_impl` L294):

| What | Cite | What it does |
|---|---|---|
| Ledger rebuild | `manager.py::_recorded_rounds` (L2616-2650), called at L299 | Parses `role_dir / "rounds.jsonl"` (L2625); latest entry per `round_index` wins (L2632, L2650). **Fail-open:** unreadable or malformed lines are skipped (docstring L2621-2622; `continue` at L2640 and L2645-2649), and a ledger over `_MAX_ROUNDS_LEDGER_BYTES` (L2603, 64 MiB) returns `[]` (L2627-2628). The ledger line itself carries no fingerprint. |
| Loop state from ledger | `_run_impl` L300-304 | `round_index`, `last_plan`, `current_task_state`, `current_task_contract` are taken from the last recorded round. |
| Mid-round restore | `manager.py::_resumable_mid_round` (L2883-2912), called at L314 | Globs `rounds/*/checkpoint.json` (L2898), skips indices already in the ledger (L2907-2908), loads each via `_load_mid_round_checkpoint` (L2909), keeps the highest index. |
| Mid-round loader | `manager.py::_load_mid_round_checkpoint` (L2846-2880) | **Fail-closed:** raises `ValueError` when the file is unreadable (L2862), not an object (L2864), has no fingerprint (L2869) or the recomputed SHA-256 mismatches (L2878-2879). Returns `None` for absent or completed-kind files (L2858-2859, L2865-2866). |
| Restore failure handling | `_run_impl` L313-327 | `except ValueError` -> `logger.exception("mid-round restore refused")` and `return _write_terminal_failure(..., abort_reason="mid_round_restore_failed")` (L318-327). This is the existing fail-closed precedent. |
| Phase skipping | `manager.py::_restored_mid_round_phases` (L2921-2934) | An unknown/missing phase restores nothing (L2932-2933), so a bad checkpoint replays the round rather than resuming wrongly. |
| Resumed-round consumption | `_run_impl` L411-432 | `restored_payload` is consumed once; `_restored_round_outputs` (L2758) re-materialises `executor_output.txt`/`auditor_report.txt`; event `managed_round_resumed` (L426). |

**Supervisor side (`supervisor/service.py`).** `resume` (L3241) -> `_resume_once` (L3373):

| What | Cite | What it does |
|---|---|---|
| Pre-gate | `_resume_once` L3386-3415 | Refuses an active run (L3390-3391), a non-terminal status (L3392-3393), a non-terminal predecessor (L3402-3405), a run without a saved task (L3414-3415). |
| Checkpoint gate | `_resume_once` L3420-3421 | `if mode == "continue": self._validate_latest_round_checkpoint(run_id, run_dir)` -- before `_continue_run_in_place` (L3422). |
| Validator | `supervisor/service.py::_validate_latest_round_checkpoint` (L3591-3651) | **Fail-closed on the latest checkpoint only:** enumerates `rounds/round_*/checkpoint.json` (L3611-3619), sorts and takes `candidates[-1]` (L3624-3625), recomputes the SHA-256 over the canonical fields (L3636-3647) and raises `ValueError` on mismatch (L3648-3651). Earlier rounds' checkpoints are not re-validated, and `rounds.jsonl` is never fingerprint-checked. (The manager docstrings at `manager.py` L2699 and L2853 cite `supervisor/service.py:3357` for this check; at this SHA that line is `_write_idempotency(` and the check lives at L3591.) |
| Worker relaunch | `_continue_run_in_place` (L3470); `_worker_command(... resume=True)` L3528-3554 (`resume=True` at L3553) | Reuses the run dir, bumps the resume epoch (L3491-3494), and passes the resume flag to the worker command (`_worker_command` signature L1971, `resume: bool = False` L1986). |
| CLI plumbing | `cli.py` L813-817 (`--resume`), L1942-1943 (supervised-only), L2336 (`resume=bool(getattr(args, "resume", False))`) | The worker process receives `resume` and passes it to `manager.run`. |

**Not restore paths, for completeness.** `restart_recovery.py::reconcile_interrupted_run` (L908)
stashes the interrupted workspace (`stash_interrupted_workspace`, L533) and creates a
*successor queue entry* that launches a fresh run through the ordinary path; it does not
reload round state. `webapi/server.py` L829-841 and L2967 use "safe checkpoint" for the
suspend grace; `dashboard/state.py` L149 and `experience/reward.py` L317 use "checkpoint"
for a human-gate approval question. None of these touch run-state records.

### 1.4 The manifest library today

`LongHorizon-Harness::src/lh_harness/checkpoint/manifest.py` (1041 lines) is pure -- "no
I/O, no network, no clock, no global state" (module docstring L34-36). Public surface,
re-exported by `checkpoint/__init__.py` (`from .manifest import (...)` L30-43 and
`__all__` L45-58; the file is 58 lines). The 12 names, each at its *definition* line in
`manifest.py` (not its `__all__` line): `SCHEMA_ID = "trusted-handoff/v2"` (L47),
`CANONICAL_JSON_VERSION` (L50), `IncompleteContext` (L156), `canonical_bytes` (L173),
`document_digest` (L191), `CheckpointManifest` (L210), `DeltaManifest` (L255),
`TrustedHandoff` (L321), `validate_checkpoint_manifest` (L591), `validate_delta_manifest`
(L880), `ChainSummary` (L928), `validate_chain` (L943-1041). Their `__all__` lines in
`checkpoint/__init__.py`, in that file's alphabetical order: `CANONICAL_JSON_VERSION` (L46),
`SCHEMA_ID` (L47), `ChainSummary` (L48), `CheckpointManifest` (L49), `DeltaManifest` (L50),
`IncompleteContext` (L51), `TrustedHandoff` (L52), `canonical_bytes` (L53),
`document_digest` (L54), `validate_chain` (L55), `validate_checkpoint_manifest` (L56),
`validate_delta_manifest` (L57).

The signature (L943-948, quoted in full):

```
def validate_chain(
    checkpoint: CheckpointManifest | Mapping[str, Any],
    deltas: Iterable[DeltaManifest | Mapping[str, Any]],
    *,
    handoff: TrustedHandoff,
) -> ChainSummary:
```

`validate_chain` validates the base (L969), sorts deltas by
`sequence` (L993), rejects duplicate ids (L994-995), validates each link against the
*recomputed* predecessor digest (L997-1003), re-applies the trusted mandatory schemas after
every delta (`_apply_delta_to_mandatory` L527, called at L1007), and finally compares the
recomputed terminal triple to `handoff.expected_terminal` by whole-dict equality
(L1019-1033). Every failure is `IncompleteContext`. It returns a `ChainSummary` -- "evidence
of a complete, trusted chain -- not a restored context" (L933). A zero-delta chain is legal
and terminates at the base (`test_positive_empty_delta_chain_matches_base_terminal`,
`tests/test_checkpoint_manifest.py` L167-178).

**No runtime consumer -- confirmed at this SHA.** In `src/` the only importers of
`lh_harness.checkpoint` are the package's own files; `grep -rn -E '\b(validate_chain|TrustedHandoff|CheckpointManifest|DeltaManifest|ChainSummary|IncompleteContext)\b' src/`
outside `src/lh_harness/checkpoint/` returns nothing, and
`grep -rnic checkpoint src/` outside the package hits only the five files section 5 names
(`manager.py`, `supervisor/service.py`, `webapi/server.py`, `dashboard/state.py`,
`experience/reward.py`). The only importers anywhere in the repo are
`tests/test_checkpoint_manifest.py` (L16) and `tests/test_checkpoint_manifest_pin.py` (L80).

---

## 2. Where `validate_chain` / `TrustedHandoff` are called

### 2.1 The trust model and what it implies for the producer

A `TrustedHandoff` (`manifest.py` L320-353) carries `scope`, `required_state_schemas`,
`expected_base` and `expected_terminal`. `expected_terminal` is compared by whole-dict
equality against the recomputed terminal (L1032), so a handoff can only be sealed once the
terminal link exists. Therefore the producer writes the chain *incrementally* and seals the
handoff *at each durable boundary*: after every round the producer re-derives the handoff
from the base plus the current terminal and rewrites it atomically. The handoff is the
trust anchor, and its location -- the run's own role dir, written by the harness process
itself, next to the ledger it already trusts -- is what makes it "native". A resume reads the
handoff first, validates the whole chain against it, and only then rebuilds loop state.

#### Trust root

The review finding B3 (blocking for a doc whose leaf is "define trusted checkpoint"): the
doc named no signer and no trust root, so what the trust model *is* must be stated
explicitly. For slice 2 it is exactly this, and no more:

* **Same process, same role dir, no cryptographic signer.** The chain and its sealed
  handoff are written by the harness process itself, into the run's own
  `role_dir/native_checkpoint/`, next to the ledger it already trusts. There is no key,
  no signature, and no root of trust outside the run's directory.
* **Tamper-evident, not tamper-proof.** The chain is tamper-*evident* against edits that
  leave `handoff.json` intact: the per-link self-digest checks, the
  `predecessor_digest` chaining (L997-1003) and the terminal receipt comparison
  (L1019-1033) make any in-place edit of `base.json` or `deltas.jsonl` visible as an
  `IncompleteContext` refusal on the next resume. It is **not** tamper-proof against an
  attacker who can rewrite `handoff.json`: an attacker with write access to the role dir
  can re-seal a receipt over a rebuilt chain, and nothing in slice 2 distinguishes a
  `handoff.json` written by a different process (or rewritten by the same process after
  tampering) from the original. The design claims evidence of tampering under that
  boundary, not proof of integrity beyond it.
* **If T4.1 requires more, it is a future slice.** A real signer (a key held outside the
  role dir, a signature over `handoff.json` verified before chain validation) is out of
  scope for slice 2; if T4.1's "trusted" requires one, it lands as a named later slice
  with its own acceptance test (for example slice 9,
  `test_handoff_signature_is_verified_before_chain_validation`), and the trust-root
  statement above would be tightened in the same PR.

**Key asymmetry the library requires.** Both triples are `{id, sequence, digest}` shaped,
but the id key differs by link type: the *base* is identified under `checkpoint_id`
(`CheckpointManifest.as_document` L229; `expected_base` therefore carries `checkpoint_id`),
while every *delta* and the `expected_terminal` receipt carry `delta_id` (`DeltaManifest.as_document`
L287; the recomputed terminal is built with the key `delta_id` at L1020). The library
tolerates no other spelling and no extra key (docstring L327-330; comment L1024-1031): a
handoff whose `expected_terminal` spells the id `id` or `checkpoint_id`, or carries a fourth
key, is refused as `terminal content does not match trusted receipt` (L1032-1033). So P1's
zero-delta `expected_terminal` is `{"delta_id": base.checkpoint_id, "sequence": 0, "digest": base.digest}`
-- a `delta_id` key holding the base's `checkpoint_id` value -- and every later reseal uses
`delta_id` as well.

**eb-40 -- the terminal receipt binds a content digest of the whole rebuilt state.**
The review finding `easybutt0n-40` (blocking): the terminal receipt must bind the
*content* of the full rebuilt round set, not merely the identity (id/sequence) of the last
link -- otherwise the mandatory `rounds` schema (which is deliberately an empty object
for the life of the chain, see the sibling-key paragraph below) would be satisfied
vacuously while the real state lives in keys the receipt never covers. The closure, for
slice 2:

* **The digest is derived from the full chain.** `expected_terminal.digest` MUST be the
  digest of the last link *as recomputed over the full chain*: each delta carries its
  `predecessor_digest`, and `validate_chain` validates every link against the previous
  link's recomputed digest (L997-1003), so the terminal `digest` the receipt seals is
  the end of that chain of recomputations -- it covers the base and every delta that
  precedes the terminal link, i.e. the content of the whole rebuilt state. The coverage
  is **transitive, via each delta's `predecessor_digest`**: `validate_delta_manifest`
  refuses a delta whose `predecessor_digest` does not equal the predecessor's
  *recomputed* content digest (`manifest.py` L918-919) and returns that recomputed
  digest (L921-924), which `validate_chain` then threads forward as the next link's
  `previous_digest` (L997-1003) -- so the terminal digest is not a digest *of* the
  rebuilt round set directly, but the end of a per-link chain whose every link is bound
  to its predecessor's content. A chain whose middle was replaced, reordered or
  truncated cannot reproduce it.
* **Resume recomputes it over the rebuilt round set and refuses on mismatch.** The C1
  consumer rebuilds `rounds` from the validated chain and the terminal digest is
  recomputed over that rebuilt round set by `validate_chain` itself; the whole-dict
  comparison against `handoff.expected_terminal` (L1019-1033) is what refuses a
  mismatch (`terminal content does not match trusted receipt`). A resume MUST NOT
  accept a rebuilt round set whose recomputed terminal digest differs from the sealed
  receipt -- the run fails closed (`native_checkpoint_restore_failed`), exactly as it
  does for a tampered link.
* **Forward test (slice 2, not implemented in this design-only PR):**
  `test_terminal_digest_binds_rebuilt_rounds` in `tests/test_native_checkpoint.py`,
  extending test 2 below (the in-place-replacement test at the section 3 list): the
  same run, then a delta line is replaced in place with one carrying the same
  `delta_id` and `sequence` but a different `changes` value. The recomputed terminal
  digest over the rebuilt round set then differs from the sealed receipt, and the test
  asserts BOTH refusals: the refusal reason contains `delta self-digest mismatch`
  (L921-923) *and* the recomputed terminal digest is asserted different from the sealed
  `expected_terminal.digest`, so the receipt's content binding -- not just the link
  self-digest -- is what the test pins. The resume is refused and no prompt is issued.

Two library facts shape the mapping:

* The native state plane is free-form (`validate_checkpoint_manifest` L616-622: the
  envelope-plane rules fire only when `state` carries a pinned envelope field such as
  `base_digest`), so `state` can be `{"task": task, "rounds": {}}`. The `rounds` value is an
  object, not a list, because the schema below declares it `type: object` and the library
  checks that strictly (`_validate_value` L458-478: `"object"` is `isinstance(value, dict)`
  at L466, anything else raises at L474). Under the sibling-key form no delta ever writes
  the `rounds` state path (each round's record lives in its own `changes["round_<n>"]` key),
  so the base's `rounds` stays an empty object for the life of the chain and the rebuilt
  round list comes from the sibling keys, never from that path.
* `required_state_schemas` is applied to every mandatory path on the base and after every
  delta (`require_mandatory` L481, `_apply_delta_to_mandatory` L527). A delta therefore
  carries the round's *new* record under `changes` (a sibling key `round_<n>`), never a
  replacement of the whole `rounds` object -- a `parent` change that drops a mandatory
  descendant is refused (L573-582).

### 2.2 Producer call sites (run time: base checkpoint, then one delta per round)

All in `LongHorizon-Harness::src/lh_harness/manager.py`, behind `config.native_checkpoint`
(section 3).

| # | Call site | Library call | Produces |
|---|---|---|---|
| P1 | `_run_impl`, immediately after L335-355 (the `role_harness_start` event) and before the `if resume:` block at L356, on the `not resume` branch | `CheckpointManifest(checkpoint_id=f"cp-{run_id}", sequence=0, state={"task": task, "rounds": {}}, scope=SCOPE, cursor={"round": 0}).with_digest()` (L210-251); then `TrustedHandoff(scope=SCOPE, required_state_schemas=NATIVE_STATE_SCHEMAS, expected_base=triple(base), expected_terminal={"delta_id": base.checkpoint_id, "sequence": 0, "digest": base.digest})` and `validate_chain(base, [], handoff=handoff)` (L943) as the self-check | `role_dir/native_checkpoint/base.json` and the sealed `role_dir/native_checkpoint/handoff.json`. This is the zero-delta chain `tests/test_checkpoint_manifest.py` L167-178 proves valid. |
| P2 | `_record_round` (L2937), after the ledger append at L2948 and the completed checkpoint write at L2955, before the event at L2956 | `DeltaManifest(delta_id=f"d-{record.round_index}", sequence=record.round_index, base_checkpoint_id=<previous link id>, predecessor_digest=<previous link digest>, changes={"round_<n>": asdict(record)}, scope=SCOPE).with_digest()` (L255-312); append to the delta log; re-seal the handoff with `expected_terminal={"delta_id": f"d-{n}", "sequence": n, "digest": delta.digest}`; `validate_chain(base, deltas, handoff=handoff)` (L943) as the self-check | `role_dir/native_checkpoint/deltas.jsonl` gains one line; `handoff.json` is rewritten atomically. One delta per completed round, so the chain's sequence equals the ledger's `round_index`. |
| P3 | `_checkpoint_phase` (L434-473) -- *not* a manifest call site in slice 1 | none | The mid-round checkpoint stays the fingerprinted envelope. See section 3 "does NOT cover". |

`_record_round` is the only right place for P2: it is the single function all 12 round-exit
paths funnel through (L631-L1196), it already runs *after* the effect is durable, and it
already writes the completed checkpoint at the same boundary.

### 2.3 Consumer call sites (resume: validate before use)

| # | Call site | Library call | Fail-closed behaviour |
|---|---|---|---|
| C1 (worker) | `_run_impl`, inside `if resume:` (L294), **before** L299 `rounds.extend(_recorded_rounds(role_dir))` | Load `base.json`, `deltas.jsonl`, `handoff.json`; **first** the consumer-side schema-pin check (see section 2.4): recompute `document_digest(NATIVE_STATE_SCHEMAS)` (L191) and compare it to `document_digest(handoff_doc["required_state_schemas"])` -- the digest of the set **inlined in the handoff** -- refusing on mismatch **before** any library call; then `TrustedHandoff.from_document(handoff_doc)` (L340); `summary = validate_chain(base, deltas, handoff=handoff)` (L943); then rebuild `rounds` from the *validated* chain (start from the base state's empty `rounds` object and append each delta's `changes["round_<n>"]` via `_managed_round_from_dict` L2653) instead of from the bare ledger; assert `len(rounds) == summary.terminal_sequence` | On `IncompleteContext` (or a missing/torn file, or a schema-pin mismatch): the same path as the existing mid-round refusal -- `logger.exception("native checkpoint chain refused: %s")` and `return _write_terminal_failure(..., status="failed", reason=f"native checkpoint restore failed: {exc}", exc=exc, abort_reason="native_checkpoint_restore_failed")` (L318-327 form). The loop never starts; no round is replayed or resumed from an untrusted ledger. |
| C2 (supervisor) | `supervisor/service.py::_resume_once` L3420-3421, immediately after `self._validate_latest_round_checkpoint(run_id, run_dir)` and before `return self._continue_run_in_place(...)` (L3422) | `validate_chain(base, deltas, handoff=handoff)` over `safe_run_role(self.runs_root, run_dir, ...)` (the path-safe accessor already used at L3601). The same C1 schema-pin check (section 2.4) runs on the handoff this call site loads, **in slice 3**, not in slice 2. | Raise `ValueError("native checkpoint chain does not validate: ...")` so `_resume_once` fails before the worker is relaunched. The supervisor has already refused to continue; the operator sees the refusal in the API error. |
| C3 (worker, final self-check) | `_run_impl` at the terminal-success return (the path that writes `report.json` after the loop exits with `reached_max` or completion) | `validate_chain(base, deltas, handoff=handoff)` once more; store `summary.terminal_digest` in the report's `native_checkpoint` block. The same C1 schema-pin check (section 2.4) runs ahead of it, **in slice 6**, not in slice 2. | A mismatch here is a failed run, not a success with a footnote: it means a delta was lost between `_record_round` and the end. |

Ordering rule: **C1 runs before any ledger read is used.** Today `_recorded_rounds` (L299) is
the first thing a resume trusts; under the flag the chain validation moves ahead of it and
`_recorded_rounds` becomes a cross-check (`len` equality against `summary.terminal_sequence`),
not the source of truth.

### 2.4 Scope and schemas (what the handoff binds)

* `scope = {"tenant_id": "lh-harness", "task_id": <sha256 of the task text>, "policy_revision": <NATIVE_STATE_SCHEMAS_ID + ":" + document_digest(NATIVE_STATE_SCHEMAS)>}`. `_require_scope_binding` (L367-375) then refuses a chain whose base or any delta was written for a different task -- a cross-run splice fails at the base, because the base's and the deltas' own `task_id`/`tenant_id`/`policy_revision` values are compared against the handoff's. `policy_revision` carries the pinned schema set's id and canonical digest, not the bare `SCHEMA_ID`; the library treats it as an **opaque string** and compares it only for document-vs-handoff agreement -- see the eb-41 paragraph below, which is where the schema set is actually pinned.
* `required_state_schemas` = the pinned constant `NATIVE_STATE_SCHEMAS` = `{"task": {"type": "string", "min_length": 1}, "rounds": {"type": "object"}}`. The `task` schema makes the base's task text mandatory; a base that lost it is refused (`require_mandatory` L481-495).

**eb-41 -- the schema set is pinned and hashed, never self-declared by the producer.**
The review finding `easybutt0n-41` (blocking): a producer that can change the schema set
can narrow it (drop `task`) and nothing outside the run dir would notice, because at this
design's starting point the producer self-declared `required_state_schemas` in the same
`handoff.json` it also seals. The closure, for slice 2:

* **Pinned constant, versioned id.** Slice 2 pins the schema set as a module-level
  constant in the native-checkpoint helpers (`NATIVE_STATE_SCHEMAS` in `manager.py`,
  alongside the existing pinned-version precedent `SCHEMA_ID = "trusted-handoff/v2"` in
  `manifest.py` L47). It is identified by a versioned id,
  `NATIVE_STATE_SCHEMAS_ID = "native-state-schemas/v1"`; any change to the set (adding or
  removing a mandatory path, retyping one) is a version bump to `/v2`, never an in-place
  edit. The producer has no code path that constructs a different schema set.
* **The schema set is inlined in `handoff.json`.** The sealed handoff's
  `required_state_schemas` value IS the pinned constant `NATIVE_STATE_SCHEMAS`, written
  out literally at P1/P2. It must be inlined, because `require_mandatory` (L481-495)
  iterates the handoff's own `required_state_schemas` -- there is no by-id lookup and no
  registry in the library. Separately, `scope["policy_revision"]` (one of the three
  pinned scope keys, `PINNED_SCOPE_KEYS` at `manifest.py` L127) is set to
  `"<NATIVE_STATE_SCHEMAS_ID>:<canonical digest of the set>"`, so the scope carries the
  set's versioned id plus its content-addressed digest. The producer has no code path
  that constructs a different schema set; the **inlined set** is the object the consumer
  compares against the pinned constant -- see the next bullet, which is where the
  comparison lives.
* **The schema set is pinned CONSUMER-SIDE, not by the library.** The canonical digest is
  `document_digest` (L191) over a schema set under `canonical-json/v1`
  (`CANONICAL_JSON_VERSION`, L50). **The library does not compare any schema-set
  digest.** `_require_scope_binding` (L367-375) compares a *document's* scope values
  against the *handoff's* scope values, key by key over
  `("tenant_id", "task_id", "policy_revision")`; it never parses the digest inside
  `policy_revision`, never compares it against a pinned schema-set constant, and never
  compares `handoff.required_state_schemas` against the pinned set either. It is
  called for the base (`validate_checkpoint_manifest` L591) and for every delta
  (`validate_delta_manifest` L880), so it only proves that base and deltas were written
  under the *same* `policy_revision` string as the handoff -- an internal-consistency
  check, not a pinning check. Concretely: `TrustedHandoff.from_document` (L340-353)
  reads the five fields and does no digest or schema-set validation, and
  `validate_chain` (L943-1041) accepts a `handoff.json` whose
  `required_state_schemas` has been narrowed -- with the *pinned* digest in
  `policy_revision` (which does not match the narrowed set) **and** with the
  *narrowed* digest re-sealed into `policy_revision` (self-consistent).
  `policy_revision` is an opaque string to the library: an empty one is accepted. In
  the narrowed case the base's `task` state is then covered by no mandatory schema at
  all, because `require_mandatory` (L481-495) iterates only over the handoff's own
  narrowable set. The library's own refusal message for a scope difference --
  `document scope mismatch: policy_revision` (L375) -- is emitted **only** when the
  *document's* `policy_revision` differs from the *handoff's*; it is a
  document-vs-handoff binding check, and it is **not** the mechanism that would catch a
  narrowed schema set (a narrowed handoff narrows the set and the scope together, so
  the two still agree with each other).
  **The check therefore lives in the slice 2 consumer, at C1** (section 2.3): the C1
  consumer path in `_run_impl` (the `if resume:` block at L294, before the ledger read
  at L299) MUST recompute `document_digest(NATIVE_STATE_SCHEMAS)` and compare it to
  `document_digest(handoff_doc["required_state_schemas"])` -- the digest of the set
  **as it is inlined in the handoff being validated** -- and MUST refuse on mismatch
  with the same fail-closed path C1 already has
  (`abort_reason="native_checkpoint_restore_failed"`, zero prompts issued). This is the
  option chosen here over a new `schemas_digest` field in `TrustedHandoff`; it needs
  **no library change**, so the strict-xfail interaction in section 4 is preserved (no
  `TrustedHandoff` field is added, so the marker at
  `tests/test_checkpoint_manifest.py` L181-184 cannot flip). **In slice 2 the check
  lives at C1 only.** The C2 and C3 rows in section 2.3 show `validate_chain` and
  nothing else, and section 3's "Does NOT cover" list excludes both ("Supervisor-side
  validation (C2)", "The terminal self-check C3"), so slice 2's schema-pin refusal is a
  worker-side resume refusal. C2 and C3 pick the same helper up in their own named
  slices -- slice 3 (C2, supervisor gate) and slice 6 (C3, terminal self-check) in
  section 5 -- so the comparison is not worker-only in the finished design, but it is
  C1-only in this slice, and slice 2's acceptance test (`4 passed` in section 3) covers
  the C1 path only.
  **The comparison target is the inlined set, not the digest in `policy_revision`, and
  that choice is load-bearing.** The digest inside `scope["policy_revision"]` is
  producer-supplied text: an attacker who narrows the set simply re-seals it with the
  narrowed set's digest, so comparing the pinned constant's digest against that string
  is satisfied by the very act of narrowing (it compares the constant against a value
  the producer controls, and the producer can make it agree). Comparing the digest of
  the **inlined** set against the pinned constant's digest instead asks the question
  that actually matters -- "is the set this handoff carries the pinned set?" -- and
  answers it against the set itself, which the producer also controls but cannot change
  without changing the comparison's result. A narrowed set has a different digest from
  the pinned set whatever `policy_revision` says, so this comparison refuses both the
  pinned-digest variant and the re-sealed variant; the `policy_revision` digest is
  carried for audit (it names the version the producer believed it was writing) and is
  *not* load-bearing for the refusal.
* **Forward test (slice 2, not implemented in this design-only PR):**
  `test_handoff_refuses_a_narrowed_schema_set` in `tests/test_native_checkpoint.py` --
  the scenario is a `handoff.json` whose `required_state_schemas` omits `task` (a
  narrowed set), i.e. `{"rounds": {"type": "object"}}`. The test asserts that the
  **consumer's** comparison refuses it: it calls the C1 schema-pin helper -- the one
  that recomputes `document_digest(NATIVE_STATE_SCHEMAS)` and compares it to
  `document_digest(handoff_doc["required_state_schemas"])` -- and asserts the refusal
  is raised *before* `validate_chain` is called. The helper is what refuses: **not**
  `TrustedHandoff.from_document` (L340-353) and **not** `validate_chain` (L943-1041),
  neither of which refuses a narrowed set. The test runs the scenario twice, once per
  `policy_revision` variant, because both must be refused by the same comparison: (i)
  `scope["policy_revision"]` carries the **pinned** set's digest (so the scope and the
  inlined set disagree) and (ii) it carries the **narrowed** set's digest (so the scope
  and the inlined set agree with each other but not with the pinned constant). Variant
  (ii) is the eb-41 harm itself. The run refuses and fails closed exactly as test 2 in
  section 3 does (`abort_reason="native_checkpoint_restore_failed"`, zero prompts
  issued).

**`rounds` is an object, and the recipe conforms to the library.** The library's schema
predicate for `"type": "object"` is `isinstance(value, dict)`, strictly (`_validate_value`
L458-478; the predicate dict L465-472 with `"object"` at L466, the raise at L474; the
comment at L460-464 says the strictness is deliberate, and `"array"` at L467 is equally
strictly a `list`). So with `rounds` declared `type: object`, every base checkpoint this
design builds carries `"rounds": {}` -- an empty Python `dict`, never `[]`. A base built
with `"rounds": []` would be refused at P1's own self-check by `require_mandatory` with
`IncompleteContext("mandatory state has wrong type or is null: rounds")`, and the error
would point at the state rather than at the schema. The alternative repair -- declaring
`"rounds": {"type": "array"}` and keeping `[]` -- is *not* chosen: it would leave a mandatory
key that holds an empty list forever and satisfies its schema only vacuously. This is a
design-only conformance; **no library change** is made or implied (`manifest.py` L458-478 is
cited, not edited).

---

## 3. Slice 2 -- the smallest first integration slice

Slice 1 is this document. The smallest *code* slice that makes section 5's stage 4 true for a
real run is one deliverable: **write the base checkpoint and one delta per completed round,
and validate the chain on resume, behind a default-off setting.**

**Deliverable.** `native_checkpoint` run setting (default `False`) that makes `_run_impl`
write a manifest base at run start, `_record_round` append one delta per round, and a
resume validate the chain before rebuilding loop state. Estimated approx. 190 changed lines:
`types.py` +2 (field, comment), `config.py` +2 (run-key whitelist and `_boolean` parse),
`manager.py` approx. +150 (a small `_native_checkpoint.py`-worth of helpers kept in
`manager.py`: `_native_scope`, `_write_native_base`, `_append_native_delta`,
`_load_native_chain`; the three call sites; the fail-closed branch), tests approx. +120 in the new
file below (tests are not counted against the ~200 production budget).

**Setting.** `HarnessConfig.native_checkpoint: bool = False` in
`LongHorizon-Harness::src/lh_harness/types.py` next to `experience: bool = False` (L149),
following that field's pattern verbatim ("OFF by default; `[run] experience = true` ...
enables it, and off runs stay byte-identical", L146-148). Wiring:
`config.py` adds `"native_checkpoint"` to the `[run]` key set that contains `"experience"`
(L106) and parses it `if "native_checkpoint" in run: defaults["native_checkpoint"] =
_boolean(run["native_checkpoint"], "run.native_checkpoint")` beside L1000-1001. Off means
exactly today's behaviour: no files under `role_dir/native_checkpoint/`, no library import
executed on the hot path.

**Files written (under the flag only).** `role_dir/native_checkpoint/base.json`
(`CheckpointManifest.as_document()` L227, with digest), `role_dir/native_checkpoint/deltas.jsonl`
(one `DeltaManifest.as_document()` L285 per line, append-only), `role_dir/native_checkpoint/handoff.json`
(the sealed handoff, rewritten atomically via `_atomic_bytes_write` as `_write_local` does
at L3010-3011). The first two are rendered by the library; the third is **rendered by hand**:
`TrustedHandoff` has no `as_document()` (its only method is the classmethod `from_document`,
L339-340), so slice 2 owes a small serializer that builds the handoff dict from the five
dataclass fields in the order and spelling `from_document` reads (L345-351): `schema`
(defaults to `SCHEMA_ID`, L337), `scope`, `required_state_schemas`, `expected_base`,
`expected_terminal`. The hand-rendered dict is readable by `TrustedHandoff.from_document`
(L340) and `validate_chain` without any adapter, so it round-trips through the library even
though the library does not produce it.

**Test.** New file `tests/test_native_checkpoint.py`. It follows the existing pattern in
`tests/test_checkpoint_restore_recovery.py`: `_config(tmp_path)` -> `HarnessConfig(...)` (L109-117)
with `native_checkpoint=True`, `_ScriptedAgent` (L83), `_run_manager` (L241-256) calling
`lh_harness.manager.run(..., resume=...)`. Four tests:

1. `test_native_checkpoint_writes_base_and_one_delta_per_round` -- run two clean rounds
   (`replies=[_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _EXECUTED, _CLEAN_AUDIT]`), then
   `validate_chain(base, deltas, handoff=TrustedHandoff.from_document(json.load(handoff.json)))`
   over the three files returns `ChainSummary(terminal_id="d-2", terminal_sequence=2, delta_ids=("d-1","d-2"))`.
2. `test_resume_refuses_a_tampered_delta_and_fails_closed` -- same run, then **replace the
   last delta line in place** in `deltas.jsonl`: same `delta_id` (`"d-2"`), same `sequence`,
   `base_checkpoint_id` and `predecessor_digest`, but an altered `changes` value with the
   stored `digest` left untouched (not recomputed). The identity is intact, so the
   duplicate-identity check (L994-995) does not fire; the **delta self-digest check**
   (`computed = document_digest(document)` at L921, `if document.get("digest") != computed:
   raise IncompleteContext("delta self-digest mismatch")` at L922-923) is what refuses it.
   This is deliberately *not* an append: appending a modified copy of the last line is
   refused as `duplicate delta identity` (L994-995) before any digest is computed, so an
   APPEND mutant would leave the digest check unexercised and a `manifest.py` without the
   L922 check would survive the test. The expected refusal reason is asserted as well, so the
   test pins the digest check rather than any refusal: `run(..., resume=True)` returns
   `report["status"] == "failed"` with `abort_reason == "native_checkpoint_restore_failed"`
   and a failure reason containing `delta self-digest mismatch`, and the scripted agent
   received **zero** prompts (no round was planned, executed or replayed).
3. `test_native_checkpoint_off_writes_nothing` -- default config; after two rounds
   `role_dir / "native_checkpoint"` does not exist and the ledger/checkpoints are
   byte-identical in shape to today's.
4. `test_handoff_refuses_a_narrowed_schema_set` -- the eb-41 forward test (section 2.4):
   a `handoff.json` whose `required_state_schemas` omits `task` (a narrowed set). The
   library does **not** refuse this (neither `TrustedHandoff.from_document` L340-353 nor
   `validate_chain` L943-1041), so the test pins the **consumer's** C1 schema-pin check:
   it calls that helper -- which compares `document_digest(NATIVE_STATE_SCHEMAS)` to
   `document_digest(handoff_doc["required_state_schemas"])`, the digest of the set
   inlined in the handoff -- and asserts the refusal is raised **before**
   `validate_chain` is called. Both `policy_revision` variants are exercised (pinned
   digest and re-sealed narrowed digest); both are refused by the same comparison. The
   run then fails closed with `abort_reason == "native_checkpoint_restore_failed"` and
   zero prompts.

**Command.**

```
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python -m pytest -p no:cacheprovider -q -rf tests/test_native_checkpoint.py
```

(the `Makefile` L8-9 and `.github/workflows/pr-gate.yml` L60 invocation, scoped to the
file). **Expected result:** `4 passed`, and the same command over
`tests/test_checkpoint_manifest.py tests/test_checkpoint_manifest_pin.py` still reports the
existing strict xfail as `xfailed` (1 xfailed, 0 failed), never `xpassed`.

**Does NOT cover.**

* Mid-round phases (`_checkpoint_phase` L434): the four phase writes per round stay the
  fingerprinted envelope; a worker lost mid-round still resumes from that envelope exactly
  as today. No delta is emitted for a phase.
* Supervisor-side validation (C2): `_resume_once` keeps validating only the latest
  fingerprint (`_validate_latest_round_checkpoint` L3591). The worker-side C1 is the
  fail-closed gate in this slice.
* The terminal self-check C3 and any report field.
* Restoration (T4.3): `validate_chain` proves the chain; this slice rebuilds `rounds` from
  the validated deltas but materialises nothing else (no VM files, no workspace state).
* Acknowledgement packets (T4.4).
* Retention / `config_in_force` (P5) -- see section 4.
* Changing the ledger's own format or making `rounds.jsonl` fingerprinted; the ledger
  stays as-is and `_recorded_rounds` (L2616) is still called for the cross-check.
* Remote/task-VM copies of the three files (`_write_remote_round_text` L2983 is not used).

---

## 4. Risks

**Performance per round.** `validate_chain` is O(total deltas x mandatory paths) with a
full re-digest of every document on each call (`document_digest` L191 per link, L921 and
L969). P2 calls it after every `_record_round`, so the cost is quadratic in rounds over a
run: round *n* re-hashes *n* links. With `MAX_ROUNDS = 1000` (`types.py` L41) and a
`ManagedRound` of at most a few tens of KiB (`auditor_output_chars: int = 24_000` L143,
`role_history_chars: int = 100_000` L145 cap the text fields), the worst case is ~1000 links x
~100 KiB, i.e. roughly 100 MiB, hashed per call at the last round -- seconds, not microseconds. A round
itself is minutes of model time (`manager_budget` 300 s, L123-125), so this is tolerable
for slice 2 but not free. Mitigations, in order: (a) the P2 self-check hashes only the
*new* link by calling `validate_delta_manifest(delta, handoff=..., previous_id=...,
previous_sequence=..., previous_digest=...)` (L880) against the previously sealed terminal,
and runs the full `validate_chain` only at C1/C3; (b) `_append_jsonl_nofollow` (the ledger primitive,
L2948) is already the append pattern, so the delta log costs one `write` per round; (c) the
flag is off by default, so no existing run pays anything. The per-round budget should be
asserted in a later slice (`tests/test_native_checkpoint_perf.py`, section 5).

**Storage growth.** Three new files per run under `role_dir/native_checkpoint/`. `base.json`
is O(task); `deltas.jsonl` grows by `|asdict(record)|` per round, i.e. the same bytes as
`rounds.jsonl` plus the digest and scope keys (~200 B/line) -- roughly a 2x ledger and a
3rd copy of each round next to `round.json` (L2949) and `checkpoint.json` (L2955).
`handoff.json` is rewritten, not appended, so it is O(1). The existing run-retention
mechanisms (`disk_retention/runs.py`) treat `role_orchestration/` as run content and will
sweep it with the run; nothing in slice 2 adds a new retention class. Risk: a run dir
retained for its ledger now carries the delta log too; acceptable, and bounded by the
same `MAX_ROUNDS`.

**Failure mode on an invalid chain -- must fail closed.** The single failure type is
`IncompleteContext` (`manifest.py` L156-162: "Callers that consume a validated chain (T4.3)
must treat it as 'no verified result is available' rather than falling back to partial or
fabricated context"). The design honours that literally at every consumer:

* C1 converts `IncompleteContext`, `OSError` and `ValueError` (bad JSON, missing file) into
  the same terminal-failure return the mid-round restore already uses (`_run_impl`
  L313-327): status `failed`, `abort_reason="native_checkpoint_restore_failed"`, no prompt
  issued. There is **no fallback** to `_recorded_rounds` under the flag: a run whose chain
  does not validate is not resumed, even though the bare ledger would have parsed.
* C2 raises before the worker is relaunched, so the supervisor never spawns a worker that
  will immediately fail.
* A *write* failure at P1/P2 is **not** fail-closed in slice 2 and must be logged, not
  swallowed: `_record_round` already runs after the effect is durable, so a lost delta
  cannot un-issue an effect; but the next resume will see `len(deltas) < len(ledger)` and
  refuse at C1's cross-check. That is the correct outcome (a run whose chain cannot be
  proven complete does not continue), and it is why C1 compares the chain against the
  ledger rather than trusting either alone.
* The existing fail-open edge stays as it is outside the flag: `_recorded_rounds` skipping
  malformed lines (L2637-2649) is unchanged for off runs.

**Interaction with the P5 retention strict xfail.**
`tests/test_checkpoint_manifest.py::test_positive_retention_until_acceptance_keeps_chain_validatable`
(L185) is marked, at L181-184 of that file, with exactly:

```
@pytest.mark.xfail(
    strict=True,
    reason="GAP: retention (POS-28/EDGE-19) - TrustedHandoff drops config_in_force; no manifest.py rule reads it",
)
```

Three interactions:

1. *Slice 2 must not touch `manifest.py` or the handoff shape.* The strict marker means
   any change that makes the observation leg pass (a rule reading `config_in_force`) turns
   the test into XPASS, which `strict=True` reports as a failure. Slice 2 only *calls*
   `validate_chain`; it adds no field to `TrustedHandoff` and no rule, so the marker stays
   `xfailed` -- which the expected result in section 3 asserts explicitly.
2. *Native handoffs carry no retention today.* `TrustedHandoff.from_document` (L340-353)
   reads exactly `schema`, `scope`, `required_state_schemas`, `expected_base`,
   `expected_terminal`; a `handoff.json` that also carries `config_in_force` is accepted
   and the key is silently dropped (L345-351). So slice 2's `handoff.json` must **not**
   carry `config_in_force` as if it were enforced -- writing it would create a false
   impression that retention is bound. The design deliberately leaves retention out of
   the native handoff until P5 closes.
3. *When P5 closes*, the native handoff is the natural carrier: the producer at P1/P2
   would add `config_in_force` to `handoff.json` and `TrustedHandoff` would grow the
   field, flipping the xfail to a pass that must then be promoted (remove the marker) in
   the same PR -- otherwise CI fails on XPASS. That is listed as slice 5 in section 5 so
   the tripwire and the native checkpoint do not drift.

---

## 5. Remaining slices after slice 1

Each slice is one PR, `easybutt0n-171:` prefixed, each lands with its acceptance test green
under `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python -m pytest -p no:cacheprovider -q -rf`.

| Slice | Scope | Acceptance test (file; name; expected) |
|---|---|---|
| **2. Native write + resume validate (flag off)** | Section 3. Base at run start (P1), one delta per completed round (P2), chain validated before ledger use on resume (C1), the consumer-side schema-pin check (section 2.4) before `validate_chain` -- comparing `document_digest(NATIVE_STATE_SCHEMAS)` against `document_digest(handoff_doc["required_state_schemas"])`, the digest of the set inlined in the handoff -- `native_checkpoint` default `False`. | `tests/test_native_checkpoint.py`; the four tests in section 3; `4 passed`; `tests/test_checkpoint_manifest.py` unchanged (`1 xfailed`). |
| **3. Supervisor gate** | C2: `_resume_once` validates the chain after `_validate_latest_round_checkpoint` (L3421) and raises `ValueError` before relaunching the worker. It also runs the C1 schema-pin check (section 2.4) on the handoff it loads -- the same comparison, the same helper -- so the supervisor refuses a narrowed `required_state_schemas` before it relaunches a worker. | `tests/webapi/test_resume_routes.py` (extend); `test_resume_continue_refuses_a_tampered_native_chain`; a run dir with a modified `deltas.jsonl` makes `POST /runs/<id>/resume` with `mode=continue` return the existing 4xx for a refused resume, and no worker process is spawned (`subprocess.Popen` not called, asserted with the existing monkeypatch pattern at `tests/webapi/test_resume_routes.py` L36). |
| **4. Incremental per-round check** | Replace the full `validate_chain` self-check at P2 with `validate_delta_manifest` against the sealed terminal; keep the full chain check at C1 and C3. Bounds per-round cost to one link. | `tests/test_native_checkpoint.py` (extend); `test_record_round_hashes_only_the_new_link`; monkeypatch `lh_harness.checkpoint.manifest.document_digest` with a counter; after 5 rounds the per-`_record_round` count is <= 3 (new delta + handoff re-seal + base lookup), and the C1 resume count is exactly `2 + deltas`. |
| **5. P5 closes: retention bound in the native handoff** | `TrustedHandoff` grows `config_in_force`; `manifest.py` gains a rule that reads it (`require_mandatory` region, L481) so a deviating retention is refused; producer writes it at P1/P2; the strict xfail at `tests/test_checkpoint_manifest.py` L181 is removed in the same PR. | `tests/test_checkpoint_manifest.py`; `test_positive_retention_until_acceptance_keeps_chain_validatable` passes unmarked (the marker is deleted); `tests/test_native_checkpoint.py` (extend); `test_native_handoff_carries_retention_and_refuses_forever`; a native `handoff.json` with `retention: "until-acceptance"` validates and one with `"forever"` raises `IncompleteContext(match="config")`. |
| **6. Terminal self-check + report evidence** | C3: `validate_chain` at the terminal-success return, preceded by the C1 schema-pin check (section 2.4) on the same helper, so a narrowed `required_state_schemas` is refused before the terminal self-check runs; `report.json` gains `native_checkpoint: {terminal_id, terminal_sequence, terminal_digest, delta_ids}` from `ChainSummary` (L928). | `tests/test_native_checkpoint.py` (extend); `test_report_carries_the_validated_terminal`; after 3 rounds, `report["native_checkpoint"]["terminal_id"] == "d-3"` and equals the `deltas.jsonl` last line's `delta_id`; a run whose last delta line is truncated between record and exit ends `failed`. |
| **7. Mid-round phases as deltas (optional, after 2-6 land)** | Decide whether `_checkpoint_phase` (L434) emits a delta per phase or keeps the envelope. If deltas: `sequence` becomes `(round_index, phase)` ordered; resume validates before `_resumable_mid_round` (L2883). | `tests/test_native_checkpoint.py` (extend); `test_mid_round_phase_delta_validates_and_resumes_once`; the existing `_Killed` scenario from `tests/test_checkpoint_restore_recovery.py` L259-309 produces a chain with one phase delta, the resumed run validates it, and the executor call count stays 1 (effect not re-issued). |
| **8. Flip the default** | After slices 2-7 have run in production behind the flag for at least one full qualification run: `native_checkpoint: bool = True`. | `tests/test_native_checkpoint.py` (extend); `test_native_checkpoint_is_on_by_default`; `HarnessConfig().native_checkpoint is True`, and the off-path test from slice 2 is rewritten to set the flag `False` explicitly. |
| **9. Real trust root (signer outside the role dir)** | The slice-2 trust root is "same process, same role dir, no cryptographic signer" (section 2.1 "Trust root"). This slice replaces it with a real one: a key held outside the run's directory, a signature over `handoff.json`, verified **before** chain validation, so a rewritten `handoff.json` is distinguishable from the original. The trust-root statement in section 2.1 is tightened in the same PR. | `tests/test_native_checkpoint.py` (extend); `test_handoff_signature_is_verified_before_chain_validation`; a `handoff.json` whose signature does not verify is refused **before** `validate_chain` is called (asserted with a call-ordering check), and a `handoff.json` re-signed with a key the run does not hold is likewise refused. |
