import pytest

from dfa_assistant.states import (
    HaltReason,
    RunState,
    TransitionError,
    check_forward,
    check_halt,
    resume_target,
)

S = RunState

NORMAL_PATH = [None, S.REGISTERED, S.PREPARED, S.VALUES_IN_REVIEW, S.FINDINGS_IN_REVIEW, S.REVIEWED, S.EXPORTED]


def test_normal_path_is_legal():
    for current, target in zip(NORMAL_PATH, NORMAL_PATH[1:]):
        check_forward(current, target)


def test_correction_returns_findings_review_to_value_review():
    check_forward(S.FINDINGS_IN_REVIEW, S.VALUES_IN_REVIEW)


@pytest.mark.parametrize(
    "current,target",
    [
        (None, S.PREPARED),  # a run must register first
        (S.REGISTERED, S.VALUES_IN_REVIEW),  # cannot skip preparation
        (S.VALUES_IN_REVIEW, S.REVIEWED),  # cannot skip evaluation
        (S.VALUES_IN_REVIEW, S.EXPORTED),  # export needs a reviewed run
        (S.REVIEWED, S.VALUES_IN_REVIEW),  # A2: Reviewed leads only to Exported
        (S.EXPORTED, S.VALUES_IN_REVIEW),  # Exported is terminal
        (S.PREPARED, S.REGISTERED),  # no moving backwards
    ],
)
def test_illegal_forward_moves_are_refused(current, target):
    with pytest.raises(TransitionError, match="illegal transition"):
        check_forward(current, target)


def test_halted_is_entered_only_by_a_halt():
    with pytest.raises(TransitionError, match="use a halt"):
        check_forward(S.PREPARED, S.HALTED)


@pytest.mark.parametrize("state", [S.REGISTERED, S.PREPARED, S.VALUES_IN_REVIEW, S.FINDINGS_IN_REVIEW, S.REVIEWED])
def test_any_live_state_can_halt(state):
    check_halt(state)


@pytest.mark.parametrize("state", [None, S.EXPORTED, S.HALTED])
def test_halt_refused_before_start_after_export_or_while_halted(state):
    with pytest.raises(TransitionError, match="cannot halt"):
        check_halt(state)


def test_model_unavailable_resumes_into_the_state_it_halted_from():
    assert resume_target(S.PREPARED, HaltReason.MODEL_UNAVAILABLE) is S.PREPARED


@pytest.mark.parametrize("reason", [HaltReason.CHECKSUM_CHANGED, HaltReason.REGISTRATION_MISMATCH])
def test_voiding_halts_cannot_resume(reason):
    assert reason.voids_run
    with pytest.raises(TransitionError, match="voided"):
        resume_target(S.VALUES_IN_REVIEW, reason)
