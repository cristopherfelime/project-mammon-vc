"""Stage 1 of a cycle: read the account and the market into one snapshot (spec 2.1, plan 6.9).

Each failure becomes the class plan 6.16 gives it:

- OpenD offline or logged out, quotes missing: a wait;
- the account not found or at the wrong broker, a field missing (SchemaDrift): a halt;
- an ask of zero or an exchange rate outside 2.5 to 7.0 (the snapshot cannot be built):
  a wait, not schema drift (Phase 2 note in STATE.md).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Final

from pydantic import ValidationError

from mammon.domain.cash import (
    CashFormulaError,
    choose_fx,
    debit_field_agrees,
    net_deployable,
    unleveraged_gross_cash,
)
from mammon.domain.contracts import (
    TARGET_WEIGHTS,
    TRADE_UNIVERSE,
    AccountReviewSnapshot,
    OutcomeClass,
    PositionSnapshot,
)
from mammon.domain.gates import LIVE_MARKET_STATE
from mammon.ports.errors import (
    AccountMismatch,
    BrokerUnavailable,
    PortError,
    QuotesUnavailable,
    SchemaDrift,
)
from mammon.ports.notifier import NoticeKind
from mammon.workflows.context import FACT_LAST_BROKER_READ, Deps, notify

_WEIGHT: Final = Decimal("0.000001")
UNKNOWN_SKEW_S: Final = Decimal(9999)  # beyond G3's 60 s: an unknown clock is a wait


class SnapshotFailure(Exception):
    """Why no snapshot could be taken, with the class of plan 6.16."""

    def __init__(self, reason: str, outcome: OutcomeClass, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.outcome = outcome
        self.detail = detail


def classify(error: Exception) -> SnapshotFailure:
    if isinstance(error, AccountMismatch):
        return SnapshotFailure("ACCOUNT_MISMATCH", OutcomeClass.HALT, str(error))
    if isinstance(error, SchemaDrift):
        return SnapshotFailure("SCHEMA_DRIFT", OutcomeClass.HALT, str(error))
    if isinstance(error, QuotesUnavailable):
        return SnapshotFailure("QUOTES_UNAVAILABLE", OutcomeClass.WAIT, str(error))
    if isinstance(error, BrokerUnavailable | PortError):
        return SnapshotFailure("OPEND_UNAVAILABLE", OutcomeClass.WAIT, str(error))
    return SnapshotFailure("SNAPSHOT_UNAVAILABLE", OutcomeClass.WAIT, type(error).__name__)


async def take_snapshot(deps: Deps, cycle_id: str, now_utc: datetime) -> AccountReviewSnapshot:
    """A fresh snapshot of the account, or SnapshotFailure."""
    try:
        snapshot = await _take(deps, cycle_id, now_utc)
    except SnapshotFailure:
        raise
    except (PortError, ValidationError, CashFormulaError) as error:
        raise classify(error) from None
    deps.repo.set_fact(FACT_LAST_BROKER_READ, now_utc.isoformat(), now_utc)
    return snapshot


async def _take(deps: Deps, cycle_id: str, now_utc: datetime) -> AccountReviewSnapshot:
    broker = deps.broker
    health = await deps.call(broker.health)
    if not health.usable:
        raise SnapshotFailure("OPEND_UNAVAILABLE", OutcomeClass.WAIT, health.program_status)
    account = await deps.account()
    cash = await deps.call(broker.cash_state, account)
    held = {p.code: p for p in await deps.call(broker.positions, account)}
    quotes = await deps.call(broker.quotes, list(TRADE_UNIVERSE))
    states = await deps.call(broker.market_state, list(TRADE_UNIVERSE))
    missing = [code for code in TRADE_UNIVERSE if code not in quotes]
    if missing:
        raise SnapshotFailure("QUOTES_UNAVAILABLE", OutcomeClass.WAIT, ", ".join(missing))
    reference = await deps.call(deps.fx.reference_usdmyr)
    bnm = None if reference is None else reference.usdmyr
    fx = choose_fx(cash.total_assets_usd, cash.total_assets_myr, bnm)

    gross = unleveraged_gross_cash(
        power_usd=cash.power_usd,
        us_cash=cash.us_cash,
        my_cash=cash.my_cash,
        myr_net_cash_power=cash.myr_net_cash_power,
        frozen_cash_usd=cash.frozen_cash_usd,
        fx=fx.rate,
    )
    buffer = deps.settings.safety_buffer_usd
    values = {
        code: (held[code].qty if code in held else Decimal(0)) * quotes[code].ask
        for code in TRADE_UNIVERSE
    }
    total = sum(values.values(), start=Decimal(0))
    positions = []
    for code in TRADE_UNIVERSE:
        quote = quotes[code]
        holding = held.get(code)
        weight = Decimal(0) if total == 0 else (values[code] / total).quantize(_WEIGHT)
        positions.append(
            PositionSnapshot(
                code=code,
                qty=holding.qty if holding else Decimal(0),
                cost_price=(holding.average_cost or Decimal(0)) if holding else Decimal(0),
                ask_price=quote.ask,
                bid_price=quote.bid,
                market_val_usd=values[code],
                current_weight=weight,
                target_weight=TARGET_WEIGHTS[code],
                prev_close_price=quote.prev_close,
                quoted_at_utc=quote.quoted_at_utc,
                market_state=states.get(code) or "UNKNOWN",
            )
        )
    # No server time from OpenD means the clock cannot be checked: G3 must wait, not pass.
    skew = UNKNOWN_SKEW_S
    if health.server_time_utc is not None:
        skew = Decimal(str(round((now_utc - health.server_time_utc).total_seconds(), 1)))

    agrees = debit_field_agrees(
        interest_charged_amount_usd=cash.interest_charged_amount_usd,
        us_cash=cash.us_cash,
        my_cash=cash.my_cash,
        fx=fx.rate,
    )
    if agrees is False:  # F2 rule 2: an alert, not a halt
        await notify(
            deps,
            NoticeKind.WAIT,
            "DEBIT_FIELD_MISMATCH",
            "The broker's debit field does not match the balances",
            ("Recorded for review; it does not stop a cycle (F2 rule 2).",),
        )

    return AccountReviewSnapshot(
        cycle_id=cycle_id,
        captured_at_utc=now_utc,
        trd_env=account.trd_env,
        acc_id=account.acc_id,
        uni_card_suffix="5157",
        broker_power_usd=cash.power_usd,
        us_cash=cash.us_cash,
        my_cash=cash.my_cash,
        my_avl_withdrawal_cash=cash.my_avl_withdrawal_cash,
        myr_net_cash_power=cash.myr_net_cash_power,
        frozen_cash_usd=cash.frozen_cash_usd,
        interest_charged_amount=cash.interest_charged_amount_usd,
        implied_usdmyr_fx=fx.rate,
        unleveraged_gross_cash_usd=gross,
        safety_buffer_usd=buffer,
        net_deployable_usd=net_deployable(gross, buffer),
        positions=tuple(positions),
        us_market_rth_open=all(p.market_state == LIVE_MARKET_STATE for p in positions),
        total_assets_usd=cash.total_assets_usd,
        total_assets_myr=cash.total_assets_myr,
        fx_source=fx.source,
        bnm_usdmyr_fx=bnm,
        clock_skew_seconds=skew,
    )
