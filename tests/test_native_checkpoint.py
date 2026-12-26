"""easybutt0n-171 stage 4, slice 2: the native checkpoint chain.

``docs/design/eb171-stage4-native-checkpoint.md`` section 3 is the contract
this module pins.  The slice delivers one thing: a real run writes a base
checkpoint and one delta per completed round, and a resume validates the
chain before it trusts any of it -- behind a default-off setting.

What is exercised here is the REAL production code, offline:

* ``lh_harness.manager.run`` -- the four-role management loop, the durable
  ``rounds.jsonl`` ledger and the per-round checkpoint writer;
* ``lh_harness.manager._write_native_base`` -- the producer's base checkpoint
  and the sealed handoff written at the start of a fresh run;
* ``lh_harness.manager._append_native_delta`` -- one delta per completed
  round, appended at the same boundary the ledger is appended at;
* ``lh_harness.manager._load_native_chain`` -- the consumer on resume: the
  consumer's OWN schema-set check first, then the library's ``validate_chain``,
  then the rebuild of the loop state from the VALIDATED chain;
* ``lh_harness.checkpoint.validate_chain`` -- the library's own validation of
  the chain the producer wrote.

The four tests are the ones the design names:

1. ``test_native_checkpoint_writes_base_and_one_delta_per_round`` -- a real
   run of two clean rounds produces a base, two deltas and a handoff that the
   library validates into ``ChainSummary(terminal_id="d-2", terminal_sequence=2,
   delta_ids=("d-1", "d-2"))``.
2. ``test_resume_refuses_a_tampered_delta_and_fails_closed`` -- the last
   delta line is replaced IN PLACE (same identity, same sequence, altered
   content, stale digest).  The identity check does not fire; the delta
   self-digest check is what refuses.  The run fails closed with
   ``abort_reason == "native_checkpoint_restore_failed"`` and the agent
   receives ZERO prompts.
3. ``test_native_checkpoint_off_writes_nothing`` -- with the setting off the
   run behaves exactly as today: no file under ``role_dir/native_checkpoint``
   and the manifest library is never imported on the normal path.
4. ``test_handoff_refuses_a_narrowed_schema_set`` -- the eb-41 forward test:
   a handoff whose ``required_state_schemas`` omits ``task`` is refused by
   the CONSUMER's own comparison, BEFORE ``validate_chain`` is called, for
   both ``policy_revision`` variants (the pinned digest and the re-sealed
   narrowed digest).

No production code is modified by this module; it only adds the coverage.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from lh_harness.checkpoint import TrustedHandoff, document_digest, validate_chain
from lh_harness.environment.local import LocalEnvironment
from lh_harness.manager import run
from lh_harness.types import EpisodeResult, HarnessConfig, ManagedRound

# --------------------------------------------------------------------------
# Test fixtures and helpers
# --------------------------------------------------------------------------

# The manager reply that routes one more CLI executor round.
_PLAN = "Next: cli\n\nCurrent Task State:\nstill working\n\nPlan:\nkeep going"
# The executor's reply: the round's work happened.
_EXECUTED = "executor made the change"
# A clean auditor report: completion is only accepted with this evidence.
_CLEAN_AUDIT = (
    "Status: complete\n"
    "Integrity: clean\n"
    "Contract audit: aligned\n\n"
    "Summary:\nthe change is verified"
)

#: Two clean rounds: manager, executor, auditor -- twice.  The run is capped
#: at two rounds, so the chain carries exactly the two completed rounds.
_TWO_CLEAN_ROUNDS = [_PLAN, _EXECUTED, _CLEAN_AUDIT, _PLAN, _EXECUTED, _CLEAN_AUDIT]


class _ScriptedAgent:
    """Replays a fixed reply sequence and records the prompts it received.

    The same agent serves every role, so the reply sequence is consumed in
    role order: manager, executor, auditor, manager, executor, auditor.
    """

    def __init__(self, replies: list[Any]) -> None:
        self._replies = list(replies)
        self.prompts: list[str] = []

    async def run_episode(self, prompt, _env, _budget, live_trajectory_path=None):
        self.prompts.append(str(prompt))
        reply = self._replies.pop(0) if self._replies else _PLAN
        return EpisodeResult(status="done", actions_log=reply)


def _config(tmp_path: Path, *, native_checkpoint: bool = True) -> HarnessConfig:
    """A fully offline config: temp workspace, temp logs, no network.

    ``max_total_episodes=2`` caps the run at exactly the two clean rounds the
    scenario uses, so the chain's terminal is ``d-2``.
    """

    return HarnessConfig(
        max_total_episodes=2,
        workspace_path=str(tmp_path / "workspace"),
        harness_dir=str(tmp_path / "harness"),
        log_dir=str(tmp_path / "logs"),
        native_checkpoint=native_checkpoint,
    )


def _role_dir(tmp_path: Path) -> Path:
    return tmp_path / "logs" / "role_orchestration"


def _native_dir(tmp_path: Path) -> Path:
    return _role_dir(tmp_path) / "native_checkpoint"


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_deltas(tmp_path: Path) -> list[dict[str, Any]]:
    path = _native_dir(tmp_path) / "deltas.jsonl"
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


async def _run_manager(
    tmp_path: Path,
    *,
    resume: bool,
    replies: list[Any],
    native_checkpoint: bool = True,
):
    agent = _ScriptedAgent(replies)
    report = await run(
        task="finish the refactor",
        env=LocalEnvironment(str(tmp_path / "tmp")),
        config=_config(tmp_path, native_checkpoint=native_checkpoint),
        agent=agent,
        resume=resume,
    )
    return report, agent


async def _write_two_clean_rounds(tmp_path: Path) -> dict[str, Any]:
    """Run two clean rounds with the flag on and return the run report."""

    report, _agent = await _run_manager(
        tmp_path, resume=False, replies=list(_TWO_CLEAN_ROUNDS)
    )
    return report


# --------------------------------------------------------------------------
# Test 1: the producer writes a base and one delta per completed round
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_native_checkpoint_writes_base_and_one_delta_per_round(
    tmp_path: Path,
) -> None:
    """A real run of two clean rounds writes a base, two deltas and a handoff.

    The chain is then validated with the library's own ``validate_chain`` over
    the three files the producer wrote, and the result is the summary the
    design names: ``terminal_id="d-2"``, ``terminal_sequence=2`` and
    ``delta_ids=("d-1", "d-2")``.
    """

    report = await _write_two_clean_rounds(tmp_path)

    assert report["rounds_run"] == 2, "both scripted rounds completed"

    native = _native_dir(tmp_path)
    assert native.is_dir(), "the native checkpoint dir exists under the flag"
    assert (native / "base.json").is_file(), "the base checkpoint was written"
    assert (native / "deltas.jsonl").is_file(), "the delta log was written"
    assert (native / "handoff.json").is_file(), "the sealed handoff was written"

    base = _read_json(native / "base.json")
    handoff = _read_json(native / "handoff.json")
    deltas = _read_deltas(tmp_path)

    # One delta per COMPLETED round, in round order.
    assert [delta["delta_id"] for delta in deltas] == ["d-1", "d-2"]
    assert [delta["sequence"] for delta in deltas] == [1, 2]
    assert base["sequence"] == 0, "the base is the zero-sequence link"
    assert base["state"]["rounds"] == {}, (
        "the base's rounds object stays empty for the life of the chain; each "
        "round's record lives in its own sibling key"
    )
    assert "round_1" in deltas[0]["changes"], "round 1's record is a sibling key"
    assert "round_2" in deltas[1]["changes"], "round 2's record is a sibling key"

    # The library validates the producer's own chain against the sealed handoff.
    summary = validate_chain(
        base, deltas, handoff=TrustedHandoff.from_document(handoff)
    )
    assert summary.terminal_id == "d-2"
    assert summary.terminal_sequence == 2
    assert summary.delta_ids == ("d-1", "d-2")


# --------------------------------------------------------------------------
# Test 2: a tampered chain is refused on resume and the run fails closed
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resume_refuses_a_tampered_delta_and_fails_closed(
    tmp_path: Path,
) -> None:
    """A delta replaced in place is refused, and no agent is prompted.

    The LAST delta line is replaced IN PLACE: same ``delta_id``, same
    ``sequence``, same ``base_checkpoint_id`` and ``predecessor_digest``, but
    an altered ``changes`` value with the stored ``digest`` left untouched.
    The identity is intact, so the duplicate-identity check does not fire --
    the delta self-digest check is what refuses.  (An APPEND of a modified
    copy would be refused as a duplicate identity before any digest is
    computed, which would leave the digest check unexercised.)

    The second variant replaces the same line with a MALFORMED payload -- a
    JSON value that is not an object -- so the refusal happens on the shape
    of the delta rather than on its digest.  Both variants must fail closed
    the same way.
    """

    for label, tamper in (
        (
            "tampered-content",
            lambda line: json.dumps(
                {
                    **json.loads(line),
                    "changes": {
                        "round_2": asdict(_round_record(2, plan_text="tampered"))
                    },
                },
                ensure_ascii=False,
            ),
        ),
        ("malformed-payload", lambda _line: json.dumps(["not", "an", "object"])),
    ):
        run_dir = tmp_path / label
        run_dir.mkdir()
        await _write_two_clean_rounds(run_dir)

        # Tamper with the last delta line, in place.
        path = _native_dir(run_dir) / "deltas.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        lines[-1] = tamper(lines[-1])
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        report, agent = await _run_manager(run_dir, resume=True, replies=[])

        # Fail closed: the run is FAILED with the native-checkpoint abort reason.
        assert report["status"] == "failed", f"[{label}] a refused chain is a failed run"
        assert report["abort_reason"] == "native_checkpoint_restore_failed"
        assert "native checkpoint restore failed" in report["failure_reason"], (
            f"[{label}] the refusal is reported as a native checkpoint restore failure"
        )
        if label == "tampered-content":
            assert "delta self-digest mismatch" in report["failure_reason"], (
                "the refusal reason names the check that refused it"
            )

        # No prompt to any agent: the loop never started, so no round was planned,
        # executed or replayed.
        assert agent.prompts == [], f"[{label}] no agent was prompted"


def _round_record(round_index: int, *, plan_text: str) -> ManagedRound:
    """A round record shaped like the ones the producer writes."""

    return ManagedRound(
        round_index=round_index,
        next_step="cli",
        plan_text=plan_text,
        executor_output="executor made the change",
        auditor_report=_CLEAN_AUDIT,
        harness_feedback="",
        task_state="still working",
        task_contract="",
        related_report_refs=[],
        manager_status={},
        executor_status={},
        auditor_status={},
    )


# --------------------------------------------------------------------------
# Test 3: with the setting off, nothing changes
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_native_checkpoint_off_writes_nothing(tmp_path: Path) -> None:
    """OFF means today's behaviour: no file, no import, the same run.

    The default config leaves ``native_checkpoint`` False.  The run then
    writes no file under ``role_dir/native_checkpoint``, and the manifest
    library is never imported on the normal path -- the manager imports it
    lazily, inside the helpers that need it.
    """

    assert HarnessConfig().native_checkpoint is False, "the setting is off by default"

    report, agent = await _run_manager(
        tmp_path,
        resume=False,
        replies=list(_TWO_CLEAN_ROUNDS),
        native_checkpoint=False,
    )

    assert not _native_dir(tmp_path).exists(), (
        "no native_checkpoint directory is created when the setting is off"
    )

    # The library is not imported on the normal path.  This is checked in a
    # FRESH interpreter, because this test module imports the library itself
    # and an in-process check would only see the test's own import.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import lh_harness.manager; "
            "print([n for n in sys.modules if n.startswith('lh_harness.checkpoint')])",
        ],
        capture_output=True,
        text=True,
        cwd=str(Path(__file__).resolve().parent.parent),
        env={**os.environ, "PYTHONPATH": "src", "PYTHONDONTWRITEBYTECODE": "1"},
        timeout=120,
    )
    assert probe.returncode == 0, f"the probe interpreter failed: {probe.stderr}"
    assert probe.stdout.strip() == "[]", (
        "importing the manager alone must not import the manifest library: "
        f"{probe.stdout.strip()}"
    )

    # Today's behaviour is unchanged: the ledger and the per-round
    # checkpoints are exactly what a run without the flag has always written.
    assert report["rounds_run"] == 2
    ledger = _role_dir(tmp_path) / "rounds.jsonl"
    assert ledger.is_file(), "the ledger is written as today"
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 2
    checkpoints = sorted(
        entry.parent.name
        for entry in (_role_dir(tmp_path) / "rounds").glob("*/checkpoint.json")
    )
    assert checkpoints == ["round_001", "round_002"], (
        "the per-round checkpoints are written as today"
    )
    assert agent.prompts, "the run really did prompt its agents"


# --------------------------------------------------------------------------
# Test 4: a narrowed schema set is refused by the consumer's own check
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handoff_refuses_a_narrowed_schema_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CONSUMER refuses a narrowed schema set, before the library is called.

    The library does NOT refuse a narrowed ``required_state_schemas``:
    neither ``TrustedHandoff.from_document`` nor ``validate_chain`` compares
    the schema set against a pinned constant.  What refuses it is the
    consumer's own comparison -- the digest of the PINNED set against the
    digest of the set INLINED in the handoff.

    Both ``policy_revision`` variants are exercised, because both must be
    refused by the same comparison: (i) the scope carries the PINNED set's
    digest, so the scope and the inlined set disagree; and (ii) it carries
    the NARROWED set's digest, so the scope and the inlined set agree with
    each other but not with the pinned constant.  Variant (ii) is the harm
    itself.

    The ordering is asserted, not assumed: ``validate_chain`` is spied on and
    must NOT have been called when the refusal was raised.
    """

    # The PINNED set's digest, for the variant that keeps the pinned digest.
    pinned_digest = document_digest(
        {"task": {"type": "string", "min_length": 1}, "rounds": {"type": "object"}}
    )
    narrowed = {"rounds": {"type": "object"}}
    narrowed_digest = document_digest(narrowed)

    for label, policy_revision in (
        ("pinned-digest", f"native-state-schemas/v1:{pinned_digest}"),
        ("re-sealed-narrowed-digest", f"native-state-schemas/v1:{narrowed_digest}"),
    ):
        run_dir = tmp_path / label
        run_dir.mkdir()
        await _write_two_clean_rounds(run_dir)

        handoff_path = _native_dir(run_dir) / "handoff.json"
        handoff = _read_json(handoff_path)
        handoff["required_state_schemas"] = narrowed
        handoff["scope"]["policy_revision"] = policy_revision
        handoff_path.write_text(
            json.dumps(handoff, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        # The library must not be reached: the consumer's own check refuses.
        library_calls: list[int] = []
        import lh_harness.checkpoint as checkpoint_package

        original = checkpoint_package.validate_chain

        def _spy(*args, **kwargs):
            library_calls.append(1)
            return original(*args, **kwargs)

        monkeypatch.setattr(checkpoint_package, "validate_chain", _spy)

        report, agent = await _run_manager(run_dir, resume=True, replies=[])

        assert library_calls == [], (
            f"[{label}] validate_chain was NOT called: the consumer's own "
            "schema-set check refused the chain first"
        )
        assert report["status"] == "failed", f"[{label}] the run fails closed"
        assert report["abort_reason"] == "native_checkpoint_restore_failed"
        assert "schema set does not match the pinned set" in report["failure_reason"]
        assert agent.prompts == [], f"[{label}] no agent was prompted"
