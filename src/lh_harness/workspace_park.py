"""Auto-park a workspace when its run reaches a terminal state.

After a run ends, the workspace is detached from its run branch and reset to
origin's default branch so the launcher no longer refuses later tasks with
"workspace base refused: checked-out branch ... carries another task's OPEN pull
request" or "occupied: checked-out branch" / "dirty tree".

Nothing is ever discarded: a dirty tree or unpushed commits are preserved under a
backup ref and a named stash, both recorded in the run's report and events.
"""

from __future__ import annotations

import contextvars
import functools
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
# easybutt0n-140: durable, atomic "this park was already put back" marker.
# One file per run inside the repo's git dir; written last, so a crash before
# it leaves the stash in place (safe to retry) and a crash after it leaves the
# tree restored (safe to skip).  The marker names the park it answered (backup
# ref commit AND stash commit): a second park of the same run voids it.
_UNPARK_MARKER = "lh-harness/unparked"
_PARK_MESSAGE_PREFIX = "lh-harness park "
_UNPARK_MESSAGE_PREFIX = "lh-harness unpark "
_PARK_OVERALL_SECONDS = 120.0
_GIT_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "lh_harness_park_git_deadline", default=None
)


class WorkspaceParkError(RuntimeError):
    """Parking failed in a non-recoverable way; the workspace is left as-is."""


class WorkspaceParkDeadline(WorkspaceParkError):
    """The whole park exceeded its overall limit, not merely one git call."""


def _git(
    repo: Path,
    *args: str,
    check: bool = True,
    timeout: float = _GIT_TIMEOUT,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run git in ``repo``; return the completed process.

    ``env`` is merged over the harness child environment (used for a
    temporary ``GIT_INDEX_FILE``; the real index is never touched).
    """

    env = child_env(None, **(env or {}))
    env.setdefault("GIT_AUTHOR_NAME", "lh-harness")
    env.setdefault("GIT_AUTHOR_EMAIL", "lh-harness@example.invalid")
    env.setdefault("GIT_COMMITTER_NAME", "lh-harness")
    env.setdefault("GIT_COMMITTER_EMAIL", "lh-harness@example.invalid")
    deadline = _GIT_DEADLINE.get()
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkspaceParkDeadline("park exceeded its overall 120-second limit")
        timeout = min(timeout, remaining)
    try:
        proc = subprocess.run(
            git_argv("--no-optional-locks", "-C", str(repo), *args),
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        if deadline is not None:
            raise WorkspaceParkDeadline("park exceeded its overall 120-second limit") from exc
        raise
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        tail = detail[-1] if detail else "no output"
        raise WorkspaceParkError(
            f"git {' '.join(args)} failed in {repo}: {tail[:400]}"
        )
    return proc


def _git_output(repo: Path, *args: str, default: str | None = None, env: dict[str, str] | None = None) -> str | None:
    """Run git and return stdout, or ``default`` on failure."""

    try:
        return _git(repo, *args, env=env).stdout.strip() or default
    except WorkspaceParkDeadline:
        raise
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


def _read_ref_if_present(repo: Path, ref: str) -> str | None:
    """Return a real ref commit, None only on Git's quiet not-found result."""
    try:
        proc = _git(repo, "rev-parse", "--verify", "--quiet", ref, check=False)
    except WorkspaceParkDeadline:
        raise
    except (WorkspaceParkError, OSError, subprocess.SubprocessError) as exc:
        raise WorkspaceParkError(f"read backup ref {ref} failed: {exc}") from exc
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode == 0 and stdout:
        return stdout
    if proc.returncode == 1 and not stdout and not stderr:
        return None
    detail = stderr or stdout or "rev-parse produced no commit"
    raise WorkspaceParkError(f"read backup ref {ref} failed: {detail[:400]}")


def _stash_commits_by_subject(repo: Path, *, required: bool = False) -> dict[str, str]:
    """All stash commit ids and subjects; list order is deliberately irrelevant."""
    if required:
        try:
            proc = _git(repo, "stash", "list", "--format=%H%x00%gs", check=False)
        except WorkspaceParkDeadline:
            raise
        except (WorkspaceParkError, OSError, subprocess.SubprocessError) as exc:
            raise WorkspaceParkError(f"read stash list failed: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "stash list failed").strip()
            raise WorkspaceParkError(f"read stash list failed: {detail[:400]}")
        listing = proc.stdout or ""
    else:
        listing = _git_output(repo, "stash", "list", "--format=%H%x00%gs") or ""
    result: dict[str, str] = {}
    for line in listing.splitlines():
        commit, separator, subject = line.partition("\x00")
        if separator and commit:
            result[commit] = subject.strip()
    return result


def _new_stash_for_message(repo: Path, before: set[str], message: str) -> str | None:
    after = _stash_commits_by_subject(repo, required=True)
    hits = [commit for commit, subject in after.items()
            if commit not in before and subject.endswith(message)]
    return hits[0] if len(hits) == 1 else None


def park_epoch_evidence(
    run_id: str, workspace: str | Path, epoch: int | None
) -> dict[str, Any]:
    """Real ids stored for THIS run+epoch; durable evidence, not an event hint."""
    repo = Path(workspace)
    suffix = f".e{epoch}" if epoch is not None else ""
    epoch_suffix = f" e{epoch}" if epoch is not None else ""
    expected_ref = f"{_BACKUP_REF_NS}/{run_id}{suffix}"
    expected_message = f"{_PARK_MESSAGE_PREFIX}{run_id}{epoch_suffix}"
    result: dict[str, Any] = {
        "exists": False, "backup_ref": None, "backup_commit": None,
        "stash": None, "stash_commit": None, "epoch": epoch, "read_error": None,
    }
    if not (repo / ".git").exists():
        # Not a Git worktree: NO evidence, hence the pre-existing no-park path.
        # Besides avoiding an unnecessary child, this preserves the spawn
        # boundary for non-workspace runs and isolated resume fixtures.
        return result
    ref_commit = None
    stash_commit = None
    read_errors: list[str] = []
    try:
        ref_commit = _read_ref_if_present(repo, expected_ref)
    except WorkspaceParkError as exc:
        read_errors.append(str(exc))
    hits: list[str] = []
    try:
        hits = [commit for commit, subject in _stash_commits_by_subject(repo, required=True).items()
                if subject.endswith(expected_message)]
        stash_commit = hits[0] if len(hits) == 1 else None
    except WorkspaceParkError as exc:
        read_errors.append(str(exc))
    if read_errors:
        result.update({
            "exists": bool(ref_commit or stash_commit),
            "backup_ref": expected_ref if ref_commit or stash_commit else None,
            "backup_commit": ref_commit,
            "stash": expected_message if stash_commit else None,
            "stash_commit": stash_commit,
            "read_error": "; ".join(read_errors),
        })
        return result
    if len(hits) > 1:
        raise WorkspaceUnparkError(
            f"backup ref {expected_ref} and stash {expected_message} have "
            f"ambiguous commits: {', '.join(commit[:12] for commit in hits)}"
        )
    if stash_commit and ref_commit:
        parents = (_git_output(repo, "rev-list", "--parents", "-n", "1", stash_commit) or "").split()
        if len(parents) < 2 or parents[1] != ref_commit:
            raise WorkspaceUnparkError(
                f"backup ref {expected_ref} ({ref_commit[:12]}) does not match "
                f"stash {expected_message} ({stash_commit[:12]})"
            )
    if stash_commit and not ref_commit:
        raise WorkspaceUnparkError(
            f"backup ref {expected_ref} is gone while stash "
            f"{expected_message} ({stash_commit[:12]}) exists"
        )
    result.update({
        "exists": bool(ref_commit or stash_commit),
        "backup_ref": expected_ref if ref_commit or stash_commit else None,
        "backup_commit": ref_commit,
        "stash": expected_message if stash_commit else None,
        "stash_commit": stash_commit,
    })
    return result


def _park_workspace_impl(
    run_id: str,
    workspace: str | Path,
    owner: dict[str, Any] | None = None,
    *,
    epoch: int | None = None,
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
        "run_id": run_id,
        "epoch": epoch,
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
        suffix = f".e{epoch}" if epoch is not None else ""
        backup_ref = f"{_BACKUP_REF_NS}/{run_id}{suffix}"
        try:
            _git(repo, "update-ref", backup_ref, "HEAD")
        except WorkspaceParkDeadline:
            raise
        except WorkspaceParkError as exc:
            result["error"] = f"could not create backup ref {backup_ref}: {exc}"
            _maybe_emit(record_event, run_id, result)
            return result
        result["backup_ref"] = backup_ref

        # A dirty tree has work to stash; a merely-unpushed clean tree has
        # none, and `git stash push` on it is an error, not a stash.  Either
        # way the backup ref preserves every commit, so nothing is lost.
        if dirty:
            epoch_suffix = f" e{epoch}" if epoch is not None else ""
            stash_message = f"{_PARK_MESSAGE_PREFIX}{run_id}{epoch_suffix}"
            try:
                before_stashes = set(_stash_commits_by_subject(repo, required=True))
            except WorkspaceParkDeadline:
                raise
            except WorkspaceParkError as exc:
                # The before list is the baseline for "our NEW stash": without
                # it no after-read can prove what the push stored.  Refuse
                # before the push, naming the backup ref that already exists.
                result["error"] = f"created backup ref {backup_ref} but {exc}; no stash was attempted"
                _maybe_emit(record_event, run_id, result)
                return result
            stash_error: WorkspaceParkError | None = None
            try:
                _git(repo, "stash", "push", "-u", "-m", stash_message)
            except WorkspaceParkError as exc:
                stash_error = exc
            # A late reset/index.lock error does not make the newest same-name
            # stash ours.  Compare the whole before/after sets: only one NEW
            # entry with our exact run+epoch can answer, wherever it now sits.
            try:
                stored = _new_stash_for_message(repo, before_stashes, stash_message)
            except WorkspaceParkDeadline:
                raise
            except WorkspaceParkError as exc:
                # The after read FAILED: whether the push stored our work is
                # unknown, not "nothing new".  Keep the ids; the resume's own
                # evidence read decides, and a failed read there refuses too.
                result["stash"] = stash_message
                result["error"] = (
                    f"created backup ref {backup_ref} and attempted stash "
                    f"{stash_message!r}, but the stash list could not be read "
                    f"after the push: {exc}; tree still dirty: {not _tree_is_clean(repo)}"
                )
                _maybe_emit(record_event, run_id, result)
                return result
            if stored is None:
                tree_dirty = not _tree_is_clean(repo)
                detail = f": {stash_error}" if stash_error is not None else ""
                result["tree_dirty"] = tree_dirty
                result["error"] = (
                    f"created backup ref {backup_ref} but no new stash for "
                    f"{stash_message!r} was stored{detail}; tree still dirty: {tree_dirty}"
                )
                _maybe_emit(record_event, run_id, result)
                return result
            result["stash_commit"] = stored
            result["stash"] = stash_message

    try:
        _git(repo, "checkout", "--detach", f"origin/{default_branch}")
    except WorkspaceParkError as exc:
        result["error"] = f"could not detach to origin/{default_branch}: {exc}"
        _maybe_emit(record_event, run_id, result)
        return result

    result["parked"] = True
    # easybutt0n-140 (PR 326 review, point 1): this park is a NEW park of the
    # run; any marker of an earlier park no longer says anything about the
    # tree, so it is void.  Only the park's own marker file is removed.
    try:
        unpark_marker_path(repo).unlink(missing_ok=True)
    except OSError:
        logger.warning("could not remove the unpark marker for run %s", run_id)

    if record_report:
        record_report(
            {
                "schema_version": 2,
                "status": "parked",
                "run_id": run_id,
                "epoch": epoch,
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


def park_workspace(
    run_id: str,
    workspace: str | Path,
    owner: dict[str, Any] | None = None,
    *,
    epoch: int | None = None,
    record_event: Callable[[str, dict[str, Any]], None] | None = None,
    record_report: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Park with a whole-operation bound; ``epoch=None`` reads/writes legacy names.

    The service always supplies an epoch.  Direct library callers can construct
    legacy records for compatibility tests.  A competing status or resume lock
    waits for no more than this bounded park before it can no-op or proceed.
    """
    repo = Path(workspace).expanduser().resolve()
    token = _GIT_DEADLINE.set(time.monotonic() + _PARK_OVERALL_SECONDS)
    try:
        return _park_workspace_impl(
            run_id, workspace, owner, epoch=epoch,
            record_event=record_event, record_report=record_report,
        )
    except WorkspaceParkDeadline as exc:
        # The limit closes the ATTEMPT, not our duty to name work Git already
        # stored.  Evidence reads after expiry MUST NOT return all-null ids.
        _GIT_DEADLINE.reset(token)
        token = None
        result = {
            "parked": False, "run_id": run_id, "epoch": epoch,
            "workspace": str(repo), "from_branch": None, "default_branch": None,
            "backup_ref": None, "stash": None, "stash_commit": None,
            "error": str(exc),
        }
        try:
            evidence = park_epoch_evidence(run_id, repo, epoch)
            result.update({key: evidence[key] for key in ("backup_ref", "stash", "stash_commit")})
            if evidence.get("read_error"):
                # Ids that COULD be read are kept; the failed part is reported,
                # never folded into "no evidence".  Resume re-reads and refuses.
                result["error"] = f"{exc}; {evidence['read_error']}"
        except WorkspaceUnparkError as evidence_error:
            result["error"] = f"{exc}; {evidence_error}"
        _maybe_emit(record_event, run_id, result)
        return result
    finally:
        if token is not None:
            _GIT_DEADLINE.reset(token)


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
                "epoch": result.get("epoch"),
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


def _park_read_errors_refuse(unpark: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """``unpark_workspace`` has ONE error type for its callers.

    Its own strict reads (backup ref, stash list) raise ``WorkspaceParkError``
    when git fails; the resume and the web route only know a refused unpark.
    Converted here once, so no later read can escape as an unhandled error.
    """

    @functools.wraps(unpark)
    def refusing(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return unpark(*args, **kwargs)
        except WorkspaceParkError as exc:
            raise WorkspaceUnparkError(str(exc)) from exc

    return refusing


def unpark_marker_path(repo: Path) -> Path:
    """The marker file for ``repo``: ``<git-dir>/lh-harness/unparked``."""
    git_dir = _git_output(repo, "rev-parse", "--absolute-git-dir") or ".git"
    return Path(git_dir).resolve() / _UNPARK_MARKER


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


def _restore_commit_subject(run_id: str) -> str:
    return f"{_UNPARK_MESSAGE_PREFIX}{run_id}"


def _marker_answers_park(
    marker: dict[str, Any] | None, run_id: str, ref_commit: str, commit: str | None
) -> bool:
    """The marker answers THIS park: run id AND backup ref commit AND stash commit.

    A park whose tree was clean has no stash commit; there ``None`` matches a
    marker without one.  Anything else (an older park, a second park) does not.
    """

    if marker is None or marker.get("run_id") != run_id:
        return False
    if marker.get("backup_ref") != ref_commit:
        return False
    return (marker.get("stash_commit") or None) == commit


def _restore_branch_name(from_branch: str | None, stash_message: str | None) -> str:
    """The branch the restore is committed on, or ``""`` for a detached restore.

    A detached park records from_branch "HEAD" (rev-parse --abbrev-ref), which
    is not a branch name: fall back to the branch the stash message names
    ("On <branch>: ..."), else stay detached at the backup ref.
    """

    branch = from_branch or ""
    if branch == "HEAD":
        branch = _branch_from_stash_message(stash_message or "") or ""
    return branch


def _entry_state(repo: Path, branch: str) -> dict[str, Any]:
    """HEAD, the checked-out branch, ``branch``'s tip and the untracked list.

    Recorded before the first write so a failed step can be undone exactly.
    ``branch`` is the one the restore will ``checkout -B``: its tip (or its
    absence) is kept, because ``checkout -B`` moves it.  ``untracked`` is the
    exact ``ls-files --others`` listing (ignored files are not part of it and
    are never touched).
    """

    head = _git_output(repo, "rev-parse", "HEAD")
    if head is None:
        raise WorkspaceUnparkError(f"workspace {repo} has no HEAD commit")
    abbrev = _git_output(repo, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD"
    checked_out = None if abbrev == "HEAD" else abbrev
    branch_tip: str | None = None
    if branch:
        branch_tip = _git_output(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    untracked = (_git_output(repo, "ls-files", "--others", "--exclude-standard") or "").splitlines()
    return {
        "head": head,
        "checked_out": checked_out,
        "branch": branch,
        "branch_tip": branch_tip,
        "untracked": untracked,
    }


def _restore_entry_state(repo: Path, entry: dict[str, Any]) -> None:
    """Put the tree back to ``entry``: HEAD, both branches, no leftovers.

    Allowed ONLY after the tree has been proven clean: either the park's own
    clean tree, or the exact-match half-applied tree after its reset.  Every
    later change and untracked file is therefore ours.  Order matters: HEAD is
    detached first so no forced checkout can move a branch; ``branch`` gets its
    recorded tip back (or is removed when it did not exist); the entry's own
    branch is checked out again last.  Ignored files are never removed
    (``clean -fd``, never ``-x``).
    """

    try:
        _git(repo, "checkout", "-f", "-q", "--detach", entry["head"])
        _git(repo, "clean", "-fdq")
        branch = entry.get("branch") or ""
        if branch:
            ref = f"refs/heads/{branch}"
            if entry.get("branch_tip"):
                _git(repo, "update-ref", ref, entry["branch_tip"])
            else:
                _git(repo, "update-ref", "-d", ref, check=False)
        if entry.get("checked_out"):
            _git(repo, "checkout", "-f", "-q", entry["checked_out"])
    except WorkspaceParkError as exc:
        raise WorkspaceUnparkError(f"could not put the tree back to its entry state: {exc}") from exc


def _stash_union_tree(repo: Path, commit: str) -> str | None:
    """Tree id of ``commit``'s tree plus the untracked files it carries (^3).

    This is the tree a complete ``stash apply`` of ``commit`` produces on its
    own parent.  Computed in a temporary index; the real index is not touched.
    """

    idx = Path(_git_output(repo, "rev-parse", "--absolute-git-dir") or ".git") / "lh-unpark-probe.index"
    env_idx = {"GIT_INDEX_FILE": str(idx)}
    try:
        _git(repo, "read-tree", commit, env=env_idx)
        if _git_output(repo, "rev-parse", "--verify", "--quiet", f"{commit}^3"):
            listing = _git_output(repo, "ls-tree", "-r", f"{commit}^3") or ""
            proc = subprocess.run(
                git_argv("--no-optional-locks", "-C", str(repo), "update-index", "--index-info"),
                input=listing, capture_output=True, text=True,
                env=child_env(None, **env_idx), timeout=_GIT_TIMEOUT,
            )
            if proc.returncode != 0:
                return None
        return _git_output(repo, "write-tree", env=env_idx)
    except (WorkspaceParkError, subprocess.SubprocessError, OSError):
        return None
    finally:
        try:
            idx.unlink(missing_ok=True)
        except OSError:
            pass


def _worktree_tree(repo: Path) -> str | None:
    """Tree id of the working tree as ``git add -A`` would record it (temporary index)."""

    idx = Path(_git_output(repo, "rev-parse", "--absolute-git-dir") or ".git") / "lh-unpark-probe.index"
    env_idx = {"GIT_INDEX_FILE": str(idx)}
    try:
        _git(repo, "read-tree", "--empty", env=env_idx)
        _git(repo, "add", "-A", env=env_idx)
        return _git_output(repo, "write-tree", env=env_idx)
    except WorkspaceParkError:
        return None
    finally:
        try:
            idx.unlink(missing_ok=True)
        except OSError:
            pass


def _is_restore_commit(repo: Path, run_id: str, head: str, ref_commit: str) -> bool:
    """``head`` is a restore commit of this park: our subject, parent = backup ref."""

    subject = _git_output(repo, "log", "-1", "--format=%s", head) or ""
    if subject != _restore_commit_subject(run_id):
        return False
    parents = (_git_output(repo, "rev-list", "--parents", "-n", "1", head) or "").split()
    return len(parents) >= 2 and parents[1] == ref_commit


def _classify_resume_tree(
    repo: Path, run_id: str, ref_commit: str, commit: str | None
) -> str | None:
    """Classify the tree a resume finds, relative to this park.  Read-only.

    Returns ``"restore_commit"`` (HEAD is our restore commit: the job is done
    bar the marker), ``"half_applied"`` (HEAD is the backup ref and the tree
    differs from it only by our stash's own changes: put back, apply again),
    ``None`` (a tree the park itself left: restore from scratch), or a refusal
    reason string.  Nothing is changed here.
    """

    head = _git_output(repo, "rev-parse", "HEAD")
    if head is None:
        return f"workspace {repo} has no HEAD commit"
    if _is_restore_commit(repo, run_id, head, ref_commit):
        return "restore_commit"
    if _tree_is_clean(repo):
        return None  # the park's own detached tree (or any clean tree): go on
    if head == ref_commit and commit is not None:
        # Where step 3 leaves the tree right before the apply.  Dirty here is
        # our half apply only if the tree equals what the full apply produces.
        expected = _stash_union_tree(repo, commit)
        if expected is not None and _worktree_tree(repo) == expected:
            return "half_applied"
    return (
        f"workspace {repo} has uncommitted changes after the park; refusing to overwrite them"
    )


def _unpark_done(
    repo: Path,
    result: dict[str, Any],
    *,
    run_id: str,
    ref_commit: str,
    commit: str | None,
    reason: str | None,
    record_event: Callable[[str, dict[str, Any]], None] | None,
) -> dict[str, Any]:
    restored_head = _git_output(repo, "rev-parse", "HEAD")
    result["restored_head"] = restored_head
    result["unparked"] = True
    result["reason"] = reason
    _write_marker(
        repo,
        {
            "run_id": run_id,
            "backup_ref": ref_commit,
            "stash_commit": commit,
            "restored_head": restored_head,
            "ts": time.time(),
        },
    )
    _emit_unpark(record_event, result)
    return result


@_park_read_errors_refuse
def unpark_workspace(
    run_id: str,
    workspace: str | Path,
    *,
    backup_ref: str | None,
    stash_commit: str | None,
    stash_message: str | None,
    from_branch: str | None,
    epoch: int | None = None,
    record_event: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Put back the state ``park_workspace`` took away for ``run_id``.

    After the park records are validated, entry state (HEAD, branch, branch
    tip, untracked files included) is recorded before crash recovery and any
    write.  Then, each step checked:

      0. ``backup_ref`` is None: the park had nothing to restore (clean and
         pushed tree).  Nothing is touched; ``reason`` is ``nothing_parked``.
      1. the marker names this park (run id AND backup ref commit AND stash
         commit, all three) -> ``{"unparked": False, "reason": "already"}``.
         A marker of an earlier park of the run is void and ignored.
      2. a branch tip that is neither the backup ref commit nor this park's
         own restore commit -> refuse BEFORE any reset, clean or checkout.
         Upstream moving ahead while the local branch stayed put is not a
         refusal: the run resumes on its own base and merges upstream later.
      3. crash recovery: HEAD or the branch tip is already the restore commit
         of this park and the marker is missing -> put HEAD on that branch,
         write the marker, done, without applying or committing again.  HEAD
         is the backup ref and the tree is exactly our half apply -> put back,
         apply again.  Any other dirty tree -> refuse, change nothing.
      4. ``checkout -B <from_branch> <backup_ref>`` (``--detach`` at the
         backup ref when the run had no branch), then ``stash apply --index``
         of the recorded commit.  The stash's parent IS the backup ref commit,
         so the apply is clean by construction; anything else refuses.
      5. the restore commit ``lh-harness unpark <run_id>``.
      6. the marker is written LAST, then the event ``workspace.unparked``.

    Only exact-match half-applied recovery uses ``reset --hard``.  That path
    and rollback after a failure in 4 or 5 use ``clean -fd`` (never ``-x``);
    ignored files are never touched, and rollback restores the entry state.
    The stash is never dropped (apply, never pop).
    """

    repo = Path(workspace)
    result: dict[str, Any] = {
        "unparked": False,
        "run_id": run_id,
        "epoch": epoch,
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
    if not backup_ref:
        # A clean and pushed park genuinely has nothing to restore.  A newer
        # empty record above an older dirty park is different: never discard
        # evidence merely because the newest record lost its ids (the v6
        # double-park fault).  These probes are read-only and change nothing.
        legacy_incident = run_id == "20261228T030002Z_1df81e1d"
        if epoch is not None or legacy_incident:
            suffix = f".e{epoch}" if epoch is not None else ""
            epoch_suffix = f" e{epoch}" if epoch is not None else ""
            expected_ref = f"{_BACKUP_REF_NS}/{run_id}{suffix}"
            expected_message = f"{_PARK_MESSAGE_PREFIX}{run_id}{epoch_suffix}"
            # Only a successful read may conclude "nothing parked": a failed
            # ref or stash-list read refuses here exactly as the resume does.
            ref_commit = _read_ref_if_present(repo, expected_ref)
            stashes = _stash_commits_by_subject(repo, required=True)
            stash_commits = [commit for commit, subject in stashes.items()
                             if subject.endswith(expected_message)]
        else:
            # A legacy record from an ordinary clean run must not be refused
            # because earlier parked epochs intentionally retain ref/stash data.
            expected_ref = f"{_BACKUP_REF_NS}/{run_id}"
            expected_message = f"{_PARK_MESSAGE_PREFIX}{run_id}"
            ref_commit = None
            stash_commits = []
        if ref_commit or stash_commits:
            ref_detail = ref_commit[:12] if ref_commit else "absent"
            stash_detail = ",".join(commit[:12] for commit in stash_commits) if stash_commits else "absent"
            raise WorkspaceUnparkError(
                f"park record has no backup ref but parked work exists: "
                f"backup ref {expected_ref} ({ref_detail}), stash {expected_message} "
                f"({stash_detail}); refusing to resume without the parked work"
            )
        # easybutt0n-140 (PR 326 review, point 4): parked=True with no backup
        # ref and no stash means the tree was clean and pushed.  The resume
        # goes on as before this PR; nothing is touched and nothing refuses.
        result["reason"] = "nothing_parked"
        _emit_unpark(record_event, result)
        return result
    ref_commit = _read_ref_if_present(repo, backup_ref)
    if not ref_commit:
        raise WorkspaceUnparkError(f"backup ref {backup_ref} is gone")
    # The stash commit is checked against the run id: the record is trusted
    # only as far as the stash's own subject goes.
    commit: str | None = stash_commit
    if commit:
        subject = _git_output(repo, "log", "-1", "--format=%s", commit)
        if subject is None:
            raise WorkspaceUnparkError(f"stash {commit[:12]} for run {run_id} is gone (object not found)")
        expected_subject = stash_message or f"{_PARK_MESSAGE_PREFIX}{run_id}"
        if not subject.strip().endswith(expected_subject):
            raise WorkspaceUnparkError(
                f"stash {commit[:12]} is not a park of run {run_id} "
                f"epoch {epoch!r} with the recorded message (subject {subject[:80]!r})"
            )
    elif stash_message:
        # older parks kept only the message (git shows it as "On <b>: <message>")
        commit = _find_stash_by_message(repo, stash_message, ref_commit)
        if not commit:
            raise WorkspaceUnparkError(
                f"stash {stash_message!r} for run {run_id} is gone (parent {ref_commit[:12]})"
            )
    # else: the park backed up an unpushed but clean tree; nothing to apply.
    if commit:
        parents_text = _git_output(repo, "rev-list", "--parents", "-n", "1", commit)
        if parents_text is None:
            raise WorkspaceUnparkError(f"stash {commit[:12]} for run {run_id} is gone (object not found)")
        parents = parents_text.split()
        if len(parents) < 2 or parents[1] != ref_commit:
            raise WorkspaceUnparkError(
                f"stash {commit[:12]} parent {parents[1][:12] if len(parents) > 1 else '?'} "
                f"is not the backup ref {ref_commit[:12]}"
            )
    marker = _read_marker(repo)
    if _marker_answers_park(marker, run_id, ref_commit, commit):
        result["reason"] = "already"
        result["restored_head"] = marker.get("restored_head")
        _emit_unpark(record_event, result)
        return result
    branch = _restore_branch_name(from_branch, stash_message)
    entry = _entry_state(repo, branch)
    branch_tip = entry["branch_tip"]
    tip_is_restore = branch_tip is not None and _is_restore_commit(
        repo, run_id, branch_tip, ref_commit
    )
    if branch_tip is not None and branch_tip != ref_commit and not tip_is_restore:
        raise WorkspaceUnparkError(
            f"branch {branch} moved after the park "
            f"(tip {branch_tip[:12]} != base {ref_commit[:12]}); refusing to move it"
        )
    recovered = _classify_resume_tree(repo, run_id, ref_commit, commit)
    if recovered == "restore_commit" or tip_is_restore:
        # Steps 4 and 5 completed, the marker did not get written: finish.
        # HEAD may have moved elsewhere since; never rewind the branch tip
        # back to the backup ref and rebuild an already-present restore.
        if recovered == "half_applied":
            raise WorkspaceUnparkError(
                f"workspace {repo} has uncommitted changes after the park; refusing to overwrite them"
            )
        if recovered not in (None, "restore_commit"):
            raise WorkspaceUnparkError(recovered)
        if recovered is None:
            _git(repo, "checkout", branch)
        return _unpark_done(
            repo, result, run_id=run_id, ref_commit=ref_commit, commit=commit,
            reason="finished_after_crash", record_event=record_event,
        )
    if recovered == "half_applied":
        # The tree was clean at the park's own base when step 3 ran; what is
        # in it now is exactly our half apply.  Undo it, then apply again.
        try:
            _git(repo, "reset", "-q", "--hard", ref_commit)
            _git(repo, "clean", "-fdq")
        except WorkspaceParkError as exc:
            raise WorkspaceUnparkError(f"could not undo the half-finished restore: {exc}") from exc
        if not _tree_is_clean(repo):
            raise WorkspaceUnparkError(f"workspace {repo} could not be put back to the backup ref tree")
    elif recovered is not None:
        raise WorkspaceUnparkError(recovered)
    # From here on the tree is clean: every untracked file that appears later
    # is ours, which is what makes the put-back below safe.
    try:
        _checkout_restore_base(repo, branch, ref_commit)
        if commit is not None:
            _git(repo, "stash", "apply", "--index", commit)
            if (_git_output(repo, "ls-files", "-u") or "").strip():
                raise WorkspaceUnparkError(f"stash {commit[:12]} applied but left a conflict in {repo}")
            _git(repo, "add", "-A")
            _git(
                repo,
                "-c",
                "user.name=lh-harness",
                "commit",
                "--allow-empty",
                "-m",
                _restore_commit_subject(run_id),
            )
    except WorkspaceUnparkError as exc:
        _restore_entry_state(repo, entry)
        raise
    except WorkspaceParkError as exc:
        _restore_entry_state(repo, entry)
        raise WorkspaceUnparkError(f"stash {commit[:12]} does not apply cleanly: {exc}") from exc
    return _unpark_done(
        repo, result, run_id=run_id, ref_commit=ref_commit, commit=commit,
        reason=None, record_event=record_event,
    )


def _checkout_restore_base(repo: Path, branch: str, ref_commit: str) -> None:
    """Put HEAD on the backup ref commit: on ``branch`` when there is one
    (``checkout -B`` moves the branch to exactly that commit), else detached."""

    if branch:
        _git(repo, "checkout", "-B", branch, ref_commit)
    else:
        _git(repo, "checkout", "--detach", ref_commit)


def _branch_from_stash_message(message: str) -> str | None:
    """``On main: lh-harness park x`` -> ``main``; None when not in that shape."""

    match = re.match(r"^On (.+?): ", message)
    return match.group(1) if match else None


def _find_stash_by_message(repo: Path, message: str, parent: str) -> str | None:
    """Older parks kept only the message: match message AND parent, exactly one."""

    if not message:
        return None
    # Distinguish a FAILED list read (refuse: reason) from a successful EMPTY
    # list (the stash is gone: "is gone", as before).  _git_output alone
    # cannot: it returns None for both.
    proc = _git(repo, "stash", "list", "--format=%H %P %gs", check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "stash list failed").strip()
        raise WorkspaceUnparkError(f"read stash list failed while looking for stash {message!r}: {detail[:400]}")
    listing = proc.stdout or ""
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
