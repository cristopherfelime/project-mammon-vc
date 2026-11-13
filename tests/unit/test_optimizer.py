"""domain/optimizer.py: fixture A of plan 6.11 and the cases of spec 2.4."""

from __future__ import annotations

from decimal import Decimal

import pytest
from builders import ASK, HELD

from mammon.domain.contracts import TRADE_UNIVERSE, AllowedTradeTicker
from mammon.domain.optimizer import Allocation, _water_fill, min_leg_usd, optimize

D = Decimal
FX = D("4.08")
CAP = D("0.025")


def run(
    budget: str, *, decimals: int = 4, holdings: dict[AllowedTradeTicker, Decimal] | None = None
) -> Allocation:
    return optimize(D(budget), holdings or HELD, ASK, FX, qty_decimals=decimals, max_friction=CAP)


def amounts(allocation: Allocation) -> dict[str, Decimal]:
    return {leg.code: leg.amount_usd for leg in allocation.legs}


# Plan 6.11, fixture A: (budget, routing mode, IVV, CIBR, ARTY, fees).
FIXTURE_A = [
    ("5.00", "NO_ACTION", None, None, None, None),
    ("12.00", "NO_ACTION_FRICTION_HOLD", None, None, None, None),
    ("20.00", "MICRO_CASH_IVV_100", "20.00", None, None, "0.4451"),
    ("30.00", "DYNAMIC_L2_REBALANCE", None, "30.00", None, "0.5451"),
    ("40.00", "DYNAMIC_L2_REBALANCE", None, "30.55", "9.45", "0.9002"),
    ("60.00", "DYNAMIC_L2_REBALANCE", "14.06", "33.53", "12.41", "1.3453"),
    ("103.50", "DYNAMIC_L2_REBALANCE", "40.16", "42.23", "21.11", "1.7653"),
    ("250.00", "DYNAMIC_L2_REBALANCE", "128.07", "71.52", "50.41", "2.9353"),
]


@pytest.mark.parametrize(("budget", "mode", "ivv", "cibr", "arty", "fees"), FIXTURE_A)
def test_fixture_a_reproduces(
    budget: str, mode: str, ivv: str | None, cibr: str | None, arty: str | None, fees: str | None
) -> None:
    allocation = run(budget)
    assert allocation.routing_mode == mode
    got = amounts(allocation)
    for code, expected in zip(TRADE_UNIVERSE, (ivv, cibr, arty), strict=True):
        if expected is None:
            assert code not in got
        else:
            # Plan 6.11: within USD 0.02 per leg. 40.00 lands at 30.56 / 9.44: the exact
            # split is 30.555 / 9.445 and the spare cent goes to the leg with more room.
            assert abs(got[code] - D(expected)) <= D("0.02"), code
    if fees is not None:
        assert allocation.fees_usd == D(fees)
        assert allocation.total_usd == D(budget)


def test_the_reasons_for_no_legs_are_named() -> None:
    assert run("5.00").reason == "BELOW_MINIMUM"
    assert run("12.00").reason == "FRICTION_HOLD"
    assert run("103.50").reason is None


@pytest.mark.parametrize(
    ("ask", "decimals", "floor"),
    [("731.68", 4, "5.10"), ("757.00", 4, "5.11"), ("97.50", 4, "5.04"), ("731.68", 3, "5.76")],
)
def test_the_floor_follows_spec_2_3_with_the_channel_precision(
    ask: str, decimals: int, floor: str
) -> None:
    assert min_leg_usd(D(ask), decimals) == D(floor)


def test_the_api_channel_plans_with_three_decimals() -> None:
    allocation = run("103.50", decimals=3)
    assert allocation.qty_decimals == 3
    assert all(leg.qty == leg.qty.quantize(D("0.001")) for leg in allocation.legs)
    for leg in allocation.proposed_legs():
        assert leg.qty_decimals == 3


def test_micro_cash_goes_to_ivv_even_when_another_etf_is_further_behind() -> None:
    allocation = run("24.99")
    assert allocation.routing_mode == "MICRO_CASH_IVV_100"
    assert amounts(allocation) == {"US.IVV": D("24.99")}


def test_from_25_dollars_a_single_leg_may_be_any_etf() -> None:
    allocation = run("25.00")
    assert [leg.code for leg in allocation.legs] == ["US.CIBR"]


def test_a_budget_equal_to_the_floors_gives_exactly_the_floors() -> None:
    # X10. The spec's loop finds no multiplier when the residual is zero and then
    # allocates the full deficits, which overspends. The floors are the only answer.
    floors = {code: min_leg_usd(ASK[code], 4) for code in TRADE_UNIVERSE}
    budget = sum(floors.values(), start=D(0))
    deficits: dict[AllowedTradeTicker, Decimal] = {
        "US.IVV": D("40"),
        "US.CIBR": D("-3"),
        "US.ARTY": D("12"),
    }
    assert _water_fill(TRADE_UNIVERSE, floors, deficits, budget) == floors


def test_the_water_fill_spends_exactly_the_residual() -> None:
    floors = {code: D("5.10") for code in TRADE_UNIVERSE}
    deficits: dict[AllowedTradeTicker, Decimal] = {
        "US.IVV": D("50"),
        "US.CIBR": D("30"),
        "US.ARTY": D("-20"),
    }
    split = _water_fill(TRADE_UNIVERSE, floors, deficits, D("60.00"))
    assert sum(split.values(), start=D(0)) == D("60.00")
    assert split["US.ARTY"] == D("5.10")  # behind nothing: stays at its floor
    assert split["US.IVV"] - split["US.CIBR"] == D("20")  # levelled at a common height


def test_an_empty_portfolio_buys_toward_the_targets() -> None:
    empty = {code: D(0) for code in TRADE_UNIVERSE}
    allocation = optimize(D("100.00"), empty, ASK, FX, qty_decimals=4, max_friction=CAP)
    got = amounts(allocation)
    assert got == {"US.IVV": D("60.00"), "US.CIBR": D("20.00"), "US.ARTY": D("20.00")}
    assert allocation.post_trade_l2_drift == 0


def test_a_lower_configured_friction_cap_holds_more() -> None:
    allocation = optimize(D("30.00"), HELD, ASK, FX, qty_decimals=4, max_friction=D("0.015"))
    assert allocation.routing_mode == "NO_ACTION_FRICTION_HOLD"


def test_the_proposed_legs_satisfy_the_contract() -> None:
    legs = run("250.00").proposed_legs()
    assert [leg.code for leg in legs] == list(TRADE_UNIVERSE)
    for leg in legs:
        assert leg.est_notional_post_trunc_usd == leg.qty_fractional * leg.ref_ask_price
        assert leg.est_notional_post_trunc_usd <= leg.target_notional_usd


@pytest.mark.parametrize("budget", ["-1.00", "10.001"])
def test_a_budget_must_be_whole_cents_and_not_negative(budget: str) -> None:
    with pytest.raises(ValueError):
        run(budget)


def test_drift_is_reported_before_and_after() -> None:
    allocation = run("103.50")
    assert allocation.pre_trade_l2_drift == D("0.031621")
    assert allocation.post_trade_l2_drift < allocation.pre_trade_l2_drift
