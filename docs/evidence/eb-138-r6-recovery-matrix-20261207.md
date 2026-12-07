# easybutt0n-138 — R6 recovery matrix verification evidence

- **Ticket:** easybutt0n-138 (V1.5 sprint D07 leaf, parent easybutt0n-56)
- **Date:** 2026-12-07
- **Mode:** VERIFY-ONLY; no `src/` or `tests/` changes
- **Repository:** https://github.com/cogniziocompany/LongHorizon-Harness
- **Base:** `main` at `f4c1de54e4d110b3b039a78cb4ea515790a3a443` (`f4c1de5`)
- **Evidence branch:** `easybutt0n-138-r6-evidence`
- **Isolated worktree:** `/home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt`

The source document carries no literal **“R6”** label. For this ticket, “R6 recovery matrix” means the **§4b Executed / unexecuted matrix**, doc lines 289–352, in `docs/v15-e2b-checkpoint-restore.md` at the base SHA above. The quoted timeout form is doc lines 195–205. All commands below were run from the isolated worktree. This file reproduces the captured outputs so verification does not require access to the local run directory; raw filenames are provenance only.

## 1. Environment of record

- **Interpreter:** `/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python`
- **Virtual environment:** `/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138` (outside the worktree)
- **Python:** 3.12.3
- **pip:** 24.0
- **pytest:** 9.2.0
- **pytest-timeout:** 2.4.0
- **Timeout:** `/usr/bin/timeout`, GNU coreutils 9.4

The environment was recreated from the failed candidate in round 4. Exactly one package installation was performed: the operator-authorized editable install with `.[test]`, `pyyaml`, and `pytest-timeout`. The inherited `PYTHONPATH` was unset for setup and every row command with all four `env -u` hygiene flags shown below. No packages were installed or changed during the matrix run or evidence preparation.

### Setup transcript (verbatim, A01 through E05)

The following is the environment-creation and validation portion of `r4-env/transcript.log`, including the working directories, the single install, version/freeze captures, and hygiene proof. The disclosed B01 probe error was a read-only shell syntax error; its corrected probe is recorded immediately afterward and in the transcript's historical correction.

```text
[A01-test-old-venv] $ test -f /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/pyvenv.cfg
exit_code=0

[A02-cat-old-pyvenv] $ cat /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/pyvenv.cfg
exit_code=0

[A03-old-venv-metadata] $ stat -c path=%n\ type=%F\ modified=%y /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
exit_code=0

[A04-remove-old-venv] $ rm -rf -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138
exit_code=0

[A05-confirm-old-venv-removed] $ test \! -e /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138
exit_code=0

[B01-env-hygiene] $ bash -c for\ name\ in\ PYTHONPATH\ PYTHONHOME\ PYTHONSTARTUP\ PYTHONUSERBASE\;\ do\ if\ \[\ \"\$\{\!\ name+x\}\"\ =\ x\ \]\;\ then\ :\;\ fi\;\ done
exit_code=1
exit_code=0

[B02-prove-clean-env] $ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE bash -c echo\ \"PYTHONPATH=\[\$\{PYTHONPATH:-unset\}\]\"
exit_code=0

[C01-host-python-version] $ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE python3 --version
exit_code=0

[C02-create-venv] $ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE python3 -m venv /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138
exit_code=0

[C03-venv-python-version] $ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python --version
exit_code=0

[C04-cat-new-pyvenv] $ cat /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/pyvenv.cfg
exit_code=0

A-C completed successfully; stopping before D.

Note: B01 initially used an invalid indirect-expansion probe and exited 1 with `bash: line 1: ${! name+x}: bad substitution`; it made no changes. The immediately following B01 set/unset probe is the valid record. Its separate log supersedes the failed probe log; this note preserves that history.

[D01-pip-config] $ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pip config list
exit_code=0

[D02-pip-version] $ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pip --version
exit_code=0

[D working directory] $ pwd
/home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt

[pip-install] (cwd=/home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt) $ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pip install -e .\[test\] pyyaml pytest-timeout
exit_code=0

[E working directory] $ pwd
/home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt

[collect-only] (cwd=/home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt) $ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_e2b_mid_round_restore.py --collect-only
exit_code=0

[E02-pytest-version] (cwd=/home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt) $ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest --version
exit_code=0

[E03-pytest-timeout-show] (cwd=/home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt) $ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pip show pytest-timeout
exit_code=0

[E04-pip-freeze] (cwd=/home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt) $ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pip freeze
exit_code=0

[E04-pip-freeze-copy] $ cp /home/harness/work/lhh-eb138-matrix-20261207/r4-env/E04-pip-freeze.log /home/harness/work/lhh-eb138-matrix-20261207/r4-env/pip-freeze.log
exit_code=0

[E05-fastapi-present] (cwd=/home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt) $ ls -1 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages | grep -i ^fastapi
exit_code=0

```

### Round-5 pre-flight versions (verbatim)

Source: `00-preflight-versions.log`.

```text

$ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -V
Python 3.12.3
exit_code=0

$ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pip -V
pip 24.0 from /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pip (python 3.12)
exit_code=0

$ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest --version
pytest 9.2.0
exit_code=0

$ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -c import\ importlib.metadata\ as\ m\;\ print\(m.version\(\'pytest-timeout\'\)\)
2.4.0
exit_code=0

$ command -v timeout
/usr/bin/timeout
exit_code=0

$ timeout --version
timeout (GNU coreutils) 9.4
Copyright (C) 2023 Free Software Foundation, Inc.
License GPLv3+: GNU GPL version 3 or later <https://gnu.org/licenses/gpl.html>.
This is free software: you are free to change and redistribute it.
There is NO WARRANTY, to the extent permitted by law.

Written by Pádraig Brady.
exit_code=0

$ date -u
Mon Dec  7 14:23:02 UTC 2026
exit_code=0
```

### Full `pip freeze` (verbatim)

Source: `00-preflight-pip-freeze.log`; 34 package records including the editable project.

<!-- PIP_FREEZE_BEGIN -->
```text
$ env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pip freeze
annotated-doc==0.0.7
annotated-types==0.8.0
anyio==4.16.0
cffi==2.1.1
click==8.5.1
cryptography==51.0.1
fastapi==0.165.2
h11==0.16.0
httpcore2==2.18.1
httptools==0.9.0
httpx2==2.18.1
idna==3.21
iniconfig==2.3.1
-e git+https://github.com/cogniziocompany/LongHorizon-Harness.git@f4c1de54e4d110b3b039a78cb4ea515790a3a443#egg=lh_harness&subdirectory=../../../lhh-eb138-wt
opentelemetry-api==1.46.1
packaging==26.4
pluggy==1.7.0
pycparser==3.12
pydantic==2.14.4
pydantic_core==2.50.5
Pygments==2.21.0
pytest==9.2.0
pytest-asyncio==1.5.0
pytest-timeout==2.4.0
python-dotenv==1.2.4
PyYAML==6.0.4
starlette==1.10.0
truststore==0.10.5
typing-inspection==0.4.5
typing_extensions==4.16.0
uvicorn==0.56.0
uvloop==0.23.0
watchfiles==1.3.0
websockets==17.4
exit_code=0
```
<!-- PIP_FREEZE_END -->

### Collection pre-flight (verbatim)

Source: `00-preflight-collect-only.log`. The required file collected successfully: **11 tests collected, exit 0**.

```text
$ cd /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt && env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_e2b_mid_round_restore.py --collect-only
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collected 11 items

<Dir lhh-eb138-wt>
  <Package tests>
    <Module test_e2b_mid_round_restore.py>
      <Coroutine test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact>
      <Coroutine test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker>
      <Coroutine test_a_resume_at_manager_done_reuses_the_checkpointed_plan_without_replanning>
      <Coroutine test_a_resume_at_executor_done_skips_the_manager_and_executor_and_audits_once>
      <Coroutine test_a_checkpointed_gui_plan_is_restored_as_a_gui_round>
      <Coroutine test_the_auditor_result_is_saved_exactly_once_per_restored_round>
      <Coroutine test_an_instruction_queued_across_a_mid_round_loss_is_delivered_exactly_once[manager_done]>
      <Coroutine test_an_instruction_queued_across_a_mid_round_loss_is_delivered_exactly_once[executor_done]>
      <Coroutine test_a_carried_instruction_and_a_gate_note_are_both_delivered_exactly_once[manager_done]>
      <Coroutine test_a_carried_instruction_and_a_gate_note_are_both_delivered_exactly_once[executor_done]>
      <Coroutine test_a_gate_note_on_a_plain_run_is_delivered_exactly_once>

========================= 11 tests collected in 0.16s ==========================
exit_code=0
```

## 2. Authoritative doc excerpts

### Timeout form and §4b matrix (verbatim capture)

Source: `01-doc-quote.log`, which contains doc lines 195–205 and 285–355. The doc specifies GNU **`timeout 300`**. Its own capture command includes `-p no:cacheprovider`; the matrix commands preserved the doc's node ids and flags while using the isolated venv interpreter and the four environment-hygiene flags.

The two hashes inside this historical quotation are **the doc's own `tests` and `src` tree hashes for its earlier evidence branch**, not identifiers of `main`. The base of this run is solely the full commit SHA recorded in the header.

<!-- DOC_QUOTE_BEGIN -->
```text
$ cd /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt && sed -n '195,205p' docs/v15-e2b-checkpoint-restore.md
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
exit_code=0

$ cd /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt && sed -n '285,355p' docs/v15-e2b-checkpoint-restore.md

That is 44 in total. Every one is **UNCLOSED** and routed to overseer1 with
that status; none is on the E2b capability.

## 4b. Executed / unexecuted matrix

Legend — **Executed**: the row's exact pytest node id ran and PASSED in a
capture named in the Evidence column. **Unexecuted**: the row states its exact
test id or artifact and the reason it did not run. **Waived**: the single
precise `easybutt0n-48` gap (row 16).

**Evidence binding (head-stable, by design).** The `tests` tree hash is
`3eb53fa6c1b4496522b993058224c052ac1d5ddd` and the `src` tree hash is
`03da2f997b2e7292f5eea4db89ec91f544b9d539` for every commit on this branch
from `5ee5ca9` onward (`git rev-parse <head>:tests`, `<head>:src`, verified
at each of the twelve heads from `5ee5ca9` through `efb8397`). That is
structural, not incidental: every commit after `5ee5ca9` touches only this
document, so no later head on this branch can change either tree — including
the head this document's own final commit produces — and this sentence cannot
go stale.

Because those two trees — and therefore the entire executed behaviour — are
fixed, per-row evidence is bound to a **stable reference**, not to a head:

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
exit_code=0
```
<!-- DOC_QUOTE_END -->

## 3. Waiver and unexecuted-row handling

The matrix has 19 rows. **Row 16 is Waived and is excluded** from this unwaived verification run. Rows 1–15 and 17–19 are the 18 unwaived rows and all appear below. Rows 17–19 are marked Unexecuted by the doc, but they are **not waived**: they are therefore included as **SKIP / UNCLOSED**, never counted as PASS. No local substitute was invented and no out-of-workspace node was contacted.

Their verbatim doc gating text is:

```text
| 17 | On-node execution of the targeted test on **CT111**, 300-second bound, retained evidence | **Unexecuted** | `tests/test_e2b_mid_round_restore.py` (whole file), under the CT111 invocation | reason: CT111 is unprovisioned and no authorised channel exists (section 5); nothing was run on any node |
| 18 | On-node recording against the CT111 effect lease (as `ovf-v15-ct111-qual-20261104`) | **Unexecuted** | — (no lease entry exists) | reason: no lease was granted and no on-node run happened |
| 19 | Full E2b PASS on CT111 including the mid-round case | **Unexecuted** | — | reason: rows 17–18 unexecuted; the offline rows establish behaviour, not on-node qualification |
```

## 4. Unwaived recovery matrix results

Result mapping: PASS means the command exited 0 and pytest reported only passed tests; SKIP means not executed. CLOSED is used only for PASS. Every executed row was run once with GNU `timeout 300`. Durations are the run's wall-clock timing records, not pytest's shorter internal durations.

| Row | Exact command run (or explicit not-run record) | Result | Wall-clock duration | Exact reason for non-PASS | Ticket status |
|---:|---|---|---:|---|---|
| 1 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact -p no:cacheprovider -v ` | PASS | 0.980090475 s | — | CLOSED |
| 2 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_e2b_mid_round_restore.py::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker -p no:cacheprovider -v ` | PASS | 0.889175649 s | — | CLOSED |
| 3 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_e2b_mid_round_restore.py::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker -p no:cacheprovider -v ` | PASS | 0.899475037 s | — | CLOSED |
| 4 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_checkpoint_restore_recovery.py::test_no_round_is_duplicated_across_the_manager_loss -p no:cacheprovider -v ` | PASS | 0.865940236 s | — | CLOSED |
| 5 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_checkpoint_restore_recovery.py::test_the_run_resumes_at_the_checkpointed_round_after_manager_loss -p no:cacheprovider -v ` | PASS | 0.869912441 s | — | CLOSED |
| 6 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_checkpoint_restore_recovery.py::test_the_resumed_run_records_that_it_resumed_from_the_checkpoint -p no:cacheprovider -v ` | PASS | 0.865363375 s | — | CLOSED |
| 7 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_checkpoint_restore_recovery.py::test_the_close_out_records_the_manager_interruption -p no:cacheprovider -v ` | PASS | 0.713353801 s | — | CLOSED |
| 8 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_checkpoint_restore_recovery.py::test_the_interrupted_runs_effects_are_detected_once_and_reconciled_once -p no:cacheprovider -v ` | PASS | 0.489947141 s | — | CLOSED |
| 9 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_checkpoint_restore_recovery.py::test_a_mid_round_checkpoint_lets_the_restart_resume_without_replaying_the_effect -p no:cacheprovider -v ` | PASS | 0.852691721 s | — | CLOSED |
| 10 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/webapi/test_restart_run_recovery.py::test_interrupted_run_gets_exactly_one_r1_successor tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact -p no:cacheprovider -v ` | PASS | 1.098634506 s | — | CLOSED |
| 11 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/webapi/test_restart_run_recovery.py::test_reconcile_twice_still_yields_one_successor tests/webapi/test_restart_run_recovery.py::test_reconcile_is_idempotent_when_called_directly_twice tests/test_checkpoint_restore_recovery.py::test_reconciling_an_interrupted_run_twice_creates_only_one_successor -p no:cacheprovider -v ` | PASS | 0.658072090 s | — | CLOSED |
| 12 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/webapi/test_restart_run_recovery.py::test_the_lineage_is_written_into_the_run_report -p no:cacheprovider -v ` | PASS | 0.613461566 s | — | CLOSED |
| 13 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact tests/test_e2b_mid_round_restore.py::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker -p no:cacheprovider -v ` | PASS | 1.393490650 s | — | CLOSED |
| 14 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/webapi/test_restart_run_recovery.py::test_pushed_branch_makes_the_successor_continue_that_branch tests/webapi/test_restart_run_recovery.py::test_open_pr_makes_the_successor_continue_that_branch tests/webapi/test_restart_run_recovery.py::test_uncertain_effects_mark_the_entry_needs_review_and_create_no_successor -p no:cacheprovider -v ` | PASS | 0.703922676 s | — | CLOSED |
| 15 | `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_e2b_mid_round_restore.py tests/test_checkpoint_restore_recovery.py tests/webapi/test_restart_run_recovery.py -p no:cacheprovider -v ` | PASS | 7.811371535 s | — | CLOSED |
| 17 | `not run — no command executed; no local substitute` | SKIP | not run | reason: CT111 is unprovisioned and no authorised channel exists (section 5); nothing was run on any node | UNCLOSED |
| 18 | `not run — no command executed; no local substitute` | SKIP | not run | reason: no lease was granted and no on-node run happened | UNCLOSED |
| 19 | `not run — no command executed; no local substitute` | SKIP | not run | reason: rows 17–18 unexecuted; the offline rows establish behaviour, not on-node qualification | UNCLOSED |

**Current-run totals:** 15 PASS / CLOSED rows (1–15), 3 SKIP / UNCLOSED rows (17–19), 0 FAIL rows, and 0 XFAIL rows. Across the 15 executed commands pytest reported **80 passed test executions** in total, counting repetitions intentionally requested by separate matrix rows; no failed, errored, skipped, or xfailed test was reported by those commands. The row-15 three-file sweep specifically collected and passed **60 tests**, ending in **`60 passed in 7.47s`**. Rows 17–19 have no pytest totals because they were not run.

## 5. Historical `51 passed` versus current-head `60 passed`

The doc's **`51 passed in 5.34s`** and row-15 reference to 51 node ids are a **historical capture at `efb8397`**, as the doc itself states; they are not a current-main requirement. At this run's base `f4c1de54e4d110b3b039a78cb4ea515790a3a443`, the same three-file command contains and passes **60 tests**: **`60 passed in 7.47s`**. Thus the current-head content differs from the historical doc capture by **9 tests (60 versus 51)**. This evidence records the raw current run and does not relabel the historical capture.

## 6. Raw per-row captures

For rows 1–15 each fenced block below is the **complete verbatim stdout+stderr capture**, a superset of the required raw pytest tail; it includes every reported test line and the final `===== … in … =====` status line. No `short test summary info` section was emitted in these all-pass verbose captures. The command, wall-clock duration, and verbatim `.exit` record accompany each block. For rows 17–19 the verbatim not-run record and its doc reason are supplied instead; there is no pytest tail because pytest was not invoked.

### Row 1 — PASS / CLOSED

Provenance: `01-row1-cmd.txt`, `01-row1-out.log`, `01-row1-duration.txt`, `01-row1-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact -p no:cacheprovider -v `  
**Wall-clock duration:** 0.980090475 s  
**Pytest summary:** `1 passed in 0.63s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 1 item

tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact PASSED [100%]

============================== 1 passed in 0.63s ===============================
```

### Row 2 — PASS / CLOSED

Provenance: `02-row2-cmd.txt`, `02-row2-out.log`, `02-row2-duration.txt`, `02-row2-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_e2b_mid_round_restore.py::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker -p no:cacheprovider -v `  
**Wall-clock duration:** 0.889175649 s  
**Pytest summary:** `1 passed in 0.57s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 1 item

tests/test_e2b_mid_round_restore.py::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker PASSED [100%]

============================== 1 passed in 0.57s ===============================
```

### Row 3 — PASS / CLOSED

Provenance: `03-row3-cmd.txt`, `03-row3-out.log`, `03-row3-duration.txt`, `03-row3-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_e2b_mid_round_restore.py::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker -p no:cacheprovider -v `  
**Wall-clock duration:** 0.899475037 s  
**Pytest summary:** `1 passed in 0.57s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 1 item

tests/test_e2b_mid_round_restore.py::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker PASSED [100%]

============================== 1 passed in 0.57s ===============================
```

### Row 4 — PASS / CLOSED

Provenance: `04-row4-cmd.txt`, `04-row4-out.log`, `04-row4-duration.txt`, `04-row4-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_checkpoint_restore_recovery.py::test_no_round_is_duplicated_across_the_manager_loss -p no:cacheprovider -v `  
**Wall-clock duration:** 0.865940236 s  
**Pytest summary:** `1 passed in 0.53s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 1 item

tests/test_checkpoint_restore_recovery.py::test_no_round_is_duplicated_across_the_manager_loss PASSED [100%]

============================== 1 passed in 0.53s ===============================
```

### Row 5 — PASS / CLOSED

Provenance: `05-row5-cmd.txt`, `05-row5-out.log`, `05-row5-duration.txt`, `05-row5-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_checkpoint_restore_recovery.py::test_the_run_resumes_at_the_checkpointed_round_after_manager_loss -p no:cacheprovider -v `  
**Wall-clock duration:** 0.869912441 s  
**Pytest summary:** `1 passed in 0.54s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 1 item

tests/test_checkpoint_restore_recovery.py::test_the_run_resumes_at_the_checkpointed_round_after_manager_loss PASSED [100%]

============================== 1 passed in 0.54s ===============================
```

### Row 6 — PASS / CLOSED

Provenance: `06-row6-cmd.txt`, `06-row6-out.log`, `06-row6-duration.txt`, `06-row6-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_checkpoint_restore_recovery.py::test_the_resumed_run_records_that_it_resumed_from_the_checkpoint -p no:cacheprovider -v `  
**Wall-clock duration:** 0.865363375 s  
**Pytest summary:** `1 passed in 0.53s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 1 item

tests/test_checkpoint_restore_recovery.py::test_the_resumed_run_records_that_it_resumed_from_the_checkpoint PASSED [100%]

============================== 1 passed in 0.53s ===============================
```

### Row 7 — PASS / CLOSED

Provenance: `07-row7-cmd.txt`, `07-row7-out.log`, `07-row7-duration.txt`, `07-row7-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_checkpoint_restore_recovery.py::test_the_close_out_records_the_manager_interruption -p no:cacheprovider -v `  
**Wall-clock duration:** 0.713353801 s  
**Pytest summary:** `1 passed in 0.35s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 1 item

tests/test_checkpoint_restore_recovery.py::test_the_close_out_records_the_manager_interruption PASSED [100%]

============================== 1 passed in 0.35s ===============================
```

### Row 8 — PASS / CLOSED

Provenance: `08-row8-cmd.txt`, `08-row8-out.log`, `08-row8-duration.txt`, `08-row8-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_checkpoint_restore_recovery.py::test_the_interrupted_runs_effects_are_detected_once_and_reconciled_once -p no:cacheprovider -v `  
**Wall-clock duration:** 0.489947141 s  
**Pytest summary:** `1 passed in 0.15s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 1 item

tests/test_checkpoint_restore_recovery.py::test_the_interrupted_runs_effects_are_detected_once_and_reconciled_once PASSED [100%]

============================== 1 passed in 0.15s ===============================
```

### Row 9 — PASS / CLOSED

Provenance: `09-row9-cmd.txt`, `09-row9-out.log`, `09-row9-duration.txt`, `09-row9-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_checkpoint_restore_recovery.py::test_a_mid_round_checkpoint_lets_the_restart_resume_without_replaying_the_effect -p no:cacheprovider -v `  
**Wall-clock duration:** 0.852691721 s  
**Pytest summary:** `1 passed in 0.52s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 1 item

tests/test_checkpoint_restore_recovery.py::test_a_mid_round_checkpoint_lets_the_restart_resume_without_replaying_the_effect PASSED [100%]

============================== 1 passed in 0.52s ===============================
```

### Row 10 — PASS / CLOSED

Provenance: `10-row10-cmd.txt`, `10-row10-out.log`, `10-row10-duration.txt`, `10-row10-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/webapi/test_restart_run_recovery.py::test_interrupted_run_gets_exactly_one_r1_successor tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact -p no:cacheprovider -v `  
**Wall-clock duration:** 1.098634506 s  
**Pytest summary:** `2 passed in 0.76s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 2 items

tests/webapi/test_restart_run_recovery.py::test_interrupted_run_gets_exactly_one_r1_successor PASSED [ 50%]
tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact PASSED [100%]

============================== 2 passed in 0.76s ===============================
```

### Row 11 — PASS / CLOSED

Provenance: `11-row11-cmd.txt`, `11-row11-out.log`, `11-row11-duration.txt`, `11-row11-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/webapi/test_restart_run_recovery.py::test_reconcile_twice_still_yields_one_successor tests/webapi/test_restart_run_recovery.py::test_reconcile_is_idempotent_when_called_directly_twice tests/test_checkpoint_restore_recovery.py::test_reconciling_an_interrupted_run_twice_creates_only_one_successor -p no:cacheprovider -v `  
**Wall-clock duration:** 0.658072090 s  
**Pytest summary:** `3 passed in 0.32s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 3 items

tests/webapi/test_restart_run_recovery.py::test_reconcile_twice_still_yields_one_successor PASSED [ 33%]
tests/webapi/test_restart_run_recovery.py::test_reconcile_is_idempotent_when_called_directly_twice PASSED [ 66%]
tests/test_checkpoint_restore_recovery.py::test_reconciling_an_interrupted_run_twice_creates_only_one_successor PASSED [100%]

============================== 3 passed in 0.32s ===============================
```

### Row 12 — PASS / CLOSED

Provenance: `12-row12-cmd.txt`, `12-row12-out.log`, `12-row12-duration.txt`, `12-row12-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/webapi/test_restart_run_recovery.py::test_the_lineage_is_written_into_the_run_report -p no:cacheprovider -v `  
**Wall-clock duration:** 0.613461566 s  
**Pytest summary:** `1 passed in 0.26s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 1 item

tests/webapi/test_restart_run_recovery.py::test_the_lineage_is_written_into_the_run_report PASSED [100%]

============================== 1 passed in 0.26s ===============================
```

### Row 13 — PASS / CLOSED

Provenance: `13-row13-cmd.txt`, `13-row13-out.log`, `13-row13-duration.txt`, `13-row13-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact tests/test_e2b_mid_round_restore.py::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker -p no:cacheprovider -v `  
**Wall-clock duration:** 1.393490650 s  
**Pytest summary:** `2 passed in 1.04s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 2 items

tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact PASSED [ 50%]
tests/test_e2b_mid_round_restore.py::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker PASSED [100%]

============================== 2 passed in 1.04s ===============================
```

### Row 14 — PASS / CLOSED

Provenance: `14-row14-cmd.txt`, `14-row14-out.log`, `14-row14-duration.txt`, `14-row14-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/webapi/test_restart_run_recovery.py::test_pushed_branch_makes_the_successor_continue_that_branch tests/webapi/test_restart_run_recovery.py::test_open_pr_makes_the_successor_continue_that_branch tests/webapi/test_restart_run_recovery.py::test_uncertain_effects_mark_the_entry_needs_review_and_create_no_successor -p no:cacheprovider -v `  
**Wall-clock duration:** 0.703922676 s  
**Pytest summary:** `3 passed in 0.37s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 3 items

tests/webapi/test_restart_run_recovery.py::test_pushed_branch_makes_the_successor_continue_that_branch PASSED [ 33%]
tests/webapi/test_restart_run_recovery.py::test_open_pr_makes_the_successor_continue_that_branch PASSED [ 66%]
tests/webapi/test_restart_run_recovery.py::test_uncertain_effects_mark_the_entry_needs_review_and_create_no_successor PASSED [100%]

============================== 3 passed in 0.37s ===============================
```

### Row 15 — PASS / CLOSED

Provenance: `15-row15-cmd.txt`, `15-row15-out.log`, `15-row15-duration.txt`, `15-row15-exit`.

**Command / not-run record:** `env -u PYTHONPATH -u PYTHONHOME -u PYTHONSTARTUP -u PYTHONUSERBASE timeout 300 /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python -m pytest tests/test_e2b_mid_round_restore.py tests/test_checkpoint_restore_recovery.py tests/webapi/test_restart_run_recovery.py -p no:cacheprovider -v `  
**Wall-clock duration:** 7.811371535 s  
**Pytest summary:** `60 passed in 7.47s`  
**Exit record:** `exit_code=0`

```text
/home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- /home/harness/work/lhh-eb138-matrix-20261207/venv-eb138/bin/python
rootdir: /home/harness/work/lhh-eb138-matrix-20261207/lhh-eb138-wt
configfile: pyproject.toml
plugins: anyio-4.16.0, timeout-2.4.0, asyncio-1.5.0
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collecting ... collected 60 items

tests/test_e2b_mid_round_restore.py::test_the_completed_round_restore_on_a_second_worker_keeps_queue_and_run_state_intact PASSED [  1%]
tests/test_e2b_mid_round_restore.py::test_a_mid_round_checkpoint_restores_the_in_flight_round_on_a_second_worker PASSED [  3%]
tests/test_e2b_mid_round_restore.py::test_a_resume_at_manager_done_reuses_the_checkpointed_plan_without_replanning PASSED [  5%]
tests/test_e2b_mid_round_restore.py::test_a_resume_at_executor_done_skips_the_manager_and_executor_and_audits_once PASSED [  6%]
tests/test_e2b_mid_round_restore.py::test_a_checkpointed_gui_plan_is_restored_as_a_gui_round PASSED [  8%]
tests/test_e2b_mid_round_restore.py::test_the_auditor_result_is_saved_exactly_once_per_restored_round PASSED [ 10%]
tests/test_e2b_mid_round_restore.py::test_an_instruction_queued_across_a_mid_round_loss_is_delivered_exactly_once[manager_done] PASSED [ 11%]
tests/test_e2b_mid_round_restore.py::test_an_instruction_queued_across_a_mid_round_loss_is_delivered_exactly_once[executor_done] PASSED [ 13%]
tests/test_e2b_mid_round_restore.py::test_a_carried_instruction_and_a_gate_note_are_both_delivered_exactly_once[manager_done] PASSED [ 15%]
tests/test_e2b_mid_round_restore.py::test_a_carried_instruction_and_a_gate_note_are_both_delivered_exactly_once[executor_done] PASSED [ 16%]
tests/test_e2b_mid_round_restore.py::test_a_gate_note_on_a_plain_run_is_delivered_exactly_once PASSED [ 18%]
tests/test_checkpoint_restore_recovery.py::test_the_run_resumes_at_the_checkpointed_round_after_manager_loss PASSED [ 20%]
tests/test_checkpoint_restore_recovery.py::test_no_round_is_duplicated_across_the_manager_loss PASSED [ 21%]
tests/test_checkpoint_restore_recovery.py::test_the_close_out_records_the_manager_interruption PASSED [ 23%]
tests/test_checkpoint_restore_recovery.py::test_the_resumed_run_records_that_it_resumed_from_the_checkpoint PASSED [ 25%]
tests/test_checkpoint_restore_recovery.py::test_the_interrupted_runs_effects_are_detected_once_and_reconciled_once PASSED [ 26%]
tests/test_checkpoint_restore_recovery.py::test_reconciling_an_interrupted_run_twice_creates_only_one_successor PASSED [ 28%]
tests/test_checkpoint_restore_recovery.py::test_a_mid_round_checkpoint_lets_the_restart_resume_without_replaying_the_effect PASSED [ 30%]
tests/webapi/test_restart_run_recovery.py::test_interrupted_run_gets_exactly_one_r1_successor PASSED [ 31%]
tests/webapi/test_restart_run_recovery.py::test_non_interrupted_worker_death_gets_no_successor PASSED [ 33%]
tests/webapi/test_restart_run_recovery.py::test_same_epoch_worker_sigkill_gets_no_successor PASSED [ 35%]
tests/webapi/test_restart_run_recovery.py::test_previous_epoch_worker_gets_exactly_one_successor PASSED [ 36%]
tests/webapi/test_restart_run_recovery.py::test_reconcile_twice_still_yields_one_successor PASSED [ 38%]
tests/webapi/test_restart_run_recovery.py::test_reconcile_is_idempotent_when_called_directly_twice PASSED [ 40%]
tests/webapi/test_restart_run_recovery.py::test_entry_already_retried_for_this_reason_is_not_retried_again PASSED [ 41%]
tests/webapi/test_restart_run_recovery.py::test_already_restart_retried_is_false_for_a_fresh_entry PASSED [ 43%]
tests/webapi/test_restart_run_recovery.py::test_successor_launches_instead_of_skipping_as_a_dirty_tree PASSED [ 45%]
tests/webapi/test_restart_run_recovery.py::test_stash_created_when_the_tree_is_dirty PASSED [ 46%]
tests/webapi/test_restart_run_recovery.py::test_stash_skipped_when_the_tree_is_clean PASSED [ 48%]
tests/webapi/test_restart_run_recovery.py::test_stash_never_destroys_work_with_clean_or_reset PASSED [ 50%]
tests/webapi/test_restart_run_recovery.py::test_stash_name_is_logged_in_the_run_report PASSED [ 51%]
tests/webapi/test_restart_run_recovery.py::test_classify_worker_death_recognises_a_previous_service_instance PASSED [ 53%]
tests/webapi/test_restart_run_recovery.py::test_classify_worker_death_recognises_a_shutdown_signal PASSED [ 55%]
tests/webapi/test_restart_run_recovery.py::test_classify_worker_death_ignores_a_shutdown_signal_in_the_same_epoch PASSED [ 56%]
tests/webapi/test_restart_run_recovery.py::test_classify_worker_death_uses_the_epoch_recorded_previous_pid PASSED [ 58%]
tests/webapi/test_restart_run_recovery.py::test_classify_worker_death_ignores_ordinary_failures PASSED [ 60%]
tests/webapi/test_restart_run_recovery.py::test_service_epoch_records_the_previous_instance PASSED [ 61%]
tests/webapi/test_restart_run_recovery.py::test_shipped_unit_documents_killmode_without_changing_it[lh-harness.service] PASSED [ 63%]
tests/webapi/test_restart_run_recovery.py::test_shipped_unit_documents_killmode_without_changing_it[lh-harness-node.service] PASSED [ 65%]
tests/webapi/test_restart_run_recovery.py::test_effect_detection_sees_a_pushed_branch PASSED [ 66%]
tests/webapi/test_restart_run_recovery.py::test_effect_detection_sees_an_open_pr PASSED [ 68%]
tests/webapi/test_restart_run_recovery.py::test_effect_detection_sees_local_commits_not_on_origin PASSED [ 70%]
tests/webapi/test_restart_run_recovery.py::test_pushed_branch_makes_the_successor_continue_that_branch PASSED [ 71%]
tests/webapi/test_restart_run_recovery.py::test_open_pr_makes_the_successor_continue_that_branch PASSED [ 73%]
tests/webapi/test_restart_run_recovery.py::test_uncertain_effects_mark_the_entry_needs_review_and_create_no_successor PASSED [ 75%]
tests/webapi/test_restart_run_recovery.py::test_needs_review_is_not_set_when_the_effects_are_decided PASSED [ 76%]
tests/webapi/test_restart_run_recovery.py::test_live_stale_worker_makes_the_successor_wait PASSED [ 78%]
tests/webapi/test_restart_run_recovery.py::test_the_successor_launches_once_the_stale_worker_is_gone PASSED [ 80%]
tests/webapi/test_restart_run_recovery.py::test_an_ordinary_entry_is_not_gated_by_the_stale_worker_gate PASSED [ 81%]
tests/webapi/test_restart_run_recovery.py::test_the_lineage_is_written_into_the_run_report PASSED [ 83%]
tests/webapi/test_restart_run_recovery.py::test_probe_reports_unknown_when_gh_is_missing PASSED [ 85%]
tests/webapi/test_restart_run_recovery.py::test_probe_reports_unknown_when_gh_exits_non_zero PASSED [ 86%]
tests/webapi/test_restart_run_recovery.py::test_probe_reports_unknown_when_gh_times_out PASSED [ 88%]
tests/webapi/test_restart_run_recovery.py::test_probe_reports_no_open_pr_as_a_distinct_result PASSED [ 90%]
tests/webapi/test_restart_run_recovery.py::test_probe_reports_the_open_pr_when_there_is_one PASSED [ 91%]
tests/webapi/test_restart_run_recovery.py::test_unknown_probe_leaves_the_effects_undecided PASSED [ 93%]
tests/webapi/test_restart_run_recovery.py::test_no_open_pr_leaves_the_effects_decided PASSED [ 95%]
tests/webapi/test_restart_run_recovery.py::test_unknown_probe_marks_the_entry_needs_review_and_creates_no_successor PASSED [ 96%]
tests/webapi/test_restart_run_recovery.py::test_a_no_open_pr_probe_result_does_not_force_needs_review PASSED [ 98%]
tests/webapi/test_restart_run_recovery.py::test_the_launcher_gives_the_recovery_path_the_strict_probe PASSED [100%]

============================== 60 passed in 7.47s ==============================
```

### Row 17 — SKIP / UNCLOSED

Provenance: `17-row17-cmd.txt`, `17-row17-out.log`, `17-row17-duration.txt`, `17-row17-exit`.

**Command / not-run record:** `not run — no command executed; no local substitute`  
**Wall-clock duration:** not run  
**Exact reason:** reason: CT111 is unprovisioned and no authorised channel exists (section 5); nothing was run on any node  
**Exit record:** `exit_code=not_run`

```text
NOT RUN — recorded SKIP / UNCLOSED; no command executed and no local substitute used.
 Doc gating text: reason: CT111 is unprovisioned and no authorised channel exists (section 5); nothing was run on any node
```

### Row 18 — SKIP / UNCLOSED

Provenance: `18-row18-cmd.txt`, `18-row18-out.log`, `18-row18-duration.txt`, `18-row18-exit`.

**Command / not-run record:** `not run — no command executed; no local substitute`  
**Wall-clock duration:** not run  
**Exact reason:** reason: no lease was granted and no on-node run happened  
**Exit record:** `exit_code=not_run`

```text
NOT RUN — recorded SKIP / UNCLOSED; no command executed and no local substitute used.
 Doc gating text: reason: no lease was granted and no on-node run happened
```

### Row 19 — SKIP / UNCLOSED

Provenance: `19-row19-cmd.txt`, `19-row19-out.log`, `19-row19-duration.txt`, `19-row19-exit`.

**Command / not-run record:** `not run — no command executed; no local substitute`  
**Wall-clock duration:** not run  
**Exact reason:** reason: rows 17–18 unexecuted; the offline rows establish behaviour, not on-node qualification  
**Exit record:** `exit_code=not_run`

```text
NOT RUN — recorded SKIP / UNCLOSED; no command executed and no local substitute used.
 Doc gating text: reason: rows 17–18 unexecuted; the offline rows establish behaviour, not on-node qualification
```

## 7. Worktree artifacts and final-state checks

The round-6 pre-commit inventory (`git status --porcelain --ignored`) contained exactly one run artifact: `!! tests/__pycache__/`. No tracked file was modified or deleted, `git diff HEAD -- src tests` was empty, and the stash was empty. The ignored `tests/__pycache__/` directory was removed before staging. Only `docs/evidence/eb-138-r6-recovery-matrix-20261207.md` was then staged and committed.

The evidence commit's parent is the base SHA in the header. The final diff contains exactly this one added file; no `graphify-out`, cache, bytecode, build, raw-log, script, virtual-environment, or other artifact is included. Graphify was not run. No matrix row was rerun during evidence preparation.

## 8. Conclusion

All 18 unwaived rows are accounted for. Offline rows 1–15 are PASS / CLOSED at `f4c1de54e4d110b3b039a78cb4ea515790a3a443`. CT111-gated rows 17–19 remain **SKIP / UNCLOSED** for the exact reasons above; they are not counted as passing. Row 16 alone is waived and excluded. This is verification evidence only, not a merge or an on-node qualification claim.
