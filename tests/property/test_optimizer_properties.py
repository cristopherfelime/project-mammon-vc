"""Optimizer and fee properties (plan 7), 2,000 examples each (Phase 2 exit)."""

from __future__ import annotations

from decimal import Decimal

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from mammon.domain.contracts import MIN_ORDER_USD, TRADE_UNIVERSE, AllowedTradeTicker
from mammon.domain.fees import FILL_SLIPPAGE_ALLOWANCE, estimate_leg_fees, estimate_order_fees
from mammon.domain.money import CENT, floor_cent, trunc_qty
from mammon.domain.optimizer import (
    MICRO_CASH_LIMIT_USD,
    _deficits,
    _water_fill,
    market_values,
    min_leg_usd,
    objective,
    optimize,
)

D = Decimal
EXAMPLES = settings(max_examples=2000, deadline=None)

Book = dict[AllowedTradeTicker, Decimal]


def _cents(low: str, high: str) -> st.SearchStrategy[Decimal]:
    return st.decimals(min_value=D(low), max_value=D(high), places=2)


@st.composite
def markets(draw: st.DrawFn) -> tuple[Book, Book, Decimal]:
    asks: Book = {
        "US.IVV": draw(_cents("300", "1200")),
        "US.CIBR": draw(_cents("60", "200")),
        "US.ARTY": draw(_cents("60", "200")),
    }
    qty = st.decimals(min_value=D("0"), max_value=D("20"), places=4)
    holdings: Book = {code: draw(qty) for code in TRADE_UNIVERSE}
    fx = draw(st.decimals(min_value=D("3.5"), max_value=D("5.0"), places=4))
    return holdings, asks, fx


caps = st.sampled_from([D("0.025"), D("0.02"), D("0.015")])
decimals = st.sampled_from([3, 4])


@EXAMPLES
@given(market=markets(), budget=_cents("0", "1000"), places=decimals, cap=caps)
def test_every_allocation_respects_its_bounds(
    market: tuple[Book, Book, Decimal], budget: Decimal, places: int, cap: Decimal
) -> None:
    holdings, asks, fx = market
    result = optimize(budget, holdings, asks, fx, qty_decimals=places, max_friction=cap)
    if not result.legs:
        assert result.reason is not None
        return
    # The legs spend the budget exactly, in whole cents.
    assert result.total_usd == budget
    for leg in result.legs:
        assert leg.amount_usd == leg.amount_usd.quantize(CENT)
        # Every leg is at least its floor; its quantity never costs more than its amount.
        assert leg.amount_usd >= min_leg_usd(asks[leg.code], places)
        assert MIN_ORDER_USD <= leg.qty * leg.ask <= leg.amount_usd
    # Friction is within the configured cap.
    assert result.fees_usd <= cap * result.total_usd
    # Micro-cash goes to IVV alone.
    if budget < MICRO_CASH_LIMIT_USD:
        assert [leg.code for leg in result.legs] == ["US.IVV"]
    # The contract accepts every leg (quantity matches amount, fees within bounds).
    assert len(result.proposed_legs()) == len(result.legs)


@EXAMPLES
@given(market=markets(), budget=_cents("0", "1000"), places=decimals, cap=caps)
def test_identical_input_gives_identical_output(
    market: tuple[Book, Book, Decimal], budget: Decimal, places: int, cap: Decimal
) -> None:
    holdings, asks, fx = market
    first = optimize(budget, holdings, asks, fx, qty_decimals=places, max_friction=cap)
    second = optimize(budget, dict(holdings), dict(asks), fx, qty_decimals=places, max_friction=cap)
    assert first == second


@EXAMPLES
@given(market=markets(), data=st.data())
def test_the_water_fill_spends_the_budget_and_keeps_every_floor(
    market: tuple[Book, Book, Decimal], data: st.DataObject
) -> None:
    holdings, asks, _ = market
    size = data.draw(st.integers(min_value=1, max_value=3))
    subset = tuple(data.draw(st.permutations(TRADE_UNIVERSE))[:size])
    subset = tuple(code for code in TRADE_UNIVERSE if code in subset)
    floors = {code: min_leg_usd(asks[code], 4) for code in TRADE_UNIVERSE}
    floor_sum = sum((floors[code] for code in subset), start=D(0))
    extra = data.draw(st.sampled_from([D(0), D("0.01"), data.draw(_cents("0", "500"))]))
    budget = floor_sum + extra
    split = _water_fill(subset, floors, _deficits(market_values(holdings, asks), budget), budget)
    assert set(split) == set(subset)
    assert abs(sum(split.values(), start=D(0)) - budget) < D("1e-20")
    assert all(split[code] >= floors[code] for code in subset)
    if extra == 0:  # X10: no residual, exactly the floors
        assert split == {code: floors[code] for code in subset}


@st.composite
def random_splits(draw: st.DrawFn, budget: Decimal, floors: Book) -> Book | None:
    """A split of `budget` in whole cents with every chosen leg at or above its floor."""
    chosen = [code for code in TRADE_UNIVERSE if draw(st.booleans())]
    if not chosen:
        return None
    spare = budget - sum((floors[code] for code in chosen), start=D(0))
    if spare < 0:
        return None
    weights = [draw(st.integers(min_value=0, max_value=1000)) for _ in chosen]
    total_weight = sum(weights) or 1
    split = {
        code: floors[code] + (spare * w / total_weight).quantize(CENT, rounding="ROUND_FLOOR")
        for code, w in zip(chosen, weights, strict=True)
    }
    split[chosen[0]] += budget - sum(split.values(), start=D(0))
    return split


@EXAMPLES
@given(market=markets(), data=st.data(), cap=caps)
def test_the_result_is_never_worse_than_a_random_feasible_split(
    market: tuple[Book, Book, Decimal], data: st.DataObject, cap: Decimal
) -> None:
    """Plan 7. Scope: budgets of USD 25 or more, below one share, and at most USD 100.

    Below 25 the micro-cash rule overrides the objective on purpose. Above USD 100 a
    single leg hits the USD 0.99 fractional platform-fee cap while a water-fill split across
    two legs below USD 100 pays the full 0.99% on both; at one share or more an order moves
    to the standard fee tier (a jump of about USD 0.70). Because the spec's method checks
    friction only on the best split of each set of ETFs, either fee-cliff can drop a set
    that a skewed split would have kept. That costs balance, never safety; it is recorded
    as a known limit in AGENTS/STATE.md.
    """
    holdings, asks, fx = market
    # Below one share even if the fill comes in 0.5% under the ask (the fee-tier cliff),
    # and at most USD 100 (where the USD 0.99 fractional platform-fee cap flattens fees).
    top = min(D("100.00"), floor_cent(min(asks.values()) / FILL_SLIPPAGE_ALLOWANCE) - CENT)
    assume(top >= MICRO_CASH_LIMIT_USD)
    budget = data.draw(_cents(str(MICRO_CASH_LIMIT_USD), str(top)))
    floors = {code: min_leg_usd(asks[code], 4) for code in TRADE_UNIVERSE}
    split = data.draw(random_splits(budget, floors))
    assume(split is not None)
    assert split is not None
    fees = sum(
        (estimate_leg_fees(amount, asks[code], 4, fx).total_usd for code, amount in split.items()),
        start=D(0),
    )
    # The random split must pass friction with room for the optimizer's cent rounding.
    assume(fees <= cap * budget - D("0.03"))

    result = optimize(budget, holdings, asks, fx, qty_decimals=4, max_friction=cap)
    assert result.legs, "a feasible split exists, so the optimizer must not hold"
    values = market_values(holdings, asks)
    ours = {leg.code: leg.amount_usd for leg in result.legs}
    # Allowance for rounding to cents: each leg sits within USD 0.03 of the exact optimum.
    deficits = _deficits(values, budget)
    after = sum(values.values(), start=D(0)) + budget
    slack = D("0.07") * sum(
        (abs(ours.get(code, D(0)) - deficits[code]) for code in TRADE_UNIVERSE), start=D(0)
    ) + D("0.01")
    assert objective(values, ours) <= objective(values, split) + slack / after**2 + D("2e-9")


@EXAMPLES
@given(
    amount=_cents("0.01", "5000"),
    more=_cents("0", "500"),
    ask=_cents("1", "1200"),
    fx=st.decimals(min_value=D("2.6"), max_value=D("6.9"), places=4),
)
def test_fees_are_positive_and_grow_with_the_amount_within_a_tier(
    amount: Decimal, more: Decimal, ask: Decimal, fx: Decimal
) -> None:
    qty = trunc_qty(amount, ask, 4)
    assume(qty > 0)
    larger = amount + more
    larger_qty = trunc_qty(larger, ask, 4)
    assume((qty < 1) == (larger_qty < 1))
    small = estimate_order_fees(amount, qty, fx)
    big = estimate_order_fees(larger, larger_qty, fx)
    assert small.total_usd > 0
    assert small.stamp_myr >= 1
    assert small.stamp_usd * fx >= small.stamp_myr  # the USD figure rounds up
    if qty < 1:
        assert small.platform_usd <= D("0.99")
        assert small.commission_usd == small.settlement_usd == 0
    assert big.total_usd >= small.total_usd
