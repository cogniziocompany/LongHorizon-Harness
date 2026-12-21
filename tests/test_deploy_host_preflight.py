"""Offline tests for the T2.1 read-only node host preflight.

``scripts/deploy/node/host-preflight.py`` checks the node registry (secret
NAMES, workspace roots, host/CT placement, pinned revisions) WITHOUT touching
any host. These tests are OFFLINE only: every registry and config is a fake
written into ``tmp_path`` and injected by path; no network, no host, no real
``scripts/deploy/nodes.json`` is required (its shape is mirrored by
``_registry()``).

Cases, per the slice contract:

* happy path for two isolated nodes (exit 0);
* REFUSAL (exit 1) when node B names node A's secret NAME;
* REFUSAL (exit 1) when node B names node A's workspace root;
* a missing pinned revision is reported (exit 2, never a refusal);
* the bwrap/namespace/desktop probes are SKIPPED-WHEN-ABSENT and never move
  the exit code (skip idiom follows tests/test_role_isolation_linux.py:
  ``shutil.which`` absent → skip);
* no credential VALUE appears in stdout/stderr even when a fake VALUE is
  injected through the environment and through the registry files (asserted on
  the captured output);
* every refusal and error names the node and the colliding NAME.

Run: ``python3 -m pytest tests/test_deploy_host_preflight.py -q``
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "deploy" / "node" / "host-preflight.py"

# A synthetic credential VALUE. It is injected into the environment and into
# the fake registry/config so the tests can assert it NEVER leaks. It is not a
# real credential.
FAKE_TOKEN_VALUE = "FAKE" + "-token-value-7f3b9c1d2e-NEVER-PRINT"


def _base_node(node_id: str, ct_id: int, pve_host: str) -> dict:
    prefix = node_id.upper()
    return {
        "description": f"test node {node_id}",
        "ctId": ct_id,
        "hostname": f"lh-{node_id}",
        "pveHost": pve_host,
        "githubEnvironment": f"{node_id}-prod",
        "concurrencyGroup": f"deploy-{node_id}",
        "wheelArtifact": f"{node_id}-wheel",
        "overseerUnits": False,
        "secrets": {"apiToken": f"{prefix}_API_TOKEN", "pveSshKey": f"{prefix}_PVE_SSH_KEY"},
        "vars": {
            "webUrl": f"{prefix}_WEB_URL",
            "pveHost": f"{prefix}_PVE_HOST",
            "pveSshUser": f"{prefix}_PVE_SSH_USER",
            "ctId": f"{prefix}_CT_ID",
        },
        "pinned": {
            "harness_sha": "39710f6986d773b6d5a5a5092357f71e52a0d3f3",
            "config_rev": "config.ct111.toml@39710f6",
            "image_template": "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst",
        },
    }


def _registry(*nodes: tuple[str, dict]) -> dict:
    return {
        "_readme": ["test fake registry — NAMES only"],
        "defaultTarget": nodes[0][0] if nodes else "cta",
        "nodes": {node_id: entry for node_id, entry in nodes},
    }


def _write_json(tmp_path: Path, name: str, payload: dict) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _write_config(tmp_path: Path, text: str = "") -> Path:
    path = tmp_path / "config.test.toml"
    path.write_text(text or "[run]\nruns_root = \"/var/lib/lh-harness/runs\"\n",
                    encoding="utf-8")
    return path


def _run_preflight(registry: Path, *extra: str, config: Path | None = None,
                   env: dict | None = None) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(SCRIPT), "--registry", str(registry)]
    if config is not None:
        cmd += ["--config", str(config)]
    cmd += list(extra)
    run_env = dict(os.environ)
    # Probes must not inherit a developer/CI display session.
    for key in ("DISPLAY", "WAYLAND_DISPLAY"):
        run_env.pop(key, None)
    if env:
        run_env.update(env)
    return subprocess.run(cmd, capture_output=True, text=True, env=run_env, timeout=60)


def _payload(result: subprocess.CompletedProcess) -> dict:
    marker = "\n--- json ---\n"
    assert marker in result.stdout, f"missing JSON marker in stdout:\n{result.stdout}"
    return json.loads(result.stdout.split(marker, 1)[1])


# ---------------------------------------------------------------------------
# Happy path / refusal cases
# ---------------------------------------------------------------------------


def test_happy_path_two_isolated_nodes(tmp_path: Path) -> None:
    node_a = _base_node("cta", 210, "pve-one")
    node_b = _base_node("ctb", 211, "pve-two")
    node_b["pinned"]["workspace_root"] = "/srv/work/B"
    node_a["pinned"]["workspace_root"] = "/srv/work/A"
    registry = _write_json(tmp_path, "nodes.json", _registry(("cta", node_a), ("ctb", node_b)))
    config = _write_config(tmp_path)

    result = _run_preflight(registry, config=config)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "REFUSAL" not in result.stdout
    assert "REFUSAL" not in result.stderr
    payload = _payload(result)
    assert payload["ok"] is True and payload["refusals"] == [] and payload["errors"] == []
    assert payload["nodes"]["cta"]["pins"]["harness_sha"]["state"] == "pinned"
    assert payload["nodes"]["ctb"]["workspace_root"] == "/srv/work/B"
    # Machine-readable part must carry the human summary's facts.
    assert payload["exit_code"] == 0


def test_refuses_when_node_b_names_node_a_secret(tmp_path: Path) -> None:
    node_a = _base_node("cta", 210, "pve-one")
    node_b = _base_node("ctb", 211, "pve-two")
    # B's apiToken slot points at A's secret NAME — the cross-node leak.
    node_b["secrets"]["apiToken"] = node_a["secrets"]["apiToken"]
    node_b["pinned"]["workspace_root"] = "/srv/work/B"
    node_a["pinned"]["workspace_root"] = "/srv/work/A"
    registry = _write_json(tmp_path, "nodes.json", _registry(("cta", node_a), ("ctb", node_b)))

    result = _run_preflight(registry)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "REFUSAL" in result.stdout
    assert "ctb" in result.stdout and "cta" in result.stdout
    # The refusal names the node AND the colliding NAME.
    assert node_a["secrets"]["apiToken"] in result.stdout
    assert node_a["secrets"]["apiToken"] in result.stderr
    payload = _payload(result)
    assert payload["ok"] is False and payload["exit_code"] == 1
    assert any("CTA_API_TOKEN" in r for r in payload["refusals"])


def test_refuses_when_node_b_names_node_a_workspace(tmp_path: Path) -> None:
    node_a = _base_node("cta", 210, "pve-one")
    node_b = _base_node("ctb", 211, "pve-two")
    # nodes.json carries no workspace field, so the collision is exercised via
    # the derived-root override: B pins A's workspace root.
    node_a["pinned"]["workspace_root"] = "/home/harness/work"
    node_b["pinned"]["workspace_root"] = "/home/harness/work"
    registry = _write_json(tmp_path, "nodes.json", _registry(("cta", node_a), ("ctb", node_b)))

    result = _run_preflight(registry)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "REFUSAL" in result.stdout
    assert "ctb" in result.stdout and "cta" in result.stdout
    assert "/home/harness/work" in result.stdout
    payload = _payload(result)
    assert payload["exit_code"] == 1
    assert any("workspace" in r.lower() for r in payload["refusals"])


def test_missing_pinned_revision_is_reported_and_not_a_refusal(tmp_path: Path) -> None:
    node_a = _base_node("cta", 210, "pve-one")
    node_b = _base_node("ctb", 211, "pve-two")
    del node_b["pinned"]["harness_sha"]  # B lost its harness pin
    node_a["pinned"]["workspace_root"] = "/srv/work/A"
    node_b["pinned"]["workspace_root"] = "/srv/work/B"
    registry = _write_json(tmp_path, "nodes.json", _registry(("cta", node_a), ("ctb", node_b)))

    result = _run_preflight(registry)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "REFUSAL" not in result.stdout
    assert "missing pinned revision: pinned.harness_sha" in result.stdout
    assert "ctb" in result.stdout
    payload = _payload(result)
    assert payload["exit_code"] == 2 and payload["refusals"] == []
    assert payload["nodes"]["ctb"]["pins"]["harness_sha"]["state"] == "missing"
    assert payload["nodes"]["cta"]["pins"]["harness_sha"]["state"] == "pinned"


# ---------------------------------------------------------------------------
# Probes: skipped-when-absent, exit-unaffected
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("bwrap") is not None,
                    reason="bwrap present on PATH (absence case not applicable)")
def test_bwrap_probe_skipped_when_absent_and_exit_unaffected(tmp_path: Path) -> None:
    node_a = _base_node("cta", 210, "pve-one")
    node_b = _base_node("ctb", 211, "pve-two")
    node_a["pinned"]["workspace_root"] = "/srv/work/A"
    node_b["pinned"]["workspace_root"] = "/srv/work/B"
    registry = _write_json(tmp_path, "nodes.json", _registry(("cta", node_a), ("ctb", node_b)))

    result = _run_preflight(registry)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "skipped: bwrap not on PATH" in result.stdout
    payload = _payload(result)
    bwrap = next(p for p in payload["probes"] if p["name"] == "bwrap")
    assert bwrap["skipped"] is True and "not on PATH" in bwrap["detail"]
    # Skip never moves the exit code.
    assert payload["exit_code"] == 0


def test_desktop_probe_skipped_when_headless_and_exit_unaffected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    node_a = _base_node("cta", 210, "pve-one")
    node_b = _base_node("ctb", 211, "pve-two")
    node_a["pinned"]["workspace_root"] = "/srv/work/A"
    node_b["pinned"]["workspace_root"] = "/srv/work/B"
    registry = _write_json(tmp_path, "nodes.json", _registry(("cta", node_a), ("ctb", node_b)))

    result = _run_preflight(registry)

    assert result.returncode == 0
    assert "skipped: no DISPLAY/WAYLAND_DISPLAY" in result.stdout
    payload = _payload(result)
    desktop = next(p for p in payload["probes"] if p["name"] == "desktop")
    assert desktop["skipped"] is True
    assert payload["exit_code"] == 0


# ---------------------------------------------------------------------------
# Hygiene: no credential VALUE may appear, ever
# ---------------------------------------------------------------------------


def test_no_credential_value_in_output_when_fake_value_injected(tmp_path: Path) -> None:
    node_a = _base_node("cta", 210, "pve-one")
    node_b = _base_node("ctb", 211, "pve-two")
    node_a["pinned"]["workspace_root"] = "/srv/work/A"
    node_b["pinned"]["workspace_root"] = "/srv/work/B"
    # Inject the fake VALUE everywhere a mistake could leak it: a registry
    # default, the config template and the process environment.
    node_b["workflowDefaults"] = {"webUrl": f"http://{FAKE_TOKEN_VALUE}.invalid:8799"}
    registry = _write_json(tmp_path, "nodes.json", _registry(("cta", node_a), ("ctb", node_b)))
    config = _write_config(
        tmp_path,
        "[run]\n"
        'runs_root = "/var/lib/lh-harness/runs"\n'
        f'web_url_default = "http://{FAKE_TOKEN_VALUE}.invalid:8799"\n',
    )
    env = {
        "CTB_API_TOKEN": FAKE_TOKEN_VALUE,
        "LH_HARNESS_MCP_GATEWAY_KEY": FAKE_TOKEN_VALUE,
    }

    result = _run_preflight(registry, config=config, env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert FAKE_TOKEN_VALUE not in result.stdout
    assert FAKE_TOKEN_VALUE not in result.stderr


# ---------------------------------------------------------------------------
# Regression net: these cases FAIL if the cross-node refusal is removed
# ---------------------------------------------------------------------------


def test_cross_node_secret_refusal_is_required(tmp_path: Path) -> None:
    """Would FAIL (rc 0, no REFUSAL) if the secret-name refusal were removed."""
    node_a = _base_node("cta", 210, "pve-one")
    node_b = _base_node("ctb", 211, "pve-two")
    node_b["secrets"]["apiToken"] = node_a["secrets"]["apiToken"]  # collision
    node_a["pinned"]["workspace_root"] = "/srv/work/A"
    node_b["pinned"]["workspace_root"] = "/srv/work/B"
    registry = _write_json(tmp_path, "nodes.json", _registry(("cta", node_a), ("ctb", node_b)))

    result = _run_preflight(registry)

    # If the cross-node secret refusal is deleted from the preflight, this
    # assertion fails (rc would be 0 and stdout would carry no REFUSAL).
    assert result.returncode == 1
    assert "REFUSAL" in result.stdout


def test_cross_node_workspace_refusal_is_required(tmp_path: Path) -> None:
    """Would FAIL if the workspace-root refusal were removed."""
    node_a = _base_node("cta", 210, "pve-one")
    node_b = _base_node("ctb", 211, "pve-two")
    node_a["pinned"]["workspace_root"] = "/srv/work/SAME"
    node_b["pinned"]["workspace_root"] = "/srv/work/SAME"  # collision
    registry = _write_json(tmp_path, "nodes.json", _registry(("cta", node_a), ("ctb", node_b)))

    result = _run_preflight(registry)

    assert result.returncode == 1
    assert "REFUSAL" in result.stdout


def test_node_ctid_mismatch_with_node_id_is_an_error(tmp_path: Path) -> None:
    # ctId 8 cannot belong to a node whose id digits say 9.
    registry_payload = _registry(("ct9", _base_node("ct9", 8, "pve-one")))
    registry = _write_json(tmp_path, "nodes.json", registry_payload)

    result = _run_preflight(registry)

    assert result.returncode == 2
    assert "does not match the digits" in result.stdout


# ---------------------------------------------------------------------------
# B1: zero nodes checked must never be a pass (exit 2, reason names the
# registry path). An empty registry ({}), a missing/empty "nodes" key, a
# non-mapping "nodes" value, or a --node selection that matches nothing all
# check ZERO nodes and must be an ERROR — never ok=true / exit 0.
# ---------------------------------------------------------------------------


def test_empty_registry_is_never_a_pass(tmp_path: Path) -> None:
    # An empty registry ({}) checks no nodes. Before the B1 fix this was
    # exit 0 / ok=true — a silent pass on missing data.
    registry = _write_json(tmp_path, "nodes.json", {})

    result = _run_preflight(registry)

    assert result.returncode == 2, result.stdout + result.stderr
    payload = _payload(result)
    assert payload["ok"] is False and payload["exit_code"] == 2
    assert payload["nodes"] == {}
    # The reason names the registry path and states the zero-checked rule.
    assert "no nodes were checked" in result.stdout
    assert str(registry) in result.stdout
    assert any(
        "no nodes were checked" in e and str(registry) in e
        for e in payload["errors"]
    )


def test_empty_nodes_mapping_is_never_a_pass(tmp_path: Path) -> None:
    # {"nodes": {}} — an explicit but empty nodes map: zero nodes checked.
    registry = _write_json(tmp_path, "nodes.json",
                           {"defaultTarget": "cta", "nodes": {}})

    result = _run_preflight(registry)

    assert result.returncode == 2, result.stdout + result.stderr
    payload = _payload(result)
    assert payload["ok"] is False and payload["exit_code"] == 2
    assert payload["nodes"] == {}
    assert "no nodes were checked" in result.stdout
    assert str(registry) in result.stdout
    assert any(
        "no nodes were checked" in e and str(registry) in e
        for e in payload["errors"]
    )


def test_non_mapping_nodes_is_an_error(tmp_path: Path) -> None:
    # "nodes" of the wrong type (a list, not a mapping) is an invalid registry:
    # exit 2, reason names the registry path, zero nodes checked — never a
    # traceback and never a pass.
    registry = _write_json(tmp_path, "nodes.json",
                           {"defaultTarget": "cta", "nodes": ["cta", "ctb"]})

    result = _run_preflight(registry)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "Traceback" not in result.stdout + result.stderr
    payload = _payload(result)
    assert payload["ok"] is False and payload["exit_code"] == 2
    assert payload["nodes"] == {}
    # The reason names the registry path and the type problem.
    assert "'nodes' is not a mapping" in result.stdout
    assert str(registry) in result.stdout
    assert any(
        "'nodes' is not a mapping" in e and str(registry) in e
        for e in payload["errors"]
    )


def test_unknown_node_selection_matches_nothing_and_is_an_error(
    tmp_path: Path,
) -> None:
    # --node naming a node that exists in NO registry entry checks zero nodes:
    # besides the "not in registry" error, the run must also report that zero
    # nodes were checked (naming the registry path) and exit 2 — never a pass.
    node_a = _base_node("cta", 210, "pve-one")
    node_a["pinned"]["workspace_root"] = "/srv/work/A"
    registry = _write_json(tmp_path, "nodes.json", _registry(("cta", node_a)))

    result = _run_preflight(registry, "--node", "nosuch")

    assert result.returncode == 2, result.stdout + result.stderr
    payload = _payload(result)
    assert payload["ok"] is False and payload["exit_code"] == 2
    assert payload["nodes"] == {}
    assert "node 'nosuch' not in registry" in result.stdout
    assert "no nodes were checked" in result.stdout
    assert any(
        "no nodes were checked" in e and str(registry) in e
        for e in payload["errors"]
    )


# ---------------------------------------------------------------------------
# B3: the secret-NAME-shape warning must fire on a value-shaped string and be
# absent on a plain NAME. If the check (host-preflight.py:331-335) is removed,
# the first assertion fails and the suite goes red.
# ---------------------------------------------------------------------------


def test_secret_shape_warning_fires_only_on_value_shaped_string(
    tmp_path: Path,
) -> None:
    node_a = _base_node("cta", 210, "pve-one")
    node_b = _base_node("ctb", 211, "pve-two")
    node_a["pinned"]["workspace_root"] = "/srv/work/A"
    node_b["pinned"]["workspace_root"] = "/srv/work/B"
    # Plain NAME on cta stays silent; a VALUE-shaped string on ctb warns.
    node_b["secrets"]["extraSecret"] = "sk-live-9f8e7d6c5b4a3"  # value-shaped
    registry = _write_json(tmp_path, "nodes.json", _registry(("cta", node_a), ("ctb", node_b)))

    result = _run_preflight(registry)

    assert result.returncode == 0, result.stdout + result.stderr
    payload = _payload(result)
    assert payload["ok"] is True and payload["errors"] == []
    # The warning fired exactly for the value-shaped slot, naming node + slot.
    assert any(
        "secrets.extraSecret does not look like a secret NAME" in w
        for w in payload["warnings"]
    )
    assert any("node 'ctb'" in w and "secrets.extraSecret" in w
               for w in payload["warnings"])
    # And it is ABSENT for the plain-NAME slots (apiToken/pveSshKey on both).
    assert not any("apiToken" in w for w in payload["warnings"])
    assert not any("pveSshKey" in w for w in payload["warnings"])
    assert not any("node 'cta'" in w for w in payload["warnings"])
