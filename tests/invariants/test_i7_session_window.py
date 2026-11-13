"""I7. No brief, card or order outside the safe session window with live `AFTERNOON` state
(plan section 7; spec invariant 4).

The session used here is Thursday 2026-12-03: open 14:30 UTC, close 21:00 UTC, so
`approve_by` is 20:30 UTC and `execute_by` is 20:50 UTC.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from builders import APPROVE_BY, EXECUTE_BY, NOW, make_report
from harness import CycleHarness
from pydantic import ValidationError

from mammon.ports.interactions import ButtonAction


def at(day: int, hour: int, minute: int, month: int = 12) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


def test_a_report_needs_approve_by_before_execute_by() -> None:
    assert make_report().approve_by_utc < make_report().execute_by_utc
    with pytest.raises(ValidationError):
        make_report(approve_by_utc=EXECUTE_BY, execute_by_utc=APPROVE_BY)
    with pytest.raises(ValidationError):
        make_report(approve_by_utc=EXECUTE_BY)


async def test_a_brief_is_raised_inside_the_window_in_regular_hours(
    cycle_harness: CycleHarness,
) -> None:
    """Phase 5. The positive case, so the tests below cannot pass by never briefing."""
    await cycle_harness.poll(now_utc=NOW, market_state="AFTERNOON")
    assert len(cycle_harness.briefs()) == 1


@pytest.mark.parametrize(
    "state", ["CLOSED", "PRE_MARKET_BEGIN", "AFTER_HOURS_BEGIN", "OVERNIGHT", "NONE", "MORNING"]
)
async def test_no_brief_unless_the_live_state_is_regular_hours(
    cycle_harness: CycleHarness, state: str
) -> None:
    """Phase 5. The calendar says open, the broker does not: the broker wins."""
    await cycle_harness.poll(now_utc=NOW, market_state=state)
    assert list(cycle_harness.briefs()) == []
    assert list(cycle_harness.intents()) == []


@pytest.mark.parametrize(
    "moment",
    [
        at(3, 14, 31),  # one minute after the open: before open plus five
        at(3, 20, 31),  # one minute after approve_by
        at(3, 21, 30),  # after the close
        at(5, 15, 0),  # Saturday
        at(26, 15, 0, month=11),  # Thanksgiving: closed
        at(27, 17, 45, month=11),  # early close day: 12:45 New York, after its 12:30 approve_by
    ],
    ids=["just opened", "past approve_by", "closed", "Saturday", "holiday", "early close"],
)
async def test_no_brief_outside_the_session_window(
    cycle_harness: CycleHarness, moment: datetime
) -> None:
    """Phase 5. Here the broker claims regular hours and the calendar says no: no brief."""
    await cycle_harness.poll(now_utc=moment, market_state="AFTERNOON")
    assert list(cycle_harness.briefs()) == []


async def test_approve_after_the_deadline_gives_no_card_and_no_intent(
    cycle_harness: CycleHarness,
) -> None:
    """Phase 5."""
    await cycle_harness.poll(now_utc=NOW)
    late = APPROVE_BY + timedelta(minutes=1)
    await cycle_harness.press(ButtonAction.APPROVE, user_id=cycle_harness.approver_id, at_utc=late)
    assert list(cycle_harness.order_cards()) == []
    assert list(cycle_harness.intents()) == []


async def test_approve_when_the_market_has_paused_gives_no_card(
    cycle_harness: CycleHarness,
) -> None:
    """Phase 5. A halt after the brief: Approve re-checks the live state and refuses."""
    await cycle_harness.poll(now_utc=NOW)
    await cycle_harness.poll(now_utc=NOW + timedelta(minutes=5), market_state="CLOSED")
    await cycle_harness.press(
        ButtonAction.APPROVE,
        user_id=cycle_harness.approver_id,
        at_utc=NOW + timedelta(minutes=6),
    )
    assert list(cycle_harness.order_cards()) == []
    assert list(cycle_harness.intents()) == []
