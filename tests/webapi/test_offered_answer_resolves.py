"""easybutt0n-493: an answer the approval itself offered can always be given.

The resolve route takes ASCII only.  The zh buttons are not ASCII, so a click on
them was refused with 422 and the run stayed at its own question.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from lh_harness.prompt_texts import LOST_EXECUTOR_RESTART_ANSWERS

from .test_gate_owner_note_endpoint import _fixture, _post


@pytest.mark.parametrize("answer", LOST_EXECUTOR_RESTART_ANSWERS["zh"])
def test_an_offered_zh_answer_is_accepted(tmp_path: Path, answer: str) -> None:
    _root, state, client = _fixture(tmp_path)
    approval = state.create_approval(title="Ask", answers=list(LOST_EXECUTOR_RESTART_ANSWERS["zh"]))
    path = f"/api/runs/run-1/approvals/{approval.approval_id}/resolve"
    response = _post(client, path, {"action": "continue", "user_input": answer})
    assert response.status_code == 200, response.text
    resolved = state.get_approval(approval.approval_id)
    assert resolved is not None and resolved.user_input == answer


def test_other_text_stays_ascii_only(tmp_path: Path) -> None:
    _root, state, client = _fixture(tmp_path)
    offered = list(LOST_EXECUTOR_RESTART_ANSWERS["zh"])
    asked = state.create_approval(title="Ask", answers=offered)
    other = state.create_approval(title="Another question")
    for approval, text in ((asked, offered[1] + "!"), (other, offered[1])):
        path = f"/api/runs/run-1/approvals/{approval.approval_id}/resolve"
        response = _post(client, path, {"action": "continue", "user_input": text})
        assert response.status_code == 422, "only the exact answer of the same approval"
