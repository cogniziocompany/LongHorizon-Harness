"""easybutt0n-440, finding 5: WHO is named in the record of a refused "end".

A caller whose signature checks out but who is not in
``[on_finish].end_allowed`` is a known caller, so the denied record names it.
A missing, bad or expired signature, and a name whose secret this node does
not hold, stay "anon", and the claimed name appears nowhere in the record.

And the authorized and the denied record of the MCP path land in ONE folder,
also when the queue store has a runs root of its own.
"""

from __future__ import annotations

import json
import secrets
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("fastapi")

from lh_harness.caller_auth import compute_signature  # noqa: E402
from lh_harness.config import _caller_secret_env  # noqa: E402
from lh_harness.mcp_tools import dispatch  # noqa: E402
from lh_harness.queue import QueueStore  # noqa: E402
from lh_harness.webapi.server import create_app  # noqa: E402

LISTED = "rfp-connector"
OUTSIDER = "other-service"
BEARER = "secret"

ON_FINISH = f'[on_finish]\nend_allowed = ["{LISTED}"]\n'
WITH_CALLERS = (
    f"[callers.{OUTSIDER}]\n"
    f'secret_env = "{_caller_secret_env(OUTSIDER)}"\n'
    'tools = ["harness_enqueue_task"]\n' + ON_FINISH
)
CALLER_CONFIGS = {
    OUTSIDER: {
        "secret_env": _caller_secret_env(OUTSIDER),
        "tools": ["harness_enqueue_task"],
        "max_entries_per_hour": None,
        "max_rounds_clamp": None,
        "rest_run_control": False,
    }
}


@pytest.fixture(autouse=True)
def _secrets(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    values = {name: secrets.token_hex(16) for name in (LISTED, OUTSIDER)}
    for name, value in values.items():
        monkeypatch.setenv(_caller_secret_env(name), value)
    return values


def _root(tmp_path: Path, config: str, name: str = "runs") -> Path:
    root = tmp_path / name
    (root / ".lh-harness").mkdir(parents=True, exist_ok=True)
    (root / ".lh-harness" / "config.toml").write_text(config, encoding="utf-8")
    return root


def _records(root: Path) -> list[dict[str, Any]]:
    path = root / "queue" / "caller_audit.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _body() -> dict[str, Any]:
    return {
        "name": "refused-caller-name",
        "task": "do the work",
        "workspace": "./workspace",
        "requested_by": "whoever",
        "requester": {
            "kind": "service",
            "name": "probe",
            "host": "probe.local",
            "session_id": "s-refused",
            "cwd": "/tmp",
        },
        "on_finish": "end",
        "result_files": ["report.json"],
    }


def _signature(name: str, secret: str, *, age: int = 0) -> tuple[str, str]:
    ts = str(int(time.time()) - age)
    return ts, compute_signature(name, ts, secret)


def _send(
    surface: str,
    tmp_path: Path,
    config: str,
    caller: str,
    ts: str,
    signature: str,
) -> tuple[int, list[dict[str, Any]]]:
    """Send one "end" enqueue; return its status code and the audit records."""
    root = _root(tmp_path, config)
    if surface == "rest":
        from fastapi.testclient import TestClient

        client = TestClient(create_app(runs_root=root, auth_token=BEARER, bind_host="testserver"))
        resp = client.post(
            "/api/queue",
            json=_body(),
            headers={
                "Authorization": f"Bearer {BEARER}",
                "X-Harness-Caller": caller,
                "X-Harness-Timestamp": ts,
                "X-Harness-Signature": signature,
            },
        )
        return resp.status_code, _records(root)
    out = dispatch(
        "harness_enqueue_task",
        {**_body(), "caller": caller, "caller_ts": ts, "caller_sig": signature},
        queue_store=QueueStore(root),
        registry=None,
        supervisor=None,
        auth_token=None,
        request_token=None,
        caller_configs=CALLER_CONFIGS if config == WITH_CALLERS else None,
    )
    return (200 if out.get("ok") else int(out["code"])), _records(root)


@pytest.mark.parametrize("surface", ["rest", "mcp"])
def test_a_verified_caller_outside_the_list_is_named(
    surface: str, tmp_path: Path, _secrets: dict[str, str]
) -> None:
    ts, signature = _signature(OUTSIDER, _secrets[OUTSIDER])
    code, records = _send(surface, tmp_path, WITH_CALLERS, OUTSIDER, ts, signature)
    assert code == 403
    assert [(r["caller"], r["decision"]) for r in records] == [(OUTSIDER, "denied")]


@pytest.mark.parametrize("surface", ["rest", "mcp"])
@pytest.mark.parametrize("claimed", [OUTSIDER, LISTED])
@pytest.mark.parametrize("fault", ["bad", "missing", "expired"])
def test_an_unproven_claim_stays_anon(
    surface: str, claimed: str, fault: str, tmp_path: Path, _secrets: dict[str, str]
) -> None:
    ts, signature = _signature(claimed, _secrets[claimed], age=100_000 if fault == "expired" else 0)
    if fault == "bad":
        signature = _signature(claimed, "not-the-secret")[1]
    elif fault == "missing":
        signature = ""
    code, records = _send(surface, tmp_path, WITH_CALLERS, claimed, ts, signature)
    assert code == 403
    assert [(r["caller"], r["decision"]) for r in records] == [("anon", "denied")]
    assert claimed not in json.dumps(records)


@pytest.mark.parametrize("surface", ["rest", "mcp"])
def test_a_caller_this_node_has_no_secret_for_stays_anon(
    surface: str, tmp_path: Path, _secrets: dict[str, str]
) -> None:
    """No [callers] table: the node cannot verify the name, so it does not
    record it, although the signature would be right."""
    ts, signature = _signature(OUTSIDER, _secrets[OUTSIDER])
    code, records = _send(surface, tmp_path, ON_FINISH, OUTSIDER, ts, signature)
    assert code == 403
    assert [(r["caller"], r["decision"]) for r in records] == [("anon", "denied")]
    assert OUTSIDER not in json.dumps(records)


@pytest.mark.parametrize("authorized", [True, False])
def test_both_mcp_records_land_in_the_nodes_folder(
    authorized: bool, tmp_path: Path, _secrets: dict[str, str]
) -> None:
    """A Postgres store carries its own runs root.  The supervisor's root is
    the node's, and both records belong there."""
    node_root = _root(tmp_path, ON_FINISH, "node")
    store_root = _root(tmp_path, ON_FINISH, "store")
    ts, signature = _signature(LISTED, _secrets[LISTED] if authorized else "not-the-secret")
    out = dispatch(
        "harness_enqueue_task",
        {**_body(), "caller": LISTED, "caller_ts": ts, "caller_sig": signature},
        queue_store=QueueStore(store_root),
        registry=None,
        supervisor=SimpleNamespace(runs_root=node_root),
        auth_token=None,
        request_token=None,
    )
    assert bool(out.get("ok")) is authorized, out
    assert [r["decision"] for r in _records(node_root)] == ["authorized" if authorized else "denied"]
    assert _records(store_root) == []
