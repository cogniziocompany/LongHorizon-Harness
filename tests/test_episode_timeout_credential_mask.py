"""easybutt0n-415: a timed-out episode must not write credential values.

Incident (ct111 run 20261207T224133Z_5ef497a7, 2026-12-07): a timed-out
executor episode echoed the GitHub token value into its episode session log.

Why the earlier masking did not stop it: ``cli_agent.redact_secrets`` (PR #255)
is SHAPE-based only.  It recognises ``gh[pousr]_...`` / ``github_pat_...``
prefixes, ``Bearer <value>``, ``NAME=value`` and URL credentials, but it has no
knowledge of the value the harness actually holds.  A held token printed bare
in a shape it does not recognise -- a classic 40-hex PAT has no ``ghp_``
prefix -- passes through every field the timeout path persists:
``actions_log``, ``assistant_visible_output``, ``stderr_tail`` and the episode
``agent.log`` (written by ``manager._write_episode_record`` from those fields).

This test drives the REAL timeout path end to end: ``LocalEnvironment.exec``
kills a child that already printed the secret and then outlived its budget, the
real ``CommandAgentAdapter.run_episode`` assembles the ``EpisodeResult`` with
``status == "timeout"``, and the real ``manager._write_episode_record`` writes
the episode record to disk.  Nothing about the plumbing is faked; only the
child and the secret are synthetic.

The synthetic value is deliberately NOT ``ghp_``-shaped, so the assertion can
only be satisfied by masking the HELD value, not by matching a token shape.  It
is built at runtime by concatenation, set only through ``monkeypatch`` and never
printed, so this file holds no token-shaped literal (the PR gate's gitleaks job
is blocking) and no real credential is read.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from lh_harness import caller_auth
from lh_harness.adapters.cli_agent import CommandAgentAdapter
from lh_harness.environment.local import LocalEnvironment
from lh_harness.manager import _save_role_result
from lh_harness.types import EpisodeBudget, EpisodeResult

# Synthetic only; a classic-PAT SHAPE (40 hex, no prefix).  Assembled at
# runtime so no token-shaped literal appears in this file.
HEX = "0123456789abcdef"
SYN = (HEX * 3)[:40]
assert len(SYN) == 40 and not SYN.startswith(("ghp_", "github_pat_"))

MASK = "***REDACTED***"
COMMIT = "e" * 40  # must survive: a commit id is not a credential


@pytest.fixture
def clean_secret_env(monkeypatch: pytest.MonkeyPatch):
    """The subject sees ONLY the synthetic secret; no real one is inherited."""
    from lh_harness.experience.redact import SECRET_ENV_VAR_NAMES

    for name in SECRET_ENV_VAR_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(caller_auth, "_CAPTURED_SECRETS", {})
    monkeypatch.setenv("GH_TOKEN", SYN)
    return monkeypatch


def _timed_out_episode(tmp_path: Path) -> EpisodeResult:
    """Run a real episode that prints the secret, then times out."""
    # The child echoes the secret the way a dying agent CLI does: it expands the
    # token from ITS OWN environment (so the value never appears in the command
    # line, exactly as in the incident), prints it bare, mid line, in a shape
    # redact_secrets does not recognise, then keeps running past the 1 s budget
    # so exec() takes its timeout (kill) path.
    command = (
        "printf 'remote: token %s rejected\\ncommit " + COMMIT + "\\n' \"$GH_TOKEN\"; "
        "sleep 30"
    )
    adapter = CommandAgentAdapter(
        command_template=command,
        workspace_path=str(tmp_path),
        visible_output_parser=lambda log: log,
    )
    budget = EpisodeBudget(max_duration_seconds=1, stall_seconds=0)
    return asyncio.run(adapter.run_episode("prompt", LocalEnvironment(), budget))


def _persisted_run_root(tmp_path: Path, result: EpisodeResult) -> Path:
    """Persist a timed-out episode exactly as the manager does after an episode.

    ``_save_role_result`` is the one function that writes every artifact a role
    episode leaves behind: the raw trajectory, the normalized trajectory and
    screenshot manifest, the episode record tree (``agent.log`` included) and
    the ``<role>_metadata.json``.  Driving it means the assertion below covers
    the timeout path's real write sites together, not a hand-picked subset.
    """
    run_root = tmp_path / "run"
    round_dir = run_root / "round_01"
    round_dir.mkdir(parents=True)
    _save_role_result(
        round_dir,
        "executor",
        result,
        episode_root=run_root / "episodes",
    )
    return run_root


def test_timeout_path_is_really_exercised(tmp_path: Path, clean_secret_env) -> None:
    """Guard: the scenario is a genuine timeout, not an error or a stall."""
    result = _timed_out_episode(tmp_path)
    assert result.status == "timeout"
    assert result.metadata["termination_reason"] == "timeout"
    assert result.metadata["exit_code"] == -1


def test_timed_out_episode_result_holds_no_credential_value(
    tmp_path: Path, clean_secret_env
) -> None:
    """Every field the timeout path assembles is free of the held value."""
    result = _timed_out_episode(tmp_path)
    assert result.status == "timeout"

    metadata = result.metadata
    persisted = {
        "actions_log": result.actions_log,
        "error": result.error or "",
        "assistant_visible_output": metadata.get("assistant_visible_output", ""),
        "stderr_tail": metadata.get("stderr_tail", ""),
        "command": metadata.get("command", ""),
        "whole_metadata_json": json.dumps(metadata, ensure_ascii=False),
    }
    for field, text in persisted.items():
        assert SYN not in text, f"held credential value in EpisodeResult.{field}"

    # The line itself is still useful to a reader: the context survives.
    assert "remote: token " in result.actions_log
    assert COMMIT in result.actions_log, "commit id must not be masked"


def test_episode_session_log_holds_no_credential_value(
    tmp_path: Path, clean_secret_env
) -> None:
    """The episode record (``agent.log``) is the persisted form of the episode
    session log named in the incident; it must not carry the value."""
    result = _timed_out_episode(tmp_path)
    assert result.status == "timeout"
    run_root = _persisted_run_root(tmp_path, result)

    agent_logs = sorted(run_root.rglob("agent.log"))
    assert agent_logs, "the episode record was not written"
    agent_log = agent_logs[0].read_text(encoding="utf-8")
    assert "status=timeout" in agent_log, "episode record was not written for a timeout"
    assert SYN not in agent_log, "held credential value persisted in episode agent.log"


def test_nothing_a_timed_out_episode_writes_holds_the_credential_value(
    tmp_path: Path, clean_secret_env
) -> None:
    """Whole-run walk: no file the timeout path persists carries the value,
    under any name (the filename itself included)."""
    result = _timed_out_episode(tmp_path)
    assert result.status == "timeout"
    run_root = _persisted_run_root(tmp_path, result)

    written = sorted(path for path in run_root.rglob("*") if path.is_file())
    assert len(written) >= 3, f"expected several episode artifacts, wrote {len(written)}"
    for path in written:
        assert SYN not in path.name, f"held credential value in filename: {path.name}"
        payload = path.read_bytes()
        assert SYN.encode("utf-8") not in payload, (
            f"held credential value persisted in {path.relative_to(run_root)}"
        )

    # Masking did not erase the record: the episode still reads as a timeout
    # and the diagnostic context around the masked value is still there.
    everything = "\n".join(
        path.read_text(encoding="utf-8", errors="replace") for path in written
    )
    assert "timeout" in everything
    assert "remote: token " in everything
