"""Tests for the fixed word of a run that could not be blocked.

easybutt0n-440, slice 2, part J5: a model-only run can fail BEFORE any
worker starts (the block could not be made) or AFTER the worker ran (the
relay died).  Both end with ONE fixed word, ``isolation_unavailable``, and
the text behind the colon is read by people and by the connector, never by
the classifier.  The classifier must answer None for every such text, and
nothing may ever give the run a successor.

This file carries the EXPECTED values (the ten sentences, word for word);
the module ``lh_harness.isolation_failure`` carries the implementation.

The module is imported INSIDE each test, on purpose: a collection-time
ImportError would stand in for the whole file, and every mutation of the
module must be attributable to a NAMED test.
"""

from __future__ import annotations

import importlib

import pytest

WORD = "isolation_unavailable"

BEFORE_GO_EXPECTED = (
    "relay start",
    "relay socket",
    "relay test",
    "block probe",
    "namespace",
    "view",
    "launch",
    "no go",
)

AFTER_GO_EXPECTED = (
    "relay died",
    "supervisor restarted",
)

# The ten sentences, word for word.
SENTENCES_EXPECTED = {
    "relay start": (
        "The run was not started: the model relay could not be started, "
        "so nothing ran."
    ),
    "relay socket": (
        "The run was not started: the model relay's socket could not be "
        "brought into the blocked space, so nothing ran."
    ),
    "relay test": (
        "The run was not started: the model relay did not answer the way it "
        "must, so nothing ran."
    ),
    "block probe": (
        "The run was not started: the network block could not be proved, "
        "so nothing ran."
    ),
    "namespace": (
        "The run was not started: the blocked space could not be made on "
        "this node, so nothing ran."
    ),
    "view": (
        "The run was not started: the disk view of the run is not what it "
        "must be, so nothing ran."
    ),
    "launch": (
        "The run was not started: the start of the blocked worker failed, "
        "so nothing ran."
    ),
    "no go": (
        "The run was not started: the harness did not confirm the block in "
        "time, so nothing ran."
    ),
    "relay died": (
        "The run was stopped: the model relay ended, so the blocked "
        "connection to the model is gone."
    ),
    "supervisor restarted": (
        "The run was stopped: the harness service was restarted, and a "
        "blocked run is never taken over, only started again."
    ),
}

FOREIGN_SUB_STEPS = (
    "relay timeout",
    "cover",
    "timeout",
    "rate_limit",
    "429",
)


def _mod():
    """Import the module lazily, so each test owns its own red line."""
    return importlib.import_module("lh_harness.isolation_failure")


# --- well formed -----------------------------------------------------------


@pytest.mark.parametrize("sub_step", ["relay died", "supervisor restarted"])
def test_a_well_formed_reason_is_the_word_and_names_its_sub_step(sub_step: str) -> None:
    m = _mod()
    text = f"{m.ISOLATION_UNAVAILABLE}: {sub_step}"
    assert m.is_isolation_unavailable(text.lower()) is True
    assert m.sub_step_of(text.lower()) == sub_step


def test_b_reason_and_sentence_come_out_of_the_constants() -> None:
    m = _mod()
    assert m.reason("relay died") == f"{WORD}: relay died"
    assert m.sentence("relay died") == SENTENCES_EXPECTED["relay died"]


# --- the joined text of the launcher ----------------------------------------


def test_c_the_joined_text_carries_the_word_in_the_first_pipe_part() -> None:
    m = _mod()
    text = "isolation_unavailable: view | worker disappeared | run failed"
    assert m.is_isolation_unavailable(text.lower()) is True
    assert m.sub_step_of(text.lower()) == "view"


def test_d_the_joined_text_carries_the_word_in_the_second_pipe_part() -> None:
    m = _mod()
    text = "worker disappeared | isolation_unavailable: relay died | run failed"
    assert m.is_isolation_unavailable(text.lower()) is True
    assert m.sub_step_of(text.lower()) == "relay died"


# --- the word alone --------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "isolation_unavailable",
        "isolation_unavailable | run failed",
    ],
)
def test_e_the_word_alone_is_the_word_and_has_no_sub_step(text: str) -> None:
    m = _mod()
    assert m.is_isolation_unavailable(text.lower()) is True
    assert m.sub_step_of(text.lower()) is None


# --- the ten sub-steps round trip ------------------------------------------


@pytest.mark.parametrize("sub_step", BEFORE_GO_EXPECTED + AFTER_GO_EXPECTED)
def test_f_every_sub_step_round_trips(sub_step: str) -> None:
    m = _mod()
    assert m.reason(sub_step) == f"{WORD}: {sub_step}"
    assert m.sentence(sub_step) == SENTENCES_EXPECTED[sub_step]
    assert m.is_isolation_unavailable(m.reason(sub_step).lower()) is True
    assert m.sub_step_of(m.reason(sub_step).lower()) == sub_step


# --- a foreign sub-step ----------------------------------------------------


@pytest.mark.parametrize("foreign", FOREIGN_SUB_STEPS)
def test_g_a_foreign_sub_step_is_the_word_but_never_a_sub_step(foreign: str) -> None:
    m = _mod()
    text = f"{WORD}: {foreign}"
    assert m.is_isolation_unavailable(text.lower()) is True
    assert m.sub_step_of(text.lower()) is None


# --- not the word ----------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "isolation_unavailable-x",
        "x-isolation_unavailable",
        "my isolation_unavailable",
        "q-isolation_unavailable-7",
        "control/isolation_unavailable.json",
        "",
        "executor isolation",
        "role isolation",
    ],
)
def test_h_a_text_that_is_not_the_word_is_not_the_word(text: str) -> None:
    m = _mod()
    assert m.is_isolation_unavailable(text.lower()) is False
    assert m.sub_step_of(text.lower()) is None


def test_i_the_marker_file_name_beside_the_word_neither_hides_nor_is_it() -> None:
    m = _mod()
    text = "isolation_unavailable: view | marker isolation_unavailable.json"
    assert m.is_isolation_unavailable(text.lower()) is True
    assert m.sub_step_of(text.lower()) == "view"


# --- the shape of the reason ------------------------------------------------


@pytest.mark.parametrize("sub_step", BEFORE_GO_EXPECTED + AFTER_GO_EXPECTED)
def test_j_the_reason_is_the_word_and_the_sub_step_and_nothing_else(
    sub_step: str,
) -> None:
    m = _mod()
    reason = m.reason(sub_step)
    assert reason == f"{WORD}: {sub_step}"
    assert reason.startswith(f"{WORD}: ")
    assert SENTENCES_EXPECTED[sub_step] not in reason
    assert len(reason.split(": ")) == 2


# --- the ValueError cases ---------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "relay timeout",
        "cover",
        "timeout",
        "rate_limit",
        "429",
        WORD,
        "",
        "not a sub step",
    ],
)
def test_k_reason_and_sentence_refuse_a_sub_step_that_is_not_one(bad: str) -> None:
    m = _mod()
    with pytest.raises(ValueError):
        m.reason(bad)
    with pytest.raises(ValueError):
        m.sentence(bad)


# --- the ten sentences -------------------------------------------------------


def test_l_there_are_exactly_ten_sentences() -> None:
    m = _mod()
    assert len(m.SENTENCES) == 10
    assert set(m.SENTENCES) == set(SENTENCES_EXPECTED)
    assert m.SENTENCES == SENTENCES_EXPECTED


@pytest.mark.parametrize("sub_step", BEFORE_GO_EXPECTED)
def test_m_a_before_go_sentence_says_the_run_was_not_started(sub_step: str) -> None:
    m = _mod()
    sentence = m.SENTENCES[sub_step]
    assert sentence.startswith("The run was not started: ")
    assert not sentence.startswith("The run was stopped: ")


@pytest.mark.parametrize("sub_step", AFTER_GO_EXPECTED)
def test_n_an_after_go_sentence_says_the_run_was_stopped(sub_step: str) -> None:
    m = _mod()
    sentence = m.SENTENCES[sub_step]
    assert sentence.startswith("The run was stopped: ")
    assert not sentence.startswith("The run was not started: ")


@pytest.mark.parametrize("sub_step", BEFORE_GO_EXPECTED + AFTER_GO_EXPECTED)
def test_o_a_sentence_carries_exactly_one_colon(sub_step: str) -> None:
    m = _mod()
    sentence = m.SENTENCES[sub_step]
    assert sentence.count(":") == 1
    assert sentence.count(": ") == 1


# --- the shape of the constants ---------------------------------------------


def test_p_the_sub_steps_are_before_go_then_after_go() -> None:
    m = _mod()
    assert m.SUB_STEPS == m.BEFORE_GO + m.AFTER_GO
    assert m.BEFORE_GO == BEFORE_GO_EXPECTED
    assert m.AFTER_GO == AFTER_GO_EXPECTED
    assert len(m.BEFORE_GO) == 8
    assert len(m.AFTER_GO) == 2


def test_q_the_word_is_the_one_fixed_word() -> None:
    m = _mod()
    assert m.ISOLATION_UNAVAILABLE == WORD


def test_r_the_sentences_cover_the_sub_steps_and_nothing_else() -> None:
    m = _mod()
    assert set(m.SENTENCES) == set(m.SUB_STEPS)
    assert set(m.SUB_STEPS) == set(BEFORE_GO_EXPECTED + AFTER_GO_EXPECTED)
    assert len(m.SUB_STEPS) == 10


# --- after the wiring: the classifier of the launcher ------------------------
#
# These are the wired cases: the launcher reads the word and answers None,
# so the run never gets a successor.  The word refuses on its own: a
# sub-step that reads like a rate limit is NOT one, and the word is read
# BEFORE the retryable signatures, so a text that carries both the word and
# a retryable word still refuses.

WIRED_NONE = (
    "isolation_unavailable: relay died",
    "isolation_unavailable: supervisor restarted",
    "isolation_unavailable: relay timeout",
    "isolation_unavailable: cover",
    "isolation_unavailable: 429",
    "isolation_unavailable: stalled_execution | run failed",
)


def _classify(text: str):
    from lh_harness.launcher import _classify_failure_cause

    return _classify_failure_cause(text)


@pytest.mark.parametrize("text", WIRED_NONE)
def test_s_the_wired_classifier_refuses_every_text_that_carries_the_word(text: str) -> None:
    assert _classify(text) is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("provider_timeout", "episode_timeout"),
        ("rate_limit", "provider_rate_limit"),
    ],
)
def test_t_the_wired_classifier_still_classifies_the_provider_causes(
    text: str, expected: str
) -> None:
    assert _classify(text) == expected
