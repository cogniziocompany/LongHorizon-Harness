"""easybutt0n-493: the gate's own judge turns red for a skip, a missing test and an empty report."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "ci"))
from no_skip import verdict  # noqa: E402

JUNIT = '<testsuites><testsuite tests="{}" skipped="{}" failures="{}" errors="{}"/></testsuites>'


@pytest.mark.parametrize(
    "ran, skipped, failed, errors, collected, good",
    [
        (12, 0, 0, 0, "12 tests collected in 0.1s", True),
        (12, 1, 0, 0, "12 tests collected in 0.1s", False),
        (11, 0, 0, 0, "12 tests collected in 0.1s", False),
        (12, 0, 1, 0, "12 tests collected in 0.1s", False),
        (12, 0, 0, 1, "12 tests collected in 0.1s", False),
        (0, 0, 0, 0, "no tests collected in 0.1s", False),
    ],
)
def test_the_judge(ran, skipped, failed, errors, collected, good):
    assert verdict(JUNIT.format(ran, skipped, failed, errors), collected)[0] is good
