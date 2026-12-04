"""Anchor-citation conformance for the pin test, docs/CONFORMANCE.md and tests/test_checkpoint_manifest.py.

Review F3: hand-written numeric ``manifest.py:NNN-MMM`` line cites rot with
every edit, so the pin test (part B1), docs/CONFORMANCE.md (part B2) and tests/test_checkpoint_manifest.py cite
library code by ANCHOR -- ``manifest.py[<anchor>]`` where ``<anchor>`` is a
literal substring that occurs EXACTLY ONCE in
``src/lh_harness/checkpoint/manifest.py`` and identifies the cited code.
For each of the three files this test enforces:

1. every ``manifest.py[...]`` anchor occurs exactly once in
   ``src/lh_harness/checkpoint/manifest.py``;
2. no numeric ``manifest.py:<digit>`` cite remains;
3. no numeric ``manifest.py L<digit>`` cite remains.

Line references into the pin DOCUMENT (``L181-187`` with no ``manifest.py``
prefix) are stable by design and are not checked.  A negative-control test
proves the checker rejects a non-unique anchor, a missing anchor and both
numeric forms.

No fixtures: the check reads the files as plain text, resolved relative to
this file's location, so it runs from any working directory and imports
nothing from the library.
"""

from __future__ import annotations

import re
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
PIN_FILE = _TESTS_DIR / "test_checkpoint_manifest_pin.py"
CONFORMANCE_FILE = _TESTS_DIR.parent / "docs" / "CONFORMANCE.md"
CHECKPOINT_TEST_FILE = _TESTS_DIR / "test_checkpoint_manifest.py"
MANIFEST_FILE = _TESTS_DIR.parent / "src" / "lh_harness" / "checkpoint" / "manifest.py"

_ANCHOR_CITE = re.compile(r"manifest\.py\[([^\[\]]+)\]")
_NUMERIC_CITE = re.compile(r"manifest\.py:\d+(?:-\d+)?")
_LNUMERIC_CITE = re.compile(r"manifest\.py L\d+(?:-\d+)?")


def _citation_failures(text: str, manifest_text: str) -> list[str]:
    """Return one line per rule violation in ``text`` (empty = conforming)."""
    failures = []
    # A cite whose anchor contains square brackets is not matched by _ANCHOR_CITE and would be
    # skipped silently (the row-103 defect of the first B2a batch): every opening must parse.
    opened = text.count("manifest.py[")
    parsed = len(_ANCHOR_CITE.findall(text))
    if opened != parsed:
        failures.append(
            f"{opened - parsed} manifest.py[ cite(s) the anchor pattern cannot parse "
            "(square brackets inside an anchor?)"
        )
    for anchor in dict.fromkeys(_ANCHOR_CITE.findall(text)):  # distinct, first-seen order
        count = manifest_text.count(anchor)
        if count != 1:
            failures.append(f"anchor {anchor!r} occurs {count} times (want exactly 1)")
    for cite in sorted(set(_NUMERIC_CITE.findall(text))):
        failures.append(f"numeric cite {cite!r} remains")
    for cite in sorted(set(_LNUMERIC_CITE.findall(text))):
        failures.append(f"numeric L-form cite {cite!r} remains")
    return failures


def _check_file(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    manifest_text = MANIFEST_FILE.read_text(encoding="utf-8")
    assert _ANCHOR_CITE.findall(text), f"no manifest.py[...] anchor cites found in {path.name}"
    failures = _citation_failures(text, manifest_text)
    assert not failures, f"citation rule violations in {path.name}:\n" + "\n".join(failures)


def test_conformance_citations_of_the_pin_test():
    _check_file(PIN_FILE)


def test_conformance_citations_of_conformance_md():
    _check_file(CONFORMANCE_FILE)


def test_conformance_citations_of_the_checkpoint_manifest_tests():
    _check_file(CHECKPOINT_TEST_FILE)


def test_checker_rejects_bad_citations():
    manifest_text = "alpha unique\nbeta twice\nbeta twice\n"
    good = "see manifest.py[alpha unique]"
    assert _citation_failures(good, manifest_text) == []
    bad = (
        "manifest.py[beta twice] manifest.py[not there] "
        "manifest.py:12-14 manifest.py L99 manifest.py[a[0]]"
    )
    failures = _citation_failures(bad, manifest_text)
    assert any("'beta twice' occurs 2 times" in f for f in failures), failures
    assert any("'not there' occurs 0 times" in f for f in failures), failures
    assert any("numeric cite 'manifest.py:12-14'" in f for f in failures), failures
    assert any("numeric L-form cite 'manifest.py L99'" in f for f in failures), failures
    assert any("cannot parse" in f for f in failures), failures
    assert len(failures) == 5, failures
