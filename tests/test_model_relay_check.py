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
    # the reason is the relay's own FIXED word, never the client's key name:
    # a key that holds a newline could otherwise forge a log line
    for unknown in ("mcp_servers", "container", "context_management", "betas", "citations",
                    "x\npassed method=/v1/models status=200"):
        assert refusal(ok_body(**{unknown: 1})) == "key"
    assert "mcp_servers" not in (refusal(ok_body(mcp_servers=[])) or "")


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

def test_count_tokens_has_its_own_rule_recorded_from_the_client() -> None:
    """Recorded from Claude Code 2.1.251: the client sends exactly messages,
    model and tools to /v1/messages/count_tokens, with no max_tokens and no
    system. The /v1/messages rule would refuse that (no max_tokens), so a
    long run would die at its first token count."""
    sent = {"model": "rfp-one", "messages": [{"role": "user", "content": "count me"}],
            "tools": [{"name": "t", "input_schema": {"type": "object"}}]}
    assert model_relay.check_count_tokens_body(sent, MODELS) is None
    assert model_relay.check_messages_body(sent, MODELS) == "shape:max_tokens"   # the other rule refuses it
    assert model_relay.check_count_tokens_body({k: v for k, v in sent.items() if k != "tools"}, MODELS) is None
    assert model_relay.check_count_tokens_body(sent, models=()) == "model"
    assert model_relay.check_count_tokens_body(dict(sent, model="other"), MODELS) == "model"
    # nothing else is a key there, not even one the messages route takes
    for extra in ("max_tokens", "system", "thinking", "stream", "mcp_servers", "metadata"):
        assert model_relay.check_count_tokens_body(dict(sent, **{extra: 1}), MODELS) == "key", extra
    assert model_relay.check_count_tokens_body(dict(sent, messages=[]), MODELS) == "shape:messages"
    assert model_relay.check_count_tokens_body(dict(sent, tools=[{"type": "web_search_20250305"}]), MODELS) == "tool"
    bad_source = dict(sent, messages=[{"role": "user", "content": [
        {"type": "image", "source": {"type": "url", "url": "https://example.invalid/x"}}]}])
    assert model_relay.check_count_tokens_body(bad_source, MODELS) == "source"


def test_a_message_content_is_a_string_or_a_list_of_blocks() -> None:
    assert refusal(ok_body(messages=[{"role": "user", "content": 7}])) == "shape:messages"
    assert refusal(ok_body(messages=[{"role": "user", "content": {"text": "x"}}])) == "shape:messages"
    assert refusal(ok_body(messages=[{"role": "user", "content": [1, True, None]}])) == "shape:messages"
    assert refusal(ok_body(messages=[{"role": "user", "content": [{"type": "text", "text": "a"},
                                                                   {"type": "text", "text": "b"}]}])) is None
    assert refusal(ok_body(messages=[{"role": "user", "content": ["a", {"type": "text", "text": "b"}]}])) == "shape:messages"
    assert refusal(ok_body(system=[{"type": "text", "text": "x"}, {"type": "text", "text": "y"}])) is None


# ---------------------------------------------------------------- the strict parse (repair 1c)

def _deep(depth: int) -> bytes:
    return (b'{"model":"rfp-one","max_tokens":8,"messages":[{"role":"user","content":"hi"}],'
            b'"metadata":' + b"[" * depth + b"0" + b"]" * depth + b"}")


@pytest.mark.parametrize("label,raw", [
    ("duplicate key at the top", b'{"model":"rfp-one","model":"rfp-two","max_tokens":8,'
                                 b'"messages":[{"role":"user","content":"hi"}]}'),
    ("duplicate tools, server tool first", b'{"model":"rfp-one","max_tokens":8,'
                                           b'"messages":[{"role":"user","content":"hi"}],'
                                           b'"tools":[{"type":"web_search_20250305","name":"web_search"}],'
                                           b'"tools":[{"name":"local_read","input_schema":{"type":"object"}}]}'),
    ("duplicate key nested", b'{"a":{"b":{"c":1,"c":2}}}'),
    ("duplicate key inside an array", b'{"a":[{"x":1,"x":2}]}'),
    ("duplicate key by escape", b'{"a":1,"\\u0061":2}'),
    ("NaN", b'{"a":NaN}'),
    ("Infinity", b'{"a":Infinity}'),
    ("-Infinity", b'{"a":-Infinity}'),
    ("a float that overflows", b'{"a":1e999}'),
    ("depth 32", _deep(32)),
    ("depth 1200", _deep(1200)),
    ("depth 200000", _deep(200000)),
    ("not utf-8", b'{"a":"\xe9"}'),
    ("a lone high surrogate", b'{"a":"\\ud800"}'),
    ("a lone low surrogate", b'{"a":"\\udc00"}'),
    ("not json", b"not json at all"),
    ("empty", b""),
    ("an int too long to be a token count", b'{"a":' + b"9" * 4301 + b"}"),
])
def test_the_parse_refuses_what_another_consumer_could_read_differently(label: str, raw: bytes) -> None:
    with pytest.raises(model_relay.BodyError) as seen:
        model_relay.parse_body(raw)
    reason = str(seen.value)
    assert reason in ("duplicate key", "not a number: NaN", "not a number: Infinity",
                      "not a number: -Infinity", "not a number", "too deep", "not utf-8", "not json"), label


@pytest.mark.parametrize("label,raw,want", [
    ("depth 31", _deep(31), {"metadata": None}),
    ("a valid surrogate pair", b'{"a":"\\ud83d\\ude00"}', {"a": "\U0001F600"}),
    ("a pair in a key", b'{"\\ud83d\\ude00":1}', {"\U0001F600": 1}),
    ("an escaped backslash before ud800 is text", b'{"a":"\\\\ud800"}', {"a": "\\ud800"}),
    ("brackets inside a string are not levels", b'{"a":"[[[[[]]]]]"}', {"a": "[[[[[]]]]]"}),
    ("a four-byte utf-8 character", '{"a":"\u4e2d\u6587"}'.encode(), {"a": "\u4e2d\u6587"}),
    ("a float in range", b'{"a":1e308}', {"a": 1e308}),
    ("an int at the limit", b'{"a":' + b"9" * 4300 + b"}", {"a": int("9" * 4300)}),
])
def test_the_parse_passes_what_is_unambiguous(label: str, raw: bytes, want: dict) -> None:
    got = model_relay.parse_body(raw)
    if "metadata" in want:
        assert isinstance(got, dict) and "metadata" in got
    else:
        assert got == want, label


def test_the_depth_is_counted_without_recursing() -> None:
    # a body far deeper than the interpreter's own limit is refused by the
    # relay's rule, before the parser is asked to build anything
    import sys
    with pytest.raises(model_relay.BodyError) as seen:
        model_relay.parse_body(_deep(sys.getrecursionlimit() * 20))
    assert str(seen.value) == "too deep"


def test_serialise_is_the_relays_own_bytes_and_never_nan() -> None:
    value = model_relay.parse_body(b'{ "model" : "rfp-one", "max_tokens": 8, "messages": '
                                   b'[{"role":"user","content":"h\\u0069"}] }')
    out = model_relay.serialise(value)
    assert out == b'{"model":"rfp-one","max_tokens":8,"messages":[{"role":"user","content":"hi"}]}'
    assert b"\\u" not in out and b" " not in out                 # compact, the relay's own form
    with pytest.raises(ValueError):
        model_relay.serialise({"a": float("nan")})             # cannot happen after the parse; still refused


# ---------------------------------------------------------------- sources: the list of what passes (repair 1c)

@pytest.mark.parametrize("label,block", [
    ("a url beside a base64 source", {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aQ=="},
                                      "content": [{"type": "document", "source": {"type": "url", "url": "https://example.invalid/x"}}]}),
    ("a url under an extra key of an accepted image", {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aQ=="},
                                                       "extra": {"source": {"type": "url", "url": "https://example.invalid/x"}}}),
    ("a file source", {"type": "document", "source": {"type": "file", "file_id": "file_123"}}),
    ("a bare file_id", {"type": "document", "source": {"file_id": "file_123"}}),
    ("a source with no type", {"type": "document", "source": {"url": "https://example.invalid/x"}}),
    ("a source of an unknown type", {"type": "image", "source": {"type": "bytes", "data": "aQ=="}}),
    ("a base64 source that also names a url", {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aQ==", "url": "https://example.invalid/x"}}),
    ("a base64 source with a file_id beside it", {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aQ==", "file_id": "file_1"}}),
    ("a source that is a string", {"type": "image", "source": "https://example.invalid/x.png"}),
    ("an image block with no source at all", {"type": "image"}),
    ("a url inside a tool_result content", {"type": "tool_result", "tool_use_id": "t1", "content": [
        {"type": "document", "source": {"type": "url", "url": "https://example.invalid/x"}}]}),
    ("a url in the system blocks", None),
])
def test_a_source_not_on_the_list_is_refused_at_any_depth(label: str, block: dict) -> None:
    if block is None:
        body = ok_body(system=[{"type": "document", "source": {"type": "url", "url": "https://example.invalid/x"}}])
    elif block["type"] == "tool_result":
        body = ok_body(messages=[{"role": "user", "content": "hi"},
                                 {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "t", "input": {}}]},
                                 {"role": "user", "content": [block]}])
    else:
        body = ok_body(messages=[{"role": "user", "content": [block]}])
    # repair 1g: a block with a key of no kind is refused by the BLOCK rule
    # first (point 3), so those two cases answer ``shape:messages``; every
    # other case still reaches the source walk.
    want = "shape:messages" if label.startswith(("a url beside", "a url under")) else "source"
    assert refusal(body) == want, (label, refusal(body))


def test_the_list_of_allowed_source_types_is_exactly_base64_and_text() -> None:
    assert model_relay.SOURCE_TYPES == frozenset({"base64", "text"})
    base64_block = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aQ=="}}
    text_block = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "hello"}}
    assert refusal(ok_body(messages=[{"role": "user", "content": [base64_block, text_block]}])) is None
    assert model_relay.SOURCE_KEYS == frozenset({"type", "media_type", "data"})


# ---------------------------------------------------------------- repair 1d: total over ANY JSON value

@pytest.mark.parametrize("label,block", [
    ("a list as the type of a nested object", {"type": "text", "text": "ok", "nested": {"type": []}}),
    ("an object as the type of a nested object", {"type": "text", "text": "ok", "nested": {"type": {}}}),
    ("a list as the type of a source", {"type": "document", "source": {"type": []}}),
    ("an object as the type of a source", {"type": "image", "source": {"type": {}}}),
    ("a number as the type of a block", {"type": 7, "text": "ok"}),
    ("a list as the type of a block", {"type": ["text"], "text": "ok"}),
    ("null as the type of a block", {"type": None, "text": "ok"}),
    ("a list as the type under the system", {"type": "text", "text": "ok", "x": [{"type": []}]}),
    ("a list as the type inside a tool_result content",
     {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "ok", "n": {"type": []}}]}),
    ("a list as the type under a source key inside a tool_result content",
     {"type": "tool_result", "tool_use_id": "t1",
      "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA", "n": {"type": []}}}]}),
])
def test_a_type_that_is_no_string_is_refused_never_hashed(label: str, block: dict) -> None:
    """The checker never raises on a parsed value: a type that is no string
    is answered with a refusal, at any depth inside content. A top-level
    block is caught by the block rule first (``shape:messages``); a nested
    one by the walk (``source``). Either way: refused, never hashed."""
    if block["type"] == "tool_result":
        body = ok_body(messages=[{"role": "user", "content": "hi"},
                                 {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "t", "input": {}}]},
                                 {"role": "user", "content": [block]}])
    elif "x" in block:
        body = ok_body(system=[block])
    else:
        body = ok_body(messages=[{"role": "user", "content": [block]}])
    # repair 1g (point 3): a key of no kind on a block is the BLOCK rule's
    # refusal, and that rule comes first (``shape:messages``, or
    # ``shape:system`` under the system), at ANY depth of content: a
    # tool_result's content is walked by the same block rule. A bad type
    # under a key the block may carry is still the walk's (``source``).
    # WHICH fixed word answers is not this test's subject (the block-rule tests
    # pin it); that ONE of the fixed words answers, and nothing raises, is.
    assert refusal(body) in ("source", "shape:messages", "shape:system"), (label, refusal(body))


def test_a_type_that_is_no_string_is_refused_on_the_socket_path_too() -> None:
    """The value the reviewer sent: it parses strictly, then the check answers
    a reason instead of raising. Through parse -> check -> serialise, nothing
    raises, so the handler thread always ends with an answer."""
    raw = (b'{"model":"rfp-one","max_tokens":8,"messages":[{"role":"user","content":'
           b'[{"type":"text","text":"ok","nested":{"type":[]}}]}]}')
    document = model_relay.parse_body(raw)
    # repair 1g: ``nested`` is a key of no kind on a text block -> the block rule
    assert model_relay.check_messages_body(document, MODELS) == "shape:messages"
    document = model_relay.parse_body(b'{"model":"rfp-one","max_tokens":8,"messages":'
                                      b'[{"role":"user","content":[{"type":"document","source":{"type":{}}}]}]}')
    assert model_relay.check_messages_body(document, MODELS) == "source"


def test_the_only_membership_test_on_a_value_guards_the_type_first() -> None:
    """Every value of the fuzz below goes through ``_is_one_of`` or through a
    comparison by ``==``: no set or dict in this module is ever asked to hash
    a parsed value."""
    assert model_relay._is_one_of("base64", model_relay.SOURCE_TYPES) is True
    for value in ([], {}, 1, 1.5, True, False, None, ("base64",)):
        assert model_relay._is_one_of(value, model_relay.SOURCE_TYPES) is False, value


def _fuzz_values(count: int) -> list[Any]:
    """``count`` generated JSON values: built from a fixed seed, so a failure
    repeats. Scalars, strings that look like keys, lists and objects of
    every generated thing, nested to the depth limit and past it."""
    import random
    rng = random.Random(20270101)
    words = ["model", "type", "source", "content", "messages", "input", "text", "base64", "url",
             "tool_use", "image", "document", "rfp-one", "", "a,b", "\u00e9", "\\" , "\n", "x" * 300]
    scalars: list[Any] = [None, True, False, 0, 1, -1, 1.5, 1e308, 1e-308]

    def gen(depth: int) -> Any:
        kind = rng.randrange(10 if depth < 6 else 4)
        if kind <= 1:
            return rng.choice(scalars)
        if kind == 2:
            return rng.choice(words)
        if kind == 3:
            return rng.choice([float(rng.randrange(-10**6, 10**6)) / 1000.0, rng.randrange(-10**12, 10**12)])
        if kind == 4:                                           # a list of anything
            return [gen(depth + 1) for _ in range(rng.randrange(0, 4))]
        if kind == 5:                                           # an object with key-like names
            return {rng.choice(words): gen(depth + 1) for _ in range(rng.randrange(0, 5))}
        if kind == 6:                                           # a block-like object, type off the list
            return {"type": gen(depth + 1), "text": gen(depth + 1), "source": gen(depth + 1)}
        if kind == 7:                                           # a source-like object
            return {"type": rng.choice(["base64", "text", "url", [], {}, 3, None]),
                    "media_type": gen(depth + 1), "data": gen(depth + 1)}
        if kind == 8:                                           # a message-like object
            return {"role": rng.choice(["user", "assistant", [], 1, None]), "content": gen(depth + 1)}
        return {"type": "tool_use", "id": "t1", "name": "t", "input": gen(depth + 1)}

    out: list[Any] = []
    for index in range(count):
        if index % 7 == 0:                                      # every seventh: a bare value
            out.append(gen(0))
        elif index % 7 == 1:                                    # a whole body shape around it
            out.append({"model": rng.choice(["rfp-one", "other", [], 1]), "max_tokens": rng.choice([8, 0, -1, True, "8", []]),
                        "messages": gen(1), "system": gen(1), "tools": gen(1)})
        else:
            out.append(ok_body(messages=[{"role": "user", "content": gen(1)}], system=gen(1)))
    return out


FUZZ_COUNT = 3000


def test_the_check_is_total_over_generated_json_values() -> None:
    """A few thousand generated JSON values, through the strict parse and the
    check (and, for a passing one, the serialisation): never an exception,
    always an answer - None or a short str."""
    import json as _json
    values = _fuzz_values(FUZZ_COUNT)
    assert len(values) == FUZZ_COUNT
    answered = 0
    passed = 0
    for value in values:
        raw = _json.dumps(value, allow_nan=False).encode("utf-8")
        try:
            document = model_relay.parse_body(raw)
        except model_relay.BodyError as exc:
            assert isinstance(str(exc), str)                    # the parse answered too
            continue
        reason = model_relay.check_messages_body(document, MODELS)
        assert reason is None or (isinstance(reason, str) and reason), repr(reason)[:80]
        answered += 1
        if reason is None:
            passed += 1
            out = model_relay.serialise(document)
            assert isinstance(out, bytes)
    # the generator produces both kinds in number, so the test proves both branches
    assert answered == FUZZ_COUNT
    assert passed > 0 and passed < FUZZ_COUNT, passed
