from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from lh_harness.queue import (
    QueueStore,
    compute_arg_digest,
    default_queue_config,
    queue_config_from_config,
)
from lh_harness.webapi.server import create_app


def _fixture(tmp_path: Path):
    root = tmp_path / "runs"
    root.mkdir(parents=True)
    return root


def test_queue_store_creates_entry(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    entry = store.create(
        {
            "name": "test",
            "task": "do something",
            "workspace": "./workspace",
            "max_rounds": 5,
            "roles": "kimi",
            "priority": 10,
            "requested_by": "ci",
        }
    )
    assert entry.queue_id.startswith("q-")
    assert entry.status == "pending"
    assert (root / "queue" / f"{entry.queue_id}.json").is_file()


def test_queue_store_validates_required_fields(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    with pytest.raises(ValueError, match="task must be a string"):
        store.create({"name": "x", "workspace": "w", "trio": "kimi", "requested_by": "ci"})
    with pytest.raises(ValueError, match="name is required"):
        store.create({"task": "x", "workspace": "w", "trio": "kimi", "requested_by": "ci"})
    with pytest.raises(ValueError, match="workspace is required"):
        store.create({"name": "x", "task": "x", "trio": "kimi", "requested_by": "ci"})
    with pytest.raises(ValueError, match="requested_by is required"):
        store.create({"name": "x", "task": "x", "workspace": "w", "trio": "kimi"})


def test_queue_store_accepts_task_file(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    task_path = tmp_path / "task.md"
    task_path.write_text("file task", encoding="utf-8")
    store = QueueStore(root)
    entry = store.create(
        {
            "name": "from file",
            "task_file": str(task_path),
            "workspace": "./workspace",
            "trio": "qwen",
            "priority": 0,
            "requested_by": "fleet",
        }
    )
    assert entry.task == "file task"
    assert entry.trio == "qwen"


def test_queue_store_rejects_both_task_and_task_file(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    with pytest.raises(ValueError, match="task or task_file, not both"):
        store.create(
            {
                "name": "x",
                "task": "a",
                "task_file": "/tmp/task.md",
                "workspace": "w",
                "trio": "kimi",
                "requested_by": "ci",
            }
        )


def test_queue_store_lists_and_sorts(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    low = store.create(
        {"name": "low", "task": "t", "workspace": "w", "trio": "kimi", "priority": 1, "requested_by": "ci"}
    )
    high = store.create(
        {"name": "high", "task": "t", "workspace": "w", "trio": "kimi", "priority": 10, "requested_by": "ci"}
    )
    items = store.list()
    assert [item.queue_id for item in items] == [high.queue_id, low.queue_id]


def test_queue_store_priority_update(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    entry = store.create(
        {"name": "x", "task": "t", "workspace": "w", "trio": "kimi", "priority": 1, "requested_by": "ci"}
    )
    updated = store.set_priority(entry.queue_id, 42)
    assert updated is not None
    assert updated.priority == 42


def test_queue_store_delete_pending(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    entry = store.create(
        {"name": "x", "task": "t", "workspace": "w", "trio": "kimi", "priority": 0, "requested_by": "ci"}
    )
    removed = store.delete(entry.queue_id)
    assert removed is not None
    assert store.get(entry.queue_id) is None


def test_queue_store_mark_launched_and_done(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    entry = store.create(
        {"name": "x", "task": "t", "workspace": "w", "trio": "kimi", "priority": 0, "requested_by": "ci"}
    )
    launched = store.mark_launched(entry.queue_id, "run-123")
    assert launched is not None
    assert launched.status == "launched"
    assert launched.run_id == "run-123"
    done = store.mark_done(entry.queue_id, reason="completed")
    assert done is not None
    assert done.status == "done"
    assert done.reason == "completed"


def test_api_queue_create_requires_auth(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    app = create_app(runs_root=root, auth_token="secret")
    client = TestClient(app)
    payload = {
        "name": "x",
        "task": "t",
        "workspace": "w",
        "trio": "kimi",
        "priority": 0,
        "requested_by": "ci",
    }
    assert client.post("/api/queue", json=payload).status_code == 401
    response = client.post("/api/queue", json=payload, headers={"Authorization": "Bearer secret"})
    assert response.status_code == 200
    assert response.json()["queue_id"].startswith("q-")


def test_api_queue_list_and_delete(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    app = create_app(runs_root=root)
    client = TestClient(app)
    created = client.post(
        "/api/queue",
        json={
            "name": "list-me",
            "task": "t",
            "workspace": "w",
            "trio": "kimi",
            "priority": 5,
            "requested_by": "ci",
        },
    )
    queue_id = created.json()["queue_id"]
    listed = client.get("/api/queue").json()
    assert any(item["queue_id"] == queue_id for item in listed["entries"])
    assert listed["counts"]["pending"] == 1

    deleted = client.delete(f"/api/queue/{queue_id}")
    assert deleted.status_code == 200
    assert client.get("/api/queue").json()["counts"]["pending"] == 0


def test_api_queue_delete_rejects_non_pending(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    entry = store.create(
        {"name": "x", "task": "t", "workspace": "w", "trio": "kimi", "priority": 0, "requested_by": "ci"}
    )
    store.mark_launched(entry.queue_id, "run-1")
    app = create_app(runs_root=root)
    client = TestClient(app)
    assert client.delete(f"/api/queue/{entry.queue_id}").status_code == 409


def test_api_queue_priority_update(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    app = create_app(runs_root=root)
    client = TestClient(app)
    created = client.post(
        "/api/queue",
        json={
            "name": "prio",
            "task": "t",
            "workspace": "w",
            "trio": "kimi",
            "priority": 1,
            "requested_by": "ci",
        },
    ).json()
    updated = client.post(f"/api/queue/{created['queue_id']}/priority", json={"priority": 99}).json()
    assert updated["priority"] == 99


def test_api_queue_priority_rejects_non_pending(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    entry = store.create(
        {"name": "x", "task": "t", "workspace": "w", "trio": "kimi", "priority": 0, "requested_by": "ci"}
    )
    store.mark_launched(entry.queue_id, "run-1")
    app = create_app(runs_root=root)
    client = TestClient(app)
    assert client.post(f"/api/queue/{entry.queue_id}/priority", json={"priority": 5}).status_code == 409


def test_api_queue_validation_rejects_bad_trio(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    app = create_app(runs_root=root)
    client = TestClient(app)
    response = client.post(
        "/api/queue",
        json={
            "name": "x",
            "task": "t",
            "workspace": "w",
            "trio": "unknown",
            "priority": 0,
            "requested_by": "ci",
        },
    )
    assert response.status_code == 422


def test_api_queue_status_filter(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    pending = store.create(
        {"name": "p", "task": "t", "workspace": "w", "trio": "kimi", "priority": 0, "requested_by": "ci"}
    )
    launched = store.create(
        {"name": "l", "task": "t", "workspace": "w", "trio": "kimi", "priority": 0, "requested_by": "ci"}
    )
    store.mark_launched(launched.queue_id, "run-1")
    app = create_app(runs_root=root)
    client = TestClient(app)
    assert len(client.get("/api/queue?status=pending").json()["entries"]) == 1
    assert len(client.get("/api/queue?status=launched").json()["entries"]) == 1
    assert client.get("/api/queue?status=bad").status_code == 422


def test_default_queue_config_shape() -> None:
    config = default_queue_config()
    assert set(config) == {
        "trios",
        "capacity",
        "node_max_runs",
        "observe",
        "occupancy_ignore_dirty",
        "default_time_limit_minutes",
        "protected_trios",
    }
    assert set(config["trios"]) == {"kimi", "qwen"}
    assert config["capacity"]["kimi_max"] == 3
    assert config["capacity"]["qwen_max"] == 1
    assert config["capacity"]["min_healthy_keys"] == 2
    # Shadow (observe) mode is off by default: today's launch behaviour is
    # byte-for-byte unchanged until the flag is flipped (task 173).
    assert config["observe"] is False
    # Occupancy is on by default (task 173 scope 4): dirty trees and
    # upstream-less unpushed branches count as occupied unless the overseer
    # flips the per-environment override.
    assert config["occupancy_ignore_dirty"] is False
    # No per-task wall-clock limit unless configured (task fc-H2).
    assert config["default_time_limit_minutes"] is None
    # Paxton's standing rule (LHH-QUEUE-PROTECT-DOCS, 2026-10-12): the
    # kimi/glm/qwen trios are protected from runtime edits by default.
    assert config["protected_trios"] == ("kimi", "glm", "qwen")


def test_queue_config_from_project_config() -> None:
    project = {
        "queue": {
            "trios": {
                "kimi": {"agent": "claude_code", "model": "kimi-test", "mcp_profile": "ops"},
            },
            "capacity": {"kimi_max": 2, "qwen_max": 0, "min_healthy_keys": 1, "key_health_url": "http://health", "poll_seconds": 5},
        }
    }
    config = queue_config_from_config(project)
    assert config["trios"]["kimi"]["agent"] == "claude_code"
    assert config["trios"]["kimi"]["model"] == "kimi-test"
    assert config["trios"]["qwen"]["agent"] == "codex"
    assert config["capacity"]["kimi_max"] == 2
    assert config["capacity"]["qwen_max"] == 0
    assert config["capacity"]["poll_seconds"] == 5
    assert config["observe"] is False


def test_api_queue_config_endpoint(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    app = create_app(runs_root=root)
    client = TestClient(app)
    response = client.get("/api/queue/config")
    assert response.status_code == 200
    data = response.json()
    assert data["capacity"]["kimi_max"] == 3




def test_project_config_queue_observe_flag(tmp_path: Path) -> None:
    """``[queue] observe`` round-trips through load_run_defaults (task 173)."""

    from lh_harness.config import ProjectConfigError, load_run_defaults

    config = tmp_path / "config.toml"
    config.write_text("[queue]\nobserve = true\n", encoding="utf-8")
    assert load_run_defaults(config)["queue"]["observe"] is True

    # Default stays false with no observe key at all.
    config2 = tmp_path / "config2.toml"
    config2.write_text("[queue.capacity]\npoll_seconds = 5\n", encoding="utf-8")
    assert load_run_defaults(config2)["queue"]["observe"] is False

    config3 = tmp_path / "config3.toml"
    config3.write_text("[queue]\nobserve = \"yes\"\n", encoding="utf-8")
    with pytest.raises(ProjectConfigError, match="observe"):
        load_run_defaults(config3)


def test_api_queue_requires_json_content_type(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    app = create_app(runs_root=root)
    client = TestClient(app)
    response = client.post("/api/queue", data='{"name":"x"}', headers={"Content-Type": "text/plain"})
    assert response.status_code == 415


# --- easybutt0n-176: the argument digest ---------------------------------
#
# Every NEW queue entry carries ``arg_digest``: a 64-hex-character digest of
# the request fields that decide the work, computed by the server with the
# same sha256-over-sorted-json form the run supervisor uses for its
# idempotency fingerprint.  Two identical requests get the same digest; the
# fields that differ between two identical requests (queue id, timestamps,
# requester session, status) are deliberately NOT covered.


_DIGEST_BODY = {
    "name": "digest task",
    "task": "do the thing",
    "workspace": "./workspace",
    "max_rounds": 5,
    "trio": "kimi",
    "priority": 3,
    "requested_by": "ci",
    "requester": {
        "kind": "ai",
        "name": "codex",
        "host": "worker-1",
        "agent": "codex",
        "session_id": "8f14e45fceea167a5a36dedd4bea2543",
        "cwd": "/home/harness",
    },
}


def _digest_body(**overrides: object) -> dict:
    """A request body, with ``overrides`` applied.

    Every body carries a distinct ``dedup_key`` so the store's duplicate-NAME
    guard does not refuse the second entry: an explicit dedup key marks
    deliberate orchestrator work and skips the name check.  The key is itself
    a covered field, so a body that must digest the SAME as another one has
    to carry the SAME key -- ``_digest_body`` therefore keeps one key per
    distinct request, and the "same request twice" test reuses the body
    unchanged.
    """
    body = dict(_DIGEST_BODY)
    body.update(overrides)
    return body


def _enqueue(store: QueueStore, body: dict, *, dedup: str) -> object:
    """Create an entry from ``body`` under the given dedup key."""
    return store.create(dict(body, dedup_key=dedup))


def test_arg_digest_is_64_hex_on_every_new_entry(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    entry = store.create(dict(_DIGEST_BODY, dedup_key="d1"))
    assert entry.arg_digest is not None
    assert len(entry.arg_digest) == 64
    assert all(char in "0123456789abcdef" for char in entry.arg_digest)
    # The digest survives the round-trip through the file store.
    read = store.get(entry.queue_id)
    assert read is not None
    assert read.arg_digest == entry.arg_digest


def test_arg_digest_is_stable_for_the_same_request(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    body = dict(_DIGEST_BODY, dedup_key="same-request")
    first = store.create(dict(body))
    second = store.create(dict(body))
    # The store's own idempotent-enqueue semantics: the second enqueue of the
    # same dedup key resolves to the non-terminal entry that already holds it.
    assert second.queue_id == first.queue_id
    # Either way the digest is the same: it covers WHAT was asked, not WHEN
    # the request was made or WHICH entry it became.
    assert first.arg_digest == second.arg_digest
    # The digest is a pure function of the request: the same request fields
    # digest the same way in a SECOND store, on a second entry, with a
    # different queue id and a different timestamp.
    other_root = _fixture(tmp_path / "other")
    other_store = QueueStore(other_root)
    other = other_store.create(dict(body))
    assert other.queue_id != first.queue_id
    assert other.arg_digest == first.arg_digest


def test_arg_digest_ignores_request_key_order(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    straight_body = dict(_DIGEST_BODY, dedup_key="key-order")
    straight = store.create(dict(straight_body))
    shuffled_body = {
        key: straight_body[key] for key in reversed(list(straight_body))
    }
    shuffled = store.create(shuffled_body)
    assert straight.arg_digest == shuffled.arg_digest


def test_arg_digest_changes_with_the_deciding_fields(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    base = store.create(dict(_DIGEST_BODY, dedup_key="base")).arg_digest
    for index, (field, value) in enumerate(
        (
            ("task", "do a DIFFERENT thing"),
            ("trio", "qwen"),
            ("workspace", "./other-workspace"),
            ("name", "a different name"),
            ("max_rounds", 9),
        )
    ):
        body = dict(_DIGEST_BODY, dedup_key=f"changed-{index}")
        body[field] = value
        assert store.create(body).arg_digest != base, field


def test_arg_digest_ignores_requester_session_and_time(tmp_path: Path) -> None:
    # TWO stores, so the second enqueue really creates a second entry: the
    # same store would answer a repeated dedup key with the FIRST entry
    # (idempotent enqueue) and never compute a second digest.
    base = QueueStore(_fixture(tmp_path / "a")).create(dict(_DIGEST_BODY)).arg_digest
    # A DIFFERENT requester session asks for the same work: the session says
    # WHO is asking, not WHAT was asked, so the digest is the same.
    other_session = dict(_DIGEST_BODY)
    other_session["requester"] = dict(_DIGEST_BODY["requester"])
    other_session["requester"]["session_id"] = "00000000000000000000000000000000"
    other_session["requester"]["session_ref"] = "000000"
    other = QueueStore(_fixture(tmp_path / "b")).create(other_session)
    assert other.arg_digest == base
    # The entry's own times do not change the digest either: two entries
    # created a moment apart still carry the same digest.
    later = QueueStore(_fixture(tmp_path / "c")).create(dict(_DIGEST_BODY))
    assert later.arg_digest == base


def test_arg_digest_is_none_for_an_old_entry_and_is_not_rewritten(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    # An entry written BEFORE the field existed: no "arg_digest" key at all.
    legacy = {
        "queue_id": "q-legacy001",
        "name": "legacy",
        "task": "old work",
        "workspace": "./workspace",
        "max_rounds": 3,
        "trio": "kimi",
        "priority": 0,
        "requested_by": "ci",
        "status": "pending",
        "created_at": 1000.0,
        "updated_at": 1000.0,
    }
    path = root / "queue" / "q-legacy001.json"
    path.write_text(json.dumps(legacy), encoding="utf-8")
    read = store.get("q-legacy001")
    assert read is not None
    assert read.arg_digest is None  # reads as None, never an error
    # And it is NOT rewritten: the file on disk still has no digest.
    assert "arg_digest" not in json.loads(path.read_text(encoding="utf-8"))


def test_arg_digest_handles_non_ascii_text(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    body = dict(_DIGEST_BODY, dedup_key="non-ascii")
    body["task"] = "baue die Grüße über die Brücke – 你好"
    entry = store.create(dict(body))
    assert entry.arg_digest is not None
    assert len(entry.arg_digest) == 64
    assert all(char in "0123456789abcdef" for char in entry.arg_digest)
    # The same non-ASCII request digests the same way ...
    assert store.create(dict(body)).arg_digest == entry.arg_digest
    # ... and a different non-ASCII text digests differently.
    other = dict(body, dedup_key="non-ascii-2")
    other["task"] = "baue die Grüße über die Brücke – 你好吗"
    assert store.create(other).arg_digest != entry.arg_digest


def test_arg_digest_is_visible_on_a_single_entry_read(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    store = QueueStore(root)
    entry = store.create(dict(_DIGEST_BODY, dedup_key="visible"))
    read = store.get(entry.queue_id)
    assert read is not None
    assert read.arg_digest == entry.arg_digest
    # The summary/list path keeps its shape: the entry list is unchanged in
    # what it reports about the work, and the digest rides along on the
    # entry exactly like dedup_key does.
    listed = store.list()
    assert [item.queue_id for item in listed] == [entry.queue_id]
    assert listed[0].arg_digest == entry.arg_digest


def test_arg_digest_is_not_in_the_http_summary_view(tmp_path: Path) -> None:
    """The digest is a record of ONE entry, so it shows where ONE entry is
    read -- and nowhere else.

    The list views keep the shape they had before the digest existed: the
    full list and the ``view=summary`` list carry no ``arg_digest`` key at
    all.  The single-entry read carries it.
    """
    root = _fixture(tmp_path)
    app = create_app(runs_root=root)
    client = TestClient(app)
    created = client.post(
        "/api/queue",
        json={
            "name": "digest-view",
            "task": "t",
            "workspace": "w",
            "trio": "kimi",
            "priority": 0,
            "requested_by": "ci",
        },
    )
    queue_id = created.json()["queue_id"]
    # The single entry read shows the digest.
    single = client.get(f"/api/queue/{queue_id}").json()
    assert len(single["arg_digest"]) == 64
    # The list views do NOT: the summary list stays exactly as it was.
    for path in ("/api/queue", "/api/queue?view=summary", "/api/queue?view=full"):
        entries = client.get(path).json()["entries"]
        assert entries, path
        for item in entries:
            assert "arg_digest" not in item, path


def test_arg_digest_is_the_supervisor_fingerprint_form(tmp_path: Path) -> None:
    """The digest is computed in the ONE form the run supervisor uses for
    its idempotency fingerprint.  The two VALUES are not comparable: the
    supervisor covers other fields, the per-launch run id among them."""
    import hashlib

    request = {
        "name": "form",
        "task": "do the thing",
        "workspace": "w",
        "max_rounds": 3,
        "trio": "kimi",
        "priority": 0,
        "requested_by": "ci",
    }
    expected = hashlib.sha256(
        json.dumps(request, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    assert compute_arg_digest(request) == expected


def test_arg_digest_ignores_the_server_observation_stamps(tmp_path: Path) -> None:
    """The client address and the verified caller are NOT part of the digest.

    Both are stamped on by the SERVER after the request was read: they say
    who called, not what was asked, and they differ between two identical
    requests from different clients.  Covering them would give two
    identical requests two different digests.
    """
    root = _fixture(tmp_path)
    # The SAME request, asked by two different clients.  The request is the
    # same all the way down (same dedup key included -- it is a covered
    # field), so the two entries are two different entries that ask for the
    # same work: only the server's own observation stamps differ.
    first = QueueStore(_fixture(tmp_path / "a")).create(
        dict(_DIGEST_BODY, dedup_key="observed"),
        observed_addr="10.0.0.1",
        verified_caller="caller-a",
    )
    second = QueueStore(_fixture(tmp_path / "b")).create(
        dict(_DIGEST_BODY, dedup_key="observed"),
        observed_addr="10.0.0.2",
        verified_caller="caller-b",
    )
    assert first.queue_id != second.queue_id
    assert first.arg_digest == second.arg_digest
    # The stamps ARE recorded on the entry -- they are just not digested.
    assert first.requester is not None
    assert first.requester["observed_addr"] == "10.0.0.1"
    assert second.requester is not None
    assert second.requester["verified_caller"] == "caller-b"


def test_arg_digest_carries_over_to_a_retry(tmp_path: Path) -> None:
    """A retry is a NEW entry, so it carries a digest too -- of the same
    request, because a retry asks for the same work."""
    root = _fixture(tmp_path)
    store = QueueStore(root)
    entry = store.create(dict(_DIGEST_BODY, dedup_key="retry-digest"))
    store.mark_failed(entry.queue_id, "provider_quota | run failed")
    successor = store.requeue(entry.queue_id, "provider_quota")
    assert successor is not None
    assert successor.arg_digest == entry.arg_digest


def test_arg_digest_is_none_for_a_retry_of_an_old_entry(tmp_path: Path) -> None:
    """A retry of a LEGACY entry has no digest: a backfill could not know
    what was asked."""
    root = _fixture(tmp_path)
    store = QueueStore(root)
    legacy = {
        "queue_id": "q-legacy002",
        "name": "legacy",
        "task": "old work",
        "workspace": "./workspace",
        "max_rounds": 3,
        "trio": "kimi",
        "priority": 0,
        "requested_by": "ci",
        "status": "failed",
        "created_at": 1000.0,
        "updated_at": 1000.0,
    }
    path = root / "queue" / "q-legacy002.json"
    path.write_text(json.dumps(legacy), encoding="utf-8")
    successor = store.requeue("q-legacy002", "provider_quota")
    assert successor is not None
    assert successor.arg_digest is None


# ---------------------------------------------------------------------------
# easybutt0n-176: atomic enqueue in the FILE store.
#
# Two equal enqueues at the SAME MOMENT must yield exactly ONE queue entry.
# Before the lock, the dedup lookup, the normalized-name check and the write
# were three separate steps with nothing holding them together, so callers
# that all missed the lookup before any of them wrote each minted an entry.
#
# The tests below drive the REAL store: real threads, real processes, a real
# SIGKILL, and the real lock file.
# ---------------------------------------------------------------------------

import multiprocessing  # noqa: E402
import os  # noqa: E402
import signal  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

from lh_harness import queue as queue_module  # noqa: E402
from lh_harness.queue import (  # noqa: E402
    DuplicateQueueEntryError,
    _ENQUEUE_LOCK_FILE,
    _ENQUEUE_LOCK_TIMEOUT_SECONDS,
)


def _concurrent_body(**overrides):
    body = {
        "name": "concurrent-task",
        "task": "do the thing",
        "workspace": "./workspace",
        "trio": "kimi",
        "requested_by": "ci",
    }
    body.update(overrides)
    return body


def _concurrent_rounds(rounds: int, workers: int, make_body, check):
    """Run ``rounds`` rounds of ``workers`` simultaneous equal enqueues.

    Every round starts from a FRESH dedup key: with the same key every round
    after the first would find the entry the first round left behind and
    correctly return it, which would hide the race instead of measuring it.
    Each round is checked on its own (``check``), because a round with its own
    key legitimately leaves its own entry behind.

    ``check(round_index, ids, errors)`` sees the ids the callers GOT and the
    errors the callers were refused with -- a refusal is a correct outcome for
    the duplicate-name case, so the helper does not judge them.
    """
    for round_index in range(rounds):
        body = make_body(round_index)
        barrier = threading.Barrier(workers)
        ids: list[str] = []
        errors: list[str] = []

        def worker() -> None:
            try:
                barrier.wait(timeout=60)
                ids.append(store.create(dict(body)).queue_id)
            except Exception as exc:  # noqa: BLE001 - reported below, not swallowed
                errors.append(f"{type(exc).__name__}: {exc}")

        store = QueueStore(root)
        threads = [threading.Thread(target=worker) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
            assert not thread.is_alive(), "a concurrent enqueue thread did not finish"
        check(round_index, ids, errors)


def test_concurrent_equal_enqueues_make_one_entry_across_threads(tmp_path: Path) -> None:
    """Four threads, ONE equal enqueue each, at the same moment: ONE entry.

    Every one of the four callers must get THAT entry back -- the second
    equal request resolves to the first entry, exactly as a later (sequential)
    duplicate does today.
    """
    global root, store
    root = _fixture(tmp_path)
    store = QueueStore(root)

    def check(round_index: int, ids: list[str], errors: list[str]) -> None:
        assert not errors, errors
        entries = [e for e in QueueStore(root).list() if e.dedup_key == f"concurrent-key-{round_index}"]
        assert len(entries) == 1, (
            f"round {round_index}: one equal enqueue must make ONE entry, "
            f"got {len(entries)}: {[e.queue_id for e in entries]}"
        )
        assert len(set(ids)) == 1, (
            f"round {round_index}: all four callers must get the SAME entry id, "
            f"got {ids}"
        )
        assert ids[0] == entries[0].queue_id

    _concurrent_rounds(
        20, 4, lambda i: _concurrent_body(dedup_key=f"concurrent-key-{i}"), check
    )


def test_concurrent_equal_enqueues_make_one_entry_across_processes(tmp_path: Path) -> None:
    """THREE REAL PROCESSES, one equal enqueue each: ONE entry.

    The processes are real (``subprocess``, one interpreter each), so the lock
    has to hold between PROCESSES, not only between threads.
    """
    root = _fixture(tmp_path)
    script = """
import json, sys
sys.path.insert(0, {src!r})
from lh_harness.queue import QueueStore
store = QueueStore({root!r})
entry = store.create(json.loads({body!r}))
print(entry.queue_id)
"""
    src = str(Path(queue_module.__file__).resolve().parents[1])
    for round_index in range(5):
        body = _concurrent_body(dedup_key=f"concurrent-proc-key-{round_index}")
        code = script.format(src=src, root=str(root), body=json.dumps(body))
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", code],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(3)
        ]
        ids = []
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            assert proc.returncode == 0, err
            ids.append(out.strip())
        entries = [
            e
            for e in QueueStore(root).list()
            if e.dedup_key == f"concurrent-proc-key-{round_index}"
        ]
        assert len(entries) == 1, (
            f"round {round_index}: three equal enqueues in three processes must "
            f"make ONE entry, got {len(entries)}: {[e.queue_id for e in entries]}"
        )
        assert len(set(ids)) == 1, (
            f"round {round_index}: all three processes must get the SAME entry id, "
            f"got {ids}"
        )
        assert ids[0] == entries[0].queue_id


def test_concurrent_same_name_without_dedup_key_makes_one_entry_and_three_refusals(
    tmp_path: Path,
) -> None:
    """The same name, no dedup_key, four threads: ONE entry and THREE refusals.

    The name check is part of the same critical section as the write, so the
    three losers are REFUSED (the duplicate-name error) -- they do not each
    park their own copy of the same task.
    """
    global root, store
    root = _fixture(tmp_path)
    store = QueueStore(root)

    def check(round_index: int, ids: list[str], errors: list[str]) -> None:
        entries = [
            e for e in QueueStore(root).list() if e.name == f"same-name-{round_index}"
        ]
        assert len(entries) == 1, (
            f"round {round_index}: one name must make ONE entry, got {len(entries)}"
        )
        # Exactly ONE caller won; the other three were REFUSED (not failed).
        assert len(ids) == 1, (
            f"round {round_index}: exactly one caller may create the entry, "
            f"got {len(ids)} winners"
        )
        assert len(errors) == 3, (
            f"round {round_index}: the other three callers must be refused, "
            f"got {len(errors)} refusals"
        )
        assert all("DuplicateQueueEntryError" in err for err in errors), errors

    _concurrent_rounds(20, 4, lambda i: _concurrent_body(name=f"same-name-{i}"), check)


def test_concurrent_same_name_refusals_are_the_duplicate_name_error(
    tmp_path: Path,
) -> None:
    """The three losers are refused with the duplicate-name error, not a crash."""
    global root, store
    root = _fixture(tmp_path)
    store = QueueStore(root)

    body = _concurrent_body(name="refused-name")
    barrier = threading.Barrier(4)
    refused: list[str] = []
    created: list[str] = []

    def worker() -> None:
        barrier.wait(timeout=60)
        try:
            created.append(store.create(dict(body)).queue_id)
        except DuplicateQueueEntryError:
            refused.append("duplicate")

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert len(created) == 1
    assert len(refused) == 3
    assert len(QueueStore(root).list()) == 1


def test_concurrent_sigkilled_lock_holder_does_not_block_the_next_enqueue(
    tmp_path: Path,
) -> None:
    """A holder killed with SIGKILL releases the lock: the next enqueue works.

    The kernel drops an ``flock`` when the holder dies, so a crashed enqueue
    cannot wedge the queue for ever.
    """
    root = _fixture(tmp_path)
    QueueStore(root).create(_concurrent_body(name="warmup"))
    lock_path = root / "queue" / _ENQUEUE_LOCK_FILE
    assert lock_path.is_file(), "the enqueue lock file must exist in the queue dir"

    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import fcntl, os, sys, time\n"
                "path = sys.argv[1]\n"
                "handle = open(path, 'a+b')\n"
                "fcntl.flock(handle.fileno(), fcntl.LOCK_EX)\n"
                "print('locked', flush=True)\n"
                "time.sleep(300)\n"
            ),
            str(lock_path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        # The holder owns the lock: the enqueue below would have to wait for it.
        assert lock_path.is_file()
        os.kill(holder.pid, signal.SIGKILL)
        holder.wait(timeout=30)
    finally:
        if holder.poll() is None:  # pragma: no cover - the kill above lands first
            holder.kill()
            holder.wait(timeout=30)

    # The killed holder's lock is gone: a fresh enqueue succeeds promptly.
    start = time.monotonic()
    entry = QueueStore(root).create(_concurrent_body(name="after-kill"))
    elapsed = time.monotonic() - start
    assert entry.queue_id.startswith("q-")
    assert elapsed < 5.0, (
        f"the enqueue after a SIGKILLed holder took {elapsed:.2f}s -- the lock "
        "was not released by the kernel"
    )


def test_concurrent_enqueue_under_a_held_lock_refuses_after_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock held by somebody ELSE refuses the enqueue -- after the limit.

    The limit is a module constant, set to 0.2 s HERE so the test is quick;
    the refusal is the SAME error type the caller already turns into a 503.
    """
    root = _fixture(tmp_path)
    # The lock file has to exist before the holder opens it.
    lock_path = root / "queue" / _ENQUEUE_LOCK_FILE
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.touch()

    monkeypatch.setattr(queue_module, "_ENQUEUE_LOCK_TIMEOUT_SECONDS", 0.2)

    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import fcntl, sys, time\n"
                "handle = open(sys.argv[1], 'a+b')\n"
                "fcntl.flock(handle.fileno(), fcntl.LOCK_EX)\n"
                "print('locked', flush=True)\n"
                "time.sleep(300)\n"
            ),
            str(lock_path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        start = time.monotonic()
        with pytest.raises(Exception) as caught:
            QueueStore(root).create(_concurrent_body(name="blocked"))
        elapsed = time.monotonic() - start
    finally:
        holder.kill()
        holder.wait(timeout=30)

    # The refusal is the 503-shaped HTTPException every transient refusal uses
    # (the REST route propagates it, the MCP dispatcher maps it to code 503).
    assert getattr(caught.value, "status_code", None) == 503
    assert isinstance(getattr(caught.value, "detail", ""), str)
    assert "lock" in str(caught.value.detail).lower()
    assert elapsed >= 0.2, (
        f"the refusal came after {elapsed:.3f}s -- it must wait for the limit"
    )
    assert elapsed < 5.0, "the refusal must not wait forever"


def test_concurrent_lock_file_is_never_read_as_a_queue_entry(tmp_path: Path) -> None:
    """The lock file is invisible to every reader, counter and launcher."""
    root = _fixture(tmp_path)
    store = QueueStore(root)
    entry = store.create(_concurrent_body(name="visible"))
    lock_path = root / "queue" / _ENQUEUE_LOCK_FILE
    assert lock_path.is_file(), "the enqueue lock file must exist in the queue dir"

    # Not a listed entry, not a counted entry, not a readable entry.
    listed = store.list()
    assert [e.queue_id for e in listed] == [entry.queue_id]
    counts = store.counts()
    assert counts["pending"] == 1
    assert sum(counts.values()) == 1
    assert store.get(lock_path.stem) is None
    # The lock file is not a JSON entry file either.
    assert not lock_path.name.endswith(".json")


def test_concurrent_enqueue_keeps_the_dedup_and_name_semantics(tmp_path: Path) -> None:
    """Behaviour for a caller is unchanged: the FIRST entry comes back.

    The second equal request gets the first entry (not a second one), and a
    different request with the same name is refused as today.
    """
    root = _fixture(tmp_path)
    store = QueueStore(root)
    body = _concurrent_body(dedup_key="same-key", name="same-name")
    first = store.create(dict(body))
    second = store.create(dict(body))
    assert second.queue_id == first.queue_id
    assert len(store.list()) == 1

    # A DIFFERENT request with the same name is refused as today.  It carries
    # no dedup_key: an explicit key marks deliberate parallel work on one name
    # and skips the name check (that is today's rule, unchanged here).
    other = _concurrent_body(name="same-name")
    with pytest.raises(DuplicateQueueEntryError):
        store.create(other)


