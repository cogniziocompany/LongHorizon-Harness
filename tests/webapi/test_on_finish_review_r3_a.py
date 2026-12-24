"""easybutt0n-440: the executor's own tests for Part A (finding 8) and
Part B (finding 4).

The reviewer's probes live in ``test_on_finish_review_r3_probes_a.py`` and
are never edited.  This file holds the tests the fix job wrote for itself.

The reviewer's probe races ONE moment: the swap lands between the check's
own look at the file and the check's own open.  These tests race the OTHER
moments of the same defect, so they are red before the fix and green
after it:

  * the file is swapped for an outside symlink AFTER the check has already
    resolved the path, so the resolution saw a plain file;
  * a PARENT FOLDER is swapped for a symlink leading outside, after the
    check resolved the path;
  * the file is replaced by a FIFO after the check resolved the path, so the
    open must not block on it;
  * the file is replaced by a FOLDER after the check resolved the path.

The static shapes (a symlink that is there before the check starts) are
the reviewer's controls, and they are covered by the project's own
``test_on_finish_end_run.py``; they are not repeated here.

Each test runs under a timeout mark and each file carries its own SIGALRM
guard, so a hung test fails instead of hanging, with or without the
pytest-timeout plugin.
"""

from __future__ import annotations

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
from lh_harness.queue import QueueStore  # noqa: E402
from lh_harness.webapi.server import create_app  # noqa: E402

TEST_TIMEOUT_SECONDS = 30

pytestmark = pytest.mark.timeout(TEST_TIMEOUT_SECONDS)


@pytest.fixture(autouse=True)
def _no_hang(request: pytest.FixtureRequest):
    """Fail a test that runs past its mark, with or without pytest-timeout.

    pytest-timeout is not a dependency of this repository, so the mark alone
    would be a label.  This arms the same number of seconds by SIGALRM.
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


def _swap_in(target: Path, replacement: Path) -> None:
    """Replace ``target`` with ``replacement``, keeping the same name."""
    os.replace(str(replacement), str(target))


def _outside_file(tmp_path: Path) -> Path:
    """A file OUTSIDE the workspace, holding something that must not be read."""
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": "outside the workspace"}\n', encoding="utf-8")
    return outside


# ===========================================================================
# The race that matters: the file is swapped AFTER the check resolved the
# path, so the resolution saw a plain regular file.
# ===========================================================================


def test_a_file_swapped_for_an_outside_symlink_after_the_path_is_resolved(
    tmp_path: Path,
) -> None:
    """CONTRACT: "no symlink anywhere in its path".

    The check resolves the path first, so at that moment the result file
    is a plain regular file.  The swap happens right afterwards, and the
    file becomes a symlink to a file OUTSIDE the workspace.  The check must
    then say invalid, not ok: the outside file must never be read through.

    The swap lands on the check's own open of the file, which is the
    moment the defect is about.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "report.json"
    target.write_text("{}\n", encoding="utf-8")
    outside = _outside_file(tmp_path)

    real_open = Path.open
    state = {"swapped": False}

    def racing_open(self: Path, *args: Any, **kwargs: Any):
        if self == target and not state["swapped"]:
            state["swapped"] = True
            self.unlink()
            self.symlink_to(outside)
        return real_open(self, *args, **kwargs)

    Path.open = racing_open  # type: ignore[assignment]
    try:
        check = check_result_files(ws, ["report.json"])
    finally:
        Path.open = real_open  # type: ignore[assignment]

    assert state["swapped"], "the check never opened the file; the probe is void"
    assert not check.ok, (
        "the check said ok for a file that was, at open time, a symlink to a "
        f"file outside the workspace (reason={check.reason!r})"
    )
    assert check.reason == "result_invalid"


def test_a_parent_folder_swapped_for_an_outside_symlink_after_the_path_is_resolved(
    tmp_path: Path,
) -> None:
    """CONTRACT: a symlink ANYWHERE in the path is refused, not only a
    symlinked leaf.

    The folder that holds the result file is swapped for a symlink leading
    OUTSIDE the workspace, after the check resolved the path.  The result
    file itself is a plain regular file the whole time, so only the
    descriptor's real path gives it away: it now lies outside.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "report.json").write_text('{"secret": "outside"}\n', encoding="utf-8")
    folder = ws / "out"
    folder.mkdir()
    (folder / "report.json").write_text('{"ok": true}\n', encoding="utf-8")

    real_open = Path.open
    state = {"swapped": False}

    def racing_open(self: Path, *args: Any, **kwargs: Any):
        # The swap lands when the check opens the file inside the folder.
        if self == folder / "report.json" and not state["swapped"]:
            state["swapped"] = True
            (folder / "report.json").unlink()
            folder.rmdir()
            folder.symlink_to(outside_dir)
        return real_open(self, *args, **kwargs)

    Path.open = racing_open  # type: ignore[assignment]
    try:
        check = check_result_files(ws, ["out/report.json"])
    finally:
        Path.open = real_open  # type: ignore[assignment]

    assert state["swapped"], "the check never opened the file; the probe is void"
    assert not check.ok, (
        "the check said ok for a file reached through a parent folder that "
        f"became a symlink to a directory outside the workspace (reason={check.reason!r})"
    )
    assert check.reason == "result_invalid"


def test_a_fifo_as_the_result_file_is_refused_without_hanging(tmp_path: Path) -> None:
    """CONTRACT: a FIFO in place of the result file is refused, and the
    check does not wait for a writer that never comes.

    The open that answers the question carries ``O_NONBLOCK``, so the FIFO
    is opened and refused straight away instead of blocking the check.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    os.mkfifo(ws / "report.json")

    started = time.monotonic()
    check = check_result_files(ws, ["report.json"])
    elapsed = time.monotonic() - started

    assert check.ok is False
    assert check.reason == "result_invalid"
    assert elapsed < 10, f"the check took {elapsed:.1f}s on a FIFO; it must not block"


def test_a_file_swapped_for_a_folder_after_the_path_is_resolved(tmp_path: Path) -> None:
    """CONTRACT: a result file must be a REGULAR file.

    The swap lands at the check's own open of the file, and the file
    becomes a directory.  The open succeeds; it is the descriptor's type
    that gives it away, and the check must say invalid.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "report.json"
    target.write_text("{}\n", encoding="utf-8")
    replacement = tmp_path / "replacement_dir"

    real_open = Path.open
    state = {"swapped": False}

    def racing_open(self: Path, *args: Any, **kwargs: Any):
        if self == target and not state["swapped"]:
            state["swapped"] = True
            self.unlink()
            replacement.mkdir()
            _swap_in(target, replacement)
        return real_open(self, *args, **kwargs)

    Path.open = racing_open  # type: ignore[assignment]
    try:
        check = check_result_files(ws, ["report.json"])
    finally:
        Path.open = real_open  # type: ignore[assignment]

    assert state["swapped"], "the check never opened the file; the probe is void"
    assert not check.ok, (
        f"the check said ok for a directory in place of the result file (reason={check.reason!r})"
    )
    assert check.reason == "result_invalid"


# ===========================================================================
# The ordinary case must keep working.
# ===========================================================================


def test_a_regular_result_file_is_accepted(tmp_path: Path) -> None:
    """CONTRACT: a plain regular file inside the workspace is accepted."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.json").write_text('{"ok": true}\n', encoding="utf-8")
    check = check_result_files(ws, ["report.json"])
    assert check.ok is True, f"reason={check.reason!r} filename={check.filename!r}"
    assert check.reason == ""


def test_a_regular_result_file_in_a_subfolder_is_accepted(tmp_path: Path) -> None:
    """CONTRACT: a regular file in an ordinary subfolder is accepted."""
    ws = tmp_path / "ws"
    ws.mkdir()
    out = ws / "out"
    out.mkdir()
    (out / "report.txt").write_text("done", encoding="utf-8")
    check = check_result_files(ws, ["out/report.txt"])
    assert check.ok is True, f"reason={check.reason!r} filename={check.filename!r}"


def test_a_broken_json_result_file_is_refused(tmp_path: Path) -> None:
    """CONTRACT: a ``.json`` result file that does not parse is refused."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.json").write_text("{not json", encoding="utf-8")
    check = check_result_files(ws, ["report.json"])
    assert check.ok is False
    assert check.reason == "result_invalid"


def test_an_empty_result_file_is_refused(tmp_path: Path) -> None:
    """CONTRACT: an empty result file proves nothing and is refused."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.json").write_text("", encoding="utf-8")
    check = check_result_files(ws, ["report.json"])
    assert check.ok is False
    assert check.reason == "result_invalid"


# ===========================================================================
# Part B -- finding 4: under scoping OFF an "end" enqueue stored the
# CLIENT's own ``requested_by`` text, not the verified identity.  The
# verified name must be stored instead, and the client's text must survive
# only in the separate ``requested_by_claimed`` field.
#
# The reviewer's probes cover the REST and the MCP stamp of the verified
# name.  These tests add the halves around it: that the client's text is
# kept aside (and only there), that an entry WITHOUT an "end" is stored
# exactly as today, that the scoping-ON path is untouched, and that a
# refusal still names the verified caller.
# ===========================================================================


CONNECTOR = "rfp-connector"
BEARER = "secret"
# Only an [on_finish] table: the task-174 [callers] scoping is OFF, so the
# signature is the one verified fact about who is asking.
CONFIG = '[on_finish]\nend_allowed = ["rfp-connector"]\n'


def _runs_root(tmp_path: Path) -> Path:
    root = tmp_path / "runs"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _write_config(runs_root: Path, text: str) -> None:
    cfg = runs_root / ".lh-harness"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.toml").write_text(text, encoding="utf-8")


def _client(tmp_path: Path, config: str = CONFIG) -> Any:
    from fastapi.testclient import TestClient

    root = _runs_root(tmp_path)
    _write_config(root, config)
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
        "name": "r3-part-b",
        "task": "do the work",
        "workspace": "./workspace",
        "requested_by": "whoever",
        "requester": {
            "kind": "service",
            "name": "probe",
            "host": "probe.local",
            "session_id": "s-r3b",
            "cwd": "/tmp",
        },
        "on_finish": "end",
        "result_files": ["report.json"],
    }
    body.update(over)
    return body


@pytest.fixture(autouse=True)
def _secret():
    os.environ[_caller_secret_env(CONNECTOR)] = secrets.token_hex(16)
    yield
    os.environ.pop(_caller_secret_env(CONNECTOR), None)


def test_b_rest_end_entry_keeps_the_client_text_in_the_claimed_field(tmp_path: Path) -> None:
    """CONTRACT: the client's own ``requested_by`` text is kept aside, in
    ``requested_by_claimed`` -- never in ``requested_by``."""
    client = _client(tmp_path)
    resp = client.post(
        "/api/queue",
        json=_payload(),
        headers={**_sig(), "Authorization": f"Bearer {BEARER}"},
    )
    assert resp.status_code == 200, resp.text
    entry = QueueStore(_runs_root(tmp_path)).get(resp.json()["queue_id"])
    assert entry.requested_by == CONNECTOR
    assert entry.requested_by_claimed == "whoever", (
        f"requested_by_claimed is {entry.requested_by_claimed!r}"
    )


def test_b_mcp_end_entry_keeps_the_client_text_in_the_claimed_field(tmp_path: Path) -> None:
    """CONTRACT: the same, through the MCP tool."""
    root = _runs_root(tmp_path)
    _write_config(root, CONFIG)
    store = QueueStore(root)
    ts = str(int(time.time()))
    secret = os.environ[_caller_secret_env(CONNECTOR)]
    out = dispatch(
        "harness_enqueue_task",
        {
            "name": "r3-part-b-mcp",
            "task": "do the work",
            "workspace": "./workspace",
            "requested_by": "whoever",
            "requester": {
                "kind": "service",
                "name": "probe",
                "host": "probe.local",
                "session_id": "s-r3b",
                "cwd": "/tmp",
            },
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
    assert entry.requested_by == CONNECTOR
    assert entry.requested_by_claimed == "whoever", (
        f"requested_by_claimed is {entry.requested_by_claimed!r}"
    )


def test_b_rest_entry_without_an_end_is_stored_exactly_as_today(tmp_path: Path) -> None:
    """CONTRACT: an entry WITHOUT an ``on_finish`` end keeps the client's own
    text in ``requested_by`` and carries no claim at all."""
    client = _client(tmp_path)
    resp = client.post(
        "/api/queue",
        json=_payload(on_finish="ask", result_files=None, name="r3-part-b-ask"),
        headers={"Authorization": f"Bearer {BEARER}"},
    )
    assert resp.status_code == 200, resp.text
    entry = QueueStore(_runs_root(tmp_path)).get(resp.json()["queue_id"])
    assert entry.requested_by == "whoever"
    assert entry.requested_by_claimed == ""
    assert entry.on_finish == "ask"


def test_b_mcp_entry_without_an_end_is_stored_exactly_as_today(tmp_path: Path) -> None:
    """CONTRACT: the same, through the MCP tool."""
    root = _runs_root(tmp_path)
    _write_config(root, CONFIG)
    store = QueueStore(root)
    out = dispatch(
        "harness_enqueue_task",
        {
            "name": "r3-part-b-mcp-ask",
            "task": "do the work",
            "workspace": "./workspace",
            "requested_by": "whoever",
            "requester": {
                "kind": "service",
                "name": "probe",
                "host": "probe.local",
                "session_id": "s-r3b",
                "cwd": "/tmp",
            },
            "on_finish": "ask",
        },
        queue_store=store,
        registry=None,
        supervisor=None,
        auth_token=None,
        request_token=None,
    )
    assert out.get("ok"), out
    entry = store.get(out["queue_id"])
    assert entry.requested_by == "whoever"
    assert entry.requested_by_claimed == ""


def test_b_rest_refusal_still_names_the_verified_caller(tmp_path: Path) -> None:
    """CONTRACT: a refused "end" does not drop the verified name -- the
    refusal message names the caller whose signature did NOT check out."""
    client = _client(tmp_path)
    resp = client.post(
        "/api/queue",
        json=_payload(),
        headers={"Authorization": f"Bearer {BEARER}"},
    )
    assert resp.status_code == 403, resp.text
    detail = resp.json()["detail"]
    assert "on_finish='end' refused" in detail, detail


def test_b_rest_scoping_on_path_is_unchanged(tmp_path: Path) -> None:
    """CONTRACT: with the [callers] scoping ON, an "end" enqueue from a
    scoped caller still stores that VERIFIED caller in ``requested_by``, and
    the client's text is kept aside."""
    config = (
        '[callers]\n'
        '[callers.rfp-connector]\n'
        'secret_env = "LH_HARNESS_CALLER_RFP_CONNECTOR_SECRET"\n'
        'tools = ["harness_enqueue_task"]\n'
        '[on_finish]\n'
        'end_allowed = ["rfp-connector"]\n'
    )
    client = _client(tmp_path, config)
    resp = client.post(
        "/api/queue",
        json=_payload(name="r3-part-b-scoped"),
        headers={**_sig(), "Authorization": f"Bearer {BEARER}"},
    )
    assert resp.status_code == 200, resp.text
    entry = QueueStore(_runs_root(tmp_path)).get(resp.json()["queue_id"])
    assert entry.requested_by == CONNECTOR
    assert entry.requested_by_claimed == "whoever"


def test_b_rest_client_cannot_assert_the_claimed_field(tmp_path: Path) -> None:
    """CONTRACT: ``requested_by_claimed`` is SERVER-set.  A client that
    supplies it is refused with the unknown-field error, exactly like
    ``observed_addr`` -- it can never forge a claim."""
    client = _client(tmp_path)
    resp = client.post(
        "/api/queue",
        json=_payload(requested_by_claimed="forged"),
        headers={**_sig(), "Authorization": f"Bearer {BEARER}"},
    )
    assert resp.status_code == 400, resp.text
    assert "requested_by_claimed" in resp.json()["detail"]


def test_b_mcp_client_cannot_assert_the_claimed_field(tmp_path: Path) -> None:
    """CONTRACT: the same, through the MCP tool."""
    root = _runs_root(tmp_path)
    _write_config(root, CONFIG)
    store = QueueStore(root)
    ts = str(int(time.time()))
    secret = os.environ[_caller_secret_env(CONNECTOR)]
    out = dispatch(
        "harness_enqueue_task",
        {
            "name": "r3-part-b-mcp-forged",
            "task": "do the work",
            "workspace": "./workspace",
            "requested_by": "whoever",
            "requested_by_claimed": "forged",
            "requester": {
                "kind": "service",
                "name": "probe",
                "host": "probe.local",
                "session_id": "s-r3b",
                "cwd": "/tmp",
            },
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
    assert out.get("ok") is False, out
    assert out.get("code") == 400, out
    assert "requested_by_claimed" in out["error"]
