"""`BrokerPort` on a simulated account, for stage DEV and the integration tests (plan 6.3).

It models what the real account does that matters to the formulas:

- two currencies: ringgit cash and US dollar cash, with an exchange rate;
- the margin trap: `power` includes borrowing against the ETFs, so it is far above cash;
- a pending USD float: a purchase paid from ringgit leaves US cash negative and locks the
  ringgit until the settlement sweep (`sweep`);
- fills, broker refusals (`refuse_next_order`), a lost quote feed, OpenD going offline,
  a missing field (`blank_field`), and orders the owner places by hand (`manual_buy`).

It obeys the same stage rules as the real gateway: below LIVE_API the privileged calls
raise StageError before anything happens, and an order is built from a validated intent
only. It never touches the network or a real account.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Final
from zoneinfo import ZoneInfo

from mammon.adapters.opend_gateway import MAX_ASK_MOVE, is_fractional_refusal
from mammon.adapters.revalidate import revalidated_intent
from mammon.domain.calendar import CalendarRangeError, UsCalendar
from mammon.domain.contracts import (
    ACCOUNT_SUFFIX,
    TRADE_UNIVERSE,
    ContractViolation,
    ExecChannel,
    OrderIntent,
    Stage,
)
from mammon.domain.fees import FEE_MODEL_V1, estimate_order_fees
from mammon.domain.gates import LIVE_MARKET_STATE
from mammon.domain.money import CENT, ZERO, ceil_cent, trunc_qty
from mammon.ports.broker import (
    AccountRef,
    BrokerHealth,
    BrokerOrder,
    CashFlow,
    FeeBreakdown,
    FeeItem,
    Quote,
    RawCashState,
    RawPosition,
    TradingDayInfo,
    TradingDayKind,
)
from mammon.ports.errors import (
    AccountMismatch,
    BrokerUnavailable,
    OrderRejected,
    QuotesUnavailable,
    SchemaDrift,
    StageError,
)

D = Decimal
NEW_YORK: Final = ZoneInfo("America/New_York")
FAKE_ACC_ID: Final = 1001
MARGIN_RATIO: Final = D("0.5")  # the broker lends about half the value of the ETFs
DEFAULT_CYCLE_CAP_USD: Final = D("250")
DEFAULT_FX: Final = D("4.0812")  # the plan's worked example
DEFAULT_MY_CASH: Final = D("440.77")  # a ringgit-only deposit
WHOLE: Final = D(1)


def _system_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class FakeQuote:
    bid: Decimal
    ask: Decimal
    last: Decimal
    prev_close: Decimal


@dataclass
class FakeHolding:
    qty: Decimal
    average_cost: Decimal


def _default_quotes() -> dict[str, FakeQuote]:
    return {
        "US.IVV": FakeQuote(D("731.60"), D("731.68"), D("731.65"), D("728.00")),
        "US.CIBR": FakeQuote(D("75.52"), D("75.56"), D("75.55"), D("75.10")),
        "US.ARTY": FakeQuote(D("65.98"), D("66.02"), D("66.00"), D("65.70")),
        "US.QTUM": FakeQuote(D("101.10"), D("101.20"), D("101.15"), D("100.80")),
        "US.NVDA": FakeQuote(D("180.10"), D("180.14"), D("180.12"), D("178.50")),
    }


def _default_holdings() -> dict[str, FakeHolding]:
    return {
        "US.IVV": FakeHolding(D("0.8270"), D("731.68")),
        "US.CIBR": FakeHolding(D("2.2878"), D("75.56")),
        "US.ARTY": FakeHolding(D("2.9381"), D("66.02")),
    }


@dataclass
class FakeBroker:
    """A simulated account. Tests change the public fields to build a case."""

    stage: Stage = Stage.DEV
    now_utc: Callable[[], datetime] = _system_now
    max_cycle_usd: Decimal = DEFAULT_CYCLE_CAP_USD
    armed: bool = False  # stands for data/LIVE_API_ARMED
    # The account
    fx: Decimal = DEFAULT_FX  # what the broker converts at
    us_cash: Decimal = ZERO
    my_cash: Decimal = DEFAULT_MY_CASH
    my_locked: Decimal = ZERO  # ringgit held against a USD float until the sweep
    frozen_usd: Decimal = ZERO
    debt_usd: Decimal = ZERO  # the debit balance the broker reports (finding F2)
    holdings: dict[str, FakeHolding] = field(default_factory=_default_holdings)
    # The market
    quotes_by_code: dict[str, FakeQuote] = field(default_factory=_default_quotes)
    market: str = "AFTERNOON"
    quote_age_s: int = 2
    server_clock_offset_s: int = 0  # the broker's clock minus ours (gate G3's skew)
    day_overrides: dict[date, TradingDayKind] = field(default_factory=dict)
    # Trouble on demand
    online: bool = True
    logged_in: bool = True
    quotes_lost: bool = False
    blank_field: str | None = None  # a fund field answered as missing: SchemaDrift
    refuse_next_order: str | None = None  # the broker's message for the next API order
    refuse_leg: int | None = None  # refuse the Nth API order (1-based) with refuse_message
    refuse_message: str = "Fractional quantity not supported"
    lose_leg: int | None = None  # the Nth API order's answer is lost: state unknown
    api_orders_fill: bool = True  # False: API orders stay SUBMITTED and never fill
    fees_ready: bool = True  # False: order_fee_query has nothing yet
    fee_extra_usd: Decimal = ZERO  # charged on top of the model, to simulate fee drift
    # What happened
    orders: list[tuple[date, BrokerOrder]] = field(default_factory=list)
    fees: dict[str, FeeBreakdown] = field(default_factory=dict)
    flows: dict[date, list[CashFlow]] = field(default_factory=dict)
    unlocked: bool = False
    _next_id: int = field(default=1, init=False, repr=False)
    _sent: set[tuple[str, str]] = field(default_factory=set, init=False, repr=False)
    _api_orders: int = field(default=0, init=False, repr=False)
    _calendar: UsCalendar | None = field(default=None, init=False, repr=False)
    _rehearsed_fills: set[str] = field(default_factory=set, init=False, repr=False)
    _rehearsed_sweeps: set[str] = field(default_factory=set, init=False, repr=False)

    @property
    def account(self) -> AccountRef:
        return AccountRef(
            acc_id=FAKE_ACC_ID,
            trd_env="SIMULATE",
            acc_type="MARGIN",
            security_firm="FUTUMY",
            card_suffix=ACCOUNT_SUFFIX,
            markets=("HK", "US", "MY"),
        )

    # --- helpers ------------------------------------------------------------------------

    def _reachable(self) -> None:
        if not self.online:
            raise BrokerUnavailable("OpenD does not answer (simulated)")
        if not self.logged_in:
            raise BrokerUnavailable("OpenD is logged out (simulated)")

    def _checked(self, account: AccountRef) -> None:
        self._reachable()
        if account != self.account:
            raise AccountMismatch("the account handed in is not the simulated one")

    def _today_et(self) -> date:
        return self.now_utc().astimezone(NEW_YORK).date()

    def _securities_usd(self) -> Decimal:
        return sum(
            (h.qty * self.quotes_by_code[code].last for code, h in self.holdings.items()),
            start=ZERO,
        )

    def _own_cash_usd(self) -> Decimal:
        return self.us_cash + self.my_cash / self.fx

    # --- reads --------------------------------------------------------------------------

    def health(self) -> BrokerHealth:
        return BrokerHealth(
            reachable=self.online,
            quote_logged_in=self.online and self.logged_in,
            trade_logged_in=self.online and self.logged_in,
            program_status="READY" if self.online else "UNREACHABLE",
            opend_version="FAKE",
            server_time_utc=(
                self.now_utc() + timedelta(seconds=self.server_clock_offset_s)
                if self.online
                else None
            ),
            us_market_state=self.market if self.online else None,
        )

    def resolve_account(self, suffix: str) -> AccountRef:
        self._reachable()
        if suffix != ACCOUNT_SUFFIX:
            raise AccountMismatch("no simulated account has that card suffix")
        return self.account

    def cash_state(self, account: AccountRef) -> RawCashState:
        self._checked(account)
        if self.blank_field is not None:
            raise SchemaDrift(f"funds: the field {self.blank_field} is not a finite number")
        own = self._own_cash_usd()
        total = self._securities_usd() + own
        return RawCashState(
            captured_at_utc=self.now_utc(),
            power_usd=(max(ZERO, own) + self._securities_usd() * MARGIN_RATIO).quantize(CENT),
            total_assets_usd=total.quantize(CENT),
            total_assets_myr=(total * self.fx).quantize(CENT),
            net_cash_usd=own.quantize(CENT),
            us_cash=self.us_cash,
            my_cash=self.my_cash,
            my_avl_withdrawal_cash=max(ZERO, self.my_cash - self.my_locked),
            myr_net_cash_power=self.my_cash - self.my_locked,
            frozen_cash_usd=self.frozen_usd,
            interest_charged_amount_usd=self.debt_usd,
        )

    def positions(self, account: AccountRef) -> Sequence[RawPosition]:
        self._checked(account)
        return [
            RawPosition(
                code=code,
                qty=holding.qty,
                can_sell_qty=holding.qty,
                average_cost=holding.average_cost,
                diluted_cost=holding.average_cost,
                nominal_price=self.quotes_by_code[code].last,
                market_val=(holding.qty * self.quotes_by_code[code].last).quantize(CENT),
                currency="USD",
                position_side="LONG",
            )
            for code, holding in self.holdings.items()
            if holding.qty > 0
        ]

    def quotes(self, codes: Sequence[str]) -> Mapping[str, Quote]:
        self._reachable()
        if self.quotes_lost:
            raise QuotesUnavailable("the quote feed is lost (simulated)")
        stamp = self.now_utc().timestamp() - self.quote_age_s
        found = {
            code: Quote(
                code=code,
                bid=q.bid,
                ask=q.ask,
                last=q.last,
                prev_close=q.prev_close,
                quoted_at_utc=datetime.fromtimestamp(stamp, tz=UTC),
                sec_status="NORMAL",
            )
            for code in dict.fromkeys(codes)
            if (q := self.quotes_by_code.get(code)) is not None
        }
        if codes and not found:
            raise QuotesUnavailable(f"no quote for {', '.join(codes)} (simulated)")
        return found

    def market_state(self, codes: Sequence[str]) -> Mapping[str, str]:
        self._reachable()
        return dict.fromkeys(codes, self.market)

    def trading_day(self, day_et: date) -> TradingDayInfo:
        self._reachable()
        if day_et in self.day_overrides:
            return TradingDayInfo(day=day_et, kind=self.day_overrides[day_et])
        if self._calendar is None:
            self._calendar = UsCalendar.around(day_et)
        try:
            session = self._calendar.session(day_et)
        except CalendarRangeError:
            self._calendar = UsCalendar.around(day_et)
            session = self._calendar.session(day_et)
        if session is None:
            kind = TradingDayKind.CLOSED
        elif session.early_close:
            kind = TradingDayKind.MORNING
        else:
            kind = TradingDayKind.WHOLE
        return TradingDayInfo(day=day_et, kind=kind)

    def max_cash_buy(self, account: AccountRef, code: str, price: Decimal) -> Decimal | None:
        self._checked(account)
        if code not in TRADE_UNIVERSE:
            raise ContractViolation(f"{code} is outside the trade universe")
        if price <= 0:
            raise ValueError("the price must be positive")
        own = max(ZERO, self._own_cash_usd() - self.frozen_usd)
        return (own / price).quantize(D(1), rounding=ROUND_FLOOR)  # whole shares (F9)

    def orders_today(self, account: AccountRef) -> Sequence[BrokerOrder]:
        self._checked(account)
        today = self._today_et()
        return [order for day, order in self.orders if day == today]

    def orders_between(
        self, account: AccountRef, first_day: date, last_day: date
    ) -> Sequence[BrokerOrder]:
        self._checked(account)
        if first_day > last_day:
            raise ValueError("first_day is after last_day")
        return [order for day, order in self.orders if first_day <= day <= last_day]

    def order_fees(
        self, account: AccountRef, order_ids: Sequence[str]
    ) -> Mapping[str, FeeBreakdown]:
        self._checked(account)
        if not self.fees_ready:
            return {}
        return {oid: self.fees[oid] for oid in dict.fromkeys(order_ids) if oid in self.fees}

    def cash_flows(self, account: AccountRef, clearing_day: date) -> Sequence[CashFlow]:
        self._checked(account)
        return list(self.flows.get(clearing_day, []))

    # --- privileged ---------------------------------------------------------------------

    def _require_live_api(self, action: str) -> None:
        if not self.stage.may_place_orders:
            raise StageError(f"{action} needs stage LIVE_API; the stage is {self.stage.value}")
        if not self.armed:
            raise StageError(f"{action}: LIVE_API is not armed")

    def unlock(self) -> None:
        self._require_live_api("unlock")
        self._reachable()
        self.unlocked = True

    def lock(self) -> None:
        if not self.stage.may_place_orders:
            raise StageError(f"lock needs stage LIVE_API; the stage is {self.stage.value}")
        self.unlocked = False

    def place_market_buy(self, account: AccountRef, intent: OrderIntent) -> str:
        self._require_live_api("place_market_buy")
        if not self.unlocked:
            raise StageError("place_market_buy: trading is locked; unlock first")
        leg = revalidated_intent(intent)
        if leg.channel is not ExecChannel.API:
            raise ContractViolation(f"the intent is for the {leg.channel.value} channel, not API")
        if leg.target_notional_usd > self.max_cycle_usd:
            raise ContractViolation(f"{leg.code} exceeds the cycle cap {self.max_cycle_usd}")
        self._checked(account)
        if self.market != LIVE_MARKET_STATE:
            raise ContractViolation(f"{leg.code} is {self.market}: no order outside regular hours")
        ask = self.quotes_by_code[leg.code].ask
        limit = min(leg.target_notional_usd * (1 + MAX_ASK_MOVE), self.max_cycle_usd)
        if leg.ref_qty * ask > limit:
            raise ContractViolation(f"{leg.code} would cost more than {limit} at the ask {ask}")
        key = (leg.cycle_id, leg.code)
        if key in self._sent:
            raise ContractViolation(f"{leg.code} of cycle {leg.cycle_id} was already sent")
        self._sent.add(key)
        self._api_orders += 1
        if self.refuse_leg == self._api_orders:
            raise OrderRejected(
                self.refuse_message, fractional_related=is_fractional_refusal(self.refuse_message)
            )
        if self.lose_leg == self._api_orders:
            raise BrokerUnavailable(f"order state unknown for {leg.remark} (simulated)")
        if self.refuse_next_order is not None:
            message, self.refuse_next_order = self.refuse_next_order, None
            raise OrderRejected(message, fractional_related=is_fractional_refusal(message))
        if not self.api_orders_fill:
            return self._working(leg.code, leg.ref_qty, ask, amount=None, remark=leg.remark)
        return self._fill(leg.code, leg.ref_qty, ask, amount=None, remark=leg.remark)

    # --- simulation -----------------------------------------------------------------------

    def manual_buy(
        self,
        code: str,
        amount_usd: Decimal,
        *,
        fraction: Decimal = WHOLE,
        working: bool = False,
    ) -> str:
        """The owner places an order by amount in the app. `fraction` below 1 fills part;
        `working` leaves it placed but not filled yet."""
        ask = self.quotes_by_code[code].ask
        qty = trunc_qty(amount_usd * fraction, ask, 4)
        if working:
            return self._working(code, qty, ask, amount=amount_usd, remark="")
        return self._fill(code, qty, ask, amount=amount_usd, remark="")

    def rehearse_fill(self, cycle_id: str, intents: Sequence[OrderIntent]) -> bool:
        """DEV only (WP-09): fill approved manual intents once per cycle."""
        if self.stage is not Stage.DEV:
            raise StageError(f"rehearse_fill needs stage DEV; the stage is {self.stage.value}")
        if not intents or cycle_id in self._rehearsed_fills:
            return False
        self._rehearsed_fills.add(cycle_id)
        for intent in intents:
            self.manual_buy(intent.code, intent.target_notional_usd)
        return True

    def rehearse_sweep(self, cycle_id: str) -> bool:
        """DEV only (WP-09): settle a pending USD float once per cycle."""
        if self.stage is not Stage.DEV:
            raise StageError(f"rehearse_sweep needs stage DEV; the stage is {self.stage.value}")
        if cycle_id in self._rehearsed_sweeps:
            return False
        self._rehearsed_sweeps.add(cycle_id)
        if self.us_cash < 0:
            self.sweep()
        return True

    def _working(
        self, code: str, qty: Decimal, price: Decimal, *, amount: Decimal | None, remark: str
    ) -> str:
        """An order placed and not filled: no cash moves, no fees."""
        order_id = f"FAKE{self._next_id:08d}"
        self._next_id += 1
        when = self.now_utc().astimezone(NEW_YORK)
        text = when.strftime("%Y-%m-%d %H:%M:%S")
        self.orders.append(
            (
                when.date(),
                BrokerOrder(
                    order_id=order_id,
                    code=code,
                    side="BUY",
                    order_type="MARKET",
                    status="SUBMITTED",
                    qty=qty if amount is None else ZERO,
                    dealt_qty=ZERO,
                    dealt_avg_price=ZERO,
                    amount=amount,
                    currency="USD",
                    created_raw=text,
                    updated_raw=text,
                    remark=remark,
                    last_error="",
                ),
            )
        )
        return order_id

    def _fill(
        self, code: str, qty: Decimal, price: Decimal, *, amount: Decimal | None, remark: str
    ) -> str:
        if qty <= 0:
            raise ValueError("a fill needs a positive quantity")
        notional = qty * price
        estimate = estimate_order_fees(notional, qty, self.fx, FEE_MODEL_V1)
        platform = estimate.platform_usd + self.fee_extra_usd
        total = estimate.commission_usd + platform + estimate.settlement_usd + estimate.stamp_usd
        order_id = f"FAKE{self._next_id:08d}"
        self._next_id += 1
        before = self.us_cash
        self.us_cash = self.us_cash - ceil_cent(notional + total)
        if self.us_cash < 0:
            # The float: ringgit is held against the USD shortfall until the sweep.
            shortfall = -self.us_cash - max(ZERO, -before)
            self.my_locked += ceil_cent(shortfall * self.fx)
        holding = self.holdings.setdefault(code, FakeHolding(ZERO, price))
        new_qty = holding.qty + qty
        holding.average_cost = ((holding.qty * holding.average_cost + notional) / new_qty).quantize(
            D("0.001")
        )
        holding.qty = new_qty
        when = self.now_utc().astimezone(NEW_YORK)
        text = when.strftime("%Y-%m-%d %H:%M:%S")
        self.orders.append(
            (
                when.date(),
                BrokerOrder(
                    order_id=order_id,
                    code=code,
                    side="BUY",
                    order_type="MARKET",
                    status="FILLED_ALL",
                    qty=qty if amount is None else ZERO,
                    dealt_qty=qty,
                    dealt_avg_price=price,
                    amount=amount,
                    currency="USD",
                    created_raw=text,
                    updated_raw=text,
                    remark=remark,
                    last_error="",
                ),
            )
        )
        items = [
            FeeItem(name="Commission", amount=estimate.commission_usd),
            FeeItem(name="Platform Fees", amount=platform),
            FeeItem(name="Settlement Fees", amount=estimate.settlement_usd),
            FeeItem(name="Stamp Duty", amount=estimate.stamp_usd),
        ]
        self.fees[order_id] = FeeBreakdown(
            order_id=order_id, total=total, items=tuple(i for i in items if i.amount)
        )
        self._flow(when.date(), "USD", "Securities Buy", -ceil_cent(notional + total), code)
        return order_id

    def sweep(self, rate: Decimal | None = None) -> Decimal:
        """The settlement sweep: ringgit buys back the negative USD. Returns the ringgit spent."""
        if self.us_cash >= 0:
            self.my_locked = ZERO
            return ZERO
        used_rate = self.fx if rate is None else rate
        usd = -self.us_cash
        myr = ceil_cent(usd * used_rate)
        self.my_cash -= myr
        self.us_cash = ZERO
        self.my_locked = ZERO
        day = self._today_et()
        self._flow(day, "MYR", "Auto Currency Exchange", -myr, "MYR -> USD")
        self._flow(day, "USD", "Auto Currency Exchange", usd, "MYR -> USD")
        return myr

    def deposit_myr(self, amount: Decimal) -> None:
        self.my_cash += amount
        self._flow(self._today_et(), "MYR", "Bank Transfer Deposits", amount, "")

    def _flow(self, day: date, currency: str, kind: str, amount: Decimal, remark: str) -> None:
        self.flows.setdefault(day, []).append(
            CashFlow(
                clearing_date=day,
                settlement_date=day,
                currency=currency,
                kind=kind,
                direction="IN" if amount >= 0 else "OUT",
                amount=amount,
                remark=remark,
            )
        )
