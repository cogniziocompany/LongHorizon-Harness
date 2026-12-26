"""Rule-based redaction (MSCE B.11) applied to every text field before write.

The sink for experience traces is shared: run dirs are volumes on every node,
the fleet ingester walks them, and (post-ingest) trace text lands in
``hivemind_sessions.session_memories.metadata``. Everything under that sink
must be unreadable to a secret, so this module is the single choke point the
store calls before any write: :func:`redact_trace` covers every text field of
a ``TraceUnit`` (trace texts, rationales, role identities, error signatures,
repo/branch/workspace, tags, tool names, device identifiers).

Rules are deliberately regex-only and deterministic — no LLM call, no
network. The pattern set (per the task spec):

* bearer credentials — the ``Bearer`` authorization scheme followed by a
  token-length string (the lowercase phrase "bearer tokens rotate" is held to
  the same charset/length bar, so prose survives);
* ``sk-*`` style API keys (``sk-ant-…``, ``sk-proj-…``, ``sk-…``);
* GitHub token families (``ghp_*`` and siblings ``gho_/ghu_/ghs_/ghr_``, plus
  fine-grained ``github_pat_…``);
* PEM ``PRIVATE KEY`` blocks, also with the END cut off (body replaced, markers kept so a reader still
  sees a key was there);
* ``password=``/``passwd=`` assignments (key kept, value masked);
* unbroken hex strings of 32+ characters (API hashes, tokens, key material);
* the password in a URL (``scheme://user:<value>@host``), scheme, user and
  host kept; a shell reference such as ``${VAR}`` is a placeholder and stays;
  a user part longer than 256 characters is not recognized;
* JSON web tokens (``eyJ`` header, two or more dot-separated parts);
* Slack tokens (``xoxb-`` and siblings, ``xapp-``) and AWS key ids;
* known secret env var NAMES — whenever one of those names appears with an
  assignment (``NAME=value`` or ``NAME: value``), the value is masked.

Specific patterns run before the generic hex catch-all so a masked value is
never re-consumed. Redaction is idempotent: applying it twice changes
nothing extra. The generic env-name shapes in
``lh_harness.adapters.cli_agent.redact_secrets`` predate this module; this one
carries the MSCE-specific rules and the *known-names* list and is the one the
experience layer calls.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from .trace import TraceUnit

REDACTED = "***REDACTED***"

# Known secret env var NAMES (spec: the "known env-var NAMES list"). These are
# credentials this fleet's tooling legitimately puts in the environment; when
# log or report text echoes them as assignments, only the value is masked —
# the name itself is not secret.
SECRET_ENV_VAR_NAMES: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "KIMI_API_KEY",
    "MOONSHOT_API_KEY",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_AUTH_TOKEN",
    "CODEX_API_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "HF_TOKEN",
    "HUGGINGFACE_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "LH_HARNESS_WEB_TOKEN",
    "LH_HARNESS_MCP_GATEWAY_KEY",
    # Per-role overrides of the gateway key (LH_HARNESS_MCP_GATEWAY_KEY_<ROLE>):
    # the public role names, then the internal ones.
    "LH_HARNESS_MCP_GATEWAY_KEY_AUDITOR",
    "LH_HARNESS_MCP_GATEWAY_KEY_EXECUTOR",
    "LH_HARNESS_MCP_GATEWAY_KEY_MANAGER",
    "LH_HARNESS_MCP_GATEWAY_KEY_GUI_EXECUTOR",
    "LH_HARNESS_MCP_GATEWAY_KEY_CLI_EXECUTOR",
    "LH_HARNESS_MCP_GATEWAY_KEY_GUI_AUDITOR",
    "LH_HARNESS_MCP_GATEWAY_KEY_CLI_AUDITOR",
    "LH_HARNESS_MCP_GATEWAY_KEY_AUDITOR_FORMAT_REPAIR",
    "LH_HARNESS_MCP_GATEWAY_KEY_FINAL_RESPONSE",
    "MEMORY_MCP_TOKEN",
    "LITELLM_MASTER_KEY",
)

_QUOTED_OR_BARE_VALUE = r"(?:'[^'\n]*'|\"[^\"\n]*\"|[^\s]+)"

# PEM private key blocks: body replaced, BEGIN/END markers kept.
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"(-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----)(.*?)(-----END (?:[A-Z0-9]+ )?PRIVATE KEY-----)",
    re.DOTALL,
)
# The same block with its END cut off, as in an output that was truncated: see
# _mask_cut_private_keys.  A line break may be real or the two characters of a
# JSON string, and a line may carry the prefix ``>`` or ``|``.
_PRIVATE_KEY_BEGIN_RE = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----")
_LINE_BREAK = r"(?:[\s>|]|\\[nr])"
_KEY_HEADER_RES = (
    re.compile(rf"{_LINE_BREAK}+[A-Z][A-Za-z0-9-]*: [^\r\n\\]{{0,200}}(?=[\r\n]|\\[nr])"),  # a line of its own
    re.compile(rf"{_LINE_BREAK}+[A-Z][A-Za-z0-9-]*: [^\s\\]{{1,200}}"),  # everything on one line
)
_KEY_LINES_RE = re.compile(
    rf"{_LINE_BREAK}*[A-Za-z0-9+/]{{16,}}(?:{_LINE_BREAK}+[A-Za-z0-9+/]{{16,}})*"
    r"(?:(?:\r?\n|\\n)(?![A-Za-z0-9+/]+(?:=[^=\s]|:))[A-Za-z0-9+/]+)?={0,2}"
)
_PRIVATE_KEY_END_RE = re.compile(r"-----END (?:[A-Z0-9]+ )?PRIVATE KEY-----")


def _mask_private_key_blocks(value: str) -> str:
    """Mask every block, in linear time.

    Behind the last END marker no block can close.  Without this cut every
    BEGIN there scans to the end of the text for nothing: 8000 of them took
    6 seconds.
    """
    cut = 0
    for match in _PRIVATE_KEY_END_RE.finditer(value):
        cut = match.end()
    if not cut:
        return value
    return _PRIVATE_KEY_BLOCK_RE.sub(
        lambda match: f"{match.group(1)}\n{REDACTED}\n{match.group(3)}", value[:cut]
    ) + value[cut:]


def _mask_cut_private_keys(value: str) -> str:
    """Mask a key whose END marker is missing; call it after every other rule.

    Behind each marker: up to four header lines, then the base64 lines.  The
    steps are single matches one after the other, never one expression: as one,
    trailing spaces behind a header line took 8 seconds.  Prose behind a quoted
    marker has no run of 16 base64 characters there and stays.
    """
    parts, done = [], 0
    for begin in _PRIVATE_KEY_BEGIN_RE.finditer(value):
        if begin.end() <= done:
            continue
        # A header line is read to its end; when no key follows then, the key may
        # stand on the line of the header, so once more word by word.
        for rules in (_KEY_HEADER_RES, _KEY_HEADER_RES[1:]):
            position = begin.end()
            for _ in range(4):
                header = next(filter(None, (rule.match(value, position) for rule in rules)), None)
                if header is None:
                    break
                position = header.end()
            lines = _KEY_LINES_RE.match(value, position)
            if lines:
                break
        if lines:
            parts += [value[done:begin.end()], "\n", REDACTED]
            done = lines.end()
    return "".join(parts) + value[done:]


# Bearer scheme + token. The 8-char minimum and the token charset keep prose
# ("bearer tokens rotate daily" — "tokens" is 6 lowercase chars) from being
# mauled; real credentials are far longer and always match.
_BEARER_RE = re.compile(
    r"(?i)(\bbearer\b[ \t]*[:=]?[ \t]*[\"']?)([A-Za-z0-9][A-Za-z0-9._~+/=\"'-]{7,})"
)

_SK_KEY_RE = re.compile(r"(?<![\w-])sk-[A-Za-z0-9][A-Za-z0-9_-]{15,}")

_GITHUB_TOKEN_RE = re.compile(
    r"(?<![\w])(?:gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{20,})"
)

# Starts only where a run of name characters starts, looks once whether the run
# holds the word, then takes the run whole: one pass, also when the word repeats.
_PASSWORD_ASSIGNMENT_RE = re.compile(
    rf"(?i)((?<![a-z0-9_.-])(?=[a-z0-9_.-]*(?:password|passwd))[a-z0-9_.-]+\s*[=:]\s*){_QUOTED_OR_BARE_VALUE}"
)

_ENV_NAME_VALUE_RE = re.compile(
    r"(\b(?:"
    + "|".join(re.escape(name) for name in SECRET_ENV_VAR_NAMES)
    + rf")\b\s*[=:]\s*){_QUOTED_OR_BARE_VALUE}"
)

# Per-role gateway keys are open-ended: ``role_gateway_key_env_names`` builds
# ``LH_HARNESS_MCP_GATEWAY_KEY_<ROLE>`` for any internal role name, so a list
# of known names can never be complete.  This prefix rule masks the value of
# every such assignment; the word boundaries keep a name that merely contains
# the prefix (``MY_LH_HARNESS_MCP_GATEWAY_KEY_X``) an ordinary variable.
GATEWAY_KEY_NAME_PREFIX = "LH_HARNESS_MCP_GATEWAY_KEY"
_GATEWAY_KEY_NAME_PATTERN = rf"\b{re.escape(GATEWAY_KEY_NAME_PREFIX)}(?:_[A-Z0-9]+)*\b"
_GATEWAY_KEY_NAME_RE = re.compile(_GATEWAY_KEY_NAME_PATTERN)
_GATEWAY_KEY_ASSIGNMENT_RE = re.compile(
    rf"({_GATEWAY_KEY_NAME_PATTERN}\s*[=:]\s*){_QUOTED_OR_BARE_VALUE}"
)


def is_gateway_key_name(name: object) -> bool:
    """True when ``name`` is a ``LH_HARNESS_MCP_GATEWAY_KEY`` or ``..._<ROLE>`` variable."""
    return isinstance(name, str) and _GATEWAY_KEY_NAME_RE.fullmatch(name) is not None


# scheme://user:<value>@host. The value runs to the LAST "@" before a slash or a
# space, so a password that holds "@" leaves no rest behind. The scheme
# starts only where a run of its characters starts: linear on long text.
_URL_PASSWORD_RE = re.compile(
    r"(?i)((?<![a-z0-9+.-])[a-z0-9+.-]+://[^\s/@:]{0,256}:)"
    r"(?!(?:\$\{[a-z_][a-z0-9_]*\}|\$[a-z_][a-z0-9_]*)@|\[REDACTED)([^\s/]+)(@)"
)

_JWT_RE = re.compile(
    r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]+){0,3}"
)

_SLACK_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(?:xox[a-z]|xapp)-[A-Za-z0-9-]{10,}")

_AWS_KEY_ID_RE = re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])")

# Generic catch-all: unbroken hex of 32+ chars. Runs last.
_LONG_HEX_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])")


def redact_text(text: str) -> str:
    """Mask secrets in one string. Idempotent; never raises on str input."""
    value = str(text)
    if not value:
        return value
    value = _mask_private_key_blocks(value)
    value = _URL_PASSWORD_RE.sub(
        lambda match: f"{match.group(1)}{REDACTED}{match.group(3)}", value
    )
    value = _BEARER_RE.sub(lambda match: f"{match.group(1)}{REDACTED}", value)
    value = _JWT_RE.sub(REDACTED, value)
    value = _SLACK_TOKEN_RE.sub(REDACTED, value)
    value = _AWS_KEY_ID_RE.sub(REDACTED, value)
    value = _SK_KEY_RE.sub(REDACTED, value)
    value = _GITHUB_TOKEN_RE.sub(REDACTED, value)
    value = _PASSWORD_ASSIGNMENT_RE.sub(
        lambda match: f"{match.group(1)}{REDACTED}", value
    )
    value = _ENV_NAME_VALUE_RE.sub(lambda match: f"{match.group(1)}{REDACTED}", value)
    value = _GATEWAY_KEY_ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}{REDACTED}", value)
    value = _LONG_HEX_RE.sub(REDACTED, value)
    # Last on purpose: the values behind a key are masked by now, whatever this
    # rule takes of the words around them.
    return _mask_cut_private_keys(value)


def redact_value(value: Any) -> Any:
    """Recursively redact strings inside mappings/sequences; scalars pass through."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {
            redact_text(key) if isinstance(key, str) else key: redact_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        cleaned = [redact_value(item) for item in value]
        return tuple(cleaned) if isinstance(value, tuple) else cleaned
    return value


def redact_trace(unit: TraceUnit) -> TraceUnit:
    """Return a copy of ``unit`` with every text field redacted.

    Serialising through :meth:`TraceUnit.to_dict` and rebuilding keeps the
    absent/empty contract intact: fields the round never recorded stay absent
    rather than materialising as empty strings, and role/rationale/device
    fields are covered by the recursive value pass.
    """
    payload = redact_value(unit.to_dict())
    return TraceUnit(**payload)


def redact_texts(values: Sequence[str]) -> tuple[str, ...]:
    """Small batch helper for callers holding raw field text."""
    return tuple(redact_text(value) for value in values)
