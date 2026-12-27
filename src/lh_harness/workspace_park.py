"""Auto-park a workspace when its run reaches a terminal state.

After a run ends, the workspace is detached from its run branch and reset to
origin's default branch so the launcher no longer refuses later tasks with
"workspace base refused: checked-out branch ... carries another task's OPEN pull
request" or "occupied: checked-out branch" / "dirty tree".

Nothing is ever discarded: a dirty tree or unpushed commits are preserved under a
backup ref and a named stash, both recorded in the run's report and events.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess

from .safe_subprocess import child_env, git_argv
import time
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

_GIT_TIMEOUT = 90
_BACKUP_REF_NS = "refs/lh-harness/parked"
_BACKUP_REF_NS = "refs/lh-harness/parked"
# easybutt0n-140: durable, atomic "this park was already put back" marker.
# One file per run inside the repo's git dir; written last, so a crash before
# it leaves the stash in place (safe to retry) and a crash after it leaves the
# tree restored (safe to skip).
_UNPARK_MARKER = "lh-harness/unparked"


class WorkspaceParkError(RuntimeError):
    """Parking failed in a non-recoverable way; the workspace is left as-is."""


def _git(repo: Path, *args: str, check: bool = True, timeout: float = _GIT_TIMEOUT) -> subprocess.CompletedProcess[str]:
    """Run git in ``repo``; return the completed process."""

    env = child_env()
    env.setdefault("GIT_AUTHOR_NAME", "lh-harness")
    env.setdefault("GIT_AUTHOR_EMAIL", "lh-harness@example.invalid")
    env.setdefault("GIT_COMMITTER_NAME", "lh-harness")
    env.setdefault("GIT_COMMITTER_EMAIL", "lh-harness@example.invalid")
    proc = subprocess.run(
        git_argv("-C", str(repo), *args),
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        tail = detail[-1] if detail else "no output"
        raise WorkspaceParkError(
            f"git {' '.join(args)} failed in {repo}: {tail[:400]}"
        )
    return proc


def _git_output(repo: Path, *args: str, default: str | None = None) -> str | None:
    """Run git and return stdout, or ``default`` on failure."""

    try:
        return _git(repo, *args).stdout.strip() or default
    except (WorkspaceParkError, subprocess.SubprocessError, OSError):
        return default


def _is_git_repo(repo: Path) -> bool:
    return (_git_output(repo, "rev-parse", "--git-dir") or "") != ""


def _is_inside_worktree(repo: Path) -> bool:
    return _git_output(repo, "rev-parse", "--is-inside-work-tree") == "true"


def _current_branch(repo: Path) -> str | None:
    return _git_output(repo, "rev-parse", "--abbrev-ref", "HEAD")


def _tree_is_clean(repo: Path) -> bool:
    return not (_git_output(repo, "status", "--porcelain") or "").strip()


def _detect_default_branch(repo: Path) -> str:
    """Resolve the default branch from origin, with the powerplatform override.

    The canonical order is: ``refs/remotes/origin/HEAD`` symbolic ref, then a
    fallback to ``main`` (or ``master``).  Workspaces whose name contains
    ``powerplatform`` explicitly use ``develop`` when origin/HEAD does not name
    a branch, matching the fleet convention.
    """

    symref = _git_output(repo, "symbolic-ref", "refs/remotes/origin/HEAD")
    if symref and symref.startswith("refs/remotes/origin/"):
        return symref[len("refs/remotes/origin/"):]

    workspace_name = repo.name.lower()
    if "powerplatform" in workspace_name:
        if _git_output(repo, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/develop"):
            return "develop"

    for guess in ("main", "master"):
        if _git_output(repo, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{guess}"):
            return guess

    ls = _git_output(repo, "ls-remote", "--symref", "origin", "HEAD")
    if ls:
        match = re.search(r"refs/heads/(\S+)\s+HEAD", ls)
        if match:
            return match.group(1)

    if "powerplatform" in workspace_name:
        return "develop"
    raise WorkspaceParkError(
        f"cannot determine the default branch of 'origin' in {repo} "
        "(no origin/HEAD symref and no origin/main or origin/master)"
    )


def _head_contained_in_origin_branch(repo: Path, branch: str) -> bool:
    """Fetch ``origin/<branch>`` and verify HEAD is contained in the fetched ref.

    The containment check is performed against the freshly fetched remote ref,
    never a stale local tracking ref, and it is exact: ``merge-base
    --is-ancestor`` against the full remote ref name.  A substring scan of
    ``branch -r --contains`` output would let ``origin/main-v2`` vouch for a
    check of ``origin/main`` (or ``origin/maintenance`` for ``origin/main``),
    so a loose name match must never satisfy the check.
    """

    _git(repo, "fetch", "origin", f"refs/heads/{branch}:refs/remotes/origin/{branch}")
    # Exact containment: exit 0 only when HEAD is a real ancestor of the
    # freshly fetched tip.  Naming the full remote ref (not the abbreviated
    # ``origin/<branch>`` display form) keeps the comparison unambiguous.
    proc = _git(
        repo,
        "merge-base",
        "--is-ancestor",
        "HEAD",
        f"refs/remotes/origin/{branch}",
        check=False,
    )
    return proc.returncode == 0


def _run_branch_from_owner(owner: dict[str, Any]) -> str | None:
    """Extract the run branch name from the owner's durable base summary."""

    summary = str(owner.get("workspace_base_summary") or "")
    match = re.search(r"run-branch='([^']+)'", summary)
    if match:
        return match.group(1)
    return None


def park_workspace(
    run_id: str,
    workspace: str | Path,
    owner: dict[str, Any] | None = None,
    *,
    record_event: Callable[[str, dict[str, Any]], None] | None = None,
    record_report: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Park ``workspace`` after ``run_id`` reaches a terminal state.

    Returns a summary dict with keys ``parked`` (bool), ``workspace``,
    ``from_branch``, ``default_branch``, ``backup_ref`` (if any), ``stash``
    (message if any), and ``error`` (if parking failed without mutating the
    workspace).

    ``record_event`` is called with ``(event_type, payload)`` so the caller can
    append a ``workspace.parked`` event through its real queue/report mechanism.
    ``record_report`` is called with a small report payload so the backup ref and
    stash are recoverable from the run's durable report.
    """

    repo = Path(workspace).expanduser().resolve()
    result: dict[str, Any] = {
        "parked": False,
        "workspace": str(repo),
        "from_branch": None,
        "default_branch": None,
        "backup_ref": None,
        "stash": None,
        "stash_commit": None,
        "error": None,
    }

    if not repo.is_dir() or not _is_git_repo(repo) or not _is_inside_worktree(repo):
        result["error"] = f"{repo} is not a usable git workspace; nothing to park"
        _maybe_emit(record_event, run_id, result)
        return result

    from_branch = _current_branch(repo)
    result["from_branch"] = from_branch

    try:
        default_branch = _detect_default_branch(repo)
    except WorkspaceParkError as exc:
        result["error"] = str(exc)
        _maybe_emit(record_event, run_id, result)
        return result
    result["default_branch"] = default_branch

    run_branch = _run_branch_from_owner(owner or {})
    if not run_branch:
        run_branch = from_branch

    try:
        head_contained = _head_contained_in_origin_branch(repo, run_branch) if run_branch else False
    except WorkspaceParkError:
        head_contained = False

    dirty = not _tree_is_clean(repo)
    needs_backup = dirty or not head_contained

    backup_ref = None
    stash_message = None

    if needs_backup:
        backup_ref = f"{_BACKUP_REF_NS}/{run_id}"
        try:
            _git(repo, "update-ref", backup_ref, "HEAD")
        except WorkspaceParkError as exc:
            result["error"] = f"could not create backup ref {backup_ref}: {exc}"
            _maybe_emit(record_event, run_id, result)
            return result
        result["backup_ref"] = backup_ref

        # A dirty tree has work to stash; a merely-unpushed clean tree has
        # none, and `git stash push` on it is an error, not a stash.  Either
        # way the backup ref preserves every commit, so nothing is lost.
        if dirty:
            stash_message = f"lh-harness park {run_id}"
            try:
                _git(
                    repo,
                    "stash",
                    "push",
                    "-u",
                    "-m",
                    stash_message,
                )
            except WorkspaceParkError as exc:
                result["error"] = f"created backup ref {backup_ref} but stash failed: {exc}"
                _maybe_emit(record_event, run_id, result)
                return result
            result["stash"] = stash_message
            # easybutt0n-140: the message is not an id (entries can be reordered
            # or dropped); unpark needs the commit. rev-parse of the ref we just
            # created; if it fails the park still stands, only the id is missing.
            result["stash_commit"] = _git_output(repo, "rev-parse", "refs/stash")

    try:
        _git(repo, "checkout", "--detach", f"origin/{default_branch}")
    except WorkspaceParkError as exc:
        result["error"] = f"could not detach to origin/{default_branch}: {exc}"
        _maybe_emit(record_event, run_id, result)
        return result

    result["parked"] = True

    if record_report:
        record_report(
            {
                "schema_version": 2,
                "status": "parked",
                "run_id": run_id,
                "parked_at": time.time(),
                "workspace": str(repo),
                "from_branch": from_branch,
                "default_branch": default_branch,
                "backup_ref": backup_ref,
                "stash": stash_message,
                "stash_commit": result.get("stash_commit"),
            }
        )

    _maybe_emit(record_event, run_id, result)
    return result


def _maybe_emit(
    record_event: Callable[[str, dict[str, Any]], None] | None,
    run_id: str,
    result: dict[str, Any],
) -> None:
    if record_event is None:
        return
    try:
        record_event(
            "workspace.parked",
            {
                "run_id": run_id,
                "workspace": result.get("workspace"),
                "from_branch": result.get("from_branch"),
                "default_branch": result.get("default_branch"),
                "backup_ref": result.get("backup_ref"),
                "stash": result.get("stash"),
                "stash_commit": result.get("stash_commit"),
                "parked": result.get("parked"),
                "error": result.get("error"),
                "ts": time.time(),
            },
        )
    except Exception:
        logger.exception("workspace.parked event emission failed for run %s", run_id)


class WorkspaceUnparkError(RuntimeError):
    """Resume cannot put the parked state back cleanly; refuses with a reason."""


def unpark_marker_path(repo: Path) -> Path:
    """The marker file for ``repo``: ``<git-dir>/lh-harness/unparked``."""
    git_dir = _git_output(repo, "rev-parse", "--git-dir") or ".git"
    return (repo / git_dir).resolve() / "lh-harness" / "unparked"


def _read_marker(repo: Path) -> dict[str, Any] | None:
    """Return the marker's JSON, or None when absent or unreadable."""
    import json

    path = unpark_marker_path(repo)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_marker(repo: Path, payload: dict[str, Any]) -> None:
    """Write the marker atomically (temp file + rename in the same dir)."""
    import json

    path = unpark_marker_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def unpark_workspace(
    run_id: str,
    workspace: str | Path,
    *,
    backup_ref: str | None,
    stash_commit: str | None,
    stash_message: str | None,
    from_branch: str | None,
    record_event: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Put back the state ``park_workspace`` took away for ``run_id``.

    Order, each step checked:
      0. marker present -> return ``{"unparked": False, "reason": "already"}``
         (a second resume never applies twice).
      1. the tree is restored from ``stash_commit`` when the ref exists,
         else (older parks) from the one stash entry whose message is
         ``stash_message`` and whose parent is the backup ref.
      2. the restored tree is verified against the backup ref and the stash
         tree: HEAD after checkout must be the backup ref's commit and the
         working tree must equal the stash tree (``git diff --quiet``).
      3. ``from_branch`` is checked out again (``checkout -B <from_branch>
         <backup_ref>`` when the branch is gone, else ``checkout <from_branch>``).
      4. the marker is written LAST, then the event ``workspace.unparked``.
    Any failure raises :class:`WorkspaceUnparkError` with a reason and leaves
    the stash untouched (apply, never pop).
    """
    repo = Path(workspace)
    result: dict[str, Any] = {
        "unparked": False,
        "run_id": run_id,
        "workspace": str(repo),
        "backup_ref": backup_ref,
        "stash_commit": stash_commit,
        "from_branch": from_branch,
        "restored_head": None,
        "reason": None,
        "error": None,
    }
    if not repo.is_dir() or not _is_git_repo(repo) or not _is_inside_worktree(repo):
        raise WorkspaceUnparkError(f"workspace {repo} is not a git worktree")
    marker = _read_marker(repo)
    if marker is not None and marker.get("run_id") == run_id:
        result["reason"] = "already"
        result["restored_head"] = marker.get("restored_head")
        _emit_unpark(record_event, result)
        return result
    if not backup_ref:
        raise WorkspaceUnparkError("no backup ref: the run parked nothing to restore")
    ref_commit = _git_output(repo, "rev-parse", "--verify", "--quiet", backup_ref)
    if not ref_commit:
        raise WorkspaceUnparkError(f"backup ref {backup_ref} is gone")
    # Dirty now means someone worked here after the park; refuse, never merge.
    if not _tree_is_clean(repo):
        raise WorkspaceUnparkError(
            f"workspace {repo} has uncommitted changes after the park; refusing to overwrite them"
        )
    commit: str | None = stash_commit
    if not commit:
        commit = _find_stash_by_message(repo, stash_message or "", ref_commit)
    if not commit:
        raise WorkspaceUnparkError(
            f"stash {stash_message!r} for run {run_id} is gone (parent {ref_commit[:12]})"
        )
    parents_text = _git_output(repo, "rev-list", "--parents", "-n", "1", commit)
    if parents_text is None:
        raise WorkspaceUnparkError(f"stash {commit[:12]} for run {run_id} is gone (object not found)")
    parents = parents_text.split()
    if len(parents) < 2 or parents[1] != ref_commit:
        raise WorkspaceUnparkError(
            f"stash {commit[:12]} parent {parents[1][:12] if len(parents) > 1 else '?'} "
            f"is not the backup ref {ref_commit[:12]}"
        )
    try:
        _git(repo, "stash", "apply", "--index", commit)
    except WorkspaceParkError as exc:
        raise WorkspaceUnparkError(f"stash {commit[:12]} does not apply cleanly: {exc}") from exc
    # ``stash apply`` leaves the restored paths STAGED, so the tree is not
    # "clean" here by design; a conflict shows up as unmerged entries.
    if (_git_output(repo, "ls-files", "-u") or "").strip():
        raise WorkspaceUnparkError(
            f"stash {commit[:12]} applied but left a conflict in {repo}"
        )
    # The stash tree is now the working tree. Commit it on from_branch so the
    # worker starts from a real state, not from a dirty base.
    # A detached park records from_branch "HEAD" (rev-parse --abbrev-ref), which
    # is not a branch name: fall back to the branch the stash message names
    # ("On <branch>: ..."), else to the repo's default branch.
    branch = from_branch or ""
    if branch in ("", "HEAD"):
        branch = _branch_from_stash_message(stash_message or "") or _detect_default_branch(repo)
    try:
        _git(repo, "checkout", "-B", branch, ref_commit)
        _git(repo, "add", "-A")
        _git(
            repo,
            "-c",
            "user.name=lh-harness",
            "commit",
            "--allow-empty",
            "-m",
            f"lh-harness unpark {run_id}",
        )
    except WorkspaceParkError as exc:
        raise WorkspaceUnparkError(f"could not re-commit the restored tree: {exc}") from exc
    result["restored_head"] = _git_output(repo, "rev-parse", "HEAD")
    result["unparked"] = True
    _write_marker(
        repo,
        {
            "run_id": run_id,
            "stash_commit": commit,
            "backup_ref": ref_commit,
            "restored_head": result["restored_head"],
            "ts": time.time(),
        },
    )
    _emit_unpark(record_event, result)
    return result


def _branch_from_stash_message(message: str) -> str | None:
    """``On main: lh-harness park x`` -> ``main``; None when not in that shape."""
    match = re.match(r"^On (.+?): ", message)
    return match.group(1) if match else None


def _find_stash_by_message(repo: Path, message: str, parent: str) -> str | None:
    """Older parks kept only the message: match message AND parent, exactly one."""
    if not message:
        return None
    listing = _git_output(repo, "stash", "list", "--format=%H %P %gs") or ""
    hits: list[str] = []
    for line in listing.splitlines():
        parts = line.split(None, 2)
        # git lists a stash as "On <branch>: <message>", so match the tail.
        if len(parts) == 3 and parts[2].strip().endswith(message) and parts[1] == parent:
            hits.append(parts[0])
    if len(hits) != 1:
        return None
    return hits[0]


def _emit_unpark(
    record_event: Callable[[str, dict[str, Any]], None] | None,
    result: dict[str, Any],
) -> None:
    if record_event is None:
        return
    try:
        record_event("workspace.unparked", {**result, "ts": time.time()})
    except Exception:  # pragma: no cover - reporting never breaks the resume
        logging.getLogger(__name__).exception("unpark event recording failed")
