"""What a dead worker may have left running, asked by everyone who starts work after it.

easybutt0n-493 slice C.  A worker that dies by SIGKILL or out of memory leaves
the shells of its roles alive.  Whoever starts something in its place -- the
resumed worker, a retry, the launcher's successor, the ``-r1`` of a service
restart -- calls this first and starts NOTHING while there is a doubt.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .utils.episode_registry import NO_REGISTRY, settle_lost_episodes

#: The one word of the refusal.  The launcher's non-retryable list carries it.
LOST_EPISODE_UNSETTLED = "lost_episode_unsettled"

#: Below a run's role ledger directory.
REGISTRY_DIR = "episodes"


def _events(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    found = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            found.append(item)
    return found


def settle_lost_processes(role_dir: Path, run_id: str) -> tuple[list[dict[str, Any]], str]:
    """End what the lost worker left running; ``(entries, doubt)``, doubt empty when settled.

    The last ``role_harness_start`` says what that worker kept.  ``True``: a
    registry, so a missing one is a doubt.  ``False``: an environment without
    local processes, nothing to end.  No answer at all: an older build, and
    then an executor that never reported its end is a doubt, because nothing
    can prove that its process is gone.
    """

    kept: Any = None
    executor_open = False
    try:
        events = _events(role_dir / "events.jsonl")
    except OSError as exc:
        return [], f"the ledger of the lost worker is not readable ({type(exc).__name__})"
    for event in events:
        name = event.get("event")
        if name == "role_harness_start":
            kept, executor_open = event.get("episode_registry"), False
        elif name in ("executor_role_start", "executor_role_done"):
            executor_open = name == "executor_role_start"
    report = settle_lost_episodes(role_dir / REGISTRY_DIR, run_id)
    entries = [dict(entry) for entry in report.entries]
    if not report.ok:
        return entries, report.reason
    if report.reason == NO_REGISTRY and kept is True:
        return entries, "the registry of the lost worker is missing"
    if report.reason == NO_REGISTRY and kept is not False and executor_open:
        return entries, "the lost worker ran an older build that kept no registry of its processes"
    return entries, ""


def successor_doubt(runs_root: Path | str | None, run_id: str | None, *, worker_alive: bool = False) -> str:
    """Why no successor of ``run_id`` may start, or "" when it may.

    Never raises: what can not be answered is a doubt.  A living worker owns its
    processes, so nothing is ended then.
    """

    if runs_root is None or not run_id:
        return ""
    if worker_alive:
        return f"{LOST_EPISODE_UNSETTLED}: the worker of run {run_id} is still alive"
    try:
        run_dir = Path(runs_root) / run_id
        if Path(run_id).name != run_id or run_id in (".", ".."):
            return f"{LOST_EPISODE_UNSETTLED}: the run id is not a directory name"
        _, doubt = settle_lost_processes(run_dir / "lh_harness" / "role_orchestration", run_id)
    except Exception as exc:  # noqa: BLE001 - an unanswered question is a doubt
        doubt = f"the processes of the lost worker could not be read ({type(exc).__name__})"
    return f"{LOST_EPISODE_UNSETTLED}: {doubt[:600]}" if doubt else ""
