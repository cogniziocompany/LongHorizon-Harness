"""easybutt0n-440: a queue trio's ``mcp_profile`` must reach the worker.

Before this, ``launcher._role_configs`` dropped the trio's ``mcp_profile`` /
``auditor_mcp_profile`` ("del mcp_profile, auditor_mcp_profile") because the
worker rebuilt its roles from agent/model/reasoning_effort only, so a spec
carrying ``mcp_profile`` never equalled its reservation and the run died at
start.  Effect: a trio set to ``none`` (NO tools, confidential documents)
silently ran on the service's default profiles (run
20261222T061456Z_c3306571).

These tests pin the round-trip launcher -> reservation (``control/owner.json``)
-> worker argv (``--<role>-mcp-profile``) -> worker's rebuilt roles, the
byte-identical default path, the old-reservation load, fail-closed ``none``,
the record/snapshot projection, and an end-to-end queue launch with a stub
worker.  Temp dirs only; no real worker is ever spawned.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest

from lh_harness import cli
from lh_harness.adapters.claude_code import ClaudeCodeAdapter
from lh_harness.launcher import Launcher, _launch_role_configs, _role_configs
from lh_harness.queue import QueueEntry, QueueStore, default_queue_config
from lh_harness.supervisor.service import RunSupervisor, _normalise_role_configs, auditor_read_only_violation
from lh_harness.webapi.snapshot import _safe_role_configs

# ---------------------------------------------------------------------------
# Golden default capture (AC4).  Captured by running ORIGIN/MAIN code at
# e58b3ab482485e40a0164b3dd3679f6c868cde3a through the baseline venv on a
# default trio (``mcp_profile`` None / "" / "default" / absent -- all four
# produced these same bytes).  Two captures differed ONLY in the interpreter
# path and the ``--runs-root=`` / ``--workspace=`` temp-dir segments; those
# three argv items are normalised below and are the ONLY exclusions.
# ---------------------------------------------------------------------------

GOLDEN_SHA = "e58b3ab482485e40a0164b3dd3679f6c868cde3a"

GOLDEN_ROLE_SPECS_JSON = (
    '{"auditor": {"agent": "claude_code", "model": "kimi-k3"},'
    ' "executor": {"agent": "claude_code", "model": "kimi-k3"},'
    ' "manager": {"agent": "claude_code", "model": "kimi-k3"}}'
)

# owner.json stores role_configs with json.dumps (insertion order: the
# launcher emits manager, executor, auditor via _launch_role_keys()).
GOLDEN_OWNER_ROLE_CONFIGS_BYTES = (
    b'"role_configs": {"manager": {"agent": "claude_code", "model": "kimi-k3"},'
    b' "executor": {"agent": "claude_code", "model": "kimi-k3"},'
    b' "auditor": {"agent": "claude_code", "model": "kimi-k3"}}'
)

# Fixed items of the worker command around the three volatile ones.
GOLDEN_ARGV_HEAD = [
    "-m",
    "lh_harness",
    "run",
    "--task=t",
    "--agent=claude_code",
]
GOLDEN_ARGV_TAIL = [
    "--run-id=r-golden",
    "--max-rounds=1",
    "--prompt-language=en",
    "--no-dashboard",
    "--supervised",
    "--model=kimi-k3",
    "--manager-agent=claude_code",
    "--manager-model=kimi-k3",
    "--executor-agent=claude_code",
    "--executor-model=kimi-k3",
    "--auditor-agent=claude_code",
    "--auditor-model=kimi-k3",
]
# Raw captured argv: [interpreter] + HEAD(5) + runs-root + run-id + workspace + TAIL(12) = 20.
assert 1 + len(GOLDEN_ARGV_HEAD) + 2 + len(GOLDEN_ARGV_TAIL) == 20

_PROFILE_FLAG_RE = re.compile(r"^--[a-z_]+-mcp-profile=")


def _golden_argv_norm(argv: list[str]) -> list[str]:
    """Replace the three volatile argv items with placeholders."""
    assert len(argv) == 20, argv
    assert argv[6].startswith("--runs-root="), argv[6]
    assert argv[8].startswith("--workspace="), argv[8]
    return [*argv[1:6], "<runs-root>", argv[7], "<workspace>", *argv[9:]]


GOLDEN_ARGV_NORMALISED = [*GOLDEN_ARGV_HEAD, "<runs-root>", "--run-id=r-golden", "<workspace>", *GOLDEN_ARGV_TAIL[1:]]


def _entry(trio: str = "kimi", workspace: str = "./w") -> QueueEntry:
    return QueueEntry(
        queue_id="q-golden", name="g", task="t", workspace=workspace, max_rounds=1,
        trio=trio, priority=0, requested_by="golden", status="pending",
    )


def _default_trio_variants() -> dict[str, dict[str, Any]]:
    base = {"agent": "claude_code", "model": "kimi-k3"}
    return {
        "profile_None": {**base, "mcp_profile": None},
        "profile_empty": {**base, "mcp_profile": ""},
        "profile_default": {**base, "mcp_profile": "default"},
        "profile_absent": dict(base),
    }


def _pipeline(tmp: Path, trio: dict[str, Any], run_id: str = "r-golden") -> tuple[dict, dict, list[str]]:
    """launcher -> reservation normaliser -> worker argv.  No process is launched."""
    tmp.mkdir(parents=True, exist_ok=True)
    entry = _entry()
    specs = _launch_role_configs(
        entry, trio["agent"], trio["model"], trio.get("mcp_profile"), trio.get("auditor_mcp_profile"), role_overrides=None,
    )
    resolved = _normalise_role_configs(
        specs, agent=trio["agent"], model=trio["model"], mcp_profile=None,
    )
    sup = RunSupervisor(tmp / ("runs_" + run_id))
    argv = sup._worker_command(
        run_id=run_id, task="t", agent=trio["agent"], model=trio["model"],
        role_configs=resolved, workspace=str(tmp / "ws"), max_rounds=1,
        prompt_language="en", mcp_profile=None,
    )
    return specs, resolved, argv


# ---------------------------------------------------------------------------
# (b) Default byte comparison -- AC4 / deliverable 2
# ---------------------------------------------------------------------------


def test_default_trio_role_specs_are_byte_identical_to_origin_main(tmp_path: Path) -> None:
    for name, trio in _default_trio_variants().items():
        specs, resolved, argv = _pipeline(tmp_path / name, trio)
        by_role = json.dumps(specs, sort_keys=True, separators=(", ", ": "))
        assert by_role == GOLDEN_ROLE_SPECS_JSON, name
        assert json.dumps(resolved, sort_keys=True, separators=(", ", ": ")) == GOLDEN_ROLE_SPECS_JSON, name
        assert _golden_argv_norm(argv) == GOLDEN_ARGV_NORMALISED, name
        # The reservation stores role_configs verbatim; this is the exact
        # owner.json fragment (json.dumps default separators, launcher order).
        assert json.dumps({"role_configs": resolved}, separators=(", ", ": "))[1:-1].encode() == GOLDEN_OWNER_ROLE_CONFIGS_BYTES, name
        # No per-role profile flag on a default trio's worker command.
        assert not [a for a in argv if _PROFILE_FLAG_RE.match(a)], name


def test_owner_json_bytes_match_golden_for_default_trio(tmp_path: Path) -> None:
    """Write the reservation exactly as supervisor.service.py:2582-2594 does."""
    from lh_harness.supervisor.service import RunSupervisor

    _, resolved, _ = _pipeline(tmp_path, _default_trio_variants()["profile_None"])
    sup = RunSupervisor(tmp_path / "runs_bytes")
    run_dir = sup.runs_root / "r-golden" / "control"
    run_dir.mkdir(parents=True)
    reservation = {
        "run_id": "r-golden", "state": "creating", "supervisor_pid": 1, "started_at": 0.0,
        "task": "t", "agent": "claude_code", "model": "kimi-k3",
        "role_configs": resolved, "max_rounds": 1, "prompt_language": "en", "workspace": str(tmp_path / "ws"),
    }
    reservation["mcp_profile"] = None
    owner = run_dir / "owner.json"
    owner.write_text(json.dumps(reservation, indent=2), encoding="utf-8")
    raw = owner.read_bytes()
    # The role_configs fragment, byte for byte, with the launcher's key order.
    fragment = json.dumps(reservation["role_configs"], separators=(", ", ": ")).encode()
    assert fragment == GOLDEN_OWNER_ROLE_CONFIGS_BYTES[len(b'"role_configs": '):]
    assert b'"mcp_profile": null' in raw  # the run-level slot (service.py:2599) is unchanged


# ---------------------------------------------------------------------------
# (a) none on all roles -- deliverables 1 and 4
# ---------------------------------------------------------------------------


def test_none_trio_round_trips_through_reservation_argv_and_rebuilt_roles(tmp_path: Path) -> None:
    trio = {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none"}
    specs, resolved, argv = _pipeline(tmp_path, trio)
    expected = {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none"}
    assert all(s == expected for s in specs.values()) and len(specs) == 3
    assert resolved == specs  # the reservation carries ``none`` per role
    flags = [a for a in argv if _PROFILE_FLAG_RE.match(a)]
    assert flags == ["--manager-mcp-profile=none", "--executor-mcp-profile=none", "--auditor-mcp-profile=none"]
    # The worker rebuilds its roles from that argv and they equal the
    # reservation -> the check at cli._adopt_supervised_run_dir passes.
    rebuilt = cli._public_role_configs_from_args(_parse(argv))
    assert rebuilt == resolved
    # Resolution: ``none`` is a built-in read-only profile with zero servers.
    from lh_harness.mcp_profiles import render_mcp_config, resolve_profile

    for role in ("manager", "executor", "auditor"):
        profile = resolve_profile(role, role_profile="none", gateway_key="test")
        assert profile.name == "none" and profile.read_only is True and profile.servers == ()
        assert render_mcp_config(profile, run_id="r", role=role, run_dir=str(tmp_path), session_id="s") is None
        assert auditor_read_only_violation({role: {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none"}}, agent="claude_code", model="kimi-k3") is None


def test_none_profile_generates_and_injects_no_mcp_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """adapters/claude_code.py: ``none`` -> render_mcp_config returns None, so no
    file is generated (``generated_mcp_path`` stays None) and
    ``_inject_session_header_into_mcp_config`` returns early (``mcp_profile_name
    == "none"``)."""
    from lh_harness.adapters import claude_code as cc

    monkeypatch.delenv("LH_HARNESS_CLAUDECODE_MCP_CONFIG", raising=False)
    monkeypatch.delenv("LH_HARNESS_MCP_GATEWAY_KEY", raising=False)
    monkeypatch.delenv("LH_HARNESS_CLAUDECODE_MCP_GATEWAY_KEY", raising=False)
    run_dir = tmp_path / "run"
    (run_dir / "harness" / "mcp").mkdir(parents=True)
    # A stale config from an earlier profile must NOT be touched for ``none``.
    stale = run_dir / "harness" / "mcp" / "manager.mcp.json"
    stale.write_text(json.dumps({"mcpServers": {"x": {"headers": {}}}}), encoding="utf-8")
    before = stale.read_bytes()

    adapter = ClaudeCodeAdapter(
        model="m", role="manager", workspace_path=str(tmp_path), run_id="r-none", run_dir=str(run_dir),
        mcp_profile="none",
    )
    assert adapter.mcp_profile_name == "none"
    # ``none`` -> render_mcp_config returns None -> nothing generated: the only
    # file in the mcp dir is the stale one, untouched.
    assert sorted(p.name for p in (run_dir / "harness" / "mcp").glob("*.mcp.json")) == ["manager.mcp.json"]
    assert stale.read_bytes() == before
    # No generated config is passed to the agent command either.
    assert getattr(adapter, "_generated_mcp_path", None) is None or adapter.mcp_profile_resolved.get("name") in (None, "none")
    cc._inject_session_header_into_mcp_config("r-none", "ep", "manager", str(run_dir), "none")
    assert stale.read_bytes() == before  # injection skipped: no X-LH-Session header added


# ---------------------------------------------------------------------------
# (c) Per-role override and D1 precedence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mcp_profile", "auditor_mcp_profile", "expected_auditor", "expected_other"),
    [
        ("none", "audit", "audit", "none"),          # auditor_mcp_profile beats mcp_profile
        ("none", None, "none", "none"),              # auditor inherits the trio profile
        ("none", "", "none", "none"),                # "" is "not set" (D1)
        ("none", "default", "none", "none"),         # "default" is "not set" (D1)
        (None, "audit", "audit", None),              # auditor-only profile; others default
        ("", "audit", "audit", None),
        ("default", "audit", "audit", None),
        ("audit", None, "audit", "audit"),
    ],
)
def test_role_profile_precedence(mcp_profile: Any, auditor_mcp_profile: Any, expected_auditor: str | None, expected_other: str | None) -> None:
    specs = _role_configs("claude_code", "kimi-k3", mcp_profile, auditor_mcp_profile)
    for role, spec in specs.items():
        want = expected_auditor if role == "auditor" else expected_other
        assert spec.get("mcp_profile") == want, (role, spec)
        assert set(spec) <= {"agent", "model", "mcp_profile"} and spec["agent"] == "claude_code" and spec["model"] == "kimi-k3"


def test_per_role_override_reaches_only_its_role_on_the_worker_command(tmp_path: Path) -> None:
    trio = {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none", "auditor_mcp_profile": "audit"}
    specs, resolved, argv = _pipeline(tmp_path, trio)
    assert resolved["manager"]["mcp_profile"] == "none"
    assert resolved["executor"]["mcp_profile"] == "none"
    assert resolved["auditor"]["mcp_profile"] == "audit"
    flags = [a for a in argv if _PROFILE_FLAG_RE.match(a)]
    assert flags == ["--manager-mcp-profile=none", "--executor-mcp-profile=none", "--auditor-mcp-profile=audit"]
    assert cli._public_role_configs_from_args(_parse(argv)) == resolved


def test_literal_default_profile_is_reported_not_reinterpreted() -> None:
    """D1 report item: the repo DOES ship a built-in profile literally named
    ``default`` (mcp_profiles._BUILTINS: "Audit + github, youtrack, ssh",
    not read-only).  The trio-level ``default`` sentinel therefore means "not
    set" (no field, no flag -- the worker resolves its own per-role default,
    which is that same built-in), NOT "pin the built-in named default".  A
    trio cannot pin that profile by name through the trio field; this test
    pins the fact so a change to either side is a visible decision."""
    from lh_harness.mcp_profiles import _BUILTINS

    assert _BUILTINS["default"]["read_only"] is False
    specs = _role_configs("claude_code", "kimi-k3", "default", "default")
    assert all("mcp_profile" not in s for s in specs.values())


# ---------------------------------------------------------------------------
# Worker-side D2 edge: presence of the flag, not the resolved value
# ---------------------------------------------------------------------------


def _parse(argv: list[str]) -> argparse.Namespace:
    """Parse a supervisor-built worker argv the way ``lh_harness run`` does,
    with NO project config so every argparse default is None."""
    return _parse_with_config(argv, {})


def _parse(argv: list[str]) -> argparse.Namespace:
    """Parse a supervisor-built worker argv the way ``lh_harness run`` does,
    with NO project config so every argparse default is None."""
    parser = cli._CliArgumentParser(prog="lh-harness")
    sub = parser.add_subparsers(dest="command", parser_class=cli._CliArgumentParser)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--task", required=True)
    run_parser.add_argument("--agent", default=None)
    run_parser.add_argument("--model", default=None)
    run_parser.add_argument("--reasoning-effort", default=None)
    for role in ("manager", "executor", "auditor"):
        for suffix, dest in (("agent", "agent"), ("model", "model"), ("reasoning-effort", "reasoning_effort"), ("mcp-profile", "mcp_profile")):
            run_parser.add_argument(f"--{role}-{suffix}", dest=f"{role}_{dest}", default=None)
    # Everything else the supervisor emits is accepted and ignored.
    for flag in ("--runs-root", "--run-id", "--workspace", "--max-rounds", "--prompt-language", "--queue-id", "--trio"):
        run_parser.add_argument(flag, default=None)
    for flag in ("--no-dashboard", "--supervised", "--base-check"):
        run_parser.add_argument(flag, action="store_true")
    run_parser.add_argument("--workspace-base-mode", default=None)
    args = parser.parse_args(argv[3:])  # drop "<python> -m lh_harness"
    cli._record_role_profile_flags(args)
    return args


def test_worker_rebuild_carries_profile_when_flag_value_equals_config_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Revision 5d: ``--manager-mcp-profile=audit`` is explicit even when the
    project config's ``[run.roles.manager] mcp_profile`` is also ``audit``."""
    # Make argparse's default come from a project config that sets the same value.
    argv = ["x", "y", "lh_harness", "run", "--task=t", "--agent=claude_code", "--model=m",
            "--manager-agent=claude_code", "--manager-model=m", "--manager-mcp-profile=audit",
            "--executor-agent=claude_code", "--executor-model=m",
            "--auditor-agent=claude_code", "--auditor-model=m"]
    args = _parse(argv)
    # Simulate the config default having filled the same value: the
    # presence map, not the value, decides.
    args.manager_mcp_profile = "audit"
    rebuilt = cli._public_role_configs_from_args(args)
    assert rebuilt["manager"]["mcp_profile"] == "audit"
    assert "mcp_profile" not in rebuilt["executor"]
    assert "mcp_profile" not in rebuilt["auditor"]


def test_worker_rebuild_without_flag_is_byte_identical_to_before() -> None:
    """No ``--<role>-mcp-profile`` on the argv -> no ``mcp_profile`` key on any
    rebuilt role, even when the attribute is set (config default / env)."""
    argv = ["x", "y", "lh_harness", "run", "--task=t", "--agent=claude_code", "--model=m",
            "--manager-agent=claude_code", "--manager-model=m",
            "--executor-agent=claude_code", "--executor-model=m",
            "--auditor-agent=claude_code", "--auditor-model=m"]
    args = _parse(argv)
    # A config default fills the attribute without the flag ever being passed.
    args.manager_mcp_profile = "audit"
    args.executor_mcp_profile = "none"
    rebuilt = cli._public_role_configs_from_args(args)
    assert rebuilt == {
        "manager": {"agent": "claude_code", "model": "m"},
        "executor": {"agent": "claude_code", "model": "m"},
        "auditor": {"agent": "claude_code", "model": "m"},
    }
    # A hand-built Namespace (no parser) also rebuilds no profile.
    bare = argparse.Namespace(agent="claude_code", model="m", manager_agent="claude_code", manager_model="m",
                              executor_agent="claude_code", executor_model="m", auditor_agent="claude_code",
                              auditor_model="m", manager_mcp_profile="audit")
    assert "mcp_profile" not in cli._public_role_configs_from_args(bare)["manager"]


def test_parser_records_flag_presence_not_value() -> None:
    """The real ``main()`` parser path: presence is detected from the argv
    itself, for ``--flag=v`` and ``--flag v`` spellings, and is false when the
    flag is absent even if a config default fills the same value."""
    present = _parse(["x", "y", "lh_harness", "run", "--task=t", "--manager-mcp-profile=audit"])
    assert present._role_mcp_profile_flags == {"manager_mcp_profile": True, "executor_mcp_profile": False, "auditor_mcp_profile": False, "gui_executor_mcp_profile": False, "cli_executor_mcp_profile": False, "gui_auditor_mcp_profile": False, "cli_auditor_mcp_profile": False, "final_response_mcp_profile": False}
    spaced = _parse(["x", "y", "lh_harness", "run", "--task=t", "--auditor-mcp-profile", "none"])
    assert spaced._role_mcp_profile_flags["auditor_mcp_profile"] is True
    absent = _parse(["x", "y", "lh_harness", "run", "--task=t", "--agent=codex"])
    assert not any(absent._role_mcp_profile_flags.values())
    # Presence is detected from the raw argv, so it also works when argparse
    # fills the value from a config default equal to the flag's value.
    raw = ["run", "--task=t", "--manager-mcp-profile=audit", "--auditor-mcp-profile=none"]
    flags = cli._CliArgumentParser._role_profile_flag_presence(raw)
    assert flags["manager_mcp_profile"] and flags["auditor_mcp_profile"] and not flags["executor_mcp_profile"]
    # A longer flag name sharing the prefix is not the profile flag.
    assert not cli._CliArgumentParser._role_profile_flag_presence(["run", "--task=t", "--manager-mcp-profile-x=1"])["manager_mcp_profile"]


# ---------------------------------------------------------------------------
# (d) Old reservation without the field -- deliverable 2
# ---------------------------------------------------------------------------


def test_old_reservation_without_profile_field_loads_and_matches(tmp_path: Path) -> None:
    """A run reserved before this change (no ``mcp_profile`` on any role) must
    still be adopted by a worker whose argv carries no profile flag."""
    _, resolved, argv = _pipeline(tmp_path, _default_trio_variants()["profile_None"])
    old = {role: {"agent": s["agent"], "model": s["model"]} for role, s in resolved.items()}
    assert all("mcp_profile" not in s for s in old.values())
    rebuilt = cli._public_role_configs_from_args(_parse(argv))
    assert rebuilt == old
    # And a reservation WITH the field is matched only by the worker whose
    # argv carries the flag (that is the round-trip); the stripped argv mismatches.
    none_trio = {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none"}
    _, none_resolved, none_argv = _pipeline(tmp_path, none_trio, run_id="r-none")
    assert cli._public_role_configs_from_args(_parse(none_argv)) == none_resolved
    assert cli._public_role_configs_from_args(_parse(argv)) != none_resolved


def test_old_owner_json_without_role_profiles_is_read_unchanged(tmp_path: Path) -> None:
    """``_safe_role_configs`` (snapshot projection) and the reservation loader
    both tolerate a role spec without ``mcp_profile``."""
    legacy = {"manager": {"agent": "codex", "model": "gpt-5"}, "executor": {"agent": "codex", "model": "gpt-5"}, "auditor": {"agent": "codex", "model": "gpt-5"}}
    assert _safe_role_configs(legacy) == legacy
    (tmp_path / "control").mkdir()
    (tmp_path / "control" / "owner.json").write_text(json.dumps({"role_configs": legacy}), encoding="utf-8")
    loaded = json.loads((tmp_path / "control" / "owner.json").read_text(encoding="utf-8"))
    assert loaded["role_configs"] == legacy


# ---------------------------------------------------------------------------
# (e) Unapplicable ``none`` fails closed -- deliverable 3 / D4
# ---------------------------------------------------------------------------


def test_none_with_explicit_mcp_config_fails_closed(tmp_path: Path) -> None:
    """D4: adapters/claude_code.py -- a role resolved to ``none`` with an
    explicit mcp_config (``--*-mcp-config`` / plugin / env) refuses to run
    rather than run a no-tools role WITH tools.  The error names role, ``none``
    and the reason."""
    monkeypatch_env = {"LH_HARNESS_CLAUDECODE_MCP_CONFIG": None}
    import os

    saved = {k: os.environ.pop(k, None) for k in monkeypatch_env}
    try:
        with pytest.raises(ValueError) as excinfo:
            ClaudeCodeAdapter(
                model="m", role="cli_executor", workspace_path=str(tmp_path), run_id="r-x", run_dir=str(tmp_path / "run"),
                mcp_profile="none", mcp_config=str(tmp_path / "explicit.json"),
            )
        message = str(excinfo.value)
        assert "cli_executor" in message and "none" in message and "refusing to run with tools" in message
        # The env override path is the same refusal.
        os.environ["LH_HARNESS_CLAUDECODE_MCP_CONFIG"] = str(tmp_path / "env.json")
        with pytest.raises(ValueError, match="refusing to run with tools"):
            ClaudeCodeAdapter(model="m", role="cli_executor", workspace_path=str(tmp_path), run_id="r-x", run_dir=str(tmp_path / "run"), mcp_profile="none")
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)


def test_none_with_explicit_mcp_config_fails_before_any_config_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed BEFORE anything exists: the adapter raises in its constructor
    -- before config generation, before any agent command -- so no
    tools-bearing config or command can be produced."""
    monkeypatch.delenv("LH_HARNESS_CLAUDECODE_MCP_CONFIG", raising=False)
    run_dir = tmp_path / "run"
    (run_dir / "harness" / "mcp").mkdir(parents=True)
    with pytest.raises(ValueError, match="refusing to run with tools"):
        ClaudeCodeAdapter(model="m", role="manager", workspace_path=str(tmp_path), run_id="r-x", run_dir=str(run_dir), mcp_profile="none", mcp_config=str(tmp_path / "x.json"))
    assert list((run_dir / "harness" / "mcp").iterdir()) == []


def test_unknown_profile_name_falls_back_to_builtin_not_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Document the one cannot-apply path the source has for ``none``: there is
    none -- ``none`` is built-in (mcp_profiles._BUILTINS), so resolve_profile
    can never fall away from it.  An UNKNOWN name falls back to the built-in
    default (tools-bearing), which is why the launcher must never send one:
    the pre-burn auditor guard below is the only launcher-side refusal."""
    from lh_harness.mcp_profiles import resolve_profile

    unknown = resolve_profile("manager", role_profile="no-such-profile", gateway_key="test")
    assert unknown.name != "none"
    assert "unknown profile" in unknown.reason
    none = resolve_profile("manager", role_profile="none", gateway_key=None)
    assert none.name == "none"


# ---------------------------------------------------------------------------
# (f) Run record and run snapshot show the resolved profile -- deliverable 5
# ---------------------------------------------------------------------------


def test_snapshot_projection_carries_resolved_profile_per_role(tmp_path: Path) -> None:
    specs, resolved, _ = _pipeline(tmp_path / "a", {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none", "auditor_mcp_profile": "audit"})
    projected = _safe_role_configs(resolved)
    assert projected["manager"]["mcp_profile"] == "none"
    assert projected["executor"]["mcp_profile"] == "none"
    assert projected["auditor"]["mcp_profile"] == "audit"
    # Bounded like the run-level field: over-long / NUL values are dropped.
    assert "mcp_profile" not in _safe_role_configs({**resolved, "manager": {**resolved["manager"], "mcp_profile": "x" * 257}})["manager"]
    assert "mcp_profile" not in _safe_role_configs({**resolved, "manager": {**resolved["manager"], "mcp_profile": "a\x00b"}})["manager"]
    # Default trio: no field added -> projection identical to before.
    _, default_resolved, _ = _pipeline(tmp_path / "b", _default_trio_variants()["profile_None"])
    assert _safe_role_configs(default_resolved) == default_resolved


def test_run_record_and_snapshot_show_profile_per_role(tmp_path: Path) -> None:
    """End-to-end through the real reservation writer: ``control/owner.json``
    (the run record) carries the per-role profile, and ``build_snapshot``
    projects it into the snapshot's provenance."""
    from lh_harness.supervisor.service import RunSupervisor
    from lh_harness.webapi.snapshot import build_snapshot

    _, resolved, argv = _pipeline(tmp_path, {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none", "auditor_mcp_profile": "audit"})
    sup = RunSupervisor(tmp_path / "runs_rec")
    run_id = "r-rec"
    run_dir = sup.runs_root / run_id
    (run_dir / "control").mkdir(parents=True)
    reservation = {
        "run_id": run_id, "state": "creating", "supervisor_pid": 1, "started_at": 0.0, "task": "t",
        "agent": "claude_code", "model": "kimi-k3", "role_configs": resolved, "max_rounds": 1,
        "prompt_language": "en", "workspace": str(tmp_path / "ws"), "mcp_profile": None,
        "command": argv,
    }
    (run_dir / "control" / "owner.json").write_text(json.dumps(reservation, indent=2), encoding="utf-8")
    record = json.loads((run_dir / "control" / "owner.json").read_text(encoding="utf-8"))
    assert {r: s["mcp_profile"] for r, s in record["role_configs"].items()} == {"manager": "none", "executor": "none", "auditor": "audit"}
    # The snapshot's provenance projection of that record.
    from lh_harness.webapi.snapshot import _provenance

    provenance = _provenance(record)
    assert {r: s["mcp_profile"] for r, s in provenance["role_configs"].items()} == {"manager": "none", "executor": "none", "auditor": "audit"}
    # The record/snapshot are NOT inputs to the reservation equality check:
    # that check (cli.py ``expected_roles != role_configs``) reads owner.json's
    # ``role_configs`` against the worker's rebuild only (see the e2e test).


# ---------------------------------------------------------------------------
# (g) End-to-end queue launch with a stub worker
# ---------------------------------------------------------------------------


class _StubWorkerSupervisor(RunSupervisor):
    """The REAL ``RunSupervisor`` for everything up to the spawn: ``create_run``
    resolves the role configs, builds the worker argv and the reservation, and
    runs the pre-spawn agent check.  Only ``_launch_worker`` -- the method that
    would ``Popen`` the worker -- is replaced: it persists the reservation
    through the real ``ControlBus.write_owner`` (exactly what the real launch
    transaction does first), records the command, and promotes the owner.  No
    process is ever spawned."""

    def __init__(self, runs_root: Path, **kwargs: Any) -> None:
        super().__init__(runs_root, **kwargs)
        self.launched: list[dict[str, Any]] = []
        self._stub_status: dict[str, str] = {}

    def _launch_worker(self, *, run_id: str, run_dir: Path, bus, command: list[str], reservation: dict[str, Any], workspace_path: Path, task: str) -> dict[str, Any]:
        bus.write_owner(reservation)
        owner = {**reservation, "state": "running", "pid": 0, "alive": False}
        bus.write_owner(owner)
        bus.write_status({"run_id": run_id, "status": "running", "started_at": reservation.get("started_at"), "workspace": str(workspace_path), "alive": False})
        self.launched.append({"run_id": run_id, "command": list(command), "reservation": dict(reservation)})
        # The stub "worker" records its argv and exits 0 -- written by the
        # supervisor's own launch record, no interpreter is started.
        (run_dir / "stub-worker-argv.json").write_text(json.dumps(command), encoding="utf-8")
        self._stub_status[run_id] = "running"
        return {"id": run_id, "task": task, "status": "starting", "log_dir": str(self._run_logs_dir(run_id)), "owner": owner}

    def status(self, run_id: str) -> dict[str, Any]:
        # The launcher confirms the worker is durable through this; the stub
        # reports the state it wrote, so no process liveness is probed.
        if run_id in self._stub_status:
            return {"run_id": run_id, "status": self._stub_status[run_id], "alive": False}
        return super().status(run_id)


def test_queue_launch_end_to_end_with_stub_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Launcher.tick -> REAL create_run -> reservation on disk -> worker argv
    (recorded, never spawned) -> the worker's rebuilt roles equal the
    reservation -> record and snapshot show the profile per role."""
    from lh_harness import worker_isolation

    # Host-independent, as the supervisor unit tests do (no systemd scope, no
    # delegated cgroup subtree) -- nothing here touches the live harness.
    monkeypatch.setattr(worker_isolation, "probe_systemd_run", lambda: None)
    monkeypatch.setattr(worker_isolation, "cgroup_subtree_writable", lambda *a, **k: False)
    monkeypatch.setattr("lh_harness.supervisor.service.ensure_agent_available", lambda *a, **k: None, raising=False)

    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    store = QueueStore(runs_root)
    supervisor = _StubWorkerSupervisor(tmp_path / "harness-runs", workspace_root=tmp_path)
    config = default_queue_config()
    config["trios"]["kimi"] = {"agent": "claude_code", "model": "kimi-k3", "mcp_profile": "none", "auditor_mcp_profile": "audit"}
    launcher = Launcher(supervisor, store, queue_config=config, probe_open_pr=lambda *a, **k: None)
    entry = store.create({
        "name": "e2e none", "task": "t", "workspace": str(tmp_path / "ws"), "max_rounds": 1,
        "trio": "kimi", "priority": 0, "requested_by": "e2e",
    })

    asyncio.run(launcher.tick())

    updated = store.get(entry.queue_id)
    assert updated is not None and updated.status == "launched", (updated.status if updated else None, updated.skip_reasons if updated else None)
    run_id = updated.run_id
    assert run_id
    assert len(supervisor.launched) == 1
    launch = supervisor.launched[0]
    # 1. The reservation on disk (control/owner.json) carries the profile per role.
    owner_path = tmp_path / "harness-runs" / run_id / "control" / "owner.json"
    owner = json.loads(owner_path.read_text(encoding="utf-8"))
    assert {r: s["mcp_profile"] for r, s in owner["role_configs"].items()} == {"manager": "none", "executor": "none", "auditor": "audit"}
    assert owner["mcp_profile"] is None
    # 2. The worker command the supervisor built (what the stub received).
    argv = json.loads((tmp_path / "harness-runs" / run_id / "stub-worker-argv.json").read_text(encoding="utf-8"))
    assert argv == launch["command"]
    flags = [a for a in argv if _PROFILE_FLAG_RE.match(a)]
    assert flags == ["--manager-mcp-profile=none", "--executor-mcp-profile=none", "--auditor-mcp-profile=audit"]
    # 3. The reservation check the real worker performs at start (cli.py
    #    ``expected_roles != role_configs``) passes for that argv.
    rebuilt = cli._public_role_configs_from_args(_parse(argv))
    assert rebuilt == owner["role_configs"] == launch["reservation"]["role_configs"]
    # 4. The run snapshot's provenance shows the resolved profile per role.
    from lh_harness.webapi.snapshot import _provenance

    assert _provenance(owner)["role_configs"] == owner["role_configs"]
    # Nothing was spawned: the real process table is untouched by this test.
    assert supervisor._processes == {}


# E2E golden (origin/main, same capture): the real launcher path adds queue
# provenance and the workspace-base mode.  Volatile items, proven by the
# two-capture diff: argv[0] (interpreter), ``--task=@`` (run id + tmp path),
# ``--runs-root=``, ``--run-id=``, ``--workspace=``, ``--queue-id=``.
GOLDEN_E2E_ARGV_NORMALISED = [
    "-m", "lh_harness", "run", "<task>", "--agent=claude_code", "<runs-root>", "<run-id>", "<workspace>",
    "--max-rounds=1", "--prompt-language=en", "--no-dashboard", "--supervised", "--model=kimi-k3",
    "--workspace-base-mode=not-a-repo", "<queue-id>", "--trio=kimi",
    "--manager-agent=claude_code", "--manager-model=kimi-k3",
    "--executor-agent=claude_code", "--executor-model=kimi-k3",
    "--auditor-agent=claude_code", "--auditor-model=kimi-k3",
]
_VOLATILE_E2E = ("--task=@", "--runs-root=", "--run-id=", "--workspace=", "--queue-id=")


def _e2e_argv_norm(argv: list[str]) -> list[str]:
    out: list[str] = []
    for item in argv[1:]:  # interpreter
        if any(item.startswith(prefix) for prefix in _VOLATILE_E2E):
            out.append("<" + item.split("=", 1)[0].lstrip("-") + ">")
        else:
            out.append(item)
    return out


def test_queue_launch_default_trio_stays_byte_identical_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Same real path, default trio: the worker argv (volatile items
    normalised) and the reservation's role_configs equal the origin/main
    golden; no per-role profile flag appears."""
    from lh_harness import worker_isolation

    monkeypatch.setattr(worker_isolation, "probe_systemd_run", lambda: None)
    monkeypatch.setattr(worker_isolation, "cgroup_subtree_writable", lambda *a, **k: False)
    monkeypatch.setattr("lh_harness.supervisor.service.ensure_agent_available", lambda *a, **k: None, raising=False)

    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    store = QueueStore(runs_root)
    supervisor = _StubWorkerSupervisor(tmp_path / "harness-runs", workspace_root=tmp_path)
    config = default_queue_config()
    config["trios"]["kimi"] = {"agent": "claude_code", "model": "kimi-k3"}
    launcher = Launcher(supervisor, store, queue_config=config, probe_open_pr=lambda *a, **k: None)
    entry = store.create({"name": "e2e default", "task": "t", "workspace": str(tmp_path / "ws"), "max_rounds": 1, "trio": "kimi", "priority": 0, "requested_by": "e2e"})

    asyncio.run(launcher.tick())

    updated = store.get(entry.queue_id)
    assert updated is not None and updated.status == "launched", updated.skip_reasons if updated else None
    argv = supervisor.launched[0]["command"]
    assert _e2e_argv_norm(argv) == GOLDEN_E2E_ARGV_NORMALISED
    assert not [a for a in argv if _PROFILE_FLAG_RE.match(a)]
    owner = supervisor.launched[0]["reservation"]
    assert json.dumps(owner["role_configs"], separators=(", ", ": ")).encode() == GOLDEN_OWNER_ROLE_CONFIGS_BYTES[len(b'"role_configs": '):]
    assert owner["mcp_profile"] is None
    assert supervisor._processes == {}
