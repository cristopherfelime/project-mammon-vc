"""I8. At most 3 legs, at most the cycle cap, one approved cycle per session date
(plan section 7; amendment A9).
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from builders import (
    CYCLE_ID,
    EXECUTE_BY,
    NOW,
    make_api_report,
    make_leg,
    make_report,
    make_settings,
    plan_a_legs,
)
from harness import CardHarness, GatewayHarness, RepoHarness
from ledger_steps import approve, move, open_brief
from pydantic import ValidationError

from mammon.domain.contracts import (
    HARD_CYCLE_CEILING_USD,
    MAX_LEGS,
    TRADE_UNIVERSE,
    AllowedTradeTicker,
    BotState,
    CardEntryMode,
    ContractViolation,
    OrderIntent,
    Stage,
    intents_from_report,
)
from mammon.ports.errors import DuplicateApprovedCycle
from mammon.ports.notifier import OrderCard

D = Decimal
SECOND_ID = "20261203-0002"


def test_three_legs_is_the_most_a_report_can_hold() -> None:
    assert len(TRADE_UNIVERSE) == MAX_LEGS == 3
    legs = plan_a_legs()
    with pytest.raises(ValidationError):
        make_report(orders=(*legs, make_leg("US.IVV", "10.00")), deploy_budget_usd=D("113.50"))


def test_an_etf_cannot_appear_twice() -> None:
    twice = (make_leg("US.IVV", "50.00"), make_leg("US.IVV", "53.50"))
    with pytest.raises(ValidationError):
        make_report(orders=twice)


def test_the_legs_must_spend_exactly_the_budget() -> None:
    with pytest.raises(ValidationError):
        make_report(deploy_budget_usd=D("103.49"))
    with pytest.raises(ValidationError):
        make_report(deploy_budget_usd=D("250.00"))


@pytest.mark.parametrize("amount", ["1000.01", "2500.00", "1000000.00"])
def test_nothing_above_the_hard_ceiling_can_exist(amount: str) -> None:
    assert D("1000") == HARD_CYCLE_CEILING_USD
    with pytest.raises(ValidationError):
        make_leg("US.IVV", amount)
    with pytest.raises(ValidationError):
        make_report(orders=(), routing_mode="NO_ACTION", deploy_budget_usd=D(amount))


@pytest.mark.parametrize("amount", ["4.99", "0.00", "-5.00"])
def test_no_leg_below_the_broker_minimum(amount: str) -> None:
    with pytest.raises(ValidationError):
        make_leg("US.IVV", amount, est_notional_post_trunc_usd=D("5.00"))


def test_the_configured_cap_defaults_to_250_and_cannot_pass_the_ceiling() -> None:
    assert make_settings().max_cycle_usd == D("250")
    with pytest.raises(ValidationError):
        make_settings(max_cycle_usd=HARD_CYCLE_CEILING_USD + D("0.01"))


def _single(code: AllowedTradeTicker, amount: str) -> OrderIntent:
    report = make_report(orders=(make_leg(code, amount),), deploy_budget_usd=D(amount))
    return intents_from_report(report)[0]


def test_an_order_card_cannot_total_more_than_the_hard_ceiling() -> None:
    shared = "0" * 64
    intents = tuple(
        _single(code, "400.00").revalidated(brief_hash=shared) for code in TRADE_UNIVERSE
    )
    with pytest.raises(ValidationError):
        OrderCard(
            cycle_id=CYCLE_ID,
            intents=intents,
            entry_mode=CardEntryMode.AMOUNT,
            execute_by_utc=EXECUTE_BY,
        )


def test_the_card_builder_refuses_a_total_above_the_configured_cap(
    card_harness: CardHarness,
) -> None:
    """Phase 4. USD 299 is a valid card as data; the builder holds it to the USD 250 cap."""
    legs = (
        make_leg("US.IVV", "150.00"),
        make_leg("US.CIBR", "100.00"),
        make_leg("US.ARTY", "49.00"),
    )
    report = make_report(orders=legs, deploy_budget_usd=D("299.00"))
    card = OrderCard(
        cycle_id=CYCLE_ID,
        intents=intents_from_report(report),
        entry_mode=CardEntryMode.AMOUNT,
        execute_by_utc=EXECUTE_BY,
    )
    with pytest.raises(ContractViolation):
        card_harness.order_card_text(card)


def test_the_gateway_refuses_an_intent_above_the_configured_cap(
    gateway_harness: GatewayHarness,
) -> None:
    """Phase 3. USD 999 is a valid intent as data; the gateway holds it to the USD 250 cap."""
    leg = make_leg("US.IVV", "999.00", qty_decimals=3)
    report = make_api_report(orders=(leg,), deploy_budget_usd=D("999.00"))
    gateway = gateway_harness.build(Stage.LIVE_API)
    gateway.unlock()
    try:
        with pytest.raises(ContractViolation):
            gateway.place_market_buy(gateway_harness.account, intents_from_report(report)[0])
    finally:
        gateway.lock()
    assert "place_order" not in gateway_harness.sdk_calls()


def test_the_ledger_allows_one_approved_cycle_per_session_date(repo_harness: RepoHarness) -> None:
    """Phase 3. The first cycle is approved and ends; a second one the same day cannot be."""
    repo = repo_harness.make()
    open_brief(repo)
    approve(repo)
    move(repo, CYCLE_ID, BotState.AWAITING_APPROVAL, BotState.AWAITING_MANUAL_FILL, "APPROVED")
    first = repo.get_cycle(CYCLE_ID)
    assert first is not None
    assert first.approved_at_utc == NOW
    move(repo, CYCLE_ID, BotState.AWAITING_MANUAL_FILL, BotState.IDLE, "EXPIRED_NO_FILL")

    open_brief(repo, SECOND_ID)
    approve(repo, SECOND_ID)
    with pytest.raises(DuplicateApprovedCycle):
        move(repo, SECOND_ID, BotState.AWAITING_APPROVAL, BotState.AWAITING_MANUAL_FILL, "APPROVED")
    second = repo.get_cycle(SECOND_ID)
    assert second is not None
    assert second.state is BotState.AWAITING_APPROVAL
    assert second.approved_at_utc is None


def test_an_unapproved_cycle_does_not_use_up_the_day(repo_harness: RepoHarness) -> None:
    """Phase 3. The positive case: an expired brief leaves room for one approval that day."""
    repo = repo_harness.make()
    open_brief(repo)
    move(repo, CYCLE_ID, BotState.AWAITING_APPROVAL, BotState.IDLE, "APPROVAL_EXPIRED")
    open_brief(repo, SECOND_ID)
    approve(repo, SECOND_ID)
    move(repo, SECOND_ID, BotState.AWAITING_APPROVAL, BotState.AWAITING_MANUAL_FILL, "APPROVED")
    second = repo.get_cycle(SECOND_ID)
    assert second is not None
    assert second.approved_at_utc == NOW
