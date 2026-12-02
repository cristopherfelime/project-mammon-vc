"""Second plan WP-02: act when due, not when the clock strikes.

The scenario table of WP-02, on the fake broker with a set clock. Session: Thursday
2026-12-03; the poll time 09:40 New York is 14:40 UTC (22:40 Malaysia), quiet hours start
at 16:30 UTC (00:30 Malaysia). Nothing touches the network, OpenD, Discord or `.env`.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from builders import APPROVER_ID, NOW
from cycle_world import CycleWorld

from mammon.app import catch_up, guarded, minute, poll
from mammon.domain.contracts import BotState, T1Observation
from mammon.ports.broker import CashFlow
from mammon.ports.interactions import ButtonAction
from mammon.ports.notifier import Notice, NoticeKind
from mammon.ports.repo import FACT_PAUSED
from mammon.workflows.context import FACT_LAST_REVIEW, FACT_STANDING_HALT, last_review
from mammon.workflows.due import (
    MAX_ATTEMPTS,
    interest_due,
    review_due,
    run_due,
    settlement_due,
)
from mammon.workflows.recovery import recover
from mammon.workflows.review import ReviewResult, run_review
from mammon.workflows.t1_reconcile import FACT_INTEREST_READ
from mammon.workflows.timers import tick

D = Decimal
POLL = datetime(2026, 12, 3, 14, 40, tzinfo=UTC)  # 09:40 New York, 22:40 Malaysia
WEDNESDAY = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
FRIDAY_EVENING = datetime(2026, 12, 4, 13, 0, tzinfo=UTC)  # Friday 21:00 Malaysia


@pytest.fixture
def world(tmp_path: Path) -> Iterator[CycleWorld]:
    built = CycleWorld(tmp_path)
    yield built
    built.close()


def logs(world: CycleWorld, word: str) -> list[Notice]:
    return [n for n in world.notifier.notices() if n.kind is NoticeKind.LOG and word in n.title]


async def at(world: CycleWorld, moment: datetime) -> str:
    """One minute job at `moment`, exactly as the scheduler runs it."""
    world.clock.now = moment
    return await minute(world.deps)


async def bought(world: CycleWorld, moment: datetime) -> str:
    """A brief at `moment`, approved, every leg placed: the cycle waits for the sweep."""
    world.clock.now = moment
    await poll(world.deps)
    await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=moment)
    cycle_id = world.briefs()[-1].report.cycle_id
    for tracked in world.repo.intents(cycle_id):
        world.broker.manual_buy(tracked.intent.code, tracked.intent.target_notional_usd)
    await world.press(ButtonAction.DONE, user_id=APPROVER_ID, at_utc=moment + timedelta(minutes=5))
    cycle = world.repo.get_cycle(cycle_id)
    assert cycle is not None and cycle.state is BotState.AWAITING_T1_FX_SWEEP
    return cycle_id


# --- start-up order (RF-03) --------------------------------------------------------------------


async def test_started_late_with_yesterdays_brief_still_open(world: CycleWorld) -> None:
    world.clock.now = WEDNESDAY
    await poll(world.deps)
    (old,) = world.briefs()
    world.clock.now = NOW + timedelta(minutes=10)  # Thursday 23:10 Malaysia
    await recover(world.deps)
    await tick(world.deps)  # what app.run does before the catch-up
    result = await catch_up(world.deps)
    assert isinstance(result, ReviewResult) and result.briefed
    assert len(world.briefs()) == 2
    stale = world.repo.get_cycle(old.report.cycle_id)
    assert stale is not None and stale.outcome == "APPROVAL_EXPIRED"


# --- review when due (RF-02, RF-04) ------------------------------------------------------------


async def test_opend_down_at_the_poll_then_up_brings_a_brief(world: CycleWorld) -> None:
    world.broker.online = False
    world.clock.now = POLL
    await poll(world.deps)
    assert world.briefs() == []
    assert world.repo.get_alert("WAIT:OPEND_UNAVAILABLE") is not None
    world.broker.online = True
    await at(world, POLL + timedelta(minutes=10))  # inside the 15-minute interval
    assert world.briefs() == []
    await at(world, POLL + timedelta(minutes=15))
    assert len(world.briefs()) == 1
    alert = world.repo.get_alert("WAIT:OPEND_UNAVAILABLE")
    assert alert is not None and alert.resolved_at_utc is not None


async def test_a_late_deposit_gets_a_brief_with_one_skip_line_before_it(
    world: CycleWorld,
) -> None:
    world.broker.my_cash = D("30.00")
    world.clock.now = POLL
    await poll(world.deps)
    for minutes in range(1, 41):  # 22:41 to 23:20, every minute
        await at(world, POLL + timedelta(minutes=minutes))
    assert world.briefs() == []
    world.broker.my_cash = D("440.77")  # the deposit arrives at 23:20
    for minutes in range(41, 56):
        await at(world, POLL + timedelta(minutes=minutes))
    assert len(world.briefs()) == 1
    assert len(logs(world, "BELOW_MINIMUM")) == 1
    review = last_review(world.deps)
    assert review is not None and review.attempts == 4  # 22:40, 22:55, 23:10, 23:25


async def test_the_poll_and_the_minute_job_do_not_both_review(world: CycleWorld) -> None:
    world.broker.my_cash = D("30.00")
    world.clock.now = POLL
    await poll(world.deps)
    await at(world, POLL + timedelta(seconds=15))
    review = last_review(world.deps)
    assert review is not None and review.attempts == 1


async def test_no_review_before_the_poll_time(world: CycleWorld) -> None:
    world.clock.now = POLL - timedelta(minutes=1)
    assert await review_due(world.deps) == "NOT_IN_SESSION"
    assert world.repo.cycles_for_session(date(2026, 12, 3)) == []


async def test_no_repoll_after_a_brief(world: CycleWorld) -> None:
    world.clock.now = POLL
    await poll(world.deps)
    assert len(world.briefs()) == 1
    world.clock.now = POLL + timedelta(minutes=30)
    assert await review_due(world.deps) == "CYCLE_OPEN"
    world.clock.now = datetime(2026, 12, 3, 20, 31, tzinfo=UTC)
    await tick(world.deps)  # the brief expires at approve_by
    assert await review_due(world.deps) == "NOT_IN_SESSION"  # past the window anyway
    world.clock.now = POLL + timedelta(minutes=45)
    assert await review_due(world.deps) == "DONE_FOR_SESSION"


async def test_no_repoll_after_an_abort(world: CycleWorld) -> None:
    world.clock.now = POLL
    await poll(world.deps)
    await world.press(ButtonAction.ABORT, user_id=APPROVER_ID, at_utc=POLL)
    world.clock.now = POLL + timedelta(minutes=30)
    assert await review_due(world.deps) == "DONE_FOR_SESSION"
    assert len(world.briefs()) == 1


async def test_no_repoll_in_quiet_hours(world: CycleWorld) -> None:
    world.broker.my_cash = D("30.00")
    world.clock.now = POLL
    await poll(world.deps)
    world.clock.now = datetime(2026, 12, 3, 16, 31, tzinfo=UTC)  # 00:31 Malaysia
    assert await review_due(world.deps) == "NOT_IN_SESSION"


async def test_no_repoll_when_paused_or_halted(world: CycleWorld) -> None:
    world.clock.now = POLL
    world.repo.set_fact(FACT_PAUSED, "true", POLL)
    assert await review_due(world.deps) == "PAUSED"
    world.repo.set_fact(FACT_PAUSED, "false", POLL)
    world.repo.set_fact(FACT_STANDING_HALT, "MARGIN_INTEREST_CHARGED", POLL)
    assert await review_due(world.deps) == "HALTED"
    assert world.repo.cycles_for_session(date(2026, 12, 3)) == []


async def test_repoll_zero_switches_repolling_off(tmp_path: Path) -> None:
    world = CycleWorld(tmp_path, repoll_min=0)
    try:
        world.broker.my_cash = D("30.00")
        world.clock.now = POLL
        await poll(world.deps)
        world.clock.now = POLL + timedelta(hours=1)
        assert await review_due(world.deps) == "REPOLL_OFF"
    finally:
        world.close()


async def test_the_25th_attempt_of_a_session_is_not_made(world: CycleWorld) -> None:
    world.clock.now = POLL + timedelta(hours=1)
    world.repo.set_fact(
        FACT_LAST_REVIEW,
        json.dumps(
            {
                "at_utc": POLL.isoformat(),
                "session": "2026-12-03",
                "code": "BELOW_MINIMUM",
                "attempts": MAX_ATTEMPTS,
                "trigger": "REPOLL",
            }
        ),
        POLL,
    )
    assert await review_due(world.deps) == "ATTEMPTS_USED"


# --- settlement when due (RF-01) ---------------------------------------------------------------


async def test_settlement_missed_at_0905_is_done_at_start_and_frees_the_night(
    world: CycleWorld,
) -> None:
    cycle_id = await bought(world, NOW)
    world.broker.sweep()
    world.clock.now = FRIDAY_EVENING  # the host was off at 09:05
    await recover(world.deps)
    await tick(world.deps)
    await catch_up(world.deps)
    assert world.repo.open_cycle() is None
    assert [a.observation for a in world.repo.t1_audits(cycle_id)] == [T1Observation.CLEAN]
    world.clock.now = datetime(2026, 12, 4, 14, 40, tzinfo=UTC)
    result = await poll(world.deps)
    assert isinstance(result, ReviewResult) and result.code != "CYCLE_ALREADY_OPEN"
    assert result.cycle_id is not None and result.cycle_id != cycle_id


async def test_settlement_not_clear_is_recorded_at_most_once_an_hour(world: CycleWorld) -> None:
    cycle_id = await bought(world, NOW)
    for minutes in range(0, 61):
        await at(world, FRIDAY_EVENING + timedelta(minutes=minutes))
    audits = world.repo.t1_audits(cycle_id)
    assert [a.observation for a in audits] == [T1Observation.PENDING, T1Observation.PENDING]


async def test_no_settlement_read_before_0905_on_the_morning_after(world: CycleWorld) -> None:
    """Money review MAJOR-1: a funds display that lags the fills is never read as CLEAN."""
    cycle_id = await bought(world, NOW)
    world.broker.us_cash = D("0")  # the fills do not show in the balances yet
    for moment in (
        NOW + timedelta(minutes=6),  # Thursday 23:06 Malaysia, the trade night
        datetime(2026, 12, 4, 0, 30, tzinfo=UTC),  # Friday 08:30 Malaysia
    ):
        await at(world, moment)
    assert world.repo.t1_audits(cycle_id) == []
    cycle = world.repo.get_cycle(cycle_id)
    assert cycle is not None and cycle.state is BotState.AWAITING_T1_FX_SWEEP


async def test_overdue_is_not_decided_before_that_mornings_sweep(world: CycleWorld) -> None:
    """Money review MAJOR-2: the overdue date's own sweep (about 09:00) is waited for."""
    cycle_id = await bought(world, NOW)
    world.clock.now = datetime(2026, 12, 9, 16, 5, tzinfo=UTC)  # 10th, 00:05 Malaysia
    assert await settlement_due(world.deps) is None
    world.broker.sweep()
    world.clock.now = datetime(2026, 12, 10, 1, 5, tzinfo=UTC)  # 10th, 09:05 Malaysia
    assert await settlement_due(world.deps) == "settlement CLEAN"
    assert [a.observation for a in world.repo.t1_audits(cycle_id)] == [T1Observation.CLEAN]


async def test_interest_of_a_day_is_read_only_from_0905_the_day_after(
    world: CycleWorld,
) -> None:
    """Money review MAJOR-3: an entry booked after midnight Malaysia time is still read."""
    world.repo.set_fact(FACT_INTEREST_READ, "2026-12-02", NOW)
    world.clock.now = datetime(2026, 12, 3, 16, 1, tzinfo=UTC)  # 4th, 00:01 Malaysia
    assert await interest_due(world.deps) is None
    day = date(2026, 12, 3)
    world.broker.flows[day] = [
        CashFlow(
            clearing_date=day,
            settlement_date=day,
            currency="USD",
            kind="Interest",
            direction="OUT",
            amount=-D("0.01"),
            remark="Debit interest",
        )
    ]
    world.clock.now = datetime(2026, 12, 4, 1, 5, tzinfo=UTC)  # 4th, 09:05 Malaysia
    assert await interest_due(world.deps) == "interest READ"
    assert world.repo.get_fact(FACT_STANDING_HALT) == "MARGIN_INTEREST_CHARGED"


async def test_a_corrupt_interest_fact_is_no_halt(world: CycleWorld) -> None:
    world.repo.set_fact(FACT_INTEREST_READ, "not a date", NOW)
    world.clock.now = datetime(2026, 12, 3, 13, 0, tzinfo=UTC)
    await guarded(world.deps, "tick", minute)
    assert not world.repo.get_fact(FACT_STANDING_HALT)


async def test_a_shortfall_found_at_night_asks_for_a_top_up(world: CycleWorld) -> None:
    await bought(world, NOW)
    world.broker.my_cash = D("100.00")
    world.clock.now = FRIDAY_EVENING
    assert await settlement_due(world.deps) == "settlement SHORTFALL"
    (topup,) = [n for n in world.notifier.notices() if n.kind is NoticeKind.TOPUP]
    assert "every hour" in " ".join(topup.lines)


async def test_overdue_found_at_night_halts(world: CycleWorld) -> None:
    cycle_id = await bought(world, NOW)
    world.clock.now = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)
    assert await settlement_due(world.deps) == "settlement OVERDUE"
    cycle = world.repo.get_cycle(cycle_id)
    assert cycle is not None and cycle.state is BotState.HALTED_RISK_GUARD


async def test_an_unreadable_account_is_a_wait_and_retried_after_15_minutes(
    world: CycleWorld,
) -> None:
    cycle_id = await bought(world, NOW)
    world.broker.online = False
    world.clock.now = FRIDAY_EVENING
    await guarded(world.deps, "tick", minute)
    assert not world.repo.get_fact(FACT_STANDING_HALT)
    assert world.repo.get_alert("SETTLEMENT_UNREADABLE") is not None
    world.clock.now = FRIDAY_EVENING + timedelta(minutes=10)
    assert await settlement_due(world.deps) is None
    world.broker.online = True
    world.broker.sweep()
    world.clock.now = FRIDAY_EVENING + timedelta(minutes=15)
    assert await settlement_due(world.deps) == "settlement CLEAN"
    assert world.repo.get_cycle(cycle_id) is not None
    assert world.repo.open_cycle() is None


# --- interest when due -------------------------------------------------------------------------


async def test_interest_after_four_mornings_down_reads_each_day_once_in_order(
    world: CycleWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[date] = []
    original = world.broker.cash_flows

    def spy(account: object, day: date) -> list[CashFlow]:
        read.append(day)
        return list(original(account, day))  # type: ignore[arg-type]

    monkeypatch.setattr(world.broker, "cash_flows", spy)
    world.repo.set_fact(FACT_INTEREST_READ, "2026-11-28", NOW)
    world.clock.now = datetime(2026, 12, 3, 13, 0, tzinfo=UTC)  # Thursday 21:00 Malaysia
    assert await interest_due(world.deps) == "interest READ"
    assert read == [date(2026, 11, 29) + timedelta(days=n) for n in range(4)]
    assert await interest_due(world.deps) is None  # read through yesterday: nothing due
    assert len(read) == 4


async def test_an_unreadable_cash_flow_is_retried_after_15_minutes(world: CycleWorld) -> None:
    world.broker.online = False
    world.clock.now = datetime(2026, 12, 3, 13, 0, tzinfo=UTC)
    await guarded(world.deps, "tick", minute)
    assert not world.repo.get_fact(FACT_STANDING_HALT)
    assert await interest_due(world.deps) is None
    world.broker.online = True
    world.clock.now += timedelta(minutes=15)
    assert await interest_due(world.deps) == "interest READ"


async def test_interest_found_in_the_evening_halts(world: CycleWorld) -> None:
    day = date(2026, 12, 2)
    world.broker.flows[day] = [
        CashFlow(
            clearing_date=day,
            settlement_date=day,
            currency="MYR",
            kind="Interest",
            direction="OUT",
            amount=-D("0.01"),
            remark="Margin interest",
        )
    ]
    await at(world, datetime(2026, 12, 3, 13, 0, tzinfo=UTC))
    assert world.repo.get_fact(FACT_STANDING_HALT) == "MARGIN_INTEREST_CHARGED"


# --- the daily status line (RF-04) -------------------------------------------------------------


async def test_paused_gives_one_status_line_per_session(world: CycleWorld) -> None:
    world.repo.set_fact(FACT_PAUSED, "true", NOW)
    world.clock.now = POLL
    await poll(world.deps)
    for minutes in range(1, 30):
        await at(world, POLL + timedelta(minutes=minutes))
    (line,) = logs(world, "Paused")
    assert line.key == "STATUS:20261203"


async def test_a_cycle_of_an_earlier_session_still_open_is_reported(world: CycleWorld) -> None:
    cycle_id = await bought(world, NOW)
    for minutes in range(0, 5):
        await at(world, datetime(2026, 12, 4, 14, 40, tzinfo=UTC) + timedelta(minutes=minutes))
    (line,) = logs(world, cycle_id)
    assert "AWAITING_T1_FX_SWEEP" in line.title


async def test_todays_own_brief_gives_no_status_line(world: CycleWorld) -> None:
    world.clock.now = POLL
    await poll(world.deps)
    for minutes in range(1, 10):
        await at(world, POLL + timedelta(minutes=minutes))
    assert [n for n in world.notifier.notices() if n.key.startswith("STATUS:")] == []


async def test_run_due_is_quiet_when_nothing_is_due(world: CycleWorld) -> None:
    world.repo.set_fact(FACT_INTEREST_READ, "2026-12-03", NOW)
    world.clock.now = datetime(2026, 12, 4, 3, 0, tzinfo=UTC)  # Friday 11:00 Malaysia
    assert await run_due(world.deps) == ""


async def test_below_minimum_stays_quiet_on_repoll_after_a_wait_flap(world: CycleWorld) -> None:
    world.broker.my_cash = D("30.00")
    world.clock.now = POLL
    await poll(world.deps)
    assert len(logs(world, "BELOW_MINIMUM")) == 1

    # A mid-session quote wait fires #alerts, then the next re-poll returns BELOW_MINIMUM quietly.
    world.broker.quote_age_s = 600
    await at(world, POLL + timedelta(minutes=15))
    world.broker.quote_age_s = 2
    await at(world, POLL + timedelta(minutes=30))
    assert len(logs(world, "BELOW_MINIMUM")) == 1
    assert [n.key for n in world.notifier.notices() if n.kind is NoticeKind.WAIT] == [
        "WAIT:QUOTE_STALE"
    ]

    # A manual /mammon review still logs BELOW_MINIMUM, and a deposit still gets a brief.
    world.clock.now = POLL + timedelta(minutes=35)
    manual = await run_review(world.deps, trigger="COMMAND")
    assert manual.code == "BELOW_MINIMUM"
    assert len(logs(world, "BELOW_MINIMUM")) == 2
    world.broker.my_cash = D("440.77")
    await at(world, POLL + timedelta(minutes=50))
    assert len(world.briefs()) == 1


async def test_below_minimum_logs_once_when_first_poll_was_a_wait(world: CycleWorld) -> None:
    world.broker.my_cash = D("30.00")
    world.broker.quote_age_s = 600
    world.clock.now = POLL
    await poll(world.deps)
    assert len(logs(world, "BELOW_MINIMUM")) == 0

    world.broker.quote_age_s = 2
    await at(world, POLL + timedelta(minutes=15))
    assert len(logs(world, "BELOW_MINIMUM")) == 1

    world.broker.quote_age_s = 600
    await at(world, POLL + timedelta(minutes=30))
    world.broker.quote_age_s = 2
    await at(world, POLL + timedelta(minutes=45))
    assert len(logs(world, "BELOW_MINIMUM")) == 1
