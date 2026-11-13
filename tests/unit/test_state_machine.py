"""domain/state_machine.py: the transition table of plan 6.6."""

from __future__ import annotations

import pytest

from mammon.domain.contracts import APPROVED_STATES, BotState
from mammon.domain.state_machine import (
    ALLOWED_MOVES,
    TRANSITIONS,
    Event,
    IllegalTransition,
    check_move,
    next_state,
)

S = BotState

# Plan 6.6, row by row.
PLAN_ROWS = [
    (S.IDLE, Event.POLL, S.REVIEWING),
    (S.REVIEWING, Event.SKIP_OR_WAIT, S.IDLE),
    (S.REVIEWING, Event.HALT, S.HALTED_RISK_GUARD),
    (S.REVIEWING, Event.SNAPSHOT_STORED, S.INTERROGATING),
    (S.INTERROGATING, Event.NOTHING_TO_BUY, S.IDLE),
    (S.INTERROGATING, Event.SKIP_OR_WAIT, S.IDLE),
    (S.INTERROGATING, Event.HALT, S.HALTED_RISK_GUARD),
    (S.INTERROGATING, Event.SHADOW_BRIEF_POSTED, S.IDLE),
    (S.INTERROGATING, Event.BRIEF_POSTED, S.AWAITING_APPROVAL),
    (S.AWAITING_APPROVAL, Event.ABORTED_OR_EXPIRED, S.IDLE),
    (S.AWAITING_APPROVAL, Event.RECHECK_FAILED, S.IDLE),
    (S.AWAITING_APPROVAL, Event.APPROVED_MANUAL, S.AWAITING_MANUAL_FILL),
    (S.AWAITING_APPROVAL, Event.APPROVED_API, S.EXECUTING),
    (S.EXECUTING, Event.FILLS_DONE_SWEEP_NEEDED, S.AWAITING_T1_FX_SWEEP),
    (S.EXECUTING, Event.FILLS_DONE_NO_SWEEP, S.RECONCILED),
    (S.EXECUTING, Event.FRACTIONAL_REJECTED, S.HALTED_API_LIMITATION),
    (S.EXECUTING, Event.HALT, S.HALTED_RISK_GUARD),
    (S.HALTED_API_LIMITATION, Event.FALLBACK_CARD_POSTED, S.AWAITING_MANUAL_FILL),
    (S.AWAITING_MANUAL_FILL, Event.FILLS_DONE_SWEEP_NEEDED, S.AWAITING_T1_FX_SWEEP),
    (S.AWAITING_MANUAL_FILL, Event.FILLS_DONE_NO_SWEEP, S.RECONCILED),
    (S.AWAITING_MANUAL_FILL, Event.NO_FILL, S.IDLE),
    (S.AWAITING_T1_FX_SWEEP, Event.SWEEP_CLEAR, S.RECONCILED),
    (S.AWAITING_T1_FX_SWEEP, Event.HALT, S.HALTED_RISK_GUARD),
    (S.RECONCILED, Event.SUMMARY_POSTED, S.IDLE),
    (S.HALTED_RISK_GUARD, Event.RESUMED, S.IDLE),
]


@pytest.mark.parametrize(("state", "event", "target"), PLAN_ROWS)
def test_every_row_of_plan_6_6(state: BotState, event: Event, target: BotState) -> None:
    assert next_state(state, event) is target
    check_move(state, target)


def test_nothing_else_except_halts_from_working_states() -> None:
    extra = set(TRANSITIONS) - {(state, event) for state, event, _ in PLAN_ROWS}
    assert all(event is Event.HALT for _, event in extra)
    assert all(TRANSITIONS[key] is S.HALTED_RISK_GUARD for key in extra)


def test_idle_and_the_halt_itself_cannot_halt() -> None:
    for state in (S.IDLE, S.HALTED_RISK_GUARD):
        with pytest.raises(IllegalTransition):
            next_state(state, Event.HALT)


def test_a_cycle_cannot_skip_approval() -> None:
    for target in (S.EXECUTING, S.AWAITING_MANUAL_FILL):
        for source in (S.IDLE, S.REVIEWING, S.INTERROGATING):
            with pytest.raises(IllegalTransition):
                check_move(source, target)


def test_approved_states_are_entered_only_from_approval_or_the_api_fallback() -> None:
    sources = {source for source, target in ALLOWED_MOVES if target in APPROVED_STATES}
    assert sources == {S.AWAITING_APPROVAL, S.HALTED_API_LIMITATION}


def test_resume_is_the_only_way_out_of_a_halt() -> None:
    assert {(s, t) for s, t in ALLOWED_MOVES if s is S.HALTED_RISK_GUARD} == {
        (S.HALTED_RISK_GUARD, S.IDLE)
    }


def test_every_state_can_reach_idle() -> None:
    reachable_from: dict[BotState, set[BotState]] = {state: {state} for state in BotState}
    changed = True
    while changed:
        changed = False
        for source, target in ALLOWED_MOVES:
            before = len(reachable_from[source])
            reachable_from[source] |= reachable_from[target]
            changed |= len(reachable_from[source]) != before
    assert all(S.IDLE in reachable for reachable in reachable_from.values())


def test_an_unknown_move_is_refused_with_a_clear_message() -> None:
    with pytest.raises(IllegalTransition, match="APPROVED_API is not allowed in IDLE"):
        next_state(S.IDLE, Event.APPROVED_API)
