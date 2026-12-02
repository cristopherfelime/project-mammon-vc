"""Second plan WP-03: Approve keeps the brief through a short hiccup (finding RF-06).

A re-check that could not check right now (the broker unreadable, a quote momentarily
stale) leaves the brief, the approval and the day's count of briefs as they were; a
re-check that shows the plan no longer holds supersedes the brief, as before. Fake
broker, set clock; nothing touches the network, OpenD, Discord or `.env`.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from builders import APPROVER_ID, NOW
from cycle_world import CycleWorld

from mammon.domain.contracts import BotState, CardEntryMode, Stage
from mammon.ports.interactions import ButtonAction
from mammon.workflows.context import session_facts
from mammon.workflows.interactions import terminal_approve

D = Decimal
SESSION = date(2026, 12, 3)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[CycleWorld]:
    built = CycleWorld(tmp_path)
    yield built
    built.close()


async def approve(world: CycleWorld, at: datetime) -> str:
    return await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=at)


def state_of(world: CycleWorld) -> BotState:
    cycle = world.repo.get_cycle(world.briefs()[-1].report.cycle_id)
    assert cycle is not None
    return cycle.state


def briefs_today(world: CycleWorld) -> int:
    return session_facts(world.deps, SESSION, now_utc=world.clock.now).briefs_this_session


async def test_broker_unreadable_at_approve_keeps_the_brief(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    world.broker.online = False
    answer = await approve(world, NOW + timedelta(minutes=1))
    assert answer.startswith("I could not re-check just now"), answer
    assert "OPEND_UNAVAILABLE" in answer
    assert state_of(world) is BotState.AWAITING_APPROVAL
    assert len(world.briefs()) == 1 and briefs_today(world) == 1
    approval = world.repo.get_approval(world.briefs()[-1].report.cycle_id)
    assert approval is not None and approval.decision is None
    world.broker.online = True
    answer = await approve(world, NOW + timedelta(minutes=2))
    assert answer.startswith("Approved"), answer
    assert state_of(world) is BotState.AWAITING_MANUAL_FILL


@pytest.mark.parametrize("cause", ["stale", "no_quotes"])
async def test_a_quote_hiccup_at_approve_keeps_the_brief(world: CycleWorld, cause: str) -> None:
    await world.poll(now_utc=NOW)
    if cause == "stale":
        world.broker.quote_age_s = 600
    else:
        world.broker.quotes_lost = True
    answer = await approve(world, NOW + timedelta(minutes=1))
    assert answer.startswith("I could not re-check just now"), answer
    assert state_of(world) is BotState.AWAITING_APPROVAL
    assert briefs_today(world) == 1
    world.broker.quote_age_s = 2
    world.broker.quotes_lost = False
    assert (await approve(world, NOW + timedelta(minutes=2))).startswith("Approved")


async def test_a_plan_that_no_longer_holds_still_supersedes(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    first = world.briefs()[-1].report.cycle_id
    world.broker.my_cash = D("300.00")  # the legs would move by more than USD 1.00
    answer = await approve(world, NOW + timedelta(minutes=1))
    assert answer.startswith("Not approved"), answer
    cycle = world.repo.get_cycle(first)
    assert cycle is not None and cycle.state is BotState.IDLE


async def test_a_transient_press_does_not_extend_the_deadline(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    world.broker.online = False
    before_deadline = datetime(2026, 12, 3, 20, 29, tzinfo=UTC)  # 15:29 New York
    assert (await approve(world, before_deadline)).startswith("I could not re-check")
    world.broker.online = True
    after_deadline = datetime(2026, 12, 3, 20, 31, tzinfo=UTC)
    answer = await approve(world, after_deadline)
    assert not answer.startswith("Approved"), answer
    assert world.repo.intents(world.briefs()[-1].report.cycle_id) == []


async def test_many_transient_presses_use_up_no_brief(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    world.broker.online = False
    for minute in range(1, 6):
        await approve(world, NOW + timedelta(minutes=minute))
    assert len(world.briefs()) == 1 and briefs_today(world) == 1
    assert world.repo.intents(world.briefs()[-1].report.cycle_id) == []


async def test_the_terminal_keeps_the_brief_too(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    cycle_id = world.briefs()[-1].report.cycle_id
    world.broker.online = False
    world.clock.now = NOW + timedelta(minutes=1)
    answer = await terminal_approve(world.deps, cycle_id)
    assert answer.startswith("I could not re-check just now"), answer
    assert state_of(world) is BotState.AWAITING_APPROVAL


async def test_manual_amount_card_accepts_180s_quote_but_waits_at_301s(tmp_path: Path) -> None:
    world = CycleWorld(tmp_path, card_entry_mode=CardEntryMode.AMOUNT)
    try:
        world.broker.quote_age_s = 180
        await world.poll(now_utc=NOW)
        assert len(world.briefs()) == 1
        assert (await approve(world, NOW + timedelta(minutes=1))).startswith("Approved")

        world2 = CycleWorld(tmp_path / "over", card_entry_mode=CardEntryMode.AMOUNT)
        try:
            await world2.poll(now_utc=NOW)
            world2.broker.quote_age_s = 301
            answer = await approve(world2, NOW + timedelta(minutes=1))
            assert answer.startswith("I could not re-check just now")
            assert "QUOTE_STALE" in answer
            assert state_of(world2) is BotState.AWAITING_APPROVAL
        finally:
            world2.close()
    finally:
        world.close()


@pytest.mark.parametrize(
    ("stage", "entry_mode"),
    [
        (Stage.LIVE_MANUAL, CardEntryMode.QTY),
        (Stage.LIVE_API, CardEntryMode.AMOUNT),
    ],
)
async def test_qty_and_api_still_reject_180s_quotes_as_stale(
    tmp_path: Path, stage: Stage, entry_mode: CardEntryMode
) -> None:
    world = CycleWorld(tmp_path, stage, card_entry_mode=entry_mode)
    try:
        world.broker.quote_age_s = 180
        await world.poll(now_utc=NOW)
        assert world.briefs() == []
        assert world.last is not None and world.last.code == "QUOTE_STALE"

        world.broker.quote_age_s = 2
        await world.poll(now_utc=NOW + timedelta(minutes=1))
        assert len(world.briefs()) == 1
        world.broker.quote_age_s = 180
        answer = await approve(world, NOW + timedelta(minutes=2))
        assert answer.startswith("I could not re-check just now")
        assert "QUOTE_STALE" in answer
    finally:
        world.close()
