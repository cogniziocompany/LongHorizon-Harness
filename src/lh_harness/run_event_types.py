"""The harness-stamped run-event types and the guard that keeps them harness-only.

easybutt0n-450.  Two event types are written by the role harness itself:

* ``check_result`` -- one per role check the harness executes, carrying the
  role label the harness emitted, the command and the exit code.
* ``verification`` -- the completion authority's ruling on the attempt.

The run ledger (``<log_dir>/role_orchestration/events.jsonl``) is shared:
the manager loop, the queue launcher, the workspace supervisor and the web
API all append to it, and any process holding the run directory can too.  A
``verification`` record that a client or relay could write would let
anything forge the harness's ruling, so every ledger writer runs
``assert_event_type_is_not_reserved`` and refuses both types.  The harness's
own two emission sites go through ``manager._append_harness_event``, which
is the only path that does not.

This module has no imports on purpose: the launcher, the supervisor and the
manager all need the guard, and a shared leaf keeps that free of import
cycles.
"""

from __future__ import annotations

from typing import Any

CHECK_RESULT_EVENT = "check_result"
VERIFICATION_EVENT = "verification"
VERIFIED_STATE = "VERIFIED"
NOT_VERIFIED_STATE = "NOT_VERIFIED"
HARNESS_AUTHORITY = "harness"

# Both spellings a ledger record can carry for an event type (``event`` on
# the manager's schema-1 records, ``type`` on the schema-2 ones) are checked
# against this set.
RESERVED_HARNESS_EVENT_TYPES = frozenset({CHECK_RESULT_EVENT, VERIFICATION_EVENT})


class ReservedEventTypeError(ValueError):
    """A non-harness caller tried to write a harness-stamped event type."""


def normalized_event_type(event: Any) -> str:
    """The comparable spelling of an event type: trimmed, no ``type:`` prefix."""

    if event is None:
        return ""
    return str(event).strip().removeprefix("type:").strip()


def assert_event_type_is_not_reserved(event: Any) -> None:
    """Refuse the harness-stamped event types from a non-harness writer.

    Raises ``ReservedEventTypeError`` when ``event`` names ``check_result`` or
    ``verification``.  Callers pass the type they were asked to write AND,
    for writers that wrap a caller payload, the ``type`` inside that payload,
    so neither ledger envelope can smuggle one through.
    """

    name = normalized_event_type(event)
    if name in RESERVED_HARNESS_EVENT_TYPES:
        raise ReservedEventTypeError(
            f"{name!r} is stamped by the harness and cannot be written by a caller"
        )
