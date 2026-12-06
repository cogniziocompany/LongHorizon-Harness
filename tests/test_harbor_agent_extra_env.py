"""Regression test for ``CuaHarnessClaudeCodeAgent`` under harbor 0.18.0 (easybutt0n-414).

harbor 0.18.0's ``BaseAgent.extra_env`` is a read-only ``@property`` (it
returns ``dict(self._extra_env)`` and has no setter), so the old
``self.extra_env = dict(extra_env or {})`` assignment in the constructor
raised ``AttributeError: property 'extra_env' has no setter`` at
construction time.  The agent now stores the constructor-provided
``extra_env`` on the private ``_extra_env`` attribute (the same attribute
``BaseAgent.__init__`` already populates) and reads that attribute for its
own env lookups.  Because the base property reads ``self._extra_env``, the
value is visible through the public ``extra_env`` accessor with no override.
"""

from __future__ import annotations

import importlib.metadata
import sys
import pytest
from pathlib import Path

# The agent lives in the TB-harness source tree, not the top-level package.
_REPO_ROOT = Path(__file__).resolve().parent.parent
_TB_HARNESS_SRC = _REPO_ROOT / "eval" / "TB-harness" / "Harness" / "src"
if str(_TB_HARNESS_SRC) not in sys.path:
    sys.path.insert(0, str(_TB_HARNESS_SRC))

# Skip where harbor is absent; the changed path is exercised where harbor 0.18.0 is installed.
pytest.importorskip("harbor")


def test_agent_constructs_with_extra_env_under_harbor_018(tmp_path: Path) -> None:
    # The regression is specific to harbor 0.18.0's read-only property; fail
    # loudly instead of passing silently if the test ever runs elsewhere.
    harbor_version = importlib.metadata.version("harbor")
    assert harbor_version == "0.18.0", (
        f"this regression test requires pinned harbor 0.18.0, found {harbor_version}"
    )

    from harbor_agent import CuaHarnessClaudeCodeAgent

    # Before the fix this raised
    # AttributeError: property 'extra_env' has no setter.
    agent = CuaHarnessClaudeCodeAgent(
        logs_dir=tmp_path / "logs",
        extra_env={"A": "1"},
    )

    # Construction succeeded; the provided env is visible through the class's
    # own env attribute (the private attribute backing its env lookups).
    assert agent._extra_env == {"A": "1"}
    assert agent._extra_env.get("A") == "1"

    # The value is also readable through harbor's read-only property, which
    # returns a copy of the same dict ``BaseAgent.__init__`` stored.
    assert agent.extra_env == {"A": "1"}
    assert agent.extra_env.get("A") == "1"
