"""The simulated account (plan 6.3): two currencies, the margin trap, the float and the sweep."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from builders import api_intents, make_account

from mammon.adapters.fake_broker import FakeBroker
from mammon.domain.cash import float_pending, unleveraged_gross_cash
from mammon.domain.contracts import ContractViolation, Stage
from mammon.ports.broker import BrokerPort, TradingDayKind
from mammon.ports.errors import (
    AccountMismatch,
    BrokerUnavailable,
    OrderRejected,
    QuotesUnavailable,
    SchemaDrift,
    StageError,
)

D = Decimal
NOW = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)  # 10:00 in New York


def broker(**fields: object) -> FakeBroker:
    return FakeBroker(now_utc=lambda: NOW, **fields)  # type: ignore[arg-type]


def test_it_implements_the_port() -> None:
    assert isinstance(broker(), BrokerPort)


def test_power_is_far_above_the_cash() -> None:
    fake = broker()
    cash = fake.cash_state(fake.account)
    own = cash.us_cash + cash.my_cash / fake.fx
    assert cash.power_usd > 2 * own  # the margin trap of spec 1.1
    gross = unleveraged_gross_cash(
        power_usd=cash.power_usd,
        us_cash=cash.us_cash,
        my_cash=cash.my_cash,
        myr_net_cash_power=cash.myr_net_cash_power,
        frozen_cash_usd=cash.frozen_cash_usd,
        fx=fake.fx,
    )
    assert gross == D("108.00")


def test_a_purchase_from_ringgit_leaves_a_float_until_the_sweep() -> None:
    fake = broker()
    order_id = fake.manual_buy("US.IVV", D("40.16"))
    cash = fake.cash_state(fake.account)
    assert cash.us_cash < D("-40")
    assert cash.my_avl_withdrawal_cash < cash.my_cash  # ringgit held against the float
    assert float_pending(
        us_cash=cash.us_cash,
        my_cash=cash.my_cash,
        my_avl_withdrawal_cash=cash.my_avl_withdrawal_cash,
        unreconciled_fill_36h=False,
    )
    (order,) = fake.orders_today(fake.account)
    assert (order.order_id, order.amount, order.dealt_qty) == (order_id, D("40.16"), D("0.0548"))
    assert order_id in fake.order_fees(fake.account, [order_id])

    spent = fake.sweep()
    after = fake.cash_state(fake.account)
    assert after.us_cash == 0
    assert after.my_cash == D("440.77") - spent
    assert after.my_avl_withdrawal_cash == after.my_cash
    kinds = {flow.kind for flow in fake.cash_flows(fake.account, date(2026, 12, 3))}
    assert {"Securities Buy", "Auto Currency Exchange"} <= kinds


def test_a_partial_fill() -> None:
    fake = broker()
    fake.manual_buy("US.CIBR", D("42.23"), fraction=D("0.5"))
    (order,) = fake.orders_today(fake.account)
    assert order.executed_notional < D("21.12")


def test_trouble_on_demand() -> None:
    fake = broker(online=False)
    assert not fake.health().reachable
    with pytest.raises(BrokerUnavailable):
        fake.quotes(["US.IVV"])
    fake.online, fake.quotes_lost = True, True
    with pytest.raises(QuotesUnavailable):
        fake.quotes(["US.IVV"])
    fake.quotes_lost, fake.blank_field = False, "my_cash"
    with pytest.raises(SchemaDrift):
        fake.cash_state(fake.account)


def test_the_calendar_decides_trading_days() -> None:
    fake = broker()
    assert fake.trading_day(date(2026, 11, 26)).kind is TradingDayKind.CLOSED
    assert fake.trading_day(date(2026, 11, 27)).kind is TradingDayKind.MORNING
    assert fake.trading_day(date(2029, 7, 5)).kind is TradingDayKind.WHOLE  # outside the range
    fake.day_overrides[date(2026, 12, 3)] = TradingDayKind.UNKNOWN
    assert fake.trading_day(date(2026, 12, 3)).kind is TradingDayKind.UNKNOWN


@pytest.mark.parametrize("stage", [Stage.DEV, Stage.SHADOW, Stage.LIVE_MANUAL])
def test_privileged_calls_need_live_api(stage: Stage) -> None:
    fake = broker(stage=stage, armed=True)
    for call in (fake.unlock, fake.lock):
        with pytest.raises(StageError):
            call()
    with pytest.raises(StageError):
        fake.place_market_buy(fake.account, api_intents()[0])
    assert fake.orders == []


def test_an_api_order_fills_and_is_never_repeated() -> None:
    fake = broker(stage=Stage.LIVE_API, armed=True)
    with pytest.raises(StageError):
        fake.place_market_buy(fake.account, api_intents()[0])
    fake.unlock()
    order_id = fake.place_market_buy(fake.account, api_intents()[0])
    (order,) = fake.orders_today(fake.account)
    assert (order.order_id, order.remark) == (order_id, "MAMMON_20261203-7c1e_IVV")
    with pytest.raises(ContractViolation):
        fake.place_market_buy(fake.account, api_intents()[0])
    with pytest.raises(AccountMismatch):
        fake.place_market_buy(make_account(), api_intents()[1])


def test_a_refusal_is_reported_once() -> None:
    fake = broker(
        stage=Stage.LIVE_API, armed=True, refuse_next_order="Fractional quantity not supported"
    )
    fake.unlock()
    with pytest.raises(OrderRejected) as caught:
        fake.place_market_buy(fake.account, api_intents()[0])
    assert caught.value.fractional_related
    fake.place_market_buy(fake.account, api_intents()[1])  # the next one goes through


@pytest.mark.parametrize("stage", [Stage.SHADOW, Stage.LIVE_MANUAL, Stage.LIVE_API])
def test_rehearse_helpers_require_stage_dev(stage: Stage) -> None:
    fake = broker(stage=stage, armed=True)
    with pytest.raises(StageError):
        fake.rehearse_fill("20261203-7c1e", api_intents())
    with pytest.raises(StageError):
        fake.rehearse_sweep("20261203-7c1e")


def test_rehearse_fill_and_sweep_are_idempotent_per_cycle() -> None:
    fake = broker(stage=Stage.DEV)
    intents = api_intents()
    assert fake.rehearse_fill("20261203-7c1e", intents) is True
    assert fake.rehearse_fill("20261203-7c1e", intents) is False
    assert len(fake.orders) == len(intents)
    assert fake.cash_state(fake.account).us_cash < 0
    assert fake.rehearse_sweep("20261203-7c1e") is True
    assert fake.rehearse_sweep("20261203-7c1e") is False
    assert fake.cash_state(fake.account).us_cash == 0
