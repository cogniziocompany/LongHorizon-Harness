"""Post-staging filesystem fixes for the staged Terminal-Bench task tree.

Terminal-Bench 2.1 task data is not stored in this repository; the operator
stages it (external clone or symlink, README step 2) into
``datasets/terminal-bench-2-1/tasks`` before a run.  That staging lands every
task shell script (``tests/test.sh`` and the other ``*.sh``) at mode 0644.
The harbor verifier executes those scripts from a read-only tests mount, so
a non-executable script dies with ``rc=126`` (permission denied) on every
affected task.

:func:`ensure_exec_bits` is invoked by the run entry point immediately after
the dataset path resolves and before ``harbor run``.
"""

from __future__ import annotations

import os
import sys

_TARGET_MODE = 0o755


def ensure_exec_bits(tasks_dir) -> int:
    """Set mode 0755 on every ``*.sh`` under ``tasks_dir`` (recursively).

    Returns the number of files whose mode was actually changed.  File
    content is never modified -- only the mode bits are touched.  A missing
    directory (nothing staged yet) is not an error and returns 0.
    """
    root = str(tasks_dir)
    try:
        entries = sorted(_walk_sh_files(root))
    except OSError:
        return 0
    changed = 0
    for path in entries:
        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError:
            continue
        if mode != _TARGET_MODE:
            try:
                os.chmod(path, _TARGET_MODE)
                changed += 1
            except OSError:
                continue
    return changed


def _walk_sh_files(root: str):
    """Yield every ``*.sh`` file path under ``root`` (recursive)."""
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.endswith(".sh"):
                yield os.path.join(dirpath, name)


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m staging <tasks_dir>", file=sys.stderr)
        return 2
    changed = ensure_exec_bits(args[0])
    print(f"ensure_exec_bits: {changed} *.sh file(s) set to 0755 under {args[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
