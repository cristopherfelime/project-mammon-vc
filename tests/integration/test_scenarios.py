"""Whole cycles on the fake broker: scenarios E1 to E24 of plan section 7.

Every scenario runs the real workflows, the real ledger and the real card builders on a
simulated account, with a clock the test sets. No network, OpenD, Discord or `.env`.

Session used unless stated: Thursday 2026-12-03, open 14:30 UTC, `approve_by` 20:30 UTC,
`execute_by` 20:50 UTC, close 21:00 UTC. The default account holds RM 440.77 at 4.0812,
which plans about USD 103.50 in three legs.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from builders import APPROVE_BY, APPROVER_ID, EXECUTE_BY, NOW, STRANGER_ID
from cycle_world import GUILD, CycleWorld

from mammon.adapters.discord_bot.custom_ids import parse_custom_id
from mammon.app import AlreadyRunning, acquire_lock, lock_path, run
from mammon.domain.contracts import BotState, Stage, T1Observation
from mammon.ports.broker import CashFlow
from mammon.ports.interactions import ButtonAction, ButtonPress, CommandName, CommandRequest
from mammon.ports.notifier import BriefCard, Notice, NoticeKind
from mammon.ports.repo import FACT_FRACTIONAL_API, IntentStatus
from mammon.workflows.context import FACT_MICRO_DEBIT, FACT_STANDING_HALT, Deps
from mammon.workflows.interactions import Interactions
from mammon.workflows.recovery import recover
from mammon.workflows.t1_reconcile import morning_check
from mammon.workflows.timers import tick

D = Decimal
FRIDAY = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
MORNING_AFTER = datetime(2026, 12, 4, 1, 5, tzinfo=UTC)  # Friday 09:05 in Malaysia


@pytest.fixture
def world(tmp_path: Path) -> Iterator[CycleWorld]:
    built = CycleWorld(tmp_path)
    yield built
    built.close()


def at_money(world: CycleWorld, ringgit: str) -> None:
    world.broker.my_cash = D(ringgit)


def cycle_of(world: CycleWorld) -> str:
    return world.briefs()[-1].report.cycle_id


def notices(world: CycleWorld, kind: NoticeKind | None = None) -> list[Notice]:
    return [n for n in world.notifier.notices() if kind is None or n.kind is kind]


async def approve(world: CycleWorld, at: datetime = NOW) -> str:
    return await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=at)


def place(
    world: CycleWorld, *, scale: dict[str, Decimal] | None = None, skip: tuple[str, ...] = ()
) -> None:
    """The owner places the card's legs in the app, by amount."""
    for tracked in world.repo.intents(cycle_of(world)):
        code = tracked.intent.code
        if code in skip:
            continue
        factor = (scale or {}).get(code, D(1))
        world.broker.manual_buy(code, tracked.intent.target_notional_usd * factor)


async def briefed_and_approved(world: CycleWorld) -> str:
    await world.poll(now_utc=NOW)
    assert len(world.briefs()) == 1
    answer = await approve(world)
    assert answer.startswith("Approved"), answer
    return cycle_of(world)


def state(world: CycleWorld, cycle_id: str) -> BotState:
    cycle = world.repo.get_cycle(cycle_id)
    assert cycle is not None
    return cycle.state


# --- E1 to E5: the plan ---------------------------------------------------------------------


async def test_e1_normal_month_reconciled_after_the_sweep(world: CycleWorld) -> None:
    cycle_id = await briefed_and_approved(world)
    assert len(world.order_cards()) == 1
    place(world)
    answer = await world.press(
        ButtonAction.DONE, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=10)
    )
    assert answer == "All legs filled. Recorded."
    assert state(world, cycle_id) is BotState.AWAITING_T1_FX_SWEEP
    assert {t.status for t in world.repo.intents(cycle_id)} == {IntentStatus.MATCHED}
    world.broker.sweep()
    world.clock.now = MORNING_AFTER
    assert await morning_check(world.deps) == "CLEAN"
    assert world.repo.open_cycle() is None
    assert [a.observation for a in world.repo.t1_audits(cycle_id)] == [T1Observation.CLEAN]
    assert world.repo.fee_audits(cycle_id)  # the fees were read and audited


async def test_e2_cash_below_the_minimum_is_a_silent_skip(world: CycleWorld) -> None:
    at_money(world, "30.00")
    await world.poll(now_utc=NOW)
    assert world.briefs() == []
    assert world.last is not None and world.last.code == "BELOW_MINIMUM"
    assert notices(world, NoticeKind.WAIT) == notices(world, NoticeKind.HALT) == []


async def test_e3_twelve_dollars_is_a_friction_hold(world: CycleWorld) -> None:
    at_money(world, "67.34")  # about USD 16.50, so USD 12 after the buffer
    await world.poll(now_utc=NOW)
    assert world.briefs() == []
    assert world.last is not None and world.last.code == "FRICTION_HOLD"


async def test_e4_twenty_dollars_buys_ivv_only(world: CycleWorld) -> None:
    at_money(world, "99.99")  # about USD 24.50, so USD 20 after the buffer
    await world.poll(now_utc=NOW)
    (brief,) = world.briefs()
    assert [leg.code for leg in brief.report.orders] == ["US.IVV"]
    assert brief.report.routing_mode == "MICRO_CASH_IVV_100"


@pytest.mark.parametrize(
    ("ringgit", "limited_by"),
    [("1650.85", "CYCLE_CAP"), ("1038.67", "RESERVE")],
    ids=["USD 404.50", "USD 254.50"],
)
async def test_e5_a_large_deposit_is_capped_and_reserve_adjusted(
    world: CycleWorld, ringgit: str, limited_by: str
) -> None:
    at_money(world, ringgit)
    await world.poll(now_utc=NOW)
    (brief,) = world.briefs()
    assert brief.report.budget_limited_by == limited_by
    assert brief.report.deploy_budget_usd <= D("250.00")
    text = world.notifier.posted[-1].text
    marker = "cycle cap" if limited_by == "CYCLE_CAP" else "Reduced to keep a reserve"
    assert marker in text  # the remainder is announced


# --- E6 to E11: the session and the brief --------------------------------------------------


async def test_e6_holiday_and_early_close(world: CycleWorld) -> None:
    await world.poll(now_utc=datetime(2026, 11, 26, 15, 0, tzinfo=UTC))  # Thanksgiving
    assert world.briefs() == []
    assert world.repo.open_cycle() is None
    await world.poll(now_utc=datetime(2026, 11, 27, 15, 0, tzinfo=UTC))  # early close
    (brief,) = world.briefs()
    assert brief.report.approve_by_utc == datetime(2026, 11, 27, 17, 30, tzinfo=UTC)  # 12:30 ET


async def test_e7_an_expired_brief_and_a_new_one_next_session(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    first = cycle_of(world)
    world.clock.now = APPROVE_BY
    assert await tick(world.deps) == "EXPIRED"
    assert state(world, first) is BotState.IDLE
    assert "Expired" in world.notifier.posted[0].text
    world.broker.quotes_by_code["US.IVV"].ask = D("745.00")
    world.broker.quotes_by_code["US.IVV"].bid = D("744.90")
    await world.poll(now_utc=FRIDAY)
    assert len(world.briefs()) == 2
    second = world.briefs()[1].report
    assert second.cycle_id.startswith("20261204-")
    assert second.orders != world.briefs()[0].report.orders  # new numbers


async def test_e8_abort_and_no_second_brief_that_day(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    answer = await world.press(ButtonAction.ABORT, user_id=APPROVER_ID, at_utc=NOW)
    assert answer.startswith("Aborted")
    await world.poll(now_utc=NOW + timedelta(minutes=30))
    assert len(world.briefs()) == 1
    assert world.last is not None and world.last.code == "ABORTED_THIS_SESSION"


async def test_e9_another_user_is_refused_and_logged(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    answer = await world.press(ButtonAction.APPROVE, user_id=STRANGER_ID, at_utc=NOW)
    assert "Only the approver" in answer
    assert world.intents() == []
    assert any(n.key.startswith("PRESS_REFUSED:NOT_APPROVER") for n in notices(world))


async def test_e10_a_button_from_an_old_cycle_is_refused(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    old = world.notifier.posted[0]
    world.clock.now = APPROVE_BY
    await tick(world.deps)
    await world.poll(now_utc=FRIDAY)
    parsed = parse_custom_id(old.view.buttons[0].custom_id)
    assert parsed is not None
    press = ButtonPress(
        action=ButtonAction.APPROVE,
        cycle_id=parsed.cycle_id,
        token=parsed.token,
        user_id=APPROVER_ID,
        guild_id=GUILD,
        channel_id=old.ref.channel_id,
        message_id=old.ref.message_id,
        pressed_at_utc=FRIDAY,
    )
    answer = (await world.interactions.on_button(press)).text
    assert "no longer current" in answer
    assert world.intents() == []


def move_ivv(world: CycleWorld, ask: str) -> None:
    quote = world.broker.quotes_by_code["US.IVV"]
    quote.ask, quote.bid = D(ask), D(ask) - D("0.08")


async def test_e11_prices_move_before_approve_and_a_fourth_brief_is_refused(
    world: CycleWorld,
) -> None:
    await world.poll(now_utc=NOW)
    for number, ask in enumerate(("760.00", "731.68", "760.00"), start=1):
        move_ivv(world, ask)
        answer = await approve(world, NOW + timedelta(minutes=number))
        assert answer.startswith("Not approved"), answer
    assert len(world.briefs()) == 3
    assert "BRIEF_LIMIT_REACHED" in answer
    assert world.intents() == []
    assert world.order_cards() == []


# --- E12 to E16: fills and floats -------------------------------------------------------------


async def test_e12_two_legs_placed_then_done_finishes_with_what_filled(world: CycleWorld) -> None:
    cycle_id = await briefed_and_approved(world)
    place(world, skip=("US.ARTY",))
    answer = await world.press(
        ButtonAction.DONE, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=5)
    )
    assert "ARTY" in answer
    follow_up = notices(world, NoticeKind.WAIT)[-1]
    assert follow_up.buttons == (ButtonAction.RECHECK, ButtonAction.FINISH, ButtonAction.CANCEL)
    answer = await world.press(
        ButtonAction.FINISH, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=6)
    )
    assert answer == "Finished with what filled."
    assert state(world, cycle_id) is BotState.AWAITING_T1_FX_SWEEP
    assert [t.status for t in world.repo.intents(cycle_id)] == [
        IntentStatus.MATCHED,
        IntentStatus.MATCHED,
        IntentStatus.MISSING,
    ]


async def test_e13_an_amount_five_percent_off_is_a_deviation(world: CycleWorld) -> None:
    cycle_id = await briefed_and_approved(world)
    place(world, scale={"US.IVV": D("1.05")})
    await world.press(ButtonAction.DONE, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=5))
    statuses = {t.intent.code: t.status for t in world.repo.intents(cycle_id)}
    assert statuses["US.IVV"] is IntentStatus.DEVIATION
    assert statuses["US.CIBR"] is IntentStatus.MATCHED


async def test_e14_an_over_buy_beyond_cash_asks_for_a_top_up(world: CycleWorld) -> None:
    await briefed_and_approved(world)
    place(world, scale={"US.IVV": D("1.50")})
    await world.press(ButtonAction.DONE, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=5))
    (topup,) = notices(world, NoticeKind.TOPUP)
    assert topup.title.startswith("Top up RM")


async def test_e15_no_fills_by_execute_by(world: CycleWorld) -> None:
    cycle_id = await briefed_and_approved(world)
    world.clock.now = EXECUTE_BY
    await tick(world.deps)
    card_post = next(p for p in world.notifier.posted if p.view.title.startswith("ORDER CARD"))
    assert "do not place these orders" in card_post.text
    world.clock.now = EXECUTE_BY + timedelta(minutes=25)
    await tick(world.deps)
    assert state(world, cycle_id) is BotState.IDLE
    cycle = world.repo.get_cycle(cycle_id)
    assert cycle is not None and cycle.outcome == "NO_FILL"


async def test_e16_a_float_the_bot_did_not_create_waits_and_clears(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW, float_pending=True)
    await world.poll(now_utc=NOW + timedelta(minutes=30), float_pending=True)
    assert world.briefs() == []
    assert [n.key for n in notices(world, NoticeKind.WAIT)] == ["WAIT:FLOAT_PENDING"]
    world.broker.us_cash, world.broker.my_locked = D(0), D(0)
    await world.poll(now_utc=FRIDAY)
    assert len(world.briefs()) == 1
    alert = world.repo.get_alert("WAIT:FLOAT_PENDING")
    assert alert is not None and alert.resolved_at_utc is not None


# --- E17 to E19: interest, settlement, OpenD ---------------------------------------------------


def interest(world: CycleWorld, ringgit: str) -> None:
    day = date(2026, 12, 3)
    world.broker.flows.setdefault(day, []).append(
        CashFlow(
            clearing_date=day,
            settlement_date=day,
            currency="MYR",
            kind="Interest",
            direction="OUT",
            amount=-D(ringgit),
            remark="Margin interest",
        )
    )


async def command(world: CycleWorld, name: CommandName) -> str:
    request = CommandRequest(
        name=name,
        user_id=APPROVER_ID,
        guild_id=GUILD,
        channel_id=world.settings.discord_ch_approvals_id or 1,
        issued_at_utc=world.clock.now,
    )
    return (await world.interactions.on_command(request)).text


async def test_e17_interest_charged_halts_and_resume_clears_it(world: CycleWorld) -> None:
    interest(world, "0.01")  # no micro-debit carried: a halt (F2 rule 5)
    world.clock.now = MORNING_AFTER
    await morning_check(world.deps)
    assert world.repo.get_fact(FACT_STANDING_HALT) == "MARGIN_INTEREST_CHARGED"
    assert any(n.kind is NoticeKind.HALT for n in notices(world))
    await world.poll(now_utc=FRIDAY)
    assert world.briefs() == []
    assert "Resumed" in await command(world, CommandName.RESUME)
    await world.poll(now_utc=FRIDAY + timedelta(minutes=5))
    assert len(world.briefs()) == 1


async def test_e17_interest_on_a_carried_micro_debit_is_a_notice(world: CycleWorld) -> None:
    world.repo.set_fact(FACT_MICRO_DEBIT, "true", NOW)
    interest(world, "0.01")
    world.clock.now = MORNING_AFTER
    await morning_check(world.deps)
    assert not world.repo.get_fact(FACT_STANDING_HALT)
    assert any(n.key.startswith("INTEREST_NOTICE") for n in notices(world))


async def bought(world: CycleWorld, at: datetime) -> str:
    await world.poll(now_utc=at)
    await approve(world, at)
    place(world)
    await world.press(ButtonAction.DONE, user_id=APPROVER_ID, at_utc=at + timedelta(minutes=5))
    cycle_id = cycle_of(world)
    assert state(world, cycle_id) is BotState.AWAITING_T1_FX_SWEEP
    return cycle_id


async def test_e18_a_friday_trade_clears_on_tuesday(world: CycleWorld) -> None:
    cycle_id = await bought(world, FRIDAY)
    world.clock.now = datetime(2026, 12, 7, 1, 5, tzinfo=UTC)  # Monday 09:05 MYT
    assert await morning_check(world.deps) == "PENDING"
    world.broker.sweep()
    world.clock.now = datetime(2026, 12, 8, 1, 5, tzinfo=UTC)  # Tuesday
    assert await morning_check(world.deps) == "CLEAN"
    assert world.repo.open_cycle() is None
    assert [a.observation for a in world.repo.t1_audits(cycle_id)] == [
        T1Observation.PENDING,
        T1Observation.CLEAN,
    ]


async def test_e18_a_shortfall_asks_for_a_top_up(world: CycleWorld) -> None:
    await bought(world, NOW)
    world.broker.my_cash = D("100.00")  # the ringgit no longer covers the purchase
    world.clock.now = MORNING_AFTER
    assert await morning_check(world.deps) == "SHORTFALL"
    (topup,) = notices(world, NoticeKind.TOPUP)
    assert topup.title.startswith("Top up RM")


async def test_e18_overdue_halts(world: CycleWorld) -> None:
    cycle_id = await bought(world, NOW)
    world.clock.now = datetime(2026, 12, 10, 1, 5, tzinfo=UTC)  # 3 business days after the 5th
    assert await morning_check(world.deps) == "OVERDUE"
    assert state(world, cycle_id) is BotState.HALTED_RISK_GUARD


async def test_e19_opend_offline_one_day_then_two(world: CycleWorld) -> None:
    world.broker.online = False
    await world.poll(now_utc=NOW)
    await world.poll(now_utc=FRIDAY)
    assert [n.key for n in notices(world, NoticeKind.WAIT)] == ["WAIT:OPEND_UNAVAILABLE"]
    await world.poll(now_utc=datetime(2026, 12, 7, 15, 0, tzinfo=UTC))  # two trading days on
    assert [n.key for n in notices(world, NoticeKind.WAIT)] == ["WAIT:OPEND_UNAVAILABLE"] * 2
    assert world.repo.open_cycle() is None


# --- E20: restart in every state -------------------------------------------------------------


def restarted(world: CycleWorld) -> CycleWorld:
    """The same ledger, broker and Discord history, new process objects."""
    world.deps = Deps(
        settings=world.settings,
        broker=world.broker,
        repo=world.repo,
        notifier=world.notifier,
        fx=world.fx,
        clock=world.clock,
    )
    world.interactions = Interactions(world.deps)
    return world


async def test_e20_restart_with_a_brief_open(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    restarted(world)
    assert await recover(world.deps) == "BRIEF_STILL_OPEN"
    assert (await approve(world)).startswith("Approved")
    assert len(world.order_cards()) == 1


async def test_e20_restart_after_the_card(world: CycleWorld) -> None:
    cycle_id = await briefed_and_approved(world)
    restarted(world)
    assert await recover(world.deps) == "WATCHING"
    world.clock.now = NOW + timedelta(minutes=2)
    await tick(world.deps)
    assert len(world.order_cards()) == 1  # no duplicate card
    place(world)
    await world.press(ButtonAction.DONE, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=3))
    assert state(world, cycle_id) is BotState.AWAITING_T1_FX_SWEEP


async def test_e20_restart_between_the_decision_and_the_card(world: CycleWorld) -> None:
    from mammon.domain.contracts import intents_from_report
    from mammon.ports.repo import ApprovalDecision

    await world.poll(now_utc=NOW)
    cycle_id = cycle_of(world)
    stored = world.repo.get_interrogation(cycle_id)
    assert stored is not None
    world.repo.decide_approval(
        cycle_id, decision=ApprovalDecision.APPROVED, approver_id=APPROVER_ID, at_utc=NOW
    )
    world.repo.save_intents(intents_from_report(stored.report), NOW)  # then the crash
    restarted(world)
    assert await recover(world.deps) == "APPROVAL_COMPLETED"
    await tick(world.deps)
    await tick(world.deps)
    assert len(world.order_cards()) == 1
    assert state(world, cycle_id) is BotState.AWAITING_MANUAL_FILL


async def test_e20_restart_mid_review(world: CycleWorld) -> None:
    from ledger_steps import new_cycle

    world.repo.create_cycle(new_cycle())  # the process died while reviewing
    restarted(world)
    assert await recover(world.deps) == "REVIEW_DROPPED"
    assert world.repo.open_cycle() is None


async def test_e20_restart_during_api_execution_halts_and_sends_nothing(tmp_path: Path) -> None:
    from mammon.domain.contracts import intents_from_report
    from mammon.ports.repo import ApprovalDecision

    world = CycleWorld(tmp_path, Stage.LIVE_API)
    try:
        await world.poll(now_utc=NOW)
        cycle_id = cycle_of(world)
        stored = world.repo.get_interrogation(cycle_id)
        assert stored is not None
        world.repo.decide_approval(
            cycle_id, decision=ApprovalDecision.APPROVED, approver_id=APPROVER_ID, at_utc=NOW
        )
        world.repo.save_intents(intents_from_report(stored.report), NOW)
        world.repo.transition(
            cycle_id,
            from_state=BotState.AWAITING_APPROVAL,
            to_state=BotState.EXECUTING,
            reason="APPROVED_API",
            payload_json="{}",
            at_utc=NOW,
        )  # then the crash, before any order was sent
        assert await recover(restarted(world).deps) == "HALTED"
        assert state(world, cycle_id) is BotState.HALTED_RISK_GUARD
        assert world.broker.orders == []  # nothing was resent
    finally:
        world.close()


# --- E21: the API channel -----------------------------------------------------------------------


@pytest.fixture
def api_world(tmp_path: Path) -> Iterator[CycleWorld]:
    built = CycleWorld(tmp_path, Stage.LIVE_API)
    yield built
    built.close()


async def confirm(world: CycleWorld) -> str:
    brief = world.notifier.posted[0]
    parsed = parse_custom_id(brief.view.buttons[0].custom_id)
    assert parsed is not None
    press = ButtonPress(
        action=ButtonAction.CONFIRM,
        cycle_id=parsed.cycle_id,
        token=parsed.token,
        user_id=APPROVER_ID,
        guild_id=GUILD,
        channel_id=brief.ref.channel_id,
        message_id=999,
        pressed_at_utc=world.clock.now,
    )
    return (await world.interactions.on_button(press)).text


async def api_brief(world: CycleWorld) -> str:
    await world.poll(now_utc=NOW)
    (brief,) = world.briefs()
    assert brief.report.exec_channel.value == "API"
    assert (await approve(world)).startswith("Confirm buy of $")
    return brief.report.cycle_id


async def test_e21_api_all_legs_sent(api_world: CycleWorld) -> None:
    cycle_id = await api_brief(api_world)
    await confirm(api_world)
    assert state(api_world, cycle_id) is BotState.AWAITING_T1_FX_SWEEP
    assert len(api_world.broker.orders) == 3
    assert {o.remark for _, o in api_world.broker.orders} == {
        t.intent.remark for t in api_world.repo.intents(cycle_id)
    }


async def test_e21_api_refusal_on_leg_1_gives_a_card_for_all_legs(api_world: CycleWorld) -> None:
    api_world.broker.refuse_leg = 1
    cycle_id = await api_brief(api_world)
    await confirm(api_world)
    (card,) = api_world.order_cards()
    assert len(card.intents) == 3 and card.after_api_rejection
    assert state(api_world, cycle_id) is BotState.AWAITING_MANUAL_FILL
    assert api_world.repo.get_fact(FACT_FRACTIONAL_API) == "false"


async def test_e21_api_refusal_on_leg_2_gives_a_card_for_the_rest(api_world: CycleWorld) -> None:
    api_world.broker.refuse_leg = 2
    cycle_id = await api_brief(api_world)
    await confirm(api_world)
    (card,) = api_world.order_cards()
    assert [i.code for i in card.intents] == ["US.CIBR", "US.ARTY"]
    statuses = [t.status for t in api_world.repo.intents(cycle_id)]
    assert statuses == [
        IntentStatus.SUBMITTED,
        IntentStatus.HANDED_TO_CARD,
        IntentStatus.HANDED_TO_CARD,
    ]


async def test_e21_an_unknown_order_state_halts(api_world: CycleWorld) -> None:
    api_world.broker.lose_leg = 1
    cycle_id = await api_brief(api_world)
    answer = await confirm(api_world)
    assert "ORDER_STATE_UNKNOWN" in answer
    assert state(api_world, cycle_id) is BotState.HALTED_RISK_GUARD
    assert api_world.repo.intents(cycle_id)[0].status is IntentStatus.UNKNOWN
    assert api_world.order_cards() == []  # never handed to a card: it may exist


async def test_e21_an_unexpected_error_while_sending_halts(
    api_world: CycleWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error of a kind nobody planned for, on the second leg: the order may exist, so
    the cycle halts as ORDER_STATE_UNKNOWN and never stays in EXECUTING (review N4)."""
    cycle_id = await api_brief(api_world)
    real = api_world.broker.place_market_buy
    calls = 0

    def flaky(account: Any, intent: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyError("order_id 123456789")  # e.g. the answer could not be parsed
        return real(account, intent)

    monkeypatch.setattr(api_world.broker, "place_market_buy", flaky)
    answer = await confirm(api_world)
    assert "ORDER_STATE_UNKNOWN" in answer
    assert state(api_world, cycle_id) is BotState.HALTED_RISK_GUARD
    assert [t.status for t in api_world.repo.intents(cycle_id)] == [
        IntentStatus.SUBMITTED,
        IntentStatus.UNKNOWN,
        IntentStatus.PENDING,  # never sent
    ]
    assert calls == 2 and len(api_world.broker.orders) == 1
    assert not api_world.broker.unlocked  # trading was locked again
    assert api_world.order_cards() == []
    # An unplanned error's text is not masked, so only its type reaches Discord.
    shown = [answer] + [line for n in api_world.notifier.notices() for line in (n.title, *n.lines)]
    assert any("KeyError" in line for line in shown)
    assert not any("123456789" in line for line in shown)


async def test_e21_a_ledger_failure_after_a_send_halts(
    api_world: CycleWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The order went out but could not be recorded: halt, and send nothing more."""
    cycle_id = await api_brief(api_world)
    real = api_world.repo.set_intent_status

    def failing(cycle: str, code: Any, status: IntentStatus, at_utc: datetime) -> None:
        if status is IntentStatus.SUBMITTED:
            raise RuntimeError("disk full (simulated)")
        real(cycle, code, status, at_utc)

    monkeypatch.setattr(api_world.repo, "set_intent_status", failing)
    answer = await confirm(api_world)
    assert "ORDER_STATE_UNKNOWN" in answer
    assert state(api_world, cycle_id) is BotState.HALTED_RISK_GUARD
    assert len(api_world.broker.orders) == 1  # the first leg only
    assert not api_world.broker.unlocked
    # The leg whose order exists is not left looking unsent.
    assert [t.status for t in api_world.repo.intents(cycle_id)] == [
        IntentStatus.UNKNOWN,
        IntentStatus.PENDING,
        IntentStatus.PENDING,
    ]


async def test_e21_an_unexpected_error_while_following_halts(
    api_world: CycleWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every leg was sent; reading the fills then fails in an unplanned way."""
    cycle_id = await api_brief(api_world)

    async def broken(deps: Any, cycle: Any) -> Any:
        raise KeyError("dealt_qty")

    monkeypatch.setattr("mammon.workflows.execute_api.check_fills", broken)
    await confirm(api_world)
    assert state(api_world, cycle_id) is BotState.HALTED_RISK_GUARD
    cycle = api_world.repo.get_cycle(cycle_id)
    assert cycle is not None and cycle.outcome == "ORDER_STATE_UNKNOWN"
    assert len(api_world.broker.orders) == 3
    assert [t.status for t in api_world.repo.intents(cycle_id)] == [IntentStatus.SUBMITTED] * 3


# --- E22 to E24 --------------------------------------------------------------------------------


async def test_e22_a_second_process_exits(world: CycleWorld) -> None:
    held = acquire_lock(lock_path(world.settings))
    try:
        with pytest.raises(AlreadyRunning):
            acquire_lock(lock_path(world.settings))
        assert await run(world.settings) == 3
    finally:
        held.close()


async def test_e23_a_clock_ninety_seconds_off_waits(world: CycleWorld) -> None:
    world.broker.server_clock_offset_s = 90
    await world.poll(now_utc=NOW)
    assert world.briefs() == []
    assert world.last is not None and world.last.code == "CLOCK_SKEW"
    assert [n.key for n in notices(world, NoticeKind.WAIT)] == ["WAIT:CLOCK_SKEW"]


async def test_e24_a_missing_field_halts(world: CycleWorld) -> None:
    world.broker.blank_field = "my_cash"
    await world.poll(now_utc=NOW)
    assert world.last is not None and world.last.code == "SCHEMA_DRIFT"
    cycle = world.repo.open_cycle()
    assert cycle is not None and cycle.state is BotState.HALTED_RISK_GUARD
    assert any(n.kind is NoticeKind.HALT for n in notices(world))


# --- around the scenarios ----------------------------------------------------------------------


async def test_shadow_posts_a_brief_without_buttons(tmp_path: Path) -> None:
    world = CycleWorld(tmp_path, Stage.SHADOW)
    try:
        await world.poll(now_utc=NOW)
        (brief,) = world.briefs()
        assert isinstance(brief, BriefCard) and brief.shadow
        assert world.notifier.posted[0].view.buttons == ()
        assert world.repo.open_cycle() is None
    finally:
        world.close()


async def test_one_reminder_after_45_minutes(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    world.clock.now = NOW + timedelta(minutes=44)
    await tick(world.deps)
    world.clock.now = NOW + timedelta(minutes=46)
    await tick(world.deps)
    await tick(world.deps)
    assert [n.key for n in notices(world) if n.key.startswith("REMINDER")] == [
        f"REMINDER:{cycle_of(world)}"
    ]


async def test_pause_and_status_commands(world: CycleWorld) -> None:
    assert "Paused" in await command(world, CommandName.PAUSE)
    await world.poll(now_utc=NOW)
    assert world.last is not None and world.last.code == "PAUSED"
    assert "Paused." in await command(world, CommandName.STATUS)
    await command(world, CommandName.RESUME)
    await world.poll(now_utc=NOW)
    assert len(world.briefs()) == 1
    assert "AWAITING_APPROVAL" in await command(world, CommandName.STATUS)
    assert "IVV" in await command(world, CommandName.POSITIONS)
    assert "/mammon status" in await command(world, CommandName.HELP)


async def test_a_stranger_cannot_resume(world: CycleWorld) -> None:
    world.repo.set_fact(FACT_STANDING_HALT, "FEE_MODEL_DRIFT", NOW)
    request = CommandRequest(
        name=CommandName.RESUME,
        user_id=STRANGER_ID,
        guild_id=GUILD,
        channel_id=5,
        issued_at_utc=NOW,
    )
    answer = (await world.interactions.on_command(request)).text
    assert "Only the approver" in answer
    assert world.repo.get_fact(FACT_STANDING_HALT) == "FEE_MODEL_DRIFT"
