"""The adapter records a cgroup OOM kill that happens INSIDE a worker.

easybutt0n-516: the evidence is the worker cgroup's own ``oom_kill`` counter
RISING across ONE episode.  The reader takes its cgroup root as a parameter,
so this drives a fake cgroup folder under ``tmp_path``: no real cgroup is
touched.  The counter rises for EVERY process in the group, so the adapter
also records whether the AGENT's OWN process ended by SIGKILL (exit code -9
or 137, or the shell's line "Killed" as the END of the agent's output),
under ``memory_kill["agent_killed"]``.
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


@pytest.mark.parametrize(
    "label,tail,agent_killed,exit_code", [
        ("agent alive", "printf 'done\\n'", False, 0),
        ("exit -9", "kill -9 $$", True, -9),
        ("exit 137", "( sleep 0.1 & kill -9 $!; wait ); exit 137", True, 137),
        ("killed line", "printf 'Killed\\n' >&2; exit 1", True, 1),
        ("killed line, healthy end", "printf 'Killed\\n' >&2; exit 0", False, 0),
        ("killed in the middle",
         "printf 'Killed\\nstill working\\nthe end\\n' >&2; exit 0", False, 0),
    ],
)
def test_a_risen_counter_is_recorded_with_the_death_of_the_agent(
    tmp_path, label, tail, agent_killed, exit_code
):
    """(a), (i) A rise leaves the evidence AND says whether the AGENT died."""
    folder = _write_cgroup(tmp_path, oom_kill=3)
    # The child raises the counter itself, as the kernel's OOM killer would.
    child = (f"printf 'started\\n'; printf 'oom_kill 5\\n' >> {folder / 'memory.events'}; "
             f"{tail}")
    result = _run(tmp_path, child)
    memory_kill = result.metadata.get("memory_kill")
    assert memory_kill is not None, label
    assert memory_kill["kills"] == 2, label
    assert memory_kill["limit_bytes"] == _TWO_GIB, label
    assert memory_kill["peak_bytes"] == _TWO_GIB, label
    assert memory_kill["agent_killed"] is agent_killed, label
    assert result.metadata["exit_code"] == exit_code, label
    # A healthy episode stays healthy; a dead one is an error.
    assert result.status == ("error" if agent_killed else "done"), label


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


@pytest.mark.parametrize("reason", ["timeout", "stall"])
def test_a_kill_by_the_harness_is_not_the_kernels(reason):
    """The harness kills with the same signal; its own reason tells them apart."""
    from types import SimpleNamespace

    ended = SimpleNamespace(exit_code=-9, stdout="", stderr="Killed", termination_reason=reason)
    assert CommandAgentAdapter._agent_was_killed(ended) is False
    ended.termination_reason = None
    assert CommandAgentAdapter._agent_was_killed(ended) is True
