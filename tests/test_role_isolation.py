"""Per-role gateway keys and executor-user isolation: unit tests (any platform).

Every key below is a synthetic placeholder assembled at runtime; none is a
real credential.  The Linux-only, root-only proof that an executor-user shell
cannot read the auditor's secrets lives in ``test_role_isolation_linux.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from lh_harness import role_isolation
from lh_harness.adapters.claude_code import ClaudeCodeAdapter
from lh_harness.adapters.cli_agent import CommandAgentAdapter
from lh_harness.adapters.codex import CodexAdapter
from lh_harness.experience.redact import SECRET_ENV_VAR_NAMES, redact_text
from lh_harness.mcp_profiles import (
    GATEWAY_KEY_ENV,
    _gateway_key,
    foreign_gateway_key_env_names,
    gateway_configured,
    gateway_key_env_name,
    render_mcp_config,
    resolve_profile,
    role_gateway_key_env_names,
    scrub_foreign_gateway_keys,
)
from lh_harness.settings_store import CATALOG_BY_NAME
from lh_harness.types import EpisodeBudget, ExecResult
from lh_harness.utils import process_group

ALL_ROLES = (
    "manager",
    "gui_executor",
    "cli_executor",
    "gui_auditor",
    "cli_auditor",
    "auditor_format_repair",
    "final_response",
)


def _dummy(label: str) -> str:
    # Synthetic, recognisable, and never shaped like a real token.
    return "-".join(("dummy", label, "placeholder", "value"))


SHARED = _dummy("shared")
AUDITOR = _dummy("auditor")
EXECUTOR = _dummy("executor")
MANAGER = _dummy("manager")
CLI_AUDITOR = _dummy("cliauditor")


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(GATEWAY_KEY_ENV) or name.startswith("LH_HARNESS_WEB_DEFAULT"):
            monkeypatch.delenv(name, raising=False)
    for name in (
        "LH_HARNESS_MCP_GATEWAY_URL",
        "LH_HARNESS_MCP_GATEWAY_HEADERS_JSON",
        "LH_HARNESS_CLAUDECODE_MCP_CONFIG",
        "LH_HARNESS_CODEX_MCP_CONFIG",
        role_isolation.EXECUTOR_USER_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(role_isolation, "_ACTIVE", None)


@pytest.fixture
def role_keys(clean_env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(GATEWAY_KEY_ENV, SHARED)
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_AUDITOR", AUDITOR)
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_EXECUTOR", EXECUTOR)
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_MANAGER", MANAGER)


# ---------------------------------------------------------------------------
# Key routing
# ---------------------------------------------------------------------------


def test_role_key_names_most_specific_first() -> None:
    assert role_gateway_key_env_names("cli_auditor") == (
        f"{GATEWAY_KEY_ENV}_CLI_AUDITOR",
        f"{GATEWAY_KEY_ENV}_AUDITOR",
    )
    assert role_gateway_key_env_names("auditor_format_repair")[-1] == f"{GATEWAY_KEY_ENV}_AUDITOR"
    assert role_gateway_key_env_names("gui_executor")[-1] == f"{GATEWAY_KEY_ENV}_EXECUTOR"
    assert role_gateway_key_env_names("final_response")[-1] == f"{GATEWAY_KEY_ENV}_MANAGER"
    assert role_gateway_key_env_names("manager") == (f"{GATEWAY_KEY_ENV}_MANAGER",)
    assert role_gateway_key_env_names(None) == ()


def test_shared_key_only_is_unchanged_default(clean_env, monkeypatch) -> None:
    monkeypatch.setenv(GATEWAY_KEY_ENV, SHARED)
    for role in ALL_ROLES:
        assert _gateway_key(role) == SHARED
        assert gateway_key_env_name(role) == GATEWAY_KEY_ENV
    assert _gateway_key() == SHARED


def test_role_key_overrides_shared_for_that_role_only(role_keys) -> None:
    assert _gateway_key("cli_auditor") == AUDITOR
    assert _gateway_key("gui_auditor") == AUDITOR
    assert _gateway_key("auditor_format_repair") == AUDITOR
    assert _gateway_key("cli_executor") == EXECUTOR
    assert _gateway_key("manager") == MANAGER
    assert _gateway_key() == SHARED


def test_internal_role_key_beats_public_role_key(role_keys, monkeypatch) -> None:
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_CLI_AUDITOR", CLI_AUDITOR)
    assert _gateway_key("cli_auditor") == CLI_AUDITOR
    assert _gateway_key("gui_auditor") == AUDITOR


def test_role_key_alone_configures_gateway_for_that_role(clean_env, monkeypatch) -> None:
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_AUDITOR", AUDITOR)
    assert gateway_configured("cli_auditor")
    assert not gateway_configured("cli_executor")
    assert not gateway_configured()


@pytest.mark.parametrize("role", ALL_ROLES)
def test_rendered_config_carries_only_the_roles_own_key(role_keys, tmp_path: Path, role: str) -> None:
    profile = resolve_profile(role, run_profile="default" if "auditor" not in role else "audit")
    path = render_mcp_config(profile, run_id="r1", role=role, run_dir=tmp_path, session_id="s")
    assert path is not None
    text = path.read_text(encoding="utf-8")
    own = _gateway_key(role)
    assert f"Bearer {own}" in text
    for other in {SHARED, AUDITOR, EXECUTOR, MANAGER} - {own}:
        assert other not in text, f"{role} config leaks another role's key"


def test_auditor_key_never_in_any_other_roles_config(role_keys, tmp_path: Path) -> None:
    for role in ALL_ROLES:
        if "auditor" in role:
            continue
        profile = resolve_profile(role, run_profile="default")
        path = render_mcp_config(profile, run_id="r1", role=role, run_dir=tmp_path, session_id="s")
        assert AUDITOR not in path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Environment scrubbing
# ---------------------------------------------------------------------------


def _env_with_all_keys() -> dict[str, str]:
    return {
        "PATH": "/usr/bin",
        GATEWAY_KEY_ENV: SHARED,
        f"{GATEWAY_KEY_ENV}_AUDITOR": AUDITOR,
        f"{GATEWAY_KEY_ENV}_CLI_AUDITOR": CLI_AUDITOR,
        f"{GATEWAY_KEY_ENV}_EXECUTOR": EXECUTOR,
        f"{GATEWAY_KEY_ENV}_MANAGER": MANAGER,
    }


@pytest.mark.parametrize("role", ALL_ROLES)
def test_scrub_keeps_only_own_role_keys(role: str) -> None:
    env = scrub_foreign_gateway_keys(_env_with_all_keys(), role)
    own = set(role_gateway_key_env_names(role))
    for name in env:
        if name.startswith(GATEWAY_KEY_ENV + "_"):
            assert name in own, f"{role} child env keeps {name}"
    assert env[GATEWAY_KEY_ENV] == SHARED
    assert env["PATH"] == "/usr/bin"


def test_executor_never_sees_any_auditor_key() -> None:
    for role in ("cli_executor", "gui_executor"):
        env = scrub_foreign_gateway_keys(_env_with_all_keys(), role)
        assert AUDITOR not in env.values()
        assert CLI_AUDITOR not in env.values()


def test_scrub_without_role_drops_every_role_key() -> None:
    env = scrub_foreign_gateway_keys(_env_with_all_keys(), None)
    assert sorted(k for k in env if k.startswith(GATEWAY_KEY_ENV)) == [GATEWAY_KEY_ENV]


def test_executor_child_env_drops_harness_credentials() -> None:
    source = {
        **_env_with_all_keys(),
        "LH_HARNESS_WEB_TOKEN": _dummy("web"),
        "LH_HARNESS_CALLER_OVERSEER_SECRET": _dummy("caller"),
        "LH_HARNESS_AUDITOR_GITHUB_TOKEN": _dummy("auditor-gh"),
        "LH_HARNESS_FLEET_KEY": _dummy("fleet"),
        "LH_HARNESS_SETTINGS_KEY": _dummy("settings"),
        "GH_TOKEN": _dummy("executor-gh"),
        "ANTHROPIC_API_KEY": _dummy("model"),
        "HOME": "/root",
        "TMPDIR": "/harness/scratch",
        # The claude CLI's root-check bypass (easybutt0n-17): a harness whose
        # own environment still carries it must not pass it to any child.
        "IS_SANDBOX": "1",
    }
    env = role_isolation.executor_child_env(
        "cli_executor", source, home="/home/exec", user="exec", tmp_dir="/home/exec/t"
    )
    for name in (
        "LH_HARNESS_WEB_TOKEN",
        "LH_HARNESS_CALLER_OVERSEER_SECRET",
        "LH_HARNESS_AUDITOR_GITHUB_TOKEN",
        "LH_HARNESS_FLEET_KEY",
        "LH_HARNESS_SETTINGS_KEY",
        f"{GATEWAY_KEY_ENV}_AUDITOR",
        f"{GATEWAY_KEY_ENV}_CLI_AUDITOR",
        f"{GATEWAY_KEY_ENV}_MANAGER",
        "IS_SANDBOX",
    ):
        assert name not in env
    # What the executor legitimately uses stays.
    assert env["GH_TOKEN"] == source["GH_TOKEN"]
    assert env["ANTHROPIC_API_KEY"] == source["ANTHROPIC_API_KEY"]
    assert env[f"{GATEWAY_KEY_ENV}_EXECUTOR"] == EXECUTOR
    assert env["HOME"] == "/home/exec"
    assert env["USER"] == env["LOGNAME"] == "exec"
    assert env["TMPDIR"] == env["TMP"] == env["TEMP"] == "/home/exec/t"


class _RecordingEnv:
    """An Environment whose exec records its keyword arguments."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def exec(self, command, timeout=30, tee_path=None, no_output_stall_seconds=None,
                   child_env=None, run_as=None):
        self.calls.append((command, {"child_env": child_env, "run_as": run_as}))
        return ExecResult(stdout="", stderr="", exit_code=0, duration_ms=1)

    async def upload(self, local_path, remote_path):
        Path(remote_path).parent.mkdir(parents=True, exist_ok=True)
        Path(remote_path).write_bytes(Path(local_path).read_bytes())

    @property
    def staging_dir(self):
        return Path(os.environ.get("LH_TEST_STAGING", "."))


def _run_adapter_episode(tmp_path: Path, role: str) -> dict:
    adapter = CommandAgentAdapter(
        command_template="true < {prompt_path}",
        prompt_dir=str(tmp_path / "prompts"),
        workspace_path=str(tmp_path),
    )
    adapter.role = role
    env = _RecordingEnv()
    os.environ["LH_TEST_STAGING"] = str(tmp_path / "staging")
    try:
        asyncio.run(adapter.run_episode("hi", env, EpisodeBudget(max_duration_seconds=5)))
    finally:
        os.environ.pop("LH_TEST_STAGING", None)
    return env.calls[-1][1]


def test_episode_child_env_unchanged_without_role_keys(clean_env, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(GATEWAY_KEY_ENV, SHARED)
    kwargs = _run_adapter_episode(tmp_path, "cli_executor")
    # Default behaviour (no executor user configured): no explicit child env,
    # the environment copies os.environ, and the process runs as the harness
    # user.  The non-root user is opt-in through EXECUTOR_USER_ENV -- #272's
    # opt-in semantics are unchanged (easybutt0n-17 only widens WHO gets the
    # user once it is active; see the three-role cases below).
    assert kwargs["child_env"] is None
    assert kwargs["run_as"] is None
    assert role_isolation.current() is None


@pytest.mark.parametrize("role", ["cli_executor", "gui_executor", "manager", "final_response"])
def test_episode_child_env_drops_other_roles_keys(role_keys, tmp_path, role) -> None:
    kwargs = _run_adapter_episode(tmp_path, role)
    child_env = kwargs["child_env"]
    assert child_env is not None
    assert f"{GATEWAY_KEY_ENV}_AUDITOR" not in child_env
    assert AUDITOR not in child_env.values()
    assert child_env[GATEWAY_KEY_ENV] == SHARED


def test_codex_references_the_roles_own_key_variable(role_keys, monkeypatch, tmp_path) -> None:
    import lh_harness.adapters.codex as codex_module

    monkeypatch.setattr(codex_module, "resolve_codex_binary", lambda: "codex")
    executor = CodexAdapter(model=None, gateway_mcp_servers=("graphify",), role="cli_executor")
    auditor = CodexAdapter(model=None, gateway_mcp_servers=("graphify",), role="cli_auditor")
    legacy = CodexAdapter(model=None, gateway_mcp_servers=("graphify",))
    assert f'bearer_token_env_var = "{GATEWAY_KEY_ENV}_EXECUTOR"' in executor.command_template
    assert f"{GATEWAY_KEY_ENV}_AUDITOR" not in executor.command_template
    assert f'bearer_token_env_var = "{GATEWAY_KEY_ENV}_AUDITOR"' in auditor.command_template
    assert f'bearer_token_env_var = "{GATEWAY_KEY_ENV}"' in legacy.command_template
    for adapter in (executor, auditor, legacy):
        for value in (SHARED, AUDITOR, EXECUTOR, MANAGER):
            assert value not in adapter.command_template


def test_claude_role_configs_hold_only_their_own_key(role_keys, tmp_path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    for role in ("cli_executor", "cli_auditor"):
        ClaudeCodeAdapter(role=role, run_id="r1", run_dir=str(run_dir))
    executor_cfg = (run_dir / "harness" / "mcp" / "cli_executor.mcp.json").read_text(encoding="utf-8")
    auditor_cfg = (run_dir / "harness" / "mcp" / "cli_auditor.mcp.json").read_text(encoding="utf-8")
    assert AUDITOR not in executor_cfg and EXECUTOR in executor_cfg
    assert EXECUTOR not in auditor_cfg and AUDITOR in auditor_cfg


# ---------------------------------------------------------------------------
# Redaction and settings
# ---------------------------------------------------------------------------


def test_role_key_names_are_redacted() -> None:
    for suffix in ("AUDITOR", "EXECUTOR", "MANAGER", "CLI_AUDITOR", "GUI_EXECUTOR"):
        name = f"{GATEWAY_KEY_ENV}_{suffix}"
        assert name in SECRET_ENV_VAR_NAMES
        value = _dummy(suffix.lower())
        assert value not in redact_text(f"{name}={value}")


def test_settings_catalog_lists_the_new_settings() -> None:
    for suffix in ("AUDITOR", "EXECUTOR", "MANAGER"):
        spec = CATALOG_BY_NAME[f"{GATEWAY_KEY_ENV}_{suffix}"]
        assert spec.secret and spec.kind == "credential"
    assert not CATALOG_BY_NAME[role_isolation.EXECUTOR_USER_ENV].secret


# ---------------------------------------------------------------------------
# Executor-user isolation: configuration surface
# ---------------------------------------------------------------------------


def test_writer_roles() -> None:
    assert role_isolation.is_workspace_writer_role("cli_executor")
    assert role_isolation.is_workspace_writer_role("gui_executor")
    # Unknown roles are writers: the safe direction.
    assert role_isolation.is_workspace_writer_role("some_new_role")
    for role in ("manager", "final_response", "gui_auditor", "cli_auditor", "auditor_format_repair"):
        assert not role_isolation.is_workspace_writer_role(role)
        # easybutt0n-17: read-only is the TOOL/permission axis only.  With an
        # executor user active, these roles run as that (non-root) user as
        # well -- see test_active_isolation_routes_roles and the three-role
        # cases below.
        assert role in role_isolation.READ_ONLY_ROLES
    assert not role_isolation.is_workspace_writer_role(None)


def test_unset_executor_user_is_inactive(clean_env) -> None:
    assert role_isolation.configured_executor_user() is None
    assert role_isolation.current() is None
    assert role_isolation.activate(run_id="r", workspace=".", private_paths=()) is None


def test_current_fails_closed_when_set_but_not_activated(clean_env, monkeypatch) -> None:
    monkeypatch.setenv(role_isolation.EXECUTOR_USER_ENV, "someone")
    with pytest.raises(role_isolation.ExecutorIsolationError, match="not activated"):
        role_isolation.current()


def test_activate_refuses_non_linux(clean_env, monkeypatch) -> None:
    monkeypatch.setenv(role_isolation.EXECUTOR_USER_ENV, "someone")
    monkeypatch.setattr(role_isolation.sys, "platform", "win32")
    with pytest.raises(role_isolation.ExecutorIsolationError, match="Linux only"):
        role_isolation.activate(run_id="r", workspace=".", private_paths=())


def test_episode_refuses_to_run_when_set_but_not_activated(clean_env, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(role_isolation.EXECUTOR_USER_ENV, "someone")
    with pytest.raises(role_isolation.ExecutorIsolationError):
        _run_adapter_episode(tmp_path, "cli_executor")


def test_git_safe_directory_appends_after_existing_entries() -> None:
    base = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "a", "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "b", "GIT_CONFIG_VALUE_1": "", "SSH_AUTH_SOCK": None}
    out = role_isolation.git_safe_directory_overrides(base, ["/ws"])
    assert out["GIT_CONFIG_COUNT"] == "3"
    assert out["GIT_CONFIG_KEY_2"] == "safe.directory"
    assert out["GIT_CONFIG_VALUE_2"] == "/ws"
    assert out["SSH_AUTH_SOCK"] is None
    assert base["GIT_CONFIG_COUNT"] == "2"


class _FakeIsolation:
    """Stands in for an activated isolation in adapter-construction tests."""

    def __init__(self, tmp_path: Path) -> None:
        self.workspace = tmp_path / "ws"
        self.executor_run_dir = tmp_path / "exec-home" / "run"
        self.identity = role_isolation.ExecutorIdentity("exec", 4242, 4242, (), str(tmp_path / "exec-home"))
        self.writes: list[tuple[str, bytes]] = []
        self.removed: list[str] = []
        self.mdirs: list[str] = []
        self.sweeps = 0
        self.prepared = 0
        self.read_only_prepared = 0

    def executor_path(self, *parts: str) -> str:
        return str(self.executor_run_dir.joinpath(*parts))

    def write_as_executor(self, path: str, data: bytes, *, mode: int = 0o600) -> None:
        self.writes.append((path, data))

    def mkdir_as_executor(self, path: str) -> None:
        self.mdirs.append(path)

    def remove_executor_file(self, path: str) -> None:
        self.removed.append(path)

    def child_env(self, role, source=None):
        return role_isolation.executor_child_env(
            role, os.environ, home=self.identity.home, user="exec", tmp_dir=self.executor_path("tmp")
        )

    def sweep(self) -> int:
        self.sweeps += 1
        return 0

    def prepare_executor_episode(self) -> None:
        self.prepared += 1

    def prepare_read_only_episode(self) -> None:
        self.read_only_prepared += 1


def test_active_isolation_routes_roles(role_keys, monkeypatch, tmp_path) -> None:
    fake = _FakeIsolation(tmp_path)
    monkeypatch.setattr(role_isolation, "_ACTIVE", fake)
    monkeypatch.setenv("LH_HARNESS_WEB_TOKEN", _dummy("web"))

    executor_kwargs = _run_adapter_episode(tmp_path, "cli_executor")
    assert fake.prepared == 1
    assert executor_kwargs["run_as"] is fake.identity
    child_env = executor_kwargs["child_env"]
    assert "LH_HARNESS_WEB_TOKEN" not in child_env
    assert f"{GATEWAY_KEY_ENV}_AUDITOR" not in child_env
    assert child_env["HOME"] == fake.identity.home
    # The executor's prompt is written by the executor user into its own dir.
    assert fake.writes and fake.writes[-1][0].startswith(str(fake.executor_run_dir))
    # A writer keeps its per-episode files.
    assert fake.removed == []

    # easybutt0n-17: the auditor runs as the non-root executor user too, so
    # its claude CLI accepts --dangerously-skip-permissions without
    # IS_SANDBOX.  It is still swept first, and the workspace is NOT handed
    # over (no writer prepare): the auditor audits exactly what the executor
    # wrote.  (Base CommandAgentAdapter: no MCP copy, so only its prompt is
    # per-episode.)
    auditor_kwargs = _run_adapter_episode(tmp_path, "cli_auditor")
    assert fake.read_only_prepared == 1, "the executor user must be swept before an auditor episode"
    assert fake.prepared == 1, "a read-only episode must not chown the workspace"
    assert auditor_kwargs["run_as"] is fake.identity
    assert auditor_kwargs["child_env"] is not None
    assert "LH_HARNESS_WEB_TOKEN" not in auditor_kwargs["child_env"]
    assert fake.writes[-1][0].startswith(str(fake.executor_run_dir))
    assert fake.removed == [fake.writes[-1][0]]


def test_active_isolation_claude_paths(role_keys, monkeypatch, tmp_path) -> None:
    fake = _FakeIsolation(tmp_path)
    monkeypatch.setattr(role_isolation, "_ACTIVE", fake)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    executor = ClaudeCodeAdapter(role="cli_executor", run_id="r1", run_dir=str(run_dir))
    auditor = ClaudeCodeAdapter(role="cli_auditor", run_id="r1", run_dir=str(run_dir))
    # The executor reads a copy in its own directory, never the run directory.
    assert fake.executor_path("mcp", "cli_executor.mcp.json") in executor.command_template
    assert str(run_dir) not in executor.command_template
    asyncio.run(executor.prepare_executor_files(fake))
    path, data = fake.writes[-1]
    assert path == fake.executor_path("mcp", "cli_executor.mcp.json")
    assert EXECUTOR.encode() in data and AUDITOR.encode() not in data
    # easybutt0n-17: the auditor runs as the executor user too, so it reads a
    # copy in that user's directory as well (the run directory is 0700 and
    # private to the harness); it still accepts the executor's workspace.
    assert fake.executor_path("mcp", "cli_auditor.mcp.json") in auditor.command_template
    assert str(run_dir) not in auditor.command_template
    asyncio.run(auditor.prepare_executor_files(fake))
    path, data = fake.writes[-1]
    assert path == fake.executor_path("mcp", "cli_auditor.mcp.json")
    assert AUDITOR.encode() in data and EXECUTOR.encode() not in data
    # The auditor's copy carries the auditor's key, so it is per-episode only.
    assert auditor.executor_episode_files(fake) == [
        fake.executor_path("mcp", "cli_auditor.mcp.json")
    ]
    assert executor.executor_episode_files(fake) == []
    assert "safe.directory" in auditor.command_template
    assert str(fake.workspace) in auditor.command_template


# ---------------------------------------------------------------------------
# easybutt0n-17: EVERY role runs as the non-root user; no IS_SANDBOX anywhere
# ---------------------------------------------------------------------------
# The claude CLI refuses --dangerously-skip-permissions when its process is
# root unless IS_SANDBOX is set.  #272 gave only the executor roles a
# non-root user; the manager and the auditors stayed as the harness user
# (root in practice), which deployments worked around by injecting
# IS_SANDBOX.  These cases prove the fix: with an executor user active, all
# three roles are dispatched as that user and none of their environments
# carries IS_SANDBOX.  "Root" is not emulated here -- the dispatch keys off
# the active isolation alone (``role_isolation.current()``), exactly as it
# does for the executor role on a root harness; the root-only Linux proof
# lives in ``test_role_isolation_linux.py``.

ISOLATED_ROLES = ("cli_executor", "manager", "cli_auditor")


def _run_claude_episode(fake: _FakeIsolation, tmp_path: Path, role: str) -> dict:
    """Drive the real ClaudeCodeAdapter episode path (auditor wrapper included)."""
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    adapter = ClaudeCodeAdapter(role=role, run_id="r1", run_dir=str(run_dir))
    env = _RecordingEnv()
    result = asyncio.run(
        adapter.run_episode("hi", env, EpisodeBudget(max_duration_seconds=5))
    )
    assert result.status == "done", result.error
    return env.calls[-1][1]


@pytest.mark.parametrize("role", ISOLATED_ROLES)
def test_every_role_runs_as_the_non_root_user(role_keys, monkeypatch, tmp_path, role: str) -> None:
    """Executor, manager and auditor are all dispatched as the executor user."""
    fake = _FakeIsolation(tmp_path)
    monkeypatch.setattr(role_isolation, "_ACTIVE", fake)
    kwargs = _run_claude_episode(fake, tmp_path, role)
    assert kwargs["run_as"] is fake.identity, f"{role} must run as the non-root executor user"
    assert kwargs["child_env"] is not None, f"{role} must get an explicit child env (run_as requires it)"
    # The executor user is non-root by construction (activate refuses uid 0).
    assert fake.identity.uid != 0


@pytest.mark.parametrize("role", ISOLATED_ROLES)
def test_no_role_env_carries_is_sandbox(role_keys, monkeypatch, tmp_path, role: str) -> None:
    """None of the three role envs contains IS_SANDBOX, even if the harness's does."""
    fake = _FakeIsolation(tmp_path)
    monkeypatch.setattr(role_isolation, "_ACTIVE", fake)
    # A deployment that still exports the bypass at the harness level: it
    # must never reach the child.  The real CLI never sees it.
    monkeypatch.setenv("IS_SANDBOX", "1")
    assert os.environ["IS_SANDBOX"] == "1"  # the parent really carries it
    kwargs = _run_claude_episode(fake, tmp_path, role)
    child_env = kwargs["child_env"]
    assert child_env is not None
    assert "IS_SANDBOX" not in child_env, f"{role} child env must not carry IS_SANDBOX"
    assert "1" != child_env.get("IS_SANDBOX")


@pytest.mark.parametrize("role", ISOLATED_ROLES)
def test_no_role_env_carries_is_sandbox_without_isolation(clean_env, monkeypatch, tmp_path, role: str) -> None:
    """Opt-in unchanged: without an executor user no role gets ``run_as``.

    (The auditor's from-scratch env never carries IS_SANDBOX either way; the
    executor/manager path inherits the harness environment verbatim, as
    before #272 -- the operator-facing contract for those is "set
    EXECUTOR_USER_ENV", which the two cases above prove.)
    """
    monkeypatch.setenv(GATEWAY_KEY_ENV, SHARED)
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_AUDITOR", AUDITOR)
    monkeypatch.setenv("IS_SANDBOX", "1")
    kwargs = _run_claude_episode(_FakeIsolation(tmp_path), tmp_path, role)
    assert kwargs["run_as"] is None
    if "auditor" in role:
        assert "IS_SANDBOX" not in kwargs["child_env"]


def test_active_isolation_auditor_env_is_usable_by_the_executor_user(role_keys, monkeypatch, tmp_path) -> None:
    """The auditor's from-scratch env points at the executor identity's own files.

    easybutt0n-17 (readability calibration): once the auditor runs as the
    executor user, its ``gh`` config dir must be created BY that user inside
    its own per-run directory (a harness-made ``mkdtemp`` is 0700 root) and
    ``HOME``/``USER``/``LOGNAME`` must name that user -- or the CLI cannot
    start.  The run-dir MCP config is likewise read from a copy in the
    executor's directory, and both per-episode files are removed afterwards.
    """
    from lh_harness.adapters import claude_code as claude_module

    fake = _FakeIsolation(tmp_path)
    monkeypatch.setattr(role_isolation, "_ACTIVE", fake)
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    adapter = ClaudeCodeAdapter(role="cli_auditor", run_id="r1", run_dir=str(run_dir))
    assert fake.executor_path("mcp", "cli_auditor.mcp.json") in adapter.command_template

    captured: dict = {}

    def _fake_build(*, episode_id="", config_dir=None):
        captured["config_dir"] = config_dir
        return {"PATH": "/usr/bin", "GH_CONFIG_DIR": str(config_dir or "")}

    monkeypatch.setattr(claude_module, "build_auditor_subprocess_env", _fake_build)
    env = _RecordingEnv()
    asyncio.run(adapter.run_episode("hi", env, EpisodeBudget(max_duration_seconds=5)))

    # The gh config dir was created as the executor user, inside its run dir.
    assert fake.mdirs and len(fake.mdirs) == 1
    assert fake.mdirs[0] == captured["config_dir"]
    assert fake.mdirs[0].startswith(str(fake.executor_run_dir))
    child_env = env.calls[-1][1]["child_env"]
    assert child_env["HOME"] == fake.identity.home
    assert child_env["USER"] == child_env["LOGNAME"] == fake.identity.name
    assert env.calls[-1][1]["run_as"] is fake.identity
    # Both of the auditor's per-episode files are gone after the episode.
    mcp_copy = fake.executor_path("mcp", "cli_auditor.mcp.json")
    assert mcp_copy in fake.removed
    prompt_writes = [p for p, _ in fake.writes if p.startswith(fake.executor_path("prompts"))]
    assert prompt_writes and prompt_writes[-1] in fake.removed


def test_auditor_wrapper_forwards_run_as_and_requires_it_when_isolated(role_keys, monkeypatch, tmp_path) -> None:
    """``_AuditorEnvWrapper.exec`` forwards ``run_as`` (the gate at cli_agent depends on it).

    ``CommandAgentAdapter.run_episode`` fails closed unless the wrapped
    environment's ``exec`` signature accepts ``run_as``; before easybutt0n-17
    the auditor wrapper's did not, so an auditor could never be dispatched
    as another user.  It now does, passes it through with the scrubbed env,
    and refuses an environment that cannot start a process as another user.
    """
    from lh_harness.adapters.claude_code import AuditorEnvUnsupported, _AuditorEnvWrapper

    fake = _FakeIsolation(tmp_path)
    monkeypatch.setattr(role_isolation, "_ACTIVE", fake)
    # The dispatcher's gate sees run_as on the wrapper.
    from lh_harness.adapters.cli_agent import _env_exec_accepts

    wrapped = _AuditorEnvWrapper(_RecordingEnv(), episode_id="e", isolation=fake)
    assert _env_exec_accepts(wrapped, "run_as")
    assert _env_exec_accepts(wrapped, "child_env")

    calls: list[tuple] = []

    class _Env:
        async def exec(self, command, timeout=30, tee_path=None, child_env=None, run_as=None):
            calls.append((command, child_env, run_as))
            return ExecResult(stdout="", stderr="", exit_code=0, duration_ms=1)

    inner = _Env()
    wrapped = _AuditorEnvWrapper(inner, episode_id="e", isolation=fake)
    asyncio.run(wrapped.exec("true", timeout=5, child_env={"IGNORED": "1"}, run_as=fake.identity))
    assert len(calls) == 1
    _, child_env, run_as = calls[0]
    assert run_as is fake.identity
    # The caller's generic child env is ignored; the from-scratch one is used.
    assert "IGNORED" not in child_env
    assert child_env["HOME"] == fake.identity.home
    assert "GH_CONFIG_DIR" in child_env
    assert fake.mdirs and fake.mdirs[0].startswith(str(fake.executor_run_dir))

    class _NoRunAsEnv:
        async def exec(self, command, timeout=30, tee_path=None, child_env=None):
            return ExecResult(stdout="", stderr="", exit_code=0, duration_ms=1)

    with pytest.raises(AuditorEnvUnsupported, match="run_as"):
        asyncio.run(
            _AuditorEnvWrapper(_NoRunAsEnv(), episode_id="e", isolation=fake).exec(
                "true", timeout=5, run_as=fake.identity
            )
        )


def test_auditor_wrapper_without_isolation_keeps_run_as_none(role_keys, tmp_path) -> None:
    """Without an executor user the auditor wrapper behaves exactly as before."""
    from lh_harness.adapters.claude_code import _AuditorEnvWrapper

    calls: list[tuple] = []

    class _Env:
        async def exec(self, command, timeout=30, tee_path=None, child_env=None, run_as=None):
            calls.append((command, child_env, run_as))
            return ExecResult(stdout="", stderr="", exit_code=0, duration_ms=1)

    wrapped = _AuditorEnvWrapper(_Env(), episode_id="e")
    asyncio.run(wrapped.exec("true", timeout=5))
    assert len(calls) == 1
    assert calls[0][2] is None
    assert "GH_CONFIG_DIR" in calls[0][1]
    # No isolation: HOME is whatever the harness has, not overridden.
    assert calls[0][1].get("HOME") == os.environ.get("HOME")


def test_executor_isolation_refuses_files_outside_its_run_dir(tmp_path) -> None:
    """``mkdir_as_executor``/``remove_executor_file`` are confined like ``write_as_executor``."""
    real = role_isolation.ExecutorIsolation(
        role_isolation.ExecutorIdentity("exec", 4242, 4242, (), str(tmp_path / "home")),
        run_id="r",
        workspace=tmp_path / "ws",
        private_paths=(),
        lock_fd=None,
    )
    outside = str(tmp_path / "outside" / "file")
    with pytest.raises(role_isolation.ExecutorIsolationError, match="executor run directory"):
        real.mkdir_as_executor(outside)
    with pytest.raises(role_isolation.ExecutorIsolationError, match="executor run directory"):
        real.remove_executor_file(outside)
    with pytest.raises(role_isolation.ExecutorIsolationError, match="executor run directory"):
        real.write_as_executor(outside, b"x")


def test_exit_sweeps_run_after_tracked_groups(monkeypatch) -> None:
    calls: list[str] = []

    def sweep() -> None:
        calls.append("swept")

    def broken() -> None:
        raise RuntimeError("boom")

    process_group.register_exit_sweep(broken)
    process_group.register_exit_sweep(sweep)
    try:
        process_group.kill_all_tracked()
    finally:
        process_group.unregister_exit_sweep(broken)
        process_group.unregister_exit_sweep(sweep)
    assert calls == ["swept"]


def test_kill_user_processes_refuses_root_and_self() -> None:
    for uid in {0, getattr(os, "geteuid", lambda: 0)()}:
        identity = role_isolation.ExecutorIdentity("x", uid, uid, (), "/")
        with pytest.raises(role_isolation.ExecutorIsolationError):
            role_isolation.kill_user_processes(identity)


def test_settings_json_is_parseable_for_mcp_config(role_keys, tmp_path) -> None:
    profile = resolve_profile("cli_auditor", run_profile="audit")
    path = render_mcp_config(profile, run_id="r", role="cli_auditor", run_dir=tmp_path, session_id="s")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mcpServers"]["cognizioware"]["headers"]["Authorization"] == f"Bearer {AUDITOR}"
    assert foreign_gateway_key_env_names("cli_auditor", _env_with_all_keys()) == (
        f"{GATEWAY_KEY_ENV}_EXECUTOR",
        f"{GATEWAY_KEY_ENV}_MANAGER",
    )
