"""easybutt0n-176: one request stays one piece of work through the whole cycle.

Equal enqueues at the same moment, a service that dies at each point between the
failure of the entry and its successor, and restarts after that: one entry, one
successor, and nothing more on any later pass.  Both stores.
"""
import asyncio
import threading

import pytest

from lh_harness.launcher import Launcher
from tests.webapi.test_launcher_quota_backoff import _config, _Supervisor
from tests.webapi.test_queue_requeue_once import store  # noqa: F401

CAUSE = "provider 429 Too Many Requests"


class Killed(BaseException):
    """The process is gone: no handler of the launcher may catch it."""


def _same_request(store):  # noqa: F811
    """Eight equal enqueues at the same moment; the one entry they make."""
    gate, made = threading.Barrier(8), []

    def enqueue() -> None:
        gate.wait()
        made.append(
            store.create(
                {"name": "cycle", "task": "do it", "workspace": "/w/cycle", "max_rounds": 2, "trio": "kimi",
                 "dedup_key": "cycle:1", "requested_by": "test"}
            ).queue_id
        )

    threads = [threading.Thread(target=enqueue) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(made) == 8 and len(set(made)) == 1
    return store.get(made[0])


def _launcher(store, root, fail: bool) -> Launcher:  # noqa: F811
    supervisor = _Supervisor(root)
    supervisor.fail_with = ConnectionError(CAUSE) if fail else None
    return Launcher(supervisor, store, queue_config=_config(), probe_open_pr=None)


def _fails(store, root, entry, path: str) -> Launcher:  # noqa: F811
    """A launcher whose next tick fails the entry, before or after its run began."""
    launcher = _launcher(store, root, fail=path == "at launch")
    if path == "after its run began":
        asyncio.run(launcher.tick())
        run_id = store.get(entry.queue_id).run_id
        assert run_id
        launcher.supervisor.finish(run_id, "failed", {"abort_reason": "provider_timeout", "failure_reason": "executor episode timed out"})
    return launcher


def _successors(store, entry):  # noqa: F811
    return [e for e in store.list() if e.retry_of == entry.queue_id]


@pytest.mark.parametrize("path", ["at launch", "after its run began"])
@pytest.mark.parametrize("dies_at", ["never", "before the successor", "after the successor", "at the last write"])
def test_one_request_one_successor_whenever_the_service_dies(store, tmp_path, monkeypatch, dies_at, path) -> None:  # noqa: F811
    root = tmp_path / "runs"
    root.mkdir(exist_ok=True)
    entry = _same_request(store)
    first = _fails(store, root, entry, path)
    with monkeypatch.context() as patch:
        real_requeue, real_update = store.requeue, store.update

        def requeue(*args, **kwargs):
            if dies_at == "before the successor":
                raise Killed
            made = real_requeue(*args, **kwargs)
            if dies_at == "after the successor":
                raise Killed
            if dies_at == "at the last write":
                patch.setattr(store, "update", lambda *a, **k: (_ for _ in ()).throw(Killed()))
            return made

        patch.setattr(store, "requeue", requeue)
        if dies_at == "never":
            asyncio.run(first.tick())
        else:
            with pytest.raises(Killed):
                asyncio.run(first.tick())
    assert store.get(entry.queue_id).status == "failed"

    for _ in range(3):  # each one a service that knows only the store
        asyncio.run(_launcher(store, root, fail=False).tick())
    [successor] = _successors(store, entry)
    assert successor.attempt == 2
    assert not _successors(store, successor)
    failed = store.get(entry.queue_id)
    assert not failed.skip_reasons or not failed.skip_reasons[-1].startswith("retry owed: ")
    if dies_at == "never":
        assert not any(reason.startswith("retry owed: ") for reason in failed.skip_reasons)


def test_a_failure_without_a_retry_owes_nothing(store) -> None:  # noqa: F811
    entry = _same_request(store)
    assert store.mark_failed(entry.queue_id, "invalid task").skip_reasons == []
    assert store.get(entry.queue_id).skip_reasons == []
