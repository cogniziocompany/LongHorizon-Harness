"""easybutt0n-415: the ``cli.py`` failure writers mask before they reach disk.

``_write_argparse_failure`` and ``_write_bootstrap_failure`` persist a run's
durable ``report.json`` (and, for bootstrap, ``events.jsonl``) when the worker
dies before any run state exists.  Both carry free text — argparse echoes the
rejected argv value verbatim, and an exception message / traceback can embed a
clone URL — so each must route through the one write-time masking function.

Every value here is SYNTHETIC and built at runtime by concatenation so no
full token-shaped literal appears in this file (the PR gate's gitleaks job is
blocking).  Variables are set and cleared only through ``monkeypatch`` and are
never printed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lh_harness import cli
from lh_harness.credential_mask import GH_TOKEN_MARKER

# Synthetic stand-ins, assembled at runtime; asserted on exactly.
SYN_GH = "ghp_" + "SYNTHETICcli" + "0" * 25
SYN_URL = f"https://x-access-token:{SYN_GH}@github.com/x/y"


@pytest.fixture
def clean_secret_env(monkeypatch):
    """Remove every listed secret variable so the unit under test sees only
    the variables each test sets (same isolation as the masking unit tests)."""
    from lh_harness.experience.redact import SECRET_ENV_VAR_NAMES
    from lh_harness import caller_auth

    for name in SECRET_ENV_VAR_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(caller_auth, "_CAPTURED_SECRETS", {})
    return monkeypatch


def _walk_text(root: Path) -> str:
    """Concatenate every regular file under ``root`` (the run-dir walk)."""
    chunks = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


def test_argparse_failure_report_is_masked(tmp_path: Path, clean_secret_env) -> None:
    # The rejected argv value is echoed by argparse into ``message``; the raw
    # ``--task`` value lands in ``task``.  Neither may survive on disk.
    message = f"argument --workspace-base-mode: invalid choice: '{SYN_GH}' (choose from 'clone', 'none')"
    argv = [
        "lh-harness",
        "run",
        f"--task={SYN_URL}",
        f"--run-id=r-{tmp_path.name}",
        f"--runs-root={tmp_path / 'runs'}",
        f"--workspace-base-mode={SYN_GH}",
    ]
    cli._write_argparse_failure(argv, message, {"max_rounds": 3})

    on_disk = _walk_text(tmp_path)
    assert SYN_GH not in on_disk
    assert GH_TOKEN_MARKER in on_disk
    report = json.loads((tmp_path / "runs" / f"r-{tmp_path.name}" / "lh_harness" / "report.json").read_text(encoding="utf-8"))
    assert report["abort_reason"] == "argparse_failure"
    assert SYN_GH not in report["error"]
    assert GH_TOKEN_MARKER in report["error"]
    assert report["task"] == f"https://x-access-token:{GH_TOKEN_MARKER}@github.com/x/y"


def test_bootstrap_failure_report_and_events_are_masked(tmp_path: Path, clean_secret_env) -> None:
    log_dir = tmp_path / "lh_harness"
    log_dir.mkdir()
    exc = RuntimeError(f"agent setup failed cloning {SYN_URL} with key {SYN_GH}")

    cli._write_bootstrap_failure(str(log_dir), f"task ref {SYN_GH}", exc, max_rounds=3)

    on_disk = _walk_text(tmp_path)
    assert SYN_GH not in on_disk
    assert GH_TOKEN_MARKER in on_disk

    for report_path in (log_dir / "report.json", log_dir / "role_orchestration" / "report.json"):
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["abort_reason"] == "worker_bootstrap_failure"
        assert SYN_GH not in report["error"]
        assert GH_TOKEN_MARKER in report["error"]
        assert SYN_GH not in report["task"]
        assert SYN_GH not in report["traceback_tail"]
        assert GH_TOKEN_MARKER in report["traceback_tail"]

    events = [
        json.loads(line)
        for line in (log_dir / "role_orchestration" / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(events) == 1
    assert events[0]["event"] == "role_harness_failed"
    assert SYN_GH not in events[0]["reason"]
    assert GH_TOKEN_MARKER in events[0]["reason"]
    assert SYN_GH not in events[0]["traceback_tail"]


def test_failure_writers_mask_token_shape_without_env(tmp_path: Path, clean_secret_env) -> None:
    # Rule (b) alone: the token shape is masked even when GH_TOKEN is unset,
    # so a leaked token in argv/exception text never reaches disk.
    clean_secret_env.delenv("GH_TOKEN", raising=False)
    log_dir = tmp_path / "lh_harness"
    log_dir.mkdir()

    cli._write_bootstrap_failure(str(log_dir), "task", ValueError(f"found {SYN_GH}"), max_rounds=1)

    on_disk = _walk_text(tmp_path)
    assert SYN_GH not in on_disk
    assert GH_TOKEN_MARKER in on_disk


def test_failure_writer_leaves_non_secret_text_untouched(tmp_path: Path, clean_secret_env) -> None:
    # A short, non-token-shaped message is written verbatim — no over-masking.
    log_dir = tmp_path / "lh_harness"
    log_dir.mkdir()

    cli._write_bootstrap_failure(str(log_dir), "task", RuntimeError("boom"), max_rounds=3)

    report = json.loads((log_dir / "report.json").read_text(encoding="utf-8"))
    assert report["error"] == "boom"
    assert report["task"] == "task"
    assert GH_TOKEN_MARKER not in json.dumps(report)
