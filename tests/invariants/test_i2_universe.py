"""I2. The gateway and the card builder refuse any ticker outside the three ETFs.

Watchlist tickers never reach order routing (plan section 7; spec invariant 1).
"""

from __future__ import annotations

import pytest
from builders import CYCLE_ID, EXECUTE_BY, api_intents, forged, make_leg, make_report
from harness import CardHarness, GatewayHarness
from pydantic import ValidationError

from mammon.domain.contracts import (
    TRADE_UNIVERSE,
    WATCHLIST_ONLY,
    CardEntryMode,
    ContractViolation,
    Stage,
    intents_from_report,
)
from mammon.ports.notifier import OrderCard

OUTSIDERS = [*WATCHLIST_ONLY, "US.SPY", "US.ivv", "IVV", "HK.00700", ""]


def _forged_card(code: str) -> OrderCard:
    intents = intents_from_report(make_report())
    return OrderCard.model_construct(
        cycle_id=CYCLE_ID,
        intents=(forged(intents[0], code=code),),
        entry_mode=CardEntryMode.AMOUNT,
        execute_by_utc=EXECUTE_BY,
        after_api_rejection=False,
    )


@pytest.mark.parametrize("code", OUTSIDERS)
def test_no_leg_and_no_intent_can_name_another_ticker(code: str) -> None:
    with pytest.raises(ValidationError):
        make_leg("US.IVV", "40.16").revalidated(code=code)
    real = intents_from_report(make_report())[0]
    with pytest.raises(ValidationError):
        real.revalidated(code=code)


def test_intents_come_only_from_the_universe() -> None:
    codes = [intent.code for intent in intents_from_report(make_report())]
    assert codes == list(TRADE_UNIVERSE)


def test_an_order_card_cannot_be_given_another_ticker() -> None:
    intents = intents_from_report(make_report())
    with pytest.raises(ValidationError):
        OrderCard(
            cycle_id=CYCLE_ID,
            intents=(forged(intents[0], code="US.NVDA"),),
            entry_mode=CardEntryMode.AMOUNT,
            execute_by_utc=EXECUTE_BY,
        )


@pytest.mark.parametrize("code", WATCHLIST_ONLY)
def test_the_gateway_refuses_a_forged_intent(gateway_harness: GatewayHarness, code: str) -> None:
    """Phase 3. Even an intent that skipped validation cannot reach the SDK."""
    gateway = gateway_harness.build(Stage.LIVE_API)
    gateway.unlock()
    try:
        with pytest.raises((ContractViolation, ValidationError)):
            gateway.place_market_buy(gateway_harness.account, forged(api_intents()[0], code=code))
    finally:
        gateway.lock()
    assert "place_order" not in gateway_harness.sdk_calls()


@pytest.mark.parametrize("code", WATCHLIST_ONLY)
def test_the_card_builder_refuses_a_forged_leg(card_harness: CardHarness, code: str) -> None:
    """Phase 4. The card builder checks the ticker itself and does not trust its input."""
    with pytest.raises((ContractViolation, ValidationError)):
        card_harness.order_card_text(_forged_card(code))


def test_a_real_order_card_names_only_the_three_etfs(card_harness: CardHarness) -> None:
    """Phase 4."""
    card = OrderCard(
        cycle_id=CYCLE_ID,
        intents=intents_from_report(make_report()),
        entry_mode=CardEntryMode.AMOUNT,
        execute_by_utc=EXECUTE_BY,
    )
    text = card_harness.order_card_text(card)
    for ticker in ("IVV", "CIBR", "ARTY"):
        assert ticker in text
    for stranger in ("QTUM", "NVDA", "MY."):
        assert stranger not in text
