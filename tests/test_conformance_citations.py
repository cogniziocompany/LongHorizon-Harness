"""Anchor-citation conformance for tests/test_checkpoint_manifest_pin.py.

Review F3 (part B1): hand-written numeric ``manifest.py:NNN-MMM`` line cites
rot with every edit, so the pin test cites library code by ANCHOR --
``manifest.py[<anchor>]`` where ``<anchor>`` is a literal substring that
occurs EXACTLY ONCE in ``src/lh_harness/checkpoint/manifest.py`` and
identifies the cited code.  This test enforces both halves of that rule for
the pin file only (docs/CONFORMANCE.md is part B2 and is deliberately NOT
checked here):

1. every ``manifest.py[...]`` anchor in the pin test occurs exactly once in
   ``src/lh_harness/checkpoint/manifest.py``;
2. no numeric ``manifest.py:<digit>`` cite remains in the pin test.

No fixtures: the check reads the two files as plain text, resolved relative
to this file's location, so it runs from any working directory and imports
nothing from the library.
"""

from __future__ import annotations

import re
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
PIN_FILE = _TESTS_DIR / "test_checkpoint_manifest_pin.py"
MANIFEST_FILE = _TESTS_DIR.parent / "src" / "lh_harness" / "checkpoint" / "manifest.py"

_ANCHOR_CITE = re.compile(r"manifest\.py\[([^\[\]]+)\]")
_NUMERIC_CITE = re.compile(r"manifest\.py:\d+(?:-\d+)?")
_LNUMERIC_CITE = re.compile(r"manifest\.py L\d+(?:-\d+)?")


def test_conformance_citations_of_the_pin_test():
    pin_text = PIN_FILE.read_text(encoding="utf-8")
    manifest_text = MANIFEST_FILE.read_text(encoding="utf-8")

    anchors = _ANCHOR_CITE.findall(pin_text)
    assert anchors, f"no manifest.py[...] anchor cites found in {PIN_FILE.name}"

    failures = []
    for anchor in dict.fromkeys(anchors):  # distinct, in first-seen order
        count = manifest_text.count(anchor)
        if count != 1:
            failures.append(f"anchor {anchor!r} occurs {count} times (want exactly 1)")
    assert not failures, (
        "every pin-test anchor must occur exactly once in manifest.py:\n"
        + "\n".join(failures)
    )

    leftovers = _NUMERIC_CITE.findall(pin_text)
    assert leftovers == [], (
        f"numeric manifest.py cites remain in {PIN_FILE.name}: "
        f"{sorted(set(leftovers))}"
    )

    l_leftovers = _LNUMERIC_CITE.findall(pin_text)
    assert l_leftovers == [], (
        f"numeric manifest.py L-form cites remain in {PIN_FILE.name}: "
        f"{sorted(set(l_leftovers))}"
    )
