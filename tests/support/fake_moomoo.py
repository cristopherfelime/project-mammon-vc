"""A stand-in for the moomoo SDK, for tests that must never reach OpenD.

Shapes follow moomoo-api 10.12.7208 as read from its source:

* every query returns `(ret, data)`: `(0, DataFrame)` on success, `(-1, message)` on error;
* frames carry the SDK's own column lists;
* a value the server did not send is the text "N/A", not NaN.

tests/unit/test_sdk_surface.py checks the method signatures here against the installed
package, so this file cannot drift from the real SDK unnoticed.

The default scenario is the plan's worked example: a ringgit-only deposit of RM 440.77
at 4.0812, three ETF positions, a margin `power` far above the cash, and a short order
history with fees.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pandas as pd  # type: ignore[import-untyped]

RET_OK = 0
RET_ERROR = -1
NA = "N/A"

ACC_LIST_COLUMNS = [
    "acc_id", "trd_env", "acc_type", "uni_card_num", "card_num", "security_firm",
    "sim_acc_type", "competition_acc_name", "trdmarket_auth", "acc_status", "acc_role",
    "jp_acc_type",
]  # fmt: skip
ACCINFO_COLUMNS = [
    "power", "max_power_short", "net_cash_power", "total_assets", "securities_assets",
    "fund_assets", "bond_assets", "cash", "market_val", "long_mv", "short_mv",
    "pending_asset", "interest_charged_amount", "frozen_cash", "avl_withdrawal_cash",
    "max_withdrawal", "currency", "available_funds", "unrealized_pl", "realized_pl",
    "risk_level", "risk_status", "initial_margin", "margin_call_margin",
    "maintenance_margin",
    "hk_cash", "hk_avl_withdrawal_cash", "hkd_net_cash_power", "hkd_assets",
    "us_cash", "us_avl_withdrawal_cash", "usd_net_cash_power", "usd_assets",
    "cn_cash", "cn_avl_withdrawal_cash", "cnh_net_cash_power", "cnh_assets",
    "jp_cash", "jp_avl_withdrawal_cash", "jpy_net_cash_power", "jpy_assets",
    "sg_cash", "sg_avl_withdrawal_cash", "sgd_net_cash_power", "sgd_assets",
    "au_cash", "au_avl_withdrawal_cash", "aud_net_cash_power", "aud_assets",
    "ca_cash", "ca_avl_withdrawal_cash", "cad_net_cash_power", "cad_assets",
    "my_cash", "my_avl_withdrawal_cash", "myr_net_cash_power", "myr_assets",
    "is_pdt", "pdt_seq", "beginning_dtbp", "remaining_dtbp", "dt_call_amount",
    "dt_status", "crypto_mv", "exposure_level", "exposure_limit", "used_limit",
    "remaining_limit",
]  # fmt: skip
POSITION_COLUMNS = [
    "code", "stock_name", "position_market", "qty", "can_sell_qty", "cost_price",
    "cost_price_valid", "average_cost", "diluted_cost", "market_val", "nominal_price",
    "pl_ratio", "pl_ratio_valid", "pl_ratio_avg_cost", "pl_val", "pl_val_valid",
    "today_buy_qty", "today_buy_val", "today_pl_val", "today_trd_val", "today_sell_qty",
    "today_sell_val", "position_side", "unrealized_pl", "realized_pl", "currency",
    "position_id", "combo_id", "strategy_type", "position_type", "acc_id", "jp_acc_type",
    "payout_if_win",
]  # fmt: skip
ORDER_COLUMNS = [
    "code", "stock_name", "order_market", "trd_side", "order_type", "order_status",
    "order_id", "qty", "price", "create_time", "updated_time", "dealt_qty",
    "dealt_avg_price", "last_err_msg", "remark", "time_in_force", "fill_outside_rth",
    "session", "aux_price", "trail_type", "trail_value", "trail_spread", "currency",
    "jp_acc_type", "expire_time", "amount", "strategy_type", "combo_legs",
]  # fmt: skip
ORDER_FEE_COLUMNS = ["order_id", "fee_amount", "fee_details"]
MAX_QTY_COLUMNS = [
    "max_cash_buy", "max_cash_and_margin_buy", "max_position_sell", "max_sell_short",
    "max_buy_back", "long_required_im", "short_required_im", "session",
]  # fmt: skip
CASH_FLOW_COLUMNS = [
    "cashflow_id", "clearing_date", "settlement_date", "currency", "cashflow_type",
    "cashflow_direction", "cashflow_amount", "cashflow_remark", "create_time",
]  # fmt: skip
SNAPSHOT_COLUMNS = [
    "code", "name", "update_time", "last_price", "open_price", "high_price", "low_price",
    "prev_close_price", "volume", "turnover", "turnover_rate", "suspension",
    "listing_date", "lot_size", "price_spread", "stock_owner", "ask_price", "bid_price",
    "ask_vol", "bid_vol", "sec_status",
]  # fmt: skip
MARKET_STATE_COLUMNS = ["code", "stock_name", "market_state"]

# Methods of the real SDK that change something. The fake has them so that a test can
# prove they were never reached.
ORDER_CHANGING_TRADE_CALLS = (
    "unlock_trade",
    "place_order",
    "modify_order",
    "cancel_all_order",
    "change_order",
    "place_combo_order",
    "test_cmd",
)
STATE_CHANGING_QUOTE_CALLS = (
    "subscribe",
    "unsubscribe",
    "unsubscribe_all",
    "set_price_reminder",
    "modify_user_security",
    "set_option_event_alert",
    "subscribe_event_contract",
    "unsubscribe_event_contract",
    "unsubscribe_all_event_contract",
    "test_cmd",
)


def order_row(
    order_id: str,
    code: str,
    status: str,
    qty: float,
    dealt_qty: float,
    price: float,
    create_time: str,
    *,
    side: str = "BUY",
    order_type: str = "MARKET",
    amount: object = NA,
) -> dict[str, Any]:
    return {
        "code": code,
        "stock_name": code.split(".", 1)[1],
        "order_market": code.split(".", 1)[0],
        "trd_side": side,
        "order_type": order_type,
        "order_status": status,
        "order_id": order_id,
        "qty": qty,
        "price": price,
        "create_time": create_time,
        "updated_time": create_time,
        "dealt_qty": dealt_qty,
        "dealt_avg_price": price if dealt_qty else 0.0,
        "last_err_msg": "",
        "remark": "",
        "time_in_force": "DAY",
        "fill_outside_rth": False,
        "session": "RTH",
        "aux_price": NA,
        "trail_type": NA,
        "trail_value": NA,
        "trail_spread": NA,
        "currency": "USD",
        "jp_acc_type": NA,
        "expire_time": NA,
        "amount": amount,
        "strategy_type": NA,
        "combo_legs": [],
    }


def flow_row(
    flow_id: int, day: str, currency: str, kind: str, direction: str, amount: float, remark: str
) -> dict[str, Any]:
    return {
        "cashflow_id": flow_id,
        "clearing_date": day,
        "settlement_date": day,
        "currency": currency,
        "cashflow_type": kind,
        "cashflow_direction": direction,
        "cashflow_amount": amount,
        "cashflow_remark": remark,
        "create_time": NA,
    }


def _default_orders() -> list[dict[str, Any]]:
    return [
        order_row("FA1000000000000101", "US.IVV", "FILLED_ALL", 0.0548, 0.0548, 729.93,
                  "2026-10-06 10:15:22"),
        order_row("FA1000000000000102", "US.CIBR", "FILLED_ALL", 0.5588, 0.5588, 75.50,
                  "2026-10-06 10:16:01"),
        order_row("FA1000000000000103", "US.ARTY", "FILLED_ALL", 0.3197, 0.3197, 66.00,
                  "2026-10-06 10:16:40"),
        order_row("FA1000000000000104", "US.ARTY", "FILLED_ALL", 2.0, 2.0, 64.00,
                  "2026-09-08 11:02:10"),
        order_row("FA1000000000000105", "US.IVV", "FILLED_ALL", 0.05, 0.05, 700.00,
                  "2026-08-04 10:30:00"),
        order_row("FA1000000000000106", "US.CIBR", "CANCELLED_ALL", 0.5, 0.0, 74.00,
                  "2026-08-04 10:31:00"),
        order_row("FA1000000000000107", "US.NVDA", "FILLED_ALL", 1.0, 1.0, 120.00,
                  "2026-07-10 09:45:00"),
    ]  # fmt: skip


def _default_fees() -> dict[str, dict[str, Any]]:
    def fee(order_id: str, *items: tuple[str, float]) -> dict[str, Any]:
        return {
            "order_id": order_id,
            "fee_amount": round(sum(value for _, value in items), 4),
            "fee_details": list(items),
        }

    rows = [
        # Under one share: platform fee 0.99% rounded up, stamp duty RM 1 at that day's rate.
        fee("FA1000000000000101", ("Platform Fees", 0.40), ("Stamp Duty", 0.2375)),
        fee("FA1000000000000102", ("Platform Fees", 0.42), ("Stamp Duty", 0.2375)),
        fee("FA1000000000000103", ("Platform Fees", 0.21), ("Stamp Duty", 0.2375)),
        # Two whole shares: commission, flat platform fee, settlement fee, stamp duty.
        fee("FA1000000000000104", ("Commission", 0.04), ("Platform Fees", 0.99),
            ("Settlement Fees", 0.01), ("Stamp Duty", 0.2381)),
        # One order with a charge the model does not know: the comparison must flag it.
        fee("FA1000000000000105", ("Platform Fees", 0.35), ("Stamp Duty", 0.24),
            ("Other Fees", 0.11)),
        fee("FA1000000000000107", ("Commission", 0.04), ("Platform Fees", 0.99),
            ("Settlement Fees", 0.01), ("Stamp Duty", 0.2381)),
    ]  # fmt: skip
    return {row["order_id"]: row for row in rows}


def _default_flows() -> list[dict[str, Any]]:
    return [
        flow_row(9001, "2026-08-04", "USD", "Securities Buy", "OUT", 35.00, "IVV"),
        flow_row(9002, "2026-08-05", "MYR", "Currency Exchange", "OUT", 149.10, "MYR to USD"),
        flow_row(9003, "2026-08-05", "USD", "Currency Exchange", "IN", 35.50, "MYR to USD"),
        flow_row(9004, "2026-09-08", "USD", "Securities Buy", "OUT", 128.00, "ARTY"),
        flow_row(9005, "2026-09-09", "MYR", "Currency Exchange", "OUT", 541.80, "MYR to USD"),
        flow_row(9006, "2026-09-09", "USD", "Currency Exchange", "IN", 129.00, "MYR to USD"),
        flow_row(9007, "2026-10-06", "USD", "Securities Buy", "OUT", 103.29, "IVV CIBR ARTY"),
        flow_row(9008, "2026-10-07", "MYR", "Currency Exchange", "OUT", 440.00,
                 "MYR to USD ref 20261007000123456"),
        flow_row(9009, "2026-10-07", "USD", "Currency Exchange", "IN", 104.51, "MYR to USD"),
    ]  # fmt: skip


def _default_positions() -> list[dict[str, Any]]:
    def position(code: str, qty: float, cost: float, price: float) -> dict[str, Any]:
        row: dict[str, Any] = dict.fromkeys(POSITION_COLUMNS, NA)
        row.update(
            code=code,
            stock_name=code.split(".", 1)[1],
            position_market="US",
            qty=qty,
            can_sell_qty=qty,
            cost_price=cost,
            cost_price_valid=True,
            average_cost=cost,
            diluted_cost=cost,
            market_val=round(qty * price, 2),
            nominal_price=price,
            position_side="LONG",
            currency="USD",
            position_id=77000000 + len(code),
        )
        return row

    return [
        position("US.IVV", 0.8270, 731.681, 731.68),
        position("US.CIBR", 2.2878, 75.557, 75.56),
        position("US.ARTY", 2.9381, 66.015, 66.02),
    ]


def _default_snapshots() -> dict[str, dict[str, Any]]:
    def snap(code: str, bid: float, ask: float, last: float, prev: float) -> dict[str, Any]:
        row: dict[str, Any] = dict.fromkeys(SNAPSHOT_COLUMNS, NA)
        row.update(
            code=code,
            name=code.split(".", 1)[1],
            update_time="2026-11-13 09:59:58",  # New York time, two seconds before `now`
            last_price=last,
            prev_close_price=prev,
            ask_price=ask,
            bid_price=bid,
            suspension=False,
            lot_size=1,
            sec_status="NORMAL",
        )
        return row

    return {
        "US.IVV": snap("US.IVV", 731.60, 731.68, 731.65, 728.00),
        "US.CIBR": snap("US.CIBR", 75.52, 75.56, 75.55, 75.10),
        "US.ARTY": snap("US.ARTY", 65.98, 66.02, 66.00, 65.70),
        "US.QTUM": snap("US.QTUM", 101.10, 101.20, 101.15, 100.80),
        "US.NVDA": snap("US.NVDA", 180.10, 180.14, 180.12, 178.50),
    }


@dataclass
class Scenario:
    """Everything the fake account answers with. Tests change fields to build a case."""

    now: datetime = datetime(2026, 11, 13, 15, 0, 0, tzinfo=UTC)  # 10:00 in New York
    acc_id: int = 281756455998014321
    uni_card_num: str = "1001289300635157"
    acc_type: str = "MARGIN"
    security_firm: str = "FUTUMY"
    markets: list[str] = field(default_factory=lambda: ["HK", "US", "MY"])
    with_paper_account: bool = True
    fx: float = 4.0812
    us_cash: float = 0.0
    my_cash: float = 440.77
    my_withdrawable: float = 440.77
    my_power: float = 440.77
    power_usd: float = 593.97  # includes borrowing against the ETFs: the trap of spec 1.1
    securities_usd: float = 971.94
    interest: float = 0.0
    frozen: float = 0.0
    funds_blank: set[str] = field(default_factory=set)  # field names answered as "N/A"
    positions: list[dict[str, Any]] = field(default_factory=_default_positions)
    orders: list[dict[str, Any]] = field(default_factory=_default_orders)
    fees: dict[str, dict[str, Any]] = field(default_factory=_default_fees)
    flows: list[dict[str, Any]] = field(default_factory=_default_flows)
    today_orders: list[dict[str, Any]] = field(default_factory=list)
    snapshots: dict[str, dict[str, Any]] = field(default_factory=_default_snapshots)
    market_state: str = "AFTERNOON"
    max_buy: dict[str, tuple[float, float]] = field(
        default_factory=lambda: {"US.IVV": (0.0, 0.0), "US.CIBR": (1.0, 7.0), "US.ARTY": (1.0, 8.0)}
    )
    trading_day_overrides: dict[str, str | None] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)  # api name -> error message
    qot_logined: bool = True
    trd_logined: bool = True

    def funds(self, currency: str) -> dict[str, Any]:
        rate = 1.0 if currency == "USD" else self.fx
        cash_usd = max(0.0, self.us_cash) + self.my_cash / self.fx
        total_usd = self.securities_usd + cash_usd
        row: dict[str, Any] = dict.fromkeys(ACCINFO_COLUMNS, NA)
        row.update(
            power=round(self.power_usd * rate, 2),
            net_cash_power=round(cash_usd * rate, 2),
            total_assets=round(total_usd * rate, 2),
            securities_assets=round(self.securities_usd * rate, 2),
            cash=round(cash_usd * rate, 2),
            market_val=round(self.securities_usd * rate, 2),
            interest_charged_amount=round(self.interest * rate, 2),
            frozen_cash=round(self.frozen * rate, 2),
            avl_withdrawal_cash=round(cash_usd * rate, 2),
            currency=currency,
            risk_status="LEVEL1",
            us_cash=self.us_cash,
            us_avl_withdrawal_cash=max(0.0, self.us_cash),
            usd_net_cash_power=self.us_cash,
            usd_assets=self.securities_usd,
            my_cash=self.my_cash,
            my_avl_withdrawal_cash=self.my_withdrawable,
            myr_net_cash_power=self.my_power,
            myr_assets=0.0,
        )
        for name in self.funds_blank:
            row[name] = NA
        return row


def default_scenario() -> Scenario:
    return Scenario()


def _trading_days(start: str, end: str, overrides: dict[str, str | None]) -> list[dict[str, str]]:
    """What a correct broker would answer, from the exchange calendar, plus overrides."""
    import exchange_calendars as xcals

    calendar = xcals.get_calendar("XNYS")
    early = {stamp.date().isoformat() for stamp in calendar.early_closes}
    days = {
        stamp.date().isoformat(): ("MORNING" if stamp.date().isoformat() in early else "WHOLE")
        for stamp in calendar.sessions_in_range(start[:10], end[:10])
    }
    for day, kind in overrides.items():
        if kind is None:
            days.pop(day, None)
        else:
            days[day] = kind
    return [{"time": day, "trade_date_type": kind} for day, kind in sorted(days.items())]


class _FakeContext:
    def __init__(self, scenario: Scenario, **opened_with: Any) -> None:
        self.scenario = scenario
        self.opened_with = opened_with
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.forbidden_calls: list[str] = []
        self.closed = False
        self.query_timeout: float | None = None

    def _begin(self, api: str, **kwargs: Any) -> str | None:
        """Record the call. Returns an error message when the scenario wants one."""
        self.calls.append((api, kwargs))
        return self.scenario.errors.get(api)

    def set_sync_query_connect_timeout(self, timeout: float) -> None:
        self.query_timeout = timeout

    def close(self, reason: Any = 0) -> None:
        self.closed = True


class FakeQuoteContext(_FakeContext):
    def get_global_state(self) -> tuple[int, Any]:
        if (error := self._begin("get_global_state")) is not None:
            return RET_ERROR, error
        stamp = self.scenario.now.timestamp()
        return RET_OK, {
            "market_sz": "CLOSED",
            "market_us": self.scenario.market_state,
            "market_sh": "CLOSED",
            "market_hk": "CLOSED",
            "market_my": "CLOSED",
            "server_ver": "1012",
            "trd_logined": self.scenario.trd_logined,
            "timestamp": str(int(stamp)),
            "qot_logined": self.scenario.qot_logined,
            "local_timestamp": stamp + 0.2,
            "program_status_type": "READY",
            "program_status_desc": "",
        }

    def get_market_snapshot(self, code_list: list[str]) -> tuple[int, Any]:
        if (error := self._begin("get_market_snapshot", code_list=code_list)) is not None:
            return RET_ERROR, error
        missing = [code for code in code_list if code not in self.scenario.snapshots]
        if missing:
            return RET_ERROR, f"No quote permission for {', '.join(missing)}"
        rows = [self.scenario.snapshots[code] for code in code_list]
        return RET_OK, pd.DataFrame(rows, columns=SNAPSHOT_COLUMNS)

    def get_market_state(self, code_list: list[str]) -> tuple[int, Any]:
        if (error := self._begin("get_market_state", code_list=code_list)) is not None:
            return RET_ERROR, error
        rows = [
            {"code": code, "stock_name": code, "market_state": self.scenario.market_state}
            for code in code_list
        ]
        return RET_OK, pd.DataFrame(rows, columns=MARKET_STATE_COLUMNS)

    def request_trading_days(
        self,
        market: str | None = None,
        start: str | None = None,
        end: str | None = None,
        code: str | None = None,
    ) -> tuple[int, Any]:
        error = self._begin("request_trading_days", market=market, start=start, end=end)
        if error is not None:
            return RET_ERROR, error
        assert start is not None and end is not None
        return RET_OK, _trading_days(start, end, self.scenario.trading_day_overrides)


class FakeTradeContext(_FakeContext):
    def _account_error(self, trd_env: str, acc_id: int) -> str | None:
        if trd_env != "REAL" or acc_id != self.scenario.acc_id:
            return f"Nonexisting acc_id {acc_id}!"
        return None

    def get_acc_list(self) -> tuple[int, Any]:
        if (error := self._begin("get_acc_list")) is not None:
            return RET_ERROR, error
        scenario = self.scenario
        rows: list[dict[str, Any]] = [
            {
                "acc_id": scenario.acc_id,
                "trd_env": "REAL",
                "acc_type": scenario.acc_type,
                "uni_card_num": scenario.uni_card_num,
                "card_num": NA,
                "security_firm": scenario.security_firm,
                "sim_acc_type": NA,
                "competition_acc_name": NA,
                "trdmarket_auth": list(scenario.markets),
                "acc_status": "ACTIVE",
                "acc_role": "MASTER",
                "jp_acc_type": [],
            }
        ]
        if scenario.with_paper_account:
            rows.append(
                {
                    "acc_id": 5550001,
                    "trd_env": "SIMULATE",
                    "acc_type": "MARGIN",
                    "uni_card_num": NA,
                    "card_num": NA,
                    "security_firm": NA,
                    "sim_acc_type": "STOCK",
                    "competition_acc_name": NA,
                    "trdmarket_auth": ["US"],
                    "acc_status": "ACTIVE",
                    "acc_role": NA,
                    "jp_acc_type": [],
                }
            )
        return RET_OK, pd.DataFrame(rows, columns=ACC_LIST_COLUMNS)

    def accinfo_query(
        self,
        trd_env: str = "REAL",
        acc_id: int = 0,
        acc_index: int = 0,
        refresh_cache: bool = False,
        currency: str = "HKD",
        asset_category: str = NA,
    ) -> tuple[int, Any]:
        error = self._begin(
            "accinfo_query", acc_id=acc_id, refresh_cache=refresh_cache, currency=currency
        )
        error = error or self._account_error(trd_env, acc_id)
        if error is not None:
            return RET_ERROR, error
        return RET_OK, pd.DataFrame([self.scenario.funds(currency)], columns=ACCINFO_COLUMNS)

    def position_list_query(
        self,
        code: str = "",
        pl_ratio_min: float | None = None,
        pl_ratio_max: float | None = None,
        trd_env: str = "REAL",
        acc_id: int = 0,
        acc_index: int = 0,
        refresh_cache: bool = False,
        position_market: str = NA,
        asset_category: str = NA,
        currency: str = "USD",
        show_option_strategy_view: bool = False,
    ) -> tuple[int, Any]:
        error = self._begin("position_list_query", acc_id=acc_id, refresh_cache=refresh_cache)
        error = error or self._account_error(trd_env, acc_id)
        if error is not None:
            return RET_ERROR, error
        return RET_OK, pd.DataFrame(self.scenario.positions, columns=POSITION_COLUMNS)

    def order_list_query(
        self,
        order_id: str = "",
        status_filter_list: list[str] | None = None,
        code: str = "",
        start: str = "",
        end: str = "",
        trd_env: str = "REAL",
        acc_id: int = 0,
        acc_index: int = 0,
        refresh_cache: bool = False,
        order_market: str = NA,
    ) -> tuple[int, Any]:
        error = self._begin("order_list_query", acc_id=acc_id, refresh_cache=refresh_cache)
        error = error or self._account_error(trd_env, acc_id)
        if error is not None:
            return RET_ERROR, error
        return RET_OK, pd.DataFrame(self.scenario.today_orders, columns=ORDER_COLUMNS)

    def history_order_list_query(
        self,
        status_filter_list: list[str] | None = None,
        code: str = "",
        start: str = "",
        end: str = "",
        trd_env: str = "REAL",
        acc_id: int = 0,
        acc_index: int = 0,
        order_market: str = NA,
    ) -> tuple[int, Any]:
        error = self._begin("history_order_list_query", acc_id=acc_id, start=start, end=end)
        error = error or self._account_error(trd_env, acc_id)
        if error is not None:
            return RET_ERROR, error
        rows = [row for row in self.scenario.orders if start <= row["create_time"] <= end]
        return RET_OK, pd.DataFrame(rows, columns=ORDER_COLUMNS)

    def order_fee_query(
        self,
        order_id_list: list[str] | None = None,
        trd_env: str = "REAL",
        acc_id: int = 0,
        acc_index: int = 0,
    ) -> tuple[int, Any]:
        error = self._begin("order_fee_query", acc_id=acc_id, order_id_list=order_id_list)
        error = error or self._account_error(trd_env, acc_id)
        if error is not None:
            return RET_ERROR, error
        wanted = order_id_list or []
        rows = [self.scenario.fees[oid] for oid in wanted if oid in self.scenario.fees]
        return RET_OK, pd.DataFrame(rows, columns=ORDER_FEE_COLUMNS)

    def acctradinginfo_query(
        self,
        order_type: str,
        code: str,
        price: float,
        order_id: str | None = None,
        adjust_limit: float = 0,
        trd_env: str = "REAL",
        acc_id: int = 0,
        acc_index: int = 0,
        session: str = NA,
        jp_acc_type: str = "JP_GENERAL",
        position_id: int | None = None,
    ) -> tuple[int, Any]:
        error = self._begin(
            "acctradinginfo_query", acc_id=acc_id, order_type=order_type, code=code, price=price
        )
        error = error or self._account_error(trd_env, acc_id)
        if error is not None:
            return RET_ERROR, error
        cash_qty, margin_qty = self.scenario.max_buy[code]
        row: dict[str, Any] = dict.fromkeys(MAX_QTY_COLUMNS, NA)
        row.update(
            max_cash_buy=cash_qty,
            max_cash_and_margin_buy=margin_qty,
            max_position_sell=0.0,
            session=session,
        )
        return RET_OK, pd.DataFrame([row], columns=MAX_QTY_COLUMNS)

    def get_acc_cash_flow(
        self,
        clearing_date: str = "",
        trd_env: str = "REAL",
        acc_id: int = 0,
        acc_index: int = 0,
        cashflow_direction: str = NA,
        start: str = "",
        end: str = "",
    ) -> tuple[int, Any]:
        error = self._begin("get_acc_cash_flow", acc_id=acc_id, clearing_date=clearing_date)
        error = error or self._account_error(trd_env, acc_id)
        if error is not None:
            return RET_ERROR, error
        date.fromisoformat(clearing_date)  # the real server rejects any other format
        rows = [row for row in self.scenario.flows if row["clearing_date"] == clearing_date]
        return RET_OK, pd.DataFrame(rows, columns=CASH_FLOW_COLUMNS)


def _forbidden(name: str) -> Any:
    def method(self: _FakeContext, *args: Any, **kwargs: Any) -> None:
        self.forbidden_calls.append(name)
        raise AssertionError(f"{name} must never be called")

    method.__name__ = name
    return method


for _name in ORDER_CHANGING_TRADE_CALLS:
    setattr(FakeTradeContext, _name, _forbidden(_name))
for _name in STATE_CHANGING_QUOTE_CALLS:
    setattr(FakeQuoteContext, _name, _forbidden(_name))


class FakeSysConfig:
    def __init__(self) -> None:
        self.all_daemon: bool | None = None
        self.rsa_file: str | None = None
        self.encrypt: bool | None = None

    def set_all_thread_daemon(self, all_daemon: bool) -> None:
        self.all_daemon = all_daemon

    def set_init_rsa_file(self, file: str) -> None:
        self.rsa_file = file

    def enable_proto_encrypt(self, is_encrypt: bool) -> None:
        self.encrypt = is_encrypt


def make_fake_sdk(scenario: Scenario | None = None) -> SimpleNamespace:
    """A module-like object with the parts of the SDK that the project uses."""
    chosen = scenario or default_scenario()
    created: list[_FakeContext] = []

    def open_quote(
        host: str = "127.0.0.1",
        port: int = 11111,
        is_encrypt: bool | None = None,
        is_async_connect: bool = False,
        security_firm: str = NA,
        ai_type: int = 0,
    ) -> FakeQuoteContext:
        context = FakeQuoteContext(chosen, host=host, port=port, security_firm=security_firm)
        created.append(context)
        return context

    def open_trade(
        filter_trdmarket: str = "HK",
        host: str = "127.0.0.1",
        port: int = 11111,
        is_encrypt: bool | None = None,
        security_firm: str = NA,
        ai_type: int = 0,
    ) -> FakeTradeContext:
        context = FakeTradeContext(
            chosen,
            host=host,
            port=port,
            security_firm=security_firm,
            filter_trdmarket=filter_trdmarket,
        )
        created.append(context)
        return context

    return SimpleNamespace(
        __version__="10.12.7208-fake",
        RET_OK=RET_OK,
        RET_ERROR=RET_ERROR,
        TrdEnv=SimpleNamespace(REAL="REAL", SIMULATE="SIMULATE"),
        Currency=SimpleNamespace(USD="USD", MYR="MYR"),
        TrdMarket=SimpleNamespace(NONE=NA, US="US"),
        SecurityFirm=SimpleNamespace(NONE=NA, FUTUMY="FUTUMY"),
        OrderType=SimpleNamespace(MARKET="MARKET", NORMAL="NORMAL"),
        Session=SimpleNamespace(NONE=NA, RTH="RTH"),
        TradeDateMarket=SimpleNamespace(US="US"),
        SysConfig=FakeSysConfig(),
        OpenQuoteContext=open_quote,
        OpenSecTradeContext=open_trade,
        scenario=chosen,
        contexts=created,
    )
