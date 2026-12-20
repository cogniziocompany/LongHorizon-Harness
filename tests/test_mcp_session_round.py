"""The MCP config an episode launches with carries that episode's round.

``ClaudeCodeAdapter.__init__`` renders ``<run_dir>/harness/mcp/<role>.mcp.json``
before any episode exists, so its ``X-LH-Session`` can only be a placeholder.
The round is known per episode (``run_episode``), and the agent reads the
``--mcp-config`` file at launch, so the real round must be stamped onto every
server header *before* the agent command runs. These tests drive the real
``run_episode`` path and snapshot the header at the moment the agent command
is executed -- the only view the MCP gateway ever sees.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path

import pytest

from lh_harness import model_catalog
from lh_harness.adapters.claude_code import ClaudeCodeAdapter, episode_session_id
from lh_harness.types import EpisodeBudget, ExecResult

RUN_ID = "run-session-round-test"


@pytest.fixture
def fake_gateway_key(monkeypatch: pytest.MonkeyPatch) -> str:
    key = "test-key-do-not-use"
    monkeypatch.setenv("LH_HARNESS_MCP_GATEWAY_KEY", key)
    for name in ("LH_HARNESS_MCP_GATEWAY_URL", "LH_HARNESS_MCP_GATEWAY_HEADERS_JSON"):
        monkeypatch.delenv(name, raising=False)
    return key


class _AgentLaunchSnapshotEnvironment:
    """In-memory Environment that captures the MCP config's X-LH-Session at launch.

    Never runs a CLI. When the agent command (the one carrying --mcp-config)
    is executed, it records the header the config file holds at that instant.
    Accepts ``child_env`` so auditor episodes can drive the same path.
    """

    def __init__(self, tmp_dir: Path) -> None:
        self._tmp_dir = tmp_dir
        self.session_at_launch: str | None = None

    @property
    def staging_dir(self) -> Path:
        return self._tmp_dir

    async def upload(self, local_path: str, remote_path: str) -> None:
        dst = Path(remote_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(Path(local_path).read_bytes())

    async def download(self, remote_path: str, local_path: str) -> None:
        Path(local_path).write_bytes(Path(remote_path).read_bytes())

    async def exec(
        self,
        command: str,
        timeout: int = 30,
        tee_path: str | None = None,
        child_env: dict[str, str] | None = None,
    ) -> ExecResult:
        match = re.search(r"--mcp-config (\S+)", command)
        if match:
            self.session_at_launch = _session_header(Path(match.group(1)))
        return ExecResult(
            stdout='{"type": "final"}\n',
            stderr="",
            exit_code=0,
            duration_ms=1,
            termination_reason="completed",
        )


def _session_header(config_path: Path) -> str:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    servers = data["mcpServers"]
    headers = [server["headers"]["X-LH-Session"] for server in servers.values()]
    assert len(headers) == 1, headers
    return headers[0]


def _adapter(tmp_path: Path, role: str = "cli_executor") -> tuple[ClaudeCodeAdapter, Path]:
    """Build the adapter the way production does and return it with its config path."""
    run_dir = tmp_path / "run_dir"
    run_dir.mkdir()
    (tmp_path / "workspace").mkdir()
    adapter = ClaudeCodeAdapter(
        role=role,
        mcp_profile="default",
        run_id=RUN_ID,
        run_dir=str(run_dir),
        workspace_path=str(tmp_path / "workspace"),
        prompt_dir=str(tmp_path / "prompts"),
    )
    return adapter, run_dir / "harness" / "mcp" / f"{role}.mcp.json"


def _launch(adapter: ClaudeCodeAdapter, tmp_path: Path, round_dir: str | None) -> str | None:
    """Run one episode through ``adapter.run_episode``; return the header at agent launch."""
    env = _AgentLaunchSnapshotEnvironment(tmp_path / "staging")
    live_trajectory_path = (
        None if round_dir is None else str(tmp_path / round_dir / f"{adapter.role}_raw_trajectory.jsonl")
    )
    asyncio.run(
        adapter.run_episode(
            "test prompt",
            env,
            EpisodeBudget(max_duration_seconds=1),
            live_trajectory_path=live_trajectory_path,
        )
    )
    assert env.session_at_launch is not None, "agent command did not load the generated MCP config"
    return env.session_at_launch


def test_round_3_executor_config_carries_round_3(fake_gateway_key, tmp_path: Path) -> None:
    # The construction-time render cannot know the round; the episode must
    # overwrite the placeholder before the agent launches.
    adapter, config_path = _adapter(tmp_path)
    assert _session_header(config_path) == episode_session_id(RUN_ID, "round_unknown", "cli_executor")

    at_launch = _launch(adapter, tmp_path, "round_003")

    expected = episode_session_id(RUN_ID, "round_003", "cli_executor")
    assert expected == "run-session-round-test.round_003.cli_executor"
    assert at_launch == expected
    assert _session_header(config_path) == expected
    assert "round_unknown" not in at_launch
    assert "round_unknown" not in _session_header(config_path)


def test_round_3_executor_header_follows_each_episode(fake_gateway_key, tmp_path: Path) -> None:
    # One adapter, consecutive rounds: every episode's config carries its own
    # round rather than the first episode's or the construction placeholder.
    adapter, config_path = _adapter(tmp_path)

    assert _launch(adapter, tmp_path, "round_003") == episode_session_id(RUN_ID, "round_003", "cli_executor")
    assert _launch(adapter, tmp_path, "round_004") == episode_session_id(RUN_ID, "round_004", "cli_executor")
    assert _session_header(config_path) == episode_session_id(RUN_ID, "round_004", "cli_executor")


def test_no_round_falls_back_to_round_unknown(fake_gateway_key, tmp_path: Path) -> None:
    # No round in the live trajectory path: the round truly does not exist,
    # so the episode keeps the round_unknown placeholder -- nothing else.
    adapter, config_path = _adapter(tmp_path)

    at_launch = _launch(adapter, tmp_path, "episode")

    expected = episode_session_id(RUN_ID, "round_unknown", "cli_executor")
    assert expected == "run-session-round-test.round_unknown.cli_executor"
    assert at_launch == expected
    assert _session_header(config_path) == expected


def test_episode_without_live_path_has_no_round(fake_gateway_key, tmp_path: Path) -> None:
    # live_trajectory_path=None (no round anywhere) behaves like no round.
    adapter, config_path = _adapter(tmp_path)

    at_launch = _launch(adapter, tmp_path, None)

    expected = episode_session_id(RUN_ID, "round_unknown", "cli_executor")
    assert at_launch == expected
    assert _session_header(config_path) == expected


# ---------------------------------------------------------------------------
# LH_HARNESS_SKIP_STARTUP_PROBES: the opt-in switch for the workbench's one
# start-up network request, {ANTHROPIC_BASE_URL}/v1/models in
# model_catalog._discover_litellm_models.  The HTTP layer is stdlib
# ``urllib.request.urlopen``; the fake below replaces exactly that call and
# records every URL it is asked for, so no request ever leaves the process.
# ---------------------------------------------------------------------------

PROXY_URL = "http://proxy.invalid"
PROXY_KEY = "test-provider-key-do-not-use"


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


@pytest.fixture
def fake_proxy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Configure a fake Anthropic-compatible proxy and capture every urlopen URL."""

    monkeypatch.setenv("ANTHROPIC_BASE_URL", PROXY_URL)
    monkeypatch.setenv("ANTHROPIC_API_KEY", PROXY_KEY)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("LH_HARNESS_SKIP_STARTUP_PROBES", raising=False)
    urls: list[str] = []

    def fake_urlopen(request, timeout=None):
        urls.append(request.full_url)
        return _FakeResponse({"data": [{"id": "proxy-model-a"}, {"id": "proxy-model-b"}]})

    monkeypatch.setattr(model_catalog.urllib.request, "urlopen", fake_urlopen)
    return urls


def test_startup_probe_request_occurs_with_switch_off(fake_proxy: list[str]) -> None:
    # Default: the start-up /v1/models request is made and its models are used.
    assert not model_catalog.skip_startup_probes()

    models, discovery = model_catalog._discover_litellm_models(None)

    assert fake_proxy == [f"{PROXY_URL}/v1/models"]
    assert [item["id"] for item in models] == ["proxy-model-a", "proxy-model-b"]
    assert discovery["status"] == "detected"
    assert discovery["source"] == "litellm_models_endpoint"


def test_startup_probe_skipped_when_switch_on(fake_proxy: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    # LH_HARNESS_SKIP_STARTUP_PROBES=1: the HTTP layer receives no /v1/models
    # request at all, and the caller gets the "nothing detected" shape.
    monkeypatch.setenv("LH_HARNESS_SKIP_STARTUP_PROBES", "1")
    assert model_catalog.skip_startup_probes()

    models, discovery = model_catalog._discover_litellm_models(None)

    assert fake_proxy == []
    assert models is None
    assert discovery == {}


def test_startup_probe_claude_fallback_unchanged_when_switch_on(fake_proxy: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    # Through the real caller: with the switch on the workbench falls back to
    # the built-in Claude alias list -- exactly the list it offers when no
    # proxy is configured at all.
    monkeypatch.setenv("LH_HARNESS_SKIP_STARTUP_PROBES", "1")
    with_switch_on, _ = model_catalog._discover_claude_models("claude")
    assert fake_proxy == []
    assert all(item["availability"] != "detected" for item in with_switch_on)

    monkeypatch.setenv("LH_HARNESS_SKIP_STARTUP_PROBES", "0")
    assert not model_catalog.skip_startup_probes()
    with_switch_off, _ = model_catalog._discover_claude_models("claude")
    assert fake_proxy == [f"{PROXY_URL}/v1/models"]
    assert [item["id"] for item in with_switch_off] == ["proxy-model-a", "proxy-model-b"]

    monkeypatch.delenv("ANTHROPIC_BASE_URL")
    no_proxy, _ = model_catalog._discover_claude_models("claude")
    assert len(fake_proxy) == 1  # no proxy: no request, switch irrelevant
    assert with_switch_on == no_proxy


def test_startup_probe_switch_default_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unset, empty and non-truthy values all leave the probe on; only an
    # explicit opt-in value turns it off.
    monkeypatch.delenv("LH_HARNESS_SKIP_STARTUP_PROBES", raising=False)
    assert model_catalog.skip_startup_probes() is False
    for value in ("", "0", "false", "no", "off", "disabled", "yes-please"):
        monkeypatch.setenv("LH_HARNESS_SKIP_STARTUP_PROBES", value)
        assert model_catalog.skip_startup_probes() is False, value
    for value in ("1", "true", "yes", "on", "enabled", " 1 "):
        monkeypatch.setenv("LH_HARNESS_SKIP_STARTUP_PROBES", value)
        assert model_catalog.skip_startup_probes() is True, value


def test_startup_probe_switch_is_in_settings_catalog() -> None:
    # The matching SettingSpec follows the existing opt-in flags: catalogued,
    # non-secret, and applied without a restart.
    from lh_harness.settings_store import CATALOG_BY_NAME, SettingSpec

    spec = CATALOG_BY_NAME["LH_HARNESS_SKIP_STARTUP_PROBES"]
    assert isinstance(spec, SettingSpec)
    assert spec.secret is False
    assert spec.restart is False


def test_startup_probe_switch_via_settings_store(fake_proxy: list[str], tmp_path: Path) -> None:
    # The repo's precedence pattern: apply_startup_settings writes store values
    # into os.environ ("DB over env") before anything reads them, so a flag set
    # in the admin store reaches the gate as the same environment variable.
    pytest.importorskip("cryptography")
    from lh_harness.settings_store import SettingsStore, apply_startup_settings

    key = "test-settings-key-" + "k" * 40
    store = SettingsStore(tmp_path / "settings.db", key)
    store.set("LH_HARNESS_SKIP_STARTUP_PROBES", "1", "test-operator")

    environ = {name: value for name, value in os.environ.items() if name not in ("LH_HARNESS_SKIP_STARTUP_PROBES",)}
    environ.update({"LH_HARNESS_SETTINGS_KEY": key, "LH_HARNESS_SETTINGS_DB": str(tmp_path / "settings.db")})
    apply_startup_settings(environ)
    assert environ["LH_HARNESS_SKIP_STARTUP_PROBES"] == "1"

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setenv("LH_HARNESS_SKIP_STARTUP_PROBES", environ["LH_HARNESS_SKIP_STARTUP_PROBES"])
        assert model_catalog.skip_startup_probes()
        assert model_catalog._discover_litellm_models(None) == (None, {})
        assert fake_proxy == []
    finally:
        monkeypatch.undo()
