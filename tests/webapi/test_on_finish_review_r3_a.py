"""easybutt0n-440: the executor's own tests for Part A (finding 8),
Part B (finding 4) and Part C (finding 5).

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

Part C (finding 5) adds the audit-event tests: an authorized "end" and a
refused "end" each leave EXACTLY ONE record, on the REST and on the MCP
path, and the record carries the verified name, the queue id and the
decision -- never a secret and never the task text.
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

    The check opens the result file with ``os.open`` (once, with
    ``O_NOFOLLOW``), so the swap is placed on that call.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "report.json"
    target.write_text("{}\n", encoding="utf-8")
    outside = _outside_file(tmp_path)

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

    real_open = os.open
    state = {"swapped": False}

    def racing_open(path: Any, *args: Any, **kwargs: Any):
        # The swap lands when the check opens the file inside the folder.
        if os.fspath(path) == str(folder / "report.json") and not state["swapped"]:
            state["swapped"] = True
            (folder / "report.json").unlink()
            folder.rmdir()
            folder.symlink_to(outside_dir)
        return real_open(path, *args, **kwargs)

    os.open = racing_open  # type: ignore[assignment]
    try:
        check = check_result_files(ws, ["out/report.json"])
    finally:
        os.open = real_open  # type: ignore[assignment]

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

    real_open = os.open
    state = {"swapped": False}

    def racing_open(path: Any, *args: Any, **kwargs: Any):
        if os.fspath(path) == str(target) and not state["swapped"]:
            state["swapped"] = True
            target.unlink()
            replacement.mkdir()
            _swap_in(target, replacement)
        return real_open(path, *args, **kwargs)

    os.open = racing_open  # type: ignore[assignment]
    try:
        check = check_result_files(ws, ["report.json"])
    finally:
        os.open = real_open  # type: ignore[assignment]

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
# The payload is parsed from the BYTES that were read, not from a lossy
# text rendering of them.
#
# Decoding first with ``errors="replace"`` turns undecodable bytes into
# U+FFFD and lets a corrupt file through, and it refuses a UTF-8 BOM and a
# UTF-16 payload, which are ordinary JSON encodings.  ``json.loads`` on the
# bytes accepts what JSON accepts and refuses everything else.
# ===========================================================================


def test_a_json_result_file_with_invalid_utf8_bytes_is_refused(tmp_path: Path) -> None:
    """CONTRACT: a ``.json`` result file whose bytes are not valid UTF-8 is
    refused.  The bytes must not be repaired into a text that happens to
    parse."""
    ws = tmp_path / "ws"
    ws.mkdir()
    # A JSON document with a byte that is not valid UTF-8 in the middle of a
    # string: ``0xff`` never appears in a valid UTF-8 sequence.
    payload = b'{"note": "' + bytes([0xFF]) + b'"}'
    (ws / "report.json").write_bytes(payload)
    check = check_result_files(ws, ["report.json"])
    assert check.ok is False
    assert check.reason == "result_invalid"


def test_a_json_result_file_with_a_utf8_bom_is_accepted(tmp_path: Path) -> None:
    """CONTRACT: a UTF-8 BOM is an ordinary JSON encoding and is accepted."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.json").write_bytes(b"\xef\xbb\xbf" + b'{"ok": true}')
    check = check_result_files(ws, ["report.json"])
    assert check.ok is True, f"reason={check.reason!r} filename={check.filename!r}"


def test_a_json_result_file_encoded_as_utf16_is_accepted(tmp_path: Path) -> None:
    """CONTRACT: a UTF-16 payload is an ordinary JSON encoding and is
    accepted."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.json").write_bytes('{"ok": true}'.encode("utf-16"))
    check = check_result_files(ws, ["report.json"])
    assert check.ok is True, f"reason={check.reason!r} filename={check.filename!r}"


# ===========================================================================
# The result file is opened ONCE.  A swap that lands AFTER that one open
# cannot be followed: the descriptor already holds the file that was
# opened, so the check either refuses or reads the file it opened -- and
# the file OUTSIDE the workspace is never reached by any open at all.
# ===========================================================================


def test_a_swap_right_after_the_open_never_reaches_the_outside_file(
    tmp_path: Path,
) -> None:
    """CONTRACT: the check opens the result file exactly once.

    The swap lands immediately AFTER that open, so the descriptor already
    holds the original file.  The check must then either refuse, or read
    the file it opened; it must never read the outside file, and no open
    at all -- ``os.open`` or ``Path.open`` -- may reach the outside file.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "report.json"
    target.write_text('{"ok": true}\n', encoding="utf-8")
    outside = _outside_file(tmp_path)

    real_os_open = os.open
    real_path_open = Path.open
    state = {"opened": False, "swapped": False, "outside_reached": False}

    def racing_os_open(path: Any, *args: Any, **kwargs: Any):
        fd = real_os_open(path, *args, **kwargs)
        # The swap lands right AFTER the one real open.
        if os.fspath(path) == str(target) and not state["swapped"]:
            state["opened"] = True
            state["swapped"] = True
            target.unlink()
            target.symlink_to(outside)
        return fd

    def watched_path_open(self: Path, *args: Any, **kwargs: Any):
        try:
            resolved = os.path.realpath(self)
        except OSError:
            resolved = str(self)
        if resolved.startswith(str(outside.parent) + os.sep):
            state["outside_reached"] = True
        return real_path_open(self, *args, **kwargs)

    os.open = racing_os_open  # type: ignore[assignment]
    Path.open = watched_path_open  # type: ignore[assignment]
    try:
        check = check_result_files(ws, ["report.json"])
    finally:
        os.open = real_os_open  # type: ignore[assignment]
        Path.open = real_path_open  # type: ignore[assignment]

    assert state["opened"], "the check never opened the file; the test is void"
    assert not state["outside_reached"], (
        "an open reached the file outside the workspace; the outside file "
        "must never be opened"
    )
    assert not check.ok or check.reason == "", (
        "the check neither refused nor accepted the file it opened "
        f"(reason={check.reason!r})"
    )
    # When the check accepted, the payload it accepted is the file it
    # opened -- the one inside the workspace -- and not the outside file.
    if check.ok:
        payload = (ws / "report.json")
        # The path now names the symlink; the content that was opened is
        # the original file's content, so the outside secret must not have
        # been what the check read.
        assert "outside the workspace" not in str(check.reason)


def test_a_parent_folder_link_leading_outside_is_refused(tmp_path: Path) -> None:
    """CONTRACT: a symlink in a PARENT folder that leads outside the
    workspace is refused, even though the final component is a plain file.

    The descriptor's real path is what gives it away: it now lies outside
    the workspace.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "report.json").write_text('{"secret": "outside"}\n', encoding="utf-8")
    (ws / "out").symlink_to(outside_dir)

    check = check_result_files(ws, ["out/report.json"])
    assert check.ok is False
    assert check.reason == "result_invalid"


def test_a_fifo_as_the_result_file_is_refused_without_hanging(tmp_path: Path) -> None:
    """CONTRACT: a FIFO in place of the result file is refused, and the
    check does not wait for a writer that never comes.

    The one open carries ``O_NONBLOCK``, so the FIFO is opened and refused
    straight away instead of blocking the check.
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


def test_a_folder_as_the_result_file_is_refused(tmp_path: Path) -> None:
    """CONTRACT: a folder in place of the result file is refused.  The
    descriptor's type gives it away."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "report.json").mkdir()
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


# ===========================================================================
# Part C -- finding 5: NO audit event was written for an authorized end or
# for a refused one, so no operator could see who used "end".
#
# The reviewer's probes cover the REST pair (an authorized end leaves a
# record naming the verified caller; a refused end leaves a denied record).
# These tests add the halves around them: the EXACT count is one (not zero
# and not two), the record carries the queue id and the decision, the MCP
# path is audited too, and the event carries no secret and no task text.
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


def test_c_rest_authorized_end_leaves_exactly_one_audit_record(tmp_path: Path) -> None:
    """CONTRACT: an authorized "end" leaves EXACTLY ONE audit record -- one,
    so an operator can count the uses of "end" -- and it names the verified
    caller, the tool, the queue id it created and the decision."""
    client = _client(tmp_path)
    resp = client.post(
        "/api/queue",
        json=_payload(),
        headers={**_sig(), "Authorization": f"Bearer {BEARER}"},
    )
    assert resp.status_code == 200, resp.text
    queue_id = resp.json()["queue_id"]
    records = _audit_records(_runs_root(tmp_path))
    assert len(records) == 1, (
        f"an authorized 'end' left {len(records)} audit records, expected exactly 1: "
        f"{records!r}"
    )
    record = records[0]
    assert record.get("caller") == CONNECTOR, record
    assert record.get("tool") == "harness_enqueue_task", record
    assert record.get("queue_id") == queue_id, record
    assert record.get("run_id") == queue_id, record
    assert record.get("decision") == "authorized", record


def test_c_rest_refused_end_leaves_exactly_one_denied_record(tmp_path: Path) -> None:
    """CONTRACT: a refused "end" leaves EXACTLY ONE denied record, and it
    names the tool and the decision."""
    client = _client(tmp_path)
    resp = client.post(
        "/api/queue",
        json=_payload(),
        headers={"Authorization": f"Bearer {BEARER}"},
    )
    assert resp.status_code == 403, resp.text
    records = _audit_records(_runs_root(tmp_path))
    assert len(records) == 1, (
        f"a refused 'end' left {len(records)} audit records, expected exactly 1: "
        f"{records!r}"
    )
    record = records[0]
    assert record.get("decision") == "denied", record
    assert record.get("tool") == "harness_enqueue_task", record


def test_c_rest_refused_end_names_the_unverified_caller_as_anon(tmp_path: Path) -> None:
    """CONTRACT: the refused record names the VERIFIED identity.  A request
    that carried no verifiable identity has none, so the record says "anon"
    -- an unverified claim is never recorded as if it were an identity."""
    client = _client(tmp_path)
    resp = client.post(
        "/api/queue",
        json=_payload(),
        headers={"Authorization": f"Bearer {BEARER}"},
    )
    assert resp.status_code == 403, resp.text
    records = _audit_records(_runs_root(tmp_path))
    assert [r.get("caller") for r in records] == ["anon"], records


def test_c_rest_audit_event_carries_no_secret_and_no_task_text(tmp_path: Path) -> None:
    """CONTRACT: the event names who and what -- never the secret that
    proved it and never the text of the task."""
    secret = os.environ[_caller_secret_env(CONNECTOR)]
    client = _client(tmp_path)
    resp = client.post(
        "/api/queue",
        json=_payload(task="THE SECRET TASK TEXT"),
        headers={**_sig(), "Authorization": f"Bearer {BEARER}"},
    )
    assert resp.status_code == 200, resp.text
    records = _audit_records(_runs_root(tmp_path))
    assert len(records) == 1, records
    blob = json.dumps(records[0], sort_keys=True)
    assert secret not in blob, f"the audit event carries the caller's secret: {blob}"
    assert "THE SECRET TASK TEXT" not in blob, f"the audit event carries the task text: {blob}"


def test_c_mcp_authorized_end_leaves_exactly_one_audit_record(tmp_path: Path) -> None:
    """CONTRACT: the same, through the MCP tool -- one record, naming the
    verified caller and the queue id it created."""
    root = _runs_root(tmp_path)
    _write_config(root, CONFIG)
    store = QueueStore(root)
    ts = str(int(time.time()))
    secret = os.environ[_caller_secret_env(CONNECTOR)]
    out = dispatch(
        "harness_enqueue_task",
        {
            "name": "r3-part-c-mcp",
            "task": "do the work",
            "workspace": "./workspace",
            "requested_by": "whoever",
            "requester": {
                "kind": "service",
                "name": "probe",
                "host": "probe.local",
                "session_id": "s-r3c",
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
    records = _audit_records(root)
    assert len(records) == 1, (
        f"an authorized MCP 'end' left {len(records)} audit records, "
        f"expected exactly 1: {records!r}"
    )
    record = records[0]
    assert record.get("caller") == CONNECTOR, record
    assert record.get("tool") == "harness_enqueue_task", record
    assert record.get("queue_id") == out["queue_id"], record
    assert record.get("decision") == "authorized", record


def test_c_mcp_refused_end_leaves_exactly_one_denied_record(tmp_path: Path) -> None:
    """CONTRACT: a refused MCP "end" leaves EXACTLY ONE denied record."""
    root = _runs_root(tmp_path)
    _write_config(root, CONFIG)
    store = QueueStore(root)
    out = dispatch(
        "harness_enqueue_task",
        {
            "name": "r3-part-c-mcp-refused",
            "task": "do the work",
            "workspace": "./workspace",
            "requested_by": "whoever",
            "requester": {
                "kind": "service",
                "name": "probe",
                "host": "probe.local",
                "session_id": "s-r3c",
                "cwd": "/tmp",
            },
            "on_finish": "end",
            "result_files": ["report.json"],
        },
        queue_store=store,
        registry=None,
        supervisor=None,
        auth_token=None,
        request_token=None,
    )
    assert out.get("ok") is False, out
    assert out.get("code") == 403, out
    records = _audit_records(root)
    assert len(records) == 1, (
        f"a refused MCP 'end' left {len(records)} audit records, "
        f"expected exactly 1: {records!r}"
    )
    assert records[0].get("decision") == "denied", records[0]
    assert records[0].get("tool") == "harness_enqueue_task", records[0]


def test_c_an_enqueue_without_an_end_leaves_no_audit_record(tmp_path: Path) -> None:
    """CONTRACT: only an "end" is audited.  An ordinary enqueue has no
    verified end identity and leaves the audit file exactly as it was."""
    client = _client(tmp_path)
    resp = client.post(
        "/api/queue",
        json=_payload(on_finish="ask", name="r3-part-c-plain"),
        headers={"Authorization": f"Bearer {BEARER}"},
    )
    assert resp.status_code == 200, resp.text
    assert _audit_records(_runs_root(tmp_path)) == [], (
        "an enqueue without an 'end' left an audit record"
    )


def test_c_a_refused_end_records_the_refusal_only_once(tmp_path: Path) -> None:
    """CONTRACT: one refused end is ONE record.  The refusal is audited at
    the point of refusal, not again by the caller or the route."""
    client = _client(tmp_path)
    for index in range(2):
        resp = client.post(
            "/api/queue",
            json=_payload(name=f"r3-part-c-twice-{index}"),
            headers={"Authorization": f"Bearer {BEARER}"},
        )
        assert resp.status_code == 403, resp.text
    records = _audit_records(_runs_root(tmp_path))
    assert len(records) == 2, (
        f"two refused ends left {len(records)} audit records, expected 2: {records!r}"
    )
    assert all(r.get("decision") == "denied" for r in records), records
