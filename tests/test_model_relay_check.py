"""The model-only relay: the body check (easybutt0n-440, slice 1, part 2 of the design).

The relay READS the body of /v1/messages before passing it (design, point A):
a fixed list of top-level keys; only the configured model names; client tools
only, none with a server type; no mcp_servers; no source of type url in any
image or document. Anything outside the lists is refused, not cleaned.

These tests run against a loopback router stub, never a real one. Every body
here is made up.
"""
from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from lh_harness import model_relay


MODELS = ("rfp-one", "rfp-two", "rfp-three")


def ok_body(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "rfp-one",
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": "Summarise the attached file."}],
    }
    body.update(over)
    return body


def refusal(body: Any, models: tuple[str, ...] = MODELS) -> str | None:
    """The refusal reason, or None when the body is allowed."""
    return model_relay.check_messages_body(body, models)


# ---------------------------------------------------------------- allowed

def test_plain_message_passes() -> None:
    assert refusal(ok_body()) is None


def test_every_configured_model_passes_and_nothing_else() -> None:
    for name in MODELS:
        assert refusal(ok_body(model=name)) is None
    assert refusal(ok_body(model="claude-opus-5")) == "model"
    assert refusal(ok_body(model="rfp-one ")) == "model"          # no trimming into a match
    assert refusal(ok_body(model="RFP-ONE")) == "model"           # case is significant


def test_an_empty_model_list_refuses_every_model() -> None:
    # fail closed: a relay configured with no names passes nothing
    assert refusal(ok_body(model="rfp-one"), models=()) == "model"


@pytest.mark.parametrize("key,value", [
    ("system", "You are a careful assistant."),
    ("system", [{"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}}]),
    ("temperature", 0.2),
    ("top_p", 0.9),
    ("top_k", 40),
    ("stop_sequences", ["\n\nHuman:"]),
    ("stream", True),
    ("metadata", {"user_id": "abc"}),
    ("tool_choice", {"type": "auto"}),
    ("tool_choice", {"type": "tool", "name": "read_file"}),
    ("thinking", {"type": "enabled", "budget_tokens": 2048}),
    ("output_config", {"effort": "high"}),
    ("output_config", {"effort": "low"}),
    ("tools", [{"name": "read_file", "description": "Read a file",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}}]),
    ("tools", [{"type": "custom", "name": "read_file", "description": "Read a file",
                "input_schema": {"type": "object"}}]),
])
def test_known_optional_keys_pass(key: str, value: Any) -> None:
    assert refusal(ok_body(**{key: value})) is None


def test_image_and_document_sources_that_are_base64_pass() -> None:
    block = [
        {"type": "text", "text": "What is in this file?"},
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="}},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0="}},
    ]
    assert refusal(ok_body(messages=[{"role": "user", "content": block}])) is None


def test_tool_result_blocks_pass() -> None:
    messages = [
        {"role": "user", "content": "Read a.txt"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a.txt"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "the text",
             "cache_control": {"type": "ephemeral"}}]},
    ]
    assert refusal(ok_body(messages=messages)) is None


def test_the_body_is_not_changed_by_the_check() -> None:
    body = ok_body(system="x", tools=[{"name": "t", "input_schema": {"type": "object"}}])
    before = copy.deepcopy(body)
    refusal(body)
    assert body == before


# ---------------------------------------------------------------- refused: top level

def test_an_unknown_top_level_key_is_refused() -> None:
    assert refusal(ok_body(mcp_servers=[{"type": "url", "url": "https://example.invalid/mcp"}])) == "key:mcp_servers"
    assert refusal(ok_body(container={"id": "x"})) == "key:container"
    assert refusal(ok_body(context_management={"edits": []})) == "key:context_management"
    assert refusal(ok_body(betas=["x"])) == "key:betas"
    assert refusal(ok_body(citations={"enabled": True})) == "key:citations"


def test_output_config_is_effort_only() -> None:
    # the same key can carry a task budget, which is valid with a beta header only: refused
    assert refusal(ok_body(output_config={"task_budget": {"type": "tokens", "total": 64000}})) == "output_config"
    assert refusal(ok_body(output_config={"effort": "high", "task_budget": {"type": "tokens", "total": 1}})) == "output_config"
    assert refusal(ok_body(output_config={"effort": 3})) == "output_config"
    assert refusal(ok_body(output_config="high")) == "output_config"
    assert refusal(ok_body(output_config={})) == "output_config"


def test_the_body_must_be_one_json_object() -> None:
    assert refusal([]) == "shape"
    assert refusal("model") == "shape"
    assert refusal(None) == "shape"
    assert refusal(3) == "shape"
    assert refusal({"model": "rfp-one"}) == "shape:max_tokens"      # the required keys are missing one by one
    assert refusal(ok_body(max_tokens="1024")) == "shape:max_tokens"
    assert refusal(ok_body(max_tokens=0)) == "shape:max_tokens"
    assert refusal(ok_body(messages="hello")) == "shape:messages"
    assert refusal(ok_body(messages=[])) == "shape:messages"
    assert refusal(ok_body(messages=[{"content": "x"}])) == "shape:messages"


# ---------------------------------------------------------------- refused: tools

def _server_tool(kind: str, **over: Any) -> dict[str, Any]:
    tool = {"type": kind}
    tool.update(over)
    return tool


@pytest.mark.parametrize("tool", [
    _server_tool("web_search_20250305", name="web_search", max_uses=3),
    _server_tool("web_fetch_20250910", name="web_fetch", max_uses=3),
    _server_tool("web_search", name="web_search"),
    _server_tool("code_execution_20250522", name="code_execution"),
    _server_tool("computer_20250124", name="computer", display_width_px=1024, display_height_px=768),
    _server_tool("text_editor_20250728", name="str_replace_based_edit_tool"),
    _server_tool("bash_20250124", name="bash"),
    _server_tool("mcp_toolset", mcp_server_name="docs"),
    _server_tool("mcp_20251125", name="docs", mcp_servers=[{"type": "url", "url": "https://example.invalid/mcp"}]),
    _server_tool("web_search_20250305", name="web_search", input_schema={"type": "object"}),   # no extra key: the TYPE alone refuses
    _server_tool("custom", name="t"),                                                        # a custom type without a schema
    {"type": "custom", "name": "t", "input_schema": {"type": "object"}, "allowed_callers": ["direct"]},
    {"name": "t", "input_schema": {"type": "object"}, "eager_input_streaming": {"delta": "auto"}},
])
def test_a_tool_that_is_not_a_plain_client_tool_is_refused(tool: dict[str, Any]) -> None:
    assert refusal(ok_body(tools=[tool])) == "tool"


def test_a_tool_missing_its_name_or_schema_is_refused() -> None:
    assert refusal(ok_body(tools=[{"name": "t"}])) == "tool"
    assert refusal(ok_body(tools=[{"input_schema": {"type": "object"}}])) == "tool"
    assert refusal(ok_body(tools=[{"name": "t", "input_schema": None}])) == "tool"


def test_a_tool_list_that_is_not_a_list_is_refused() -> None:
    assert refusal(ok_body(tools={"name": "t"})) == "tool"
    assert refusal(ok_body(tools=[{"name": "t", "input_schema": "object"}])) == "tool"   # the schema must be an object
    assert refusal(ok_body(tools="read_file")) == "tool"


def test_one_bad_tool_refuses_the_whole_request() -> None:
    good = {"name": "read_file", "description": "d", "input_schema": {"type": "object"}}
    assert refusal(ok_body(tools=[good, _server_tool("web_search_20250305", name="web_search")])) == "tool"


# ---------------------------------------------------------------- refused: url sources

@pytest.mark.parametrize("kind,media", [("image", "image/png"), ("document", "application/pdf")])
def test_a_url_source_is_refused_even_when_the_host_looks_harmless(kind: str, media: str) -> None:
    for url in ("https://example.invalid/a.png", "http://127.0.0.1:9/x", "https://192.0.2.10/a",
                "file:///etc/passwd", "s3://bucket/key"):
        block = {"type": kind, "source": {"type": "url", "url": url}}
        assert refusal(ok_body(messages=[{"role": "user", "content": [block]}])) == "source"


def test_a_url_source_is_found_in_any_message_and_any_depth() -> None:
    # an assistant turn, nested in a tool result's content list
    messages = [
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": [
                {"type": "image", "source": {"type": "url", "url": "https://example.invalid/a.png"}}]}]},
    ]
    assert refusal(ok_body(messages=messages)) == "source"


def test_a_source_object_without_a_type_is_refused() -> None:
    block = {"type": "image", "source": {"url": "https://example.invalid/a.png"}}
    assert refusal(ok_body(messages=[{"role": "user", "content": [block]}])) == "source"


def test_a_url_inside_an_input_schema_or_a_text_is_not_a_source() -> None:
    # only a SOURCE of type url is refused: text and schema strings are data to the model
    tool = {"name": "fetch", "input_schema": {"type": "object",
            "properties": {"u": {"type": "string", "format": "uri", "examples": ["https://x.invalid"]}}}}
    assert refusal(ok_body(tools=[tool])) is None
    assert refusal(ok_body(messages=[{"role": "user", "content": "see https://example.invalid"}])) is None


# ---------------------------------------------------------------- the smaller endpoints

def test_count_tokens_gets_the_same_check() -> None:
    assert model_relay.check_count_tokens_body(ok_body(), MODELS) is None
    assert model_relay.check_count_tokens_body(ok_body(model="other"), MODELS) == "model"
    assert model_relay.check_count_tokens_body(
        ok_body(mcp_servers=[]), MODELS) == "key:mcp_servers"


def test_a_message_content_is_a_string_or_a_list_of_blocks() -> None:
    assert refusal(ok_body(messages=[{"role": "user", "content": 7}])) == "shape:messages"
    assert refusal(ok_body(messages=[{"role": "user", "content": {"text": "x"}}])) == "shape:messages"
    assert refusal(ok_body(messages=[{"role": "user", "content": [1, True, None]}])) == "shape:messages"
    assert refusal(ok_body(messages=[{"role": "user", "content": [{"type": "text", "text": "a"},
                                                                   {"type": "text", "text": "b"}]}])) is None
    assert refusal(ok_body(messages=[{"role": "user", "content": ["a", {"type": "text", "text": "b"}]}])) == "shape:messages"
    assert refusal(ok_body(system=[{"type": "text", "text": "x"}, {"type": "text", "text": "y"}])) is None
