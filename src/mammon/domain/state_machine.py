"""The cycle state machine (spec 3.1, plan 6.6).

The table maps (state, event) to the next state. Anything not in it is refused, so a
workflow cannot move a cycle along a path the plan does not describe. The ledger records
every transition before its side effect (amendment A14).

One addition to plan 6.6: a HALT event is accepted from every working state. Plan 6.16
names halts that arise after approval (fee model drift, settlement overdue, interest
charged, a "cannot happen" assertion), and stopping is always the safe direction.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from mammon.domain.contracts import BotState, ContractViolation

S = BotState


class Event(StrEnum):
    POLL = "POLL"  # daily poll, catch-up at start, /mammon review
    SKIP_OR_WAIT = "SKIP_OR_WAIT"  # a skip or wait condition (plan 6.16)
    HALT = "HALT"  # a halt condition
    SNAPSHOT_STORED = "SNAPSHOT_STORED"
    NOTHING_TO_BUY = "NOTHING_TO_BUY"  # below the minimum, or a friction hold
    SHADOW_BRIEF_POSTED = "SHADOW_BRIEF_POSTED"  # stage SHADOW: brief without buttons
    BRIEF_POSTED = "BRIEF_POSTED"  # all gates passed, brief with buttons
    ABORTED_OR_EXPIRED = "ABORTED_OR_EXPIRED"  # Abort, or approve_by passed
    RECHECK_FAILED = "RECHECK_FAILED"  # Approve, but the fresh re-check failed or the plan changed
    APPROVED_MANUAL = "APPROVED_MANUAL"  # Approve on the manual channel, card posted
    APPROVED_API = "APPROVED_API"  # Approve on the API channel
    FILLS_DONE_SWEEP_NEEDED = "FILLS_DONE_SWEEP_NEEDED"
    FILLS_DONE_NO_SWEEP = "FILLS_DONE_NO_SWEEP"  # USD cash covered the purchase and its fees
    FRACTIONAL_REJECTED = "FRACTIONAL_REJECTED"  # the broker refused a fractional quantity
    FALLBACK_CARD_POSTED = "FALLBACK_CARD_POSTED"  # card for the legs not yet placed
    NO_FILL = "NO_FILL"  # Cancel, or execute_by passed with no fill
    SWEEP_CLEAR = "SWEEP_CLEAR"
    SUMMARY_POSTED = "SUMMARY_POSTED"
    RESUMED = "RESUMED"  # /mammon resume, and the cause is gone


_TABLE: dict[tuple[BotState, Event], BotState] = {
    (S.IDLE, Event.POLL): S.REVIEWING,
    (S.REVIEWING, Event.SKIP_OR_WAIT): S.IDLE,
    (S.REVIEWING, Event.SNAPSHOT_STORED): S.INTERROGATING,
    (S.INTERROGATING, Event.NOTHING_TO_BUY): S.IDLE,
    (S.INTERROGATING, Event.SKIP_OR_WAIT): S.IDLE,
    (S.INTERROGATING, Event.SHADOW_BRIEF_POSTED): S.IDLE,
    (S.INTERROGATING, Event.BRIEF_POSTED): S.AWAITING_APPROVAL,
    (S.AWAITING_APPROVAL, Event.ABORTED_OR_EXPIRED): S.IDLE,
    (S.AWAITING_APPROVAL, Event.RECHECK_FAILED): S.IDLE,
    (S.AWAITING_APPROVAL, Event.APPROVED_MANUAL): S.AWAITING_MANUAL_FILL,
    (S.AWAITING_APPROVAL, Event.APPROVED_API): S.EXECUTING,
    (S.EXECUTING, Event.FILLS_DONE_SWEEP_NEEDED): S.AWAITING_T1_FX_SWEEP,
    (S.EXECUTING, Event.FILLS_DONE_NO_SWEEP): S.RECONCILED,
    (S.EXECUTING, Event.FRACTIONAL_REJECTED): S.HALTED_API_LIMITATION,
    (S.HALTED_API_LIMITATION, Event.FALLBACK_CARD_POSTED): S.AWAITING_MANUAL_FILL,
    (S.AWAITING_MANUAL_FILL, Event.FILLS_DONE_SWEEP_NEEDED): S.AWAITING_T1_FX_SWEEP,
    (S.AWAITING_MANUAL_FILL, Event.FILLS_DONE_NO_SWEEP): S.RECONCILED,
    (S.AWAITING_MANUAL_FILL, Event.NO_FILL): S.IDLE,
    (S.AWAITING_T1_FX_SWEEP, Event.SWEEP_CLEAR): S.RECONCILED,
    (S.RECONCILED, Event.SUMMARY_POSTED): S.IDLE,
    (S.HALTED_RISK_GUARD, Event.RESUMED): S.IDLE,
}
# HALT from every working state (see the module text).
_WORKING: Final = (
    S.REVIEWING,
    S.INTERROGATING,
    S.AWAITING_APPROVAL,
    S.EXECUTING,
    S.AWAITING_MANUAL_FILL,
    S.AWAITING_T1_FX_SWEEP,
    S.RECONCILED,
    S.HALTED_API_LIMITATION,
)
for _state in _WORKING:
    _TABLE[(_state, Event.HALT)] = S.HALTED_RISK_GUARD

TRANSITIONS: Final[Mapping[tuple[BotState, Event], BotState]] = MappingProxyType(_TABLE)
ALLOWED_MOVES: Final[frozenset[tuple[BotState, BotState]]] = frozenset(
    (state, target) for (state, _), target in _TABLE.items()
)


class IllegalTransition(ContractViolation):
    """A move the state machine does not allow."""


def next_state(state: BotState, event: Event) -> BotState:
    """The state after `event` in `state`, or IllegalTransition."""
    try:
        return TRANSITIONS[(state, event)]
    except KeyError:
        raise IllegalTransition(f"{event} is not allowed in {state}") from None


def check_move(source: BotState, target: BotState) -> None:
    """Refuse a move from `source` to `target` that no event produces (for the ledger)."""
    if (source, target) not in ALLOWED_MOVES:
        raise IllegalTransition(f"no transition from {source} to {target}")
