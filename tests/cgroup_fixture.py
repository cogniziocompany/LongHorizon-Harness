"""easybutt0n-493 job A, slice 4: ONE shared fixture for the cgroup cases.

The four cgroup test files need the SAME thing: a NEW directory of the test's
own, one level BELOW the service's cgroup base, in which the build's own
``_prepare_child_cgroup`` makes a ``worker-<nonce>`` child.  Each of the four
files used to write that boilerplate out for itself, and each of them asked
the question in the WRONG ORDER: it called ``mkdir`` FIRST and asked about the
delegation afterwards.  On a runner that does not own its cgroup the
``mkdir`` raised ``PermissionError`` and the case FAILED with that error --
the promised skip, which names the missing delegation, never happened.

THE ORDER HERE.  The delegation is asked BEFORE the directory is made, so
the question is answered before anything is attempted, and the failure mode
of a runner that does not own its cgroup is a SKIP and never a bare
``PermissionError`` out of a ``mkdir``:

* the process's own cgroup names no ``0::`` path -> no cgroup v2 at all;
* the PARENT of the new directory has no delegated subtree -> nothing can
  be made in it;
* the base directory cannot be created -> ``PermissionError`` (the runner does
  not own its cgroup), or the file system is read-only;
* the directory that was just made has no delegated subtree -> no child
  cgroup can be made in it, and the directory this helper made is removed
  again before the skip.

Each of those SKIPS the case with a reason naming the path: the message
begins with ``no delegated cgroup: `` and carries the path and the reason.
Any OTHER error is NOT a skip: it stays an error, because an unexpected
failure must not be hidden behind a skip.

THE CLEANUP.  The helper removes ONLY what it made itself: the base
directory it created (and only when it created it, and only when no child
cgroup is left in it), never a directory it found already there and never
anything above it.  Every removal names an ABSOLUTE path.
"""

from __future__ import annotations

import errno
from pathlib import Path

import pytest

from lh_harness import worker_isolation as wi

#: The prefix every message of this helper begins with.
SKIP_REASON_PREFIX = "no delegated cgroup: "


def service_base() -> str | None:
    """The PARENT of this process's own cgroup: where the delegation lives.

    ``None`` when ``/proc/self/cgroup`` names no ``0::`` path at all, which
    means this host has no cgroup v2 for this process.
    """

    own = wi.own_cgroup_path()
    if not own:
        return None
    return own.rstrip("/").rsplit("/", 1)[0]


def skip_reason(path: str, reason: str) -> str:
    """The skip message: the prefix, the path, and the reason."""

    return f"{SKIP_REASON_PREFIX}{path}: {reason}"


def _is_read_only_fs(exc: OSError) -> bool:
    """Is this ``OSError`` the file system refusing to be written to?"""

    return exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM)


def make_base_dir(base_path: str) -> Path:
    """Make the NEW base directory of the fixture, or skip the case.

    The delegation is asked FIRST, on the PARENT of the new directory: that
    parent exists and carries the delegated controllers, so the question has
    an answer BEFORE anything is created.  Only then is the new directory
    made, and only then is the delegation asked of the new directory itself.

    A ``PermissionError`` (the runner does not own its cgroup), a read-only
    file system, and a subtree that is not writable all SKIP the case with a
    reason naming the path.  Any other error propagates: an unexpected
    failure is an error, never a skip.

    Returns the ABSOLUTE path of the directory that was created.
    """

    directory = (wi.CGROUP_ROOT / base_path.strip("/")).resolve()
    parent = directory.parent
    parent_cgroup = "/" + str(parent.relative_to(wi.CGROUP_ROOT.resolve()))
    if not wi.cgroup_subtree_writable(parent_cgroup):
        pytest.skip(
            skip_reason(
                str(directory),
                f"the parent {parent} has no delegated subtree here, so no child "
                "cgroup can be made in it",
            )
        )
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except PermissionError as exc:
        pytest.skip(
            skip_reason(str(directory), f"PermissionError: {exc.strerror or exc}")
        )
    except OSError as exc:
        if _is_read_only_fs(exc):
            pytest.skip(
                skip_reason(str(directory), f"the file system is read-only: {exc}")
            )
        raise
    # The NEW directory itself must carry the delegation, or no child cgroup
    # can be made inside it: ask the question of the directory just made.
    if not wi.cgroup_subtree_writable(base_path):
        remove_base_dir(directory)
        pytest.skip(
            skip_reason(
                str(directory),
                "the new directory has no delegated subtree here, so no child "
                "cgroup can be made in it",
            )
        )
    return directory


def remove_base_dir(directory: Path) -> None:
    """Remove the base directory the helper made itself.

    Only a directory with NO child cgroup left in it is removed, and only an
    ABSOLUTE path is passed to ``rmdir``.  A directory this helper did not
    create is LEFT ALONE: the caller passes the path the helper returned, and
    the helper only ever returns a path it made.

    The emptiness that matters here is the emptiness of the CGROUP, not of the
    directory: a cgroup directory always holds the kernel's own control files
    (``cgroup.procs``, ``cgroup.events`` and the rest), so an empty cgroup is
    NOT an empty directory.  Only a child DIRECTORY means something of the
    test's own is still in there, and then the base is LEFT ALONE.
    """

    if not directory.is_absolute():
        return
    try:
        if not directory.is_dir():
            return
        for entry in directory.iterdir():
            try:
                if entry.is_dir():
                    # A child cgroup is still in here: leave the base alone.
                    return
            except OSError:
                return
        directory.rmdir()
    except OSError:
        pass


def base_path_for(nonce: str, prefix: str = "eb493-fixture") -> str:
    """The cgroup path of this test's own base directory, one level below the base."""

    base = service_base()
    if not base:
        pytest.skip(
            skip_reason(
                "/sys/fs/cgroup",
                "/proc/self/cgroup names no 0:: path, so this host has no cgroup v2",
            )
        )
    return f"{base.rstrip('/')}/{prefix}-{nonce}"
