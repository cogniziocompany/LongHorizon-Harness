"""The fixed word of a run that could not be blocked.

easybutt0n-440, slice 2, part J5: a model-only run can fail BEFORE any
worker starts (the block could not be made) or AFTER the worker ran (the
relay died).  Both end with ONE fixed word, ``isolation_unavailable``, and
the text behind the colon is read by people and by the connector, never by
the classifier.  The classifier must answer None for every such text, and
nothing may ever give the run a successor.

This module is the WORD side of that: it holds the fixed word, the ten
sub-steps, the ten sentences, and the two readers of a failure text.  It
imports nothing from ``lh_harness`` and does nothing at import time, so it
can be read on its own.

The rules
---------

1. The word is matched as a WHOLE colon-segment of a pipe-part, exactly as
   ``launcher.py::_is_policy_unreadable`` does: the text is split on ``|``,
   each part is split on ``:``, and a segment equal to the word (after
   stripping) is the word.  So ``isolation_unavailable: view`` carries the
   word, while ``my-isolation_unavailable-x``, ``x-isolation_unavailable``,
   ``my isolation_unavailable`` and the queue id ``q-isolation_unavailable-7``
   do not: a queue id that merely contains the word is not a reason.

2. A file name that carries the word with a suffix
   (``isolation_unavailable.json``, the marker's name) is not the word
   either.  A text that names ONLY that file is therefore NOT a reason, and
   a text that carries the word in one segment and the file name in another
   (``isolation_unavailable: view | marker isolation_unavailable.json``) IS
   the reason, with sub-step ``view``: the file name neither is the word nor
   hides it.

3. The sub-step is the segment AFTER the word in the same part, stripped and
   lower cased, and only when it is one of :data:`SUB_STEPS`.  A text with
   the word and no colon, or with a sub-step that is not in
   :data:`SUB_STEPS` (``isolation_unavailable: relay timeout``,
   ``...: cover``, ``...: timeout``), makes :func:`sub_step_of` answer None.
   The run is still NOT retryable: the word alone refuses.  The connector's
   sub-step is never classified.

4. Every :data:`BEFORE_GO` sentence starts with ``The run was not started``;
   every :data:`AFTER_GO` sentence starts with ``The run was stopped``.  No
   sentence starts with the other.

A sentence is NEVER part of the reason: :func:`reason` gives the word, a
colon and the sub-step, nothing more.  Each sentence carries ONE colon of
its own, so a sentence in front of the word would be cut by a reader that
splits at the first colon: ``The run was not started: ...:
isolation_unavailable: view`` would be read as a reason whose word is ``the
run was not started``.  The sentence therefore lives beside the reason, in
:data:`SENTENCES`.
"""

from __future__ import annotations

__all__ = [
    "AFTER_GO", "BEFORE_GO", "ISOLATION_UNAVAILABLE", "SENTENCES", "SUB_STEPS",
    "is_isolation_unavailable", "reason", "sentence", "sub_step_of",
]

#: The ONE fixed word.  The connector splits the reason at the colon.
ISOLATION_UNAVAILABLE: str = "isolation_unavailable"

#: The sub-steps of a run that was NOT started, in order.
BEFORE_GO: tuple[str, ...] = (
    "relay start",
    "relay socket",
    "relay test",
    "block probe",
    "namespace",
    "view",
    "launch",
    "no go",
)

#: The sub-steps of a run that ran and was stopped, in order.
AFTER_GO: tuple[str, ...] = (
    "relay died",
    "supervisor restarted",
)

#: Every sub-step, :data:`BEFORE_GO` then :data:`AFTER_GO`.
SUB_STEPS: tuple[str, ...] = BEFORE_GO + AFTER_GO

#: Every sub-step -> its ONE sentence.
SENTENCES: dict[str, str] = {
    "relay start": "The run was not started: the model relay could not be started, so nothing ran.",
    "relay socket": "The run was not started: the model relay's socket could not be brought into the blocked space, so nothing ran.",
    "relay test": "The run was not started: the model relay did not answer the way it must, so nothing ran.",
    "block probe": "The run was not started: the network block could not be proved, so nothing ran.",
    "namespace": "The run was not started: the blocked space could not be made on this node, so nothing ran.",
    "view": "The run was not started: the disk view of the run is not what it must be, so nothing ran.",
    "launch": "The run was not started: the start of the blocked worker failed, so nothing ran.",
    "no go": "The run was not started: the harness did not confirm the block in time, so nothing ran.",
    "relay died": "The run was stopped: the model relay ended, so the blocked connection to the model is gone.",
    "supervisor restarted": "The run was stopped: the harness service was restarted, and a blocked run is never taken over, only started again.",
}


def reason(sub_step: str) -> str:
    """Return the fixed word, a colon and the sub-step, and nothing else.

    The sentence is never part of the reason: each sentence carries its own
    colon, so a sentence in front of the word would be cut by a reader that
    splits at the first colon.  Raises :class:`ValueError` when ``sub_step``
    is not in :data:`SUB_STEPS` (the word itself included: the word is not
    a sub-step).
    """
    if sub_step not in SUB_STEPS:
        raise ValueError(f"unknown isolation sub-step: {sub_step!r}")
    return f"{ISOLATION_UNAVAILABLE}: {sub_step}"


def sentence(sub_step: str) -> str:
    """Return the ONE sentence of ``sub_step``.

    Raises :class:`ValueError` when ``sub_step`` is not in
    :data:`SUB_STEPS`.
    """
    if sub_step not in SUB_STEPS:
        raise ValueError(f"unknown isolation sub-step: {sub_step!r}")
    return SENTENCES[sub_step]


def is_isolation_unavailable(lowered_text: str) -> bool:
    """True when a failure text carries the ``isolation_unavailable`` reason.

    The twin of ``launcher.py::_is_policy_unreadable``: the text is split
    on ``|`` and each part on ``:``, and a segment equal to the word (after
    stripping) is the word.  The word is matched EXACTLY, never as a
    substring: ``my-isolation_unavailable-x`` and the file name
    ``isolation_unavailable.json`` are not the word.
    """
    text = str(lowered_text or "").strip().lower()
    if not text:
        return False
    for part in text.split("|"):
        for segment in part.split(":"):
            if segment.strip() == ISOLATION_UNAVAILABLE:
                return True
    return False


def sub_step_of(lowered_text: str) -> str | None:
    """Return the sub-step of a failure text that carries the word.

    The segment AFTER the word in the same part, stripped and lower cased,
    when it is one of :data:`SUB_STEPS`; None otherwise (the word alone, a
    foreign sub-step, a foreign text, a queue id that carries the word).
    """
    text = str(lowered_text or "").strip().lower()
    if not text:
        return None
    for part in text.split("|"):
        segments = part.split(":")
        for index, segment in enumerate(segments):
            if segment.strip() != ISOLATION_UNAVAILABLE:
                continue
            if index + 1 >= len(segments):
                return None
            candidate = segments[index + 1].strip().lower()
            return candidate if candidate in SUB_STEPS else None
    return None
