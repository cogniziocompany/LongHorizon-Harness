"""Does a scratch tree hold a repository whose work exists only there?

easybutt0n-579.  ``scratch.py`` asks this before it removes a run's scratch
tree.  The tree is PROTECTED when any git repository in it, nested ones
too, has a github remote AND a commit on no remote branch or a changed
file.  The whole folder is then kept and named once in the log.

Fail closed: git that cannot be read protects.  A repository without a
remote is a fixture to this rule (pytest's ``init``-commit repositories,
1,994 of them in the measured population) and does not protect;
``protect.md`` in the spec folder says what a real repository without a
remote costs us.

Cost: ``git remote`` (~1 ms, no network) is the only call a fixture pays,
and a repository without a github remote is never asked more.
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..safe_subprocess import child_env, git_argv

GIT_TIMEOUT_SECONDS = 10.0
MAX_DEPTH = 16
MAX_REPOS = 256
PRUNE = frozenset({"node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".ruff_cache", ".tox", ".pytest_cache"})
GITHUB_HOSTS = ("github.com",)

STATE_PROTECTED_GIT = "protected_git"
STATE_PROTECTED_UNREAD = "protected_unread"


@dataclass(frozen=True)
class ProtectVerdict:
    protected: bool
    state: str = ""
    reason: str = ""
    repo: str = ""
    repos_seen: int = 0

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*git_argv("--no-optional-locks", "-C", str(repo), *args)],
        capture_output=True,
        text=True,
        env=child_env(),
        timeout=GIT_TIMEOUT_SECONDS,
        check=False,
    )


def find_repos(tree: Path) -> tuple[list[Path], str]:
    """Repository roots under ``tree`` (``tree`` itself included).

    Returns ``(repos, why_unread)``.  The walk never follows a link or
    enters git metadata, prunes dependency and cache folders, and is
    bounded by ``MAX_DEPTH`` and ``MAX_REPOS``.  It enters a repository's
    working tree only when ``.gitmodules`` declares that another repository
    may be nested there.  A bound or an unreadable directory yields a
    non-empty ``why_unread``: the caller protects on it.
    """

    repos: list[Path] = []
    walk_errors: list[str] = []

    def walk_error(exc: OSError) -> None:
        walk_errors.append(f"{exc.filename or tree}: {exc.strerror or exc}")

    base = len(tree.parts)
    for dirpath, dirnames, filenames in os.walk(tree, followlinks=False, onerror=walk_error):
        if walk_errors:
            return repos, f"cannot read a directory: {walk_errors[0]}"
        here = Path(dirpath)
        if ".git" in dirnames or ".git" in filenames:
            repos.append(here)
            if ".gitmodules" in filenames:
                dirnames[:] = [d for d in dirnames if d != ".git" and d not in PRUNE]
            else:
                dirnames[:] = []
        else:
            dirnames[:] = [d for d in dirnames if d not in PRUNE]
        if len(repos) >= MAX_REPOS:
            return repos, f"more than {MAX_REPOS} repositories; not read to the end"
        too_deep = len(here.parts) - base >= MAX_DEPTH
        if too_deep and dirnames:
            return repos, f"deeper than {MAX_DEPTH}; not read to the end"
        if too_deep:
            dirnames[:] = []
    if walk_errors:
        return repos, f"cannot read a directory: {walk_errors[0]}"
    return repos, ""


def _github_remote(repo: Path) -> tuple[bool, str]:
    """``(github, why_unknown)``.

    Two calls, no network.  ``git rev-parse --git-dir`` first: rc 0 means
    git can read the repository at all (rc 128 on a corrupt ``.git``, the
    one the dry run found at ``c26-probe4``); without it "no remote" could
    not be told from "cannot read".  Then the CONFIGURED remote urls
    (``remote.*.url``, ``remote.*.pushurl``): the text a person wrote.
    ``git remote get-url`` is not used on purpose - it applies
    ``url.<x>.insteadOf`` rewrites, so a github remote behind a mirror
    rewrite would read as the mirror.  A readable repository with NO remote
    is a fixture to this rule (pytest's ``init``-commit repositories, 1,994
    in the measured population): it answers ``(False, "")`` and is asked
    nothing more.
    ``why_unknown`` non-empty means git did not answer: no remote can be
    proved absent, so the caller protects.
    """

    try:
        ok = _run_git(repo, "rev-parse", "--git-dir")
        if ok.returncode != 0:
            return False, f"git cannot read the repository: {ok.stderr.strip()[:120]}"
        r = _run_git(repo, "config", "--get-regexp", r"^remote\..*\.(url|pushurl)$")
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"git failed: {exc or type(exc).__name__}"
    if r.returncode == 1:  # git's own "no match": a readable repository with no remote
        return False, ""
    if r.returncode != 0:
        return False, f"git config exited {r.returncode}: {r.stderr.strip()[:120]}"
    return any(any(host in line for host in GITHUB_HOSTS) for line in r.stdout.splitlines()), ""


def _work_only_here(repo: Path) -> bool | None:
    """True: local-only refs, a detached HEAD, a lock or a change.  None: unknown.

    ``--all`` includes every local branch and ``refs/stash``; adding HEAD
    also includes a commit reachable only from a detached HEAD.  An unborn
    HEAD is retried with ``--all`` alone so other local refs are not lost.
    """

    try:
        unpushed = _run_git(repo, "rev-list", "--count", "HEAD", "--all", "--not", "--remotes")
        if unpushed.returncode != 0 and (
            "ambiguous argument" in unpushed.stderr or "bad revision" in unpushed.stderr
        ):
            unpushed = _run_git(repo, "rev-list", "--count", "--all", "--not", "--remotes")
        if unpushed.returncode != 0:
            return None
        try:
            if int(unpushed.stdout.strip() or "0") > 0:
                return True
        except ValueError:
            return None

        # --no-optional-locks lets status read through an index lock.  The
        # lock itself means an operation may be in progress: unknown = keep.
        lock = _run_git(repo, "rev-parse", "--git-path", "index.lock")
        lock_lines = lock.stdout.splitlines()
        if lock.returncode != 0 or len(lock_lines) != 1 or not lock_lines[0].strip():
            return None
        lock_path = Path(lock_lines[0].strip())
        if not lock_path.is_absolute():
            lock_path = repo / lock_path
        try:
            os.lstat(lock_path)
        except FileNotFoundError:
            pass
        except OSError:
            return None
        else:
            return True

        dirty = _run_git(repo, "status", "--porcelain")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if dirty.returncode != 0:
        return None
    return bool(dirty.stdout.strip())


def inspect_tree(tree: Path) -> ProtectVerdict:
    """The verdict for one scratch tree.  Never raises; unknown protects."""

    try:
        st = os.lstat(tree)
    except FileNotFoundError:
        return ProtectVerdict(False, "missing", "the scratch tree is already gone")
    except OSError as exc:
        return ProtectVerdict(True, STATE_PROTECTED_UNREAD, f"cannot stat the scratch tree: {exc}")
    if not os.path.isdir(tree) or os.path.islink(tree):
        return ProtectVerdict(False, "not_a_directory")
    try:
        repos, why = find_repos(tree)
    except OSError as exc:
        return ProtectVerdict(True, STATE_PROTECTED_UNREAD, f"cannot walk the scratch tree: {exc}")
    if why:
        return ProtectVerdict(True, STATE_PROTECTED_UNREAD, why, repos_seen=len(repos))
    for repo in repos:
        github, unknown = _github_remote(repo)
        if unknown:
            return ProtectVerdict(True, STATE_PROTECTED_UNREAD, unknown, str(repo), len(repos))
        if not github:
            continue
        only = _work_only_here(repo)
        if only is None:
            return ProtectVerdict(True, STATE_PROTECTED_UNREAD, "git rev-list / status failed", str(repo), len(repos))
        if only:
            return ProtectVerdict(True, STATE_PROTECTED_GIT, "github remote and a commit or change on no remote", str(repo), len(repos))
    return ProtectVerdict(False, "clear", "no github repository with work that exists only here", repos_seen=len(repos))


__all__ = [
    "GITHUB_HOSTS",
    "GIT_TIMEOUT_SECONDS",
    "MAX_DEPTH",
    "MAX_REPOS",
    "STATE_PROTECTED_GIT",
    "STATE_PROTECTED_UNREAD",
    "ProtectVerdict",
    "find_repos",
    "inspect_tree",
]
