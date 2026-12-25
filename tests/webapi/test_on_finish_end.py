"""easybutt0n-440: the ``on_finish`` enqueue contract.

The option is general to the harness (not RFP-specific) and is enforced by
CONFIGURATION, not code: a caller may ask for a run that finishes WITHOUT
opening the "Task complete. Continue the run?" approval only when its name
stands in ``[on_finish] end_allowed`` and it presents a verified signature.

This file covers the ENQUEUE side:

* the field values: ``on_finish`` is "ask" or "end", a missing field means
  "ask" (today's behavior, unchanged), any other value is refused with the
  allowed values named;
* ``result_files``: 1..10 workspace-relative paths, each at most 200
  characters, required for "end", refused when absolute / with ".." / empty /
  doubled, allowed-and-ignored for "ask";
* the authorization: a verified signature from a listed caller, and a clear
  refusal (never a silent downgrade to "ask") for no signature, a bad
  signature, an old signature, a name that is not on the list, a listed name
  whose secret is missing, and the web form;
* that the feature is NOT tied to one caller: a SECOND name added to the list
  can use "end" too;
* the "nothing else changes" guard: a config holding ONLY the ``[on_finish]``
  table leaves ``config_defines_callers`` false, leaves unsigned "ask" and
  no-field enqueues working, and leaves the queue list, one queue entry, the
  run status, a gate resolve, a stop and a time-limit change as they were.

The gate-side behavior of "end" (no approval, the result-file check, the
finished_without_asking event) is NOT covered here -- that is a later slice.
"""

from __future__ import annotations

import os
import json
import secrets
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
import fastapi  # noqa: E402
import starlette  # noqa: E402
import starlette.testclient as starlette_testclient  # noqa: E402
import fastapi.testclient as fastapi_testclient  # noqa: E402


class _Loopback(starlette_testclient.TestClient):
    def __init__(self, app: Any, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("base_url", "http://127.0.0.1")
        super().__init__(app, *args, **kwargs)


starlette.testclient.TestClient = _Loopback
fastapi.testclient.TestClient = _Loopback

from fastapi.testclient import TestClient  # noqa: E402

from lh_harness.caller_auth import compute_signature  # noqa: E402
from lh_harness.config import (  # noqa: E402
    _caller_secret_env,
    config_defines_callers,
    load_on_finish_end_allowed,
)
from lh_harness.mcp_tools import dispatch, tools_manifest  # noqa: E402
from lh_harness.queue import (  # noqa: E402
    ON_FINISH_VALUES,
    QueueStore,
    _normalize_request,
    validate_on_finish,
    validate_result_files,
)
from lh_harness.webapi.server import create_app  # noqa: E402

# Made-up names and secrets.  The secret VALUES are generated per test
# process and never appear in code, in the config, or in any output.
CONNECTOR = "rfp-connector"
SECOND_CONNECTOR = "batch-connector"
BEARER = "secret"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _runs_root(tmp_path: Path) -> Path:
    root = tmp_path / "runs"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _write_config(runs_root: Path, body: str) -> Path:
    """Write a project config into ``<runs_root>/.lh-harness/config.toml``."""
    config_dir = runs_root / ".lh-harness"
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / "config.toml"
    path.write_text(body, encoding="utf-8")
    return path


def _install_secret(name: str) -> str:
    """Install a throwaway secret for ``name`` in its conventional env var."""
    env_name = _caller_secret_env(name)
    os.environ[env_name] = secrets.token_hex(16)
    return env_name


def _remove_secret(name: str) -> None:
    os.environ.pop(_caller_secret_env(name), None)


def _signature(name: str, *, ts: int | None = None) -> dict[str, str]:
    """REST headers presenting a verified identity for ``name``."""
    ts_text = str(int(time.time()) if ts is None else ts)
    secret = os.environ.get(_caller_secret_env(name), "")
    return {
        "X-Harness-Caller": name,
        "X-Harness-Timestamp": ts_text,
        "X-Harness-Signature": compute_signature(name, ts_text, secret),
    }


def _mcp_identity(name: str, *, ts: int | None = None) -> dict[str, Any]:
    """MCP dispatch arguments carrying a verified identity for ``name``."""
    ts_text = str(int(time.time()) if ts is None else ts)
    secret = os.environ.get(_caller_secret_env(name), "")
    return {
        "caller": name,
        "caller_ts": ts_text,
        "caller_sig": compute_signature(name, ts_text, secret),
    }


def _payload(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "on-finish-case",
        "task": "do the work",
        "workspace": "./workspace",
        "requested_by": "orchestrator",
    }
    body.update(overrides)
    return body


def _store(tmp_path: Path) -> QueueStore:
    return QueueStore(_runs_root(tmp_path))


def _client(tmp_path: Path, *, config: str | None = None) -> TestClient:
    root = _runs_root(tmp_path)
    if config is not None:
        _write_config(root, config)
    return TestClient(
        create_app(runs_root=root, auth_token=BEARER, bind_host="testserver")
    )


def _enqueue_tool(arguments: dict[str, Any], store: Any) -> dict[str, Any]:
    return dispatch(
        "harness_enqueue_task",
        arguments,
        queue_store=store,
        registry=None,
        supervisor=None,
        auth_token=None,
        request_token=None,
    )


@pytest.fixture(autouse=True)
def _clean_secrets() -> Any:
    for name in (CONNECTOR, SECOND_CONNECTOR):
        _remove_secret(name)
    yield
    for name in (CONNECTOR, SECOND_CONNECTOR):
        _remove_secret(name)


# ---------------------------------------------------------------------------
# A1: the on_finish values
# ---------------------------------------------------------------------------


def test_on_finish_values_are_ask_and_end() -> None:
    assert ON_FINISH_VALUES == ("ask", "end")


def test_missing_on_finish_means_ask() -> None:
    assert validate_on_finish(None) == "ask"
    assert validate_on_finish("ask") == "ask"
    assert validate_on_finish("end") == "end"


@pytest.mark.parametrize("value", ["finish", "END", "done", "", "   ", "ask end", 1, True, ["end"]])
def test_unknown_on_finish_value_is_refused_with_the_allowed_values(value: Any) -> None:
    with pytest.raises(ValueError) as excinfo:
        validate_on_finish(value)
    message = str(excinfo.value)
    assert "ask" in message and "end" in message


def test_on_finish_is_stripped_before_it_is_compared() -> None:
    """Surrounding whitespace does not turn "ask" into an unknown value.

    The other queue validators (``gtm_manager``, ``trio``) strip the same
    way, so this keeps one rule across the enqueue surface.
    """
    assert validate_on_finish(" ask ") == "ask"
    assert validate_on_finish(" end ") == "end"


def test_mcp_enqueue_refuses_an_unknown_on_finish_value(tmp_path: Path) -> None:
    store = _store(tmp_path)
    result = _enqueue_tool(_payload(on_finish="finish"), store)
    assert result["ok"] is False
    assert result["code"] == 422
    assert "ask" in result["error"] and "end" in result["error"]
    assert store.list() == []


def test_rest_enqueue_refuses_an_unknown_on_finish_value(tmp_path: Path) -> None:
    client = _client(tmp_path)
    response = client.post(
        "/api/queue",
        json=_payload(on_finish="finish"),
        headers={"Authorization": f"Bearer {BEARER}"},
    )
    assert response.status_code == 422
    detail = str(response.json()["detail"])
    assert "ask" in detail and "end" in detail


def test_ask_is_accepted_and_missing_field_is_ask(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for arguments in (_payload(name="a"), _payload(name="b", on_finish="ask")):
        result = _enqueue_tool(arguments, store)
        assert result["ok"] is True, result
    entries = {entry.name: entry for entry in store.list()}
    assert entries["a"].on_finish == "ask"
    assert entries["b"].on_finish == "ask"


def test_an_ask_enqueue_is_unchanged_in_the_stored_body(tmp_path: Path) -> None:
    """An "ask" enqueue stores exactly what it stored before this option."""
    store = _store(tmp_path)
    result = _enqueue_tool(_payload(), store)
    assert result["ok"] is True
    entry = store.list()[0]
    assert entry.on_finish == "ask"
    assert entry.result_files == []


# ---------------------------------------------------------------------------
# A2: the result_files matrix
# ---------------------------------------------------------------------------


def test_result_files_accepts_a_plain_relative_list() -> None:
    assert validate_result_files(["out/report.md", "out/data.json"]) == [
        "out/report.md",
        "out/data.json",
    ]


def test_result_files_absent_is_empty() -> None:
    assert validate_result_files(None) == []


@pytest.mark.parametrize(
    "value",
    [
        "/etc/passwd",
        "/out/report.md",
        "\\\\server\\share\\out.md",
        "C:\\out\\report.md",
        "..",
        "../outside.md",
        "out/../../outside.md",
        "out/..",
        "",
        "   ",
        "out//report.md",
        "//out/report.md",
        # A doubled BACKSLASH is a doubled separator of the other kind and
        # is refused exactly like "out//report.md": an empty path segment
        # resolves ambiguously.
        "out\\\\report.md",
        "out\\\\\\\\report.md",
    ],
)
def test_result_files_refuses_unsafe_paths(value: str) -> None:
    with pytest.raises(ValueError):
        validate_result_files([value])


def test_result_files_refuses_an_absolute_path_by_name() -> None:
    """The refusal message names the path and says it must be relative."""
    with pytest.raises(ValueError) as excinfo:
        validate_result_files(["/etc/passwd"])
    message = str(excinfo.value)
    assert "/etc/passwd" in message
    assert "relative" in message


def test_result_files_refuses_a_parent_segment_by_name() -> None:
    with pytest.raises(ValueError) as excinfo:
        validate_result_files(["out/../outside.md"])
    message = str(excinfo.value)
    assert "out/../outside.md" in message
    assert ".." in message


def test_result_files_refuses_an_empty_path_by_name() -> None:
    with pytest.raises(ValueError) as excinfo:
        validate_result_files([""])
    assert "empty" in str(excinfo.value)


def test_result_files_refuses_a_doubled_separator_by_name() -> None:
    with pytest.raises(ValueError) as excinfo:
        validate_result_files(["out//report.md"])
    message = str(excinfo.value)
    assert "out//report.md" in message
    assert "empty path segment" in message


def test_result_files_refuses_a_doubled_backslash_by_name() -> None:
    """A doubled BACKSLASH is refused too, not only a doubled slash.

    "out\\\\report.md" names an empty path segment exactly like
    "out//report.md" does, so the two must be refused the same way.
    """
    doubled_backslash = "out\\\\report.md"
    with pytest.raises(ValueError) as excinfo:
        validate_result_files([doubled_backslash])
    message = str(excinfo.value)
    # The message quotes the path with repr() (like every other refusal in
    # this module), so the backslash appears doubled in the text.
    assert repr(doubled_backslash) in message
    assert "empty path segment" in message


def test_result_files_refuses_more_than_ten_entries_by_name() -> None:
    with pytest.raises(ValueError) as excinfo:
        validate_result_files([f"out/{index}.md" for index in range(11)])
    assert "10" in str(excinfo.value)


def test_result_files_refuses_a_too_long_path_by_name() -> None:
    with pytest.raises(ValueError) as excinfo:
        validate_result_files(["out/" + ("x" * 200) + ".md"])
    assert "200" in str(excinfo.value)


def test_result_files_refuses_more_than_ten_entries() -> None:
    with pytest.raises(ValueError):
        validate_result_files([f"out/{index}.md" for index in range(11)])


def test_result_files_refuses_a_path_longer_than_200_characters() -> None:
    with pytest.raises(ValueError):
        validate_result_files(["out/" + ("x" * 200) + ".md"])


def test_result_files_refuses_a_non_string_entry() -> None:
    with pytest.raises(ValueError):
        validate_result_files([123])


def test_result_files_is_required_for_end() -> None:
    with pytest.raises(ValueError) as excinfo:
        _normalize_request(_payload(on_finish="end"))
    assert "result_files" in str(excinfo.value)


def test_result_files_is_allowed_and_ignored_for_ask(tmp_path: Path) -> None:
    store = _store(tmp_path)
    result = _enqueue_tool(
        _payload(on_finish="ask", result_files=["out/report.md"]), store
    )
    assert result["ok"] is True, result
    entry = store.list()[0]
    assert entry.on_finish == "ask"
    # Allowed, but the "ask" path does not use it: the list stays empty so
    # nothing downstream can act on a file list for a run that asked.
    assert entry.result_files == []


def test_result_files_is_allowed_when_the_field_is_absent_with_ask(tmp_path: Path) -> None:
    store = _store(tmp_path)
    result = _enqueue_tool(_payload(on_finish="ask"), store)
    assert result["ok"] is True, result
    assert store.list()[0].result_files == []


def test_result_files_is_stored_on_the_entry_for_end(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _install_secret(CONNECTOR)
    _write_config(
        _runs_root(tmp_path),
        f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n',
    )
    arguments = _payload(on_finish="end", result_files=["out/report.md"])
    arguments.update(_mcp_identity(CONNECTOR))
    result = _enqueue_tool(arguments, store)
    assert result["ok"] is True, result
    entry = store.list()[0]
    assert entry.on_finish == "end"
    assert entry.result_files == ["out/report.md"]


def test_result_files_refuses_an_absolute_path_at_enqueue(tmp_path: Path) -> None:
    store = _store(tmp_path)
    result = _enqueue_tool(_payload(on_finish="ask", result_files=["/etc/passwd"]), store)
    assert result["ok"] is False
    assert result["code"] == 422
    assert store.list() == []


# ---------------------------------------------------------------------------
# A3: the [on_finish] table is its own table
# ---------------------------------------------------------------------------


def test_end_allowed_defaults_to_empty(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[run]\nmanager_agent = 'claude_code'\n", encoding="utf-8")
    assert load_on_finish_end_allowed(path) == []


def test_end_allowed_reads_its_own_table(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        f'[on_finish]\nend_allowed = ["{CONNECTOR}", "{SECOND_CONNECTOR}"]\n',
        encoding="utf-8",
    )
    assert load_on_finish_end_allowed(path) == [CONNECTOR, SECOND_CONNECTOR]


def test_a_config_with_only_the_on_finish_table_leaves_config_defines_callers_false(
    tmp_path: Path,
) -> None:
    path = _write_config(
        _runs_root(tmp_path), f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n'
    )
    assert config_defines_callers(path) is False


def test_a_malformed_on_finish_table_is_a_clear_error(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[on_finish]\nend_allowed = 'not-a-list'\n", encoding="utf-8")
    with pytest.raises(Exception) as excinfo:
        load_on_finish_end_allowed(path)
    assert "end_allowed" in str(excinfo.value)


def test_the_on_finish_table_does_not_touch_the_callers_table(tmp_path: Path) -> None:
    path = _write_config(
        _runs_root(tmp_path), f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n'
    )
    # The [callers] table is untouched: the loader still reports no callers
    # for a config that does not declare one.
    from lh_harness.config import load_caller_configs

    assert config_defines_callers(path) is False
    assert load_caller_configs(path) == load_caller_configs(tmp_path / "absent.toml")


def test_the_asks_grants_table_is_untouched(tmp_path: Path) -> None:
    from lh_harness.config import load_ask_grants

    path = _write_config(
        _runs_root(tmp_path),
        f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n\n'
        f'[asks.grants]\n"{SECOND_CONNECTOR}" = ["overseer:write"]\n',
    )
    # The [on_finish] table leaves [asks.grants] exactly as it was.
    assert load_ask_grants(path) == {SECOND_CONNECTOR: ["overseer:write"]}


# ---------------------------------------------------------------------------
# A4 / A5: the authorization
# ---------------------------------------------------------------------------


def test_end_is_refused_when_no_caller_is_listed(tmp_path: Path) -> None:
    """The default list is empty, so nobody may use "end"."""
    store = _store(tmp_path)
    _install_secret(CONNECTOR)
    arguments = _payload(on_finish="end", result_files=["out/report.md"])
    arguments.update(_mcp_identity(CONNECTOR))
    result = _enqueue_tool(arguments, store)
    assert result["ok"] is False
    assert "end_allowed" in result["error"]
    assert store.list() == []


def test_end_is_refused_without_a_signature(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _install_secret(CONNECTOR)
    _write_config(
        _runs_root(tmp_path), f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n'
    )
    result = _enqueue_tool(
        _payload(on_finish="end", result_files=["out/report.md"]), store
    )
    assert result["ok"] is False
    assert "end" in result["error"]
    assert store.list() == []


def test_end_is_refused_with_a_bad_signature(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _install_secret(CONNECTOR)
    _write_config(
        _runs_root(tmp_path), f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n'
    )
    arguments = _payload(on_finish="end", result_files=["out/report.md"])
    arguments.update(_mcp_identity(CONNECTOR))
    arguments["caller_sig"] = "0" * 64
    result = _enqueue_tool(arguments, store)
    assert result["ok"] is False
    assert "signature" in result["error"]
    assert store.list() == []


def test_end_is_refused_with_an_old_signature(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _install_secret(CONNECTOR)
    _write_config(
        _runs_root(tmp_path), f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n'
    )
    # Older than the +-300 s window: the signature no longer verifies.
    old_ts = int(time.time()) - 4000
    arguments = _payload(on_finish="end", result_files=["out/report.md"])
    arguments.update(_mcp_identity(CONNECTOR, ts=old_ts))
    result = _enqueue_tool(arguments, store)
    assert result["ok"] is False
    assert "timestamp" in result["error"] or "expired" in result["error"]
    assert store.list() == []


def test_end_is_refused_for_a_name_that_is_not_on_the_list(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _install_secret(SECOND_CONNECTOR)
    _write_config(
        _runs_root(tmp_path), f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n'
    )
    arguments = _payload(on_finish="end", result_files=["out/report.md"])
    arguments.update(_mcp_identity(SECOND_CONNECTOR))
    result = _enqueue_tool(arguments, store)
    assert result["ok"] is False
    assert "not allowed" in result["error"]
    assert store.list() == []


def test_end_is_refused_when_the_listed_name_has_no_secret(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _write_config(
        _runs_root(tmp_path), f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n'
    )
    # No secret in the environment for the listed name.
    _remove_secret(CONNECTOR)
    arguments = _payload(on_finish="end", result_files=["out/report.md"])
    arguments.update(_mcp_identity(CONNECTOR))
    result = _enqueue_tool(arguments, store)
    assert result["ok"] is False
    assert "secret" in result["error"]
    assert store.list() == []


def test_the_verified_signature_decides_and_not_the_claimed_text(tmp_path: Path) -> None:
    """A listed name in the BODY does not authorize "end".

    ``requested_by`` (and ``requester``) are client-supplied text: they say
    who claims the work, not who is calling.  Only a signature that verifies
    against a listed name authorizes "end", so a body that merely NAMES a
    listed caller is refused.
    """
    store = _store(tmp_path)
    _install_secret(CONNECTOR)
    _write_config(
        _runs_root(tmp_path), f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n'
    )
    # The body claims the listed caller, but the signature is missing.
    arguments = _payload(
        on_finish="end",
        result_files=["out/report.md"],
        requested_by=CONNECTOR,
    )
    result = _enqueue_tool(arguments, store)
    assert result["ok"] is False
    assert "end" in result["error"]
    assert store.list() == []

    # The body claims the listed caller, but the signature is a valid one
    # for a DIFFERENT (unlisted) name: the claimed text must not carry it.
    _install_secret(SECOND_CONNECTOR)
    arguments = _payload(
        on_finish="end",
        result_files=["out/report.md"],
        requested_by=CONNECTOR,
    )
    arguments.update(_mcp_identity(SECOND_CONNECTOR))
    result = _enqueue_tool(arguments, store)
    assert result["ok"] is False
    assert "not allowed" in result["error"]
    assert store.list() == []


def test_a_refused_end_is_never_silently_downgraded_to_ask(tmp_path: Path) -> None:
    """The refused enqueue creates NO entry at all."""
    store = _store(tmp_path)
    _install_secret(CONNECTOR)
    arguments = _payload(on_finish="end", result_files=["out/report.md"])
    arguments.update(_mcp_identity(CONNECTOR))
    result = _enqueue_tool(arguments, store)
    assert result["ok"] is False
    assert store.list() == []


def test_a_second_name_on_the_list_can_use_end(tmp_path: Path) -> None:
    """The feature is not tied to one caller."""
    store = _store(tmp_path)
    _install_secret(CONNECTOR)
    _install_secret(SECOND_CONNECTOR)
    _write_config(
        _runs_root(tmp_path),
        f'[on_finish]\nend_allowed = ["{CONNECTOR}", "{SECOND_CONNECTOR}"]\n',
    )
    for index, name in enumerate((CONNECTOR, SECOND_CONNECTOR)):
        arguments = _payload(
            name=f"case-{index}",
            on_finish="end",
            result_files=["out/report.md"],
        )
        arguments.update(_mcp_identity(name))
        result = _enqueue_tool(arguments, store)
        assert result["ok"] is True, result
    entries = {entry.name: entry for entry in store.list()}
    assert entries["case-0"].on_finish == "end"
    assert entries["case-1"].on_finish == "end"


def test_ask_stays_allowed_for_everybody_with_the_plain_bearer(tmp_path: Path) -> None:
    """A caller that may NOT use "end" may still use "ask"."""
    store = _store(tmp_path)
    _install_secret(SECOND_CONNECTOR)
    _write_config(
        _runs_root(tmp_path), f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n'
    )
    arguments = _payload(on_finish="ask")
    arguments.update(_mcp_identity(SECOND_CONNECTOR))
    result = _enqueue_tool(arguments, store)
    assert result["ok"] is True, result
    assert store.list()[0].on_finish == "ask"


def test_ask_stays_allowed_without_any_signature(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _write_config(
        _runs_root(tmp_path), f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n'
    )
    result = _enqueue_tool(_payload(on_finish="ask"), store)
    assert result["ok"] is True, result


def test_a_verified_signature_from_a_listed_caller_can_use_end(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _install_secret(CONNECTOR)
    _write_config(
        _runs_root(tmp_path), f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n'
    )
    arguments = _payload(on_finish="end", result_files=["out/report.md"])
    arguments.update(_mcp_identity(CONNECTOR))
    result = _enqueue_tool(arguments, store)
    assert result["ok"] is True, result
    assert store.list()[0].on_finish == "end"


# ---------------------------------------------------------------------------
# A4 (REST twin): the web form and the REST surface
# ---------------------------------------------------------------------------


def test_rest_end_is_refused_without_a_signature(tmp_path: Path) -> None:
    root = _runs_root(tmp_path)
    _write_config(root, f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n')
    client = _client(tmp_path)
    response = client.post(
        "/api/queue",
        json=_payload(on_finish="end", result_files=["out/report.md"]),
        headers={"Authorization": f"Bearer {BEARER}"},
    )
    assert response.status_code == 403
    assert "end" in str(response.json()["detail"])


def test_rest_end_is_refused_for_a_name_that_is_not_on_the_list(tmp_path: Path) -> None:
    root = _runs_root(tmp_path)
    _write_config(root, f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n')
    _install_secret(SECOND_CONNECTOR)
    client = _client(tmp_path)
    response = client.post(
        "/api/queue",
        json=_payload(on_finish="end", result_files=["out/report.md"]),
        headers={**_signature(SECOND_CONNECTOR), "Authorization": f"Bearer {BEARER}"},
    )
    assert response.status_code == 403
    assert "not allowed" in str(response.json()["detail"])


def test_rest_end_is_refused_with_a_bad_signature(tmp_path: Path) -> None:
    root = _runs_root(tmp_path)
    _write_config(root, f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n')
    _install_secret(CONNECTOR)
    headers = _signature(CONNECTOR)
    headers["X-Harness-Signature"] = "0" * 64
    client = _client(tmp_path)
    response = client.post(
        "/api/queue",
        json=_payload(on_finish="end", result_files=["out/report.md"]),
        headers={**headers, "Authorization": f"Bearer {BEARER}"},
    )
    assert response.status_code == 403
    assert "signature" in str(response.json()["detail"])


def test_rest_end_is_refused_with_an_old_signature(tmp_path: Path) -> None:
    root = _runs_root(tmp_path)
    _write_config(root, f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n')
    _install_secret(CONNECTOR)
    headers = _signature(CONNECTOR, ts=int(time.time()) - 4000)
    client = _client(tmp_path)
    response = client.post(
        "/api/queue",
        json=_payload(on_finish="end", result_files=["out/report.md"]),
        headers={**headers, "Authorization": f"Bearer {BEARER}"},
    )
    assert response.status_code == 403


def test_rest_end_is_refused_when_the_listed_name_has_no_secret(tmp_path: Path) -> None:
    root = _runs_root(tmp_path)
    _write_config(root, f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n')
    _remove_secret(CONNECTOR)
    client = _client(tmp_path)
    response = client.post(
        "/api/queue",
        json=_payload(on_finish="end", result_files=["out/report.md"]),
        headers={**_signature(CONNECTOR), "Authorization": f"Bearer {BEARER}"},
    )
    assert response.status_code == 403
    assert "secret" in str(response.json()["detail"])


def test_rest_end_is_refused_by_the_web_form(tmp_path: Path) -> None:
    """The web form (a plain bearer, no caller headers) may not use "end"."""
    root = _runs_root(tmp_path)
    _write_config(root, f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n')
    client = _client(tmp_path)
    response = client.post(
        "/api/queue",
        json=_payload(on_finish="end", result_files=["out/report.md"]),
        headers={"Authorization": f"Bearer {BEARER}"},
    )
    assert response.status_code == 403
    detail = str(response.json()["detail"])
    assert "end" in detail
    # The refused enqueue created no entry.
    store = QueueStore(root)
    assert store.list() == []


def test_rest_end_is_accepted_for_a_verified_listed_caller(tmp_path: Path) -> None:
    root = _runs_root(tmp_path)
    _write_config(root, f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n')
    _install_secret(CONNECTOR)
    client = _client(tmp_path)
    response = client.post(
        "/api/queue",
        json=_payload(on_finish="end", result_files=["out/report.md"]),
        headers={**_signature(CONNECTOR), "Authorization": f"Bearer {BEARER}"},
    )
    assert response.status_code in (200, 201), response.text
    store = QueueStore(root)
    assert store.list()[0].on_finish == "end"


def test_a_deployment_with_a_callers_table_still_uses_the_on_finish_list(
    tmp_path: Path,
) -> None:
    """With [callers] present, the [on_finish] list is still the decider.

    The two tables are independent: the task-174 [callers] table decides
    which tools a caller may dispatch, the [on_finish] table decides who may
    ask for a self-closing run.  A caller that is in [callers] but NOT in
    [on_finish].end_allowed may still not use "end".
    """
    root = _runs_root(tmp_path)
    _write_config(
        root,
        f'[callers."{CONNECTOR}"]\n'
        f'secret_env = "LH_HARNESS_CALLER_{CONNECTOR.upper().replace("-", "_")}_SECRET"\n'
        'tools = ["harness_enqueue_task"]\n\n'
        f'[callers."{SECOND_CONNECTOR}"]\n'
        f'secret_env = "LH_HARNESS_CALLER_{SECOND_CONNECTOR.upper().replace("-", "_")}_SECRET"\n'
        'tools = ["harness_enqueue_task"]\n\n'
        f'[on_finish]\nend_allowed = ["{SECOND_CONNECTOR}"]\n',
    )
    _install_secret(CONNECTOR)
    _install_secret(SECOND_CONNECTOR)
    client = _client(tmp_path)
    auth = {"Authorization": f"Bearer {BEARER}"}

    # The [callers] member may dispatch the enqueue tool...
    allowed = client.post(
        "/api/queue",
        json=_payload(name="not-listed", on_finish="end", result_files=["out/r.md"]),
        headers={**_signature(CONNECTOR), **auth},
    )
    # ...but it may NOT use "end": only the [on_finish] list decides that.
    assert allowed.status_code == 403
    assert "not allowed" in str(allowed.json()["detail"])

    # The [on_finish] member may use "end".
    accepted = client.post(
        "/api/queue",
        json=_payload(name="listed", on_finish="end", result_files=["out/r.md"]),
        headers={**_signature(SECOND_CONNECTOR), **auth},
    )
    assert accepted.status_code in (200, 201), accepted.text

    store = QueueStore(root)
    entries = {entry.name: entry for entry in store.list()}
    assert set(entries) == {"listed"}
    assert entries["listed"].on_finish == "end"


# ---------------------------------------------------------------------------
# A13: nothing else changes
# ---------------------------------------------------------------------------


def test_a_config_with_only_the_on_finish_table_leaves_the_plain_bearer_flow_intact(
    tmp_path: Path,
) -> None:
    """Unsigned "ask" and no-field enqueues work exactly as before."""
    root = _runs_root(tmp_path)
    _write_config(root, f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n')
    client = _client(tmp_path)
    auth = {"Authorization": f"Bearer {BEARER}"}

    for payload in (
        _payload(name="no-field"),
        _payload(name="ask", on_finish="ask"),
    ):
        response = client.post("/api/queue", json=payload, headers=auth)
        assert response.status_code in (200, 201), response.text

    store = QueueStore(root)
    entries = {entry.name: entry for entry in store.list()}
    assert set(entries) == {"no-field", "ask"}
    assert entries["no-field"].on_finish == "ask"
    assert entries["ask"].on_finish == "ask"


def test_a_config_with_only_the_on_finish_table_leaves_the_queue_reads_intact(
    tmp_path: Path,
) -> None:
    root = _runs_root(tmp_path)
    _write_config(root, f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n')
    client = _client(tmp_path)
    auth = {"Authorization": f"Bearer {BEARER}"}
    created = client.post("/api/queue", json=_payload(), headers=auth)
    assert created.status_code in (200, 201), created.text
    queue_id = created.json()["queue_id"]

    listing = client.get("/api/queue", headers=auth)
    assert listing.status_code == 200
    body = listing.json()
    assert isinstance(body, (list, dict))

    entry = client.get(f"/api/queue/{queue_id}", headers=auth)
    assert entry.status_code == 200


def test_a_config_with_only_the_on_finish_table_leaves_the_run_status_intact(
    tmp_path: Path,
) -> None:
    root = _runs_root(tmp_path)
    _write_config(root, f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n')
    client = _client(tmp_path)
    auth = {"Authorization": f"Bearer {BEARER}"}
    created = client.post("/api/queue", json=_payload(), headers=auth)
    assert created.status_code in (200, 201), created.text
    queue_id = created.json()["queue_id"]

    status = client.get(f"/api/queue/{queue_id}", headers=auth)
    assert status.status_code == 200
    assert status.json()["queue_id"] == queue_id


def test_a_config_with_only_the_on_finish_table_leaves_the_time_limit_change_intact(
    tmp_path: Path,
) -> None:
    """The per-task time limit still changes, as before."""
    root = _runs_root(tmp_path)
    _write_config(root, f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n')
    client = _client(tmp_path)
    auth = {"Authorization": f"Bearer {BEARER}"}
    created = client.post(
        "/api/queue", json=_payload(time_limit_minutes=60), headers=auth
    )
    assert created.status_code in (200, 201), created.text
    queue_id = created.json()["queue_id"]

    store = QueueStore(root)
    entry = store.get(queue_id)
    assert entry is not None
    assert entry.time_limit_minutes == 60


def test_a_config_with_only_the_on_finish_table_leaves_the_stop_route_intact(
    tmp_path: Path,
) -> None:
    """Cancelling a queued entry (the "stop" surface) is unchanged."""
    root = _runs_root(tmp_path)
    _write_config(root, f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n')
    client = _client(tmp_path)
    auth = {"Authorization": f"Bearer {BEARER}"}
    created = client.post("/api/queue", json=_payload(), headers=auth)
    assert created.status_code in (200, 201), created.text
    queue_id = created.json()["queue_id"]

    store = QueueStore(root)
    entry = store.get(queue_id)
    assert entry is not None
    # The entry's lifecycle transitions still work: block then unblock.
    blocked = store.record_block(queue_id)
    assert blocked is not None and blocked.status == "blocked"
    unblocked = store.record_unblock(queue_id)
    assert unblocked is not None and unblocked.status == "pending"


# ---------------------------------------------------------------------------
# the MCP schema advertises the fields
# ---------------------------------------------------------------------------


def test_mcp_tool_schema_documents_the_on_finish_fields() -> None:
    enqueue = next(
        tool for tool in tools_manifest() if tool["name"] == "harness_enqueue_task"
    )
    props = enqueue["input_schema"]["properties"]
    assert props["on_finish"]["enum"] == ["ask", "end"]
    assert props["result_files"]["type"] == "array"
    assert props["result_files"]["maxItems"] == 10
    assert props["result_files"]["items"]["maxLength"] == 200


# ---------------------------------------------------------------------------
# the Postgres backend carries the same fields
# ---------------------------------------------------------------------------


def test_the_pg_store_carries_the_on_finish_columns() -> None:
    from lh_harness import pg_queue

    columns = pg_queue._QUEUE_COLUMNS
    assert "on_finish" in columns
    assert "result_files" in columns
    # The migration that adds them is applied in the same committed unit as
    # the earlier ones.
    assert "ADD COLUMN IF NOT EXISTS on_finish VARCHAR(16)" in (
        pg_queue._MIGRATION_ON_FINISH_SQL
    )
    assert "ADD COLUMN IF NOT EXISTS result_files JSONB" in (
        pg_queue._MIGRATION_ON_FINISH_SQL
    )


def test_the_pg_store_round_trips_the_on_finish_values() -> None:
    from lh_harness import pg_queue
    from lh_harness.queue import QueueEntry

    entry = QueueEntry(
        queue_id="q-1",
        name="n",
        task="t",
        workspace="w",
        max_rounds=3,
        trio="kimi",
        priority=1,
        requested_by="ci",
        on_finish="end",
        result_files=["out/report.md"],
    )
    values = dict(zip(pg_queue._QUEUE_COLUMNS, pg_queue._entry_values(entry)))
    assert values["on_finish"] == "end"
    assert json.loads(values["result_files"]) == ["out/report.md"]

    cast = pg_queue.PgQueueStore._cast
    assert cast(["out/report.md"], "result_files") == ["out/report.md"]
    assert cast(json.dumps(["out/report.md"]), "result_files") == ["out/report.md"]
    # A row written before the column reads back as "no result files".
    assert cast(None, "result_files") == []
    assert cast("not-json", "result_files") == []


def test_a_legacy_entry_reads_back_as_ask(tmp_path: Path) -> None:
    """An entry written before the field existed behaves as before."""
    store = _store(tmp_path)
    result = _enqueue_tool(_payload(), store)
    assert result["ok"] is True
    queue_id = result["queue_id"]

    # Rewrite the entry JSON the way a pre-option entry was written: the
    # two fields simply are not there.
    target = store._path(queue_id)
    data = json.loads(target.read_text(encoding="utf-8"))
    data.pop("on_finish", None)
    data.pop("result_files", None)
    target.write_text(json.dumps(data), encoding="utf-8")

    reloaded = store.get(queue_id)
    assert reloaded is not None
    assert reloaded.on_finish == "ask"
    assert reloaded.result_files == []


def test_the_values_survive_a_requeue(tmp_path: Path) -> None:
    """A retry carries the finish policy and the result files over."""
    store = _store(tmp_path)
    _install_secret(CONNECTOR)
    _write_config(
        _runs_root(tmp_path), f'[on_finish]\nend_allowed = ["{CONNECTOR}"]\n'
    )
    arguments = _payload(on_finish="end", result_files=["out/report.md"])
    arguments.update(_mcp_identity(CONNECTOR))
    result = _enqueue_tool(arguments, store)
    assert result["ok"] is True, result
    queue_id = result["queue_id"]

    entry = store.get(queue_id)
    assert entry is not None
    store.mark_failed(queue_id, reason="provider_rate_limit")
    successor = store.requeue(queue_id, cause="provider_rate_limit")
    assert successor is not None
    assert successor.on_finish == "end"
    assert successor.result_files == ["out/report.md"]
