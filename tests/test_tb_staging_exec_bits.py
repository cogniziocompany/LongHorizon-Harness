"""Unit test for ``staging.ensure_exec_bits`` (easybutt0n-414).

Stages one fake task in a temp dir whose ``tests/test.sh`` sits at mode 0644
(the mode the external Terminal-Bench staging lands scripts at) and asserts
that after :func:`staging.ensure_exec_bits` the script is executable (0755)
while its content is byte-identical (sha256 unchanged).  No harbor
dependency: the helper is pure filesystem logic.
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

# The helper lives in the TB-harness source tree, not the top-level package.
_REPO_ROOT = Path(__file__).resolve().parent.parent
_TB_HARNESS_SRC = _REPO_ROOT / "eval" / "TB-harness" / "Harness" / "src"
if str(_TB_HARNESS_SRC) not in sys.path:
    sys.path.insert(0, str(_TB_HARNESS_SRC))

from staging import ensure_exec_bits  # noqa: E402


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_ensure_exec_bits_makes_staged_sh_executable_without_changing_content(
    tmp_path: Path,
) -> None:
    # One fake task, staged the way the external clone stages it: 0644 .sh.
    task = tmp_path / "fake_task"
    tests_dir = task / "tests"
    tests_dir.mkdir(parents=True)
    script = tests_dir / "test.sh"
    script.write_text("#!/bin/bash\necho fake task\n")
    os.chmod(script, 0o644)
    # A sibling non-.sh file must be left alone.
    readme = task / "task.yaml"
    readme.write_text("description: fake task\n")
    os.chmod(readme, 0o644)

    before_sha = _sha256(script)

    changed = ensure_exec_bits(str(tmp_path))

    assert changed == 1
    assert (script.stat().st_mode & 0o777) == 0o755
    assert _sha256(script) == before_sha
    # Non-.sh content untouched, and its mode was never touched either.
    assert (readme.stat().st_mode & 0o777) == 0o644


def test_ensure_exec_bits_is_idempotent_and_counts_only_changes(tmp_path: Path) -> None:
    script = tmp_path / "nested" / "deep.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/bash\necho deep\n")
    os.chmod(script, 0o644)

    first = ensure_exec_bits(str(tmp_path))
    assert first == 1
    assert (script.stat().st_mode & 0o777) == 0o755

    # Second pass: nothing changed, so the count is 0 and the mode holds.
    assert ensure_exec_bits(str(tmp_path)) == 0
    assert (script.stat().st_mode & 0o777) == 0o755


def test_ensure_exec_bits_missing_dir_returns_zero(tmp_path: Path) -> None:
    assert ensure_exec_bits(str(tmp_path / "not-staged-yet")) == 0
