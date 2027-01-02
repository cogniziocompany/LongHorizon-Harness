"""easybutt0n-493: the end of a run's cgroup reads the kernel's list again on every pass.

Stand-ins for the kernel reads, so these run on every host, delegated or not.
"""
import os
import signal

import pytest

from lh_harness.utils import episode_registry as reg

PATH = "/base/run"


class Kernel:
    """A cgroup whose members end when a signal in ``deadly`` reaches them."""

    def __init__(self, monkeypatch, pids, deadly=(signal.SIGTERM, signal.SIGKILL), on_signal=None):
        self.pids, self.sent, self.deadly, self.on_signal = list(pids), [], deadly, on_signal
        self.below = False
        sample = reg._read_process(os.getpid())
        monkeypatch.setattr(reg, "_cgroup_procs_now", lambda path: list(self.pids))
        monkeypatch.setattr(
            reg, "_read_process",
            lambda pid: type(sample)(**{**sample.__dict__, "pid": pid, "start_ticks": str(pid)}) if pid in self.pids else None,
        )
        monkeypatch.setattr(reg, "_signal", self.signal)
        monkeypatch.setattr(reg, "_cgroup_children", lambda path: self.below)

    def signal(self, record, members, number):
        for member in list(members):
            self.sent.append((member.pid, number))
            if self.on_signal:
                self.on_signal(self, member.pid, number)
            if number in self.deadly and member.pid in self.pids:
                self.pids.remove(member.pid)


def end(grace=0.2, timeout=1.0):
    return reg._end_cgroup({"cgroup": PATH}, PATH, grace, timeout)


def test_a_child_born_after_the_first_reading_is_ended(monkeypatch):
    def fork(kernel, pid, number):
        if pid == 1001:
            kernel.pids.append(1002)

    kernel = Kernel(monkeypatch, [1001], on_signal=fork)
    assert end() == "ended"
    assert kernel.sent == [(1001, signal.SIGTERM), (1002, signal.SIGTERM)]


def test_a_child_born_after_the_grace_is_killed(monkeypatch):
    def fork(kernel, pid, number):
        if pid == 1001 and number == signal.SIGKILL:
            kernel.pids.append(1002)

    kernel = Kernel(monkeypatch, [1001], deadly=(signal.SIGKILL,), on_signal=fork)
    assert end() == "ended"
    assert kernel.sent == [(1001, signal.SIGTERM), (1001, signal.SIGKILL), (1002, signal.SIGKILL)]


def test_a_member_is_asked_once_and_a_survivor_stays_open(monkeypatch):
    kernel = Kernel(monkeypatch, [1001], deadly=())
    assert end(grace=0.1, timeout=0.3) == "survived"
    assert kernel.sent.count((1001, signal.SIGTERM)) == 1
    assert (1001, signal.SIGKILL) in kernel.sent


def test_the_service_itself_is_never_signalled(monkeypatch):
    kernel = Kernel(monkeypatch, [1001, os.getpid()])
    with pytest.raises(reg._ScanError):
        end()
    assert kernel.sent == []


def test_a_member_that_hides_in_a_child_cgroup_is_never_called_ended(monkeypatch):
    def hide(kernel, pid, number):
        kernel.pids.remove(pid)  # it left the list by moving down, it still lives
        kernel.below = True

    kernel = Kernel(monkeypatch, [1001], deadly=(), on_signal=hide)
    with pytest.raises(reg._ScanError):
        end()


@pytest.mark.parametrize("below, doubt", [(False, None), (True, "refused"), (None, "unreadable")])
def test_a_cgroup_below_is_a_doubt_before_any_signal(monkeypatch, tmp_path, below, doubt):
    from lh_harness import worker_isolation

    run = tmp_path / "base" / "run"
    run.mkdir(parents=True)
    (run / "cgroup.subtree_control").write_text("")
    monkeypatch.setattr(reg, "_cgroup_root", lambda: str(tmp_path))
    monkeypatch.setattr(worker_isolation, "_worker_cgroup_base", lambda: "/base")
    monkeypatch.setattr(reg, "_cgroup_children", lambda path: below)

    class Reading:
        def members(self, path):
            return []

    assert reg._cgroup_doubt({}, PATH, set(), Reading())[0] == doubt


def test_the_children_are_read_from_the_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(reg, "_cgroup_root", lambda: str(tmp_path))
    run = tmp_path / "base" / "run"
    assert reg._cgroup_children(PATH) is None
    run.mkdir(parents=True)
    (run / "cgroup.procs").write_text("")
    assert reg._cgroup_children(PATH) is False
    (run / "deeper").mkdir()
    assert reg._cgroup_children(PATH) is True
