"""easybutt0n-440: the round-3 review probes of PR 289, as tests (file A).

These are the reviewer's probes of the review comment on PR 289 at 7d712ec7,
turned into test files so a fix job can read them on a branch. They cover
the findings of that round that were NOT fixed at 7d712ec7: 8, 4 and 5.

Every test states the behaviour the CONTRACT says is right. So at 7d712ec7:

  * a test named ``test_f<N>_...`` is RED, and red is the finding;
  * a test whose name carries ``control`` is GREEN, and it is the proof
    that the fixture around the finding works.

When the findings are fixed, every test in this file is green, and nothing
here needs changing. That is the acceptance shape the fix job is asked to
meet.

Nothing here needs the network, a live node, or a path outside ``tmp_path``.
Every test is under a timeout mark, and each file carries its own SIGALRM
guard so a hung test fails instead of hanging, with or without the
pytest-timeout plugin.
"""

from __future__ import annotations

import json
import os
import secrets
import signal
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from lh_harness.caller_auth import compute_signature  # noqa: E402
from lh_harness.config import _caller_secret_env  # noqa: E402
from lh_harness.mcp_tools import dispatch  # noqa: E402
from lh_harness.on_finish import check_result_files  # noqa: E402
from lh_harness.queue import QueueStore, validate_result_files  # noqa: E402
from lh_harness.webapi.server import create_app  # noqa: E402

TEST_TIMEOUT_SECONDS = 60

pytestmark = pytest.mark.timeout(TEST_TIMEOUT_SECONDS)


@pytest.fixture(autouse=True)
def _no_hang(request: pytest.FixtureRequest):
    """Fail a test that runs past its mark, with or without pytest-timeout.

    pytest-timeout is not a dependency of this repository, so the mark alone
    would be a label. This arms the same number of seconds by SIGALRM.
    """
    mark = request.node.get_closest_marker("timeout")
    limit = float(mark.args[0]) if mark and mark.args else TEST_TIMEOUT_SECONDS

    def _expired(signum: Any, frame: Any) -> None:
        raise TimeoutError(f"test {request.node.name} exceeded {limit:g} s")

    previous = signal.signal(signal.SIGALRM, _expired)
    signal.setitimer(signal.ITIMER_REAL, limit)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


CONNECTOR = "rfp-connector"
BEARER = "secret"
# Only an [on_finish] table: caller scoping is OFF, so the signature is the
# one verified fact about who is asking.
CONFIG = '[on_finish]\nend_allowed = ["rfp-connector"]\n'


# -- helpers (the same shape as the project's own on_finish fixtures) --------


def _runs_root(tmp_path: Path) -> Path:
    root = tmp_path / "runs"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _client(tmp_path: Path) -> Any:
    from fastapi.testclient import TestClient

    root = _runs_root(tmp_path)
    cfg = root / ".lh-harness"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.toml").write_text(CONFIG, encoding="utf-8")
    return TestClient(create_app(runs_root=root, auth_token=BEARER, bind_host="testserver"))


def _sig(name: str = CONNECTOR) -> dict[str, str]:
    ts = str(int(time.time()))
    secret = os.environ.get(_caller_secret_env(name), "")
    return {
        "X-Harness-Caller": name,
        "X-Harness-Timestamp": ts,
        "X-Harness-Signature": compute_signature(name, ts, secret),
    }


def _payload(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "r3-probe",
        "task": "do the work",
        "workspace": "./workspace",
        "requested_by": "whoever",
        "requester": {"kind": "service", "name": "probe", "host": "probe.local",
                      "session_id": "s-r3", "cwd": "/tmp"},
        "on_finish": "end",
        "result_files": ["report.json"],
    }
    body.update(over)
    return body


def _enqueue(client: Any, tmp_path: Path) -> Any:
    resp = client.post(
        "/api/queue",
        json=_payload(),
        headers={**_sig(), "Authorization": f"Bearer {BEARER}"},
    )
    assert resp.status_code == 200, resp.text
    return QueueStore(_runs_root(tmp_path)).get(resp.json()["queue_id"])


@pytest.fixture(autouse=True)
def _secret():
    os.environ[_caller_secret_env(CONNECTOR)] = secrets.token_hex(16)
    yield
    os.environ.pop(_caller_secret_env(CONNECTOR), None)


# ===========================================================================
# Finding 8 -- the result-file check is stat-then-open with no O_NOFOLLOW. A
# file swapped for an out-of-workspace symlink between the two is read through.
# ===========================================================================


def test_f8_symlink_swapped_in_after_the_lstat_is_not_read_through(tmp_path: Path) -> None:
    """CONTRACT: "no symlink anywhere in its path". ``os.open`` is wrapped
    once so that, between the check's own lstat and its own open, the checked
    file becomes a symlink to a file OUTSIDE the workspace. The check must
    then say invalid, not ok."""
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "report.json"
    target.write_text("{}\n", encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": "outside the workspace"}\n', encoding="utf-8")

    real_open = os.open
    state = {"swapped": False}

    def racing_open(path: Any, *args: Any, **kwargs: Any):
        if os.fspath(path) == str(target) and not state["swapped"]:
            state["swapped"] = True
            target.unlink()
            target.symlink_to(outside)
        return real_open(path, *args, **kwargs)

    os.open = racing_open  # type: ignore[assignment]
    try:
        check = check_result_files(ws, ["report.json"])
    finally:
        os.open = real_open  # type: ignore[assignment]
    assert state["swapped"], "the check never opened the file; probe is void"
    assert not check.ok, (
        "check_result_files said ok for a file that was, at open time, a symlink "
        f"to {outside} (reason={check.reason!r})"
    )


def test_control_f8_a_plain_symlink_in_place_is_refused(tmp_path: Path) -> None:
    """CONTROL: the no-symlink rule is enforced when the symlink is there
    before the check starts."""
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}\n", encoding="utf-8")
    (ws / "report.json").symlink_to(outside)
    check = check_result_files(ws, ["report.json"])
    assert not check.ok and check.reason == "result_invalid"


def test_control_f8_the_same_file_unswapped_is_ok(tmp_path: Path) -> None:
    """CONTROL: the same probe with NO swap passes, so a red above is the
    race and not the fixture."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.json").write_text("{}\n", encoding="utf-8")
    assert check_result_files(ws, ["report.json"]).ok


# ===========================================================================
# Finding 4 -- under scoping OFF the verified caller name is dropped and the
# client's own ``requested_by`` text is stored.
# ===========================================================================


def test_f4_rest_scoping_off_stamps_the_verified_name(tmp_path: Path) -> None:
    """CONTRACT: the authorized identity is the VERIFIED one, never the text
    of ``requested_by``. Scoping is OFF here (only an [on_finish] table)."""
    entry = _enqueue(_client(tmp_path), tmp_path)
    assert entry.requested_by == CONNECTOR, (
        f"requested_by is {entry.requested_by!r}; the signature verified as {CONNECTOR!r}"
    )


def test_f4_mcp_scoping_off_stamps_the_verified_name(tmp_path: Path) -> None:
    """CONTRACT: the same, through the MCP tool."""
    root = _runs_root(tmp_path)
    (root / ".lh-harness").mkdir(parents=True, exist_ok=True)
    (root / ".lh-harness" / "config.toml").write_text(CONFIG, encoding="utf-8")
    store = QueueStore(root)
    ts = str(int(time.time()))
    secret = os.environ[_caller_secret_env(CONNECTOR)]
    out = dispatch(
        "harness_enqueue_task",
        {
            "name": "r3-probe-mcp",
            "task": "do the work",
            "workspace": "./workspace",
            "requested_by": "whoever",
            "requester": {"kind": "service", "name": "probe", "host": "probe.local",
                          "session_id": "s-r3", "cwd": "/tmp"},
            "on_finish": "end",
            "result_files": ["report.json"],
            "caller": CONNECTOR,
            "caller_ts": ts,
            "caller_sig": compute_signature(CONNECTOR, ts, secret),
        },
        queue_store=store,
        registry=None,
        supervisor=None,
        auth_token=None,
        request_token=None,
    )
    assert out.get("ok"), out
    entry = store.get(out["queue_id"])
    assert entry.requested_by == CONNECTOR, (
        f"requested_by is {entry.requested_by!r}; the signature verified as {CONNECTOR!r}"
    )


def test_control_f4_the_end_is_enqueued_and_authorized(tmp_path: Path) -> None:
    """CONTROL: the same request is accepted, signed, and carries the end
    policy. If this is green and the two above red, the signature verified
    and the name was still not stamped."""
    entry = _enqueue(_client(tmp_path), tmp_path)
    assert entry.on_finish == "end"
    assert tuple(entry.result_files) == ("report.json",)


# ===========================================================================
# Finding 5 -- an authorized "end" and a refused "end" both leave no audit
# event, so no operator can see who used "end".
# ===========================================================================


def _audit_records(runs_root: Path) -> list[dict[str, Any]]:
    """The audit sink: ``<runs_root>/queue/caller_audit.jsonl``."""
    path = runs_root / "queue" / "caller_audit.jsonl"
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if raw:
            try:
                out.append(json.loads(raw))
            except ValueError:
                pass
    return out


def test_f5_rest_authorized_end_writes_an_audit_event(tmp_path: Path) -> None:
    """CONTRACT: an operator must be able to see WHO used "end". An
    authorized 'end' enqueue must leave an audit record that names the
    verified caller."""
    _enqueue(_client(tmp_path), tmp_path)
    records = _audit_records(_runs_root(tmp_path))
    named = [r for r in records if CONNECTOR in json.dumps(r)]
    assert named, (
        f"an authorized 'end' enqueue left no audit record naming {CONNECTOR!r} "
        f"({len(records)} records in queue/caller_audit.jsonl)"
    )


def test_f5_rest_refused_end_writes_a_denied_audit_record(tmp_path: Path) -> None:
    """CONTRACT: a refused 'end' must leave a denied audit record. Here the
    request carries no caller signature at all."""
    client = _client(tmp_path)
    resp = client.post("/api/queue", json=_payload(), headers={"Authorization": f"Bearer {BEARER}"})
    assert resp.status_code == 403, resp.text
    records = _audit_records(_runs_root(tmp_path))
    denied = [
        r for r in records
        if r.get("decision") == "denied" and r.get("tool") == "harness_enqueue_task"
    ]
    assert denied, (
        f"a refused 'end' left no denied record for harness_enqueue_task "
        f"({len(records)} records in queue/caller_audit.jsonl)"
    )


def test_control_f5_the_audit_sink_works_here(tmp_path: Path) -> None:
    """CONTROL: the project's own emitter and this reader agree. If this is
    green and the two above red, the sink is fine and the 'end' path does
    not call it."""
    from lh_harness.caller_auth import emit_refusal_audit

    root = _runs_root(tmp_path)
    assert emit_refusal_audit(root, caller="anon", tool="harness_enqueue_task", run_id=None)
    records = _audit_records(root)
    assert any(r.get("decision") == "denied" for r in records)
