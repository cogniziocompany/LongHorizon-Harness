"""V1.5 T4.2 F1: durable occurrence journal and acknowledgement cursor.

Behavioural tests for the single-writer, local-only occurrence journal
(``OccurrenceJournal``).  They pin the T4.2-F1 contract: reference-only
occurrences (no inlined content, no fetched/restored-content claims),
canonical self-digested records, retry/conflict/backpressure statuses, a
strictly sequential acknowledgement cursor that survives a restart, and
fail-closed reload.  No multi-process, multi-writer or Fleet guarantee is
exercised here.

Digest vocabulary (spec): ``content_digest`` is the digest the caller hands
over for the content; ``record_digest`` is ``document_digest`` over the five
stored fields.  Every expected digest below is computed with
``document_digest`` over the five fields -- never taken from
``content_digest``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest


def _api():
    # Imported per test on purpose: against unmodified origin/main every
    # behavioural test below must fail on this import, not be skipped.
    from lh_harness.checkpoint import (
        AckReceipt,
        CollectionError,
        CollectionReceipt,
        OccurrenceJournal,
    )

    return AckReceipt, CollectionError, CollectionReceipt, OccurrenceJournal


def _digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


D1, D2, D3, D4 = (_digest(n) for n in ("A", "B", "C", "D"))


def _occ(
    occurrence_id="occ-1",
    sequence=1,
    content_ref="ref://trusted/abc",
    content_digest=D1,
    evidence_refs=("ev-1",),
):
    return {
        "occurrence_id": occurrence_id,
        "sequence": sequence,
        "content_ref": content_ref,
        "content_digest": content_digest,
        "evidence_refs": list(evidence_refs),
    }


def _record_digest(occurrence: dict) -> str:
    """The spec record digest: ``document_digest`` over the five fields."""
    from lh_harness.checkpoint.manifest import document_digest

    return document_digest(dict(occurrence))


def _files(root: Path):
    return root / "occurrences.jsonl", root / "quarantine.jsonl", root / "ack.json"


def _raw(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


# --------------------------------------------------------------------------
# (a) append, reload, reference-only fields, cursor zero
# --------------------------------------------------------------------------


def test_a_append_two_and_reload_returns_reference_only_fields(tmp_path):
    AckReceipt, _CE, CollectionReceipt, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path)
    first = journal.append(_occ("occ-1", 1, "ref://trusted/a", D1, ("ev-1", "ev-2")))
    second = journal.append(_occ("occ-2", 2, "ref://trusted/b", D2, ("ev-3",)))
    assert isinstance(first, CollectionReceipt)
    assert first.status == "appended"
    assert first.occurrence_id == "occ-1"
    assert first.record_digest == _record_digest(
        _occ("occ-1", 1, "ref://trusted/a", D1, ("ev-1", "ev-2"))
    )
    assert first.cursor == 0
    assert second.status == "appended"

    journal2 = OccurrenceJournal(tmp_path)
    assert journal2.cursor == 0
    records = journal2.occurrences()
    assert [r["sequence"] for r in records] == [1, 2]
    for record, (oid, ref, dig, ev) in zip(
        records,
        [
            ("occ-1", "ref://trusted/a", D1, ["ev-1", "ev-2"]),
            ("occ-2", "ref://trusted/b", D2, ["ev-3"]),
        ],
    ):
        assert set(record) == {
            "occurrence_id",
            "sequence",
            "content_ref",
            "content_digest",
            "evidence_refs",
        }, "stored records carry the five reference fields only"
        assert record["occurrence_id"] == oid
        assert record["content_ref"] == ref
        assert record["content_digest"] == dig
        assert record["evidence_refs"] == ev


def test_a_receipts_are_frozen_value_objects(tmp_path):
    _AR, _CE, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path)
    receipt = journal.append(_occ())
    with pytest.raises(Exception):
        receipt.status = "bogus"


# --------------------------------------------------------------------------
# (b) identical retry is ``existing`` and changes no file
# --------------------------------------------------------------------------


def test_b_identical_retry_is_existing_and_files_byte_identical(tmp_path):
    _AR, _CE, _CR, OccurrenceJournal = _api()
    occ_a, occ_b = _occ("occ-1", 1), _occ("occ-2", 2)
    journal = OccurrenceJournal(tmp_path)
    assert journal.append(occ_a).status == "appended"
    assert journal.append(occ_b).status == "appended"
    occ_file, quarantine_file, ack_file = _files(tmp_path)
    before = [_raw(p) for p in (occ_file, quarantine_file, ack_file)]

    retry = journal.append(_occ("occ-1", 1))  # equal values, fresh mapping
    assert retry.status == "existing"
    assert retry.occurrence_id == "occ-1"
    assert retry.record_digest == _record_digest(occ_a)
    assert [_raw(p) for p in (occ_file, quarantine_file, ack_file)] == before


# --------------------------------------------------------------------------
# (c) same id, different content: conflict, quarantine, ack denied
# --------------------------------------------------------------------------


def test_c_same_id_changed_content_is_quarantined_and_ack_denied(tmp_path):
    _AR, CollectionError, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path)
    original = _occ("occ-1", 1, "ref://trusted/a", D1)
    assert journal.append(original).status == "appended"
    occ_file, quarantine_file, ack_file = _files(tmp_path)
    before = [_raw(p) for p in (occ_file, quarantine_file, ack_file)]

    conflict = journal.append(_occ("occ-1", 1, "ref://trusted/OTHER", D2))
    assert conflict.status == "conflict"
    assert journal.cursor == 0, "a conflict moves no cursor"
    quarantine = _lines(quarantine_file)
    assert len(quarantine) == 1
    entry = quarantine[0]
    assert "reason" in entry, "quarantine record names its reason"
    assert entry["stored_digest"] == _record_digest(original), (
        "quarantine stored_digest is the stored record digest"
    )
    blob = json.dumps(entry)
    assert _record_digest(original) in blob, "quarantine names the stored record digest"
    assert _record_digest(_occ("occ-1", 1, "ref://trusted/OTHER", D2)) in blob, (
        "quarantine names the offered record digest"
    )
    assert before[0] == _raw(occ_file), "the original record is never overwritten"
    assert before[2] == _raw(ack_file), "a conflict touches no acknowledgement"
    with pytest.raises(CollectionError):
        journal.acknowledge("occ-1", _record_digest(original))
    assert journal.cursor == 0, "a refused acknowledgement moves no cursor"


# --------------------------------------------------------------------------
# (d) different id reusing a sequence is also quarantined
# --------------------------------------------------------------------------


def test_d_different_id_reusing_sequence_is_quarantined(tmp_path):
    _AR, _CE, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path)
    assert journal.append(_occ("occ-1", 1, "ref://trusted/a", D1)).status == "appended"
    occ_file, quarantine_file, _ack = _files(tmp_path)
    occ_before = _raw(occ_file)

    conflict = journal.append(_occ("occ-2", 1, "ref://trusted/b", D2))
    assert conflict.status == "conflict"
    assert len(_lines(quarantine_file)) == 1
    assert _raw(occ_file) == occ_before
    records = journal.occurrences()
    assert [r["occurrence_id"] for r in records] == ["occ-1"]


# --------------------------------------------------------------------------
# (e) invalid input raises CollectionError before any write
# --------------------------------------------------------------------------


def _mutator(mutate):
    def wrap(occurrence):
        mutate(occurrence)

    return wrap


@pytest.mark.parametrize(
    ("label", "mutate"),
    [
        ("unknown payload field", _mutator(lambda o: o.update(payload={"inline": "content"}))),
        ("unknown state field", _mutator(lambda o: o.update(state={"k": "v"}))),
        ("missing occurrence_id", _mutator(lambda o: o.pop("occurrence_id"))),
        ("empty evidence list", _mutator(lambda o: o.__setitem__("evidence_refs", []))),
        ("duplicate evidence", _mutator(lambda o: o.__setitem__("evidence_refs", ["ev", "ev"]))),
        ("non-string evidence", _mutator(lambda o: o.__setitem__("evidence_refs", ["ev", 7]))),
        ("empty evidence string", _mutator(lambda o: o.__setitem__("evidence_refs", [""]))),
        ("evidence not a list", _mutator(lambda o: o.__setitem__("evidence_refs", {"ev": 1}))),
        ("empty occurrence id", _mutator(lambda o: o.__setitem__("occurrence_id", ""))),
        ("occurrence id too long", _mutator(lambda o: o.__setitem__("occurrence_id", "x" * 129))),
        ("occurrence id bad char", _mutator(lambda o: o.__setitem__("occurrence_id", "occ 1"))),
        ("occurrence id non-ascii", _mutator(lambda o: o.__setitem__("occurrence_id", "occé"))),
        ("occurrence id nan", _mutator(lambda o: o.__setitem__("occurrence_id", float("nan")))),
        ("sequence zero", _mutator(lambda o: o.__setitem__("sequence", 0))),
        ("sequence negative", _mutator(lambda o: o.__setitem__("sequence", -3))),
        ("sequence string", _mutator(lambda o: o.__setitem__("sequence", "1"))),
        ("sequence float", _mutator(lambda o: o.__setitem__("sequence", 1.5))),
        ("sequence bool", _mutator(lambda o: o.__setitem__("sequence", True))),
        ("empty content ref", _mutator(lambda o: o.__setitem__("content_ref", ""))),
        ("content ref too long", _mutator(lambda o: o.__setitem__("content_ref", "r" * 513))),
        ("content ref non-ascii", _mutator(lambda o: o.__setitem__("content_ref", "réf"))),
        ("content ref bool", _mutator(lambda o: o.__setitem__("content_ref", True))),
        ("digest short hex", _mutator(lambda o: o.__setitem__("content_digest", "sha256:" + "a" * 63))),
        ("digest upper hex", _mutator(lambda o: o.__setitem__("content_digest", "sha256:" + "A" * 64))),
        ("digest wrong prefix", _mutator(lambda o: o.__setitem__("content_digest", "md5:" + "a" * 64))),
    ],
)
def test_e_invalid_occurrence_raises_before_any_write(tmp_path, label, mutate):
    _AR, CollectionError, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path)
    occurrence = _occ()
    mutate(occurrence)
    with pytest.raises(CollectionError):
        journal.append(occurrence)
    occ_file, quarantine_file, ack_file = _files(tmp_path)
    for path in (occ_file, quarantine_file, ack_file):
        assert _raw(path) is None, f"[{label}] nothing may be written to any journal file"


# --------------------------------------------------------------------------
# (f) out-of-order kept; ack is strictly sequential; restart; idempotence
# --------------------------------------------------------------------------


def test_f_ack_is_sequential_across_restart_and_idempotent(tmp_path):
    AckReceipt, CollectionError, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path)
    assert journal.append(_occ("occ-1", 1, "ref://a", D1)).status == "appended"
    assert journal.append(_occ("occ-3", 3, "ref://c", D3)).status == "appended"
    assert journal.append(_occ("occ-2", 2, "ref://b", D2)).status == "appended"
    rd1 = _record_digest(_occ("occ-1", 1, "ref://a", D1))
    rd2 = _record_digest(_occ("occ-2", 2, "ref://b", D2))
    rd3 = _record_digest(_occ("occ-3", 3, "ref://c", D3))

    reloaded = OccurrenceJournal(tmp_path)
    assert [r["sequence"] for r in reloaded.occurrences()] == [1, 2, 3], (
        "out-of-order appends are retained in sequence order"
    )
    snapshot = _raw(tmp_path / "ack.json")
    with pytest.raises(CollectionError):
        reloaded.acknowledge("occ-3", rd3)  # skips the gap at 1
    assert _raw(tmp_path / "ack.json") == snapshot, "a gap leaves no ack file"
    with pytest.raises(CollectionError):
        reloaded.acknowledge("occ-2", rd2)  # still a gap
    assert _raw(tmp_path / "ack.json") == snapshot
    first = reloaded.acknowledge("occ-1", rd1)
    assert isinstance(first, AckReceipt)
    assert first.repeated is False
    assert (first.sequence, first.occurrence_id) == (1, "occ-1")
    assert first.record_digest == rd1
    ack_file = tmp_path / "ack.json"
    ack_after_first = _raw(ack_file)

    restarted = OccurrenceJournal(tmp_path)  # cursor survives restart
    assert restarted.cursor == 1
    second = restarted.acknowledge("occ-2", rd2)
    assert second.repeated is False
    assert second.record_digest == rd2
    assert restarted.cursor == 2
    ack_before_repeat = _raw(ack_file)
    repeat = restarted.acknowledge("occ-2", second.record_digest)
    assert repeat.repeated is True
    assert _raw(ack_file) == ack_before_repeat, "an exact repeat changes nothing"

    snapshot = _raw(ack_file)
    with pytest.raises(CollectionError):
        restarted.acknowledge("occ-3", _digest("wrong"))  # wrong digest
    assert _raw(ack_file) == snapshot, "a wrong digest leaves ack.json byte-identical"
    snapshot = _raw(ack_file)
    with pytest.raises(CollectionError):
        restarted.acknowledge("occ-1", first.record_digest)  # regression below the cursor
    assert _raw(ack_file) == snapshot, "failures leave ack.json byte-identical"


# --------------------------------------------------------------------------
# (g) backpressure at max_pending; ack frees capacity; retry stays existing
# --------------------------------------------------------------------------


def test_g_backpressure_at_capacity_and_ack_frees_it(tmp_path):
    _AR, _CE, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path, max_pending=2)
    assert journal.append(_occ("occ-1", 1, "ref://a", D1)).status == "appended"
    assert journal.append(_occ("occ-2", 2, "ref://b", D2)).status == "appended"
    occ_file, quarantine_file, ack_file = _files(tmp_path)
    at_capacity = [_raw(p) for p in (occ_file, quarantine_file, ack_file)]

    pressured = journal.append(_occ("occ-3", 3, "ref://c", D3))
    assert pressured.status == "backpressure"
    assert [_raw(p) for p in (occ_file, quarantine_file, ack_file)] == at_capacity, (
        "backpressure writes nothing"
    )

    retry = journal.append(_occ("occ-1", 1, "ref://a", D1))
    assert retry.status == "existing", "an identical retry stays idempotent at capacity"
    assert [_raw(p) for p in (occ_file, quarantine_file, ack_file)] == at_capacity, (
        "an identical retry changes no file"
    )

    journal.acknowledge("occ-1", _record_digest(_occ("occ-1", 1, "ref://a", D1)))
    freed = journal.append(_occ("occ-3", 3, "ref://c", D3))
    assert freed.status == "appended", "acknowledgement frees capacity"


# --------------------------------------------------------------------------
# (h) malformed durable state fails closed; nothing is repaired
# --------------------------------------------------------------------------


def _seed_one(root: Path) -> None:
    _AR, _CE, _CR, OccurrenceJournal = _api()
    OccurrenceJournal(root).append(_occ("occ-1", 1, "ref://a", D1))


def test_h_truncated_final_line_fails_closed(tmp_path):
    _AR, CollectionError, _CR, _OJ = _api()
    _seed_one(tmp_path)
    path, _, _ = _files(tmp_path)
    torn = _raw(path)[:-3]
    path.write_bytes(torn)
    with pytest.raises(CollectionError):
        _OJ(tmp_path)
    assert path.read_bytes() == torn, "a partial tail is never discarded"


def test_h_malformed_json_line_fails_closed(tmp_path):
    _AR, CollectionError, _CR, _OJ = _api()
    _seed_one(tmp_path)
    path, _, _ = _files(tmp_path)
    path.write_bytes(b"{not json\n")
    with pytest.raises(CollectionError):
        _OJ(tmp_path)
    assert path.read_bytes() == b"{not json\n"


def test_h_stale_self_digest_fails_closed(tmp_path):
    _AR, CollectionError, _CR, _OJ = _api()
    _seed_one(tmp_path)
    path, _, _ = _files(tmp_path)
    record = _lines(path)[0]
    record["content_ref"] = "ref://tampered"
    path.write_bytes((json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
    with pytest.raises(CollectionError):
        _OJ(tmp_path)  # an altered record with a stale digest must be refused


def test_h_open_field_set_fails_closed(tmp_path):
    _AR, CollectionError, _CR, _OJ = _api()
    _seed_one(tmp_path)
    path, _, _ = _files(tmp_path)
    record = _lines(path)[0]
    record["note"] = "extra field"
    path.write_bytes((json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
    with pytest.raises(CollectionError):
        _OJ(tmp_path)


def test_h_malformed_ack_fails_closed(tmp_path):
    _AR, CollectionError, _CR, _OJ = _api()
    _seed_one(tmp_path)
    journal = _OJ(tmp_path)
    journal.acknowledge("occ-1", _record_digest(_occ("occ-1", 1, "ref://a", D1)))
    _, _, ack = _files(tmp_path)  # the third value is ack.json
    for payload in (b'{"sequence": 1}\n', _raw(ack)[:10], b""):
        ack.write_bytes(payload)
        with pytest.raises(CollectionError):
            _OJ(tmp_path)  # a malformed cursor must not be fabricated
        assert ack.read_bytes() == payload, "reload never rewrites the ack file"


# --------------------------------------------------------------------------
# (i) invalid max_pending; a conflicted id is never acknowledged
# --------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [0, -1, True, 10001, "100", 1.5, None])
def test_i_invalid_max_pending_is_rejected(tmp_path, bad):
    _AR, CollectionError, _CR, OccurrenceJournal = _api()
    with pytest.raises(CollectionError):
        OccurrenceJournal(tmp_path, max_pending=bad)


def test_i_conflicted_ids_are_never_acked(tmp_path):
    _AR, CollectionError, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path)
    assert journal.append(_occ("occ-1", 1, "ref://a", D1)).status == "appended"
    assert journal.append(_occ("occ-2", 1, "ref://b", D2)).status == "conflict"
    record_digest = _record_digest(_occ("occ-1", 1, "ref://a", D1))
    with pytest.raises(CollectionError):
        journal.acknowledge("occ-1", record_digest)
    reloaded = OccurrenceJournal(tmp_path)  # the conflict survives a reload
    assert reloaded.cursor == 0
    with pytest.raises(CollectionError):
        reloaded.acknowledge("occ-1", record_digest)


# --------------------------------------------------------------------------
# (j) durable cursor across several acknowledgements
# --------------------------------------------------------------------------


def _append_three(journal) -> None:
    assert journal.append(_occ("occ-1", 1, "ref://a", D1)).status == "appended"
    assert journal.append(_occ("occ-2", 2, "ref://b", D2)).status == "appended"
    assert journal.append(_occ("occ-3", 3, "ref://c", D3)).status == "appended"


def _ack_one(journal, n: int) -> None:
    ref, content_digest = f"ref://{chr(96 + n)}", (D1, D2, D3)[n - 1]
    journal.acknowledge(f"occ-{n}", _record_digest(_occ(f"occ-{n}", n, ref, content_digest)))


def test_j_three_acks_then_reload_keeps_cursor_three(tmp_path):
    _AR, _CE, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path)
    _append_three(journal)
    _ack_one(journal, 1)
    _ack_one(journal, 2)
    _ack_one(journal, 3)
    reloaded = OccurrenceJournal(tmp_path)  # fresh journal on the same folder
    assert reloaded.cursor == 3
    assert json.loads(_raw(tmp_path / "ack.json"))["sequence"] == 3


def test_j_ack_two_reload_ack_three(tmp_path):
    _AR, _CE, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path)
    _append_three(journal)
    _ack_one(journal, 1)
    restarted = OccurrenceJournal(tmp_path)
    assert restarted.cursor == 1
    _ack_one(restarted, 2)
    assert restarted.cursor == 2
    again = OccurrenceJournal(tmp_path)  # the second ack survived the reload
    assert again.cursor == 2
    _ack_one(again, 3)
    assert OccurrenceJournal(tmp_path).cursor == 3


# --------------------------------------------------------------------------
# (k) record-digest identity: same content, different references
# --------------------------------------------------------------------------


def test_k_same_content_digest_other_evidence_is_conflict(tmp_path):
    _AR, _CE, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path)
    original = _occ("occ-1", 1, "ref://a", D1, ("ev-1",))
    assert journal.append(original).status == "appended"
    offer = _occ("occ-1", 1, "ref://a", D1, ("ev-2",))  # same content_digest
    occ_file, quarantine_file, _ack = _files(tmp_path)
    occ_before = _raw(occ_file)

    conflict = journal.append(offer)
    assert conflict.status == "conflict", (
        "same content digest with other evidence_refs is a conflict, not existing"
    )
    entry = _lines(quarantine_file)[0]
    assert entry["stored_digest"] == _record_digest(original)
    assert entry["offered"]["digest"] == _record_digest(offer)
    assert _raw(occ_file) == occ_before, "the original record is never overwritten"


def test_k_repeat_after_conflict_is_refused(tmp_path):
    _AR, CollectionError, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path)
    original = _occ("occ-1", 1, "ref://a", D1)
    assert journal.append(original).status == "appended"
    ack = journal.acknowledge("occ-1", _record_digest(original))
    assert ack.repeated is False
    ack_bytes = _raw(tmp_path / "ack.json")
    assert journal.append(_occ("occ-1", 1, "ref://b", D2)).status == "conflict"
    with pytest.raises(CollectionError):
        journal.acknowledge("occ-1", _record_digest(original))  # exact repeat, conflicted now
    assert _raw(tmp_path / "ack.json") == ack_bytes, "ack.json stays byte-identical"


# --------------------------------------------------------------------------
# (l) quarantine damage fails closed at construction and before writes
# --------------------------------------------------------------------------


def _seed_conflict(root: Path) -> None:
    _AR, _CE, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(root)
    assert journal.append(_occ("occ-1", 1, "ref://a", D1)).status == "appended"
    assert journal.append(_occ("occ-1", 1, "ref://b", D2)).status == "conflict"


@pytest.mark.parametrize(
    ("label", "mutate"),
    [
        ("malformed json", lambda q, valid: q.write_bytes(b"{not json\n")),
        ("blank line", lambda q, valid: q.write_bytes(valid + b"\n")),
        ("partial tail", lambda q, valid: q.write_bytes(valid[:-3])),
        (
            "unknown field set",
            lambda q, valid: q.write_bytes(
                (json.dumps({**_lines(q)[0], "note": "extra"}, sort_keys=True) + "\n").encode("utf-8")
            ),
        ),
        (
            "wrong reason",
            lambda q, valid: q.write_bytes(
                (json.dumps({**_lines(q)[0], "reason": "bogus reason"}, sort_keys=True) + "\n").encode(
                    "utf-8"
                )
            ),
        ),
        (
            "wrong stored_digest format",
            lambda q, valid: q.write_bytes(
                (
                    json.dumps(
                        {**_lines(q)[0], "stored_digest": "sha256:" + "0" * 63},
                        sort_keys=True,
                    )
                    + "\n"
                ).encode("utf-8")
            ),
        ),
        (
            "offered record does not match its own digest",
            lambda q, valid: q.write_bytes(
                (
                    json.dumps(
                        {
                            **_lines(q)[0],
                            "offered": {
                                **_lines(q)[0]["offered"],
                                "content_ref": "ref://tampered",
                            },
                        },
                        sort_keys=True,
                    )
                    + "\n"
                ).encode("utf-8")
            ),
        ),
    ],
)
def test_l_damaged_quarantine_fails_closed(tmp_path, label, mutate):
    _AR, CollectionError, _CR, _OJ = _api()
    _seed_conflict(tmp_path)
    occ_file, quarantine_file, _ack = _files(tmp_path)
    occ_before = _raw(occ_file)
    valid = _raw(quarantine_file)
    mutate(quarantine_file, valid)
    with pytest.raises(CollectionError):
        _OJ(tmp_path)  # a damaged quarantine is refused at construction
    assert _raw(occ_file) == occ_before, f"[{label}] no other file is touched"


def test_l_damaged_quarantine_blocks_append(tmp_path):
    _AR, CollectionError, _CR, OccurrenceJournal = _api()
    _seed_conflict(tmp_path)
    journal = OccurrenceJournal(tmp_path)
    occ_file, quarantine_file, _ack = _files(tmp_path)
    occ_before = _raw(occ_file)
    quarantine_file.write_bytes(b"{torn\n")
    with pytest.raises(CollectionError):
        journal.append(_occ("occ-2", 2, "ref://c", D3))  # no write on a torn quarantine
    assert _raw(occ_file) == occ_before
    assert quarantine_file.read_bytes() == b"{torn\n", "no repair is attempted"


# --------------------------------------------------------------------------
# (m) capacity: only valid, unconflicted records consume max_pending
# --------------------------------------------------------------------------


def test_m_conflicted_occurrence_consumes_no_capacity(tmp_path):
    _AR, _CE, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path, max_pending=1)
    assert journal.append(_occ("occ-1", 1, "ref://a", D1)).status == "appended"
    assert journal.append(_occ("occ-1", 1, "ref://b", D2)).status == "conflict"
    freed = journal.append(_occ("occ-2", 2, "ref://c", D3))
    assert freed.status == "appended", (
        "a conflicted occurrence is ineligible and consumes no max_pending capacity"
    )


# --------------------------------------------------------------------------
# (n) journal components must be regular files: no symlink, folder or device
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["occurrences.jsonl", "quarantine.jsonl", "ack.json"])
@pytest.mark.parametrize("kind", ["symlink", "dangling", "folder"])
def test_n_non_regular_journal_component_refused(tmp_path, name, kind):
    _AR, CollectionError, _CR, _OJ = _api()
    if kind == "symlink":
        target = tmp_path / f"{name}.target"
        target.write_bytes(b"")  # a plausible-valid payload behind the link
        (tmp_path / name).symlink_to(target)
    elif kind == "dangling":
        (tmp_path / name).symlink_to(tmp_path / "does-not-exist")
    else:
        (tmp_path / name).mkdir()
    with pytest.raises(CollectionError):
        _OJ(tmp_path)  # refused before any content is read


@pytest.mark.parametrize("kind", ["symlink", "dangling", "folder"])
def test_n_ack_component_swapped_before_acknowledge_refused(tmp_path, kind):
    _AR, CollectionError, _CR, OccurrenceJournal = _api()
    root = tmp_path / "root"
    root.mkdir()
    journal = OccurrenceJournal(root)
    digest = journal.append(_occ()).record_digest
    ack, target = root / "ack.json", tmp_path / "outside"
    if kind == "folder":
        ack.mkdir()
    else:
        if kind == "symlink":
            target.write_bytes(b"not yours")
        ack.symlink_to(target)
    with pytest.raises(CollectionError):
        journal.acknowledge(_occ()["occurrence_id"], digest)
    assert journal.cursor == 0
    assert ack.is_dir() if kind == "folder" else ack.is_symlink()
    assert _raw(target) == (b"not yours" if kind == "symlink" else None)


# --------------------------------------------------------------------------
# (o) mapping keys: anything but a string key is CollectionError
# --------------------------------------------------------------------------


@pytest.mark.parametrize("bad_key", [1, None])
def test_o_non_string_mapping_key_is_collection_error(tmp_path, bad_key):
    _AR, CollectionError, _CR, OccurrenceJournal = _api()
    journal = OccurrenceJournal(tmp_path)
    occurrence = _occ()
    occurrence[bad_key] = "extra"
    with pytest.raises(CollectionError):
        journal.append(occurrence)  # never TypeError, and no write
    occ_file, quarantine_file, ack_file = _files(tmp_path)
    for path in (occ_file, quarantine_file, ack_file):
        assert _raw(path) is None
