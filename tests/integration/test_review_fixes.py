"""The Phase 5 review findings, each as a scenario on the fake broker (three review lenses)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from builders import APPROVER_ID, DISCORD_VALUES, EXECUTE_BY, NOW, STRANGER_ID, make_settings
from cycle_world import GUILD, CycleWorld
from ledger_steps import new_cycle

from mammon.adapters.discord_bot.custom_ids import parse_custom_id
from mammon.adapters.discord_bot.fake_notifier import RecordingNotifier
from mammon.adapters.fake_broker import FakeQuote
from mammon.app import catch_up, guarded
from mammon.domain.contracts import BotState, Stage, intents_from_report
from mammon.ports.broker import CashFlow
from mammon.ports.errors import NotifierUnavailable
from mammon.ports.interactions import ButtonAction, ButtonPress, CommandName, CommandRequest
from mammon.ports.notifier import MessageRef, Notice, OrderCard
from mammon.ports.repo import ApprovalDecision, IntentStatus
from mammon.workflows.context import FACT_STANDING_HALT, Deps, unreconciled_fill
from mammon.workflows.interactions import Interactions, terminal_approve
from mammon.workflows.recovery import recover
from mammon.workflows.t1_reconcile import morning_check
from mammon.workflows.timers import tick

D = Decimal
FRIDAY = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[CycleWorld]:
    built = CycleWorld(tmp_path)
    yield built
    built.close()


def cycle_of(world: CycleWorld) -> str:
    return world.briefs()[-1].report.cycle_id


def state(world: CycleWorld, cycle_id: str) -> BotState:
    cycle = world.repo.get_cycle(cycle_id)
    assert cycle is not None
    return cycle.state


def place_all(world: CycleWorld, *, working: bool = False) -> None:
    for tracked in world.repo.intents(cycle_of(world)):
        world.broker.manual_buy(
            tracked.intent.code, tracked.intent.target_notional_usd, working=working
        )


def rebuilt(world: CycleWorld, **settings: object) -> CycleWorld:
    """A restart, optionally with other settings, on the same ledger, broker and Discord."""
    if settings:
        world.settings = make_settings(
            settings.pop("stage", world.settings.stage),  # type: ignore[arg-type]
            db_path=world.settings.db_path,
            **settings,
        )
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


# --- start-up and unexpected errors (C1, M2) -------------------------------------------------


@dataclass
class OddNotifier(RecordingNotifier):
    """Raises what a Discord client that never logged in raised before the fix."""

    async def post_notice(self, notice: Notice) -> MessageRef:
        raise AttributeError("'_MissingSentinel' object has no attribute 'is_set'")


async def test_an_error_never_escapes_a_job_and_is_a_real_halt(tmp_path: Path) -> None:
    world = CycleWorld(tmp_path)
    try:
        world.deps.notifier = OddNotifier(world.settings)
        world.repo.create_cycle(new_cycle())  # a cycle caught mid-review

        async def broken(deps: Deps) -> None:
            raise RuntimeError("boom")

        await guarded(world.deps, "test job", broken)  # must not raise
        assert world.repo.get_fact(FACT_STANDING_HALT) == "UNEXPECTED_ERROR"
        assert world.repo.open_cycle() is None  # the stuck review was released
        await world.poll(now_utc=NOW)
        assert world.last is not None and world.last.code.startswith("STANDING_HALT")
    finally:
        world.close()


# --- the order card (H1, M3, L6) ----------------------------------------------------------------


@dataclass
class LostCardReply(RecordingNotifier):
    """The first card reaches Discord, but the answer is lost."""

    lose_first_card: bool = True

    async def post_order_card(self, card: OrderCard) -> MessageRef:
        ref = await super().post_order_card(card)
        if self.lose_first_card:
            self.lose_first_card = False
            raise NotifierUnavailable("timed out (simulated)")
        return ref


async def test_a_card_whose_post_was_lost_is_never_posted_blind_again(tmp_path: Path) -> None:
    world = CycleWorld(tmp_path)
    try:
        world.notifier = LostCardReply(world.settings)
        rebuilt(world)
        await world.poll(now_utc=NOW)
        answer = await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
        assert "could not be posted yet" in answer
        place_all(world)  # the owner used the card that did reach Discord
        for minute in (1, 2, 3):
            world.clock.now = NOW + timedelta(minutes=minute)
            await tick(world.deps)
        assert len(world.notifier.order_cards()) == 1  # never a second card
        keys = [n.key for n in world.notifier.notices()]
        assert keys.count(f"CARD_UNCONFIRMED:{cycle_of(world)}") == 1
        # The notice carries the card's legs, total and deadline (review N3).
        (notice,) = [n for n in world.notifier.notices() if n.key.startswith("CARD_UNCONFIRMED")]
        (card,) = world.notifier.order_cards()
        text = "\n".join(notice.lines)
        for intent in card.intents:
            assert f"{intent.code.split('.')[1]}: ${intent.target_notional_usd}" in text
        assert f"Total ${card.total_notional_usd}. Do not place these after" in text
        assert "15:50 ET" in text  # execute_by: ten minutes before the close
        # The baseline was taken at approval, so the owner's fills are recognised.
        assert state(world, cycle_of(world)) is BotState.AWAITING_T1_FX_SWEEP
    finally:
        world.close()


async def test_the_unconfirmed_card_notice_never_shows_legs_above_the_cap(tmp_path: Path) -> None:
    """The card's post is lost, then the bot restarts with a lower cycle cap: the notice
    must hold the legs to the cap as the card builder does, and show none (review N3)."""
    world = CycleWorld(tmp_path)
    try:
        world.notifier = LostCardReply(world.settings)
        rebuilt(world)
        await world.poll(now_utc=NOW)
        await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
        legs = world.intents()
        assert sum((leg.target_notional_usd for leg in legs), start=D("0")) > D("50.00")
        rebuilt(world, max_cycle_usd=D("50.00"))
        world.clock.now = NOW + timedelta(minutes=1)
        await tick(world.deps)
        (notice,) = [n for n in world.notifier.notices() if n.key.startswith("CARD_UNCONFIRMED")]
        text = "\n".join(notice.lines)
        assert "Do not place anything for this cycle" in text
        for leg in legs:
            assert str(leg.target_notional_usd) not in text
            assert leg.code.split(".")[1] not in text
        assert len(world.notifier.order_cards()) == 1  # still never a second card
        # The fill watch carries on, and ends the cycle with nothing bought.
        assert state(world, cycle_of(world)) is BotState.AWAITING_MANUAL_FILL
        world.clock.now = EXECUTE_BY + timedelta(minutes=26)
        await tick(world.deps)
        assert world.repo.open_cycle() is None
    finally:
        world.close()


async def test_the_unconfirmed_card_notice_is_tagged_at_dev(tmp_path: Path) -> None:
    """DEV runs on the fake broker: its legs must never pass for live ones (review L4)."""
    world = CycleWorld(tmp_path, Stage.DEV, **DISCORD_VALUES)
    try:
        world.notifier = LostCardReply(world.settings)
        rebuilt(world)
        await world.poll(now_utc=NOW)
        await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
        world.clock.now = NOW + timedelta(minutes=1)
        await tick(world.deps)
        (notice,) = [n for n in world.notifier.notices() if n.key.startswith("CARD_UNCONFIRMED")]
        assert notice.title.startswith("[DEV] ")
    finally:
        world.close()


# --- orders placed but not filled (H2, M4) ------------------------------------------------------


async def test_a_working_order_blocks_cancel_and_halts_at_the_end(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
    cycle_id = cycle_of(world)
    place_all(world, working=True)
    answer = await world.press(
        ButtonAction.CANCEL, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=5)
    )
    assert "cannot be cancelled" in answer
    world.clock.now = EXECUTE_BY + timedelta(minutes=25)
    await tick(world.deps)
    assert state(world, cycle_id) is BotState.HALTED_RISK_GUARD
    cycle = world.repo.get_cycle(cycle_id)
    assert cycle is not None and cycle.outcome == "ORDERS_STILL_WORKING"


async def test_api_orders_that_never_fill_halt(tmp_path: Path) -> None:
    world = CycleWorld(tmp_path, Stage.LIVE_API)
    try:
        world.broker.api_orders_fill = False
        await world.poll(now_utc=NOW)
        await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
        brief = world.notifier.posted[0]
        from mammon.adapters.discord_bot.custom_ids import parse_custom_id

        parsed = parse_custom_id(brief.view.buttons[0].custom_id)
        assert parsed is not None
        confirm = ButtonPress(
            action=ButtonAction.CONFIRM,
            cycle_id=parsed.cycle_id,
            token=parsed.token,
            user_id=APPROVER_ID,
            guild_id=GUILD,
            channel_id=brief.ref.channel_id,
            message_id=1,
            pressed_at_utc=NOW,
        )
        await world.interactions.on_button(confirm)
        assert state(world, parsed.cycle_id) is BotState.HALTED_RISK_GUARD
        assert world.clock.now >= NOW + timedelta(minutes=5)  # it followed for 5 minutes
    finally:
        world.close()


async def test_a_fallback_cut_short_is_finished_on_restart(tmp_path: Path) -> None:
    world = CycleWorld(tmp_path, Stage.LIVE_API)
    try:
        await world.poll(now_utc=NOW)
        cycle_id = cycle_of(world)
        stored = world.repo.get_interrogation(cycle_id)
        assert stored is not None
        repo = world.repo
        repo.decide_approval(
            cycle_id, decision=ApprovalDecision.APPROVED, approver_id=APPROVER_ID, at_utc=NOW
        )
        repo.save_intents(intents_from_report(stored.report), NOW)
        for target, reason in (
            (BotState.EXECUTING, "APPROVED_API"),
            (BotState.HALTED_API_LIMITATION, "FRACTIONAL_REJECTED"),
        ):
            current = repo.get_cycle(cycle_id)
            assert current is not None
            repo.transition(
                cycle_id,
                from_state=current.state,
                to_state=target,
                reason=reason,
                payload_json="{}",
                at_utc=NOW,
            )
        for tracked in repo.intents(cycle_id):
            repo.set_intent_status(cycle_id, tracked.intent.code, IntentStatus.HANDED_TO_CARD, NOW)
        rebuilt(world)
        assert await recover(world.deps) == "FALLBACK_RESUMED"
        await tick(world.deps)
        (card,) = world.order_cards()
        assert card.after_api_rejection and len(card.intents) == 3
    finally:
        world.close()


# --- waits, catch-up, fees, interest, rollover (M3 to M7) --------------------------------------


async def test_a_wait_clears_on_a_day_with_nothing_to_buy(world: CycleWorld) -> None:
    world.broker.online = False
    await world.poll(now_utc=NOW)
    world.broker.online = True
    world.broker.my_cash = D("30.00")  # below the minimum: no brief that day
    await world.poll(now_utc=FRIDAY)
    alert = world.repo.get_alert("WAIT:OPEND_UNAVAILABLE")
    assert alert is not None and alert.resolved_at_utc is not None


async def test_a_brief_that_failed_to_post_does_not_use_up_the_day(world: CycleWorld) -> None:
    world.notifier.unavailable = True
    await world.poll(now_utc=NOW)
    assert world.briefs() == []
    world.notifier.unavailable = False
    world.clock.now = NOW + timedelta(minutes=10)
    result = await catch_up(world.deps)
    assert getattr(result, "briefed", False)


async def test_fees_not_ready_at_fill_time_are_read_again(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
    cycle_id = cycle_of(world)
    world.broker.fees_ready = False
    place_all(world)
    await world.press(ButtonAction.DONE, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=5))
    assert world.repo.fee_audits(cycle_id) == []
    world.broker.fees_ready = True
    world.clock.now = NOW + timedelta(minutes=6)
    assert await tick(world.deps) == "FEES_RETRIED"
    assert len(world.repo.fee_audits(cycle_id)) == 3


async def test_interest_dated_friday_is_read_on_monday(world: CycleWorld) -> None:
    friday = date(2026, 12, 4)
    world.broker.flows.setdefault(friday, []).append(
        CashFlow(
            clearing_date=friday,
            settlement_date=friday,
            currency="MYR",
            kind="Interest",
            direction="OUT",
            amount=D("-0.01"),
            remark="Margin interest",
        )
    )
    world.repo.set_fact("interest_read_through", "2026-12-03", NOW)
    world.clock.now = datetime(2026, 12, 7, 1, 5, tzinfo=UTC)  # Monday 09:05 MYT
    await morning_check(world.deps)
    assert world.repo.get_fact(FACT_STANDING_HALT) == "MARGIN_INTEREST_CHARGED"
    await world.interactions.on_command(
        CommandRequest(
            name=CommandName.RESUME,
            user_id=APPROVER_ID,
            guild_id=GUILD,
            channel_id=DISCORD_VALUES["discord_ch_approvals_id"],
            issued_at_utc=world.clock.now,
        )
    )
    world.clock.now += timedelta(days=1)
    await morning_check(world.deps)
    assert world.repo.get_fact(FACT_STANDING_HALT) == ""


async def test_fills_are_found_after_the_brokers_day_rolls_over(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
    cycle_id = cycle_of(world)
    place_all(world)
    world.clock.now = datetime(2026, 12, 4, 14, 0, tzinfo=UTC)  # the next New York day
    rebuilt(world)
    await recover(world.deps)
    await tick(world.deps)
    assert state(world, cycle_id) is BotState.AWAITING_T1_FX_SWEEP  # not NO_FILL


async def test_g1_sees_a_fill_that_never_settled(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
    cycle_id = cycle_of(world)
    place_all(world)
    world.clock.now = NOW + timedelta(minutes=5)
    from mammon.workflows.execute_manual import check_fills

    cycle = world.repo.get_cycle(cycle_id)
    assert cycle is not None
    await check_fills(world.deps, cycle)  # the fills are recorded
    assert unreconciled_fill(world.deps, cycle.session_date_et, world.clock.now)
    assert not unreconciled_fill(
        world.deps, cycle.session_date_et, world.clock.now + timedelta(hours=37)
    )


# --- approval and the stage (money M1, M2; secrets M1, M2) -------------------------------------


async def test_approve_checks_the_approved_amounts_against_fresh_cash(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    # RM 6.00 (about USD 1.47) less: the legs plus fees still fit the cash, but fees and
    # the drift reserve no longer do (G9). The fresh plan moves under USD 1.00 a leg, so
    # only the check on the approved amounts catches it.
    world.broker.my_cash -= D("6.00")
    answer = await world.press(
        ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=1)
    )
    assert answer.startswith("Not approved")
    assert "no longer fit your cash (RESERVE_NOT_MET)" in answer
    assert world.intents() == []
    assert world.order_cards() == []


@pytest.mark.parametrize("uptick", ["0.0004", "0.0050", "0.0200"])
async def test_approve_survives_a_small_rise_in_the_exchange_rate(
    world: CycleWorld, uptick: str
) -> None:
    """The plan is limited by the net cash, so any rise leaves the legs above the fresh
    net figure. The buffer they were planned inside absorbs it (money second pass N1)."""
    await world.poll(now_utc=NOW)
    (brief,) = world.briefs()
    assert brief.report.budget_limited_by == "NET_CASH"
    world.broker.fx += D(uptick)
    answer = await world.press(
        ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=1)
    )
    assert answer.startswith("Approved")
    assert [i.target_notional_usd for i in world.intents()] == [
        leg.target_notional_usd for leg in brief.report.orders
    ]  # the amounts the owner saw, unchanged
    assert len(world.order_cards()) == 1


@pytest.mark.parametrize(
    ("what", "change", "reason"),
    [
        ("fx", "0.0600", "RESERVE_NOT_MET"),  # the rate takes about USD 1.56 of the cash
        ("cash", "-5.00", "RESERVE_NOT_MET"),
        ("cash", "-20.00", "moved by more than"),  # about USD 4.90: buying would borrow
    ],
)
async def test_approve_still_refuses_when_the_reserve_or_the_cash_is_breached(
    world: CycleWorld, what: str, change: str, reason: str
) -> None:
    await world.poll(now_utc=NOW)
    if what == "fx":
        world.broker.fx += D(change)
    else:
        world.broker.my_cash += D(change)
    answer = await world.press(
        ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=1)
    )
    assert answer.startswith("Not approved")
    assert reason in answer
    assert world.intents() == []
    assert world.order_cards() == []


async def test_a_cycle_of_another_stage_is_left_alone(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
    cycle_id = cycle_of(world)
    rebuilt(world, stage=Stage.DEV)
    assert await recover(world.deps) == "STAGE_MISMATCH"
    world.clock.now = EXECUTE_BY + timedelta(minutes=30)
    assert await tick(world.deps) == "STAGE_MISMATCH"
    assert state(world, cycle_id) is BotState.AWAITING_MANUAL_FILL  # untouched


async def test_the_terminal_refuses_across_a_stage_change(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    cycle_id = cycle_of(world)
    rebuilt(world, stage=Stage.SHADOW, **{k: v for k, v in DISCORD_VALUES.items()})
    answer = await terminal_approve(world.deps, cycle_id)
    assert "Nothing was changed" in answer
    assert state(world, cycle_id) is BotState.AWAITING_APPROVAL


async def test_refusals_are_logged_every_time_and_alerted_once_a_day(
    world: CycleWorld, caplog: pytest.LogCaptureFixture
) -> None:
    await world.poll(now_utc=NOW)
    with caplog.at_level(logging.WARNING, logger="mammon.workflows"):
        for minute in (1, 2):
            await world.press(
                ButtonAction.APPROVE, user_id=STRANGER_ID, at_utc=NOW + timedelta(minutes=minute)
            )
    assert sum("press refused" in r.message for r in caplog.records) == 2
    keys = [n.key for n in world.notifier.notices() if n.key.startswith("PRESS_REFUSED")]
    assert len(keys) == 1 and keys[0].endswith(":20261203")


async def test_a_changed_brief_is_a_standing_halt(world: CycleWorld) -> None:
    import sqlite3

    await world.poll(now_utc=NOW)
    with sqlite3.connect(world.settings.db_path) as raw:
        raw.execute(
            "UPDATE interrogations SET report_json = replace(report_json, ?, ?)",
            ('"budget_limited_by":"NET_CASH"', '"budget_limited_by":"RESERVE"'),
        )
    await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
    assert world.repo.get_fact(FACT_STANDING_HALT) == "BRIEF_CHANGED"
    assert world.intents() == []


async def test_restart_keeps_an_abort_and_halts_an_approved_api_cycle(tmp_path: Path) -> None:
    world = CycleWorld(tmp_path, Stage.LIVE_API)
    try:
        await world.poll(now_utc=NOW)
        cycle_id = cycle_of(world)
        world.repo.decide_approval(
            cycle_id, decision=ApprovalDecision.APPROVED, approver_id=APPROVER_ID, at_utc=NOW
        )
        assert await recover(rebuilt(world).deps) == "HALTED"
        assert state(world, cycle_id) is BotState.HALTED_RISK_GUARD
        assert world.broker.orders == []
    finally:
        world.close()


async def test_restart_after_an_abort_keeps_it(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    cycle_id = cycle_of(world)
    world.repo.decide_approval(
        cycle_id, decision=ApprovalDecision.ABORTED, approver_id=APPROVER_ID, at_utc=NOW
    )
    await recover(rebuilt(world).deps)
    cycle = world.repo.get_cycle(cycle_id)
    assert cycle is not None and cycle.outcome == "ABORTED"
    await world.poll(now_utc=NOW + timedelta(minutes=30))
    assert world.last is not None and world.last.code == "ABORTED_THIS_SESSION"


async def test_restart_after_intents_saved_past_execute_by_lapses_cleanly(
    world: CycleWorld,
) -> None:
    await world.poll(now_utc=NOW)
    cycle_id = cycle_of(world)
    stored = world.repo.get_interrogation(cycle_id)
    assert stored is not None
    world.repo.decide_approval(
        cycle_id, decision=ApprovalDecision.APPROVED, approver_id=APPROVER_ID, at_utc=NOW
    )
    world.repo.save_intents(intents_from_report(stored.report), NOW)
    world.clock.now = EXECUTE_BY + timedelta(minutes=5)
    assert await recover(rebuilt(world).deps) == "APPROVAL_LAPSED"
    assert state(world, cycle_id) is BotState.IDLE


async def _confirm(world: CycleWorld) -> str:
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


async def test_api_legs_keep_the_whole_buffer_on_recheck(tmp_path: Path) -> None:
    """Fixed-quantity orders can cost up to 1% more than their target, so the buffer the
    manual amount card may use stays untouched on the API channel (money review L1)."""
    api_world = CycleWorld(tmp_path, Stage.LIVE_API)
    try:
        await api_world.poll(now_utc=NOW)
        cycle_id = cycle_of(api_world)
        first = await api_world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
        assert first.startswith("Confirm buy of $")
        api_world.broker.fx += D("0.0050")  # the same rise a manual amount card survives
        api_world.clock.now = NOW + timedelta(minutes=1)
        answer = await _confirm(api_world)
        assert answer.startswith("Not approved")
        assert "no longer fit your cash (PLAN_EXCEEDS_CASH)" in answer
        assert api_world.broker.orders == []  # nothing was sent
        assert api_world.repo.intents(cycle_id) == []
    finally:
        api_world.close()


async def test_api_ask_move_over_one_percent_supersedes_on_recheck(tmp_path: Path) -> None:
    api_world = CycleWorld(tmp_path, Stage.LIVE_API)
    try:
        for h in api_world.broker.holdings.values():
            h.qty = D(0)
        await api_world.poll(now_utc=NOW)
        cycle_id = cycle_of(api_world)
        api_world.broker.quotes_by_code["US.CIBR"] = FakeQuote(
            D("76.45"), D("76.50"), D("76.47"), D("75.56")
        )
        answer = await api_world.press(
            ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=1)
        )
        assert "moved by more than 1%" in answer
        assert state(api_world, cycle_id) is BotState.IDLE
        approval = api_world.repo.get_approval(cycle_id)
        assert approval is not None and approval.decision is ApprovalDecision.SUPERSEDED
    finally:
        api_world.close()


async def test_hybrid_fallback_unfilled_api_leg_blocks_cancel_and_halts(
    tmp_path: Path, world: CycleWorld
) -> None:
    api_world = CycleWorld(tmp_path / "api", Stage.LIVE_API)
    try:
        api_world.broker.refuse_leg = 2
        api_world.broker.api_orders_fill = False
        await api_world.poll(now_utc=NOW)
        cycle_id = cycle_of(api_world)
        await api_world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
        await _confirm(api_world)
        card = api_world.repo.get_order_card(cycle_id)
        assert card is not None and card.baseline_order_ids == ()
        # Even if broker order list has no entry yet, SUBMITTED intent blocks CANCEL / NO_FILL.
        api_world.broker.orders.clear()
        cancel_answer = await api_world.press(
            ButtonAction.CANCEL, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=5)
        )
        assert "cannot be cancelled" in cancel_answer
        assert state(api_world, cycle_id) is BotState.AWAITING_MANUAL_FILL
        cibr = next(
            t.intent for t in api_world.repo.intents(cycle_id) if t.intent.code == "US.CIBR"
        )
        api_world.broker.manual_buy(cibr.code, cibr.target_notional_usd)
        api_world.clock.now = EXECUTE_BY + timedelta(minutes=26)
        assert await tick(api_world.deps) == "WATCH_ENDED"
        ended = api_world.repo.get_cycle(cycle_id)
        assert ended is not None and ended.state is BotState.HALTED_RISK_GUARD
        assert ended.outcome == "API_ORDERS_UNFILLED"
        assert len(api_world.repo.fee_audits(cycle_id)) == 1
    finally:
        api_world.close()

    # Partial fill with another leg still open at the broker must halt instead of settling.
    await world.poll(now_utc=NOW)
    partial_id = cycle_of(world)
    await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
    intents = world.repo.intents(partial_id)
    world.broker.manual_buy(intents[0].intent.code, intents[0].intent.target_notional_usd)
    world.broker.manual_buy(
        intents[1].intent.code, intents[1].intent.target_notional_usd, working=True
    )
    await world.press(ButtonAction.DONE, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=5))
    await world.press(ButtonAction.FINISH, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=6))
    partial = world.repo.get_cycle(partial_id)
    assert partial is not None and partial.outcome == "ORDERS_STILL_WORKING"


async def test_command_refusals_logged_and_alerted_with_date_and_halt_retried_on_tick(
    tmp_path: Path, world: CycleWorld, caplog: pytest.LogCaptureFixture
) -> None:
    await world.poll(now_utc=NOW)
    with caplog.at_level(logging.WARNING, logger="mammon.workflows"):
        for minute in (1, 2):
            await world.interactions.on_command(
                CommandRequest(
                    name=CommandName.STATUS,
                    user_id=STRANGER_ID,
                    guild_id=GUILD,
                    channel_id=DISCORD_VALUES["discord_ch_approvals_id"],
                    issued_at_utc=NOW + timedelta(minutes=minute),
                )
            )
    assert sum("command refused" in r.message for r in caplog.records) == 2
    keys = [n.key for n in world.notifier.notices() if n.key.startswith("COMMAND_REFUSED")]
    assert keys == [f"COMMAND_REFUSED:NOT_APPROVER:{str(STRANGER_ID)[-4:]}:20261203"]

    # NO_SWEEP settled cycle with deferred fees still gets audited on subsequent tick.
    no_sweep = CycleWorld(tmp_path / "nosweep")
    try:
        no_sweep.broker.us_cash = D("500.00")
        await no_sweep.poll(now_utc=NOW)
        ns_id = cycle_of(no_sweep)
        await no_sweep.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
        no_sweep.broker.fees_ready = False
        place_all(no_sweep)
        await no_sweep.press(
            ButtonAction.DONE, user_id=APPROVER_ID, at_utc=NOW + timedelta(minutes=5)
        )
        assert no_sweep.repo.open_cycle() is None
        assert no_sweep.repo.fee_audits(ns_id) == []
        no_sweep.broker.fees_ready = True
        no_sweep.clock.now = NOW + timedelta(minutes=6)
        assert await tick(no_sweep.deps) == "FEES_RETRIED"
        assert len(no_sweep.repo.fee_audits(ns_id)) == 3
    finally:
        no_sweep.close()

    # Missed halt announcement during a Discord outage self-heals on tick.
    halt_world = CycleWorld(tmp_path / "halt", Stage.LIVE_API)
    try:
        halt_world.broker.lose_leg = 1
        await halt_world.poll(now_utc=NOW)
        await halt_world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
        halt_world.notifier.unavailable = True
        await _confirm(halt_world)
        assert [
            n for n in halt_world.notifier.notices() if n.key == "HALT:ORDER_STATE_UNKNOWN"
        ] == []
        halt_world.notifier.unavailable = False
        halt_world.clock.now = NOW + timedelta(minutes=1)
        await tick(halt_world.deps)
        assert [
            n.key for n in halt_world.notifier.notices() if n.key == "HALT:ORDER_STATE_UNKNOWN"
        ] == ["HALT:ORDER_STATE_UNKNOWN"]
    finally:
        halt_world.close()
