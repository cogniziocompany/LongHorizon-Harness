"""No agent child inherits the harness's own credentials, isolated or not.

On 2026-12-28 an executor printed its environment and found the auditor's
GitHub token in it: the filter ran only when an executor user was configured.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from lh_harness.environment.local import LocalEnvironment

HIDDEN = (
    "LH_HARNESS_WEB_TOKEN",
    "LH_HARNESS_FLEET_KEY",
    "LH_HARNESS_DB_PASSWORD",
    "SEQ_API_KEY",
    "LH_HARNESS_AUDITOR_GITHUB_TOKEN",
    "LH_HARNESS_SETTINGS_KEY",
    "LH_HARNESS_SETTINGS_PROXY_AUTH",
    "LH_HARNESS_CALLER_OVERSEER_SECRET",
    "LH_HARNESS_ASK_KEY",
)
KEPT = ("GH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "LH_HARNESS_MCP_GATEWAY_KEY")


@pytest.fixture()
def names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LH_HARNESS_EXECUTOR_USER", raising=False)
    for name in HIDDEN + KEPT:
        monkeypatch.setenv(name, "value-of-" + name.lower())


def _child_names(tmp_path: Path, **kwargs) -> set[str]:
    result = asyncio.run(LocalEnvironment(str(tmp_path)).exec("env | cut -d= -f1", timeout=20, **kwargs))
    return set(result.stdout.split())


def test_a_child_without_its_own_environment_gets_no_harness_credential(tmp_path: Path, names: None) -> None:
    seen = _child_names(tmp_path)
    assert not seen & set(HIDDEN)
    assert set(KEPT) <= seen, "what the agent works with stays"


def test_the_role_adapter_filters_them_too(tmp_path: Path, names: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """With a per-role gateway key the adapter builds the child environment."""

    from lh_harness.adapters.cli_agent import CommandAgentAdapter
    from lh_harness.types import EpisodeBudget

    monkeypatch.setenv("LH_HARNESS_MCP_GATEWAY_KEY_MANAGER", "another-role")
    handed: dict[str, dict[str, str]] = {}
    real = LocalEnvironment.exec

    async def _exec(self, command, **kwargs):
        if "child_env" in kwargs:
            handed["env"] = dict(kwargs["child_env"])
        return await real(self, "true", timeout=20)

    monkeypatch.setattr(LocalEnvironment, "exec", _exec)
    _exec.__signature__ = __import__("inspect").signature(real)
    adapter = CommandAgentAdapter(command_template="true {prompt_path}", workspace_path=str(tmp_path))
    asyncio.run(adapter.run_episode("x", LocalEnvironment(str(tmp_path)), EpisodeBudget(max_duration_seconds=20)))
    assert handed, "the adapter built the environment"
    assert not set(handed["env"]) & set(HIDDEN)


@pytest.mark.parametrize("shared_key", [True, False])
@pytest.mark.parametrize("role", ["manager", "gui_executor", "cli_executor", "gui_auditor", "cli_auditor", "auditor_format_repair", "final_response"])
@pytest.mark.parametrize("backend", ["codex", "opencode", "deepseek"])
def test_only_an_auditor_child_keeps_the_auditors_own_token(
    tmp_path: Path, names: None, monkeypatch: pytest.MonkeyPatch, backend: str, role: str, shared_key: bool
) -> None:
    """The real adapter of every backend but Claude's, with a real child process."""

    from lh_harness.adapters.codex import CodexAdapter
    from lh_harness.adapters.deepseek_harness import DeepSeekHarnessAdapter
    from lh_harness.adapters.opencode import OpenCodeAdapter
    from lh_harness.types import EpisodeBudget

    if shared_key:
        monkeypatch.setenv("LH_HARNESS_MCP_GATEWAY_KEY_MANAGER", "another-role")
    adapter = {"codex": CodexAdapter, "opencode": OpenCodeAdapter, "deepseek": DeepSeekHarnessAdapter}[backend](
        workspace_path=str(tmp_path), role=role, prompt_dir=str(tmp_path / "prompts")
    )
    assert adapter.role == role
    seen = tmp_path / "seen"
    adapter.command_template = f"env | cut -d= -f1 > {seen}"
    asyncio.run(adapter.run_episode("x", LocalEnvironment(str(tmp_path)), EpisodeBudget(max_duration_seconds=20)))
    got = set(seen.read_text().split())
    own = {"LH_HARNESS_AUDITOR_GITHUB_TOKEN"}
    assert got & set(HIDDEN) == (own if "auditor" in role else set())
    assert "GH_TOKEN" in got


def test_the_auditors_verifier_finds_its_token_with_another_backend(tmp_path: Path, names: None) -> None:
    import sys

    from lh_harness.adapters.codex import CodexAdapter
    from lh_harness.types import EpisodeBudget

    adapter = CodexAdapter(workspace_path=str(tmp_path), role="cli_auditor", prompt_dir=str(tmp_path / "prompts"))
    seen = tmp_path / "seen"
    code = "from lh_harness.auditor_verify import resolve_auditor_credential as r; import os; print(r(os.environ).present)"
    adapter.command_template = f"{sys.executable} -c '{code}' > {seen}"
    asyncio.run(adapter.run_episode("x", LocalEnvironment(str(tmp_path)), EpisodeBudget(max_duration_seconds=30)))
    assert seen.read_text().strip() == "True"
