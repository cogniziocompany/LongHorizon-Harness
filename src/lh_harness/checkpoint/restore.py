"""R1 (eb174-restore-20261229): trusted base-plus-delta restoration (T4.3 slice).

Local, pure, single-attempt restoration: :func:`restore_checkpoint` takes the
raw base checkpoint document, a list/tuple of raw delta documents and the
authenticated RAW trusted handoff mapping, validates the whole chain with
:func:`validate_chain` (every digest -- content, self, predecessor and
terminal -- is recomputed, never trusted from a carried field), and
materializes the full restored state: a deep copy of the checkpoint state
with the validated deltas applied in exactly the sequence order
``validate_chain`` used (dotted-path changes and explicit removals; omission
means unchanged; removing an absent optional leaf is a no-op; a path that
traverses a scalar fails).  The result is bound to the destination handoff:
``task`` / ``revision`` / ``config`` / ``cursor`` are checked against the
trusted scope, config-in-force, accepted schema versions and epoch-in-force
-- never against an occurrence, a checkpoint claim or a caller label.  For an
active attempt ``task``, ``revision`` and ``config`` are immutable across
deltas: a delta that changes or removes them (or any descendant), even to
restore the old value later, refuses at the offending delta.

R1 is a library-local, single-attempt restore: it carries no runtime
authority, no multi-process guarantee and no Fleet guarantee.  The module is
pure -- no I/O, no network, no clock, no cache, no global state, no database,
no route, no acknowledgement, no content fetch and no reference resolution.

Fail-closed: every refusal raises :class:`IncompleteContext`.  No partial
context is ever returned, no raw ``KeyError`` / ``TypeError`` /
``AttributeError`` leaks, and no state or config value appears in an error
message.  The raw inputs are deep-copied before anything reads them further;
they are never mutated, never JSON-round-tripped, and a refused source
document stays value-for-value unchanged.  The returned ``state`` / ``cursor``
/ ``scope`` are independent deep copies: mutating them never touches an input
or a later result.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .manifest import (
    ChainSummary,
    IncompleteContext,
    TrustedHandoff,
    canonical_bytes,
    require_mandatory,
    validate_chain,
)

_MISSING = object()

#: The three binding objects that are immutable across deltas for an active
#: attempt: a delta may not change or remove them or any descendant,
#: including a change that a later delta restores.
_IMMUTABLE_STATE_FIELDS: tuple[str, ...] = ("task", "revision", "config")

_CHECKPOINT_REQUIRED_KEYS: tuple[str, ...] = (
    "checkpoint_id",
    "sequence",
    "state",
    "cursor",
    "digest",
)
_CURSOR_REQUIRED_KEYS: tuple[str, ...] = ("scope", "position", "epoch")
_REVISION_REQUIRED_KEYS: tuple[str, ...] = (
    "policy_revision",
    "schema_version",
    "source_revision",
)


@dataclass(frozen=True)
class _TrustedFacts:
    """The trusted destination facts, taken only from the handoff."""

    scope: Mapping[str, Any]
    required_state_schemas: Mapping[str, Mapping[str, Any]]
    config_in_force: Mapping[str, Any]
    accepted_schema_versions: list[str]
    epoch_in_force: int


@dataclass(frozen=True)
class RestoredContext:
    """The restored result of one trusted base-plus-delta restore.

    Exactly four fields: ``state`` (the deep-copied full restored state
    dict), ``cursor`` (the deep-copied checkpoint cursor), ``scope`` (the
    deep copy of the trusted handoff scope -- the explicit destination
    scope/revision binding) and ``chain`` (the actual ``ChainSummary``
    returned by ``validate_chain``).  R1 is a local, pure, single-attempt
    restoration; this object carries no runtime authority, no multi-process
    guarantee and no Fleet guarantee.
    """

    state: Mapping[str, Any]
    cursor: Mapping[str, Any]
    scope: Mapping[str, Any]
    chain: ChainSummary


def restore_checkpoint(
    checkpoint: Mapping[str, Any],
    deltas: Sequence[Any],
    *,
    trusted_handoff: Mapping[str, Any],
) -> RestoredContext:
    """Restore a trusted base plus ordered deltas, bound to the handoff.

    ``checkpoint`` is the raw base checkpoint document (a mapping); ``deltas``
    a list or tuple of raw delta documents (an empty list or tuple is a valid
    zero-delta restore); ``trusted_handoff`` the authenticated RAW handoff
    mapping -- the document from which ``TrustedHandoff.from_document`` is
    constructed, which must also carry ``config_in_force``,
    ``accepted_schema_versions`` and ``epoch_in_force``.  A typed
    ``TrustedHandoff`` object is not an accepted argument.

    The raw inputs are normalized and deep-copied FIRST; ``validate_chain``
    then runs on exactly those copied documents with the handoff built from
    the copied raw document, and every digest is recomputed, never trusted.
    The validated order (deltas sorted by sequence) is then applied to a deep
    copy of the checkpoint state; after every delta the full state is re-checked
    for the trusted task/revision/config/cursor binding and the mandatory
    schemas, and the immutable binding objects are compared with their
    pre-delta values.

    R1: local, pure, single-attempt restoration -- no runtime authority, no
    multi-process or Fleet guarantee.

    Raises:
        IncompleteContext: on any incomplete, untrusted, malformed or
            unbound chain.  No partial context is returned, no caller value
            is mutated, and no state or config value appears in the message.
    """
    try:
        return _restore(checkpoint, deltas, trusted_handoff)
    except IncompleteContext:
        raise
    except Exception as exc:  # noqa: BLE001 - a caller's object may raise anything when it is read
        kind = type(exc).__name__
    # Outside the handler: the caller's error, and a value in its text, is not carried along.
    raise IncompleteContext(f"restoration is incomplete ({kind})")


def _restore(checkpoint: Any, deltas: Any, trusted_handoff: Any) -> RestoredContext:
    base_copy, delta_copies, handoff_copy = _normalize_documents(
        checkpoint, deltas, trusted_handoff
    )
    facts = _require_trusted_facts(handoff_copy)
    _require_binding(base_copy["state"], base_copy["cursor"], facts)
    chain = validate_chain(
        base_copy,
        delta_copies,
        handoff=TrustedHandoff.from_document(handoff_copy),
    )
    state = copy.deepcopy(base_copy["state"])
    cursor = copy.deepcopy(base_copy["cursor"])
    # The trusted mandatory schemas run against the FULL baseline and the
    # FULL state after every delta, in addition to validate_chain's
    # mandatory-only projection checks.
    require_mandatory(state, facts.required_state_schemas)
    for document in sorted(delta_copies, key=lambda item: item["sequence"]):
        before = {
            field: copy.deepcopy(state.get(field))
            for field in _IMMUTABLE_STATE_FIELDS
        }
        _apply_delta(state, document)
        _require_immutable_unchanged(before, state)
        _require_binding(state, cursor, facts)
        require_mandatory(state, facts.required_state_schemas)
    return RestoredContext(
        state=state,
        cursor=cursor,
        scope=copy.deepcopy(facts.scope),
        chain=chain,
    )


# --------------------------------------------------------------------------
# normalization: type checks by name, deep copies, canonical scan
# --------------------------------------------------------------------------


def _normalize_documents(
    checkpoint: Any, deltas: Any, trusted_handoff: Any
) -> tuple[Any, list[Any], Any]:
    """Validate the raw argument types by name; return deep copies only."""
    if not isinstance(checkpoint, Mapping):
        raise IncompleteContext("checkpoint must be a raw mapping document")
    for key in _CHECKPOINT_REQUIRED_KEYS:
        if key not in checkpoint:
            raise IncompleteContext(f"checkpoint is missing {key}")
    sequence = checkpoint.get("sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool):
        raise IncompleteContext("checkpoint sequence must be an integer")
    if not isinstance(deltas, (list, tuple)):
        raise IncompleteContext("deltas must be a list or tuple of raw delta documents")
    for index, member in enumerate(deltas):
        if not isinstance(member, Mapping):
            raise IncompleteContext(f"delta {index} must be a raw mapping document")
        if "delta_id" not in member:
            raise IncompleteContext(f"delta {index} is missing delta_id")
        _require_delta_member(member, index)
    if not isinstance(trusted_handoff, Mapping):
        raise IncompleteContext(
            "trusted_handoff must be the raw handoff mapping, "
            "not a TrustedHandoff object"
        )
    base_copy = _canonical_copy(checkpoint, "checkpoint")
    delta_copies = [
        _canonical_copy(member, f"delta {index}") for index, member in enumerate(deltas)
    ]
    return base_copy, delta_copies, _canonical_copy(trusted_handoff, "trusted handoff")


def _require_delta_member(document: Mapping[str, Any], index: int) -> None:
    """A delta document's own field rules, checked by name."""
    if not isinstance(document.get("delta_id"), str) or not document["delta_id"]:
        raise IncompleteContext(f"delta {index} delta_id must be a nonempty string")
    if not isinstance(document.get("sequence"), int) or isinstance(
        document.get("sequence"), bool
    ):
        raise IncompleteContext(f"delta {index} sequence must be an integer")
    for key in ("base_checkpoint_id", "predecessor_digest"):
        if not isinstance(document.get(key), str):
            raise IncompleteContext(f"delta {index} {key} must be a string")
    if "changes" in document and not isinstance(document["changes"], Mapping):
        raise IncompleteContext(f"delta {index} changes must be a mapping")
    changes = document.get("changes")
    if changes is not None:
        for key in changes:
            if not isinstance(key, str):
                raise IncompleteContext(f"delta {index} changes keys must be strings")
        # The digest sorts the keys, so it can not tell which of ``a`` and
        # ``a.b`` was written last: one digest would restore two states.
        if any(f"{key}.".startswith(f"{other}.") for key in changes for other in changes if key != other):
            raise IncompleteContext(f"delta {index} changes paths contain each other")
    if "removals" in document:
        removals = document["removals"]
        if not isinstance(removals, (list, tuple)):
            raise IncompleteContext(f"delta {index} removals must be a list or tuple")
        for member in removals:
            if not isinstance(member, str) or not all(member.split(".")):
                raise IncompleteContext(
                    f"delta {index} removals must carry nonempty dotted paths"
                )


def _canonical_copy(document: Any, name: str) -> Any:
    """A deep copy; what can not be copied, read to its end or written as canonical JSON refuses."""
    try:
        copied = copy.deepcopy(document)
        _require_string_keys(copied)
        canonical_bytes(copied)
        return copied
    except IncompleteContext:
        raise
    except Exception as exc:  # noqa: BLE001 - a lock, a generator, a cycle, endless nesting
        kind = type(exc).__name__
    raise IncompleteContext(f"{name} is not a canonical document ({kind})")


def _same(left: Any, right: Any) -> bool:
    """Equal as documents: ``1``, ``1.0`` and ``True`` are three different values."""
    return canonical_bytes(left) == canonical_bytes(right)


def _require_string_keys(value: Any) -> None:
    """A canonical JSON document has string mapping keys at every depth."""
    if isinstance(value, Mapping):
        for key in value.keys():
            if not isinstance(key, str):
                raise IncompleteContext(f"{type(value).__name__} keys must be strings")
            _require_string_keys(value[key])
    elif isinstance(value, (list, tuple)):
        for item in value:
            _require_string_keys(item)


# --------------------------------------------------------------------------
# trusted facts and destination binding (handoff only, never the documents)
# --------------------------------------------------------------------------


def _require_trusted_facts(handoff: Mapping[str, Any]) -> _TrustedFacts:
    """The trusted destination facts, checked by name, taken from the handoff."""
    scope = handoff.get("scope")
    if not isinstance(scope, Mapping):
        raise IncompleteContext("trusted handoff scope must be an object")
    for key in ("tenant_id", "task_id", "policy_revision"):
        if key not in scope:
            raise IncompleteContext(f"trusted handoff scope is missing {key}")
        if not isinstance(scope[key], str) or not scope[key]:
            raise IncompleteContext(
                f"trusted handoff scope field {key} must be a nonempty string"
            )
    if len(scope) != 3:
        raise IncompleteContext("trusted handoff scope carries an unlisted field")
    schemas = handoff.get("required_state_schemas")
    if not isinstance(schemas, Mapping) or not schemas:
        raise IncompleteContext(
            "trusted required_state_schemas must be a nonempty mapping"
        )
    for path in schemas:
        if not isinstance(path, str) or not all(path.split(".")):
            raise IncompleteContext(
                "trusted required_state_schemas paths must be nonempty dotted strings"
            )
        if not isinstance(schemas[path], Mapping):
            raise IncompleteContext(
                "trusted required_state_schemas entries must be mappings"
            )
    config = handoff.get("config_in_force")
    if not isinstance(config, Mapping) or not config:
        raise IncompleteContext("trusted config_in_force must be a nonempty mapping")
    for key in config:
        if not isinstance(key, str):
            raise IncompleteContext("trusted config_in_force keys must be strings")
    accepted = handoff.get("accepted_schema_versions")
    if not isinstance(accepted, list) or not accepted:
        raise IncompleteContext(
            "trusted accepted_schema_versions must be a nonempty list"
        )
    for member in accepted:
        if not isinstance(member, str) or not member:
            raise IncompleteContext(
                "trusted accepted_schema_versions members must be nonempty strings"
            )
    epoch = handoff.get("epoch_in_force")
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        raise IncompleteContext(
            "trusted epoch_in_force must be a nonnegative integer"
        )
    return _TrustedFacts(scope, schemas, config, accepted, epoch)


def _require_binding(
    state: Any, cursor: Any, facts: _TrustedFacts
) -> None:
    """Task/revision/config/cursor binding, re-checked after every delta.

    Every trusted fact comes from the authenticated handoff; nothing is taken
    from an occurrence, a checkpoint claim or a caller label.  Present but
    falsy is not absent: each member is checked by name.
    """
    if not isinstance(state, Mapping):
        raise IncompleteContext("checkpoint state must be an object")
    task = state.get("task")
    if not isinstance(task, Mapping):
        raise IncompleteContext("state.task must be an object")
    if task.get("task_id") != facts.scope["task_id"]:
        raise IncompleteContext("state.task.task_id does not match the trusted scope")
    attempt_id = task.get("attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id:
        raise IncompleteContext("state.task.attempt_id must be a nonempty string")
    if not isinstance(task.get("requirement_ids"), list):
        raise IncompleteContext("state.task.requirement_ids must be a list")
    revision = state.get("revision")
    if not isinstance(revision, Mapping):
        raise IncompleteContext("state.revision must be an object")
    for key in _REVISION_REQUIRED_KEYS:
        value = revision.get(key) if isinstance(revision, Mapping) else _MISSING
        if value is _MISSING or not isinstance(value, str) or not value:
            raise IncompleteContext(
                f"state.revision.{key} must be a nonempty string"
            )
    if revision["policy_revision"] != facts.scope["policy_revision"]:
        raise IncompleteContext(
            "state.revision.policy_revision does not match the trusted scope"
        )
    if revision["schema_version"] not in facts.accepted_schema_versions:
        raise IncompleteContext(
            "state.revision.schema_version is not an accepted schema version"
        )
    config = state.get("config")
    if not isinstance(config, Mapping):
        raise IncompleteContext("state.config must be an object")
    if not _same(config, facts.config_in_force):
        raise IncompleteContext(
            "state.config does not equal the trusted config_in_force"
        )
    if not isinstance(cursor, Mapping):
        raise IncompleteContext("checkpoint cursor must be an object")
    for key in _CURSOR_REQUIRED_KEYS:
        if key not in cursor:
            raise IncompleteContext(f"checkpoint cursor is missing {key}")
    epoch = cursor["epoch"]
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        raise IncompleteContext(
            "checkpoint cursor epoch must be a nonnegative integer"
        )
    if epoch != facts.epoch_in_force:
        raise IncompleteContext(
            "checkpoint cursor epoch does not equal the trusted epoch_in_force"
        )


def _require_immutable_unchanged(
    before: Mapping[str, Any], state: Mapping[str, Any]
) -> None:
    """For an active attempt the binding objects survive every delta intact."""
    for field in _IMMUTABLE_STATE_FIELDS:
        if not _same(state.get(field), before[field]):
            raise IncompleteContext(f"state.{field} is immutable across deltas")


# --------------------------------------------------------------------------
# applying a validated delta to the restored state copy
# --------------------------------------------------------------------------


def _parts(path: str) -> list[str]:
    if not isinstance(path, str):
        raise IncompleteContext("state path must be a string")
    parts = path.split(".")
    if not all(parts):
        raise IncompleteContext("invalid state path")
    return parts


def _apply_delta(state: Mapping[str, Any], document: Mapping[str, Any]) -> None:
    """Dotted-path changes and explicit removals; omission means unchanged."""
    changes = document.get("changes")
    if changes is None:
        changes = {}
    for path, value in changes.items():
        _set_path(state, path, value)
    removals = document.get("removals")
    if removals is None:
        removals = ()
    for path in removals:
        _remove_path(state, path)


def _set_path(state: Mapping[str, Any], path: str, value: Any) -> None:
    parts = _parts(path)
    current: Any = state
    for part in parts[:-1]:
        if not isinstance(current, Mapping):
            raise IncompleteContext("state path traverses a scalar")
        if part in current and not isinstance(current[part], Mapping):
            raise IncompleteContext("state path traverses a scalar")
        if part not in current:
            current[part] = {}
        current = current[part]
    if not isinstance(current, Mapping):
        raise IncompleteContext("state path traverses a scalar")
    current[parts[-1]] = copy.deepcopy(value)


def _remove_path(state: Mapping[str, Any], path: str) -> None:
    """Explicit removal; removing an absent optional leaf is a no-op."""
    parts = _parts(path)
    current: Any = state
    for part in parts[:-1]:
        if not isinstance(current, Mapping):
            raise IncompleteContext("removal path traverses a scalar")
        if part in current and not isinstance(current[part], Mapping):
            raise IncompleteContext("removal path traverses a scalar")
        if part not in current:
            return
        current = current[part]
    if isinstance(current, Mapping):
        current.pop(parts[-1], None)
