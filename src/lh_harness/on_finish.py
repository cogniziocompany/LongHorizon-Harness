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

This module holds the whole contract: the ENQUEUE side (the field validation,
the configuration that decides WHO may ask for "end", and the verified
signature that proves the request came from that caller) and the RUN side (the
result-file check that decides whether a self-closing run really produced what
it said it produced).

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

import json
from dataclasses import dataclass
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

# The reasons a run with on_finish="end" can end FAILED with.  They are the
# contract's closed set: a run that finishes without asking either succeeds
# (its result files check out) or fails with one of these six reasons.
#
#   result_missing     a named result file does not exist (or is not a regular
#                      file inside the workspace)
#   result_invalid     a named result file exists but is empty, is a symlink,
#                      lies outside the workspace, is too big, or is a .json
#                      that does not parse
#   max_rounds         the round budget was exhausted
#   needs_input        the manager asked a question nobody was there to answer
#   needs_human        the manager reported it was blocked
#   repeated_failure   the manager was looping on failing rounds
#
# NONE of them is retryable.  A run that ends this way has already said what
# it could not do; a successor entry would repeat the same end.
END_REASONS = (
    "result_missing",
    "result_invalid",
    "max_rounds",
    "needs_input",
    "needs_human",
    "repeated_failure",
)

# The biggest a result file may be.  Above this the file is treated as
# invalid: a self-closing run must not leave a huge blob behind that nobody
# will ever read.
RESULT_FILE_MAX_BYTES = 20 * 1024 * 1024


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


# ---------------------------------------------------------------------------
# The RUN side: what a run with on_finish="end" must prove before it may end.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FinishPolicy:
    """What a run does when it finishes.

    ``mode`` is "ask" (the default) or "end".  ``result_files`` are the
    workspace-relative paths the run must have produced for "end" to be
    allowed to succeed.

    The policy is read from the DURABLE queue entry, not from memory: a run
    that is requeued, retried by the harness, or restarted between the
    enqueue and the launch reads the same values again, so "end" never
    degrades into "ask" halfway through.
    """

    mode: str = DEFAULT_ON_FINISH
    result_files: tuple[str, ...] = ()
    # The workspace the result files are resolved against.  It is NOT part
    # of the queue entry (the entry's workspace is the task's workspace, and
    # a run may be launched into a resolved copy of it), so the launcher
    # fills it in when it hands the policy to the run.
    workspace: str = ""

    @property
    def is_end(self) -> bool:
        return self.mode == "end"

    def summary(self) -> str:
        """The one short line that says WHY a run did not ask.

        Shown in the queue entry, the run snapshot and the web run view, so
        a person reading any of them sees the same thing: the mode, and the
        files a self-closing run promised to produce.
        """
        if not self.is_end:
            return f"on_finish={self.mode}"
        files = ", ".join(self.result_files) if self.result_files else "-"
        return f"on_finish={self.mode} result_files={files}"


def _read_field(source: Any, name: str) -> Any:
    """Read one field off a dataclass OR a plain dict.

    The finish policy is read from three different shapes: a ``QueueEntry``
    dataclass (the queue store), the durable owner record (a dict), and the
    run snapshot source (a dict).  A getter that only knew about dataclasses
    would silently read every dict as "ask" -- a run that was told to end
    would ask instead.
    """
    if isinstance(source, dict):
        return source.get(name)
    return getattr(source, name, None)


def finish_policy_from_entry(entry: Any) -> FinishPolicy:
    """Read the finish policy off a queue entry (or anything with the fields).

    An entry written before the fields existed reads back as "ask" -- today's
    behavior -- never as "end".  A malformed value is read as "ask" too: the
    policy is a promise about how to END, and a promise that cannot be read
    must not silently end a run without asking.

    The source may be a ``QueueEntry`` dataclass OR a plain dict (the durable
    owner record, the run snapshot source), so both attribute and item
    access are tried.
    """
    mode = _read_field(entry, "on_finish")
    if not isinstance(mode, str) or mode.strip() not in ON_FINISH_VALUES:
        mode = DEFAULT_ON_FINISH
    else:
        mode = mode.strip()
    raw = _read_field(entry, "result_files")
    files: list[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, str) and item.strip():
                files.append(item.strip())
    return FinishPolicy(mode=mode, result_files=tuple(files))


def finish_policy_for_queue_entry(
    runs_root: Any,
    queue_id: Any,
) -> FinishPolicy:
    """Read the finish policy of the queue entry a run was launched from.

    Returns the default ("ask") policy when the entry cannot be found or read
    -- a run whose queue entry vanished keeps today's behavior (it asks),
    because a run that cannot prove it was told to end must not end by
    itself.
    """
    if not queue_id or runs_root is None:
        return FinishPolicy()
    try:
        from .queue import QueueStore

        store = QueueStore(runs_root)
        entry = store.get(str(queue_id))
    except Exception:
        # A missing or unreadable queue entry must never crash a run: the
        # default policy asks, which is the safe direction.
        return FinishPolicy()
    if entry is None:
        return FinishPolicy()
    return finish_policy_from_entry(entry)


@dataclass(frozen=True)
class ResultCheck:
    """The outcome of checking the result files of a self-closing run."""

    ok: bool
    reason: str = ""
    filename: str = ""

    def as_reason_text(self) -> str:
        """The reason text as it is recorded on the run and the queue entry."""
        if self.ok:
            return ""
        if self.filename:
            return f"{self.reason}: {self.filename}"
        return self.reason


def _resolve_inside(workspace: Path, name: str) -> tuple[Path | None, str]:
    """Resolve ``name`` inside ``workspace``.

    Returns ``(path, "")`` when the path resolves to a location inside the
    workspace, and ``(None, reason)`` when it does not.  A path that escapes
    the workspace -- through ``..``, through an absolute prefix, or through a
    symlinked directory -- is refused, and so is a path whose own components
    are a symlink (a symlink may point anywhere, including outside).
    """
    candidate = Path(name)
    if candidate.is_absolute():
        return None, "absolute"
    parts = [part for part in candidate.parts if part not in ("", ".")]
    if not parts:
        return None, "empty"
    if any(part == ".." for part in parts):
        return None, "outside"
    # Walk the path one segment at a time so a symlink ANYWHERE in the chain
    # is caught, not only a symlinked leaf.
    current = workspace
    for part in parts:
        current = current / part
        try:
            if current.is_symlink():
                return None, "symlink"
        except OSError:
            return None, "unreadable"
    try:
        resolved = current.resolve()
        root = workspace.resolve()
    except OSError:
        return None, "unreadable"
    if resolved != root and root not in resolved.parents:
        return None, "outside"
    return resolved, ""


def check_result_files(
    workspace: Any,
    result_files: Any,
) -> ResultCheck:
    """Check the files a self-closing run said it produced.

    Every named file must be a REGULAR file inside the workspace after
    resolving, with no symlink anywhere in its path, not empty, at most
    20 MB, and -- when the name ends in ``.json`` -- parseable as JSON.

    The first file that fails decides the outcome: the run ends FAILED with
    ``result_missing`` (the file is not there) or ``result_invalid`` (the
    file is there but unusable), and the name of the file that failed is
    recorded with it.

    A crash inside the check itself is caught here and turned into a FAILED
    result, so a broken check ends the run as failed -- never as done, and
    never as a hang.
    """
    try:
        return _check_result_files(workspace, result_files)
    except Exception as exc:  # a crash in the check must not hang the run
        return ResultCheck(
            ok=False,
            reason="result_invalid",
            filename=f"<check failed: {type(exc).__name__}>",
        )


def _check_result_files(workspace: Any, result_files: Any) -> ResultCheck:
    names = [str(item) for item in (result_files or []) if str(item).strip()]
    if not names:
        # "end" without result files is refused at enqueue, so this only
        # happens if the entry was edited underneath.  Treat it as invalid
        # rather than as a success nobody can check.
        return ResultCheck(ok=False, reason="result_invalid", filename="-")
    root = Path(str(workspace))
    for name in names:
        path, refusal = _resolve_inside(root, name)
        if path is None:
            reason = "result_missing" if refusal in ("absolute", "outside") else "result_invalid"
            if refusal == "symlink":
                reason = "result_invalid"
            return ResultCheck(ok=False, reason=reason, filename=name)
        try:
            if not path.exists():
                return ResultCheck(ok=False, reason="result_missing", filename=name)
            if not path.is_file():
                return ResultCheck(ok=False, reason="result_invalid", filename=name)
            size = path.stat().st_size
        except OSError:
            return ResultCheck(ok=False, reason="result_invalid", filename=name)
        if size == 0:
            return ResultCheck(ok=False, reason="result_invalid", filename=name)
        if size > RESULT_FILE_MAX_BYTES:
            return ResultCheck(ok=False, reason="result_invalid", filename=name)
        if name.endswith(".json"):
            try:
                with path.open("rb") as fh:
                    json.load(fh)
            except (OSError, ValueError):
                return ResultCheck(ok=False, reason="result_invalid", filename=name)
    return ResultCheck(ok=True)
