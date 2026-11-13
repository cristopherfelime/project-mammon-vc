"""domain/cash.py: spec 2.1 with the F2 rules, the plan 6.9 budget, and plan 6.15 settlement.

Cash scenarios of plan 7: ringgit-only deposit; `power` at twice the cash; negative USD
cash; the debit field; ringgit locked with an unreconciled fill; frozen cash; rate
fallback; a missing rate.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from builders import ASK, HELD, make_snapshot

from mammon.domain.cash import (
    CashFormulaError,
    choose_fx,
    debit_field_agrees,
    deployable_now,
    float_pending,
    fx_in_band,
    observe_settlement,
    plan_deployment,
    ringgit_term_myr,
    sweep_needed,
    unleveraged_gross_cash,
    usable_cash,
)
from mammon.domain.contracts import T1Observation
from mammon.domain.fees import FeeEstimate
from mammon.domain.optimizer import Allocation, PlannedLeg, optimize

D = Decimal
FX = D("4.08")


def gross(**overrides: Any) -> Decimal:
    fields: dict[str, Any] = {
        "power_usd": D("216.00"),
        "us_cash": D("0"),
        "my_cash": D("440.64"),
        "myr_net_cash_power": D("440.64"),
        "frozen_cash_usd": D("0"),
        "fx": FX,
    }
    fields.update(overrides)
    return unleveraged_gross_cash(**fields)


def deployable(**overrides: Any) -> Decimal:
    fields: dict[str, Any] = {
        "power_usd": D("216.00"),
        "us_cash": D("0"),
        "my_cash": D("440.64"),
        "my_avl_withdrawal_cash": D("440.64"),
        "myr_net_cash_power": D("440.64"),
        "frozen_cash_usd": D("0"),
        "fx": FX,
        "safety_buffer_usd": D("4.50"),
        "unreconciled_fill_36h": False,
    }
    fields.update(overrides)
    return deployable_now(**fields)


# --- spec 2.1 -------------------------------------------------------------------------


def test_a_ringgit_only_deposit_is_converted_at_the_rate() -> None:
    assert gross() == D("108.00")
    assert deployable() == D("103.50")


def test_power_at_twice_the_cash_changes_nothing() -> None:
    assert gross(power_usd=D("216.00")) == gross(power_usd=D("100000"))


def test_power_below_the_cash_is_the_limit() -> None:
    assert gross(power_usd=D("50.00")) == D("50.00")


def test_ringgit_counts_only_up_to_what_the_broker_lets_it_trade() -> None:
    assert gross(myr_net_cash_power=D("204.00")) == D("50.00")


def test_frozen_cash_is_taken_off() -> None:
    assert gross(frozen_cash_usd=D("8.00")) == D("100.00")


def test_usd_and_ringgit_add_up() -> None:
    assert gross(us_cash=D("20.00")) == D("128.00")


def test_the_result_rounds_down_to_the_cent() -> None:
    assert gross(my_cash=D("100.00"), myr_net_cash_power=D("100.00")) == D("24.50")  # 24.5098


def test_a_ringgit_debt_is_subtracted_from_spare_usd() -> None:
    # F2 rule 3: USD 20.00 spare while RM 2.09 is owed leaves 19.48, not 20.00.
    assert ringgit_term_myr(D("-2.09"), D("0")) == D("-2.09")
    assert gross(us_cash=D("20.00"), my_cash=D("-2.09"), myr_net_cash_power=D("0")) == D("19.48")


def test_a_small_negative_usd_balance_is_subtracted_too() -> None:
    assert gross(us_cash=D("-0.04")) == D("107.96")


def test_cash_is_never_negative() -> None:
    assert gross(my_cash=D("-100"), myr_net_cash_power=D("0")) == 0
    assert (
        deployable(
            my_cash=D("2.00"), my_avl_withdrawal_cash=D("2.00"), myr_net_cash_power=D("2.00")
        )
        == 0
    )


def test_a_pending_usd_float_leaves_nothing_to_deploy() -> None:
    assert float_pending(
        us_cash=D("-0.06"),
        my_cash=D("0"),
        my_avl_withdrawal_cash=D("0"),
        unreconciled_fill_36h=False,
    )
    assert deployable(us_cash=D("-110.53")) == 0
    assert deployable(us_cash=D("-0.05")) > 0  # at the threshold: not a float


def test_locked_ringgit_with_an_unreconciled_fill_is_a_float() -> None:
    locked = {"my_cash": D("440.64"), "my_avl_withdrawal_cash": D("0")}
    assert deployable(**locked, unreconciled_fill_36h=True) == 0
    assert deployable(**locked, unreconciled_fill_36h=False) == D("103.50")


def test_the_debit_field_alone_does_not_mean_a_float() -> None:
    # F2: `interest_charged_amount` is a debit balance. It is not an input of the float test.
    assert not float_pending(
        us_cash=D("0"),
        my_cash=D("-2.09"),
        my_avl_withdrawal_cash=D("0"),
        unreconciled_fill_36h=False,
    )


# --- exchange rate --------------------------------------------------------------------


def test_the_implied_rate_comes_from_the_two_totals() -> None:
    choice = choose_fx(D("1079.94"), D("4406.16"), D("4.0805"))
    assert choice.source == "IMPLIED"
    assert choice.rate == D("4406.16") / D("1079.94")


def test_a_tiny_usd_total_falls_back_to_bank_negara_plus_04_percent() -> None:
    choice = choose_fx(D("0.50"), D("2.00"), D("4.0805"))
    assert choice.source == "BNM_FALLBACK"
    assert choice.rate == D("4.0805") * D("1.004")


def test_no_rate_at_all_is_a_schema_problem() -> None:
    with pytest.raises(CashFormulaError):
        choose_fx(D("0"), D("0"), None)
    with pytest.raises(CashFormulaError):
        gross(fx=D("0"))


def test_the_rate_band_excludes_its_bounds() -> None:
    assert fx_in_band(D("4.08"))
    assert not fx_in_band(D("2.5"))
    assert not fx_in_band(D("7.0"))


# --- deploy budget (plan 6.9) -----------------------------------------------------------


def _optimizer(budget: Decimal) -> Allocation:
    return optimize(budget, HELD, ASK, FX, qty_decimals=4, max_friction=D("0.025"))


def _plan(gross_usd: str) -> Any:
    g = D(gross_usd)
    return plan_deployment(
        gross_usd=g,
        net_usd=max(D(0), g - D("4.50")),
        max_cycle_usd=D("250.00"),
        drift_reserve=D("0.015"),
        optimize=_optimizer,
    )


def test_with_108_dollars_the_buffer_alone_is_enough() -> None:
    plan = _plan("108.00")
    assert plan.budget_usd == D("103.50")
    assert plan.limited_by == "NET_CASH"
    assert plan.reserve_met


def test_with_254_50_the_reserve_shrinks_the_budget_to_247_84() -> None:
    plan = _plan("254.50")
    assert plan.budget_usd == D("247.84")  # plan 6.9: "about 247.84"
    assert plan.limited_by == "RESERVE"
    assert plan.reserve_met
    assert plan.allocation.total_usd == D("247.84")


def test_with_400_dollars_the_cycle_cap_applies() -> None:
    plan = _plan("400.00")
    assert plan.budget_usd == D("250.00")
    assert plan.limited_by == "CYCLE_CAP"
    assert plan.reserve_met


def test_nothing_to_buy_is_not_a_reserve_problem() -> None:
    plan = _plan("9.00")
    assert not plan.allocation.legs
    assert plan.reserve_met


# --- settlement (plan 6.15 with the F2 rules) -------------------------------------------


def test_a_clean_sweep() -> None:
    check = observe_settlement(us_cash=D("0.00"), my_cash=D("12.40"), fx=FX, overdue=False)
    assert check.observation is T1Observation.CLEAN
    assert check.fpx_topup_required_myr == 0


def test_a_covered_float_is_still_pending() -> None:
    check = observe_settlement(us_cash=D("-110.53"), my_cash=D("460.00"), fx=FX, overdue=False)
    assert check.observation is T1Observation.PENDING


def test_an_uncovered_float_asks_for_a_top_up_at_once() -> None:
    # 110.53 x 4.08 = 450.96; ringgit 440.00; short 10.96, plus 2.00, up to 13.
    check = observe_settlement(us_cash=D("-110.53"), my_cash=D("440.00"), fx=FX, overdue=False)
    assert check.observation is T1Observation.SHORTFALL
    assert check.fpx_topup_required_myr == D("13")


@pytest.mark.parametrize("debit", ["-0.01", "-2.09", "-5.00"])
def test_a_micro_debit_is_clean_and_carried(debit: str) -> None:
    check = observe_settlement(us_cash=D("0"), my_cash=D(debit), fx=FX, overdue=False)
    assert check.observation is T1Observation.CLEAN
    assert check.fpx_topup_required_myr == 0
    assert check.debit_carried_myr == -D(debit)


def test_a_debit_above_five_ringgit_is_a_shortfall() -> None:
    check = observe_settlement(us_cash=D("0"), my_cash=D("-5.01"), fx=FX, overdue=False)
    assert check.observation is T1Observation.SHORTFALL
    assert check.fpx_topup_required_myr == D("8")  # 5.01 + 2.00, up


def test_overdue_overrides_pending_and_shortfall_but_not_clean() -> None:
    pending = observe_settlement(us_cash=D("-10"), my_cash=D("100"), fx=FX, overdue=True)
    short = observe_settlement(us_cash=D("0"), my_cash=D("-9"), fx=FX, overdue=True)
    clean = observe_settlement(us_cash=D("0"), my_cash=D("1"), fx=FX, overdue=True)
    assert pending.observation is T1Observation.OVERDUE
    assert short.observation is T1Observation.OVERDUE
    assert short.fpx_topup_required_myr == D("11")
    assert clean.observation is T1Observation.CLEAN


def test_the_sweep_is_needed_only_when_usd_did_not_cover_the_purchase() -> None:
    assert sweep_needed(D("0"), D("103.50"), D("1.77"))
    assert not sweep_needed(D("110.00"), D("103.50"), D("1.77"))


def test_the_debit_field_is_checked_against_the_balances() -> None:
    # Probe P3: RM 2.09 owed at 4.0785 shows as 0.512468 in the field.
    assert debit_field_agrees(
        interest_charged_amount_usd=D("0.512468"),
        us_cash=D("0"),
        my_cash=D("-2.09"),
        fx=D("4.0785"),
    )
    assert not debit_field_agrees(
        interest_charged_amount_usd=D("3.00"), us_cash=D("0"), my_cash=D("-2.09"), fx=D("4.0785")
    )
    assert (
        debit_field_agrees(
            interest_charged_amount_usd=D("0"), us_cash=D("-110.53"), my_cash=D("460"), fx=FX
        )
        is None
    )


def test_the_reserve_can_still_fail_after_three_shrinks() -> None:
    # An optimizer whose fees always eat everything left: the loop must stop and say so.
    calls: list[Decimal] = []

    def greedy(budget: Decimal) -> Allocation:
        calls.append(budget)
        fees = FeeEstimate(D(0), D(0), D(0), D(1), D("108.00") - budget)
        leg = PlannedLeg("US.IVV", budget, D("0.1"), ASK["US.IVV"], fees)
        return Allocation("DYNAMIC_L2_REBALANCE", budget, 4, (leg,), None, D(0), D(0))

    plan = plan_deployment(
        gross_usd=D("108.00"),
        net_usd=D("103.50"),
        max_cycle_usd=D("250.00"),
        drift_reserve=D("0.015"),
        optimize=greedy,
    )
    assert not plan.reserve_met
    assert plan.limited_by == "RESERVE"
    assert len(calls) == 4  # the first budget and three shrinks
    assert calls == sorted(calls, reverse=True)
    assert plan.allocation.total_usd == plan.budget_usd


# --- review finding M1: plans use the stricter F2 figure, not the snapshot's ------------


def test_usable_cash_takes_a_ringgit_debt_off_the_snapshot_figure() -> None:
    # The contract accepts gross 108.00 here (spec 2.1 floors the debt at zero), but
    # RM 5.00 is owed: 108.00 - 5.00 / 4.08 = 106.77, so net is 102.27.
    snap = make_snapshot(
        us_cash=D("108.00"),
        my_cash=D("-5.00"),
        my_avl_withdrawal_cash=D("0"),
        myr_net_cash_power=D("0"),
    )
    cash = usable_cash(snap)
    assert cash.gross_usd == D("106.77")
    assert cash.net_usd == D("102.27")


def test_usable_cash_never_exceeds_the_snapshot() -> None:
    lower = make_snapshot(unleveraged_gross_cash_usd=D("100.00"), net_deployable_usd=D("95.50"))
    assert usable_cash(lower).gross_usd == D("100.00")
    assert usable_cash(lower).net_usd == D("95.50")


@pytest.mark.parametrize(
    ("us_cash", "observation"),
    [("-0.02", T1Observation.CLEAN), ("-0.03", T1Observation.SHORTFALL)],
)
def test_a_micro_debit_with_a_sliver_of_usd(us_cash: str, observation: T1Observation) -> None:
    # USD at -0.02 counts as swept (plan 6.15); below it, nothing in ringgit covers it.
    check = observe_settlement(us_cash=D(us_cash), my_cash=D("-2.00"), fx=FX, overdue=False)
    assert check.observation is observation


def test_the_debit_check_refuses_a_zero_rate() -> None:
    with pytest.raises(CashFormulaError):
        debit_field_agrees(interest_charged_amount_usd=D(0), us_cash=D(0), my_cash=D(0), fx=D(0))
