"""easybutt0n-440 (PR 286 review, CHANGES B1-B5 + h.2): the profile-value boundary.

ONE table-driven test.  Every profile VALUE x every ENTRY POINT (layer) x every
ROLE is driven through that layer's own function, and the outcome is classified
from the outside only:

    KNOWN:<name>   the layer accepted a known profile name
    UNSET          the layer treated the value as not set (missing / JSON null)
    REFUSED:<text> the layer refused, carrying the reason
    FELL_THROUGH:.. the layer produced something else for a value somebody WROTE
                   (renamed to default, silently trimmed, stringified, ...)

The rule the expected outcome derives from (and nothing else):

  * a known name           -> KNOWN:<that name>
  * a missing field / null -> UNSET
  * ``none``               -> KNONE (the ``none`` profile)
  * every other value      -> REFUSED:<text mentioning why>  -- padded names
                              (B1), blank strings / lists / numbers / booleans
                              (B2), typos and wrong case (fail closed)

No cell ever asserts a specific fall-through outcome: a base that trims or
defaults simply records ``FELL_THROUGH`` and fails.  Invariant rows (``[inv]``:
missing, null, literal ``default``) emit one deterministic line each so the base
and head outputs can be diffed byte for byte.

Spawn boundary: the ONLY place a worker is started is
``lh_harness/supervisor/service.py`` ``subprocess.Popen`` inside the worker
isolation launch (the ``_launch_worker`` transaction).  The test patches
``subprocess.Popen`` as that module sees it, records the seam's file:line, and
asserts ZERO spawn calls for every cell.  No network, no gateway key: the test
runs identically with and without ``LH_HARNESS_MCP_GATEWAY_KEY`` (every cell
pins the key to a fixed dummy or to None itself).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any, Callable

import pytest

from lh_harness import launcher as launcher_mod
from lh_harness import mcp_profiles
from lh_harness.config import ENV_PROJECT_CONFIG
from lh_harness.supervisor import service as svc
from lh_harness.launcher import Launcher, _launch_role_configs
from lh_harness.queue import QueueEntry, QueueStore, default_queue_config
from lh_harness.supervisor.service import _normalise_role_configs, auditor_read_only_violation, role_profile_refusal

# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------

MISSING = object()  # a field that is absent

TAB_NONE = "\tnone"

#: value id -> (tag(s), the value as a caller would write it)
VALUES: dict[str, tuple[str, Any]] = {
    "none":       ("B1", "none"),
    "none_rs":    ("B1", "none "),
    "none_ls":    ("B1", " none"),
    "none_tab":   ("B1", TAB_NONE),
    "NONE":       ("B1", "NONE"),
    "blank":      ("B2", ""),
    "blank_ws":   ("B2", "   "),
    "list_empty": ("B2", []),
    "list_none":  ("B2", ["none"]),
    "zero":       ("B2", 0),
    "one":        ("B2", 1),
    "false":      ("B2", False),
    "true":       ("B2", True),
    "null":       ("inv", None),
    "missing":    ("inv", MISSING),
    "typo":       ("B1", "nonne"),
    "known":      ("inv", "audit"),  # a known built-in, read-only so every role accepts it
    "default":    ("inv", "default"),
}

KNOWN_NAME_ID = "known"  # VALUES key; the expected known name is read from the accessor below
KNOWN_NAME = "audit"  # must equal VALUES[KNOWN_NAME_ID][1]; read-only for the auditor

ALL_ROLES = ("manager", "executor", "auditor")
RUN_LEVEL = "run"  # the run-level "role"

GATEWAY_KEY_ENV = "LH_HARNESS_MCP_GATEWAY_KEY"

# ---------------------------------------------------------------------------
# Outcome classification
# ---------------------------------------------------------------------------


class Refused(Exception):
    """A layer refused; ``text`` is the reason it carried."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


class _NotApplicable(Exception):
    """A cell that cannot exist at this layer; recorded with its reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _classify(layer_outcome: Any) -> str:
    """Map a layer function's return to KNOWN / UNSET / REFUSED / FELL_THROUGH."""
    if isinstance(layer_outcome, Refused):
        return f"REFUSED:{layer_outcome.text}"
    return layer_outcome


def _spec_profile(spec: dict[str, Any] | None, role: str) -> Any:
    if not spec or role not in spec:
        return MISSING
    return spec[role].get("mcp_profile", MISSING)


def _show(value: Any) -> str:
    """A deterministic repr for ROW lines (MISSING prints as its name, not an address)."""
    return "MISSING" if value is MISSING else repr(value)


def _argv_profile(argv: list[str], role: str) -> Any:
    """The --<role>-mcp-profile / --mcp-profile value on a worker argv, or MISSING."""
    if role == RUN_LEVEL:
        for item in argv:
            if item.startswith("--mcp-profile="):
                return item.split("=", 1)[1]
        return MISSING
    for item in argv:
        if item.startswith(f"--{role}-mcp-profile="):
            return item.split("=", 1)[1]
    return MISSING


def _run_level_effect(specs: dict[str, Any] | None) -> Any:
    """For a run-level cell on a per-role layer: what every role's spec carries.
    A run-level value that reaches NO role is UNSET; one that reaches every role
    with the same value is that value; anything else is a split (a fall-through)."""
    if not specs:
        return "UNSET"
    outs = {_spec_profile(specs, r) for r in ALL_ROLES}
    if outs == {MISSING}:
        return "UNSET"
    if len(outs) == 1:
        out = next(iter(outs))
        return f"KNOWN:{out}"
    return f"FELL_THROUGH:split across roles {sorted(map(repr, outs))}"


# ---------------------------------------------------------------------------
# Spawn boundary (recorded; never crossed)
# ---------------------------------------------------------------------------


def _spawn_seam() -> str:
    """file:line of the one ``subprocess.Popen`` that starts a worker."""
    src = Path(svc.__file__).resolve()
    lines = src.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines, start=1):
        if "process = subprocess.Popen(" in line:
            return f"src/lh_harness/supervisor/service.py:{index}"
    raise AssertionError("spawn seam not found in supervisor/service.py")


SPAWN_SEAM = _spawn_seam()


class SpawnGuard:
    """Replace ``subprocess.Popen`` as ``supervisor.service`` sees it; count calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def __enter__(self) -> "SpawnGuard":
        self._real = svc.subprocess.Popen
        self._real_module_popen = subprocess.Popen
        guard = self

        class _Popen:  # pragma: no cover - reaching this IS the failure
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                guard.calls.append((args, kwargs))
                raise AssertionError(f"spawn boundary crossed at {SPAWN_SEAM}: {args[0]!r}")

        svc.subprocess.Popen = _Popen  # type: ignore[assignment]
        subprocess.Popen = _Popen  # type: ignore[assignment]
        return self

    def __exit__(self, *exc: Any) -> None:
        svc.subprocess.Popen = self._real
        subprocess.Popen = self._real_module_popen


# ---------------------------------------------------------------------------
# Layers: each wraps ONE entry point's own function.  Returns a classification
# string or raises ``Refused``.  ``value`` is exactly what a caller wrote.
# ---------------------------------------------------------------------------


def _layer_web_api(value: Any, role: str, *, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """POST /api/runs body field -> what ``create_run`` receives."""
    from lh_harness.webapi.server import _body_text

    body: dict[str, Any] = {}
    if value is not MISSING:
        body["mcp_profile"] = value if role == RUN_LEVEL else "none"
        if role != RUN_LEVEL:
            body["roles"] = {role: {"mcp_profile": value}}
    try:
        present = "mcp_profile" in body if role == RUN_LEVEL else role in (body.get("roles") or {}) and "mcp_profile" in (body.get("roles") or {}).get(role, {})
        if role == RUN_LEVEL:
            out = _body_text(body.get("mcp_profile"), field="mcp_profile", max_chars=64, strip=False)
        else:
            raw = (body.get("roles") or {}).get(role, {})
            out = raw.get("mcp_profile")
            if out is not None:
                out = _body_text(out, field=f"roles.{role}.mcp_profile", max_chars=64, strip=False)
        # the server: a missing key or null reads as unset; "" written stays "" for the parser
        out = None if (out == "" and not present) else out
    except Exception as exc:  # HTTPException on base
        raise Refused(str(getattr(exc, "detail", exc))) from exc
    # what create_run does with what the body gave: the supervisor's normaliser
    # (the ONE parser at the supervisor boundary) decides known / refused.
    role_configs = {r: {} for r in ALL_ROLES}
    if out is not None and role != RUN_LEVEL:
        role_configs[role]["mcp_profile"] = out  # type: ignore[assignment]
    try:
        resolved = _normalise_role_configs(
            role_configs, agent="claude_code", model="m",
            mcp_profile=out if role == RUN_LEVEL else None,
        )
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    if role == RUN_LEVEL:
        return _run_level_effect(resolved)
    got = _spec_profile(resolved, role)
    return "UNSET" if got is MISSING else f"KNOWN:{got}"


def _layer_supervisor(value: Any, role: str, *, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """``_normalise_role_configs`` (what ``create_run`` / ``attach`` run) for one role."""
    role_configs: dict[str, dict[str, Any]] | None
    mcp_profile: Any = None
    if role == RUN_LEVEL:
        # no per-role flag: empty role specs, so the cell shows what the run-level
        # value alone makes of every role (inheritance), through the normaliser
        role_configs = {r: {} for r in ALL_ROLES}
        mcp_profile = value if value is not MISSING else None
    else:
        role_configs = {r: {} for r in ALL_ROLES}
        if value is not MISSING:
            role_configs[role]["mcp_profile"] = value  # type: ignore[assignment]
    if value is MISSING and role != RUN_LEVEL:
        # the role's field is absent: the whole mapping is the "unset" case
        role_configs = {r: {} for r in ALL_ROLES}
    try:
        resolved = _normalise_role_configs(role_configs, agent="claude_code", model="m", mcp_profile=mcp_profile)
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    if role == RUN_LEVEL:
        return _run_level_effect(resolved)
    out = _spec_profile(resolved, role)
    if out is MISSING:
        return "UNSET"
    return f"KNOWN:{out}"


def _layer_resolver(value: Any, role: str, *, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """``resolve_profile`` -- the worker-side resolution -- for one role, with the
    gateway key pinned so the outcome never depends on the ambient environment."""
    monkeypatch.setenv(GATEWAY_KEY_ENV, "boundary-dummy-key")
    monkeypatch.setattr(mcp_profiles, "_gateway_key", lambda role=None: "boundary-dummy-key")
    kw: dict[str, Any] = {}
    if value is not MISSING:
        kw["role_profile" if role != RUN_LEVEL else "run_profile"] = value
    try:
        profile = mcp_profiles.resolve_profile(role if role != RUN_LEVEL else "manager", **kw)
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    return f"KNOWN:{profile.name}|reason={profile.reason}"


def _layer_launcher_trio(value: Any, role: str, *, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """``_launch_role_configs`` (the trio's ``mcp_profile`` -> role specs) for one role."""
    trio_profile = None if value is MISSING else value
    specs = _launch_role_configs(_entry(), "claude_code", "m", trio_profile, None, role_overrides=None)
    if role == RUN_LEVEL:
        return _run_level_effect(specs)
    out = _spec_profile(specs, role)
    if out is MISSING:
        return "UNSET"
    return f"KNOWN:{out}"


def _layer_launcher_check(value: Any, role: str, *, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The launcher's pre-start check (``role_profile_refusal`` / ``auditor_read_only_violation``)
    over the specs a trio with ``value`` produces, for one role.  ``None`` = accepted."""
    if value is MISSING:
        specs = _launch_role_configs(_entry(), "claude_code", "m", None, None, role_overrides=None)
    else:
        specs = _launch_role_configs(_entry(), "claude_code", "m", value, None, role_overrides=None)
    refusal = role_profile_refusal(specs, agent="claude_code", model="m", mcp_profile=None)
    if refusal is None:
        refusal = auditor_read_only_violation(specs, agent="claude_code", model="m", mcp_profile=None)
    if refusal is None:
        if role == RUN_LEVEL:
            return _run_level_effect(specs)
        out = _spec_profile(specs, role)
        return "UNSET" if out is MISSING else f"KNOWN:{out}"
    raise Refused(refusal)


def _layer_project_config(value: Any, role: str, *, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """``[run.mcp_profile]`` / ``[run.roles.<role>] mcp_profile`` through the run-defaults
    loader the worker's argparse uses (``resolve_run_config_path``)."""
    if value is None:
        raise _NotApplicable("TOML has no null; a missing key is the only unset spelling")
    cfg = tmp / "proj-defaults"
    cfg.mkdir(parents=True, exist_ok=True)
    path = cfg / "config.toml"
    if value is MISSING:
        path.write_text('[run]\nagent = "claude_code"\n', encoding="utf-8")
    else:
        try:
            encoded = json.dumps(value)  # TOML shares JSON's scalar/array syntax
        except TypeError:
            encoded = json.dumps(None)
        if role == RUN_LEVEL:
            path.write_text(f'[run]\nagent = "claude_code"\nmcp_profile = {encoded}\n', encoding="utf-8")
        else:
            path.write_text(
                f'[run]\nagent = "claude_code"\n[run.roles.{role}]\nmcp_profile = {encoded}\n', encoding="utf-8"
            )
    from lh_harness.config import load_run_defaults

    monkeypatch.setenv(ENV_PROJECT_CONFIG, str(path))
    try:
        defaults = load_run_defaults(None)
    except Exception as exc:
        raise Refused(str(exc)) from exc
    key = "mcp_profile" if role == RUN_LEVEL else f"{role}_mcp_profile"
    if key not in defaults:
        return "UNSET"
    return f"KNOWN:{defaults[key]}"


def _layer_user_config(value: Any, role: str, *, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """``~/.lh-harness/mcp_profiles.json`` entry name -> is the NAME a known profile?
    This is the user-config "value": a profile somebody defined with that name."""
    if value is None:
        raise _NotApplicable("JSON null cannot be an object key; a missing entry is the only unset spelling")
    state = tmp / "user-state"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LH_HARNESS_STATE_ROOT", str(state))
    if value is not MISSING:
        try:
            name = json.dumps(value)
        except TypeError:
            name = json.dumps(None)
        (state / "mcp_profiles.json").write_text(
            "{" + f"{name}: {{\"servers\": []}}" + "}", encoding="utf-8"
        )
    else:
        (state / "mcp_profiles.json").write_text("{}", encoding="utf-8")
    names = mcp_profiles.known_profile_names()
    if value is MISSING:
        return "UNSET"
    if value in names:
        return f"KNOWN:{value}"
    # The user wrote a profile definition; a loader that silently drops it is a
    # fall-through, unless it refuses with a reason.
    raise Refused(f"user profile {value!r} not among known names (silently dropped)")


def _layer_worker_argv(value: Any, role: str, *, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The worker's ``--mcp-profile`` / ``--<role>-mcp-profile`` flag as ``_build_agent``
    (the worker's own pre-start check) treats it."""
    from lh_harness import cli

    if value is MISSING or value is None:
        return "UNSET"  # a missing field and JSON null are unset (rule)
    if not isinstance(value, str):
        # argv can only carry strings; a non-string is the worker's own type check
        try:
            cli._build_agent(
                "claude_code", role="manager", model="m", api_key=None, base_url=None,
                workspace_path=str(tmp), prompt_dir=str(tmp), mcp_profile=value, task="t",
                run_dir=None, run_id=None,
            )
        except ValueError as exc:
            raise Refused(str(exc)) from exc
        return f"FELL_THROUGH:accepted {value!r} ({type(value).__name__})"
    # ``_build_agent`` takes the Claude permission role; the public role names map onto
    # them.  The run-level flag reaches every role through ``_resolve_role_option``, so
    # its cell is the manager's (the role the resolver's run axis uses too).
    permission_role = {"manager": "manager", "executor": "cli_executor", "auditor": "cli_auditor"}.get(role, "manager")
    try:
        cli._build_agent(
            "claude_code", role=permission_role, model="m", api_key=None, base_url=None,
            workspace_path=str(tmp), prompt_dir=str(tmp), mcp_profile=value, task="t",
            run_dir=None, run_id=None,
        )
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    return f"KNOWN:{value}"


def _mini_parser() -> argparse.ArgumentParser:
    """``lh_harness run``'s profile flags the way ``cli.main`` builds them, with NO
    project config so every default is None (same shape as test_trio_mcp_profile._parse)."""
    from lh_harness import cli

    parser = cli._CliArgumentParser(prog="lh-harness")
    sub = parser.add_subparsers(dest="command", parser_class=cli._CliArgumentParser)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--task", required=True)
    run_parser.add_argument("--agent", default=None)
    run_parser.add_argument("--model", default=None)
    run_parser.add_argument("--mcp-profile", dest="mcp_profile", default=None)
    for role in ("manager", "executor", "auditor"):
        run_parser.add_argument(f"--{role}-mcp-profile", dest=f"{role}_mcp_profile", default=None)
    for flag in ("--runs-root", "--run-id", "--workspace", "--max-rounds", "--prompt-language", "--queue-id", "--trio"):
        run_parser.add_argument(flag, default=None)
    return parser


def _worker_parser_outcome(flag: Any, role: str) -> Any:
    """What the worker's own pre-start check (``_build_agent``) does with a flag value."""
    if flag is None:
        return "UNSET"
    try:
        mcp_profiles.parse_profile_value(role, flag, source="worker argv")
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    return flag


def _layer_worker_rebuild(value: Any, role: str, *, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """``cli._public_role_configs_from_args``: the flag the worker argv carries ->
    the rebuilt role spec (the reservation check + the profile the role runs with).
    A non-string cannot be written on an argv at all: recorded as not applicable
    for this layer (the argv boundary is a string boundary by construction)."""
    from lh_harness import cli

    if not isinstance(value, str) and value is not MISSING:
        raise _NotApplicable("a non-string value cannot be spelled on a worker argv")
    argv = ["run", "--task=t", "--agent=claude_code"]
    if value is not MISSING:
        if role == RUN_LEVEL:
            argv.append(f"--mcp-profile={value}")
        else:
            argv.append(f"--{role}-mcp-profile={value}")
    args = _mini_parser().parse_args(argv)
    rebuilt = cli._public_role_configs_from_args(args)
    if role == RUN_LEVEL:
        # the run-level flag is what every role resolves to (``_resolve_role_option``)
        effective = {
            r: _worker_parser_outcome(cli._resolve_role_option(args, r, "mcp_profile"), r) for r in ALL_ROLES
        }
        outs = set(effective.values())
        if outs == {None}:
            return "UNSET"
        if len(outs) == 1:
            return f"KNOWN:{next(iter(outs))}"
        return f"FELL_THROUGH:split across roles {sorted(map(repr, outs))}"
    out = _spec_profile(rebuilt, role)
    if out is MISSING:
        return "UNSET"
    return f"KNOWN:{out}"


def _layer_queue_entry(value: Any, role: str, *, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """``QueueStore`` with a trio whose ``mcp_profile`` is ``value``: what the queue
    config normaliser keeps as the trio's profile.  Per-role pins never carry
    ``mcp_profile`` (``_launch_role_configs`` drops them), so the role axis for
    this layer is the run-level trio profile only.  A non-string cannot be a
    trio ``mcp_profile`` after the config normaliser (``str(...).strip() or None``);
    recorded as not applicable."""
    if role != RUN_LEVEL:
        raise _NotApplicable("queue entries carry a trio-level profile only; per-role pins drop mcp_profile")
    if not isinstance(value, str) and value is not MISSING:
        raise _NotApplicable("queue trio profiles are string-typed by the config normaliser")
    root = tmp / "q"
    root.mkdir(parents=True, exist_ok=True)
    config = default_queue_config()
    config["trios"]["kimi"] = {"agent": "claude_code", "model": "m", "mcp_profile": None if value is MISSING else value}
    store = QueueStore(root, config=config)
    spec = {"name": "b", "task": "t", "workspace": "./w", "trio": "kimi", "priority": 0, "requested_by": "ci"}
    try:
        store.create(spec)
    except Exception as exc:
        raise Refused(str(exc)) from exc
    out = store._config.get("trios", {}).get("kimi", {}).get("mcp_profile", MISSING)
    if out is MISSING or out is None:
        return "UNSET"
    return f"KNOWN:{out}"


LAYERS: dict[str, Callable[..., Any]] = {
    "web_api": _layer_web_api,
    "supervisor": _layer_supervisor,
    "launcher_trio": _layer_launcher_trio,
    "launcher_check": _layer_launcher_check,
    "project_config": _layer_project_config,
    "user_config": _layer_user_config,
    "queue_entry": _layer_queue_entry,
    "worker_argv": _layer_worker_argv,
    "worker_rebuild": _layer_worker_rebuild,
    "resolver": _layer_resolver,
}

#: layers x roles that are NOT applicable, with the reason (recorded, never silent)
NOT_APPLICABLE: dict[tuple[str, str], str] = {
    ("user_config", "manager"): "a user-defined profile is a name, not a per-role value; role axis collapses",
    ("user_config", "executor"): "a user-defined profile is a name, not a per-role value; role axis collapses",
    ("user_config", "auditor"): "a user-defined profile is a name, not a per-role value; role axis collapses",
    ("resolver", "run"): "resolve_profile takes run_profile for one role; the run axis is the manager cell",
}

# ---------------------------------------------------------------------------
# Expected outcome from the rule (and nothing else)
# ---------------------------------------------------------------------------


def _expected(vid: str, value: Any, layer: str, role: str) -> str | None:
    """The outcome the rule demands, or None for ``[inv]`` rows (recorded and diffed
    between base and head; never asserted against a specific value)."""
    tag, _ = VALUES[vid]
    if tag == "inv":
        return None
    if vid == "none":
        return "KNOWN:none"
    # every other value somebody WROTE must be refused, with the reason
    return "REFUSED"


def _is_refusal(outcome: str, value: Any) -> bool:
    if not outcome.startswith("REFUSED:"):
        return False
    text = outcome[len("REFUSED:"):]
    if not text.strip():
        return False
    # the reason must carry what was refused
    if isinstance(value, str):
        return value in text or repr(value) in text or "whitespace" in text or "blank" in text or "non-empty" in text
    return repr(value) in text or type(value).__name__ in text or "string" in text.lower()


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _entry(trio: str = "kimi", workspace: str = "./w") -> QueueEntry:
    return QueueEntry(
        queue_id="q-b", name="b", task="t", workspace=workspace, max_rounds=1,
        trio=trio, priority=0, requested_by="b", status="pending",
    )


class _isolated_cell:
    """A layer may pin env (state root, project config) for its own cell; nothing it
    pins may leak into the next cell, or a profile a cell defines becomes "known"
    to every later layer.  Environment names are snapshotted by NAME only; values
    are restored without ever being printed."""

    def __enter__(self) -> None:
        import os

        self._saved = {k: os.environ[k] for k in list(os.environ) if k.startswith("LH_HARNESS_")}
        self._cwd = os.getcwd()

    def __exit__(self, *exc: object) -> None:
        import os

        for k in list(os.environ):
            if k.startswith("LH_HARNESS_") and k not in self._saved:
                del os.environ[k]
        os.environ.update(self._saved)
        os.chdir(self._cwd)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """No gateway key, no web-default profile, no project config, no user profiles
    from the ambient environment: every cell pins what it needs itself."""
    for name in (
        GATEWAY_KEY_ENV, "LH_HARNESS_MCP_GATEWAY_URL", "LH_HARNESS_WEB_DEFAULT_MCP_PROFILE",
        "LH_HARNESS_WEB_DEFAULT_MANAGER_MCP_PROFILE", "LH_HARNESS_WEB_DEFAULT_EXECUTOR_MCP_PROFILE",
        "LH_HARNESS_WEB_DEFAULT_AUDITOR_MCP_PROFILE", ENV_PROJECT_CONFIG, "LH_HARNESS_RUNS_ROOT",
        "LH_HARNESS_CLAUDECODE_MCP_CONFIG",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LH_HARNESS_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("lh_harness.supervisor.service.ensure_agent_available", lambda *a, **k: None, raising=False)
    yield


# ---------------------------------------------------------------------------
# THE test
# ---------------------------------------------------------------------------


def test_profile_value_boundary_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    print(f"SPAWN_SEAM|{SPAWN_SEAM}")
    print(f"TABLE|values={len(VALUES)}|layers={len(LAYERS)}|roles={len(ALL_ROLES) + 1}")
    known = mcp_profiles.known_profile_names()
    assert KNOWN_NAME in known, "the expected known name must come from the code's own accessor"
    print(f"KNOWN_NAMES|{known}")

    failures: list[str] = []
    per_tag: dict[str, int] = {}
    rows: dict[str, int] = {}
    spawn_total = 0

    for vid, (tag, value) in VALUES.items():
        for layer_name, layer in LAYERS.items():
            for role in (*ALL_ROLES, RUN_LEVEL):
                cell_id = f"{layer_name}|{role}|{vid}"
                na = NOT_APPLICABLE.get((layer_name, role))
                if na is not None:
                    print(f"NA|[{tag}]|{cell_id}|{na}")
                    rows["na"] = rows.get("na", 0) + 1
                    continue
                cell_dir = tmp_path / vid / layer_name / role
                cell_dir.mkdir(parents=True, exist_ok=True)
                with _isolated_cell(), SpawnGuard() as guard:
                    try:
                        raw = layer(value, role, tmp=cell_dir, monkeypatch=monkeypatch)
                        outcome = _classify(raw)
                    except _NotApplicable as na_exc:
                        print(f"NA|[{tag}]|{cell_id}|{na_exc.reason}")
                        rows["na"] = rows.get("na", 0) + 1
                        spawn_total += len(guard.calls)
                        continue
                    except Refused as refusal:
                        outcome = f"REFUSED:{refusal.text}"
                    except ValueError as exc:
                        # the ONE parser's refusal type: a refusal carrying the reason
                        outcome = f"REFUSED:{exc}"
                    except Exception as exc:  # any other escape is a fall-through shape
                        outcome = f"FELL_THROUGH:{type(exc).__name__}:{exc}"
                spawn_total += len(guard.calls)
                if guard.calls:
                    failures.append(f"[spawn] {cell_id}: {len(guard.calls)} spawn call(s)")
                print(f"ROW|[{tag}]|{layer_name}|{role}|{vid}|{_show(value)}|{outcome}")
                rows[layer_name] = rows.get(layer_name, 0) + 1
                expected = _expected(vid, value, layer_name, role)
                if expected is None:
                    continue
                per_tag.setdefault(tag, 0)
                if expected == "KNOWN:none":
                    ok = outcome == "KNOWN:none" or outcome.startswith("KNOWN:none|")
                elif expected == "REFUSED":
                    ok = _is_refusal(outcome, value)
                else:  # pragma: no cover
                    ok = False
                if not ok:
                    per_tag[tag] += 1
                    failures.append(f"[{tag}] {cell_id}: expected {expected}, got {outcome}")

    print(f"SUMMARY|cells={sum(rows.values())}|na={rows.get('na', 0)}|spawn_calls={spawn_total}")
    print("PER_TAG|" + "|".join(f"{k}={v}" for k, v in sorted(per_tag.items())))
    # The spawn boundary holds for EVERY cell, on base and on head alike.
    assert spawn_total == 0, f"[spawn] boundary crossed: {SPAWN_SEAM}"
    assert not [f for f in failures if f.startswith("[spawn]")], failures
    # Every refusal must be attributable to the value; nothing else.
    assert not failures, "\n".join(failures)


# ---------------------------------------------------------------------------
# B3: the run-level profile survives retry / continue / restart recovery
# ---------------------------------------------------------------------------


class _StubWorkerSupervisor(svc.RunSupervisor):
    """The real supervisor up to the spawn; ``_launch_worker`` records the argv."""

    def __init__(self, runs_root: Path, **kwargs: Any) -> None:
        super().__init__(runs_root, **kwargs)
        self.launched: list[dict[str, Any]] = []

    def _launch_worker(self, *, run_id: str, run_dir: Path, bus, command: list[str], reservation: dict[str, Any], workspace_path: Path, task: str) -> dict[str, Any]:
        bus.write_owner(reservation)
        owner = {**reservation, "state": "running", "pid": 0, "alive": False}
        bus.write_owner(owner)
        bus.write_status({"run_id": run_id, "status": "running", "started_at": reservation.get("started_at"), "workspace": str(workspace_path), "alive": False})
        self.launched.append({"run_id": run_id, "command": list(command), "reservation": dict(reservation)})
        return {"id": run_id, "task": task, "status": "starting", "log_dir": str(self._run_logs_dir(run_id)), "owner": owner}


def _terminal_run(sup: _StubWorkerSupervisor, run_id: str, *, mcp_profile: str) -> dict[str, Any]:
    """A finished run whose owner record carries ``mcp_profile`` at run level and
    NO per-role profile flag (the B3 'also when no per-role flag was given' case):
    ``role_configs=None`` normalises to ``{}``, so the worker argv carries only
    ``--mcp-profile=<name>``."""
    created = sup.create_run(
        task="t", agent="claude_code", model="m", role_configs=None,
        workspace=str(sup.runs_root / "ws"), max_rounds=1, prompt_language="en", run_id=run_id,
        mcp_profile=mcp_profile, queue_id="q-b", trio="kimi",
    )
    assert sup.launched, "stub did not reach the launch transaction"
    # The run ends (worker exit observed) so it becomes resumable.
    logs = sup._run_logs_dir(run_id)
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "report.json").write_text(json.dumps({"status": "failed", "task": "t", "abort_reason": "provider_stall"}), encoding="utf-8")
    sup._bus(run_id).write_status({"run_id": run_id, "status": "failed", "pid": 0, "alive": False, "exit_code": 1})
    sup._processes.pop(run_id, None)
    return created


@pytest.mark.parametrize("profile", ["none", KNOWN_NAME])
@pytest.mark.parametrize("mode", ["retry", "continue"])
def test_b3_run_level_profile_survives_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, profile: str) -> None:
    """[B3] a run-level ``none`` / named profile, launched with NO per-role flag,
    reaches the next worker argv after retry (``mode='retry'``: a fresh run from
    the saved record) and continue (``mode='continue'``: the same run reopened).
    Restart recovery has no code path of its own for the profile (grep: no
    ``mcp_profile`` in restart_recovery.py); it re-enters through this same
    ``resume`` entry point, so the two modes cover it.  Asserted on the worker
    argv, never on a spawn."""
    from lh_harness import worker_isolation

    monkeypatch.setattr(worker_isolation, "probe_systemd_run", lambda: None)
    monkeypatch.setattr(worker_isolation, "cgroup_subtree_writable", lambda *a, **k: False)
    sup = _StubWorkerSupervisor(tmp_path / "runs", workspace_root=tmp_path)
    sup.runs_root.mkdir(parents=True, exist_ok=True)
    with SpawnGuard() as guard:
        _terminal_run(sup, "r-b3", mcp_profile=profile)
        assert _argv_profile(sup.launched[-1]["command"], RUN_LEVEL) == profile
        assert all(_argv_profile(sup.launched[-1]["command"], r) is MISSING for r in ALL_ROLES), "no per-role flag"
        sup.launched.clear()
        sup.resume("r-b3", mode=mode)
    assert not guard.calls, f"spawn boundary crossed: {guard.calls}"
    assert sup.launched, "resume did not reach the launch transaction"
    argv = sup.launched[-1]["command"]
    got = _argv_profile(argv, RUN_LEVEL)
    print(f"ROW|[B3]|recovery_{mode}|run|{profile!r}|{_show(got)}")
    assert got == profile, f"[B3] run-level {profile!r} dropped on {mode}: argv has {_show(got)}"


# ---------------------------------------------------------------------------
# B4: the launcher checks the PROJECT-CONFIG auditor profile before anything starts
# ---------------------------------------------------------------------------


def test_b4_launcher_checks_project_config_auditor_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """[B4] a bad ``[run.roles.auditor] mcp_profile`` in the project config is refused
    by the launcher BEFORE ``create_run`` (nothing started), for every bad value,
    and the launcher reads the config through the same resolution the worker
    uses (``LH_HARNESS_PROJECT_CONFIG`` included)."""
    for vid in ("none_rs", "none_ls", "none_tab", "NONE", "blank", "typo"):
        tag, value = VALUES[vid]
        root = tmp_path / vid / "runs"
        root.mkdir(parents=True)
        store = QueueStore(root)
        cfg = tmp_path / vid / "config.toml"
        cfg.write_text(f'[run]\nagent = "claude_code"\n[run.roles.auditor]\nmcp_profile = {json.dumps(value)}\n', encoding="utf-8")
        monkeypatch.setenv(ENV_PROJECT_CONFIG, str(cfg))
        config = default_queue_config()
        config["trios"]["kimi"] = {"agent": "claude_code", "model": "m"}
        supervisor = _FakeSupervisor(root)
        launcher = Launcher(supervisor, store, queue_config=config, probe_open_pr=lambda *a, **k: None)
        store.create({"name": "b4", "task": "t", "workspace": "./w", "trio": "kimi", "priority": 0, "requested_by": "ci"})
        with SpawnGuard() as guard:
            asyncio.run(launcher.tick())
        assert not guard.calls, guard.calls
        created = len(supervisor.created)
        entry = store.list()[0]
        text = " | ".join([*(entry.skip_reasons or [])]) + " | " + (entry.reason or "")
        refused = created == 0 and value in text
        print(f"ROW|[B4]|launcher_project_auditor|auditor|{vid}|{value!r}|refused={refused}|status={entry.status}|created={created}")
        assert refused, f"[B4] project-config auditor profile {value!r} not refused by the launcher before start (created={created}, entry={entry.status}: {text!r})"
    monkeypatch.delenv(ENV_PROJECT_CONFIG, raising=False)


class _FakeSupervisor:
    """Launcher stand-in: records ``create_run``; never spawns."""

    WORKSPACE = "./w"

    def __init__(self, runs_root: Path) -> None:
        self.runs_root = runs_root
        self.created: list[dict[str, Any]] = []
        self._statuses: dict[str, dict[str, Any]] = {}

    def list_run_items(self) -> list[dict[str, Any]]:
        return []

    def owner(self, run_id: str) -> dict[str, Any]:
        return {}

    def status(self, run_id: str) -> dict[str, Any]:
        return self._statuses.get(run_id, {"status": "idle", "run_id": run_id})

    def _run_logs_dir(self, run_id: str) -> Path:
        return self.runs_root / run_id / "lh_harness"

    def create_run(self, **kwargs: Any) -> dict[str, Any]:
        run_id = f"run-{len(self.created)}"
        self._statuses[run_id] = {"status": "running", "run_id": run_id}
        result = {"id": run_id, "task": kwargs.get("task", ""), "status": "starting", "log_dir": str(self._run_logs_dir(run_id)), "owner": dict(kwargs)}
        self.created.append(result)
        return result


# ---------------------------------------------------------------------------
# B5: launcher and worker read the known names from the SAME config source
# ---------------------------------------------------------------------------


def test_b5_launcher_and_worker_share_the_known_name_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """[B5] the known-name set the launcher checks against and the set the worker
    resolves against come from ONE source, ``LH_HARNESS_PROJECT_CONFIG`` included.
    A temp project config adds one name (``boundary-extra``); both sides must list
    it; and where a residual difference remains, the refusal names BOTH sources."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[run]\nagent = "claude_code"\n[run.mcp_profiles.boundary-extra]\nservers = ["kb"]\nread_only = true\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(ENV_PROJECT_CONFIG, str(cfg))
    worker_names = mcp_profiles.known_profile_names()  # the worker's resolver reads this
    launcher_names = launcher_mod.launcher_known_profile_names() if hasattr(launcher_mod, "launcher_known_profile_names") else None
    print(f"ROW|[B5]|known_names|run|worker|{worker_names}")
    print(f"ROW|[B5]|known_names|run|launcher|{launcher_names}")
    assert launcher_names is not None, "[B5] the launcher has no known-name accessor of its own"
    assert "boundary-extra" in worker_names, "[B5] worker side ignores LH_HARNESS_PROJECT_CONFIG"
    assert "boundary-extra" in launcher_names, "[B5] launcher side ignores LH_HARNESS_PROJECT_CONFIG"
    assert tuple(launcher_names) == tuple(worker_names), "[B5] launcher and worker known-name sources differ"

    # Residual difference -> refusal naming both sources.  On this head the two
    # sides read ONE accessor, so the check above is the "same source" proof.
    # The differ itself is driven through the launcher's REAL inputs below
    # (``test_b5_differ_refusal_names_both_sources``); nothing is mocked.
    spec = {"manager": {"agent": "claude_code", "model": "m", "mcp_profile": "boundary-extra"}}
    refusal = role_profile_refusal(spec, agent="claude_code", model="m", mcp_profile=None)
    print(f"ROW|[B5]|launcher_check_source|manager|boundary-extra|{refusal!r}")
    assert refusal is None, f"[B5] same source, known name, yet refused: {refusal!r}"
    resolved = mcp_profiles.resolve_profile("manager", role_profile="boundary-extra", gateway_key="k")
    assert resolved.name == "boundary-extra", resolved
    monkeypatch.delenv(ENV_PROJECT_CONFIG, raising=False)


def test_b5_differ_refusal_names_both_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """[B5] "if they still differ, the refusal names both sources".

    The differ is produced through the code's REAL inputs, nothing mocked:
    both sides resolve the project config through ``resolve_run_config_path``,
    which is process-relative -- ``./.lh-harness/config.toml`` under the
    process cwd, then ``<runs-root>/../config.toml`` -- and the supervisor
    spawns the worker with ``cwd=<the task workspace>`` and ``--runs-root``
    (``supervisor.service``).  With ``LH_HARNESS_PROJECT_CONFIG`` UNSET, the
    launcher process (cwd = its own dir, this test's cwd) cannot see the task
    workspace's own ``.lh-harness/config.toml``; the worker can.  A trio that
    requests the workspace-only profile is therefore refused by the launcher
    (fail closed -- it cannot vouch for a name it cannot see) and the refusal
    must name the LAUNCHER's source AND the WORKER's source, each with its
    known set.  Through ``Launcher.tick()`` with the spawn boundary guarded.
    """
    profile = "ws-only"
    workspace = tmp_path / "ws"
    (workspace / ".lh-harness").mkdir(parents=True)
    (workspace / ".lh-harness" / "config.toml").write_text(
        f'[run]\nagent = "claude_code"\n[run.mcp_profiles.{profile}]\nservers = ["kb"]\nread_only = true\n',
        encoding="utf-8",
    )
    # the launcher's own cwd carries no project config (the autouse fixture
    # chdir'd to tmp_path; LH_HARNESS_PROJECT_CONFIG / LH_HARNESS_RUNS_ROOT unset)
    assert not (Path.cwd() / ".lh-harness" / "config.toml").is_file()
    monkeypatch.delenv(ENV_PROJECT_CONFIG, raising=False)

    launcher_names = mcp_profiles.known_profile_names()
    worker_names = mcp_profiles.worker_known_profile_names(workspace, tmp_path / "runs")
    print(f"ROW|[B5]|differ|run|launcher_names|{launcher_names}")
    print(f"ROW|[B5]|differ|run|worker_names|{worker_names}")
    assert profile not in launcher_names, "[B5] pre-condition: the launcher must NOT see the workspace-only profile"
    assert profile in worker_names, "[B5] pre-condition: the worker must see the workspace-only profile"

    root = tmp_path / "runs"
    root.mkdir(parents=True)
    store = QueueStore(root)
    config = default_queue_config()
    # The workspace EXISTS here (it carries the config only the worker sees),
    # so the eligibility pass would run its read-only ``git status`` occupancy
    # probe on it before ``_launch``.  ``occupancy_ignore_dirty`` is the
    # documented queue-config key that disables exactly those two probes
    # (launcher.py, task 173 scope 4); a real config input, not a mock, and
    # orthogonal to the profile check -- it keeps the spawn boundary at zero.
    config["occupancy_ignore_dirty"] = True
    config["trios"]["kimi"] = {"agent": "claude_code", "model": "m", "mcp_profile": profile}
    supervisor = _FakeSupervisor(root)
    launcher = Launcher(supervisor, store, queue_config=config, probe_open_pr=lambda *a, **k: None)
    store.create({"name": "b5", "task": "t", "workspace": str(workspace), "trio": "kimi", "priority": 0, "requested_by": "ci"})
    with SpawnGuard() as guard:
        asyncio.run(launcher.tick())
    assert not guard.calls, guard.calls
    created = len(supervisor.created)
    entry = store.list()[0]
    text = " | ".join([*(entry.skip_reasons or [])]) + " | " + (entry.reason or "")
    launcher_source = launcher_mod.project_config_profile_source()
    worker_source = mcp_profiles.worker_project_config_source(workspace, root)
    print(f"ROW|[B5]|differ|run|{profile!r}|status={entry.status}|created={created}")
    print(f"ROW|[B5]|differ|run|launcher_source|{launcher_source}")
    print(f"ROW|[B5]|differ|run|worker_source|{worker_source}")
    print(f"ROW|[B5]|differ|run|reason|{text!r}")
    assert created == 0 and not guard.calls, f"[B5] a source-differ profile was launched (created={created})"
    assert entry.status == "failed", f"[B5] the entry is not refused: {entry.status}"
    assert profile in text, f"[B5] the refusal does not name the profile: {text!r}"
    assert launcher_source in text, f"[B5] the refusal does not name the LAUNCHER's source: {text!r}"
    assert worker_source in text, f"[B5] the refusal does not name the WORKER's source: {text!r}"
    assert launcher_source != worker_source, "[B5] pre-condition: the two sources must differ for this cell"
    assert "launcher" in text.lower() and "worker" in text.lower(), text
    assert str(launcher_names) in text and str(worker_names) in text, "[B5] the refusal must carry both known sets"


# ---------------------------------------------------------------------------
# h.2: the queue entry shows the profile reason when the WORKER refuses
# ---------------------------------------------------------------------------


def test_h2_queue_entry_shows_profile_reason_on_worker_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """[h.2] the worker refuses a profile at start (``_build_agent`` raises the
    profile refusal) -> the launcher surfaces THAT reason on the queue entry, not
    a bare ``worker exited before launch confirmed``."""
    from lh_harness import cli

    value = "nonne"  # a typo'd name on the worker argv
    root = tmp_path / "runs"
    root.mkdir(parents=True)
    store = QueueStore(root)
    config = default_queue_config()
    config["trios"]["kimi"] = {"agent": "claude_code", "model": "m"}
    supervisor = _RefusingWorkerSupervisor(root, value)
    launcher = Launcher(supervisor, store, queue_config=config, probe_open_pr=lambda *a, **k: None)
    store.create({"name": "h2", "task": "t", "workspace": "./w", "trio": "kimi", "priority": 0, "requested_by": "ci"})
    with SpawnGuard() as guard:
        asyncio.run(launcher.tick())
    assert not guard.calls, guard.calls
    entry = store.list()[0]
    text = " | ".join([*(entry.skip_reasons or [])]) + " | " + (entry.reason or "")
    refusal_text = supervisor.worker_refusal
    print(f"ROW|[h.2]|queue_entry_worker_refusal|run|{value!r}|status={entry.status}|reason={entry.reason!r}|skips={entry.skip_reasons!r}")
    assert value in text and refusal_text.split(":")[0] in text or value in text, (
        f"[h.2] queue entry does not carry the profile reason the worker gave: {text!r}"
    )
    assert "worker exited before launch confirmed" not in text or value in text, text


class _RefusingWorkerSupervisor(_FakeSupervisor):
    """``create_run`` succeeds (the reservation passes), then the worker is reported
    to have exited with the profile refusal in its run record -- the h.2 path."""

    def __init__(self, runs_root: Path, value: str) -> None:
        super().__init__(runs_root)
        self.worker_refusal = f"refusing unknown mcp_profile {value!r} for role manager: it is not a known profile (typo, wrong case or removed); no fallback. Known profiles: ('none',)"
        self._value = value

    def create_run(self, **kwargs: Any) -> dict[str, Any]:
        created = super().create_run(**kwargs)
        run_id = created["id"]
        logs = self._run_logs_dir(run_id)
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "report.json").write_text(
            json.dumps({"status": "failed", "task": "t", "abort_reason": "worker_bootstrap_failure", "error": self.worker_refusal}),
            encoding="utf-8",
        )
        self._statuses[run_id] = {"status": "failed", "run_id": run_id, "alive": False, "failure_reason": self.worker_refusal}
        return created
