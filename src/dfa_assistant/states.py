"""Run states and the transitions allowed between them (A2 section 7.6).

A run moves through fixed states, and a component acts only in the state that
admits it. This module is pure: it says which moves are legal. The Run Record
Store persists each move as an append-only log entry.
"""

from __future__ import annotations

from enum import Enum


class RunState(str, Enum):
    REGISTERED = "registered"
    PREPARED = "prepared"
    VALUES_IN_REVIEW = "values_in_review"
    FINDINGS_IN_REVIEW = "findings_in_review"
    REVIEWED = "reviewed"
    EXPORTED = "exported"
    HALTED = "halted"


class HaltReason(str, Enum):
    RULE_SET_INVALID = "rule_set_invalid"
    MODEL_UNAVAILABLE = "model_unavailable"
    CHECKSUM_CHANGED = "checksum_changed"
    REGISTRATION_MISMATCH = "registration_mismatch"

    @property
    def voids_run(self) -> bool:
        """A voided run can never resume; any later work needs a new run.

        A2 voids a run when an input checksum changes. A registration count
        mismatch is also treated as voiding, because PR-01 (one record per
        file) can no longer be trusted for that run.
        """
        return self in (HaltReason.CHECKSUM_CHANGED, HaltReason.REGISTRATION_MISMATCH)


class TransitionError(ValueError):
    """Raised for a move the state machine does not allow."""


# Forward moves. None is the state of a run that has no state entry yet.
_FORWARD: dict[RunState | None, frozenset[RunState]] = {
    None: frozenset({RunState.REGISTERED}),
    RunState.REGISTERED: frozenset({RunState.PREPARED}),
    RunState.PREPARED: frozenset({RunState.VALUES_IN_REVIEW}),
    RunState.VALUES_IN_REVIEW: frozenset({RunState.FINDINGS_IN_REVIEW}),
    # A corrected value sends the run back to value review (PR-18).
    RunState.FINDINGS_IN_REVIEW: frozenset({RunState.REVIEWED, RunState.VALUES_IN_REVIEW}),
    RunState.REVIEWED: frozenset({RunState.EXPORTED}),
    RunState.EXPORTED: frozenset(),
    RunState.HALTED: frozenset(),  # leaving Halted goes through resume_target()
}

TERMINAL = frozenset({RunState.EXPORTED})


def check_forward(current: RunState | None, target: RunState) -> None:
    """Raise TransitionError unless current -> target is a legal forward move."""
    if target is RunState.HALTED:
        raise TransitionError("use a halt, not a forward move, to enter Halted")
    if target not in _FORWARD[current]:
        name = current.value if current else "<new run>"
        raise TransitionError(f"illegal transition {name} -> {target.value}")


def check_halt(current: RunState | None) -> None:
    """A run can halt from any state except before it exists, after export, or while halted."""
    if current is None or current in TERMINAL or current is RunState.HALTED:
        name = current.value if current else "<new run>"
        raise TransitionError(f"cannot halt a run in state {name}")


def resume_target(halted_from: RunState, reason: HaltReason) -> RunState:
    """Return the state a halted run resumes into: the last completed state."""
    if reason.voids_run:
        raise TransitionError(f"run was voided ({reason.value}); start a new run")
    return halted_from
