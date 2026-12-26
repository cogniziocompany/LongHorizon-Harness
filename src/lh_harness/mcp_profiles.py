from __future__ import annotations

import dataclasses
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    tomllib = __import__("tomllib")
except ModuleNotFoundError:
    tomllib = __import__("tomli")  # type: ignore[no-redef]

# The MCP gateway is the cognizioware LiteLLM MCP endpoint.  The public prod
# URL is the default; the LAN alias is available for on-prem deployments.
# The trailing slash is mandatory for the Streamable-HTTP gateway.
MCP_PROD_GATEWAY_URL = "https://litellm-gateway-api.cognizioware.com/mcp/"
MCP_LAN_GATEWAY_URL = "http://192.168.21.161:4000/mcp/"

_MCP_USER_PROFILES_FILE = "mcp_profiles.json"

# Graphify registration (task: graphify in every run).  The graphify MCP server
# already exists on the gateway behind aliases `graphify` (live) and
# `graphifyuat` (UAT, e.g. CT204/CT100/chat-uat).  Every run that registers with
# fleet-admin over the existing gateway key gets graphify added to its profile -
# no new channel, no new key.
GRAPHIFY_LIVE = "graphify"
GRAPHIFY_UAT = "graphifyuat"
# The built-in profile name used when a run has no explicit MCP profile.
GRAPHIFY_PROFILE = "graphify"
GRAPHIFY_PREAMBLE = (
    "Before editing, query graphify (graphify-query_graph, or graphifyuat-* for "
    "UAT targets) for the affected files."
)

# UAT-targeting task text: CT204, CT100, chat-uat, chat.uat.
# Word-bounded so "CT2040" or "CT1000" never match.
_GRAPHIFY_UAT_TASK_RE = re.compile(
    r"(?i)(?<![0-9A-Za-z])(?:CT204|CT100|chat-uat|chat\.uat)(?![0-9A-Za-z])"
)

# Built-in profile aliases.  These are the gateway's real `general_settings.mcp_aliases`
# (cognizioware-mcp-tools infrastructure/litellm-config.yaml, verified 2026-09-07) — dash-free
# on purpose (LiteLLM splits tool names on the first dash) — plus `langfuse_mcp`, which has no
# alias.  The gateway cannot scope a server to read-only; "audit" therefore lists only servers
# whose tools are inherently non-mutating (kb, guides, skills, memory, langfuse).
_BUILTINS: dict[str, dict[str, Any]] = {
    "none": {
        "description": "No MCP servers; disables generated per-role MCP config.",
        "servers": (),
        "read_only": True,
    },
    "audit": {
        "description": "Read-only audit tooling: kb, gateway guides/skills, hivemind memory, langfuse.",
        "servers": ("kb", "guides", "skills", "memory", "langfuse_mcp"),
        "read_only": True,
    },
    "default": {
        "description": "Audit + github, youtrack, ssh.",
        "servers": (
            "kb",
            "guides",
            "skills",
            "memory",
            "langfuse_mcp",
            "github",
            "youtrack",
            "ssh",
        ),
        "read_only": False,
    },
    "ops": {
        "description": "Default + hydra/fleet + proxmox hosts (pct/docker control).",
        "servers": (
            "kb",
            "guides",
            "skills",
            "memory",
            "langfuse_mcp",
            "github",
            "youtrack",
            "ssh",
            "hydra",
            "hydrafleet",
            "proxmoxptait01",
            "proxmoxptait07",
            "proxmoxcorsairai300",
        ),
        "read_only": False,
    },
    "full": {
        "description": "No gateway allow-list header; all configured servers permitted.",
        "servers": None,
        "read_only": False,
    },
    "graphify": {
        "description": "Graphify read-only graph tooling on the gateway (live + UAT aliases).",
        "servers": (GRAPHIFY_LIVE, GRAPHIFY_UAT),
        "read_only": True,
    },
}


@dataclass(frozen=True)
class McpProfile:
    """A resolved MCP profile for one run/role combination."""

    name: str
    description: str
    servers: tuple[str, ...] | None
    read_only: bool
    source: str
    reason: str = ""

    def is_none(self) -> bool:
        return self.name == "none" or self.servers == ()


def _state_root() -> Path:
    """Return the harness state root, defaulting to ~/.lh-harness."""
    env_root = os.environ.get("LH_HARNESS_STATE_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path.home() / ".lh-harness"


def _normalise_gateway_url(url: str | None) -> str:
    """Resolve gateway URL aliases and enforce a trailing slash."""
    if url is None:
        return MCP_PROD_GATEWAY_URL
    text = str(url).strip()
    if not text:
        return MCP_PROD_GATEWAY_URL
    if text == "lan":
        return MCP_LAN_GATEWAY_URL
    if not text.endswith("/"):
        text += "/"
    return text


GATEWAY_KEY_ENV = "LH_HARNESS_MCP_GATEWAY_KEY"
#: ``LH_HARNESS_MCP_GATEWAY_KEY_<ROLE>`` overrides the shared key for one role
#: (``_AUDITOR``, ``_EXECUTOR``, ``_MANAGER``, or an internal role name such as
#: ``_CLI_AUDITOR``).  A role-specific key reaches only that role's rendered
#: config and child environment; see :func:`scrub_foreign_gateway_keys`.
ROLE_GATEWAY_KEY_PREFIX = GATEWAY_KEY_ENV + "_"


def role_gateway_key_env_names(role: str | None) -> tuple[str, ...]:
    """The role-specific key variables for ``role``, most specific first."""
    if not role:
        return ()
    names: list[str] = []
    for candidate in (role, _public_role(role)):
        suffix = re.sub(r"[^A-Z0-9]+", "_", str(candidate).upper()).strip("_")
        if not suffix:
            continue
        name = ROLE_GATEWAY_KEY_PREFIX + suffix
        if name not in names:
            names.append(name)
    return tuple(names)


def _env_value(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def gateway_key_env_name(role: str | None = None) -> str:
    """The variable that supplies ``role``'s gateway key (for env-name references).

    The most specific role variable that is set wins; otherwise the shared
    :data:`GATEWAY_KEY_ENV`.
    """
    for name in role_gateway_key_env_names(role):
        if _env_value(name) is not None:
            return name
    return GATEWAY_KEY_ENV


def _gateway_key(role: str | None = None) -> str | None:
    """Return the gateway key for ``role`` (or the shared key), or None if missing."""
    return _env_value(gateway_key_env_name(role))


def foreign_gateway_key_env_names(role: str | None, environ) -> tuple[str, ...]:
    """Role-specific key variables in ``environ`` that do NOT belong to ``role``."""
    own = set(role_gateway_key_env_names(role))
    return tuple(
        name
        for name in environ
        if str(name).startswith(ROLE_GATEWAY_KEY_PREFIX) and name not in own
    )


def role_has_own_gateway_key(role: str | None, environ) -> bool:
    """True when one of ``role``'s own ``LH_HARNESS_MCP_GATEWAY_KEY_<ROLE>`` is set."""
    return any(str(name) in environ for name in role_gateway_key_env_names(role))


def gateway_key_scrub_needed(environ) -> bool:
    """True when a role's child must get an explicitly scrubbed environment.

    That is whenever a role-specific key is in play: another role's key
    must not reach the child, and once the role's own key is selected the
    shared key is a foreign credential too.  With only the shared key set
    (the legacy single-key configuration) the environment needs no scrub.
    """
    return any(str(name).startswith(ROLE_GATEWAY_KEY_PREFIX) for name in environ)


def scrub_foreign_gateway_keys(environ, role: str | None) -> dict[str, str]:
    """Copy of ``environ`` holding only the gateway keys ``role`` may use.

    Every other role's ``LH_HARNESS_MCP_GATEWAY_KEY_*`` is removed.  When
    ``role`` has its own role-specific key, the shared
    ``LH_HARNESS_MCP_GATEWAY_KEY`` is removed too: the role then authenticates
    with its own key, and the shared key may be exactly what another role
    (the auditor, say) authenticates with, so it is a foreign credential.
    With no role, every role-specific key is removed and the shared key kept.
    """
    drop = set(foreign_gateway_key_env_names(role, environ))
    if role_has_own_gateway_key(role, environ):
        drop.add(GATEWAY_KEY_ENV)
    return {key: value for key, value in environ.items() if key not in drop}


def _extra_gateway_headers() -> dict[str, str]:
    """Parse optional extra headers from LH_HARNESS_MCP_GATEWAY_HEADERS_JSON."""
    raw = os.environ.get("LH_HARNESS_MCP_GATEWAY_HEADERS_JSON")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        str(key).strip(): str(value)
        for key, value in parsed.items()
        if isinstance(key, str) and isinstance(value, (str, int, float, bool))
    }


def _builtin_profile(name: str, *, reason: str = "built-in") -> McpProfile:
    spec = _BUILTINS[name]
    return McpProfile(
        name=name,
        description=spec["description"],
        servers=tuple(spec["servers"]) if spec["servers"] is not None else None,
        read_only=spec["read_only"],
        source="built-in",
        reason=reason,
    )


def _load_user_profiles() -> dict[str, McpProfile]:
    """Load user-level profiles from ~/.lh-harness/mcp_profiles.json."""
    path = _state_root() / _MCP_USER_PROFILES_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    profiles: dict[str, McpProfile] = {}
    for name, spec in data.items():
        if isinstance(name, str):
            _refuse_bad_profile_definition("user", name)
        if not isinstance(spec, dict) or not isinstance(name, str):
            continue
        servers = spec.get("servers")
        if servers is None:
            pass
        elif isinstance(servers, str):
            servers = tuple(part.strip() for part in servers.split(",") if part.strip())
        elif isinstance(servers, list):
            servers = tuple(str(item).strip() for item in servers if str(item).strip())
        else:
            continue
        profiles[name] = McpProfile(
            name=name,
            description=str(spec.get("description", "")),
            servers=servers,
            read_only=bool(spec.get("read_only", False)),
            source="user",
        )
    return profiles


def _refuse_bad_profile_definition(where: str, name: str) -> None:
    """Refuse a profile DEFINITION whose name could never be addressed as
    written, or would be addressed as something else (easybutt0n-440, B1/B2).

    A padded or blank name can never be requested -- the parser refuses the
    padded value, so the definition would be unreachable (B1/B2).  A name that
    differs from a built-in only by case (``NONE``, ``Default``, ``Audit``) is
    a wrong-case trap: the parser is case-sensitive, so ``none`` would resolve
    to the built-in while ``NONE`` silently names a different profile; the
    definition is refused rather than allowed to shadow by case.  Nothing is
    trimmed or re-cased -- the file is refused with the reason.
    """
    if name != name.strip(" \t\r\n\f\v") or any(ch.isspace() for ch in name) or not name:
        raise ValueError(
            f"refusing {where} mcp profile name {name!r}: a profile name must not carry leading, "
            "trailing or embedded whitespace, and must not be blank"
        )
    folded = name.lower()
    mimics = sorted(b for b in _BUILTINS if b.lower() == folded and b != name)
    if mimics:
        raise ValueError(
            f"refusing {where} mcp profile name {name!r}: it differs from the built-in profile "
            f"{mimics[0]!r} only by case; profile names are case-sensitive, so a request for "
            f"{mimics[0]!r} would resolve to the built-in and this definition would never be the one used"
        )
    # A definition one edit away from a built-in (``nonne``, ``auit``) is the
    # typo the fail-closed request refusal exists for: once it is defined, a
    # request that misspells ``none`` silently succeeds on a DIFFERENT profile
    # instead of being refused.  The definition is refused, naming the built-in.
    near = sorted(b for b in _BUILTINS if _one_edit_apart(name, b))
    if near:
        raise ValueError(
            f"refusing {where} mcp profile name {name!r}: it is one character away from the built-in "
            f"profile {near[0]!r}; a request misspelling {near[0]!r} would then resolve to this "
            f"definition instead of being refused as a typo. Choose a name that is not a near-miss"
        )


def _one_edit_apart(a: str, b: str) -> bool:
    """True when ``a`` becomes ``b`` with one insertion, deletion or substitution."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    if len(a) > len(b):
        a, b = b, a
    i = j = 0
    skipped = False
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
        elif skipped:
            return False
        else:
            skipped = True
            j += 1
    return True


def _load_project_profiles(path: Path | str | None) -> dict[str, McpProfile]:
    """Load project-level profiles from the project config [run.mcp_profiles.<name>].

    easybutt0n-440 (B5): with no explicit path the project config is resolved the
    same way every run default is (``config.resolve_run_config_path``), so
    ``LH_HARNESS_PROJECT_CONFIG`` is honoured here exactly as the worker's
    argparse defaults honour it.
    """
    if path is None:
        from .config import resolve_run_config_path

        path = resolve_run_config_path()
    source = Path(path)
    if not source.is_file():
        return {}
    try:
        with source.open("rb") as fh:
            payload = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    run = payload.get("run", {})
    if not isinstance(run, dict):
        return {}
    raw_profiles = run.get("mcp_profiles", {})
    if not isinstance(raw_profiles, dict):
        return {}
    profiles: dict[str, McpProfile] = {}
    for name, spec in raw_profiles.items():
        if isinstance(name, str):
            _refuse_bad_profile_definition("project", name)
        if not isinstance(spec, dict) or not isinstance(name, str):
            continue
        servers = spec.get("servers")
        if servers is None:
            pass
        elif isinstance(servers, str):
            servers = tuple(part.strip() for part in servers.split(",") if part.strip())
        elif isinstance(servers, list):
            servers = tuple(str(item).strip() for item in servers if str(item).strip())
        else:
            continue
        profiles[name] = McpProfile(
            name=name,
            description=str(spec.get("description", "")),
            servers=servers,
            read_only=bool(spec.get("read_only", False)),
            source="project",
        )
    return profiles


def _web_default_profile_entry(role: str | None = None) -> tuple[str, str | None]:
    """Read a web-default env profile name: ``(env name, raw value or None)``.

    Web-default envs are exposed for the public role names (manager, executor,
    auditor), not the internal sub-roles.  easybutt0n-440 (B1): the value is
    returned RAW -- never trimmed here -- so the parser refuses a padded name
    instead of silently accepting it.  An absent variable is unset.  A variable
    set to the empty string is ALSO unset for the environment only: ``VAR=``
    is the shell's spelling of "remove the setting" (it cannot carry null), and
    it was unset before this change; every other written value reaches the
    parser as written.
    """
    if role:
        public_role = _public_role(role)
        env_name = f"LH_HARNESS_WEB_DEFAULT_{public_role.upper()}_MCP_PROFILE"
        if env_name in os.environ:
            return env_name, os.environ[env_name] or None
    name = "LH_HARNESS_WEB_DEFAULT_MCP_PROFILE"
    if name in os.environ:
        return name, os.environ[name] or None
    return name, None


def _public_role(role: str) -> str:
    if role in {"gui_executor", "cli_executor"}:
        return "executor"
    if role in {"gui_auditor", "cli_auditor", "auditor_format_repair"}:
        return "auditor"
    if role == "final_response":
        return "manager"
    return role


def _default_profile_for_role(role: str) -> str:
    from .adapters.claude_permissions import is_auditor_role

    if role == "auditor":
        return "audit"
    if is_auditor_role(role):
        return "audit"
    return "default"


def known_profile_names(
    project_config_path: Path | str | None = None,
) -> tuple[str, ...]:
    """Every profile name this node knows: built-ins, then user, then project.

    easybutt0n-440: the fail-closed check (``unknown_profile_refusal``) and
    the refusal text both read this one list, so a refusal always names the
    same set the resolver would have accepted.  Order is stable (built-ins
    first, as declared), duplicates dropped.

    easybutt0n-440 (PR 286 review, B5): with no explicit path the project
    profiles are read from the ONE project-config resolution every other
    run default uses (``config.resolve_run_config_path``:
    ``LH_HARNESS_PROJECT_CONFIG``, then ``./.lh-harness/config.toml``, then
    the node-level file next to the runs root).  The launcher, the worker
    argv and the resolver therefore read the SAME source; before, this
    function hard-coded ``./.lh-harness/config.toml`` and silently ignored
    ``LH_HARNESS_PROJECT_CONFIG``.
    """
    names: list[str] = []
    for source in (
        _BUILTINS,
        _load_user_profiles(),
        _load_project_profiles(project_config_path),
    ):
        for name in source:
            if name not in names:
                names.append(name)
    return tuple(names)


def project_config_source() -> str:
    """Human-readable name of the project config the known names are read from.

    Names the variable when ``LH_HARNESS_PROJECT_CONFIG`` is set, so a refusal
    that names both sources (B5) can say where each side read from.
    """
    explicit = os.environ.get("LH_HARNESS_PROJECT_CONFIG", "").strip()
    if explicit:
        return f"project config LH_HARNESS_PROJECT_CONFIG={explicit}"
    return f"project config {_project_config_default_display()}"


def _project_config_default_display() -> str:
    try:
        from .config import resolve_run_config_path

        # absolute: a B5 refusal names two sources from two processes, and a
        # relative ``./.lh-harness/config.toml`` would not say WHICH one.
        return str(Path(resolve_run_config_path()).resolve())
    except Exception:  # noqa: BLE001 - display only
        return ".lh-harness/config.toml"


def worker_known_profile_names(
    workspace: Path | str,
    runs_root: Path | str | None = None,
) -> tuple[str, ...]:
    """The known-name set the WORKER of a launch will resolve against (B5).

    easybutt0n-440 (PR 286 review, B5, "if they still differ, the refusal
    names both sources"): both sides read ``known_profile_names``, which
    resolves the project config through ``config.resolve_run_config_path``.
    That resolution is PROCESS-relative -- ``LH_HARNESS_PROJECT_CONFIG``
    first, then ``./.lh-harness/config.toml`` relative to the process cwd,
    then ``<runs-root>/../config.toml`` from the process's own ``--runs-root``.
    The launcher and the worker are two processes: the supervisor spawns the
    worker with ``cwd=<the task workspace>`` and ``--runs-root=<runs root>``
    (``supervisor.service``), so with the env variable unset the two can
    legitimately resolve two different project configs.  This computes the
    worker's view from exactly those two inputs -- the same resolver, run
    under the worker's cwd and argv -- without spawning anything.  A caller
    that passes what the supervisor will pass gets the set the worker gets.
    """
    from .config import resolve_run_config_path

    explicit = os.environ.get("LH_HARNESS_PROJECT_CONFIG", "").strip()
    if explicit:
        # the explicit variable wins on both sides: one file, no difference
        return known_profile_names()
    argv = ["--runs-root", str(runs_root)] if runs_root is not None else []
    previous = os.getcwd()
    try:
        os.chdir(Path(workspace))
    except OSError:
        argv_only = resolve_run_config_path(argv)
        return known_profile_names(argv_only)
    try:
        # the resolution is cwd-relative (``./.lh-harness/config.toml``), so
        # the set is read while still under the worker's cwd -- the relative
        # path it returns is only meaningful there.
        return known_profile_names(resolve_run_config_path(argv))
    finally:
        os.chdir(previous)


def worker_project_config_source(
    workspace: Path | str,
    runs_root: Path | str | None = None,
) -> str:
    """Human-readable name of the project config the WORKER reads (B5 refusals).

    Same inputs as ``worker_known_profile_names``; the text names the
    variable when ``LH_HARNESS_PROJECT_CONFIG`` is set, else the file the
    worker's resolution picks.
    """
    from .config import resolve_run_config_path

    explicit = os.environ.get("LH_HARNESS_PROJECT_CONFIG", "").strip()
    if explicit:
        return f"project config LH_HARNESS_PROJECT_CONFIG={explicit}"
    argv = ["--runs-root", str(runs_root)] if runs_root is not None else []
    previous = os.getcwd()
    try:
        os.chdir(Path(workspace))
    except OSError:
        return f"project config {resolve_run_config_path(argv)}"
    try:
        # absolute, resolved under the worker's cwd (the resolution is relative)
        worker_path = Path(resolve_run_config_path(argv)).resolve()
    finally:
        os.chdir(previous)
    return f"project config {worker_path}"


#: The one wording an unknown-name refusal carries; ``source_differ_refusal``
#: recognises its own parser's refusal by it (never a caller's text).
_UNKNOWN_REFUSAL_MARKER = "it is not a known profile"


def source_differ_refusal(
    launcher_refusal: str,
    value: str,
    *,
    launcher_names: tuple[str, ...],
    worker_names: tuple[str, ...],
    launcher_source: str,
    worker_source: str,
) -> str:
    """Compose the B5 refusal when launcher and worker known-name sources differ.

    ``launcher_refusal`` is the parser's unknown-name refusal raised against the
    LAUNCHER's known-name set.  When the worker's set (computed from the
    worker's own inputs, ``worker_known_profile_names``) DOES know the name,
    the two sides read different config sources and the refusal names BOTH:
    the launcher's source and the worker's source, each with its own set.
    The entry is still refused (fail closed -- the launcher cannot vouch for a
    name it cannot see), but the operator now learns the two sources differ
    instead of reading a bare "unknown profile" for a profile that exists.
    When both sides refuse the name the original refusal is returned as is.
    """
    if _UNKNOWN_REFUSAL_MARKER not in launcher_refusal:
        return launcher_refusal
    if value not in worker_names or value in launcher_names:
        return launcher_refusal
    return (
        f"{launcher_refusal} "
        f"The worker would ACCEPT {value!r}: the launcher and the worker read different "
        f"config sources -- launcher: {launcher_source} (known profiles: {launcher_names}); "
        f"worker: {worker_source} (known profiles: {worker_names}). "
        "Set LH_HARNESS_PROJECT_CONFIG to one file so both sides read the same config, "
        "or add the profile to the launcher's config. No fallback; the entry is refused."
    )


def parse_profile_value(
    role: str,
    value: object,
    *,
    source: str,
    project_config_path: Path | str | None = None,
) -> str | None:
    """THE parser of a profile value (easybutt0n-440, PR 286 review B1/B2/B5).

    Every layer -- web API, supervisor, launcher, worker argv, project and
    user config, retry, continue, resume -- calls this one function and acts
    on exactly one of three outcomes:

      * ``None``  -- UNSET.  Only a missing field (``_UNSET``) or JSON
        ``None`` is unset.  Nothing else is.
      * a ``str`` -- a KNOWN profile name, returned byte for byte as written.
      * raises ``ValueError`` -- a REFUSAL carrying the reason.

    Refused, never trimmed, never defaulted: a padded name (any leading or
    trailing whitespace, tab included -- B1), a blank string, a list, a
    number, a boolean (B2), a typo, a wrong case.  Nothing that somebody
    wrote ever becomes ``default`` (or ``none``) by falling through.

    The literal ``default`` is a known built-in name and is returned as
    such -- it is NOT special-cased here; the caller decides what a known
    name means for its layer (the resolver treats it as the built-in
    ``default`` profile, as before).
    """
    if value is _UNSET or value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError(
            f"refusing mcp_profile {value!r} ({type(value).__name__}) for role {role} from {source}: "
            "a profile name must be a string; known profiles: none (no MCP servers) or a named profile"
        )
    if value != value.strip(" \t\r\n\f\v") or any(ch.isspace() for ch in value):
        raise ValueError(
            f"refusing mcp_profile {value!r} for role {role} from {source}: "
            "a profile name must not carry leading, trailing or embedded whitespace "
            "(padded names are refused, never trimmed); no fallback"
        )
    if not value:
        raise ValueError(
            f"refusing mcp_profile {value!r} for role {role} from {source}: "
            "a blank profile name is not 'not set'; only a missing field or null is unset. "
            "Write a known profile name or omit the field"
        )
    known = known_profile_names(project_config_path)
    if value not in known:
        raise ValueError(
            f"refusing unknown mcp_profile {value!r} for role {role} from {source}: "
            f"it is not a known profile (typo, wrong case or removed); "
            f"no fallback. Known profiles: {known}"
        )
    return value


#: The sentinel a caller passes for a MISSING field (distinct from JSON ``None``,
#: which is also unset -- both are, and nothing else is).
_UNSET = object()


def unknown_profile_refusal(
    role: str,
    requested: object,
    *,
    project_config_path: Path | str | None = None,
) -> str | None:
    """The fail-closed refusal for a requested profile value, else None.

    easybutt0n-440 (PR 286 review, CHANGES): a profile name requested for a
    role that is not a known profile -- a typo, a wrong case, a profile
    removed since the reservation -- must REFUSE, never be renamed to the
    built-in ``default`` / ``audit``.  A quiet fallback to a profile with
    tools is the worst failure for a trio that reads confidential client
    documents.  Wrong case is a refusal, not a silent correction: nothing
    here folds case.

    easybutt0n-440 (PR 286 review, B1/B2): the request goes through the ONE
    parser (``parse_profile_value``).  Only ``None`` (a missing field / JSON
    null) is "not set"; a blank string, a padded name, a list, a number or a
    boolean is a refusal.  The text names the role, the requested value and
    every known profile, and is the one wording the resolver, the supervisor,
    the launcher and the worker all surface.
    """
    try:
        parse_profile_value(role, requested, source="request", project_config_path=project_config_path)
    except ValueError as exc:
        return str(exc)
    return None


def list_available_profiles(
    project_config_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return all profile names visible on this node for GET /api/meta.

    The result never includes the gateway key.
    """
    builtin = [
        {
            "name": name,
            "description": spec["description"],
            "read_only": spec["read_only"],
            "source": "built-in",
        }
        for name, spec in _BUILTINS.items()
    ]
    user = _load_user_profiles()
    project = _load_project_profiles(project_config_path)
    seen = set(_BUILTINS)
    result = list(builtin)
    for source_label, profiles in (("user", user), ("project", project)):
        for name, profile in profiles.items():
            if name in seen:
                continue
            seen.add(name)
            result.append(
                {
                    "name": name,
                    "description": profile.description,
                    "read_only": profile.read_only,
                    "source": source_label,
                }
            )
    return result


def resolve_profile(
    role: str,
    *,
    run_profile: str | None = None,
    role_profile: str | None = None,
    config: dict[str, Any] | None = None,
    project_config_path: Path | str | None = None,
    allow_auditor_write_mcp: bool = False,
    gateway_key: str | None = None,
) -> McpProfile:
    """Resolve the effective MCP profile for a role using the precedence rules.

    Precedence (highest first):
      1. API/CLI role override (role_profile)
      2. API/CLI run-level override (run_profile)
      3. project config [run.roles.<role>] mcp_profile
      4. project config run.mcp_profile
      5. web-defaults env (per-role, then global)
      6. built-in defaults (manager/executor -> default; auditor -> audit)

    If LH_HARNESS_MCP_GATEWAY_KEY is missing, every non-none profile is
    coerced to "none" with reason "gateway key not configured".

    easybutt0n-440 (fail closed): a profile name REQUESTED for this role
    (``role_profile`` / ``run_profile``) that is not a known profile raises
    ``ValueError`` instead of falling through to the next candidate -- the
    built-in ``default`` / ``audit`` carry tools, and a quiet fallback to
    them is the worst failure for a trio that reads confidential documents.
    See ``unknown_profile_refusal``; "not set" and ``default`` are unchanged.

    easybutt0n-440 (PR 286 review, B1/B2): EVERY written candidate at EVERY
    precedence level -- the two overrides, both config spellings and the
    web-default env -- goes through the ONE parser (``parse_profile_value``).
    A refusal at any level raises; a candidate that reads as unset lets the
    next level decide; the built-in default applies only when NOTHING was
    written.  Nothing written ever becomes ``default`` (or ``none``) by
    falling through.
    """
    config = config or {}
    # easybutt0n-440 (B1/B2): every WRITTEN candidate goes through the ONE
    # parser first.  A refusal anywhere in the chain refuses the resolution --
    # a padded name, a blank, a list, a number or a boolean is never skipped
    # over to let the next candidate (or the built-in default) win.
    written: list[tuple[str, str]] = []  # (source label, raw value)
    if role_profile is not None:
        written.append((f"API/CLI role override for {role}", role_profile))
    if run_profile is not None:
        written.append(("API/CLI run-level override", run_profile))
    roles_config = config.get("roles", {}) if isinstance(config, dict) else {}
    if isinstance(roles_config, dict):
        role_config = roles_config.get(role, {})
        if isinstance(role_config, dict) and "mcp_profile" in role_config:
            written.append((f"config [run.roles.{role}]", role_config["mcp_profile"]))
    if isinstance(config, dict) and "mcp_profile" in config:
        written.append(("config run.mcp_profile", config["mcp_profile"]))
    # Per-role web-default takes precedence over global web-default.
    public_role = _public_role(role)
    env_name, env_value = _web_default_profile_entry(role)
    if env_value is None:
        env_name, env_value = _web_default_profile_entry(None)
    if env_value is not None:
        written.append((f"env {env_name}", env_value))

    user_profiles = _load_user_profiles()
    project_profiles = _load_project_profiles(project_config_path)
    all_profiles: dict[str, McpProfile] = {}
    for name in _BUILTINS:
        all_profiles[name] = _builtin_profile(name)
    for source, profiles in (("user", user_profiles), ("project", project_profiles)):
        for name, profile in profiles.items():
            all_profiles.setdefault(name, profile)

    resolved_name: str | None = None
    reason: str = ""
    for src, raw in written:
        name = parse_profile_value(role, raw, source=src, project_config_path=project_config_path)
        if name is None:
            continue  # unset: the next candidate in the precedence chain
        resolved_name = name
        reason = src
        break

    if resolved_name is None:
        resolved_name = _default_profile_for_role(role)
        reason = "built-in default"

    profile = all_profiles.get(resolved_name)
    if profile is None:
        profile = _builtin_profile(resolved_name)

    # If gateway key is missing, non-none profiles become none.
    effective_key = gateway_key if gateway_key is not None else _gateway_key(role)
    if not profile.is_none() and effective_key is None:
        return McpProfile(
            name="none",
            description=_BUILTINS["none"]["description"],
            servers=(),
            read_only=True,
            source="built-in",
            reason="gateway key not configured",
        )

    # Auditor roles must use read-only profiles unless explicitly allowed.
    from .adapters.claude_permissions import is_auditor_role

    if is_auditor_role(role) and not profile.read_only and not allow_auditor_write_mcp:
        raise ValueError(
            f"MCP profile {profile.name!r} is not read-only; auditor roles require a read-only profile. "
            "Set a read-only profile or set config allow_auditor_write_mcp = true."
        )

    return McpProfile(
        name=profile.name,
        description=profile.description,
        servers=profile.servers,
        read_only=profile.read_only,
        source=profile.source,
        reason=reason,
    )


def gateway_configured(role: str | None = None) -> bool:
    """Return whether a gateway key is configured (for ``role``, when given)."""
    return _gateway_key(role) is not None


def graphify_servers_for_task(task: str) -> tuple[str, ...]:
    """Return the graphify gateway aliases a task should request.

    Every task gets the live ``graphify`` alias; tasks that target the UAT
    environment (CT204, CT100, chat-uat / chat.uat) additionally get
    ``graphifyuat``.  Matching is case-insensitive and word-bounded so e.g.
    "CT2040" never matches CT204.
    """
    if _GRAPHIFY_UAT_TASK_RE.search(str(task or "")):
        return (GRAPHIFY_LIVE, GRAPHIFY_UAT)
    return (GRAPHIFY_LIVE,)


def with_graphify(profile: McpProfile, task: str) -> McpProfile:
    """Return ``profile`` with the task's graphify aliases added.

    The "full" profile (``servers is None``) is returned unchanged: it already
    permits every gateway server, so narrowing it would be a regression.
    For the built-in ``graphify`` profile, the servers are replaced with the
    per-task set (non-UAT tasks get only the live alias, UAT tasks get both).
    For all other profiles, the live/UAT aliases are appended to the existing
    allow-list while keeping original order and dropping duplicates.
    Graphify is read-only, so ``read_only`` never changes.
    """
    if profile.servers is None:
        return profile
    desired = graphify_servers_for_task(task)
    if profile.name == GRAPHIFY_PROFILE:
        return dataclasses.replace(profile, servers=desired)
    merged: list[str] = []
    for name in (*profile.servers, *desired):
        if name and name not in merged:
            merged.append(name)
    return dataclasses.replace(profile, servers=tuple(merged))


def render_mcp_config(
    profile: McpProfile,
    *,
    run_id: str,
    role: str,
    run_dir: str | Path,
    session_id: str,
    gateway_key: str | None = None,
) -> Path | None:
    """Render a per-role MCP config under <run_dir>/harness/mcp/<role>.mcp.json.

    Returns the generated path, or None for the "none" profile.  The file is
    written with mode 0600.  The Authorization header value is never logged.
    The key is ``role``'s own ``LH_HARNESS_MCP_GATEWAY_KEY_<ROLE>`` when set,
    else the shared key: another role's key never reaches this file.
    """
    if profile.is_none():
        return None

    key = gateway_key if gateway_key is not None else _gateway_key(role)
    if key is None:
        raise RuntimeError("cannot render MCP config without LH_HARNESS_MCP_GATEWAY_KEY")

    url = _normalise_gateway_url(os.environ.get("LH_HARNESS_MCP_GATEWAY_URL"))
    servers_header = ",".join(profile.servers) if profile.servers is not None else ""

    headers: dict[str, str] = {
        "Authorization": f"Bearer {key}",
        "x-mcp-servers": servers_header,
        "X-LH-Session": session_id,
    }
    headers.update(_extra_gateway_headers())

    data = {
        "mcpServers": {
            "cognizioware": {
                "type": "http",
                "url": url,
                "headers": headers,
            }
        }
    }

    target_dir = Path(run_dir) / "harness" / "mcp"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{role}.mcp.json"
    raw = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
    target.write_bytes(raw)
    try:
        target.chmod(0o600)
    except (OSError, NotImplementedError):
        pass
    return target


def redact_mcp_config_for_display(data: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of an MCP config with Authorization redacted."""
    import copy

    result = copy.deepcopy(data)
    servers = result.get("mcpServers", {})
    if isinstance(servers, dict):
        for server in servers.values():
            if isinstance(server, dict) and isinstance(server.get("headers"), dict):
                headers = server["headers"]
                if "Authorization" in headers:
                    headers["Authorization"] = "***REDACTED***"
    return result
