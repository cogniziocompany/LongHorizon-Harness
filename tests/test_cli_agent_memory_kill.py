"""The adapter records a cgroup OOM kill that happens INSIDE a worker.

easybutt0n-516: ``classify_memory_death`` names the death of the WORKER
itself and never sees a child the kernel killed inside a worker that lives
on.  The evidence is the worker cgroup's own ``oom_kill`` counter RISING
across ONE episode; "Killed", exit 137 and signal 9 are not evidence.  The
reader takes its cgroup root as a parameter, so this drives a fake cgroup
folder under ``tmp_path``: no real cgroup is touched.

easybutt0n-516 (correction): the counter rises for EVERY process in the
worker's group, also for a test command the agent started.  So the adapter
records whether the AGENT's OWN process ended by SIGKILL, under
``memory_kill["agent_killed"]``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from lh_harness.adapters.cli_agent import CommandAgentAdapter
from lh_harness.environment.local import LocalEnvironment
from lh_harness.types import EpisodeBudget
from lh_harness.worker_isolation import read_scope_oom_kills

_TWO_GIB = 2 * 1024 * 1024 * 1024


def _write_cgroup(root: Path, *, oom_kill: int) -> Path:
    """Create a fake cgroup folder holding the three files we read."""
    folder = root / "fake.scope"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "memory.events").write_text(
        f"low 0\nhigh 0\nmax 3\noom {oom_kill}\noom_kill {oom_kill}\n", encoding="utf-8")
    (folder / "memory.max").write_text(str(_TWO_GIB), encoding="utf-8")
    (folder / "memory.peak").write_text(str(_TWO_GIB), encoding="utf-8")
    return folder


def _run(tmp_path, template, *, cgroup_path="fake.scope"):
    """Run ONE episode of a real short child process against the fake cgroup."""
    adapter = CommandAgentAdapter(
        command_template=template, workspace_path=str(tmp_path),
        cgroup_path=cgroup_path, cgroup_root=tmp_path,
    )
    budget = EpisodeBudget(max_duration_seconds=60, stall_seconds=30)
    return asyncio.run(adapter.run_episode("prompt", LocalEnvironment(), budget))


def test_the_reader_takes_its_cgroup_root_as_a_parameter(tmp_path):
    """The reader reads a cgroup root the caller names, not a fixed path."""
    _write_cgroup(tmp_path, oom_kill=7)
    assert read_scope_oom_kills("fake.scope", cgroup_root=tmp_path) == 7


def test_a_risen_counter_is_recorded_on_the_episode_metadata(tmp_path):
    """(i) A real short child that bumps the counter leaves the evidence."""
    folder = _write_cgroup(tmp_path, oom_kill=3)
    # The child raises the counter itself, as the kernel's OOM killer would.
    child = (
        f"printf 'started\\n'; printf 'oom_kill 5\\n' >> {folder / 'memory.events'}; "
        f"printf 'done\\n'")
    result = _run(tmp_path, child)
    memory_kill = result.metadata.get("memory_kill")
    assert memory_kill is not None
    assert memory_kill["kills"] == 2
    assert memory_kill["limit_bytes"] == _TWO_GIB
    assert memory_kill["peak_bytes"] == _TWO_GIB
    assert memory_kill["agent_killed"] is False  # the agent ended by itself
    assert result.status == "done"  # a healthy episode stays healthy
    assert result.error is None


@pytest.mark.parametrize(
    "cgroup_path", ["fake.scope", "does/not/exist.scope"])  # no rise, or unreadable
def test_no_rise_records_no_memory_kill(tmp_path, cgroup_path):
    """No rise, or no readable counter, means no evidence at all."""
    _write_cgroup(tmp_path, oom_kill=3)
    result = _run(tmp_path, "printf 'started\\n'", cgroup_path=cgroup_path)
    assert "memory_kill" not in result.metadata
    assert result.status == "done"
    assert result.error is None


def test_reading_the_cgroup_never_raises_on_a_broken_folder(tmp_path):
    """The reader swallows every read error and reports None."""
    broken = tmp_path / "broken.scope"
    broken.mkdir(parents=True, exist_ok=True)
    (broken / "memory.events").write_text("not a number\n", encoding="utf-8")
    assert read_scope_oom_kills("broken.scope", cgroup_root=tmp_path) is None
    assert read_scope_oom_kills(None, cgroup_root=tmp_path) is None


def test_a_killed_agent_is_recorded_as_the_agent_being_killed(tmp_path):
    """The adapter says the AGENT itself was killed, not just its group."""
    folder = _write_cgroup(tmp_path, oom_kill=3)
    # The counter rises and then the kernel kills the agent's own process.
    child = (
        f"printf 'started\\n'; printf 'oom_kill 5\\n' >> {folder / 'memory.events'}; "
        f"kill -9 $$")
    result = _run(tmp_path, child)
    memory_kill = result.metadata.get("memory_kill")
    assert memory_kill is not None
    assert memory_kill["kills"] == 2
    assert memory_kill["agent_killed"] is True
    assert result.status == "error"
