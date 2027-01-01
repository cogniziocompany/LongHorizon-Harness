"""The model-only relay: the body check (easybutt0n-440, slice 1, design part 2).

The relay READS the body of /v1/messages before it passes it (design, point A)
and it passes its OWN serialisation of what it read, never the bytes it got.
The rule is an ALLOW list at every level; anything the check does not
positively recognise as allowed is refused, never cleaned:

* the parse is strict: a key twice at any level is refused, nesting deeper
  than ``MAX_DEPTH`` is refused, NaN and Infinity are refused, only UTF-8 is
  decoded, and the body is one JSON object;
* top-level keys, a fixed list;
* ``model``: one of the configured names, exactly, case and spaces significant;
* ``tools``: client tools only. A tool carries ``name`` and ``input_schema``
  and no key beyond a fixed list. A tool of a server type (web search, web
  fetch, code execution, computer use, an MCP toolset) has a ``type`` of its
  own or an extra key, so it fails here;
* no ``mcp_servers`` (it is simply not in the key list);
* a ``source`` is only ``base64`` or ``text``, and it is checked at EVERY
  depth: the walk visits every member of every object, so a url or file
  source cannot sit beside an accepted one.

The check reads; it never changes the value. It answers a short reason or
None. It is total over any JSON value: it raises on nothing.
"""
from __future__ import annotations

import json
from typing import Any

__all__ = ["TOP_LEVEL_KEYS", "TOOL_KEYS", "OUTPUT_CONFIG_KEYS", "SOURCE_TYPES", "MAX_DEPTH",
           "SOURCE_KEYS",
           "BodyError", "parse_body", "serialise", "check_messages_body", "check_count_tokens_body"]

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
_CLIENT_TOOL_TYPES = frozenset({TOOL_TYPE})
# Where a content block can sit: the content of a message, and the content of
# a tool_result block (a list of blocks itself). Only ``image`` and
# ``document`` blocks carry a ``source``, and they must carry one.
_SOURCE_BLOCKS = frozenset({"image", "document"})
# The one block type whose ``input`` is not walked for sources (the worker's
# own data). Named as a set so its test goes through ``_is_one_of`` too.
_TOOL_USE = frozenset({"tool_use"})
# The source types this relay passes, and no other: content the worker already
# holds. url and file make the provider fetch or look up something the relay
# has not seen, so they are refused. This is the whole list of what passes.
SOURCE_TYPES = frozenset({"base64", "text"})
# What each allowed source type may carry: its type, its media type and the
# content itself. No key of a source names a location.
SOURCE_KEYS = frozenset({"type", "media_type", "data"})
MAX_DEPTH = 32


class BodyError(ValueError):
    """The body could not be read as one strict JSON value. ``code`` is a
    fixed word; the message carries nothing of the body."""


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: set[str] = set()
    for key, _value in pairs:
        if key in seen:
            raise BodyError("duplicate key")
        seen.add(key)
    return dict(pairs)


def _constant(name: str) -> Any:
    raise BodyError("not a number: " + ("NaN" if name == "NaN" else name))


def _float(text: str) -> float:
    # a literal that overflows the double range (1e999) is not a JSON number
    value = float(text)
    if value != value or value in (_INF, -_INF):
        raise BodyError("not a number")
    return value


_INF = float("inf")
# CPython refuses an int literal of more than 4300 digits with a ValueError of
# its own; the relay refuses it a little earlier, by a number it names.
MAX_INT_DIGITS = 4300


def _int(text: str) -> int:
    if len(text.lstrip("-")) > MAX_INT_DIGITS:
        raise BodyError("not a number")
    return int(text)




def _hex4(text: str) -> int | None:
    """The value of four hex digits, or None when they are not four hex digits."""
    if len(text) != 4 or not all(c in "0123456789abcdefABCDEF" for c in text):
        return None
    return int(text, 16)


def _scan_text(text: str) -> tuple[int, bool]:
    """One pass over a JSON text, building nothing. Answers (deepest bracket
    nesting, holds a lone surrogate escape).

    A string is walked escape by escape, so a bracket inside it is not a level
    and an escaped backslash before ``ud800`` is not a surrogate escape. No
    recursion: the answer bounds what the parser will be asked to build. A
    text the parser will refuse for its escapes anyway (a bad \\u) is left to
    the parser: it answers "not json"."""
    depth = 0
    deepest = 0
    lone = False
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\":
                    if text[i + 1:i + 2] == "u":
                        code = _hex4(text[i + 2:i + 6])
                        if code is None:
                            i += 6
                            continue
                        if 0xD800 <= code <= 0xDBFF:
                            low = _hex4(text[i + 8:i + 12]) if text[i + 6:i + 8] == "\\u" else None
                            if low is not None and 0xDC00 <= low <= 0xDFFF:
                                i += 12                  # the pair is one character: skip both
                                continue
                            lone = True
                        elif 0xDC00 <= code <= 0xDFFF:
                            lone = True                  # a low one with no high one before it
                        i += 6
                        continue
                    i += 2
                    continue
                i += 1
            i += 1
            continue
        if c in "[{":
            depth += 1
            if depth > deepest:
                deepest = depth
        elif c in "]}":
            depth -= 1
        i += 1
    return deepest, lone


def parse_body(raw: bytes) -> Any:
    """Read ``raw`` as one JSON value, strictly.

    Refused: not UTF-8; not JSON; a key twice at any level; NaN or Infinity
    or a number that overflows; nesting deeper than MAX_DEPTH; a lone
    surrogate escape. Raises ``BodyError`` with a fixed code. The depth and
    the surrogates are read before anything is built, so a deep body never
    makes the parser recurse."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise BodyError("not utf-8") from None
    deepest, lone = _scan_text(text)
    if deepest > MAX_DEPTH:
        raise BodyError("too deep")
    if lone:
        raise BodyError("not utf-8")
    try:
        value = json.loads(text, object_pairs_hook=_pairs, parse_constant=_constant,
                            parse_float=_float, parse_int=_int)
    except BodyError:
        raise
    except RecursionError:
        raise BodyError("too deep") from None
    except ValueError:
        raise BodyError("not json") from None
    return value


def serialise(value: Any) -> bytes:
    """The relay's own serialisation of the value it checked: compact, UTF-8,
    ASCII-safe, and no NaN or Infinity can be in it (the parse refused them)."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("utf-8")


def _is_object(value: Any) -> bool:
    return type(value) is dict


def _is_one_of(value: Any, allowed: frozenset[str]) -> bool:
    """``value`` is a string AND one of ``allowed``. The ONLY membership test
    on a parsed value in this module: a list or an object is compared with
    ``==`` by ``in`` on a set only after it is hashed, so a non-string is
    answered here before any hash is taken. Total over any JSON value."""
    return isinstance(value, str) and value in allowed


def _source_is_allowed(source: Any) -> bool:
    """A ``source`` value: one object whose type is on the list and whose keys
    are only the ones a source of that type carries. Nothing here names a
    location, so nothing can make the provider fetch or look up a thing."""
    if not _is_object(source):
        return False
    if not _is_one_of(source.get("type"), SOURCE_TYPES):
        return False
    return set(source) <= SOURCE_KEYS


def _content_has_bad_source(content: Any, depth: int = 0) -> bool:
    """The source rule over one CONTENT value (a message's content, the
    system, a tool_result's content): a string, or blocks.

    At any depth inside content, EVERY member of every object is visited, so
    an accepted block does not stop the walk and nothing can hide under a
    sibling key of a source. A ``source`` MEMBER on any object here is read
    as a source, typed or not. The one thing not walked is a tool_use block's
    ``input``: that is the worker's own data and makes the provider fetch
    nothing. A block with neither source nor content still has its members
    visited."""
    if depth > MAX_DEPTH:
        return True
    if isinstance(content, list):
        return any(_content_has_bad_source(item, depth + 1) for item in content)
    if not _is_object(content):
        return False
    if "source" in content:
        if not _source_is_allowed(content["source"]):
            return True
    elif _is_one_of(content.get("type"), _SOURCE_BLOCKS):
        return True                               # an image or a document with no source at all
    if "type" in content and not isinstance(content["type"], str):
        return True                               # a type that is no string is refused, never hashed
    is_tool_use = _is_one_of(content.get("type"), _TOOL_USE)
    for key, item in content.items():
        if is_tool_use and key == "input":
            continue                                   # the worker's own data, not content
        if key == "source":
            continue                                   # read above, as a source
        if _content_has_bad_source(item, depth + 1):
            return True
    return False


def _has_bad_source(body: Any) -> bool:
    """The source rule over a whole body: every message's content and the
    system, each as content."""
    for message in body.get("messages") or ():
        if _is_object(message) and _content_has_bad_source(message.get("content")):
            return True
    system = body.get("system")
    if system is not None and _content_has_bad_source(system):
        return True
    return False


def _tool_is_client_tool(tool: Any) -> bool:
    if not _is_object(tool):
        return False
    if "name" not in tool or not _is_object(tool.get("input_schema")):
        return False
    if not set(tool) <= TOOL_KEYS:
        return False
    if "type" in tool and not _is_one_of(tool["type"], _CLIENT_TOOL_TYPES):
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
            return "key"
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
    if _has_bad_source(body):
        return "source"
    return None


def check_count_tokens_body(body: Any, models: tuple[str, ...] | frozenset[str] | list[str]) -> str | None:
    """The same rule for /v1/messages/count_tokens, which takes the same body."""
    return check_messages_body(body, models)
