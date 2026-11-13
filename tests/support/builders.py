"""Valid contract objects for tests. Each builder takes overrides for the fields under test.

The defaults follow fixture A of the plan (section 6.11): the spec's holdings priced at
their average costs, USD 108.00 of unleveraged cash, a 4.50 buffer, and the 103.50 plan
of three legs (40.16, 42.23, 21.11).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

from mammon.config.settings import Settings
from mammon.domain.contracts import (
    GATE_FIELDS,
    TARGET_WEIGHTS,
    TRADE_UNIVERSE,
    AccountReviewSnapshot,
    AllowedTradeTicker,
    ExecChannel,
    InterrogationReport,
    OrderIntent,
    PositionSnapshot,
    ProposedOrderLeg,
    Stage,
    hash_approval_token,
    intents_from_report,
)
from mammon.ports.broker import AccountRef, BrokerOrder

D = Decimal

CYCLE_ID = "20261203-7c1e"
SESSION_DATE = date(2026, 12, 3)
NOW = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)  # 10:00 in New York, inside the session
APPROVE_BY = datetime(2026, 12, 3, 20, 30, tzinfo=UTC)  # 15:30 in New York
EXECUTE_BY = datetime(2026, 12, 3, 20, 50, tzinfo=UTC)  # 15:50 in New York
APPROVAL_TOKEN = "tok_ABCdef123456"
APPROVER_ID = 111111111111111111
STRANGER_ID = 222222222222222222

ASK: dict[AllowedTradeTicker, Decimal] = {
    "US.IVV": D("731.68"),
    "US.CIBR": D("75.56"),
    "US.ARTY": D("66.02"),
}
HELD: dict[AllowedTradeTicker, Decimal] = {
    "US.IVV": D("0.8270"),
    "US.CIBR": D("2.2878"),
    "US.ARTY": D("2.9381"),
}
PLAN_A: dict[AllowedTradeTicker, str] = {
    "US.IVV": "40.16",
    "US.CIBR": "42.23",
    "US.ARTY": "21.11",
}
STAMP_USD = D("0.2451")  # RM 1 at 4.08


def make_position(code: AllowedTradeTicker, **overrides: Any) -> PositionSnapshot:
    total = sum((HELD[c] * ASK[c] for c in TRADE_UNIVERSE), start=D(0))
    value = HELD[code] * ASK[code]
    fields: dict[str, Any] = {
        "code": code,
        "qty": HELD[code],
        "cost_price": ASK[code],
        "ask_price": ASK[code],
        "bid_price": ASK[code] - D("0.05"),
        "market_val_usd": value,
        "current_weight": (value / total).quantize(D("0.000001")),
        "target_weight": TARGET_WEIGHTS[code],
        "prev_close_price": ASK[code] + D("1.00"),
        "quoted_at_utc": NOW,
        "market_state": "AFTERNOON",
    }
    fields.update(overrides)
    return PositionSnapshot(**fields)


def make_snapshot(**overrides: Any) -> AccountReviewSnapshot:
    fields: dict[str, Any] = {
        "cycle_id": CYCLE_ID,
        "captured_at_utc": NOW,
        "trd_env": "REAL",
        "acc_id": 281756400000003003,
        "uni_card_suffix": "5157",
        "broker_power_usd": D("216.00"),  # twice the cash: the margin trap
        "us_cash": D("0.00"),
        "my_cash": D("440.64"),
        "my_avl_withdrawal_cash": D("440.64"),
        "myr_net_cash_power": D("440.64"),
        "frozen_cash_usd": D("0.00"),
        "interest_charged_amount": D("0"),
        "implied_usdmyr_fx": D("4.0800"),
        "unleveraged_gross_cash_usd": D("108.00"),
        "safety_buffer_usd": D("4.50"),
        "net_deployable_usd": D("103.50"),
        "positions": tuple(make_position(code) for code in TRADE_UNIVERSE),
        "us_market_rth_open": True,
        "total_assets_usd": D("1079.94"),
        "total_assets_myr": D("4406.16"),
        "fx_source": "IMPLIED",
        "bnm_usdmyr_fx": D("4.0805"),
        "clock_skew_seconds": D("-4.4"),
    }
    fields.update(overrides)
    return AccountReviewSnapshot(**fields)


def make_leg(code: AllowedTradeTicker, amount: str, **overrides: Any) -> ProposedOrderLeg:
    target = D(amount)
    decimals = overrides.get("qty_decimals", 4)
    qty = (target / ASK[code]).quantize(D(1).scaleb(-decimals), rounding=ROUND_FLOOR)
    platform = min(D("0.99"), (D("0.0099") * target).quantize(D("0.01"), rounding=ROUND_CEILING))
    fields: dict[str, Any] = {
        "code": code,
        "target_notional_usd": target,
        "ref_ask_price": ASK[code],
        "qty_fractional": qty,
        "qty_decimals": decimals,
        "est_platform_fee_usd": platform,
        "est_stamp_duty_usd": STAMP_USD,
        "est_settlement_fee_usd": D("0"),
    }
    fields.update(overrides)
    # The estimate follows the final quantity and ask unless the test sets it itself.
    fields.setdefault(
        "est_notional_post_trunc_usd", fields["qty_fractional"] * fields["ref_ask_price"]
    )
    return ProposedOrderLeg(**fields)


def plan_a_legs() -> tuple[ProposedOrderLeg, ...]:
    return tuple(make_leg(code, PLAN_A[code]) for code in TRADE_UNIVERSE)


def make_report(**overrides: Any) -> InterrogationReport:
    """An actionable three-leg report by default.

    `passed_all_gates` and `halt_reason` follow the gate fields and the legs unless they
    are overridden, so a test can flip one gate without restating the rest.
    """
    fields: dict[str, Any] = {
        "cycle_id": CYCLE_ID,
        "routing_mode": "DYNAMIC_L2_REBALANCE",
        "exec_channel": ExecChannel.MANUAL_CARD,
        "deploy_budget_usd": D("103.50"),
        "budget_limited_by": "NET_CASH",
        "approve_by_utc": APPROVE_BY,
        "execute_by_utc": EXECUTE_BY,
        "friction_ratio_pct": D("1.71"),
        "pre_trade_l2_drift": D("0.0321"),
        "post_trade_l2_drift": D("0.0000"),
        "orders": plan_a_legs(),
    }
    fields.update({field: True for _, field in GATE_FIELDS})
    fields.update(overrides)
    if "passed_all_gates" not in overrides:
        fields["passed_all_gates"] = all(fields[field] for _, field in GATE_FIELDS)
    if "halt_reason" not in overrides:
        actionable = fields["passed_all_gates"] and len(fields["orders"]) > 0
        fields["halt_reason"] = None if actionable else "TEST_REASON"
    return InterrogationReport(**fields)


def make_no_action_report(**overrides: Any) -> InterrogationReport:
    fields: dict[str, Any] = {
        "routing_mode": "NO_ACTION_FRICTION_HOLD",
        "deploy_budget_usd": D("12.00"),
        "orders": (),
        "halt_reason": "FRICTION_HOLD",
    }
    fields.update(overrides)
    return make_report(**fields)


def with_token(report: InterrogationReport, token: str = APPROVAL_TOKEN) -> InterrogationReport:
    return report.with_approval_token_hash(hash_approval_token(token))


def make_api_report(**overrides: Any) -> InterrogationReport:
    """Plan A for the API channel: three-decimal quantities, as planned before the canary."""
    legs = tuple(make_leg(code, PLAN_A[code], qty_decimals=3) for code in TRADE_UNIVERSE)
    fields: dict[str, Any] = {"exec_channel": ExecChannel.API, "orders": legs}
    fields.update(overrides)
    return make_report(**fields)


def api_intents() -> tuple[OrderIntent, ...]:
    return intents_from_report(make_api_report())


def forged(valid: OrderIntent, **changes: Any) -> OrderIntent:
    """An intent with fields no validator would accept, as a bug or an attacker might build."""
    return OrderIntent.model_construct(**{**dict(valid), **changes})


DISCORD_VALUES: dict[str, Any] = {
    "discord_bot_token": "not-a-real-token",
    "discord_guild_id": 900000000000000001,
    "discord_approver_user_id": APPROVER_ID,
    "discord_ch_approvals_id": 900000000000000002,
    "discord_ch_alerts_id": 900000000000000003,
    "discord_ch_log_id": 900000000000000004,
}
TRADE_PASSWORD_MD5 = "0123456789abcdef0123456789abcdef"


def make_settings(stage: Stage = Stage.DEV, **overrides: Any) -> Settings:
    """Settings built from explicit values only. No file and no environment is read."""
    fields: dict[str, Any] = {"stage": stage}
    known = stage if isinstance(stage, Stage) else Stage.DEV  # a test may pass a bad stage
    if known.reads_real_account:
        fields.update(DISCORD_VALUES)
    if known.may_place_orders:
        fields["trd_pwd_md5"] = TRADE_PASSWORD_MD5
    fields.update(overrides)
    return Settings(_env_file=None, **fields)


def make_account(**overrides: Any) -> AccountRef:
    fields: dict[str, Any] = {
        "acc_id": 281756400000003003,
        "trd_env": "REAL",
        "acc_type": "MARGIN",
        "security_firm": "FUTUMY",
        "card_suffix": "5157",
        "markets": ("HK", "US", "SG", "MY"),
    }
    fields.update(overrides)
    return AccountRef(**fields)


def make_broker_order(**overrides: Any) -> BrokerOrder:
    fields: dict[str, Any] = {
        "order_id": "FA1234567890",
        "code": "US.IVV",
        "side": "BUY",
        "order_type": "MARKET",
        "status": "FILLED_ALL",
        "qty": D("0"),
        "dealt_qty": D("0.0548"),
        "dealt_avg_price": D("731.70"),
        "amount": D("40.16"),
        "currency": "USD",
        "created_raw": "2026-12-03 10:01:02.345",
        "updated_raw": "2026-12-03 10:01:03.000",
        "remark": "",
        "last_error": "",
    }
    fields.update(overrides)
    return BrokerOrder(**fields)
