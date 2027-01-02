"""The worker's environment under model-only: a pure module.

Under model-only the worker's command is built from an EMPTY environment,
never from the service's own.  The worker holds a PLACEHOLDER key, talks to a
listener on the worker's own loopback, and imports three libraries from ONE
bound path.

This module is deliberately pure: it imports nothing from ``lh_harness`` (the
standard library only), it has no side effect at import, and it reads NO
environment and NO file.  The bound path arrives as an ARGUMENT because it is
a fact of the node that must never be written down in this repository.

Nothing here is wired into the adapter yet; the adapter keeps its command of
today, byte for byte.  A later job calls this module.
"""

from __future__ import annotations

import os
import re

#: The key the worker holds.  It is a PLACEHOLDER: the relay adds the real
#: credential on the worker's own loopback listener, so no key ever crosses
#: into the worker.
PLACEHOLDER: str = "relay-placeholder"

#: The sorted names of the environment a well-formed call returns, exactly
#: these ten and no other.
ENV_NAMES: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
    "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
    "CLAUDE_CODE_SKIP_PROMPT_HISTORY",
    "LH_HARNESS_CLAUDE_ROLE",
    "PYTHONPATH",
    "TMP",
    "TMPDIR",
)

# The listener is the worker's own loopback: the scheme, the host, the port
# and nothing else.  No path, no query, no fragment, no user info, no other
# host, no https, and no whitespace of any kind.
_LISTENER_RE = re.compile(r"\Ahttp://127\.0\.0\.1:([0-9]{1,5})\Z")

_MIN_PORT = 1024
_MAX_PORT = 65535


def _check_listener_url(listener_url: str) -> str:
    """Return the URL as given, or refuse it."""
    if not isinstance(listener_url, str):
        raise ValueError("listener_url must be a string")
    match = _LISTENER_RE.match(listener_url)
    if match is None:
        raise ValueError("listener_url must be http://127.0.0.1:<port> with nothing else")
    port = int(match.group(1))
    if not _MIN_PORT <= port <= _MAX_PORT:
        raise ValueError(f"listener_url port must be {_MIN_PORT}-{_MAX_PORT}")
    return listener_url


def _check_absolute_path(value: str, name: str) -> str:
    """Return the path AS GIVEN, or refuse it.

    Never expanded and never resolved: what a ``..`` in it means is the
    view's business, not this module's.
    """
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if not value:
        raise ValueError(f"{name} must not be empty")
    if not os.path.isabs(value):
        raise ValueError(f"{name} must be an absolute path")
    return value


def worker_env(
    listener_url: str,
    python_path: str,
    role: str,
    tmp_dir: str,
) -> dict[str, str]:
    """The environment of the worker under model-only.

    The dict is built FROM NOTHING: no source environment is scrubbed and no
    value is read from the process.  It holds exactly :data:`ENV_NAMES`, each
    value a plain string.

    ``ANTHROPIC_BASE_URL`` is the listener URL AS GIVEN -- the ``/v1`` rule
    belongs to the adapter, and the listener has no ``/v1``.  ``PYTHONPATH``
    is the bound path AS GIVEN.  ``HOME``, ``USER``, ``LOGNAME`` and ``TEMP``
    are absent: the launcher's identity is the launcher's, and a program that
    reads ``TEMP`` alone falls back to the system temp, which inside the view
    is the bound tmp.
    """
    url = _check_listener_url(listener_url)
    site = _check_absolute_path(python_path, "python_path")
    tmp = _check_absolute_path(tmp_dir, "tmp_dir")
    if not isinstance(role, str):
        raise ValueError("role must be a string")
    if not role:
        raise ValueError("role must not be empty")

    return {
        "ANTHROPIC_API_KEY": PLACEHOLDER,
        "ANTHROPIC_AUTH_TOKEN": PLACEHOLDER,
        "ANTHROPIC_BASE_URL": url,
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        "CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1",
        "LH_HARNESS_CLAUDE_ROLE": role,
        "PYTHONPATH": site,
        "TMP": tmp,
        "TMPDIR": tmp,
    }
