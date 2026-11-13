"""The broker port: everything Mammon asks of the brokerage account.

`OpenDGateway` (phase 3) implements it against the real account and `FakeBroker` against
a simulated one. Workflows depend on this file only, never on the SDK (plan 6.3).

FROZEN after phase 1 (AGENTS.md section 6). Propose a change to the owner before editing.

Differences from the sketch in plan 6.3, each from a phase 0 finding:

- `orders_today` and `orders_between` replace `orders_since(since_utc)`. The SDK gives
  order times as text with no time zone and the probe could not determine the zone (F7),
  so a filter by instant would be a guess. Callers compare order ids instead.
- `TradingDayInfo` can say UNKNOWN. The broker's calendar is not published past the end
  of the year (probe P6), and "no data" must not be read as "closed".

The methods are blocking. Call them through `asyncio.to_thread` from the event loop.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Final, Literal, Protocol, runtime_checkable

from pydantic import Field

from mammon.domain.contracts import Contract, OrderIntent, UtcDatetime

# ---------------------------------------------------------------------------
# What the broker returns. Field names follow the SDK so the two are easy to compare.
# ---------------------------------------------------------------------------


class BrokerHealth(Contract):
    """Whether OpenD can be used right now. `health()` reports trouble here; it does not raise."""

    reachable: bool
    quote_logged_in: bool
    trade_logged_in: bool
    program_status: str  # the SDK's program_status_type, e.g. READY
    opend_version: str
    server_time_utc: UtcDatetime | None  # the broker's clock, for gate G3
    us_market_state: str | None  # e.g. AFTERNOON during regular hours

    @property
    def usable(self) -> bool:
        return self.reachable and self.quote_logged_in and self.trade_logged_in


class AccountRef(Contract):
    """The trading account, resolved from the card suffix."""

    acc_id: int = Field(gt=0, repr=False)  # never printed in logs or tracebacks
    trd_env: Literal["REAL", "SIMULATE"]
    acc_type: str  # MARGIN or CASH; the real account is MARGIN (probe P2)
    security_firm: str  # FUTUMY for Moomoo Malaysia
    card_suffix: str = Field(pattern=r"^[0-9]{4}$")
    markets: tuple[str, ...]  # the SDK's trdmarket_auth


class RawCashState(Contract):
    """The fund fields the cash formula reads (spec 2.1), exactly as the broker reports them.

    The gateway raises `SchemaDrift` when one of them is missing, so every field here is
    a finite number. Per-currency fields are in their own currency, not converted.
    """

    captured_at_utc: UtcDatetime
    power_usd: Decimal  # includes borrowing at about 50% margin; never trusted alone
    total_assets_usd: Decimal  # with total_assets_myr this gives the broker's exchange rate
    total_assets_myr: Decimal
    net_cash_usd: Decimal  # the SDK's `cash` in USD; negative when the account owes money
    us_cash: Decimal
    my_cash: Decimal
    my_avl_withdrawal_cash: Decimal
    myr_net_cash_power: Decimal
    frozen_cash_usd: Decimal
    interest_charged_amount_usd: Decimal  # debit balance that accrues interest (finding F2)


class RawPosition(Contract):
    """One holding as the broker reports it. Any ticker can appear here; this is read-only."""

    code: str
    qty: Decimal
    can_sell_qty: Decimal
    average_cost: Decimal | None  # the figure the app shows as average cost
    diluted_cost: Decimal | None
    nominal_price: Decimal
    market_val: Decimal
    currency: str
    position_side: str


class Quote(Contract):
    """A market snapshot for one ticker.

    The gateway converts the SDK's zone-less `update_time` to UTC. For US tickers that
    text is US Eastern time (API documentation; consistent with probe P5).
    """

    code: str
    bid: Decimal
    ask: Decimal
    last: Decimal
    prev_close: Decimal
    quoted_at_utc: UtcDatetime
    sec_status: str  # NORMAL when the security trades normally


class TradingDayKind(StrEnum):
    """The broker's view of one date (the SDK's trade_date_type, plus two more)."""

    WHOLE = "WHOLE"  # a full session
    MORNING = "MORNING"  # early close: 13:00 New York time
    AFTERNOON = "AFTERNOON"  # opens late
    CLOSED = "CLOSED"  # no session
    UNKNOWN = "UNKNOWN"  # the broker has not published this date yet


class TradingDayInfo(Contract):
    day: date
    kind: TradingDayKind


class BrokerOrder(Contract):
    """An order as the broker reports it, whoever placed it and however.

    `created_raw` and `updated_raw` are the SDK's own text with no time zone (finding F7).
    Do not parse them to decide which cycle an order belongs to; compare order ids.
    """

    order_id: str = Field(min_length=1)
    code: str
    side: str  # the broker's word
    order_type: str
    status: str
    qty: Decimal  # whole shares for app orders placed by amount (probe P8)
    dealt_qty: Decimal  # carries four decimals for fractional fills
    dealt_avg_price: Decimal
    amount: Decimal | None  # the dollar amount of an order placed by amount
    currency: str
    created_raw: str
    updated_raw: str
    remark: str
    last_error: str

    @property
    def executed_notional(self) -> Decimal:
        """Dollars actually spent: filled quantity times average fill price."""
        return self.dealt_qty * self.dealt_avg_price


class FeeItem(Contract):
    name: str  # e.g. Platform Fees, Stamp Duty, Commission
    amount: Decimal


class FeeBreakdown(Contract):
    """What the broker charged for one order (the SDK's order_fee_query)."""

    order_id: str = Field(min_length=1)
    total: Decimal
    items: tuple[FeeItem, ...]


class CashFlow(Contract):
    """One cash movement on a clearing date: a deposit, a currency exchange, a purchase."""

    clearing_date: date
    settlement_date: date | None
    currency: str
    kind: str  # the SDK's cashflow_type, e.g. Auto Currency Exchange
    direction: str  # IN or OUT
    amount: Decimal  # positive in, negative out
    remark: str


# ---------------------------------------------------------------------------
# The port
# ---------------------------------------------------------------------------


@runtime_checkable
class BrokerPort(Protocol):
    """Read methods work at every stage. The last three need stage LIVE_API.

    There is no method that sells, cancels, modifies or converts currency, and none may
    be added (invariant I1). The only way to create an order is `place_market_buy`, which
    takes an `OrderIntent`, and an intent can only be a market buy of one of three ETFs.
    """

    def health(self) -> BrokerHealth:
        """Never raises for an unreachable or logged-out OpenD; reports it instead."""
        ...

    def resolve_account(self, suffix: str) -> AccountRef:
        """The real account whose card number ends with `suffix`. Raises AccountMismatch."""
        ...

    def cash_state(self, account: AccountRef) -> RawCashState:
        """Fresh fund fields. Raises SchemaDrift when a field is missing."""
        ...

    def positions(self, account: AccountRef) -> Sequence[RawPosition]: ...

    def quotes(self, codes: Sequence[str]) -> Mapping[str, Quote]:
        """Quotes for the codes that have one.

        A code the account has no quote right for (the Malaysian watchlist) is left out
        instead of failing the call. Raises QuotesUnavailable when none can be read.
        """
        ...

    def market_state(self, codes: Sequence[str]) -> Mapping[str, str]:
        """The live session state per code. AFTERNOON means US regular hours."""
        ...

    def trading_day(self, day_et: date) -> TradingDayInfo:
        """The broker's view of a New York calendar date."""
        ...

    def max_cash_buy(self, account: AccountRef, code: str, price: Decimal) -> Decimal | None:
        """Shares the broker says cash alone can buy. Whole shares only, so advisory (F9)."""
        ...

    def orders_today(self, account: AccountRef) -> Sequence[BrokerOrder]:
        """The broker's current-day order list, fresh from the server."""
        ...

    def orders_between(
        self, account: AccountRef, first_day: date, last_day: date
    ) -> Sequence[BrokerOrder]:
        """Past orders created from `first_day` to `last_day`, both included."""
        ...

    def order_fees(
        self, account: AccountRef, order_ids: Sequence[str]
    ) -> Mapping[str, FeeBreakdown]:
        """Fees per order id. An order whose fees are not ready yet is left out."""
        ...

    def cash_flows(self, account: AccountRef, clearing_day: date) -> Sequence[CashFlow]: ...

    # --- privileged: stage LIVE_API only; each raises StageError before any SDK call ---

    def unlock(self) -> None:
        """Unlock trading with the configured password hash."""
        ...

    def lock(self) -> None:
        """Lock trading again. Always called in a `finally` after `unlock`."""
        ...

    def place_market_buy(self, account: AccountRef, intent: OrderIntent) -> str:
        """Submit one market buy for the regular session and return the broker's order id.

        Raises OrderRejected when the broker refuses it. Never retries.
        """
        ...


# The whole surface, spelled out so a test can prove nothing was added quietly.
BROKER_READ_METHODS: Final[frozenset[str]] = frozenset(
    {
        "health",
        "resolve_account",
        "cash_state",
        "positions",
        "quotes",
        "market_state",
        "trading_day",
        "max_cash_buy",
        "orders_today",
        "orders_between",
        "order_fees",
        "cash_flows",
    }
)
BROKER_PRIVILEGED_METHODS: Final[frozenset[str]] = frozenset({"unlock", "lock", "place_market_buy"})
