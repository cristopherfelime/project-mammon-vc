"""Buy-only rebalancing: how to split a budget across the three ETFs (spec 2.4, plan 6.11).

The objective is the spec's: after buying, the portfolio weights should be as close as
possible (squared distance) to 60/20/20. Each leg is either zero or at least its
truncation-safe floor, the legs spend the budget exactly, and fees stay within the
friction cap. The spec's closed-form method is kept: try each of the 7 non-empty sets of
ETFs, water-fill the budget inside each set, keep the best set that passes friction.

Changes from the spec's code, each from plan 6.11:

- Everything is `Decimal`; amounts are whole cents, quantities are rounded down.
- The floor uses the channel's quantity precision (4 decimals for the card, 3 for the API).
- A budget equal to the floors of a set gives exactly the floors (X10). The spec's loop
  found no multiplier in that case and allocated the full deficits instead.
- Cent rounding: every leg is rounded down, and the leftover cents go to the leg with the
  most room above its floor. Every bound is then checked again.
- Micro-cash: below USD 25 everything goes to IVV, and if friction exceeds the cap the
  result is `NO_ACTION_FRICTION_HOLD` (amendment A6).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations
from typing import Final

from mammon.domain.contracts import (
    MIN_ORDER_USD,
    TARGET_WEIGHTS,
    TRADE_UNIVERSE,
    AllowedTradeTicker,
    ProposedOrderLeg,
    RoutingMode,
)
from mammon.domain.fees import (
    FEE_MODEL_V1,
    FILL_SLIPPAGE_ALLOWANCE,
    FeeEstimate,
    FeeModel,
    estimate_leg_fees,
)
from mammon.domain.money import CENT, ZERO, ceil_cent, floor_cent, qty_step, trunc_qty

MICRO_CASH_LIMIT_USD: Final = Decimal("25.00")
OBJECTIVE_TIE: Final = Decimal("1e-9")  # objectives this close count as equal (spec 2.4 step 4)
DRIFT_PLACES: Final = Decimal("0.000001")

# Reasons a plan has no legs. They become the report's `halt_reason`.
REASON_BELOW_MINIMUM: Final = "BELOW_MINIMUM"
REASON_FRICTION_HOLD: Final = "FRICTION_HOLD"
REASON_NO_FEASIBLE_SET: Final = "NO_FEASIBLE_SET"


def min_leg_usd(ask: Decimal, qty_decimals: int) -> Decimal:
    """The truncation-safe floor of one leg (spec 2.3, plan 6.11).

    Rounding the quantity down loses less than one step of shares, and a fill may come in
    a little below the planned amount; the floor keeps both above the broker's USD 5.
    """
    return ceil_cent(MIN_ORDER_USD * FILL_SLIPPAGE_ALLOWANCE + qty_step(qty_decimals) * ask)


@dataclass(frozen=True)
class PlannedLeg:
    code: AllowedTradeTicker
    amount_usd: Decimal  # whole cents
    qty: Decimal  # rounded down to the channel's precision
    ask: Decimal
    fees: FeeEstimate

    def to_proposed(self, qty_decimals: int) -> ProposedOrderLeg:
        return ProposedOrderLeg(
            code=self.code,
            target_notional_usd=self.amount_usd,
            ref_ask_price=self.ask,
            qty_fractional=self.qty,
            qty_decimals=qty_decimals,  # type: ignore[arg-type]  # checked by the contract
            est_notional_post_trunc_usd=self.qty * self.ask,
            est_platform_fee_usd=self.fees.platform_plus_commission_usd,
            est_stamp_duty_usd=self.fees.stamp_usd,
            est_settlement_fee_usd=self.fees.settlement_usd,
        )


@dataclass(frozen=True)
class Allocation:
    """The optimizer's answer for one budget."""

    routing_mode: RoutingMode
    budget_usd: Decimal
    qty_decimals: int
    legs: tuple[PlannedLeg, ...]  # in universe order; empty for the NO_ACTION modes
    reason: str | None  # why there are no legs; None when there are
    pre_trade_l2_drift: Decimal
    post_trade_l2_drift: Decimal

    @property
    def total_usd(self) -> Decimal:
        return sum((leg.amount_usd for leg in self.legs), start=ZERO)

    @property
    def fees_usd(self) -> Decimal:
        return sum((leg.fees.total_usd for leg in self.legs), start=ZERO)

    @property
    def friction(self) -> Decimal:
        """Estimated fees divided by the amount deployed; zero when nothing is deployed."""
        return self.fees_usd / self.total_usd if self.legs else ZERO

    def proposed_legs(self) -> tuple[ProposedOrderLeg, ...]:
        return tuple(leg.to_proposed(self.qty_decimals) for leg in self.legs)


Amounts = Mapping[AllowedTradeTicker, Decimal]


def market_values(holdings: Amounts, asks: Amounts) -> dict[AllowedTradeTicker, Decimal]:
    """Each holding valued at the ask, as spec 2.4 defines v_i."""
    return {code: holdings[code] * asks[code] for code in TRADE_UNIVERSE}


def objective(values: Amounts, buys: Amounts) -> Decimal:
    """The spec's J: squared distance of the post-trade weights from the targets."""
    total = sum((values[code] + buys.get(code, ZERO) for code in TRADE_UNIVERSE), start=ZERO)
    if total <= 0:
        return sum((TARGET_WEIGHTS[code] ** 2 for code in TRADE_UNIVERSE), start=ZERO)
    return sum(
        (
            ((values[code] + buys.get(code, ZERO)) / total - TARGET_WEIGHTS[code]) ** 2
            for code in TRADE_UNIVERSE
        ),
        start=ZERO,
    )


def l2_drift(values: Amounts, buys: Amounts) -> Decimal:
    """Distance of the weights from the targets (the square root of J), to 6 places."""
    return objective(values, buys).sqrt().quantize(DRIFT_PLACES)


def optimize(
    budget_usd: Decimal,
    holdings: Amounts,
    asks: Amounts,
    fx: Decimal,
    *,
    qty_decimals: int,
    max_friction: Decimal,
    model: FeeModel = FEE_MODEL_V1,
) -> Allocation:
    """Split `budget_usd` (whole cents) across the ETFs. Pure and deterministic."""
    if budget_usd != budget_usd.quantize(CENT) or budget_usd < 0:
        raise ValueError("the budget must be a non-negative amount in whole cents")
    if any(asks[code] <= 0 for code in TRADE_UNIVERSE):
        raise ValueError("every ask must be positive")
    values = market_values(holdings, asks)
    floors = {code: min_leg_usd(asks[code], qty_decimals) for code in TRADE_UNIVERSE}

    def result(mode: RoutingMode, legs: tuple[PlannedLeg, ...], reason: str | None) -> Allocation:
        buys = {leg.code: leg.amount_usd for leg in legs}
        return Allocation(
            routing_mode=mode,
            budget_usd=budget_usd,
            qty_decimals=qty_decimals,
            legs=legs,
            reason=reason,
            pre_trade_l2_drift=l2_drift(values, {}),
            post_trade_l2_drift=l2_drift(values, buys),
        )

    def priced(buys: Amounts) -> tuple[PlannedLeg, ...] | None:
        """The legs for these amounts, or None if one would break a bound."""
        legs = []
        for code in TRADE_UNIVERSE:
            amount = buys.get(code, ZERO)
            if amount == 0:
                continue
            qty = trunc_qty(amount, asks[code], qty_decimals)
            if amount < floors[code] or qty <= 0 or qty * asks[code] < MIN_ORDER_USD:
                return None
            fees = estimate_leg_fees(amount, asks[code], qty_decimals, fx, model)
            legs.append(PlannedLeg(code, amount, qty, asks[code], fees))
        return tuple(legs)

    def within_friction(legs: tuple[PlannedLeg, ...]) -> bool:
        total = sum((leg.amount_usd for leg in legs), start=ZERO)
        fees = sum((leg.fees.total_usd for leg in legs), start=ZERO)
        return fees <= max_friction * total

    # Case 1: not even the IVV floor.
    if budget_usd < floors["US.IVV"]:
        return result("NO_ACTION", (), REASON_BELOW_MINIMUM)

    # Case 2: micro-cash goes to IVV whole, or waits.
    if budget_usd < MICRO_CASH_LIMIT_USD:
        legs = priced({"US.IVV": budget_usd})
        if legs is not None and within_friction(legs):
            return result("MICRO_CASH_IVV_100", legs, None)
        return result("NO_ACTION_FRICTION_HOLD", (), REASON_FRICTION_HOLD)

    # Case 3: try every set of ETFs, keep the best one that passes friction.
    deficits = _deficits(values, budget_usd)
    best: tuple[Decimal, int, tuple[PlannedLeg, ...]] | None = None
    affordable = False
    for size in range(1, len(TRADE_UNIVERSE) + 1):
        for subset in combinations(TRADE_UNIVERSE, size):
            if sum((floors[code] for code in subset), start=ZERO) > budget_usd:
                continue
            affordable = True
            buys = _round_to_cents(
                _water_fill(subset, floors, deficits, budget_usd), floors, budget_usd
            )
            legs = priced(buys)
            if legs is None or not within_friction(legs):
                continue
            score = objective(values, buys)
            if best is None or score < best[0] - OBJECTIVE_TIE:
                best = (score, size, legs)
            # A tie goes to the smaller set (one stamp duty less); sizes only grow here,
            # so the first set found at a tied score is kept.

    if best is not None:
        return result("DYNAMIC_L2_REBALANCE", best[2], None)
    if affordable:
        return result("NO_ACTION_FRICTION_HOLD", (), REASON_FRICTION_HOLD)
    return result("NO_ACTION", (), REASON_NO_FEASIBLE_SET)


def _deficits(values: Amounts, budget_usd: Decimal) -> dict[AllowedTradeTicker, Decimal]:
    """d_i = w_i (V0 + C) - v_i. They sum to the budget (spec 2.4)."""
    after = sum(values.values(), start=ZERO) + budget_usd
    return {code: TARGET_WEIGHTS[code] * after - values[code] for code in TRADE_UNIVERSE}


def _water_fill(
    subset: tuple[AllowedTradeTicker, ...],
    floors: Amounts,
    deficits: Amounts,
    budget_usd: Decimal,
) -> dict[AllowedTradeTicker, Decimal]:
    """The exact best split inside `subset` before rounding (spec 2.4 step 2).

    Each leg starts at its floor; the residual budget R is poured into the legs with the
    largest shifted deficits y_i = d_i - floor_i until they level at a common height theta.
    """
    residual = budget_usd - sum((floors[code] for code in subset), start=ZERO)
    if residual == 0:  # X10: nothing to pour, the floors are the answer
        return {code: floors[code] for code in subset}
    shifted = {code: deficits[code] - floors[code] for code in subset}
    ordered = sorted(subset, key=lambda code: (-shifted[code], TRADE_UNIVERSE.index(code)))
    theta = ZERO
    running = ZERO
    for k, code in enumerate(ordered, start=1):
        running += shifted[code]
        candidate = (running - residual) / k
        if shifted[code] - candidate > 0:
            theta = candidate
    # With residual > 0 the first candidate always qualifies, so theta is set.
    return {code: floors[code] + max(ZERO, shifted[code] - theta) for code in subset}


def _round_to_cents(
    exact: Mapping[AllowedTradeTicker, Decimal], floors: Amounts, budget_usd: Decimal
) -> dict[AllowedTradeTicker, Decimal]:
    """Whole cents that sum to the budget exactly.

    Each leg is rounded down, which keeps it at or above its floor (floors are whole
    cents). The leftover cents go to the leg with the most room above its floor.
    """
    rounded = {code: floor_cent(amount) for code, amount in exact.items()}
    leftover = budget_usd - sum(rounded.values(), start=ZERO)
    if leftover:
        roomiest = max(
            rounded, key=lambda code: (rounded[code] - floors[code], -TRADE_UNIVERSE.index(code))
        )
        rounded[roomiest] += leftover
    return rounded
