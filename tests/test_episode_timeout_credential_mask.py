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
from lh_harness.types import EpisodeBudget, EpisodeResult, ExecResult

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


def _timed_out_episode(tmp_path: Path, stream: str = "stdout") -> EpisodeResult:
    """Run a real episode that prints the secret, then times out.

    ``stream`` is where the child prints it.  ``"stdout"`` is the incident's
    shape.  ``"stderr"`` pins the other branch: the adapter masks the two
    streams on separate lines and builds ``stderr_tail`` from the second, and
    the #270 review found (its F1) that nothing failed if either was deleted.
    """
    # The child echoes the secret the way a dying agent CLI does: it expands the
    # token from ITS OWN environment (so the value never appears in the command
    # line, exactly as in the incident), prints it bare, mid line, in a shape
    # redact_secrets does not recognise, then keeps running past the 1 s budget
    # so exec() takes its timeout (kill) path.
    command = (
        "printf 'remote: token %s rejected\\ncommit " + COMMIT + "\\n' \"$GH_TOKEN\"; "
        "sleep 30"
    )
    if stream == "stderr":
        # Same child, same line; only the stream it lands on differs.
        command = command.replace("; sleep 30", " >&2; sleep 30")
    elif stream != "stdout":
        raise ValueError(f"unknown stream {stream!r}")
    return _run(command, tmp_path)


def _run(command: str, tmp_path: Path, environment: object | None = None) -> EpisodeResult:
    adapter = CommandAgentAdapter(
        command_template=command,
        workspace_path=str(tmp_path),
        visible_output_parser=lambda log: log,
    )
    budget = EpisodeBudget(max_duration_seconds=1, stall_seconds=0)
    return asyncio.run(adapter.run_episode("prompt", environment or LocalEnvironment(), budget))


class _RawStderrEnvironment:
    """An ``Environment`` whose ``exec`` returns the EPISODE's stderr UNMASKED.

    ``LocalEnvironment`` already masks the stderr it returns on its timeout
    path (``environment/local.py``, easybutt0n-415), so against it the
    adapter's own stderr line is a second pass and nothing observable changes
    if it is deleted -- which is why the #270 review's mutants M1b and M1F
    survived.  ``Environment`` is a protocol, though, and the adapter must not
    depend on every implementation masking for it.

    The adapter calls ``exec`` more than once per episode: first to write the
    prompt file (``write_remote_text``), then for the episode command, which
    it builds as ``cd <workspace> && ...``.  The prompt write succeeds quietly
    like a real environment; only the episode command gets the raw stderr.
    """

    def __init__(self, staging_dir: Path) -> None:
        self.commands: list[str] = []
        # The prompt is staged here before ``upload``; keep it inside the
        # test's own tmp_path rather than the shared harness tmp dir.
        self.staging_dir = str(staging_dir)

    async def upload(self, local_path: str, remote_path: str, mode: str = "0644") -> None:
        return None

    async def exec(
        self,
        command: str,
        timeout: int = 30,
        tee_path: str | None = None,
        no_output_stall_seconds: float | None = None,
    ) -> ExecResult:
        self.commands.append(command)
        if not command.startswith("cd "):
            # ``ensure_remote_dir`` for the prompt directory: succeed quietly.
            return ExecResult(stdout="", stderr="", exit_code=0, duration_ms=1)
        # The value is read from the environment at runtime, never a literal.
        import os

        value = os.environ["GH_TOKEN"]
        return ExecResult(
            stdout="",
            stderr=f"remote: token {value} rejected\ncommit {COMMIT}\n",
            exit_code=-1,
            duration_ms=1000,
            termination_reason="timeout",
        )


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


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_timeout_path_is_really_exercised(tmp_path: Path, clean_secret_env, stream: str) -> None:
    """Guard: the scenario is a genuine timeout, not an error or a stall, and
    the secret really reached the stream under test."""
    result = _timed_out_episode(tmp_path, stream)
    assert result.status == "timeout"
    assert result.metadata["termination_reason"] == "timeout"
    assert result.metadata["exit_code"] == -1
    # The premise of every assertion below: the masked marker IS in the stream
    # this case is about (so a case cannot pass by the secret never arriving).
    held_marker = "[REDACTED:GH_TOKEN]"
    if stream == "stderr":
        assert held_marker in result.metadata["stderr_tail"]
    else:
        assert held_marker in result.actions_log


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_timed_out_episode_result_holds_no_credential_value(
    tmp_path: Path, clean_secret_env, stream: str
) -> None:
    """Every field the timeout path assembles is free of the held value."""
    result = _timed_out_episode(tmp_path, stream)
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
    stream_text = result.metadata["stderr_tail"] if stream == "stderr" else result.actions_log
    assert "remote: token " in stream_text
    assert COMMIT in stream_text, "commit id must not be masked"


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_episode_session_log_holds_no_credential_value(
    tmp_path: Path, clean_secret_env, stream: str
) -> None:
    """The episode record (``agent.log``) is the persisted form of the episode
    session log named in the incident; it must not carry the value."""
    result = _timed_out_episode(tmp_path, stream)
    assert result.status == "timeout"
    run_root = _persisted_run_root(tmp_path, result)

    agent_logs = sorted(run_root.rglob("agent.log"))
    assert agent_logs, "the episode record was not written"
    agent_log = agent_logs[0].read_text(encoding="utf-8")
    assert "status=timeout" in agent_log, "episode record was not written for a timeout"
    assert SYN not in agent_log, "held credential value persisted in episode agent.log"


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_nothing_a_timed_out_episode_writes_holds_the_credential_value(
    tmp_path: Path, clean_secret_env, stream: str
) -> None:
    """Whole-run walk: no file the timeout path persists carries the value,
    under any name (the filename itself included)."""
    result = _timed_out_episode(tmp_path, stream)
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


def _timed_out_episode_with_literal_command_token(tmp_path: Path) -> EpisodeResult:
    """The caller-error shape: the token is written INTO the command template.

    Not the incident's shape (there the child expanded ``$GH_TOKEN`` itself and
    the value never touched the command line).  The child here prints nothing
    of value; the only copy in the episode is ``metadata["command"]``, which
    used to get the SHAPE rule alone and so carried a bare 40-hex value through
    into ``EpisodeResult`` and ``json.dumps(metadata)`` (the #270 review's F2).
    """
    command = f"printf 'working\\n'; sleep 30  # token {SYN}"
    adapter = CommandAgentAdapter(
        command_template=command,
        workspace_path=str(tmp_path),
        visible_output_parser=lambda log: log,
    )
    budget = EpisodeBudget(max_duration_seconds=1, stall_seconds=0)
    return asyncio.run(adapter.run_episode("prompt", LocalEnvironment(), budget))


def test_command_line_literal_token_is_masked_in_metadata(tmp_path: Path, clean_secret_env) -> None:
    result = _timed_out_episode_with_literal_command_token(tmp_path)
    assert result.status == "timeout"

    # The premise: the value really is in the command this episode ran...
    assert SYN in result.metadata["command"] or "[REDACTED:GH_TOKEN]" in result.metadata["command"]
    # ...and it is the held value, not a shape, that got it masked (SYN has no
    # vendor prefix).
    assert SYN not in result.metadata["command"]
    assert "[REDACTED:GH_TOKEN]" in result.metadata["command"]
    assert SYN not in json.dumps(result.metadata, ensure_ascii=False)

    # The caller's text around it survives, so the field stays useful.
    assert "# token " in result.metadata["command"]
    assert "printf 'working" in result.metadata["command"]


def test_command_line_literal_token_does_not_reach_disk(tmp_path: Path, clean_secret_env) -> None:
    result = _timed_out_episode_with_literal_command_token(tmp_path)
    assert result.status == "timeout"
    run_root = _persisted_run_root(tmp_path, result)

    for path in sorted(p for p in run_root.rglob("*") if p.is_file()):
        assert SYN.encode("utf-8") not in path.read_bytes(), (
            f"held credential value persisted in {path.relative_to(run_root)}"
        )


def test_adapter_masks_stderr_an_environment_handed_back_raw(tmp_path: Path, clean_secret_env) -> None:
    """The adapter's OWN stderr line, pinned where it is the only mask.

    Through ``LocalEnvironment`` this line is redundant (that environment
    masks stderr itself), so a test on the real path cannot tell whether the
    adapter still has it.  Here the environment returns the value raw, as the
    ``Environment`` contract allows: if the adapter's stderr mask is deleted,
    or ``stderr_tail`` is built from the raw stream, the value reaches the
    ``EpisodeResult``.
    """
    environment = _RawStderrEnvironment(tmp_path / "staging")
    result = asyncio.run(
        CommandAgentAdapter(
            command_template="printf 'working\\n'; sleep 30",
            workspace_path=str(tmp_path),
            visible_output_parser=lambda log: log,
        ).run_episode("prompt", environment, EpisodeBudget(max_duration_seconds=1, stall_seconds=0))
    )
    assert result.status == "timeout"

    # Premise: the episode command ran through the stand-in (the prompt write
    # is the other call), so what follows tests the adapter and nothing else.
    assert sum(command.startswith("cd ") for command in environment.commands) == 1
    tail = result.metadata["stderr_tail"]
    assert "remote: token " in tail, "the stderr text did not reach stderr_tail"
    assert "[REDACTED:GH_TOKEN]" in tail
    assert COMMIT in tail, "commit id must not be masked"

    assert SYN not in tail
    assert SYN not in json.dumps(result.metadata, ensure_ascii=False)

    run_root = _persisted_run_root(tmp_path, result)
    for path in sorted(p for p in run_root.rglob("*") if p.is_file()):
        assert SYN.encode("utf-8") not in path.read_bytes(), (
            f"held credential value persisted in {path.relative_to(run_root)}"
        )


def test_local_environment_masks_stderr_on_its_timeout_path(tmp_path: Path, clean_secret_env) -> None:
    """The layer BELOW the adapter, pinned directly: ``LocalEnvironment.exec``
    returns stderr already masked on the timeout path (stdout it returns raw;
    the adapter masks that).  No test failed when this was deleted, so it is
    stated here where deleting it fails."""
    from lh_harness.environment.local import LocalEnvironment as _Local

    # The child writes the value to stderr and outlives its budget.
    command = "printf 'remote: token %s rejected\\n' \"$GH_TOKEN\" >&2; sleep 30"
    result = asyncio.run(_Local().exec(command, timeout=1))
    assert result.termination_reason == "timeout"

    assert "remote: token " in result.stderr
    assert SYN not in result.stderr
    assert "[REDACTED:GH_TOKEN]" in result.stderr


def test_adapter_masks_stderr_used_as_the_error_field(tmp_path: Path, clean_secret_env) -> None:
    """The OTHER reader of the masked stderr: a child that EXITS non-zero (not
    a timeout) hands its stderr to ``EpisodeResult.error``.  On the timeout
    path ``error`` is a fixed sentence, so this line needs its own case."""
    import os

    class _FailedRawStderr(_RawStderrEnvironment):
        async def exec(self, command, timeout=30, tee_path=None, no_output_stall_seconds=None):
            if not command.startswith("cd "):
                return ExecResult(stdout="", stderr="", exit_code=0, duration_ms=1)
            value = os.environ["GH_TOKEN"]
            return ExecResult(
                stdout="",
                stderr=f"fatal: bad credentials for {value}\n",
                exit_code=128,
                duration_ms=5,
                termination_reason="exit",
            )

    environment = _FailedRawStderr(tmp_path / "staging")
    result = asyncio.run(
        CommandAgentAdapter(
            command_template="printf 'working\\n'",
            workspace_path=str(tmp_path),
            visible_output_parser=lambda log: log,
        ).run_episode("prompt", environment, EpisodeBudget(max_duration_seconds=30, stall_seconds=0))
    )
    assert result.status == "error"
    assert "fatal: bad credentials" in (result.error or "")
    assert "[REDACTED:GH_TOKEN]" in (result.error or "")
    assert SYN not in (result.error or "")
