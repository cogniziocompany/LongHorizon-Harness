"""Does a scratch tree hold a repository whose work exists only there?

easybutt0n-579.  ``scratch.py`` asks this before it removes a run's scratch
tree.  The tree is PROTECTED when any git repository in it, nested ones
too, has a github remote AND a commit on no remote branch or a changed
file.  The whole folder is then kept and named once in the log.

Fail closed: git that cannot be read protects.  A repository without a
remote is a fixture to this rule (pytest's ``init``-commit repositories,
1,994 of them on ct110) and does not protect; ``protect.md`` in the spec
folder says what a real repository without a remote costs us.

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

    Returns ``(repos, why_unread)``.  The walk never enters a repository's
    own tree once it is found, never follows a link, prunes dependency and
    cache folders, and is bounded by ``MAX_DEPTH`` and ``MAX_REPOS``.  A
    bound that cut the search short yields a non-empty ``why_unread``, and
    an unreadable directory likewise: the caller protects on it.
    """

    repos: list[Path] = []
    base = len(tree.parts)
    for dirpath, dirnames, filenames in os.walk(tree, followlinks=False, onerror=lambda e: None):
        here = Path(dirpath)
        if ".git" in dirnames or ".git" in filenames:
            repos.append(here)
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
    on ct110): it answers ``(False, "")`` and is asked nothing more.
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
    """True: a commit on no remote branch, or a changed file.  False: neither.  None: git failed."""

    try:
        unpushed = _run_git(repo, "rev-list", "--count", "HEAD", "--not", "--remotes")
        if unpushed.returncode == 0:
            try:
                if int(unpushed.stdout.strip() or "0") > 0:
                    return True
            except ValueError:
                return None
        elif "ambiguous argument" not in unpushed.stderr and "bad revision" not in unpushed.stderr:
            return None  # a real failure, not an unborn branch
        dirty = _run_git(repo, "status", "--porcelain")
    except (OSError, subprocess.SubprocessError):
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
