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
import os
import stat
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
# (its result files check out) or fails with one of these reasons.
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
#   policy_unreadable  the finish policy of the queue entry could NOT be read
#
# NONE of them is retryable.  A run that ends this way has already said what
# it could not do; a successor entry would repeat the same end.
#
# easybutt0n-440: ``policy_unreadable`` is a FIXED WORD, and the store/error
# text that explains it is kept AFTER a colon
# (``policy_unreadable: connection timeout expired``).  It has to be a fixed
# word: the classifier reads the WORDS of a failure text, so a free-text
# reason that happened to say "timeout" was read as an episode timeout, a
# queue id that contains "429" as a provider rate limit, and an earlier
# NO_OUTPUT_STALL as a provider stall -- all RETRYABLE, so finished work was
# queued again as a SECOND PAID RUN.  Only the word in front of the colon is
# ever read as the reason.
END_REASONS = (
    "result_missing",
    "result_invalid",
    "max_rounds",
    "needs_input",
    "needs_human",
    "repeated_failure",
    "policy_unreadable",
)

# easybutt0n-440: the FIXED WORD of a finish policy that could not be read.
# It is the reason the run ends with, and it is the only part of that text
# the classifier reads -- see ``policy_unreadable_reason`` below.
POLICY_UNREADABLE = "policy_unreadable"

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


def refused_end_caller(
    arguments: dict[str, Any],
    *,
    runs_root: Any,
    caller_configs: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Return the name to record for a REFUSED ``on_finish = "end"``.

    easybutt0n-440 (finding 5): a caller that signs correctly but is not in
    ``[on_finish].end_allowed`` is a KNOWN caller, so the denied record names
    it.  Everything else -- no signature, a bad or expired one, a name whose
    secret this node does not hold -- is "anon": a claim is not an identity.

    This only answers "who asked"; it never authorizes anything.
    """
    raw = arguments.get("caller")
    name = raw.strip() if isinstance(raw, str) else ""
    if not name:
        return ANON_CALLER
    specs = end_caller_specs(caller_configs, load_end_allowed(runs_root))
    # The list check is satisfied with the name itself, so what remains is
    # the identity check alone: name shape, freshness and signature.
    verified, _ = verify_end_caller(
        raw,
        arguments.get("caller_ts"),
        arguments.get("caller_sig"),
        specs,
        [name],
    )
    return verified


def _header_arguments(headers: Any) -> dict[str, Any]:
    """Return the three signature headers under their argument names."""
    from .caller_auth import header_names

    names = header_names()
    return {
        "caller": headers.get(names["caller"]),
        "caller_ts": headers.get(names["timestamp"]),
        "caller_sig": headers.get(names["signature"]),
    }


def refused_end_caller_headers(
    headers: Any,
    *,
    runs_root: Any,
    caller_configs: dict[str, dict[str, Any]] | None = None,
) -> str:
    """The REST twin of :func:`refused_end_caller`."""
    return refused_end_caller(
        _header_arguments(headers),
        runs_root=runs_root,
        caller_configs=caller_configs,
    )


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
    return authorize_end(
        _header_arguments(headers),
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
    # easybutt0n-440: the reason the policy could NOT be read, when the
    # queue entry carries one but reading it failed.  Empty means "there is
    # no policy" (or the policy was read fine) -- the run asks, exactly as
    # before.  A non-empty reason means the entry HAS a policy the run could
    # not read: the store is down, the record is broken, or the entry is
    # gone.  The run then ends FAILED with this reason; it never silently
    # degrades to "ask", because that is what hangs a self-closing run.
    #
    # The reason is the FIXED WORD ``policy_unreadable`` followed by the
    # detail after a colon (see ``policy_unreadable_reason``): the word is
    # what the classifier reads, so the detail can never make the run look
    # retryable and cost a second paid run.
    read_error: str = ""

    @property
    def is_end(self) -> bool:
        return self.mode == "end"

    @property
    def is_unreadable(self) -> bool:
        """True when the entry HAS a policy that could not be read."""
        return bool(self.read_error)

    def summary(self) -> str:
        """The one short line that says WHY a run did not ask.

        Shown in the queue entry, the run snapshot and the web run view, so
        a person reading any of them sees the same thing: the mode, and the
        files a self-closing run promised to produce.
        """
        if self.read_error:
            return f"on_finish={self.mode} unreadable: {self.read_error}"
        if not self.is_end:
            return f"on_finish={self.mode}"
        files = ", ".join(self.result_files) if self.result_files else "-"
        return f"on_finish={self.mode} result_files={files}"


def policy_unreadable_reason(detail: str) -> str:
    """The end reason of a finish policy that could NOT be read.

    easybutt0n-440: the reason is the FIXED WORD ``policy_unreadable``,
    and the text that explains it travels AFTER a colon::

        policy_unreadable: the finish policy of queue entry q-x could not be read: ...

    The word is what the classifier reads, and the text behind the colon is
    detail it never reads.  That is the whole point: the reason used to be
    free text, so a "timeout" in it was read as an episode timeout and a
    queue id with a "429" in it as a provider rate limit -- both RETRYABLE,
    so a finished run was queued again as a second paid run.

    easybutt0n-440, fix C: the function is IDEMPOTENT.  A reason is often
    built by wrapping another reason -- the worker start wraps the store's
    "not found" reason in "the finish policy of queue entry q-x could not
    be read" -- and without this the word appeared twice::

        policy_unreadable: ... could not be read: policy_unreadable: ...

    The classifier only ever reads the word in front of the FIRST colon, so
    the doubled word was never a correctness bug, but it is a confusing
    message and a reader who greps for the word finds it twice.  The word is
    therefore stripped off the detail -- wherever it sits in it -- before it
    is put back on, so the reason carries the word exactly once.
    """
    text = str(detail or "").strip()
    if not text:
        return POLICY_UNREADABLE
    # The detail may already BE a reason, or may carry one: keep the word
    # exactly once, in front, and let the rest be plain detail.
    parts = [
        part.strip()
        for part in text.split(":")
        if part.strip() and part.strip().lower() != POLICY_UNREADABLE
    ]
    if not parts:
        return POLICY_UNREADABLE
    return f"{POLICY_UNREADABLE}: {': '.join(parts)}"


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


def project_config_for(runs_root: Any) -> dict[str, Any]:
    """Read the project config the CONFIGURED queue store is chosen from.

    The SAME file the supervisor reads it from: the project config next to
    the runs root (``<runs_root>/.lh-harness/config.toml``) when it exists,
    else the process's project config path.  Only the ``[queue]`` table
    matters here (``backend`` and ``database_url``); a config that cannot be
    read is an empty config, so the file store stays the default.
    """
    if not runs_root:
        return {}
    try:
        from .config import load_run_defaults

        path = config_path_for(runs_root)
        if not Path(path).is_file():
            return {}
        project = load_run_defaults(path)
    except Exception:
        # A config that cannot be read must not crash a run.  An empty
        # config selects the file store, which is the default deployment.
        return {}
    return project if isinstance(project, dict) else {}


def select_configured_queue_store(runs_root: Any, project: Any = None) -> Any:
    """Return the CONFIGURED queue store -- the same one the supervisor uses.

    This is ``queue._select_queue_store``: the file store by default, and
    ``PgQueueStore`` when the project config says
    ``[queue] backend = "postgres"``.  The worker MUST read the finish policy
    through it: a deployment whose queue lives in Postgres has no
    ``<runs_root>/queue/<id>.json``, so reading the file store there finds
    nothing and the policy silently degrades to "ask".
    """
    from .queue import _select_queue_store

    if project is None:
        project = project_config_for(runs_root)
    return _select_queue_store(runs_root, project)


def finish_policy_for_queue_entry(
    runs_root: Any,
    queue_id: Any,
    *,
    project: Any = None,
    store: Any = None,
) -> FinishPolicy:
    """Read the finish policy of the queue entry a run was launched from.

    The entry is read from the CONFIGURED queue store -- the same selection
    the supervisor makes with ``queue._select_queue_store`` -- so a
    Postgres-backed deployment reads the entry that is actually there.  The
    file store is only the DEFAULT, not the only store.

    Three outcomes, and the difference matters:

    * the entry is read and carries a policy -- that policy is returned.
    * there is no policy to read (no queue id at all, or the entry carries
      no ``on_finish``) -- the default ("ask") policy is returned, which is
      today's behavior, byte for byte.
    * the entry HAS a policy but it could not be READ -- the store is down,
      the record is broken, or the entry is missing although a queue id was
      given.  Then the policy carries ``read_error`` and the run ends FAILED
      with that reason.  It is NEVER silently downgraded to "ask": that
      downgrade is exactly what hangs a run that was told to close itself.
    """
    if not queue_id or runs_root is None:
        # No queue id: there is no policy, and the run asks, exactly as
        # before.
        return FinishPolicy()
    try:
        if store is None:
            store = select_configured_queue_store(runs_root, project)
        if store is None:
            raise ValueError("no queue store is configured")
        entry = store.get(str(queue_id))
    except Exception as exc:
        # The entry HAS a policy (a queue id was given) but it could not be
        # read.  The run must not silently ask: it ends FAILED with the
        # reason named.  The reason is the FIXED WORD plus the detail
        # after a colon, so the classifier cannot mistake the detail for
        # a provider fault and requeue the run (easybutt0n-440).
        return FinishPolicy(
            read_error=policy_unreadable_reason(
                f"the finish policy of queue entry {queue_id} could not be read: {exc}"
            )
        )
    if entry is None:
        # A queue id was given but the entry is gone.  The entry may well
        # have carried a policy, so this is NOT silently "ask": the run ends
        # FAILED and says so.
        return FinishPolicy(
            read_error=policy_unreadable_reason(
                f"queue entry {queue_id} was not found in the configured queue store"
            )
        )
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


def _open_result_file(path: Path, root: Path) -> tuple[int | None, str]:
    """Open a result file ONCE, without following any symlink.

    The old check was stat-then-open: it asked the filesystem whether the
    file was there, and then opened it in a second step.  A worker that
    owns the workspace can swap the file for a symlink pointing OUTSIDE the
    workspace between those two steps, and the old check then read the
    outside file through it and answered ``ok``.

    The file is therefore opened ONCE, with ``O_NOFOLLOW`` so a symlink at
    the final component is refused outright, and with ``O_NONBLOCK`` so a
    FIFO substituted for the file cannot make the check hang.  The
    descriptor is then stat-ed with ``os.fstat`` -- the SAME descriptor, so
    the answer describes the file that was actually opened -- and it must be
    a regular file: a FIFO, a directory and a device are all refused.
    Finally the real path OF THE DESCRIPTOR is resolved and must lie inside
    the workspace, which refuses a symlinked PARENT FOLDER that leads
    outside even though its final component is a plain file.

    There is EXACTLY ONE open of the result file in this function, and it
    is this one.  Nothing else in the check opens the path again: a second
    open -- with or without ``O_NOFOLLOW``, read-only or read-write --
    would be a second chance for a swap to be followed, so the decision
    rests on the single descriptor below and on nothing else.

    Nothing is read from the descriptor here; the caller reads from it, and
    only when this returned a descriptor.

    Returns ``(fd, "")`` on success and ``(None, reason)`` on refusal, with
    the reason naming what was wrong.  The reason is ``"missing"`` when
    there is no such file at all, and a sentence about what was wrong with
    it otherwise.
    """
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        # ``O_NOFOLLOW`` answers a symlink at the final component with
        # ``ELOOP``; the refusal says so in the reason.
        if exc.errno == getattr(os, "ELOOP", None):
            return None, "the file is a symlink"
        return None, f"the file could not be opened: {exc.strerror or exc}"
    # The descriptor belongs to this function until it is handed over to
    # the caller, so every refusal below closes it exactly once.
    owned = True
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            return None, "the file is not a regular file"
        # The real path OF THE DESCRIPTOR.  It is what the check actually
        # holds open, so it -- and not the path that was asked for -- is
        # what must lie inside the workspace.
        try:
            real = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            real = ""
        if not real:
            return None, "the opened file could not be resolved"
        inside = os.path.realpath(str(root))
        if real != inside and not real.startswith(inside + os.sep):
            return None, "the opened file lies outside the workspace"
        # The descriptor must STILL be the file the check was asked about.
        # A swap that landed after the open left the two naming different
        # files, and the file at the path is now a symlink or another
        # file; that is refused here.
        try:
            listed = os.lstat(str(path))
        except OSError:
            listed = None
        if listed is None:
            return None, "the file was replaced while it was being checked"
        if stat.S_ISLNK(listed.st_mode):
            return None, "the file was replaced by a symlink while it was being checked"
        if (metadata.st_dev, metadata.st_ino) != (listed.st_dev, listed.st_ino):
            return None, "the file was replaced while it was being checked"
        owned = False
        return fd, ""
    except OSError as exc:
        return None, f"the file could not be inspected: {exc.strerror or exc}"
    finally:
        if owned:
            try:
                os.close(fd)
            except OSError:
                pass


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
        # The file is opened ONCE, with O_NOFOLLOW, and everything below is
        # answered from that one descriptor.  Nothing is asked about the
        # file first and opened afterwards.
        fd, why = _open_result_file(path, root)
        if fd is None:
            if why == "missing":
                return ResultCheck(ok=False, reason="result_missing", filename=name)
            return ResultCheck(ok=False, reason="result_invalid", filename=name)
        try:
            metadata = os.fstat(fd)
            size = metadata.st_size
            if size == 0:
                return ResultCheck(ok=False, reason="result_invalid", filename=name)
            if size > RESULT_FILE_MAX_BYTES:
                return ResultCheck(ok=False, reason="result_invalid", filename=name)
            # easybutt0n-440, review round 3 (comment 8045791959, finding 7):
            # the suffix is compared CASE-INSENSITIVELY.  It used to be
            # ``name.endswith(".json")``, which is case-sensitive, so a
            # result file named ``report.JSON`` was never parsed at all:
            # broken content in it passed the check and the run ended as a
            # SUCCESS on a file that is not valid JSON.  The case of a
            # suffix is not a documented exception -- the contract is "a
            # .json name must parse", and ``report.JSON`` IS a .json name.
            if name.lower().endswith(".json"):
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    payload = os.read(fd, RESULT_FILE_MAX_BYTES + 1)
                    # The payload is parsed from the BYTES that were read, not
                    # from a lossy text rendering of them.  Decoding first with
                    # ``errors="replace"`` would turn undecodable bytes into
                    # U+FFFD and let a corrupt file through; it would also
                    # refuse a UTF-8 BOM and a UTF-16 payload, which are
                    # ordinary JSON encodings.  ``json.loads`` on the bytes
                    # accepts what JSON accepts -- UTF-8, UTF-16 and UTF-32,
                    # with or without a BOM -- and refuses everything else.
                    json.loads(payload)
                except (OSError, ValueError):
                    return ResultCheck(ok=False, reason="result_invalid", filename=name)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    return ResultCheck(ok=True)
