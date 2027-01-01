"""The model-only relay: the body check (easybutt0n-440, slice 1, design part 2).

The relay READS the body of /v1/messages before it passes it (design, point A).
The rule is an ALLOW list at every level; anything the check does not
positively recognise as allowed is refused, never cleaned:

* top-level keys, a fixed list;
* ``model``: one of the configured names, exactly, case and spaces significant;
* ``tools``: client tools only. A tool carries ``name`` and ``input_schema``
  and no key beyond a fixed list. A tool of a server type (web search, web
  fetch, code execution, computer use, an MCP toolset) has a ``type`` of its
  own or an extra key, so it fails here;
* no ``mcp_servers`` (it is simply not in the key list);
* no source of type ``url`` in any image or document, in any message, at any
  depth a content block can sit.

The check reads; it never changes the body. It answers a short reason or
None. It is total over any JSON value: it raises on nothing.
"""
from __future__ import annotations

from typing import Any

__all__ = ["TOP_LEVEL_KEYS", "TOOL_KEYS", "OUTPUT_CONFIG_KEYS",
           "check_messages_body", "check_count_tokens_body"]

# The top-level keys of an Anthropic Messages request that this relay passes.
TOP_LEVEL_KEYS = frozenset({
    "model", "max_tokens", "system", "messages", "tools", "tool_choice",
    "temperature", "top_p", "top_k", "stop_sequences", "stream", "metadata",
    "thinking", "output_config",
})
# ``output_config`` is allowed as exactly one thing: ``{"effort": <string>}``.
# The API also takes task budgets there (valid with a beta header only); those
# are refused, as is any other key.
OUTPUT_CONFIG_KEYS = frozenset({"effort"})
# The keys a client tool may carry. `type: "custom"` is the explicit form of
# a client tool. `description` and `cache_control` are documentation and
# caching. Nothing here can make the provider act outside the model.
TOOL_KEYS = frozenset({
    "name", "description", "input_schema", "type", "cache_control",
})
TOOL_TYPE = "custom"
# Where a content block can sit: the content of a message, and the content of
# a tool_result block (a list of blocks itself). Only ``image`` and
# ``document`` blocks carry a ``source``.
_SOURCE_BLOCKS = frozenset({"image", "document"})
_MAX_DEPTH = 64


def _is_object(value: Any) -> bool:
    return type(value) is dict


def _block_sources_are_local(block: Any, depth: int = 0) -> bool:
    """True when no image or document block at or under ``block`` has a
    source that is not a local one."""
    if depth > _MAX_DEPTH:
        return False
    if not _is_object(block):
        return True                     # not a block: a string, a number, a list handled by the caller
    if block.get("type") in _SOURCE_BLOCKS:
        source = block.get("source")
        if not _is_object(source):
            return False
        if source.get("type") != "base64":
            return False                # url, file, text-only content, or a type we do not know
        return True                     # a source has no blocks inside it
    content = block.get("content")
    if isinstance(content, list):
        return all(_block_sources_are_local(item, depth + 1) for item in content)
    return True


def _has_bad_source(value: Any, depth: int = 0) -> bool:
    """True when a url (or unknown) source is found anywhere in ``value``."""
    if depth > _MAX_DEPTH:
        return True
    if isinstance(value, list):
        return any(_has_bad_source(item, depth + 1) for item in value)
    if not _is_object(value):
        return False
    if value.get("type") in _SOURCE_BLOCKS:
        source = value.get("source")
        if not _is_object(source) or source.get("type") != "base64":
            return True
        return False                    # a source holds no blocks
    return any(_has_bad_source(item, depth + 1) for item in value.values())


def _tool_is_client_tool(tool: Any) -> bool:
    if not _is_object(tool):
        return False
    if "name" not in tool or not _is_object(tool.get("input_schema")):
        return False
    if not set(tool) <= TOOL_KEYS:
        return False
    if "type" in tool and tool["type"] != TOOL_TYPE:
        return False
    return True


def _is_blocks(value: Any) -> bool:
    """A content value the relay recognises: a string, or a list of blocks
    (objects with a type). A bare number or a nested list is not a block."""
    if isinstance(value, str):
        return True
    if not isinstance(value, list):
        return False
    return all(_is_object(item) and isinstance(item.get("type"), str) for item in value)


def _messages_are_well_formed(messages: Any) -> bool:
    """A non-empty list of objects that each carry a role and a content the
    relay recognises."""
    if not isinstance(messages, list) or not messages:
        return False
    for message in messages:
        if not _is_object(message) or not isinstance(message.get("role"), str):
            return False
        if not _is_blocks(message.get("content")):
            return False
    return True


def _positive_int(value: Any) -> bool:
    # bool is an int in Python: True is not a token count
    return type(value) is int and value > 0


def check_messages_body(body: Any, models: tuple[str, ...] | frozenset[str] | list[str]) -> str | None:
    """Why the relay refuses this /v1/messages body, or None when it passes it.

    ``models`` is the configured list of model names. An empty list refuses
    every model: the relay fails closed when it is not configured.
    """
    if not _is_object(body):
        return "shape"
    for key in body:
        if key not in TOP_LEVEL_KEYS:
            return "key:%s" % (key,)
    if "model" not in body or body["model"] not in tuple(models):
        return "model"
    if "max_tokens" not in body or not _positive_int(body["max_tokens"]):
        return "shape:max_tokens"
    if not _messages_are_well_formed(body.get("messages")):
        return "shape:messages"
    system = body.get("system")
    if system is not None and not _is_blocks(system):
        return "shape:system"
    tools = body.get("tools")
    if tools is not None:
        if not isinstance(tools, list) or not all(_tool_is_client_tool(tool) for tool in tools):
            return "tool"
    output_config = body.get("output_config")
    if output_config is not None and not (
            _is_object(output_config) and set(output_config) <= OUTPUT_CONFIG_KEYS
            and isinstance(output_config.get("effort"), str)):
        return "output_config"
    if _has_bad_source(body.get("messages")) or _has_bad_source(body.get("system")):
        return "source"
    return None


def check_count_tokens_body(body: Any, models: tuple[str, ...] | frozenset[str] | list[str]) -> str | None:
    """The same rule for /v1/messages/count_tokens, which takes the same body."""
    return check_messages_body(body, models)
