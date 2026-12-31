"""``trusted-handoff/v2`` checkpoint and delta manifests -- validation only.

V1.5 T4.1 (F12).  This module defines the *typed manifests* and the
validation library for the base-plus-delta chain; it deliberately stops
short of restoration (T4.3) and acknowledgement (T4.4).

The trust split is the whole point, and it mirrors the pinned spec:

* The **trusted handoff** is an authenticated, pinned object supplied by the
  harness/evidence owner.  It carries the schema id (``trusted-handoff/v2``),
  the scope (tenant/task/policy revision), the mandatory value schemas, and
  the *trusted* base and terminal identities, sequences and content digests.
* The **checkpoint and its deltas** are untrusted documents.  They carry
  their own ``digest`` field, but that field is never the thing that
  establishes trust: every digest here is recomputed from content under
  canonical-json/v1 and compared against either the trusted handoff or the
  previous link in the chain.

``document_digest`` excludes a document's own ``digest`` key (a digest can
never cover itself) and emits ``"sha256:" + hexdigest``.  ``canonical_bytes``
is the single serializer every implementation must share: sorted keys,
compact separators, and ``allow_nan=False`` so NaN and infinities are a
hard ``ValueError`` rather than a non-reproducible digest.

Validation shape
----------------
:func:`validate_chain` checks the baseline against the trusted base, then
validates *every* delta in sequence order -- identity, contiguity,
predecessor digest, self-digest and scope -- and finally compares the
recomputed terminal (id, sequence, digest) triple against the trusted
handoff.  The mandatory state schemas are applied to the baseline and again
after *every* delta, never sourced from the checkpoint itself.

The module is pure: no I/O, no network, no clock, no global state.  It takes
plain mappings and returns plain values so it can be unit-tested as the
spec's reference behaviour.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

#: The pinned, versioned trusted-handoff schema this module validates against.
SCHEMA_ID = "trusted-handoff/v2"

#: The pinned serializer version.  Every digest in the chain uses exactly this.
CANONICAL_JSON_VERSION = "canonical-json/v1"


# --------------------------------------------------------------------------
# L3 (rows 8/17): the closed field set
#
# Quoted from the pin: claude-code-teams@cognizio-overseer,
# docs/v15/t0.3/w3-schema-version-compatibility-pin.md @ 6271815ff, section
# 3.2 closing paragraph (L207-210): "Every field listed above is inside the
# digest-covered content of the manifest.  No field of the body may be
# excluded from the content digest; a manifest field set is a closed set,
# and adding a field requires a new schema_version (section 2)."  Section 7
# (L284-305) restates the same rule as its seventh removed element -- "An
# unlisted or extension field: any extension requires a new schema_version;
# the field set is closed (section 3.2)" -- and closes with the law that
# "removal is a validation, not a deletion": a manifest carrying a removed
# element is invalid and must be refused, never edited to strip it.
#
# The pin's field set is the union of the 3.1 envelope (L181-187) and the
# 3.2 body table (rows 1-7, L199-205).  Both are listed here under the
# pin's own line numbers; nothing in this block is a library addition.
#
#   3.1 envelope (L181-187):
#     policy_revision (L181), schema_version (L182), base_digest (L183),
#     terminal_content_digest (L184), predecessor_digest (L185),
#     created_at (L186), producer (L187)
#   3.2 body (L199-205):
#     1 task (L199), 2 revision (L200), 3 config (L201), 4 cursor (L202),
#     5 question (L203), 6 action (L204), 7 child (L205)
#
# On the library's document plane three of those names live somewhere other
# than ``state`` on the adapted path, and each is admitted here by the line
# that puts it there (all three stay in the state set as well, because each
# is a pin field and a pin-shaped document carrying it in state is not an
# extension):
#   * ``policy_revision`` (pin 3.1 L181) is lifted to a top-level SCOPE key
#     read by ``_require_scope_binding`` (the scope merge, ``as_document``);
#     it is in both sets.
#   * ``cursor`` (pin 3.2 #4 L202) is lifted to the dedicated top-level slot
#     (``CheckpointManifest.cursor``); it is in both sets.
#   * ``terminal_content_digest`` (pin 3.1 L184) is the library's ``digest``
#     (recomputed, never carried); the pin's name stays in the state set so
#     an adapted document that still carries it is not refused as an
#     extension, which is what the L1 rule already assumes.
#
# The top-level sets are the library's own document shape (``as_document``):
# the typed slots plus exactly the three scope keys the binding reads
# (``tenant_id`` / ``task_id`` / ``policy_revision``).  The scope merge
# (``document.update(self.scope)``) injects whatever the scope mapping
# carries; this set is what closes that path.
# --------------------------------------------------------------------------

#: Pin 3.1 envelope fields (L181-187) + pin 3.2 body fields (L199-205):
#: the closed ``state`` key set on the envelope plane.
PINNED_STATE_FIELDS: frozenset[str] = frozenset(
    {
        # 3.1 envelope (L181-187)
        "policy_revision",
        "schema_version",
        "base_digest",
        "terminal_content_digest",
        "predecessor_digest",
        "created_at",
        "producer",
        # 3.2 body rows 1-7 (L199-205)
        "task",
        "revision",
        "config",
        "cursor",
        "question",
        "action",
        "child",
    }
)

#: The scope keys the binding reads (``_require_scope_binding``): the only
#: names the scope merge may inject at the top level.
PINNED_SCOPE_KEYS: tuple[str, ...] = ("tenant_id", "task_id", "policy_revision")

#: Closed top-level key set for a checkpoint document (``as_document``).
CHECKPOINT_DOCUMENT_FIELDS: frozenset[str] = frozenset(
    {
        "checkpoint_id",
        "sequence",
        "state",
        "cursor",
        "digest",
        *PINNED_SCOPE_KEYS,
    }
)

#: Closed top-level key set for a delta document (``as_document``).
DELTA_DOCUMENT_FIELDS: frozenset[str] = frozenset(
    {
        "delta_id",
        "sequence",
        "base_checkpoint_id",
        "predecessor_digest",
        "changes",
        "removals",
        "digest",
        *PINNED_SCOPE_KEYS,
    }
)


class IncompleteContext(ValueError):
    """A checkpoint/delta chain cannot be trusted, so it is visibly incomplete.

    This is the single failure type for the manifest plane.  Callers that
    consume a validated chain (T4.3) must treat it as "no verified result is
    available" rather than falling back to partial or fabricated context.
    """


_MISSING = object()


# --------------------------------------------------------------------------
# canonical-json/v1
# --------------------------------------------------------------------------


def canonical_bytes(value: Any) -> bytes:
    """Serialize ``value`` under canonical-json/v1.

    Sorted keys, compact separators, and ``allow_nan=False``: the last one is
    load-bearing.  Default ``json`` settings happily emit ``NaN``/``Infinity``
    (which are not JSON), and two implementations that disagree on their
    spelling would produce digests that cannot be compared.  Non-finite
    numbers are therefore rejected here, before they can reach a digest.
    """
    try:
        text = json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError) as exc:
        raise IncompleteContext("value is not canonical-json/v1") from exc
    return text.encode("utf-8")


def document_digest(document: Mapping[str, Any]) -> str:
    """``sha256:`` digest over ``document`` with its own ``digest`` key removed.

    A document cannot sign itself: the ``digest`` field is excluded from the
    bytes that are hashed, so the digest covers content only.  Anything that
    fails canonical-json/v1 (a non-serializable value, NaN, infinity) raises
    :class:`IncompleteContext` instead of producing a digest.
    """
    unsigned = {key: value for key, value in document.items() if key != "digest"}
    payload = canonical_bytes(unsigned)
    return "sha256:" + hashlib.sha256(payload).hexdigest()


# --------------------------------------------------------------------------
# Manifest types
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CheckpointManifest:
    """The base of a chain: a compact typed snapshot reference.

    The manifest carries identity, scope, a cursor and the state itself as
    plain values.  It is a value object: :meth:`as_document` renders it to
    the mapping that is canonicalized and digested, and :meth:`with_digest`
    returns a copy carrying a computed ``digest``.  Nothing here decides what
    is *required* -- that is the trusted handoff's job.
    """

    checkpoint_id: str
    sequence: int
    state: Mapping[str, Any]
    scope: Mapping[str, Any]
    cursor: Any = None
    digest: str | None = None

    def as_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "checkpoint_id": self.checkpoint_id,
            "sequence": self.sequence,
            "state": dict(self.state),
            "cursor": self.cursor,
        }
        document.update(self.scope)
        if self.digest is not None:
            document["digest"] = self.digest
        return document

    def computed_digest(self) -> str:
        """Content digest, recomputed from the unsigned document."""
        return document_digest(self.as_document())

    def with_digest(self) -> "CheckpointManifest":
        return CheckpointManifest(
            checkpoint_id=self.checkpoint_id,
            sequence=self.sequence,
            state=self.state,
            scope=self.scope,
            cursor=self.cursor,
            digest=self.computed_digest(),
        )


@dataclass(frozen=True)
class DeltaManifest:
    """One immutable delta: changes and explicit removals over a predecessor.

    ``predecessor_digest`` is the *content* digest of the document this delta
    was built on -- the base checkpoint for the first delta, and the previous
    delta's content digest afterwards.  ``base_checkpoint_id`` names the
    *immediate predecessor's* identity (the base checkpoint id for the first
    delta, the previous delta's id afterwards), exactly as the pinned extract
    checks it against ``previous_id``; a delta therefore cannot be spliced
    anywhere except directly after the link it names.

    Omitted fields mean unchanged; a removal is only a removal when it is
    listed in ``removals`` (explicit-removal contract from the spec).
    """

    delta_id: str
    sequence: int
    base_checkpoint_id: str
    predecessor_digest: str
    changes: Mapping[str, Any] = None  # type: ignore[assignment]
    removals: Sequence[str] = ()
    scope: Mapping[str, Any] = None  # type: ignore[assignment]
    digest: str | None = None

    def __post_init__(self) -> None:
        if self.changes is None:
            object.__setattr__(self, "changes", {})
        if self.scope is None:
            object.__setattr__(self, "scope", {})

    def as_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "delta_id": self.delta_id,
            "sequence": self.sequence,
            "base_checkpoint_id": self.base_checkpoint_id,
            "predecessor_digest": self.predecessor_digest,
            "changes": dict(self.changes),
            "removals": list(self.removals),
        }
        document.update(self.scope)
        if self.digest is not None:
            document["digest"] = self.digest
        return document

    def computed_digest(self) -> str:
        return document_digest(self.as_document())

    def with_digest(self) -> "DeltaManifest":
        return DeltaManifest(
            delta_id=self.delta_id,
            sequence=self.sequence,
            base_checkpoint_id=self.base_checkpoint_id,
            predecessor_digest=self.predecessor_digest,
            changes=self.changes,
            removals=self.removals,
            scope=self.scope,
            digest=self.computed_digest(),
        )


# --------------------------------------------------------------------------
# Trusted handoff
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TrustedHandoff:
    """The authenticated, pinned handoff the checkpoint cannot influence.

    ``required_state_schemas`` maps a dotted state path to a schema such as
    ``{"type": "string", "min_length": 1}`` or
    ``{"type": "string", "enum": ["a", "b"]}``.  ``expected_base`` and
    ``expected_terminal`` are the trusted ``{id, sequence, digest}`` triples.
    ``expected_terminal`` is compared by whole-dict equality against the
    recomputed terminal (extract line 337), so it must use the key
    ``delta_id`` (the base uses ``checkpoint_id``) and carry no extra keys.
    """

    scope: Mapping[str, Any]
    required_state_schemas: Mapping[str, Mapping[str, Any]]
    expected_base: Mapping[str, Any]
    expected_terminal: Mapping[str, Any]
    schema: str = SCHEMA_ID

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> "TrustedHandoff":
        """Build a handoff from its raw document, rejecting the wrong schema id."""
        if document.get("schema") != SCHEMA_ID:
            raise IncompleteContext("unsupported trusted handoff schema")
        try:
            return cls(
                schema=document["schema"],
                scope=document["scope"],
                required_state_schemas=document["required_state_schemas"],
                expected_base=document["expected_base"],
                expected_terminal=document["expected_terminal"],
            )
        except KeyError as exc:
            raise IncompleteContext(f"trusted handoff is missing {exc.args[0]}") from exc


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------


def _require_schema(handoff: TrustedHandoff) -> None:
    """The schema id is pinned by the handoff, never by the checkpoint."""
    if handoff.schema != SCHEMA_ID:
        raise IncompleteContext("unsupported trusted handoff schema")


def _require_scope_binding(
    document: Mapping[str, Any], scope: Mapping[str, Any]
) -> None:
    """Tenant/task/policy binding: every scoped key must match exactly."""
    for key in ("tenant_id", "task_id", "policy_revision"):
        if key not in scope:
            raise IncompleteContext(f"trusted handoff scope is missing {key}")
        if document.get(key) != scope[key]:
            raise IncompleteContext(f"document scope mismatch: {key}")


def _require_closed_field_set(
    document: Mapping[str, Any],
    allowed: Mapping[str, frozenset[str]],
) -> None:
    """L3 (pin 3.2 L207-210; section 7 L284-305): the field set is closed.

    A manifest whose digested content carries a key outside the pinned field
    set carries "an unlisted or extension field" (section 7, row 7) and is
    refused by name, here, before any canonicalisation and before the
    trusted-base comparison -- an unknown key changes the digest, so a
    refusal left to that comparison would name ``base_digest`` instead of
    the key.  ``allowed`` maps each plane checked to its closed set: the
    document's top level (the library's own ``as_document`` shape, which the
    scope merge and raw-mapping acceptance both feed) and, on the envelope
    plane only, ``state`` (where the pin's field set rides; the caller
    supplies that entry only there, since native state is free-form).

    This is a validation, not a deletion (section 7, closing law): the
    function reads ``keys()`` and raises; it never pops, strips or edits the
    document, so a refused document is left byte-for-byte as it arrived and
    the digest a predecessor link referenced is untouched.  Deterministic
    order: the first offending key in the document's own iteration order is
    named, so a refusal is reproducible for a given document.
    """
    for plane, fields in allowed.items():
        content = document if plane == "document" else document.get("state")
        if not isinstance(content, Mapping):
            continue
        for key in content.keys():
            if key not in fields:
                raise IncompleteContext(
                    "unlisted field: the manifest field set is closed "
                    f"(pin 3.2 L207-210, section 7 L284-305): "
                    f"match={key!r} is not a pinned field on the {plane} "
                    "plane; adding a field requires a new schema_version"
                )


def _parts(path: str) -> list[str]:
    parts = path.split(".")
    if not all(parts):
        raise IncompleteContext("invalid state path")
    return parts


def _get_path(state: Any, path: str) -> Any:
    current = state
    for part in _parts(path):
        if not isinstance(current, Mapping) or part not in current:
            return _MISSING
        current = current[part]
    return current


def _require_object_prefix(value: Any, relative_path: str, message: str) -> None:
    """Walk ``relative_path`` under ``value``; raise if any prefix is a scalar.

    This mirrors the extract's ``_set_path``/``_remove_path``: a path with
    more than one segment is applied by descending through intermediate
    objects, and the moment one of them is not an object the operation raises
    ``IncompleteContext`` instead of silently doing nothing.  A path that
    reaches its leaf is fine; whether the leaf exists is irrelevant (a removal
    of an absent leaf is a no-op, as in the extract's ``pop(..., None)``).
    """
    current = value
    parts = _parts(relative_path)
    for part in parts[:-1]:
        if not isinstance(current, Mapping):
            raise IncompleteContext(message)
        current = current.get(part, _MISSING)
        if current is _MISSING:
            # The extract's setdefault/get default creates or skips an absent
            # intermediate object, so an absent prefix is not a scalar.
            return
    # After consuming every intermediate segment the container that would
    # receive the leaf must itself be an object.
    if not isinstance(current, Mapping):
        raise IncompleteContext(message)


def _validate_value(value: Any, schema: Mapping[str, Any], path: str) -> None:
    kind = schema.get("type")
    # The type predicates are the pinned extract's, literally: "object" is a
    # ``dict`` and "array" is a ``list`` (06-solution-snippets.md section 5,
    # lines 360-361).  Widening either one -- accepting any ``Mapping`` or a
    # ``tuple`` -- would let a document that JSON cannot round-trip into that
    # shape pass the trusted schema, which the pinned reference rejects.
    valid = {
        "object": lambda: isinstance(value, dict),
        "array": lambda: isinstance(value, list),
        "string": lambda: isinstance(value, str),
        "number": lambda: isinstance(value, (int, float))
        and not isinstance(value, bool),
        "boolean": lambda: isinstance(value, bool),
    }.get(kind, lambda: False)()
    if not valid:
        raise IncompleteContext(f"mandatory state has wrong type or is null: {path}")
    if "min_length" in schema and len(value) < schema["min_length"]:
        raise IncompleteContext(f"mandatory state is too short: {path}")
    if "enum" in schema and value not in schema["enum"]:
        raise IncompleteContext(f"mandatory state is outside its allowed values: {path}")


def require_mandatory(
    state: Any, schemas: Mapping[str, Mapping[str, Any]]
) -> None:
    """Check every mandatory path is present, non-null and typed.

    ``null`` is not presence: a schema of ``{"type": "string"}`` rejects
    ``None`` because ``None`` fails the type test.  The requirement list comes
    from the trusted handoff, so a checkpoint cannot shrink its own
    obligations by emptying or rewriting the list it carries.
    """
    for path, schema in schemas.items():
        value = _get_path(state, path)
        if value is _MISSING:
            raise IncompleteContext(f"mandatory state missing: {path}")
        _validate_value(value, schema, path)


def _mandatory_view(
    state: Mapping[str, Any], schemas: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    """Project only the mandatory paths out of the baseline state.

    This is a validation projection, not a restored context: it keeps one
    entry per trusted required path so later deltas can be checked for
    removing or re-typing it.  Nothing else from the checkpoint is materialized.
    """
    view: dict[str, Any] = {}
    for path in schemas:
        value = _get_path(state, path)
        if value is _MISSING:
            raise IncompleteContext(f"mandatory state missing: {path}")
        view[path] = value
    return view


def _path_relation(left: str, right: str) -> str:
    """``left`` vs ``right``: ``equal``, ``parent``, ``child`` or ``unrelated``."""
    if left == right:
        return "equal"
    if right.startswith(left + "."):
        return "parent"
    if left.startswith(right + "."):
        return "child"
    return "unrelated"


def _apply_delta_to_mandatory(
    view: dict[str, Any],
    document: Mapping[str, Any],
    schemas: Mapping[str, Mapping[str, Any]],
) -> None:
    """Apply one delta's changes/removals to the mandatory projection.

    The projection keeps one entry per trusted required path.  Three ways a
    delta can destroy a mandatory path are rejected here:

    * an explicit removal of the path itself (``equal``),
    * replacing an ancestor so the path disappears (``parent``), and
    * a change or removal whose path traverses *through* a mandatory scalar
      (``child``) -- the extract's ``_set_path``/``_remove_path`` raise
      "traverses a scalar" because such a path cannot be applied to the
      restored document at all.  Silently ignoring it would let a delta
      report a change that never took effect.

    A changed value is re-validated against the pinned schema, so ``null``, a
    wrong type or a value outside its enum fails immediately after the delta
    rather than only at the end of a restore (NEG-37, NEG-39).
    """
    changes = document.get("changes") or {}
    removals = document.get("removals") or ()

    for raw_path in removals:
        path = str(raw_path)
        for mandatory in list(view):
            relation = _path_relation(path, mandatory)
            if relation in ("equal", "parent"):
                raise IncompleteContext(
                    f"delta removes mandatory state: {mandatory}"
                )
            if relation == "child":
                # Descends through the mandatory value.  The extract walks the
                # prefix and raises as soon as a segment is not an object.
                _require_object_prefix(view[mandatory], path[len(mandatory) + 1:],
                                       "removal path traverses a scalar")

    for raw_path, value in changes.items():
        path = str(raw_path)
        for mandatory in list(view):
            relation = _path_relation(path, mandatory)
            if relation == "equal":
                _validate_value(value, schemas[mandatory], mandatory)
                view[mandatory] = value
            elif relation == "parent":
                # Replacing an ancestor is only allowed when the result still
                # carries the mandatory descendant with a valid value.
                descended = _get_path(value, mandatory[len(path) + 1:])
                if descended is _MISSING:
                    raise IncompleteContext(
                        f"delta removes mandatory state: {mandatory}"
                    )
                _validate_value(descended, schemas[mandatory], mandatory)
                view[mandatory] = descended
            elif relation == "child":
                # Descends through the mandatory value: the same scalar rule
                # as the extract's ``_set_path``.
                _require_object_prefix(view[mandatory], path[len(mandatory) + 1:],
                                       "state path traverses a scalar")
                _validate_value(view[mandatory], schemas[mandatory], mandatory)


def validate_checkpoint_manifest(
    checkpoint: CheckpointManifest | Mapping[str, Any],
    handoff: TrustedHandoff,
) -> str:
    """Validate the baseline against the trusted base; return its content digest.

    Checks, in order: the pinned schema id, the scope binding, the closed
    field set (L3: every key of the digested document, and on the envelope
    plane of ``state``, must be a pinned field; an unlisted key is refused
    by name before anything is digested), the base identity and sequence,
    the self-digest (recomputed -- the carried ``digest`` is only compared,
    never trusted), the envelope-plane field rules (mandatory fields and
    the body ``task`` object), the base content digest against the trusted
    handoff (which, on the envelope plane, is also the carried
    ``terminal_content_digest``'s binding), and finally the mandatory state
    schemas.
    """
    _require_schema(handoff)
    document = (
        checkpoint.as_document()
        if isinstance(checkpoint, CheckpointManifest)
        else dict(checkpoint)
    )
    _require_scope_binding(document, handoff.scope)

    # L1: a state carrying any pinned envelope field is on the envelope
    # plane, where the envelope's own field rules apply.  The native
    # library shape carries no envelope fields, so nothing fires for it;
    # like SCHEMA_ID, the accepted set is pinned by the validator, never
    # read from the document.  Every rule in the block runs before the
    # trusted-base comparison so a refusal names the envelope rule
    # instead of surfacing as a generic content mismatch.
    state = document.get("state")
    envelope = isinstance(state, Mapping) and any(
        field in state
        for field in (
            "base_digest",
            "predecessor_digest",
            "created_at",
            "producer",
            "terminal_content_digest",
        )
    )

    # L3 (rows 8/17): the closed-set refusal.  This is the ONE point every
    # key-entry path converges on -- the scope merge (``as_document``'s
    # ``document.update(self.scope)``), raw-mapping acceptance (``dict(
    # checkpoint)`` above), and the re-copies ``validate_chain`` makes all
    # land in ``document`` here -- and it sits before the self-digest, the
    # canonicalisation it performs and the trusted-base comparison below,
    # so an unlisted key is refused BY NAME instead of surfacing as a
    # content mismatch.  The document is never edited: a refused document
    # leaves with the key still in it (section 7: removal is a validation,
    # not a deletion).  The state set rides only on the envelope plane,
    # where the pin's field set applies; native state is free-form.
    closed: dict[str, frozenset[str]] = {
        "document": CHECKPOINT_DOCUMENT_FIELDS,
    }
    if envelope:
        closed["state"] = PINNED_STATE_FIELDS
    _require_closed_field_set(document, closed)

    expected_base = handoff.expected_base
    if document.get("checkpoint_id") != expected_base.get("checkpoint_id"):
        raise IncompleteContext("checkpoint identity does not match trusted base")
    if document.get("sequence", 0) != expected_base.get("sequence"):
        raise IncompleteContext("checkpoint sequence does not match trusted base")

    computed = document_digest(document)
    if document.get("digest") != computed:
        raise IncompleteContext("checkpoint self-digest mismatch")

    if envelope:
        # EDGE-20: schema_version is mandatory, and only an accepted
        # version validates at all.
        if "schema_version" not in state:
            raise IncompleteContext("envelope schema_version is mandatory")
        declared = state["schema_version"]
        if declared not in ("w3-f12-manifest/v1",):
            raise IncompleteContext(
                "envelope schema_version is not accepted: "
                f"{declared!r} not in ['w3-f12-manifest/v1']"
            )
        # EDGE-17: base_digest is mandatory.  Guard (a): the carried value
        # is never trusted, so its binding is the recomputed digest below,
        # never a copy of the field; only presence is enforced here.
        if "base_digest" not in state:
            raise IncompleteContext("envelope base_digest is mandatory")
        # EDGE-18: created_at is mandatory, and null is not presence: a
        # manifest with substantial content but no production time is
        # still incomplete, so the field must be set to a value.
        if state.get("created_at") is None:
            raise IncompleteContext("envelope created_at is mandatory")
        # EDGE-18: producer is mandatory, and null is not presence: a
        # manifest must name what produced it, so the field must be set
        # to a value.
        if state.get("producer") is None:
            raise IncompleteContext("envelope producer is mandatory")

        # Pin 3.2 #1 (L199): ``task`` is a required object carrying
        # ``task_id``, ``requirement_ids`` and ``attempt_id`` -- stable
        # ids.  On the envelope plane the object rides inside ``state``,
        # so presence and shape are the library's to check; the scope
        # binding above is what binds its ``task_id`` to the trusted
        # handoff (A1: the binding never comes from the manifest's own
        # claim).
        task = state.get("task")
        if not isinstance(task, Mapping):
            raise IncompleteContext("envelope body task object is mandatory")
        for field in ("task_id", "requirement_ids", "attempt_id"):
            if field not in task:
                raise IncompleteContext(
                    "envelope body task is missing required stable id: "
                    f"{field}"
                )

        # L2 (rows 6 and 2): two of the pin 3.2 body objects that need only
        # presence and shape on the manifest side.  Same pattern as
        # ``task`` above: the object rides inside ``state``, so the library
        # checks it, and every refusal names the field.  The CONDITIONAL
        # objects ``question`` and ``child`` (rows 5 and 7) follow the same
        # pattern after the revision mirror, minus the presence rule.

        # Pin 3.2 #6 (L204): ``action`` is a required object carrying
        # ``action_id``, ``kind``, ``arguments_digest``, ``dispatch_state``
        # and ``receipt_ref`` -- a stable action id.  It is never null: an
        # action is always recorded.
        action = state.get("action")
        if not isinstance(action, Mapping):
            raise IncompleteContext("envelope body action object is mandatory")
        for field in (
            "action_id",
            "kind",
            "arguments_digest",
            "dispatch_state",
            "receipt_ref",
        ):
            if field not in action:
                raise IncompleteContext(
                    "envelope body action is missing required field: "
                    f"{field}"
                )

        # Pin 3.2 #2 (L200): ``revision`` is a required object mirroring
        # ``policy_revision`` and ``schema_version`` from the envelope,
        # plus ``source_revision``.  This is a MIRROR rule, not a presence
        # rule: a well-formed object whose mirrored values disagree with
        # the envelope makes the manifest invalid.  The envelope's
        # ``policy_revision`` is the scope-bound one the binding above
        # already equated with the trusted handoff (A1: the value is
        # never taken from the body's own claim), and its
        # ``schema_version`` is the L1-validated one in ``state``.
        revision = state.get("revision")
        if not isinstance(revision, Mapping):
            raise IncompleteContext("envelope body revision object is mandatory")
        for field in ("policy_revision", "schema_version", "source_revision"):
            if field not in revision:
                raise IncompleteContext(
                    "envelope body revision is missing required field: "
                    f"{field}"
                )
        if revision["policy_revision"] != handoff.scope["policy_revision"]:
            raise IncompleteContext(
                "envelope body revision does not mirror the envelope: "
                "revision.policy_revision does not equal the scope-bound "
                "policy_revision"
            )
        if revision["schema_version"] != state["schema_version"]:
            raise IncompleteContext(
                "envelope body revision does not mirror the envelope: "
                "revision.schema_version does not equal the envelope "
                "schema_version"
            )

        # L2 (rows 5 and 7): the two CONDITIONAL body objects of pin 3.2.
        # Each is null when absent and otherwise an object carrying the
        # pinned subfields, so -- unlike ``task``, ``action`` and
        # ``revision`` -- a MISSING (null) object is well-formed and is not
        # refused; only a malformed one is.  "Present" here means a non-null
        # value under the key; a non-Mapping value or a Mapping missing any
        # pinned subfield is refused, naming the field.  Same shape as the
        # rules above: the object rides inside ``state``, so presence and
        # shape are the library's to check (ruling
        # c1op-171-rows57-option2-20261201T1606Z, 2026-12-01).

        # Pin 3.2 #5 (L203): ``question`` is null or an object carrying
        # ``question_id``, ``asker``, ``answerer``, ``request_scope``,
        # ``state`` and ``answer``.
        question = state.get("question")
        if question is not None:
            if not isinstance(question, Mapping):
                raise IncompleteContext(
                    "envelope body question object is malformed: "
                    "not an object"
                )
            for field in (
                "question_id",
                "asker",
                "answerer",
                "request_scope",
                "state",
                "answer",
            ):
                if field not in question:
                    raise IncompleteContext(
                        "envelope body question is missing required field: "
                        f"{field}"
                    )
            # L2 row 5 enum (pin 3.2 #5, L203): ``question.state`` is one
            # of exactly ``open`` / ``answered`` / ``withdrawn``, quoted
            # from the pin; a present question carrying any other value is
            # refused, naming the field.  A MISSING question is still not
            # refused (conditional presence, above); only a present one is
            # bounded.  Row 5 ends with "see section 6.2"; the pin has no
            # section 6.2 (section 6 is one mapping table with no
            # subsections), so no cross-field rule rides along here
            # (ruling c1op-171-enum-slices-20261201T1740Z, 2026-12-01).
            if question["state"] not in ("open", "answered", "withdrawn"):
                raise IncompleteContext(
                    "envelope body question state is outside the pinned "
                    "set: "
                    f"{question['state']!r} not in "
                    "['open', 'answered', 'withdrawn']"
                )

        # Pin 3.2 #7 (L205): ``child`` is null or an object carrying
        # ``child_id``, ``child_kind``, ``parent_manifest_digest``,
        # ``child_state`` and ``child_receipt_ref``.
        child = state.get("child")
        if child is not None:
            if not isinstance(child, Mapping):
                raise IncompleteContext(
                    "envelope body child object is malformed: "
                    "not an object"
                )
            for field in (
                "child_id",
                "child_kind",
                "parent_manifest_digest",
                "child_state",
                "child_receipt_ref",
            ):
                if field not in child:
                    raise IncompleteContext(
                        "envelope body child is missing required field: "
                        f"{field}"
                    )
            # L2 row 7 enum (pin 3.2 #7, L205): ``child.child_state`` is
            # one of exactly ``running`` / ``completed`` / ``failed`` /
            # ``reaped``, quoted from the pin; a present child carrying
            # any other value is refused, naming the field.  A MISSING
            # child is still not refused (conditional presence, above);
            # only a present one is bounded.
            if child["child_state"] not in (
                "running",
                "completed",
                "failed",
                "reaped",
            ):
                raise IncompleteContext(
                    "envelope body child child_state is outside the "
                    "pinned set: "
                    f"{child['child_state']!r} not in "
                    "['running', 'completed', 'failed', 'reaped']"
                )

    if computed != expected_base.get("digest"):
        if envelope:
            # EDGE-17: on the envelope plane this comparison is the carried
            # base_digest's binding, so the refusal names the field.  Pin
            # 4.3 (L254-256) calls this same comparison the content leg of
            # the restore-side validation (content/predecessor/terminal),
            # and under the file's contract the recomputed digest *is* the
            # manifest's terminal content digest, so the pin's digest
            # field rides along in the refusal.
            raise IncompleteContext(
                "checkpoint content does not match trusted base "
                "(envelope base_digest does not bind the trusted base "
                "content; envelope terminal_content_digest does not match "
                "the manifest's own terminal content)"
            )
        raise IncompleteContext("checkpoint content does not match trusted base")

    if not isinstance(state, Mapping):
        raise IncompleteContext("checkpoint state is missing or not an object")
    require_mandatory(state, handoff.required_state_schemas)
    return computed


def validate_delta_manifest(
    delta: DeltaManifest | Mapping[str, Any],
    *,
    handoff: TrustedHandoff,
    previous_id: str,
    previous_sequence: int,
    previous_digest: str,
) -> str:
    """Validate one delta link; return its recomputed content digest.

    ``previous_*`` are the *validated* predecessor facts (the base for the
    first delta, the previous delta after that).  A delta whose predecessor
    digest does not equal the predecessor's recomputed content digest is
    rejected even if its own self-digest was recomputed to match its tampered
    content.

    ``base_checkpoint_id`` names the *immediate predecessor's identity*, as
    in the pinned extract (``if delta["base_checkpoint_id"] != previous_id``),
    so a delta cannot be spliced anywhere but directly after the link it
    claims.  Duplicate-identity detection is the caller's job because it is a
    property of the whole chain, not of a single link.
    """
    _require_schema(handoff)
    document = delta.as_document() if isinstance(delta, DeltaManifest) else dict(delta)
    _require_scope_binding(document, handoff.scope)

    # L3 (rows 8/17): the same closed-set refusal at the delta's own
    # convergence point (scope merge at ``as_document``, raw-mapping
    # acceptance above, and the ``validate_chain`` re-copy), before the
    # self-digest.  A delta has no envelope plane here -- its pinned body
    # rides inside ``changes``, which the mandatory-projection rules check
    # -- so only the document's top level is closed.
    _require_closed_field_set(document, {"document": DELTA_DOCUMENT_FIELDS})

    if document.get("sequence") != previous_sequence + 1:
        raise IncompleteContext("noncontiguous delta sequence")
    if document.get("base_checkpoint_id") != previous_id:
        raise IncompleteContext("delta predecessor identity mismatch")
    if document.get("predecessor_digest") != previous_digest:
        raise IncompleteContext("delta predecessor content digest mismatch")

    # The digest sorts the keys, so it can not tell which of ``a`` and
    # ``a.b`` was written last: one digest would stand for two states.
    # Whole path parts count: ``a`` and ``ab`` do not contain each other.
    # Non-string keys are left to the canonical digest below; the refusal
    # names the rule only, never a path or a value.  restore.py lines
    # 234-237 refuse exactly this case; both removals cases it accepts.
    changes = document.get("changes")
    if isinstance(changes, Mapping):
        keys = [key for key in changes if isinstance(key, str)]
        for first in keys:
            for second in keys:
                if first != second and _path_relation(first, second) != "unrelated":
                    raise IncompleteContext("delta changes keys contain each other")

    computed = document_digest(document)
    if document.get("digest") != computed:
        raise IncompleteContext("delta self-digest mismatch")
    return computed


@dataclass(frozen=True)
class ChainSummary:
    """What a successfully validated chain proves.

    This is the T4.1 output a T4.3 restorer would consume: the trusted base,
    the validated terminal triple, and the ordered delta identities.  It is
    evidence of a complete, trusted chain -- not a restored context.
    """

    base_digest: str
    terminal_id: str
    terminal_sequence: int
    terminal_digest: str
    delta_ids: tuple[str, ...]


def validate_chain(
    checkpoint: CheckpointManifest | Mapping[str, Any],
    deltas: Iterable[DeltaManifest | Mapping[str, Any]],
    *,
    handoff: TrustedHandoff,
) -> ChainSummary:
    """Validate a trusted baseline followed by an ordered chain of deltas.

    The baseline is validated first.  Deltas are ordered by ``sequence`` --
    as the pinned extract does, so arrival order is irrelevant and a shuffled
    input is not itself a failure -- and must then form a contiguous chain
    starting at base sequence + 1; each link is validated against the previous
    link's *recomputed* digest.  Truncation falls out of the terminal
    comparison: a chain missing its tail cannot reproduce the trusted terminal
    triple, so it is visibly incomplete rather than silently short.  Reordering
    is caught by contiguity and the predecessor digest, a spliced delta breaks
    the predecessor identity, and a delta identity reused anywhere in the
    chain (not only adjacently) is a duplicate.

    The trusted mandatory schemas are applied to the baseline and then kept
    in a mandatory-only projection that each delta's changes/removals are
    checked against, so a delta that removes a required path or sets it to
    ``null`` is rejected at that link.  What is deliberately absent is
    restoration (T4.3): no full state is materialized or returned, only the
    proof that the chain is complete and trusted.
    """
    base_digest = validate_checkpoint_manifest(checkpoint, handoff)

    base_document = (
        checkpoint.as_document()
        if isinstance(checkpoint, CheckpointManifest)
        else dict(checkpoint)
    )
    base_id = base_document["checkpoint_id"]
    base_sequence = base_document.get("sequence", 0)

    previous_id = base_id
    previous_sequence = base_sequence
    previous_digest = base_digest
    delta_ids: list[str] = []
    seen_delta_ids: set[str] = set()

    mandatory_view = _mandatory_view(
        base_document["state"], handoff.required_state_schemas
    )

    documents = [
        delta.as_document() if isinstance(delta, DeltaManifest) else dict(delta)
        for delta in deltas
    ]
    for document in sorted(documents, key=lambda item: item["sequence"]):
        if document.get("delta_id") in seen_delta_ids:
            raise IncompleteContext("duplicate delta identity")
        seen_delta_ids.add(document.get("delta_id"))
        previous_digest = validate_delta_manifest(
            document,
            handoff=handoff,
            previous_id=previous_id,
            previous_sequence=previous_sequence,
            previous_digest=previous_digest,
        )
        # The trusted schemas are applied again after every delta: a delta
        # that removes or mistypes a mandatory path is rejected at that link,
        # not discovered later.
        _apply_delta_to_mandatory(
            mandatory_view, document, handoff.required_state_schemas
        )
        previous_id = document["delta_id"]
        previous_sequence = document["sequence"]
        delta_ids.append(previous_id)

    for path, schema in handoff.required_state_schemas.items():
        if path not in mandatory_view:
            raise IncompleteContext(f"mandatory state missing: {path}")
        _validate_value(mandatory_view[path], schema, path)

    actual_terminal = {
        "delta_id": previous_id,
        "sequence": previous_sequence,
        "digest": previous_digest,
    }
    # Whole-dict equality against the trusted terminal, exactly as the pinned
    # extract writes it (06-solution-snippets.md section 5, line 337:
    # ``if actual_terminal != expected_terminal``).  No key normalization and
    # no extra-key tolerance: a handoff that spells the terminal id ``id``
    # rather than ``delta_id``, or that carries a fourth key, is a different
    # trusted receipt and must not match.  Normalizing would let a handoff the
    # operator never signed (a superset document, or one using a different
    # field name) validate the same chain.
    if actual_terminal != dict(handoff.expected_terminal):
        raise IncompleteContext("terminal content does not match trusted receipt")

    return ChainSummary(
        base_digest=base_digest,
        terminal_id=previous_id,
        terminal_sequence=previous_sequence,
        terminal_digest=previous_digest,
        delta_ids=tuple(delta_ids),
    )
