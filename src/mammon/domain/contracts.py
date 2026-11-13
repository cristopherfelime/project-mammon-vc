"""Data contracts: the frozen shapes the rest of Mammon exchanges.

Source: spec section 3.2 (AGENTS/FABLE_PROMPT.md) plus the plan's amendments
(AGENTS/FABLE_PLANS.md section 5). This module is pure: no I/O, no clock, no network.

FROZEN after phase 1 (AGENTS.md section 6). Propose a change to the owner before editing.

Where this differs from the spec's code, and why:

1. Numbers are `Decimal`, never `float` (AGENTS.md section 6, plan 6.5 and 6.11). Every
   model is strict, so a float or a string passed where a number belongs is rejected
   instead of converted. NaN and infinity are rejected too.
2. Times are timezone-aware UTC (plan 6.5). The spec's `audited_at_myt` is `audited_at_utc`.
3. `BotState` gains `AWAITING_MANUAL_FILL`. `InterrogationReport` and `ProposedOrderLeg`
   gain the fields of amendment A15.
4. The snapshot carries the inputs of the added gates G3, G8 and G10 (amendment A11), so a
   decision can be replayed from the ledger alone.
5. Limits that must hold whatever the caller does (amendment A9) are validators here: buy
   only, three tickers, at most three legs, a hard ceiling per cycle.
6. `T1SweepAuditRecord` gains `observation`, because plan 6.15 distinguishes "not swept
   yet" from "swept with a shortfall" and the spec's single boolean cannot.

Probe finding F2: `interest_charged_amount` is the broker's debit balance that accrues
interest (protobuf field `debtCash`). It is not interest already charged. The contracts
only carry the number; what it means for a cycle is decided in `domain/gates.py`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Final, Literal, Self, get_args

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

# ---------------------------------------------------------------------------
# Strategy constants (spec 1.2). Changing any of these is a contract change.
# ---------------------------------------------------------------------------

AllowedTradeTicker = Literal["US.IVV", "US.CIBR", "US.ARTY"]

# The only tickers an order may ever name, in the order used everywhere (cards, JSON).
TRADE_UNIVERSE: Final[tuple[AllowedTradeTicker, ...]] = get_args(AllowedTradeTicker)

# Read-only telemetry. These never reach order routing (invariant I2).
WATCHLIST_ONLY: Final[tuple[str, ...]] = ("US.QTUM", "US.NVDA", "MY.1155", "MY.6742")

TARGET_WEIGHTS: Final[Mapping[AllowedTradeTicker, Decimal]] = MappingProxyType(
    {
        "US.IVV": Decimal("0.60"),
        "US.CIBR": Decimal("0.20"),
        "US.ARTY": Decimal("0.20"),
    }
)

# The one account this build serves: the universal account whose card number ends 5157.
ACCOUNT_SUFFIX: Final = "5157"

# ---------------------------------------------------------------------------
# Hard limits. Settings may be stricter than these, never looser.
# ---------------------------------------------------------------------------

MAX_LEGS: Final = 3
MIN_ORDER_USD: Final = Decimal("5.00")  # Moomoo's minimum for a fractional buy
SMALLEST_SHARE_QTY: Final = Decimal("0.0001")
HARD_CYCLE_CEILING_USD: Final = Decimal("1000")  # no report or intent above this can exist
SAFETY_BUFFER_MIN_USD: Final = Decimal("4.00")
SAFETY_BUFFER_MAX_USD: Final = Decimal("4.65")
SAFETY_BUFFER_DEFAULT_USD: Final = Decimal("4.50")
MAX_FRICTION_CEILING: Final = Decimal("0.025")  # fees divided by amount deployed
FX_RATE_MIN: Final = Decimal("2.5")  # USDMYR sanity band (spec 3.2)
FX_RATE_MAX: Final = Decimal("7.0")
API_REMARK_PREFIX: Final = "MAMMON_"
MAX_REMARK_BYTES: Final = 64  # broker limit for an order remark, in UTF-8 bytes


class ContractViolation(ValueError):
    """Two valid contract objects contradict each other, or a rule across them is broken."""


def hash_approval_token(token: str) -> str:
    """SHA-256 of an approval token. The ledger stores this hash, never the token itself."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Field types
# ---------------------------------------------------------------------------


def _require_utc(value: datetime) -> datetime:
    # utcoffset() is None for a naive time, so naive times fail this test as well.
    if value.utcoffset() != timedelta(0):
        raise ValueError("must be a timezone-aware UTC time")
    return value.astimezone(UTC)  # one representation, whatever zone object was used


def _decimal_places(limit: int) -> AfterValidator:
    """Reject a decimal with more than `limit` places, and write the rest one way.

    40.16, 40.160 and 4.016E+1 are equal numbers but different texts, and hashes are
    taken over text. Every accepted value is therefore stored with exactly `limit` places.
    """
    quantum = Decimal(1).scaleb(-limit)

    def check(value: Decimal) -> Decimal:
        try:
            fits = value == value.quantize(quantum)
        except InvalidOperation:  # too many digits to quantise at all
            fits = False
        if not fits:
            raise ValueError(f"must have at most {limit} decimal places")
        return value.quantize(quantum)

    return AfterValidator(check)


UtcDatetime = Annotated[datetime, AfterValidator(_require_utc)]
Cents = Annotated[Decimal, _decimal_places(2)]  # a USD amount this code produced
ShareQty = Annotated[Decimal, _decimal_places(4)]  # the app's finest share precision
CycleId = Annotated[str, Field(pattern=r"^[0-9]{8}-[0-9a-f]{4}$")]  # 20261203-7c1e (plan 6.5)
ReasonCode = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{1,47}$")]  # a code, not prose
Sha256Hex = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Contract(BaseModel):
    """Base of every contract: unknown fields rejected, immutable, no silent conversion."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        # A contract nested in another is validated again, so an object made with
        # model_copy or model_construct cannot ride inside a valid parent.
        revalidate_instances="always",
        # A failed validation must not print account figures or tokens into a log.
        hide_input_in_errors=True,
    )

    def canonical_json(self) -> str:
        """The one JSON text for this object.

        Fields appear in declaration order, decimals exactly as written, times in UTC
        ending in Z. Hashes are taken over this text.
        """
        return self.model_dump_json()

    def revalidated(self, **changes: object) -> Self:
        """A copy with `changes` applied and every validator run again.

        Use this instead of `model_copy(update=...)`, which skips validation and would
        let an invalid object exist.
        """
        data: dict[str, object] = {name: getattr(self, name) for name in type(self).model_fields}
        unknown = sorted(set(changes) - set(data))
        if unknown:
            raise ContractViolation(f"{type(self).__name__} has no field named {unknown}")
        data.update(changes)
        return type(self).model_validate(data)


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class Stage(StrEnum):
    """The stage ladder (amendment A4, plan 6.2). One setting decides what the bot may do."""

    DEV = "DEV"  # fake broker only
    SHADOW = "SHADOW"  # real account, read-only, briefs without buttons
    LIVE_MANUAL = "LIVE_MANUAL"  # real account, read-only; the owner places the orders
    LIVE_API = "LIVE_API"  # the bot places orders after approval

    @property
    def rank(self) -> int:
        return _STAGE_ORDER.index(self)

    @property
    def reads_real_account(self) -> bool:
        return self is not Stage.DEV

    @property
    def posts_actionable_cards(self) -> bool:
        """True where a brief carries Approve and Abort buttons."""
        return self in (Stage.LIVE_MANUAL, Stage.LIVE_API)

    @property
    def may_place_orders(self) -> bool:
        """True only at LIVE_API. Everywhere else the trade password must be absent."""
        return self is Stage.LIVE_API


_STAGE_ORDER: Final = (Stage.DEV, Stage.SHADOW, Stage.LIVE_MANUAL, Stage.LIVE_API)


class ExecChannel(StrEnum):
    """How approved legs become orders (amendment A2)."""

    MANUAL_CARD = "MANUAL_CARD"  # the owner places them in the Moomoo app from a card
    API = "API"  # the bot places them through OpenD (phase 8 only)


class CardEntryMode(StrEnum):
    """What the order card asks the owner to type into the app (amendment A13)."""

    AMOUNT = "AMOUNT"  # a dollar amount per ETF; the app works out the quantity
    QTY = "QTY"  # a share quantity per ETF


class BotState(StrEnum):
    """States of a cycle (spec 3.1, plan 6.6)."""

    IDLE = "IDLE"
    REVIEWING = "REVIEWING"
    INTERROGATING = "INTERROGATING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    EXECUTING = "EXECUTING"
    AWAITING_MANUAL_FILL = "AWAITING_MANUAL_FILL"  # added by A15
    AWAITING_T1_FX_SWEEP = "AWAITING_T1_FX_SWEEP"
    RECONCILED = "RECONCILED"
    HALTED_RISK_GUARD = "HALTED_RISK_GUARD"
    HALTED_API_LIMITATION = "HALTED_API_LIMITATION"


# A cycle counts as approved once it enters one of these (plan 6.5).
APPROVED_STATES: Final = frozenset({BotState.AWAITING_MANUAL_FILL, BotState.EXECUTING})


class OutcomeClass(StrEnum):
    """How a cycle that does not proceed is treated (amendment A5, plan 6.16)."""

    SKIP = "SKIP"  # nothing to do today; one log line
    WAIT = "WAIT"  # clears by itself; one alert the first time
    HALT = "HALT"  # needs the owner's eyes and `/mammon resume`


class T1Observation(StrEnum):
    """What one settlement check saw (plan 6.15). Provisional until a real sweep is seen."""

    CLEAN = "CLEAN"  # balances are clear
    PENDING = "PENDING"  # the sweep has not run yet
    SHORTFALL = "SHORTFALL"  # ringgit could not cover the purchase; a top-up is needed
    OVERDUE = "OVERDUE"  # still not clear well past the expected date


# ---------------------------------------------------------------------------
# Review: what the account and the market looked like
# ---------------------------------------------------------------------------


class PositionSnapshot(Contract):
    """One ETF of the trade universe at review time: the holding and its quote."""

    code: AllowedTradeTicker
    qty: Decimal = Field(ge=0)
    cost_price: Decimal = Field(ge=0)  # the broker's average cost per share; display only
    ask_price: Decimal = Field(gt=0)
    bid_price: Decimal = Field(ge=0)  # a missing or crossed bid is for gate G8 to judge
    market_val_usd: Decimal = Field(ge=0)  # qty times ask, as in spec 2.4
    current_weight: Decimal = Field(ge=0, le=1)
    target_weight: Decimal = Field(gt=0, lt=1)
    # Inputs of gate G8 (quote sanity) and of the live-session part of G3.
    prev_close_price: Decimal = Field(ge=0)
    quoted_at_utc: UtcDatetime
    market_state: str = Field(min_length=1)  # the broker's word, e.g. AFTERNOON

    @model_validator(mode="after")
    def _target_is_the_strategy(self) -> Self:
        expected = TARGET_WEIGHTS[self.code]
        if self.target_weight != expected:
            raise ValueError(
                f"target weight for {self.code} is {expected}, not {self.target_weight}"
            )
        return self

    @property
    def spread_bps(self) -> Decimal:
        """Gap between ask and bid in basis points of the ask. Negative if the quote is crossed."""
        return (self.ask_price - self.bid_price) / self.ask_price * Decimal(10000)


class AccountReviewSnapshot(Contract):
    """Stage 1 output: everything the cash formula (spec 2.1) and the gates read."""

    cycle_id: CycleId
    captured_at_utc: UtcDatetime
    trd_env: Literal["REAL", "SIMULATE"]
    acc_id: int = Field(gt=0, repr=False)  # never printed in logs or tracebacks
    uni_card_suffix: Literal["5157"]
    broker_power_usd: Decimal  # includes borrowing; never trusted alone
    us_cash: Decimal  # negative while a purchase waits for the sweep
    my_cash: Decimal  # negative after a sweep that left a shortfall
    my_avl_withdrawal_cash: Decimal
    myr_net_cash_power: Decimal
    frozen_cash_usd: Decimal = Field(ge=0)
    interest_charged_amount: Decimal = Field(ge=0)  # debit balance, see F2 in the module text
    implied_usdmyr_fx: Decimal = Field(gt=FX_RATE_MIN, lt=FX_RATE_MAX)
    unleveraged_gross_cash_usd: Cents = Field(ge=0)
    safety_buffer_usd: Decimal = Field(
        default=SAFETY_BUFFER_DEFAULT_USD, ge=SAFETY_BUFFER_MIN_USD, le=SAFETY_BUFFER_MAX_USD
    )
    net_deployable_usd: Cents = Field(ge=0)
    positions: tuple[PositionSnapshot, ...]
    us_market_rth_open: bool
    # Where the exchange rate came from, and the cross-check of gate G10.
    total_assets_usd: Decimal
    total_assets_myr: Decimal
    fx_source: Literal["IMPLIED", "BNM_FALLBACK"]
    bnm_usdmyr_fx: Decimal | None = Field(default=None, gt=0)
    # This machine's clock minus the broker's server time, for gate G3.
    clock_skew_seconds: Decimal

    @model_validator(mode="after")
    def _cash_math_holds(self) -> Self:
        expected = max(Decimal(0), self.unleveraged_gross_cash_usd - self.safety_buffer_usd)
        if self.net_deployable_usd != expected:
            raise ValueError(
                f"net_deployable_usd is {self.net_deployable_usd} "
                f"but gross minus buffer is {expected}"
            )
        return self

    @model_validator(mode="after")
    def _one_position_per_etf(self) -> Self:
        codes = tuple(position.code for position in self.positions)
        if codes != TRADE_UNIVERSE:
            raise ValueError(
                f"positions must be exactly {TRADE_UNIVERSE} in that order, got {codes}"
            )
        return self

    @model_validator(mode="after")
    def _fallback_rate_names_its_source(self) -> Self:
        if self.fx_source == "BNM_FALLBACK" and self.bnm_usdmyr_fx is None:
            raise ValueError("fx_source is BNM_FALLBACK but bnm_usdmyr_fx is missing")
        return self

    @model_validator(mode="after")
    def _gross_cash_is_unleveraged(self) -> Self:
        # Spec 2.1, recomputed here from the raw fields. The stated figure may be lower
        # (it is rounded down to the cent) but never higher, whatever `power` says.
        tradable_ringgit = max(Decimal(0), min(self.my_cash, self.myr_net_cash_power))
        own_cash = (
            max(Decimal(0), self.us_cash)
            + tradable_ringgit / self.implied_usdmyr_fx
            - self.frozen_cash_usd
        )
        ceiling = max(Decimal(0), min(self.broker_power_usd, own_cash))
        if self.unleveraged_gross_cash_usd > ceiling:
            raise ValueError(
                f"unleveraged_gross_cash_usd is {self.unleveraged_gross_cash_usd} but the cash "
                f"fields allow at most {ceiling}"
            )
        return self

    def position(self, code: AllowedTradeTicker) -> PositionSnapshot:
        return self.positions[TRADE_UNIVERSE.index(code)]


# ---------------------------------------------------------------------------
# Interrogation: the plan and the gates
# ---------------------------------------------------------------------------

RoutingMode = Literal[
    "NO_ACTION",
    "NO_ACTION_FRICTION_HOLD",  # added by A15: cash too small to buy within the friction cap
    "MICRO_CASH_IVV_100",
    "DYNAMIC_L2_REBALANCE",
]
BudgetLimit = Literal["NET_CASH", "CYCLE_CAP", "RESERVE"]


def _quantity_problem(target: Decimal, qty: Decimal, ask: Decimal, decimals: int) -> str | None:
    """Why a share quantity does not belong to a dollar target, or None when it does.

    The broker fills by quantity, so the quantity decides what is spent, not the dollar
    figure beside it. It must be the target divided by the ask, rounded down to the
    channel's precision: never more than the target, and less by under one step.
    """
    step = Decimal(1).scaleb(-decimals)
    if qty != qty.quantize(step):
        return f"quantity {qty} has more than {decimals} decimal places"
    cost = qty * ask
    if cost > target:
        return f"quantity {qty} at {ask} costs {cost}, more than the target {target}"
    if target - cost >= step * ask:
        return f"quantity {qty} at {ask} costs {cost}, too far below the target {target}"
    return None


class ProposedOrderLeg(Contract):
    """One planned purchase. The literal fields make any other kind of order unrepresentable."""

    code: AllowedTradeTicker
    side: Literal["BUY"] = "BUY"
    order_type: Literal["MARKET"] = "MARKET"
    session: Literal["RTH"] = "RTH"
    time_in_force: Literal["DAY"] = "DAY"
    target_notional_usd: Cents = Field(ge=MIN_ORDER_USD, le=HARD_CYCLE_CEILING_USD)
    ref_ask_price: Decimal = Field(gt=0)
    qty_fractional: ShareQty = Field(ge=SMALLEST_SHARE_QTY)
    qty_decimals: Literal[3, 4]  # precision of the channel this leg was planned for (A15)
    est_notional_post_trunc_usd: Decimal = Field(ge=MIN_ORDER_USD)
    est_platform_fee_usd: Decimal = Field(ge=0, le=Decimal("2.00"))  # platform fee plus commission
    est_stamp_duty_usd: Decimal = Field(gt=0)
    est_settlement_fee_usd: Decimal = Field(ge=0)  # settlement plus CAT

    @model_validator(mode="after")
    def _quantity_belongs_to_the_amount(self) -> Self:
        problem = _quantity_problem(
            self.target_notional_usd, self.qty_fractional, self.ref_ask_price, self.qty_decimals
        )
        if problem is not None:
            raise ValueError(problem)
        if self.est_notional_post_trunc_usd != self.qty_fractional * self.ref_ask_price:
            raise ValueError(
                "est_notional_post_trunc_usd must equal qty_fractional x ref_ask_price"
            )
        return self

    @property
    def est_total_fee_usd(self) -> Decimal:
        return self.est_platform_fee_usd + self.est_stamp_duty_usd + self.est_settlement_fee_usd


# Gate ids (plan 6.7) and the report field that records each. G1 to G6 are the spec's.
GATE_FIELDS: Final[tuple[tuple[str, str], ...]] = (
    ("G1", "t1_float_clear"),
    ("G2", "zero_leverage_verified"),
    ("G3", "rth_microstructure_clear"),
    ("G4", "all_orders_above_5usd"),
    ("G5", "friction_cap_clear"),
    ("G6", "universe_clear"),
    ("G7", "caps_clear"),
    ("G8", "quote_sanity_clear"),
    ("G9", "reserve_clear"),
    ("G10", "fx_sanity_clear"),
)


class InterrogationReport(Contract):
    """Stage 2 output: the proposed legs and the result of every gate."""

    cycle_id: CycleId
    routing_mode: RoutingMode
    exec_channel: ExecChannel
    # The amount handed to the optimizer, and which limit set it (plan 6.9).
    deploy_budget_usd: Cents = Field(ge=0, le=HARD_CYCLE_CEILING_USD)
    budget_limited_by: BudgetLimit
    # Deadlines from the real session (amendment A7).
    approve_by_utc: UtcDatetime
    execute_by_utc: UtcDatetime
    t1_float_clear: bool
    zero_leverage_verified: bool
    rth_microstructure_clear: bool
    all_orders_above_5usd: bool
    friction_ratio_pct: Decimal = Field(ge=0)  # shown on the brief; the gate itself is G5
    friction_cap_clear: bool
    universe_clear: bool
    caps_clear: bool
    quote_sanity_clear: bool
    reserve_clear: bool
    fx_sanity_clear: bool
    pre_trade_l2_drift: Decimal = Field(ge=0)
    post_trade_l2_drift: Decimal = Field(ge=0)
    orders: tuple[ProposedOrderLeg, ...]
    passed_all_gates: bool
    halt_reason: ReasonCode | None = None  # why this report is not actionable
    approval_token_hash: Sha256Hex | None = None  # set once the brief is posted

    @model_validator(mode="after")
    def _verdict_matches_the_gates(self) -> Self:
        if self.passed_all_gates != all(passed for _, passed in self.gate_results):
            raise ValueError("passed_all_gates does not match the individual gate results")
        return self

    @model_validator(mode="after")
    def _legs_match_the_routing(self) -> Self:
        codes = [leg.code for leg in self.orders]
        if len(codes) > MAX_LEGS:
            raise ValueError(f"at most {MAX_LEGS} legs, got {len(codes)}")
        if len(set(codes)) != len(codes):
            raise ValueError(f"each ETF may appear once, got {codes}")
        if codes != [code for code in TRADE_UNIVERSE if code in codes]:
            raise ValueError(f"legs must follow the order {TRADE_UNIVERSE}, got {codes}")
        if self.routing_mode in ("NO_ACTION", "NO_ACTION_FRICTION_HOLD"):
            if codes:
                raise ValueError(f"{self.routing_mode} cannot carry orders")
        elif self.routing_mode == "MICRO_CASH_IVV_100":
            if codes != ["US.IVV"]:
                raise ValueError(f"MICRO_CASH_IVV_100 needs exactly one US.IVV leg, got {codes}")
        elif not codes:
            raise ValueError("DYNAMIC_L2_REBALANCE needs at least one leg")
        return self

    @model_validator(mode="after")
    def _legs_spend_exactly_the_budget(self) -> Self:
        if self.orders and self.total_notional_usd != self.deploy_budget_usd:
            raise ValueError(
                f"legs sum to {self.total_notional_usd} "
                f"but deploy_budget_usd is {self.deploy_budget_usd}"
            )
        return self

    @model_validator(mode="after")
    def _friction_verdict_respects_the_ceiling(self) -> Self:
        # Gate G5 is decided in domain/gates.py against the configured cap. This is the
        # backstop: no report may call friction clear above the hard 2.5% ceiling.
        limit = MAX_FRICTION_CEILING * self.total_notional_usd
        if self.friction_cap_clear and self.total_est_fee_usd > limit:
            raise ValueError(
                f"friction_cap_clear is true but estimated fees {self.total_est_fee_usd} "
                f"exceed {MAX_FRICTION_CEILING} of {self.total_notional_usd}"
            )
        return self

    @model_validator(mode="after")
    def _deadlines_are_ordered(self) -> Self:
        if self.approve_by_utc >= self.execute_by_utc:
            raise ValueError("approve_by_utc must be earlier than execute_by_utc")
        return self

    @model_validator(mode="after")
    def _reason_exactly_when_not_actionable(self) -> Self:
        if self.is_actionable and self.halt_reason is not None:
            raise ValueError("an actionable report cannot carry a halt_reason")
        if not self.is_actionable and self.halt_reason is None:
            raise ValueError("a report that is not actionable must say why in halt_reason")
        if self.approval_token_hash is not None and not self.is_actionable:
            raise ValueError("only an actionable report can carry an approval token")
        return self

    @property
    def gate_results(self) -> tuple[tuple[str, bool], ...]:
        """Each gate id with its result, G1 first."""
        return tuple((gate, bool(getattr(self, field))) for gate, field in GATE_FIELDS)

    @property
    def is_actionable(self) -> bool:
        """True when every gate passed and there is something to buy."""
        return self.passed_all_gates and len(self.orders) > 0

    @property
    def total_notional_usd(self) -> Decimal:
        return sum((leg.target_notional_usd for leg in self.orders), start=Decimal(0))

    @property
    def total_est_fee_usd(self) -> Decimal:
        return sum((leg.est_total_fee_usd for leg in self.orders), start=Decimal(0))

    def brief_hash(self) -> str:
        """SHA-256 of the canonical JSON without `approval_token_hash`.

        The approval token is created after the brief exists, so it cannot be part of
        what it approves. Everything else is: change one cent and the hash changes.
        """
        text = self.model_dump_json(exclude={"approval_token_hash"})
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def with_approval_token_hash(self, token_hash: str) -> Self:
        return self.revalidated(approval_token_hash=token_hash)


# ---------------------------------------------------------------------------
# Execution: one immutable intent per approved leg
# ---------------------------------------------------------------------------


class OrderIntent(Contract):
    """The plan for one leg, written to the ledger before any side effect (amendment A14).

    It names the brief it came from, so the ledger can refuse an intent whose brief was
    never approved (invariant I5). It is immutable; progress is tracked beside it.
    """

    cycle_id: CycleId
    leg_no: int = Field(ge=1, le=MAX_LEGS)
    code: AllowedTradeTicker
    side: Literal["BUY"] = "BUY"
    order_type: Literal["MARKET"] = "MARKET"
    session: Literal["RTH"] = "RTH"
    time_in_force: Literal["DAY"] = "DAY"
    channel: ExecChannel  # the channel planned at approval
    target_notional_usd: Cents = Field(ge=MIN_ORDER_USD, le=HARD_CYCLE_CEILING_USD)
    ref_qty: ShareQty = Field(ge=SMALLEST_SHARE_QTY)
    qty_decimals: Literal[3, 4]
    ref_ask_price: Decimal = Field(gt=0)
    brief_hash: Sha256Hex

    @model_validator(mode="after")
    def _quantity_belongs_to_the_amount(self) -> Self:
        problem = _quantity_problem(
            self.target_notional_usd, self.ref_qty, self.ref_ask_price, self.qty_decimals
        )
        if problem is not None:
            raise ValueError(problem)
        return self

    @property
    def remark(self) -> str:
        """The tag an API order carries, e.g. MAMMON_20261203-7c1e_IVV (plan 6.5)."""
        ticker = self.code.split(".", 1)[1]
        text = f"{API_REMARK_PREFIX}{self.cycle_id}_{ticker}"
        if len(text.encode("utf-8")) > MAX_REMARK_BYTES:  # cannot happen with the patterns above
            raise ContractViolation(f"remark {text!r} is longer than {MAX_REMARK_BYTES} bytes")
        return text


def intents_from_report(report: InterrogationReport) -> tuple[OrderIntent, ...]:
    """One intent per leg of an actionable report, in leg order.

    Refuses a report that did not pass every gate: no intent without passed gates.
    """
    if not report.is_actionable:
        raise ContractViolation(
            f"cycle {report.cycle_id}: no intent can be made from a report that is not actionable"
        )
    brief_hash = report.brief_hash()
    return tuple(
        OrderIntent(
            cycle_id=report.cycle_id,
            leg_no=number,
            code=leg.code,
            channel=report.exec_channel,
            target_notional_usd=leg.target_notional_usd,
            ref_qty=leg.qty_fractional,
            qty_decimals=leg.qty_decimals,
            ref_ask_price=leg.ref_ask_price,
            brief_hash=brief_hash,
        )
        for number, leg in enumerate(report.orders, start=1)
    )


def verify_plan_within_cash(snapshot: AccountReviewSnapshot, report: InterrogationReport) -> None:
    """Raise unless the report spends no more than the snapshot's own cash allows.

    This is the data-level form of invariants I4 and the zero-leverage rule: whatever the
    broker's `power` says, the plan must fit inside unleveraged cash.
    """
    if report.cycle_id != snapshot.cycle_id:
        raise ContractViolation(
            f"report is for cycle {report.cycle_id} but the snapshot is for {snapshot.cycle_id}"
        )
    if report.deploy_budget_usd > snapshot.net_deployable_usd:
        raise ContractViolation(
            f"deploy budget {report.deploy_budget_usd} exceeds net deployable cash "
            f"{snapshot.net_deployable_usd}"
        )
    spend = report.total_notional_usd + report.total_est_fee_usd
    if spend > snapshot.unleveraged_gross_cash_usd:
        raise ContractViolation(
            f"legs plus estimated fees {spend} exceed unleveraged cash "
            f"{snapshot.unleveraged_gross_cash_usd}"
        )


# ---------------------------------------------------------------------------
# Settlement
# ---------------------------------------------------------------------------


class T1SweepAuditRecord(Contract):
    """One settlement check (spec 4.1, plan 6.15)."""

    cycle_id: CycleId
    audited_at_utc: UtcDatetime
    post_sweep_us_cash: Decimal
    post_sweep_my_cash: Decimal
    post_sweep_my_withdrawable: Decimal
    interest_charged_amount: Decimal = Field(ge=0)  # debit balance, see F2 in the module text
    observation: T1Observation
    sweep_cleared_cleanly: bool
    fpx_topup_required_myr: Decimal = Field(ge=0)

    @model_validator(mode="after")
    def _fields_agree(self) -> Self:
        if self.sweep_cleared_cleanly != (self.observation is T1Observation.CLEAN):
            raise ValueError("sweep_cleared_cleanly must be true exactly when observation is CLEAN")
        if self.sweep_cleared_cleanly and self.fpx_topup_required_myr != 0:
            raise ValueError("a clean sweep cannot ask for a top-up")
        if self.observation is T1Observation.SHORTFALL and self.fpx_topup_required_myr <= 0:
            raise ValueError("a shortfall must say how much to top up")
        return self
