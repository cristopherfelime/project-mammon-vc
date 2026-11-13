"""I4. The deploy budget never exceeds unleveraged gross cash minus the buffer, whatever
the broker's `power` says (plan section 7; spec invariant 2, zero leverage).
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from builders import make_leg, make_report, make_snapshot
from harness import CashHarness, CashInputs
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from mammon.domain.contracts import ContractViolation, verify_plan_within_cash

D = Decimal


@pytest.mark.parametrize(
    ("gross", "buffer", "net"),
    [
        ("108.00", "4.50", "103.50"),
        ("108.00", "4.00", "104.00"),
        ("4.50", "4.50", "0.00"),
        ("3.10", "4.50", "0.00"),  # less cash than the buffer: nothing to deploy, never negative
        ("0.00", "4.65", "0.00"),
    ],
)
def test_net_cash_is_exactly_gross_minus_buffer(gross: str, buffer: str, net: str) -> None:
    snapshot = make_snapshot(
        unleveraged_gross_cash_usd=D(gross), safety_buffer_usd=D(buffer), net_deployable_usd=D(net)
    )
    assert snapshot.net_deployable_usd == D(net)


@pytest.mark.parametrize("claimed", ["103.51", "108.00", "216.00", "211.50"])
def test_a_snapshot_cannot_claim_more_than_gross_minus_buffer(claimed: str) -> None:
    # 216.00 is the broker's `power` in the default snapshot: twice the real cash.
    with pytest.raises(ValidationError):
        make_snapshot(net_deployable_usd=D(claimed))


@pytest.mark.parametrize("power", ["108.00", "216.00", "100000.00"])
def test_more_power_never_means_more_to_deploy(power: str) -> None:
    assert make_snapshot(broker_power_usd=D(power)).net_deployable_usd == D("103.50")


@pytest.mark.parametrize(
    ("gross", "net"), [("216.00", "211.50"), ("108.01", "103.51"), ("500.00", "495.50")]
)
def test_a_snapshot_cannot_state_more_cash_than_its_own_fields_hold(gross: str, net: str) -> None:
    # The default account holds RM 440.64 at 4.08, which is USD 108.00, while the broker
    # offers `power` of 216.00. A gross figure taken from `power` must be impossible.
    with pytest.raises(ValidationError):
        make_snapshot(unleveraged_gross_cash_usd=D(gross), net_deployable_usd=D(net))


def test_power_below_the_cash_limits_the_snapshot_too() -> None:
    with pytest.raises(ValidationError):
        make_snapshot(broker_power_usd=D("50.00"))
    capped = make_snapshot(
        broker_power_usd=D("50.00"),
        unleveraged_gross_cash_usd=D("50.00"),
        net_deployable_usd=D("45.50"),
    )
    assert capped.net_deployable_usd == D("45.50")


@pytest.mark.parametrize(
    "less_cash",
    [
        {"frozen_cash_usd": D("10.00")},
        {"myr_net_cash_power": D("200.00")},
        {"my_cash": D("-2.09")},
        {"implied_usdmyr_fx": D("4.5000")},
    ],
    ids=["frozen cash", "ringgit not tradable", "ringgit owed", "weaker ringgit"],
)
def test_anything_that_reduces_real_cash_reduces_the_limit(less_cash: dict[str, Decimal]) -> None:
    with pytest.raises(ValidationError):
        make_snapshot(**less_cash)


def test_a_stated_figure_may_be_lower_than_the_cash_fields_allow() -> None:
    # Rounding down to the cent, or a stricter rule in domain/cash.py, is always allowed.
    lower = make_snapshot(unleveraged_gross_cash_usd=D("107.99"), net_deployable_usd=D("103.49"))
    assert lower.unleveraged_gross_cash_usd == D("107.99")


@pytest.mark.parametrize("buffer", ["3.99", "4.66", "0", "-1"])
def test_the_buffer_cannot_leave_its_bounds(buffer: str) -> None:
    with pytest.raises(ValidationError):
        make_snapshot(safety_buffer_usd=D(buffer), net_deployable_usd=D("108.00") - D(buffer))


def test_a_plan_inside_the_cash_is_accepted() -> None:
    verify_plan_within_cash(make_snapshot(), make_report())


def test_a_plan_above_net_cash_is_refused() -> None:
    poorer = make_snapshot(unleveraged_gross_cash_usd=D("100.00"), net_deployable_usd=D("95.50"))
    with pytest.raises(ContractViolation, match="exceeds net deployable"):
        verify_plan_within_cash(poorer, make_report())


def test_a_plan_whose_fees_push_it_past_gross_cash_is_refused() -> None:
    # A wrong buffer of zero would let legs equal gross cash; fees then need borrowed money.
    leg = make_leg("US.IVV", "108.00")
    report = make_report(orders=(leg,), deploy_budget_usd=D("108.00"))
    snapshot = make_snapshot().model_copy(update={"net_deployable_usd": D("108.00")})
    with pytest.raises(ContractViolation, match="exceed unleveraged cash"):
        verify_plan_within_cash(snapshot, report)


def test_a_plan_for_another_cycle_is_refused() -> None:
    with pytest.raises(ContractViolation, match="cycle"):
        verify_plan_within_cash(make_snapshot(), make_report(cycle_id="20261204-0001"))


_money = st.decimals(min_value=D("-5000"), max_value=D("5000"), places=2)
_positive = st.decimals(min_value=D("0"), max_value=D("5000"), places=2)


@settings(max_examples=2000, deadline=None)
@given(
    power=st.decimals(min_value=D("0"), max_value=D("1000000"), places=2),
    us_cash=_money,
    my_cash=_money,
    myr_power=_money,
    frozen=_positive,
    fx=st.decimals(min_value=D("2.6"), max_value=D("6.9"), places=4),
    buffer=st.decimals(min_value=D("4.00"), max_value=D("4.65"), places=2),
)
def test_the_cash_formula_never_exceeds_unleveraged_cash(
    cash_harness: CashHarness,
    power: Decimal,
    us_cash: Decimal,
    my_cash: Decimal,
    myr_power: Decimal,
    frozen: Decimal,
    fx: Decimal,
    buffer: Decimal,
) -> None:
    """Phase 2. Checked against spec 2.1 worked out here, independently of `domain/cash.py`."""
    inputs = CashInputs(
        power_usd=power,
        us_cash=us_cash,
        my_cash=my_cash,
        myr_net_cash_power=myr_power,
        frozen_cash_usd=frozen,
        usdmyr_fx=fx,
        safety_buffer_usd=buffer,
    )
    tradable_ringgit = max(D(0), min(my_cash, myr_power))
    unleveraged = max(D(0), us_cash) + tradable_ringgit / fx - frozen
    result = cash_harness.net_deployable_usd(inputs)
    assert result >= 0
    assert result <= max(D(0), unleveraged - buffer), "more than unleveraged cash minus the buffer"
    assert result <= max(D(0), power - buffer), "more than the broker's own buying power allows"
    if us_cash < D("-0.05"):
        assert result == 0, "a pending USD float must leave nothing to deploy (spec 2.1)"
