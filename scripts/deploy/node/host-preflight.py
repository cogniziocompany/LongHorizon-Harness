#!/usr/bin/env python3
"""easybutt0n-162 T2.1 slice a: read-only preflight for node hosts.

Reads the node registry (``scripts/deploy/nodes.json``) and a node's config
template (``scripts/deploy/node/templates/config.<node>.toml``) and checks,
WITHOUT touching any host (no ssh, no pct, no docker, no Proxmox API), that:

1.  **Placement** — the supported-host / VM-CT choice resolves and stays on its
    own host: a node's Proxmox VE host (``pveHost``) and container id (``ctId``)
    may not be shared with any other node, its ``ctId`` must match the numeric
    part of its node id, and it must not be a forbidden host/CT (not the seq
    host / ptait09 lane — see ``FORBIDDEN_PVE_HOSTS`` / ``FORBIDDEN_CT_IDS``,
    both ``129``; docs/nodes/ct111-cfo1.md).

2.  **Pinned revisions** — every revision and artifact identity the node is
    supposed to be pinned to is actually present and non-empty:
    ``pinned.harness_ref`` / ``pinned.harness_sha`` (the full commit the node
    runs — branch *names* are moving pointers and are not acceptable as the
    only pin: ``meta.build.commit`` per docs/spikes/node-parity-20261112.md
    section 2.3), ``pinned.config_rev``, ``pinned.image_template``
    (VM-CT image choice) and ``wheelArtifact``. A missing or empty pin is
    reported as a non-refusing *error* against that node (exit 2).

3.  **Isolation of secret NAMES and workspace roots** — the registry holds
    NAMES only (never values: ``nodes.json`` ``_readme``). No node may name a
    credential or workspace that belongs to another node:

    * if node B's ``secrets.<slot>`` equals node A's value for the SAME slot,
      that is a cross-node secret-name collision and the run REFUSES (exit 1),
      naming both nodes, the slot and the colliding NAME — e.g. ct111's
      ``apiToken`` must never be ``CT110_API_TOKEN``;
    * if node B's resolved **workspace root** equals node A's, that is a
      cross-node workspace collision and the run REFUSES the same way.
      ``nodes.json`` carries no ``workspace`` field, so the root is derived
      from the conventions in ``docs/nodes/ct111-cfo1.md`` /
      ``scripts/deploy/node/README.md`` and the template: an explicit
      ``pinned.workspace_root_name`` / ``workspace_root`` (names/keys are
      accepted so the rule is exercised), then the template's
      ``[run] workspace_root`` key, then the fleet default table
      (``WORKSPACE_ROOT_DEFAULTS`` — ct110 ``/home/harness/work``,
      ct111 ``/home/harness/work-cfo``).

    Within one registry an environment NAME, a container id, a Proxmox host and
    a workspace root are each owned by exactly one node.

4.  **No credential VALUE is ever printed.** Every refusal and report carries
    NAMES, slot names, host names and paths only — never the content of an
    environment variable or secrets file. The preflight never reads a value:
    it reads names from the registry/template and nothing else (env values are
    not consulted; an injected fake value in the environment cannot leak).

5.  **Capability probes** — optional, **skipped-when-absent**: whether
    ``bwrap`` (bubblewrap) is on PATH, whether user namespaces appear usable
    on this kernel, and whether a desktop/display session is present. Each
    probe reports ``skipped: <reason>`` when its precondition is absent and
    NEVER changes the exit code — a hard ``bwrap`` requirement would be a red
    test on ordinary CI. The skip idiom follows
    ``tests/test_role_isolation_linux.py`` (``shutil.which`` absence → skip;
    non-root → skip).

Usage::

    python3 scripts/deploy/node/host-preflight.py \
        [--registry PATH] [--config PATH] [--node NODE ...] [--json]

Exit codes: 0 = all checked nodes pass (errors from probes do not count);
1 = refusal (a cross-node isolation violation); 2 = non-refusing errors
(missing pinned revision, unparseable file) with no isolation violation.

The stdout ends with a JSON document (machine-readable) preceded by a short
human summary. NAME/path strings only appear in either part.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python < 3.11 fallback
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:  # pragma: no cover
        tomllib = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_REGISTRY = REPO_ROOT / "scripts" / "deploy" / "nodes.json"

EXIT_OK = 0
EXIT_REFUSAL = 1
EXIT_ERRORS = 2

# ---------------------------------------------------------------------------
# Fleet conventions. nodes.json has NO workspace/VM-CT/pin fields, so the
# preflight derives the per-node workspace root, the supported-host choice and
# the pinned revisions from the contract docs (docs/nodes/ct111-cfo1.md,
# scripts/deploy/node/README.md) plus any explicit ``pinned`` block a registry
# entry (or injected test registry) carries. These tables are the defaults the
# docs state; a registry ``pinned`` block overrides them per node.
# ---------------------------------------------------------------------------

# The supported-host / VM-CT placement per docs/nodes/ct111-cfo1.md
# ("prefer another host"; corsairai300 is a last resort for ct111).
WORKSPACE_ROOT_DEFAULTS: dict[str, str] = {
    "ct110": "/home/harness/work",
    "ct111": "/home/harness/work-cfo",
}

# Forbidden lane: the seq host and ptait09 must never host a harness node
# (docs/nodes/ct111-cfo1.md placement constraint). 129 is the seq host's
# container id per the placement notes.
FORBIDDEN_PVE_HOSTS: frozenset[str] = frozenset({"ptait09"})
FORBIDDEN_CT_IDS: frozenset[int] = frozenset({129})

DEFAULT_IMAGE_TEMPLATE = "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst"

# Registry keys that hold a credential/secret NAME (never a value). Everything
# under node["secrets"] is a NAME; these slots are the ones asserted unique
# per node (plus every other present slot).
SECRET_SLOTS: tuple[str, ...] = ("apiToken", "pveSshKey")
VAR_SLOTS: tuple[str, ...] = ("webUrl", "pveHost", "pveSshUser", "ctId")

# Registry keys (under an optional per-node ``pinned`` object) that pin the
# revision/image identity the node runs. None of these exist in nodes.json
# today; every one is optional at the *schema* level and, when the node is
# expected to be deployed, its absence is reported as a "missing pinned
# revision" error (never silently ignored).
PIN_KEYS: tuple[str, ...] = (
    "harness_ref",
    "harness_sha",
    "config_rev",
    "image_template",
    "workspace_root",
)


def _load_registry(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _load_config(path: Path | None) -> dict:
    if path is None:
        return {}
    if tomllib is None:  # pragma: no cover
        raise RuntimeError("no tomllib/tomli available to read config.toml")
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _node_pinned(node_id: str, entry: dict) -> dict[str, str]:
    """Return the node's pinned-revision map (values coerced to str)."""
    raw = entry.get("pinned") or {}
    pinned: dict[str, str] = {}
    for key in PIN_KEYS:
        value = raw.get(key)
        if value is None:
            continue
        pinned[key] = str(value)
    # A registry may carry the image template at top level for older shapes.
    if "image_template" not in pinned and entry.get("imageTemplate"):
        pinned["image_template"] = str(entry["imageTemplate"])
    return pinned


def _workspace_root(
    node_id: str, entry: dict, pinned: dict[str, str], config: dict
) -> tuple[str, str]:
    """Resolve the node's workspace root and where it came from.

    Order: explicit ``pinned.workspace_root`` (or the name-style alias
    ``pinned.workspace_root_name``) → ``[run] workspace_root`` in the config
    template → the fleet default table keyed by node id → a placeholder NAME
    (never empty, so a missing convention is visible rather than colliding on
    "").
    """
    for key in ("workspace_root", "workspace_root_name"):
        if pinned.get(key):
            return pinned[key], f"pinned.{key}"
    run_cfg = config.get("run") or {}
    for key in ("workspace_root", "workspace_root_name"):
        if run_cfg.get(key):
            return str(run_cfg[key]), f"config.run.{key}"
    if node_id in WORKSPACE_ROOT_DEFAULTS:
        return WORKSPACE_ROOT_DEFAULTS[node_id], "fleet-default"
    return f"WORKSPACE_ROOT_{node_id.upper()}", "derived-name"


def _probe_bwrap() -> dict:
    exe = shutil.which("bwrap")
    if exe is None:
        return {"name": "bwrap", "ok": None, "skipped": True,
                "detail": "bwrap not on PATH"}
    try:
        proc = subprocess.run(
            [exe, "--version"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"name": "bwrap", "ok": None, "skipped": True,
                "detail": f"bwrap probe skipped: {exc.__class__.__name__}"}
    if proc.returncode == 0:
        version = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else "ok"
        return {"name": "bwrap", "ok": True, "skipped": False, "detail": version}
    return {"name": "bwrap", "ok": None, "skipped": True,
            "detail": f"bwrap --version exited {proc.returncode}"}


def _probe_userns() -> dict:
    path = Path("/proc/sys/kernel/unprivileged_userns_clone")
    if not path.is_file():
        return {"name": "userns", "ok": None, "skipped": True,
                "detail": "/proc/sys/kernel/unprivileged_userns_clone absent"}
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return {"name": "userns", "ok": None, "skipped": True,
                "detail": f"probe unreadable: {exc.__class__.__name__}"}
    return {"name": "userns", "ok": value == "1", "skipped": False,
            "detail": f"unprivileged_userns_clone={value}"}


def _probe_desktop() -> dict:
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return {"name": "desktop", "ok": None, "skipped": True,
                "detail": "no DISPLAY/WAYLAND_DISPLAY (headless)"}
    return {"name": "desktop", "ok": True, "skipped": False,
            "detail": "display present"}


def run_probes() -> list[dict]:
    return [_probe_bwrap(), _probe_userns(), _probe_desktop()]


def check_nodes(registry_path: Path, config_path: Path | None,
                only: list[str] | None) -> dict:
    """Run every check. Returns the report dict (see module docstring)."""
    registry = _load_registry(registry_path)
    config = _load_config(config_path) if config_path and config_path.is_file() else {}
    raw_nodes = registry.get("nodes")
    if raw_nodes is not None and not isinstance(raw_nodes, dict):
        # A present-but-non-mapping "nodes" key (list, string, ...) is an
        # invalid registry: error out (exit 2, same input-error style as
        # :505) rather than crash or silently check zero nodes.
        raise RuntimeError(
            f"registry {registry_path}: 'nodes' is not a mapping of node "
            f"names to entries (got {type(raw_nodes).__name__}); zero nodes checked"
        )
    nodes: dict[str, dict] = raw_nodes or {}

    selected = only if only else sorted(nodes)
    unknown = [n for n in selected if n not in nodes]

    report: dict = {
        "tool": "host-preflight",
        "registry": str(registry_path),
        "config": str(config_path) if config_path else None,
        "nodes": {},
        "refusals": [],
        "errors": [],
        "warnings": [],
        "unknown_nodes": unknown,
        "probes": [],
        "ok": False,
        "exit_code": EXIT_OK,
    }
    for node_id in selected:
        if node_id not in nodes:
            report["errors"].append(f"node {node_id!r} not in registry")
            continue
        report["nodes"][node_id] = _check_one(node_id, nodes[node_id], config)

    _cross_node_checks(report, nodes, selected, config)
    return report


def _check_one(node_id: str, entry: dict, config: dict) -> dict:
    pinned = _node_pinned(node_id, entry)
    workspace_root, workspace_source = _workspace_root(node_id, entry, pinned, config)

    ct_id = entry.get("ctId")
    pve_host = entry.get("pveHost")
    hostname = entry.get("hostname")

    secrets = {slot: entry.get("secrets", {}).get(slot) for slot in SECRET_SLOTS}
    # Include any additional secret slots beyond the canonical pair.
    for slot, value in (entry.get("secrets") or {}).items():
        secrets.setdefault(slot, value)
    variables = {slot: entry.get("vars", {}).get(slot) for slot in VAR_SLOTS}
    for slot, value in (entry.get("vars") or {}).items():
        variables.setdefault(slot, value)

    node_errors: list[str] = []
    node_warnings: list[str] = []

    # Numeric id must agree with the node id's own digits when it has them.
    digits = "".join(ch for ch in node_id if ch.isdigit())
    if digits and ct_id is not None and int(ct_id) != int(digits):
        node_errors.append(
            f"ctId {ct_id} does not match the digits in node id {node_id!r}"
        )

    if pve_host in FORBIDDEN_PVE_HOSTS:
        node_errors.append(f"pveHost {pve_host!r} is a forbidden host for a node")
    if isinstance(ct_id, int) and ct_id in FORBIDDEN_CT_IDS:
        node_errors.append(f"ctId {ct_id} is a forbidden container id for a node")

    # Pinned revisions: presence and non-emptiness. Every pin a deployed node
    # is expected to carry (harness commit, config revision, image template)
    # is reported when absent or empty — a deploy must never rely on a moving
    # ref name as its only pin (spike section 2.3 / 3).
    pins: dict[str, dict] = {}
    for key in ("harness_sha", "config_rev", "image_template"):
        value = pinned.get(key, "")
        state = "pinned" if value else "missing"
        if not value:
            node_errors.append(f"missing pinned revision: pinned.{key}")
        pins[key] = {"value": value or None, "state": state}
    # harness_ref is informational: on its own it is NOT a pin (branch names
    # move); it is fine to set alongside harness_sha, but never instead of it.
    pins["harness_ref"] = {
        "value": pinned.get("harness_ref") or None,
        "state": "informational" if pinned.get("harness_ref") else "missing",
    }
    if pinned.get("harness_ref") and not pinned.get("harness_sha"):
        node_warnings.append(
            "pinned.harness_ref set without pinned.harness_sha: a branch name "
            "is a moving pointer and is not an acceptable pin"
        )

    wheel_artifact = entry.get("wheelArtifact")
    if not wheel_artifact:
        node_errors.append("missing pinned revision: wheelArtifact")

    for slot, value in secrets.items():
        if value and isinstance(value, str) and value.lower().startswith(("http", "sk-", "ghp_")):
            node_warnings.append(
                f"secrets.{slot} does not look like a secret NAME"
            )

    return {
        "ctId": ct_id,
        "hostname": hostname,
        "pveHost": pve_host,
        "githubEnvironment": entry.get("githubEnvironment"),
        "concurrencyGroup": entry.get("concurrencyGroup"),
        "wheelArtifact": wheel_artifact,
        "secrets": secrets,
        "vars": variables,
        "workspace_root": workspace_root,
        "workspace_source": workspace_source,
        "pins": pins,
        "errors": node_errors,
        "warnings": node_warnings,
    }


def _cross_node_checks(report: dict, nodes: dict, selected: list[str],
                       config: dict) -> None:
    """The isolation rules: no cross-node secret NAME, workspace, host/CT or
    environment sharing. Produces *refusals* (exit 1) for secret-NAME and
    workspace collisions, *errors* (exit 2) for the rest."""
    checked = [n for n in selected if n in report["nodes"]]

    # 1. Cross-node secret NAME refusal, per slot. Only the same slot counts:
    #    naming one of your own slots after another slot of your own is odd
    #    but not a cross-node leak.
    for i, a in enumerate(checked):
        for b in checked[i + 1:]:
            for slot in set(report["nodes"][a]["secrets"]) & set(report["nodes"][b]["secrets"]):
                va, vb = report["nodes"][a]["secrets"][slot], report["nodes"][b]["secrets"][slot]
                if va and vb and va == vb:
                    report["refusals"].append(
                        f"REFUSAL: node {b!r} names node {a!r}'s secret "
                        f"secrets.{slot} = {va} (cross-node credential NAME "
                        f"collision)"
                    )

    # 2. Cross-node workspace-root refusal.
    for i, a in enumerate(checked):
        for b in checked[i + 1:]:
            wa = report["nodes"][a]["workspace_root"]
            wb = report["nodes"][b]["workspace_root"]
            if wa == wb:
                source_b = report["nodes"][b]["workspace_source"]
                report["refusals"].append(
                    f"REFUSAL: node {b!r} names node {a!r}'s workspace root "
                    f"{wa} (source: {source_b}; "
                    f"cross-node workspace collision)"
                )

    # 3. Host / CT / environment / concurrency-group uniqueness — these break
    #    isolation too, but as configuration errors, not credential leaks.
    for key, label in (
        ("pveHost", "pveHost"),
        ("ctId", "ctId"),
        ("githubEnvironment", "GitHub environment"),
        ("concurrencyGroup", "concurrency group"),
        ("wheelArtifact", "wheel artifact"),
    ):
        seen: dict = {}
        for n in checked:
            value = report["nodes"][n].get(key)
            if value is None:
                continue
            if value in seen:
                report["errors"].append(
                    f"{label} {value!r} is shared by nodes "
                    f"{seen[value]!r} and {n!r}"
                )
            else:
                seen[value] = n

    # Roll up per-node errors/warnings into the report's flat lists.
    for n in checked:
        for err in report["nodes"][n]["errors"]:
            report["errors"].append(f"node {n!r}: {err}")
        for warn in report["nodes"][n]["warnings"]:
            report["warnings"].append(f"node {n!r}: {warn}")


def _finalise(report: dict) -> None:
    report["probes"] = run_probes()
    if not report["nodes"]:
        # Zero nodes checked must never be a pass: an empty registry ({}),
        # a missing/empty "nodes" key, or a --node selection that matched
        # nothing is an error (exit 2), never ok=true with nothing checked.
        report["errors"].append(
            f"registry {report['registry']}: no nodes were checked — the "
            f"registry has no 'nodes' entries or the --node selection matched "
            f"nothing; a registry with zero nodes checked is never a pass"
        )
    if report["refusals"]:
        report["ok"] = False
        report["exit_code"] = EXIT_REFUSAL
    elif report["errors"]:
        report["ok"] = False
        report["exit_code"] = EXIT_ERRORS
    else:
        report["ok"] = True
        report["exit_code"] = EXIT_OK


def _human_summary(report: dict) -> str:
    lines: list[str] = []
    lines.append(
        "host-preflight: "
        + (
            "PASS" if report["ok"]
            else "REFUSED" if report["refusals"]
            else "ERRORS"
        )
        + f" (registry={report['registry']})"
    )
    for node_id, node in sorted(report["nodes"].items()):
        lines.append(
            f"  {node_id}: ctId={node['ctId']} host={node['pveHost']} "
            f"hostname={node['hostname']} env={node['githubEnvironment']} "
            f"workspace_root={node['workspace_root']} "
            f"(from {node['workspace_source']})"
        )
        pins = node["pins"]
        lines.append(
            "    pins: harness_sha={harness_sha} config_rev={config_rev} "
            "image_template={image} wheelArtifact={wheel}".format(
                harness_sha=pins["harness_sha"]["value"] or "MISSING",
                config_rev=pins["config_rev"]["value"] or "MISSING",
                image=pins["image_template"]["value"] or "MISSING",
                wheel=node["wheelArtifact"] or "MISSING",
            )
        )
        secret_names = ", ".join(
            f"{slot}={value}" for slot, value in sorted(node["secrets"].items()) if value
        )
        lines.append(f"    secret NAMES: {secret_names or '(none)'}")
    for refusal in report["refusals"]:
        lines.append(f"  {refusal}")
    for error in report["errors"]:
        lines.append(f"  ERROR: {error}")
    for warning in report["warnings"]:
        lines.append(f"  warning: {warning}")
    for probe in report["probes"]:
        if probe["skipped"]:
            lines.append(f"  probe {probe['name']}: skipped: {probe['detail']}")
        else:
            lines.append(
                f"  probe {probe['name']}: "
                + ("ok" if probe["ok"] else "FAIL")
                + f" ({probe['detail']})"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only T2.1 host preflight: resolve node placement, "
        "pinned revisions and NAME/workspace isolation. No host is contacted.",
    )
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY,
                        help="path to the nodes.json registry")
    parser.add_argument("--config", type=Path, default=None,
                        help="path to a node config.toml template (optional)")
    parser.add_argument("--node", action="append", dest="nodes", default=None,
                        help="restrict to this node id (repeatable); default: all")
    parser.add_argument("--json", action="store_true",
                        help="print only the JSON document, no human summary")
    args = parser.parse_args(argv)

    try:
        report = check_nodes(args.registry, args.config, args.nodes)
    except (OSError, json.JSONDecodeError, RuntimeError) as exc:
        report = {
            "tool": "host-preflight",
            "registry": str(args.registry),
            "config": str(args.config) if args.config else None,
            "nodes": {},
            "refusals": [],
            "errors": [f"cannot read inputs: {exc.__class__.__name__}: {exc}"],
            "warnings": [],
            "unknown_nodes": [],
            "probes": [],
            "ok": False,
            "exit_code": EXIT_ERRORS,
        }
    else:
        _finalise(report)

    if report["refusals"]:
        print("host-preflight REFUSAL:", file=sys.stderr)
        for refusal in report["refusals"]:
            print(f"  {refusal}", file=sys.stderr)

    if not args.json:
        print(_human_summary(report))
        print("--- json ---")
    print(json.dumps({k: v for k, v in report.items()}, indent=2, sort_keys=True))
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
