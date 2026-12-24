"""The ``on_finish`` option (easybutt0n-440).

A run that finishes normally opens the "Task complete. Continue the run?"
approval and waits for a person.  A machine caller that nobody watches waits
for hours, and its time limit then turns finished work into a failure.

``on_finish`` gives the caller a choice:

* ``"ask"`` -- the default, and the value a missing field takes.  The run
  opens the approval and waits for a person.  Today's behavior, unchanged.
* ``"end"`` -- the run closes itself when it finishes, without an approval.
  It must name the files it produced (``result_files``), so "finished" stays
  falsifiable.

This module holds the ENQUEUE side of that contract: the field validation,
the configuration that decides WHO may ask for "end", and the verified
signature that proves the request came from that caller.

Two rules shape the authorization, and both are deliberate:

1.  It is CONFIGURATION, not code.  The list of callers that may use "end"
    lives in ``[on_finish] end_allowed`` -- a table of its own.  The default
    is empty, so a deployment that says nothing lets NOBODY use "end": until
    an owner fills the list in, every run still asks.
2.  It never depends on ``[callers]``.  The presence of a ``[callers]`` table
    flips the task-174 per-caller scoping ON for the whole server, which
    would turn every plain bearer call into an anonymous 401.  So the "end"
    authorization follows the ``[asks.grants]`` pattern instead: it verifies
    a signature even while ``[callers]`` scoping is off, and it reads the
    secret from the conventional ``LH_HARNESS_CALLER_<NAME>_SECRET``.

A refused "end" is always a clear error.  It is NEVER silently downgraded to
"ask": a caller that asked for a self-closing run must learn that it did not
get one.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .caller_auth import (
    ANON_CALLER,
    end_caller_specs,
    verify_end_caller,
)
from .config import (
    PROJECT_CONFIG_PATH,
    ProjectConfigError,
    load_on_finish_end_allowed,
)

# The two allowed values.  "ask" is the default and today's behavior.
ON_FINISH_VALUES = ("ask", "end")
DEFAULT_ON_FINISH = "ask"

# result_files: 1..10 workspace-relative paths, each at most 200 characters.
RESULT_FILES_MIN = 1
RESULT_FILES_MAX = 10
RESULT_FILES_MAX_CHARS = 200


class OnFinishError(ValueError):
    """A refused ``on_finish`` request.

    Subclasses ``ValueError`` so the enqueue paths that already map a
    ``ValueError`` to 422 keep working unchanged; the message always names
    the problem.
    """


def config_path_for(runs_root: Any) -> Path:
    """Return the config file the ``[on_finish]`` table is read from.

    Same resolution the task-174 ``[callers]`` table uses: the project
    config next to the runs root (``<runs_root>/.lh-harness/config.toml``)
    when it exists, else the process's project config path.
    """
    if runs_root:
        candidate = Path(str(runs_root)) / ".lh-harness" / "config.toml"
        if candidate.is_file():
            return candidate
    return Path(PROJECT_CONFIG_PATH)


def load_end_allowed(runs_root: Any) -> list[str]:
    """Return the callers that may use ``on_finish = "end"``.

    The list is empty unless a config carries ``[on_finish] end_allowed``.
    A malformed table is a clear error, not a silent empty list: an operator
    who mistyped the table must learn about it instead of watching "end"
    enqueues disappear.
    """
    path = config_path_for(runs_root)
    try:
        return load_on_finish_end_allowed(path)
    except ProjectConfigError as exc:
        raise OnFinishError(str(exc)) from exc


def authorize_end(
    arguments: dict[str, Any],
    *,
    runs_root: Any,
    caller_configs: dict[str, dict[str, Any]] | None = None,
) -> tuple[str | None, str]:
    """Authorize an ``on_finish = "end"`` enqueue.

    Returns ``(verified_caller, "")`` when the request is authorized, and
    ``(None, reason)`` when it is not -- ``reason`` always names the problem
    so the caller can be told what to fix.

    The authorized identity is the VERIFIED one: the name whose signature
    checks out, never the text of ``requested_by`` or ``requester``.  A
    client that claims a name it cannot sign for is refused.
    """
    end_allowed = load_end_allowed(runs_root)
    if not end_allowed:
        return None, (
            "on_finish='end' is not available: no caller is listed in "
            "[on_finish].end_allowed"
        )
    specs = end_caller_specs(caller_configs, end_allowed)
    name, reason = verify_end_caller(
        arguments.get("caller"),
        arguments.get("caller_ts"),
        arguments.get("caller_sig"),
        specs,
        end_allowed,
    )
    if name == ANON_CALLER:
        return None, reason
    return name, ""


def authorize_end_headers(
    headers: Any,
    *,
    runs_root: Any,
    caller_configs: dict[str, dict[str, Any]] | None = None,
) -> tuple[str | None, str]:
    """Authorize an ``on_finish = "end"`` enqueue on the REST surface.

    The REST twin of :func:`authorize_end`: the identity arrives in the
    ``X-Harness-Caller`` / ``X-Harness-Timestamp`` / ``X-Harness-Signature``
    headers, and the same verified-name rule applies.
    """
    from .caller_auth import header_names

    names = header_names()
    return authorize_end(
        {
            "caller": headers.get(names["caller"]),
            "caller_ts": headers.get(names["timestamp"]),
            "caller_sig": headers.get(names["signature"]),
        },
        runs_root=runs_root,
        caller_configs=caller_configs,
    )
