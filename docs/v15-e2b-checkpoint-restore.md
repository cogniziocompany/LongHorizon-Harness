# V1.5 readiness matrix, row E2b — checkpoint-restore executed/unexecuted matrix (CT111)

**Status:** executed/unexecuted matrix for the E2b case — a run checkpointed
mid-round and restored on a **second worker**. Test target: **CT111**,
targeted tests **timeout 300**. The capability is implemented and its offline
rows execute green on this branch; the on-node CT111 rows are unexecuted. The
matrix is section 4b; every row states its exact test id and evidence.

## Where this sits on main

Main already carries three pieces of the same task family, and this row is
the piece they still do not cover:

* `tests/test_checkpoint_restore_recovery.py` (674 lines when merged by
  4b9108021710cf5cad5996c412e6d0dece3e05d6 through PR #189 on branch
  `test/e2b-checkpoint-restore-recovery`; 664 lines at this head, the
  difference being the strict-xfail marker removed by the capability change)
  covers the
  E2b scenario **offline** with real production code. Assertions 1, 2 and 4
  (resume at the checkpointed round, one record per round, close-out records
  the interruption + the `role_harness_resumed` event with
  `restored_rounds` / `resume_from_round`, `src/lh_harness/manager.py:358-367`
  `_append_event` of `"role_harness_resumed"`)
  pass. The mid-round part of assertion 3 was pinned as a strict xfail on
  origin/main and now executes, its marker removed with the capability.
* `tests/webapi/test_restart_run_recovery.py` (also task easybutt0n-17) pins
  the queue-level restart recovery: one `-r1` successor
  (`src/lh_harness/restart_recovery.py:92` `RETRY_NAME_SUFFIX`), lineage on
  both ends (`retry_of`, `interrupted_run`), and the single-successor fence
  invoked from the launcher (`src/lh_harness/launcher.py:50` import,
  `:1449` reconcile call).
* `src/lh_harness/restart_recovery.py` carries the 2026-11-04 CT111
  qualification measurement under lease `ovf-v15-ct111-qual-20261104` — the
  precedent for how an on-node V1.5 execution is authorised and recorded.

What this row adds on top of main — the two behaviours main lacks: a checkpoint
written **while a round is still in flight**
(`manager.py:2839` `_write_mid_round_checkpoint`, invoked at `:459`), and a
restore path that resumes the interrupted round on a second worker instead of
replaying it (`manager.py:2900` `_resumable_mid_round`, wired at `:304-333`,
`:2863` `_load_mid_round_checkpoint`). The merged xfail on main named exactly
this gap; that marker was removed in the same change that landed the
capability.

## Verified code facts this design is grounded in

| Fact | Location |
|---|---|
| Per-round checkpoint path `role_dir/rounds/round_NNN/checkpoint.json` | `src/lh_harness/manager.py:2694` `_round_checkpoint_path` |
| Checkpoint payload: canonical round record + `schema_version`, `checkpoint_kind` (`"managed_round"` at `:2699` `_CHECKPOINT_KIND_COMPLETED`, `"managed_round_mid_round"` at `:2704` `_CHECKPOINT_KIND_MID_ROUND`), `recorded_at`, SHA-256 `fingerprint` | `src/lh_harness/manager.py:2707-2727` `_checkpoint_envelope` |
| Mid-round checkpoint kind, written while the round is still in flight | `src/lh_harness/manager.py:2704` `_CHECKPOINT_KIND_MID_ROUND`, written at `:2839` `_write_mid_round_checkpoint`, invoked at `:459` |
| Checkpoint written at round completion (appends `rounds.jsonl`, writes the checkpoint, emits `managed_round_recorded` at `:2977`) | `src/lh_harness/manager.py:2954` `_record_round` |
| Mid-round restore lookup: a mid-round checkpoint whose round has no ledger record | `src/lh_harness/manager.py:2900` `_resumable_mid_round`, wired at `:304-333` |
| Fail-closed handling of an unusable mid-round checkpoint | `src/lh_harness/manager.py:320` call site of `_write_terminal_failure` with `abort_reason="mid_round_restore_failed"` at `:326`; rule mirrored from `supervisor/service.py:3585` |
| Restore used by `--resume` reads the ledger of completed rounds | `src/lh_harness/manager.py:2628` `_recorded_rounds`, invoked at `:300` |
| Fail-closed fingerprint validation before an in-place continue | `src/lh_harness/supervisor/service.py:3585` `_validate_latest_round_checkpoint`, invoked at `:3415` |
| Restart-interrupted queue entry → exactly one successor, lineage on both ends | `src/lh_harness/restart_recovery.py:89` (`INTERRUPTED_BY_RESTART`), `:92` (`-r1`), `:227` (`begin_service_epoch`), `:963-965` (the `find_restart_successor` idempotency fence that returns `None` when a successor exists) |
| Queue entries are atomic JSON files `queue/<queue_id>.json` under the runs root (file store; `PgQueueStore` optional) so they survive restarts | `src/lh_harness/queue.py:4`, `:35`; `src/lh_harness/pg_queue.py:358` |
| Offline second-worker convention: a fresh `run(..., resume=True)` call with no shared in-memory state | `tests/test_e2b_mid_round_restore.py:293-298` and `:413-418`; `tests/test_checkpoint_restore_recovery.py:241` `_run_manager` |
| Targeted-test invocation conventions | `.github/workflows/pr-gate.yml:33` (job timeout), `:44` (build step), `:60` (`PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python -m pytest -p no:cacheprovider -q -rf --junitxml=...`); `tests/conftest.py` pins the checkout's own `src` tree ahead of any installed copy |
| CT111 runbook and its provisioning boundary | `docs/nodes/ct111-cfo1.md` ("DRAFT PR. No live provisioning has happened."), `scripts/deploy/node/VERIFICATION-ct111.md`, `scripts/deploy/nodes.json` (ct111 entry), `scripts/deploy/node/templates/config.ct111.toml` |

## 1. Scenario

Row E2b exercises a **restart-restore of an in-flight round onto a second
worker**, end to end:

1. **Run is launched and reaches round N.** The queue entry that launched it
   is in `launched` (the entry's durable `queue/<queue_id>.json` under the
   runs root). The run's ledger (`rounds.jsonl`) holds rounds `1..N-1`, each
   with a completed-round checkpoint. Round N is **in flight**: the manager
   has planned, the executor has produced (or is producing) the round's
   effect, and `_record_round` has **not** been called for N.
2. **The first worker is lost mid-round** (a real or simulated `SIGKILL`, the
   same stand-in the merged suite uses, its `_Killed` exception).
   The durable state after the loss: ledger has `1..N-1`, completed-round
   checkpoints for `1..N-1`, **plus the mid-round checkpoint for N** — the
   capability this row delivers, written by `_write_mid_round_checkpoint`
   (`manager.py:2839`) as the round's phases advance (`manager.py:459`).
3. **A second worker starts and performs the restore.** "Second worker" means
   a fresh worker process with no shared in-memory state: offline, that is a
   separate `run(..., resume=True)` invocation against the same durable
   run/queue state (`tests/test_e2b_mid_round_restore.py:293-298`); on CT111
   it is the worker launched after the service restart, with the restart
   proven the way the merged suite proves it (`supervisor_pid` mismatch via
   `begin_service_epoch`, `restart_recovery.py:227`, as asserted by
   `tests/webapi/test_restart_run_recovery.py`).
4. **The restored run resumes round N from the mid-round checkpoint**
   (continues the round from the recorded phase) instead of replaying it from
   scratch, finishes round N, and completes. The lookup is `_resumable_mid_round`
   (`manager.py:2900`), which accepts a mid-round checkpoint **only** for a
   round that has no ledger record.
5. **Queue and run state survive:** the queue entry chain remains exactly one
   entry continuing (or at most one `-r1` successor with `retry_of` +
   `interrupted_run` lineage); no queue state is lost or duplicated; the run's
   ledger, per-round checkpoints, events and final report are complete and
   consistent with the post-restore execution, and the close-out records the
   interruption.

## 2. Restore trigger

Two triggers, layered — the completed-round one, and the mid-round one this
row added:

* **Completed rounds.** On `resume`/`continue`, the worker restores rounds
  from the ledger (`manager.py:2628` `_recorded_rounds`) and, for in-place
  continue, the supervisor validates the latest completed-round checkpoint
  fingerprint and **fails closed** if it is missing, malformed or tampered
  (`supervisor/service.py:3585` `_validate_latest_round_checkpoint`, called at
  `:3415`).
* **Mid-round (the trigger this row added).** At worker start-up, before the
  ledger restore is assumed complete, the worker looks for a **mid-round
  checkpoint**: a checkpoint for round N (whose `checkpoint_kind` distinguishes
  the in-flight record) whose round **has no `rounds.jsonl` ledger record** —
  i.e. the round never completed. If the file exists and its fingerprint
  validates, the second worker RESUMES round N from it (`manager.py:2900`
  `_resumable_mid_round`, wired at `:304-333`). If the round has neither a
  ledger record nor a mid-round checkpoint (pre-capability state, or a torn
  write), the existing behaviour stands: the round is replayed and the
  close-out records the replay. The fail-closed rule from `service.py:3585`
  extends unchanged: an invalid mid-round checkpoint must never be silently
  discarded or silently trusted — restore aborts with
  `abort_reason="mid_round_restore_failed"` (the `_write_terminal_failure`
  call site at `manager.py:320`, the `abort_reason` argument at `:326`), the
  run ends
  failed, and the human-visible close-out names the round and the reason.

For the queue side the trigger is the existing restart path: a `launched`
entry whose run died is reconciled by `reconcile_interrupted_run` from the
launcher (`launcher.py:1449`), creating at most the one `-r1` successor with
both lineage fields set — or, for the continue-in-place design this row
targets, the original entry stays bound to the same run that the second
worker restores. Exactly one of those two outcomes may exist for a given
interruption; the successor idempotency fence (`restart_recovery.py:963-965`) is what enforces
"never two".

## 3. Invariant

The restore on the second worker must preserve, durably, all of:

* **No round duplicated.** One record per round index in `rounds.jsonl`
  (the merged suite's assertion 2,
  `tests/test_checkpoint_restore_recovery.py::test_no_round_is_duplicated_across_the_manager_loss`);
  the interrupted round N appears exactly once after the restore, attributed
  to the post-restore execution — a mid-round checkpoint is resumed, not
  re-executed-and-recorded-twice.
* **No effect issued twice.** The interrupted round's effect (agent
  execution, push, PR, gate resolve) is observed once across both workers
  (assertion 3 at large, now including the executed mid-round part,
  `tests/test_checkpoint_restore_recovery.py::test_a_mid_round_checkpoint_lets_the_restart_resume_without_replaying_the_effect`);
  on the queue side, reconciling twice and even two launchers racing still
  yield exactly one successor (`restart_recovery.py:24-26, 44-45`).
* **Queue survives.** Entries live as atomic JSON files under the runs root
  (`queue.py:4, 35`); after the cross-worker restore, the entry chain for the
  task is exactly one of: (a) the original entry still `launched`, bound to
  the restored run, or (b) the original terminal entry plus **one** `-r1`
  successor with `retry_of` and `interrupted_run` set. No entry is created
  for a round or a run that was not interrupted; terminal states are not
  rewritten.
* **Run state survives.** The ledger, the per-round checkpoints (completed
  rounds keep their fingerprints; the mid-round checkpoint either graduates
  into the round's completed record or is recorded as superseded — never
  silently deleted), `events.jsonl` (including `role_harness_resumed` with
  `restored_rounds` at `manager.py:362` and `resume_from_round` at `:363` —
  the `role_harness_resumed` event, `manager.py:358-367`), and the
  final `report.json` are all readable and consistent with the post-restore
  history. A torn or tampered file in any of these is a **failed restore**,
  never a best-effort skip (`service.py:3585`).
* **Interruption is recorded.** The close-out of the lost worker names the
  interruption (`abort_reason: "worker_exception"`), and the second worker's
  close-out carries the `role_harness_resumed` event plus the
  `restored_from_mid_round_checkpoint` round metadata (the `metadata` fields of
  the restored manager/executor/auditor results at `manager.py:2803`,
  `:2817`, `:2827`), so a later reader can tell a restored in-flight round from a
  clean round.

## 4. Pass criteria

Mid-round checkpoint writing and restore **exist on this branch**
(`manager.py:2839` `_write_mid_round_checkpoint`, `:2863`
`_load_mid_round_checkpoint`, `:2900` `_resumable_mid_round`, wired at
`:304-333` and `:459`) and do
**not** exist on origin/main, where the merged suite pinned their absence with
`xfail(strict=True)`. That marker was removed in the same change that landed
the capability, so the mid-round case now **executes and passes**. What that
does and does not establish is the matrix in section 4b:

* **Offline pass criteria (CI-grade, pytest, no network), mirroring the
  merged suite's conventions:**
  1. The completed-round restore on a second worker keeps passing, with the
     queue and run-state invariants above asserted (rows 1, 4, 6, 10, 13 in
     the matrix — the already-passing set the new test reuses rather than
     duplicates).
  2. The mid-round case is written against the real production interfaces and
     **passes**, because the mid-round checkpoint writer + restore path landed
     and the marker was removed in the same change (rows 2, 3, 9). A soft
     xfail, a skip, or a test that "passes" by not executing the restore path
     does not satisfy this row.
  3. Both workers in the offline test are fresh invocations with no shared
     in-memory state; the only bridge between them is durable state under the
     test's own temp `runs`/queue root, in the formats production code writes
     (`queue.py` entries, `rounds.jsonl`, `round_NNN/checkpoint.json`,
     `report.json`, `events.jsonl`).
* **On-node pass criteria (CT111, the "test executed on CT111" clause)** —
  rows 17–19, **unexecuted**:
  1. The targeted test file runs on CT111 with the project's invocation
     conventions and a hard **timeout 300** for the targeted run, e.g.
     `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src timeout 300 python -m pytest
     tests/test_e2b_mid_round_restore.py -p no:cacheprovider -q` executed in
     the node's checkout. The 300-second timeout applies to the targeted test
     execution only (the pr-gate job timeout, `pr-gate.yml:33`, is 40 minutes
     for the full suite and is not this row's budget).
  2. The run is recorded the way the CT111 qualification precedent is
     recorded: an effect-lease entry (`restart_recovery.py` header documents
     lease `ovf-v15-ct111-qual-20261104`), the test log and exit code kept as
     execution evidence, and the outcome written into the run's report
     (including a failed or xfailed targeted test — evidence beats green).
  3. No merge, no deploy, no prod restarts: the row's execution may stop or
     restart the harness **test** process only; it must not restart
     `lh-harness.service` on ct110, ct111 or any other node, must not deploy a
     wheel, and must not merge anything.
* **Escalation when CT111 is unreachable through an authorised path:** see
  the execution-target section below.

## 4a. Full-suite status (ACCEPTANCE 2): UNCLOSED, not PASS

`python3 -m pytest tests -q` has **not been executed at the rebased head of
this branch** in the round that produced the current matrix; no full-suite
capture exists at it, and nothing in this section is PASS. The command is
deferred to the closing round and must be attached there as raw output run at
that head.

**Historical pre-rebase totals, explicitly not current evidence.** Before the
rebase onto current main, full-suite runs at pre-rebase heads (from
`1408d92` onward) reported `8 failed, 2553 passed, 44 skipped`, or `7 failed,
2554 passed, 44 skipped` when the timing-sensitive test passed. Those heads
are dangling after the rebase, the captures are no longer present in this
workspace, and the pre-rebase `tests`/`src` trees differ from the rebased
ones — so those totals are a historical record of the pre-rebase branch only
and are **not** evidence for the rebased head. Re-derivation at the rebased
head is required before any row is cited.

The timing-sensitive id both totals name, kept for the closing round's
re-derivation, is exactly
`tests/webapi/test_restart_run_recovery.py::test_live_stale_worker_makes_the_successor_wait`
(it passed in this round's native per-node capture at `PASSED [ 74%]`). None
of the pre-rebase failures was on the E2b capability; the stable seven were
the same ids the clean detached worktree at origin/main `9a01b5e` reported
(`8 failed, 2550 passed, 44 skipped, 1 xfailed` at that ref). They were, and
at the rebased head remain, **UNCLOSED**, never waived and never PASS:

* `tests/test_deepseek_harness_adapter.py::test_deepseek_adapter_runs_end_to_end_with_fake_dsh`
* `tests/test_worker_rss_bound.py::test_v8_shaped_reservation_survives_an_rss_bound`
* `tests/test_worker_rss_bound.py::test_resident_blowup_is_killed_alone_inside_its_own_cgroup`
* `tests/test_workspace_identity.py::test_identity_resolves_main_branch`
* `tests/test_workspace_identity.py::test_repo_id_strips_credentials`
* `tests/test_workspace_identity.py::test_repo_id_for_scp_remote`
* `tests/test_workspace_identity.py::test_worktree_common_dir_is_absolute_and_same_as_primary`

Eighth id, flaky and likewise **UNCLOSED**, never PASS:

* `tests/webapi/test_restart_run_recovery.py::test_live_stale_worker_makes_the_successor_wait`

The pre-rebase main baseline also reported `1 xfailed` where this branch
reports none: that is the target capability's strict xfail, present on
origin/main and removed on this branch (verified at the rebased head: main's
copy of `tests/test_checkpoint_restore_recovery.py` carries the marker, the
branch copy does not).

The 44 skips are condition-gated. The pre-rebase `-q` capture did not print
`SKIPPED` lines, so they were enumerated from a dedicated `-rs` capture of the
ten skipping files (`244 passed, 44 skipped in 6.15s`). Twelve skip groups,
44 in total, all environmental gates (`psycopg` absent, `LH_HARNESS_DB_URL`
unset, web bundle not built, `setfacl` absent, no macOS `/var` alias) — none
on the E2b capability; at the rebased head they remain **UNCLOSED** pending
the closing round's re-derivation. Verbatim:

```
SKIPPED [1] tests/webapi/test_pg_migrations.py:31: could not import 'psycopg': No module named 'psycopg'
SKIPPED [1] tests/supervisor/test_hardening.py:208: host has no macOS /var alias
SKIPPED [1] tests/test_ask_store.py:350: needs setfacl
SKIPPED [2] tests/webapi/test_enqueue_contract.py:43: LH_HARNESS_DB_URL not set; Postgres backend unavailable
SKIPPED [30] tests/webapi/test_pg_queue.py:65: LH_HARNESS_DB_URL not set; Postgres backend unavailable
SKIPPED [1] tests/webapi/test_pg_queue.py:385: LH_HARNESS_DB_URL not set; Postgres backend unavailable
SKIPPED [1] tests/webapi/test_pg_queue.py:417: LH_HARNESS_DB_URL not set; Postgres backend unavailable
SKIPPED [3] tests/webapi/test_pg_queue_retry_columns.py:261: LH_HARNESS_DB_URL not set; Postgres backend unavailable
SKIPPED [1] tests/webapi/test_pg_queue_task_overrides.py:457: LH_HARNESS_DB_URL not set; Postgres backend unavailable
SKIPPED [1] tests/webapi/test_queue_gtm_manager.py:417: LH_HARNESS_DB_URL not set; Postgres backend unavailable
SKIPPED [1] tests/webapi/test_settings_admin.py:172: web UI not built in this checkout
SKIPPED [1] tests/webapi/test_webapi.py:300: web bundle not built; run `npm run build --prefix frontend/web`
```

That is 44 in total. Every one is **UNCLOSED** and routed to overseer1 with
that status; none is on the E2b capability.

## 4b. Executed / unexecuted matrix

Legend — **Executed**: the row's exact pytest node id ran and PASSED in a
capture named in the Evidence column. **Unexecuted**: the row states its exact
test id or artifact and the reason it did not run. **Waived**: the single
precise `easybutt0n-48` gap (row 16).

**Evidence binding (run-scoped).** The `tests` tree hash
`3eb53fa6c1b4496522b993058224c052ac1d5ddd` and the `src` tree hash
`03da2f997b2e7292f5eea4db89ec91f544b9d539` are the tree hashes of the
recorded run — the matrix round that ran at head `efb8397` (named in
PR #190's body). Both hashes are `efb8397`'s `tests`/`src` trees, and they
also held at each of the other eleven heads from `5ee5ca9` through
`efb8397` (verified with `git rev-parse <head>:tests` / `<head>:src` at each
of the twelve heads). Those hashes describe **that run only**: they say what
the recorded captures exercised, not what any later commit executes. At a
later commit, compare with `git rev-parse HEAD:src` and
`git rev-parse HEAD:tests`; if either differs from the recorded pair, the
recorded captures do not describe that commit's trees and the evidence must
be re-derived there.

Because those two trees — and therefore the entire executed behaviour of the
recorded run — are fixed for that run, per-row evidence is bound to a
**stable reference**, not to a head:

* the **exact pytest node id** for the row (the `Exact test id` column), and
* the **capture command** that produces the PASSED line (the table below),
* with the concrete head and capture location recorded in **PR #190's body**.

No row cites a capture whose filename embeds a head SHA. The document's own
final commit moves the head, and a pointer of that form would be invalidated by
the very commit that writes it — the cite→commit→recite loop that burned
earlier rounds. The head-keyed capture filenames (`-at-<head>-`) are therefore
recorded in the PR body only.

| Capture (command) | What it shows |
|---|---|
| `python3 -m pytest tests/test_e2b_mid_round_restore.py tests/test_checkpoint_restore_recovery.py tests/webapi/test_restart_run_recovery.py -p no:cacheprovider -v` | Per-node-id `PASSED` lines for every executed offline row (`51 passed in 5.34s`); this is the per-node evidence for rows 1-15 |
| `python3 -m pytest tests/test_e2b_mid_round_restore.py -q` | mid-round restore — merged in PR #215 (2026-11-26T14:37:22Z): merged head `b9e55b0ff44603d54cfd1d788af5da5f9d257df3`, landing merge commit `90c993fddabc987834ba0beaaf990ea211d82004`; the test file defines 7 tests, 0 xfail markers at `b9e55b0ff…` (static count) |
| `python3 -m pytest tests -q` | ACCEPTANCE 2 (full suite) — **not executed at the rebased head; UNCLOSED**, see section 4a |
| same `tests -q` command in a detached worktree at origin/main | Clean-main baseline for failure classification — **not executed at current main (`2d45a9e`) in the matrix round; the recorded `8 failed, 2550 passed, 44 skipped, 1 xfailed` is keyed to `9a01b5e` (pre-rebase merge-base), UNCLOSED** |

Both executed captures were run natively at the rebased head `efb8397` in the
round that wrote this matrix (raw output was appended to the round's scratch
log under `/home/harness/work/easybutt0n-137/impl-round5.md`, outside the
repo; that path is not present in this repository);
the head SHA and the capture location are recorded in PR #190's body.

| # | E2b requirement | Status | Exact test id | Evidence |
|---|---|---|---|---|
| 1 | Completed-round restore on a second worker reaches `complete` after the resume | Executed | `tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact` | per-node `PASSED [  1%]` |
| 2 | Mid-round checkpoint **written** while round N is in flight (file exists for a round with no ledger record, fingerprinted) | Executed | `tests/test_e2b_mid_round_restore.py::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker` | per-node `PASSED [  3%]` |
| 3 | Mid-round **restore**: the second worker resumes round N instead of replaying it | Executed | `tests/test_e2b_mid_round_restore.py::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker` | per-node `PASSED [  3%]` |
| 4 | No round duplicated across the manager loss | Executed | `tests/test_checkpoint_restore_recovery.py::test_no_round_is_duplicated_across_the_manager_loss`; also asserted in rows 1 and 3 | per-node `PASSED [  7%]` |
| 5 | Restore resumes at the checkpointed round | Executed | `tests/test_checkpoint_restore_recovery.py::test_the_run_resumes_at_the_checkpointed_round_after_manager_loss` | per-node `PASSED [  5%]` |
| 6 | Restored run records that it resumed (`role_harness_resumed`, `restored_rounds`, `resume_from_round`) | Executed | `tests/test_checkpoint_restore_recovery.py::test_the_resumed_run_records_that_it_resumed_from_the_checkpoint`; also rows 1 and 3 | per-node `PASSED [ 11%]` |
| 7 | Close-out records the manager interruption | Executed | `tests/test_checkpoint_restore_recovery.py::test_the_close_out_records_the_manager_interruption` | per-node `PASSED [  9%]` |
| 8 | Interrupted run's effects detected once and reconciled once | Executed | `tests/test_checkpoint_restore_recovery.py::test_the_interrupted_runs_effects_are_detected_once_and_reconciled_once` | per-node `PASSED [ 13%]` |
| 9 | Mid-round checkpoint lets the restart resume **without replaying the effect** (assertion 3, part 3; effect count `== 2`, `tests/test_e2b_mid_round_restore.py:424`) | Executed | `tests/test_checkpoint_restore_recovery.py::test_a_mid_round_checkpoint_lets_the_restart_resume_without_replaying_the_effect` | per-node `PASSED [ 17%]` |
| 10 | **Queue fence** — interrupted entry gets exactly one `-r1` successor, lineage on both ends (`retry_of`, `interrupted_run`, `successor`); store holds exactly 2 entries | Executed | `tests/webapi/test_restart_run_recovery.py::test_interrupted_run_gets_exactly_one_r1_successor`; `tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact` (`:253` `retry_of`, `:255` `interrupted_run`, `:259` `successor`, `:262` and `:275` `len(store.list()) == 2`) | per-node `PASSED [ 19%]`, `[  1%]` |
| 11 | **One-successor fence** holds on a second reconcile (`second is None`, `len(store.successors) == 1`) | Executed | `tests/webapi/test_restart_run_recovery.py::test_reconcile_twice_still_yields_one_successor`; `::test_reconcile_is_idempotent_when_called_directly_twice`; `tests/test_checkpoint_restore_recovery.py::test_reconciling_an_interrupted_run_twice_creates_only_one_successor` (`:610` `second is None`, `:611` `len(store.successors) == 1`) | per-node `PASSED [ 27%]`, `[ 29%]`, `[ 15%]` |
| 12 | **Run fence** — lineage and stash name written into the run report | Executed | `tests/webapi/test_restart_run_recovery.py::test_the_lineage_is_written_into_the_run_report` | per-node `PASSED [ 80%]` |
| 13 | **Checkpoint fence** — restored checkpoints re-validate under the supervisor's fail-closed fingerprint rule | Executed | `tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact` (helper `_checkpoint_fingerprint_validates`, called at `:318`); `...::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker` (same helper) | per-node `PASSED [  1%]`, `[  3%]` |
| 14 | **Retry-lineage fence** — a decided effect makes the successor continue that branch; an undecided one creates no successor | Executed | `tests/webapi/test_restart_run_recovery.py::test_pushed_branch_makes_the_successor_continue_that_branch`; `::test_open_pr_makes_the_successor_continue_that_branch`; `::test_uncertain_effects_mark_the_entry_needs_review_and_create_no_successor` | per-node `PASSED [ 66%]`, `[ 68%]`, `[ 70%]` |
| 15 | The offline E2b suites as a whole run green | Executed | all 51 node ids from `pytest tests/test_e2b_mid_round_restore.py tests/test_checkpoint_restore_recovery.py tests/webapi/test_restart_run_recovery.py -p no:cacheprovider -v` (native capture at the rebased head `efb8397` this round; raw output was in the round's scratch log, `/home/harness/work/easybutt0n-137/impl-round5.md`, which is not present in this repository) | per-node `51 passed in 5.34s` |
| 16 | **Waived:** the absent-mid-round-capability gap named by `easybutt0n-48` (the interrupted round was replayed, its executor/effect could run twice) | **Waived** | `tests/test_e2b_mid_round_restore.py` (the mid-round test, its pre-capability marker now removed); the waived *historical* condition is the one that marker named | waiver text verbatim in `CHANGELOG.md` ("V1.5 release qualification") and in the waiver paragraph at the end of this section; this is the only waiver. The capability that closes it is executed in rows 2, 3 and 9 — those rows are Executed, not waived |
| 17 | On-node execution of the targeted test on **CT111**, 300-second bound, retained evidence | **Unexecuted** | `tests/test_e2b_mid_round_restore.py` (whole file), under the CT111 invocation | reason: CT111 is unprovisioned and no authorised channel exists (section 5); nothing was run on any node |
| 18 | On-node recording against the CT111 effect lease (as `ovf-v15-ct111-qual-20261104`) | **Unexecuted** | — (no lease entry exists) | reason: no lease was granted and no on-node run happened |
| 19 | Full E2b PASS on CT111 including the mid-round case | **Unexecuted** | — | reason: rows 17–18 unexecuted; the offline rows establish behaviour, not on-node qualification |

**Row coverage against the previous version of this document** — no previous
row is dropped. The earlier version had no numeric matrix; its rows were the
five scenario steps (§1), the two restore triggers (§2), the five invariants
(§3), and the offline/on-node pass criteria (§4). Each maps as follows:

| Previous row | Now |
|---|---|
| §1 step 1 — run reaches round N, ledger `1..N-1`, round N in flight | row 2 (in-flight checkpoint written) |
| §1 step 2 — first worker lost mid-round; durable state keeps the mid-round checkpoint for N | rows 2, 3 |
| §1 step 3 — second worker starts, fresh process, no shared memory | rows 1, 3, 5 |
| §1 step 4 — resumes round N from the mid-round checkpoint, completes | rows 3, 9 |
| §1 step 5 — queue and run state survive, close-out records interruption | rows 4, 6, 7, 10-14 |
| §2 trigger 1 — completed rounds restore from ledger, fail-closed fingerprint | rows 5, 13 |
| §2 trigger 2 — mid-round checkpoint restored; fail-closed on an invalid one | rows 2, 3 |
| §3 invariant "no round duplicated" | row 4 |
| §3 invariant "no effect issued twice" | rows 8, 9 |
| §3 invariant "queue survives" | rows 10, 11, 14 |
| §3 invariant "run state survives" | rows 6, 12, 13 |
| §3 invariant "interruption is recorded" | row 7 |
| §4 offline criterion 1 — completed-round restore keeps passing with queue/run invariants | rows 1, 4, 6, 10, 13 |
| §4 offline criterion 2 — mid-round case passes when the capability lands | rows 2, 3, 9 |
| §4 offline criterion 3 — both workers fresh; durable state is the only bridge | rows 1, 3, 5 |
| §4 on-node criterion 1 — targeted test on CT111, timeout 300 | row 17 (unexecuted) |
| §4 on-node criterion 2 — recorded against the CT111 effect lease | row 18 (unexecuted) |
| §4 on-node criterion 3 — no merge/deploy/prod restart | row 19 (unexecuted); boundary restated in §5 |
| §4 waiver paragraph — `easybutt0n-48` gap | row 16 (Waived, text verbatim) |

### 4c. Evidence provenance

Every capture cited above is a native run executed at the rebased head by the
round that wrote this matrix, with raw output preserved in that round's
scratch log outside the repo (`/home/harness/work/easybutt0n-137/impl-round5.md`,
which is not present in this repository).
Provenance is established by three head-stable facts, not by a filename:

1. **Fixed evidence command.** Each capture is the verbatim stdout+stderr of
   one of the commands in the section-4b table, run in this workspace with
   `python3 -m pytest`.
2. **Recorded-run trees.** The `tests` tree
   `3eb53fa6c1b4496522b993058224c052ac1d5ddd` and the `src` tree
   `03da2f997b2e7292f5eea4db89ec91f544b9d539` are the trees of the recorded
   run at head `efb8397`; no commit after `5ee5ca9` touched either tree
   through that head, so a capture taken at any of those twelve heads
   (`5ee5ca9` through `efb8397`) exercised byte-identical code **for that
   run**. The hashes describe that run only: at a later commit compare with
   `git rev-parse HEAD:src` and `git rev-parse HEAD:tests`. Captures record
   the tree hashes in their own header so this is checkable per file.
3. **PR-body head record.** The concrete head SHA each capture was taken at,
   and the resulting head-keyed filename, are recorded in PR #190's body. They
   are kept out of this document so that this document's own commit cannot
   invalidate them.

**Pre-rebase captures retired.** The pre-rebase rounds' capture files —
including the fixed-name captures (`easybutt0n-137-matrix-nodes-raw.txt`,
`easybutt0n-137-baseline-main-final-raw.txt`) and the nine round_004 leftovers
(`easybutt0n-137-acceptance1-literal-raw.txt`, `-acceptance1-raw-r2.txt`,
`-acceptance1-systempython-raw.txt`, `-fence-nodes-raw.txt`,
`-fullsuite-literal-raw.txt`, `-fullsuite-main-raw-r2.txt`,
`-fullsuite-raw-r2.txt`, `-fullsuite-skipids-raw.txt`,
`-fullsuite-skipnodeids-raw.txt`) — are no longer present in this workspace
and are cited for no matrix row. They were taken at pre-rebase heads whose
`tests`/`src` trees differ from the rebased ones, so they are not evidence
for this matrix even where their contents look consistent. The graphify
"existing surface" capture (`easybutt0n-137-existing-surface-r4.txt`) is
likewise absent and likewise not cited.

The mid-round restore gap is an approved waiver under ticket `easybutt0n-48`.
It is the **only** waiver in this matrix (row 16). Its approved text follows,
byte-identical to the `easybutt0n-48` block under "V1.5 release qualification"
in `CHANGELOG.md`:

- **Waived mid-round restore gap: `easybutt0n-48`.** V1.5 waives only the
  absent mid-round checkpoint writer and the second-worker restore path that
  resumes an interrupted in-flight round instead of replaying it. Until both
  land, the interrupted round is replayed and its executor/effect can run
  twice. This is an approved known gap, not a mid-round restore PASS and not
  a waiver of E2b as a whole. At LHH#190 head `62845b81`, CT111 recorded
  `1 passed, 1 xfailed, 0 failed` (comment `6696256116`): the completed-round
  second-worker restore passed and the mid-round case stayed
  `xfail(strict=True)`. The strict marker stays until the same change lands
  both missing behaviours and removes the marker; a soft xfail, skip, or the
  completed-round result presented as full E2b does not satisfy the row.
- **All other E2b requirements remain unwaived and required.** The
  completed-round checkpoint-restore/manager-restart case must still run on
  CT111 with the 300-second targeted-test bound and retained evidence. It
  must restore the completed-round history and task state on a fresh second
  worker, continue round numbering without duplicate ledger records, validate
  checkpoint fingerprints fail-closed, preserve durable run state, and record
  the interruption plus `role_harness_resumed` in events and final close-out.
  Atomic queue state, exactly one `-r1` successor with
  `retry_of`/`interrupted_run` lineage, and the one-successor fence remain
  mandatory. Assertion 3's effect-detection and restart-fence idempotency
  also remain mandatory; only the interrupted in-flight round's replay and
  resulting duplicate executor/effect caused by the named missing capability
  are inside `easybutt0n-48`. This note is not a merge, deploy, full-E2b PASS,
  or final V1.5 acceptance.

*Reconciliation of the enforcement clause.* The version of the sentence above
that stood before the capability landed continued "enforced by the strict
`xfail`" and cited that marker by line number in
`tests/test_e2b_mid_round_restore.py` (it was the line numbered 352 at the
pre-capability head). That marker no longer exists anywhere: the change that
landed `_write_mid_round_checkpoint` and `_resumable_mid_round` in
`src/lh_harness/manager.py` removed it at head `1408d92` (carried through the
rebase as `e127520` on this branch), and the two remaining
occurrences of the string `xfail` in that test file are docstring prose, not
markers. `git grep -n 'mark.xfail' tests` at this head returns nine real
markers, all strict, plus one string literal that is not a marker:

* `tests/test_checkpoint_manifest.py:181` — retention gap (POS-28/EDGE-19):
  `TrustedHandoff` drops `config_in_force`; no manifest rule reads it
* `tests/test_checkpoint_manifest_pin.py:610` — no rule reads
  `state.predecessor_digest`; the native link rule is unreachable
* `tests/test_checkpoint_manifest_pin.py:767` — no rule requires
  `state.config` or checks it against the trusted config in force
* `tests/test_checkpoint_manifest_pin.py:809` — no rule checks the cursor
  slot's shape or epoch
* `tests/test_checkpoint_manifest_pin.py:1411` — no rule reads
  `state.predecessor_digest`; the head/delta distinction is erased by the
  boundary
* `tests/test_checkpoint_manifest_pin.py:1467` — a broken predecessor link
  rides inside state with no rule refusing it
* `tests/test_checkpoint_manifest_pin.py:1582` — no rule scans state values
  for secret material
* `tests/test_checkpoint_manifest_pin.py:1609` — no rule scans state values
  for latency or timing values
* `tests/test_checkpoint_manifest_pin.py:1633` — no rule scans state values
  for threshold or SLO values
* `tests/test_auditor_verification_budget.py:435` — a string literal in an
  unrelated test's fixture data, not a marker

Those nine markers are checkpoint-manifest gaps, outside this row: each names
a missing `manifest.py` rule in the checkpoint-manifest suite
(`tests/test_checkpoint_manifest.py`, `tests/test_checkpoint_manifest_pin.py`),
not the E2b capability, and none is counted on or waived by this matrix. The
line-numbered reference is retired here rather than left as a live pointer to
a line that now reads `) -> None:`; the waiver's scope is unaffected by the
retirement.

The enforced behaviour is now the executed capability itself: rows 2, 3 and 9
run the write-then-restore path green, and row 9 pins the effect count `== 2`,
so the duplicate-executor/duplicate-effect outcome the waiver named is
positively excluded on this branch rather than waived. The waiver continues to
cover its historical scope only — it is not a full-E2b PASS, and rows 17-19
remain unexecuted with no on-node or full-E2b PASS claimed.

*Note on "lines 176-177".* That positional cross-reference is preserved as
approved text rather than retargeted. It was written against the pre-matrix
version of this file, where those two lines carried the pass criterion naming
the strict-`xfail` convention. In the current file those line numbers fall
inside section 4's offline pass criteria; the condition the reference names is
recorded in criterion 2 of that list and in the paragraph above.

## 5. Execution target and authorisation boundary

CT111 is the execution target for this row, and it is currently
**unprovisioned**: `docs/nodes/ct111-cfo1.md` is a DRAFT PR and says so
("Status: DRAFT PR. No live provisioning has happened."), with the runbook and
acceptance checklist in `scripts/deploy/node/VERIFICATION-ct111.md` — which
itself states that nothing there "can be automated from a harness run:
Proxmox provisioning and Hydra registration are host-side steps for overseer1
(gateway ssh/proxmox tools) or a Paxton session".

Design decisions that follow, binding for the implementing rounds:

* **Never prohibited access.** The executor for this task may only touch its
  workspace and the git transport to the origin remote. Reaching CT111 by
  ssh, `pct`, remote-exec, gateway ssh, e2b provisioning or a deploy route is
  out of bounds for this run — this row's on-node stage may therefore proceed
  **only** through an authorised channel (for example a lease the operator
  grants and an overseer-run execution, as in the recorded
  `ovf-v15-ct111-qual-20261104` qualification), or it is escalated back to
  the overseer/user (`Next: ask` / `Next: blocked`) rather than satisfied by
  prohibited access. An unavailable CT111 never converts a targeted test into
  a locally-run substitute labelled "executed on CT111".
* **CT111 appears as written documentation until an authorised channel
  exists** (this doc, plus the test's CT111-execution plan). This matrix's
  rows 17-19 are therefore marked unexecuted, not passed; an unavailable CT111
  never converts a targeted test into a locally-run substitute labelled
  "executed on CT111".
* **No merge, no deploy, no prod restarts** applies on every round of this
  row, including on-node ones.

## 6. Test conventions the implementation must follow

* pytest invocation with `PYTHONPATH=src` and
  `PYTHONDONTWRITEBYTECODE=1`, `-p no:cacheprovider -q` (`.github/workflows/pr-gate.yml:60`);
  `pip install -e '.[test]'` plus `pyyaml` is the build step (`:44`); the job
  timeout is 40 minutes for the whole suite (`:33`) — the 300-second budget in
  this row scopes the targeted test execution.
* `tests/conftest.py` (TASK 211) pins the checkout's own `src` tree ahead of
  any installed copy and re-primes already-imported modules, so both the
  offline and the CT111 runs test the tree being run.
* The tests belong beside `tests/test_checkpoint_restore_recovery.py`, reuse
  its offline helpers (`_run_manager`, `_ScriptedAgent`, `_Killed`,
  `_make_workspace_repo`, `_checkpointed_rounds`, the ledger / checkpoint /
  report readers) and extend rather than duplicate the merged coverage — as
  the two tests in `tests/test_e2b_mid_round_restore.py` do; the queue side is
  asserted with the real `QueueEntry`/`QueueStore` as
  `tests/webapi/test_restart_run_recovery.py` does against a throwaway store
  — never a live workspace.
