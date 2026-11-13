"""Unleveraged cash, the deploy budget, and the settlement check (spec 2.1, plan 6.9, 6.15).

The account is a margin account: the broker's `power` includes money it would lend. Only
the account's own cash may be spent. Spec 2.1 is implemented as written, made stricter in
two places by the F2 rules settled with the owner on 2026-11-13 (AGENTS/STATE.md):

- A negative ringgit balance is a real debt. It reduces the cash available instead of
  being floored at zero, so spare USD is never spent while ringgit is owed. Likewise a
  small negative USD balance (above the float threshold) is subtracted, not ignored.
- The broker's `interest_charged_amount` (protobuf `debtCash`) is a debit balance, not
  interest charged. It no longer marks a float as pending.

Both changes can only lower the result, which invariant I4 allows.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Final, Literal

from mammon.domain.contracts import (
    FX_RATE_MAX,
    FX_RATE_MIN,
    AccountReviewSnapshot,
    BudgetLimit,
    T1Observation,
)
from mammon.domain.money import ZERO, floor_cent
from mammon.domain.optimizer import Allocation

# Spec 2.1: USD cash below this means a purchase is waiting for the ringgit sweep.
FLOAT_PENDING_BELOW_USD: Final = Decimal("-0.05")
# Spec 2.1: ringgit held back from withdrawal by more than this, with a recent fill.
LOCKED_RINGGIT_LIMIT_MYR: Final = Decimal("5.00")
# Spec 2.1: the implied rate needs a USD total above this to be meaningful.
IMPLIED_FX_MIN_ASSETS_USD: Final = Decimal("1.0")
BNM_FALLBACK_MARKUP: Final = Decimal("1.004")
# F2 rule 3: a ringgit debit up to this size is carried to the next deposit without an alert.
MICRO_DEBIT_MYR: Final = Decimal("5.00")
# Plan 6.15: USD at or above this after the sweep counts as clear.
SWEPT_US_CASH_MIN: Final = Decimal("-0.02")
TOPUP_MARGIN_MYR: Final = Decimal("2.00")
# F2 rule 2: how far `debtCash` may sit from the debit the balances show.
DEBIT_FIELD_TOLERANCE_USD: Final = Decimal("0.02")


class CashFormulaError(ValueError):
    """The cash formula cannot be evaluated from these inputs (a `SCHEMA_DRIFT` halt)."""


# ---------------------------------------------------------------------------
# Exchange rate (spec 2.1 step 1, plan 6.9)
# ---------------------------------------------------------------------------

FxSource = Literal["IMPLIED", "BNM_FALLBACK"]


@dataclass(frozen=True)
class FxChoice:
    rate: Decimal
    source: FxSource


def choose_fx(
    total_assets_usd: Decimal, total_assets_myr: Decimal, bnm_rate: Decimal | None
) -> FxChoice:
    """The broker's implied USDMYR rate, or Bank Negara's rate plus 0.4% as the fallback."""
    if total_assets_usd > IMPLIED_FX_MIN_ASSETS_USD and total_assets_myr > 0:
        return FxChoice(total_assets_myr / total_assets_usd, "IMPLIED")
    if bnm_rate is None or bnm_rate <= 0:
        raise CashFormulaError("no implied rate and no Bank Negara rate to fall back on")
    return FxChoice(bnm_rate * BNM_FALLBACK_MARKUP, "BNM_FALLBACK")


def fx_in_band(rate: Decimal) -> bool:
    """The sanity band of spec 3.2 and gate G10 (bounds excluded, as in the contract)."""
    return FX_RATE_MIN < rate < FX_RATE_MAX


# ---------------------------------------------------------------------------
# Cash (spec 2.1 steps 2 and 3)
# ---------------------------------------------------------------------------


def float_pending(
    *,
    us_cash: Decimal,
    my_cash: Decimal,
    my_avl_withdrawal_cash: Decimal,
    unreconciled_fill_36h: bool,
) -> bool:
    """Spec 2.1 `IsFloatPending`, without its `interest_charged_amount` clause (F2)."""
    if us_cash < FLOAT_PENDING_BELOW_USD:
        return True
    locked = my_cash - my_avl_withdrawal_cash
    return locked > LOCKED_RINGGIT_LIMIT_MYR and unreconciled_fill_36h


def ringgit_term_myr(my_cash: Decimal, myr_net_cash_power: Decimal) -> Decimal:
    """The ringgit that counts as the account's own money.

    A positive balance counts up to what the broker lets it trade (spec 2.1). A negative
    balance is owed, and counts in full against the USD side (F2 rule 3).
    """
    if my_cash < 0:
        return my_cash
    return max(ZERO, min(my_cash, myr_net_cash_power))


def unleveraged_gross_cash(
    *,
    power_usd: Decimal,
    us_cash: Decimal,
    my_cash: Decimal,
    myr_net_cash_power: Decimal,
    frozen_cash_usd: Decimal,
    fx: Decimal,
) -> Decimal:
    """Spec 2.1 `C_gross`, rounded down to the cent and never below zero."""
    if fx <= 0:
        raise CashFormulaError("the exchange rate must be positive")
    own = us_cash + ringgit_term_myr(my_cash, myr_net_cash_power) / fx - frozen_cash_usd
    return max(ZERO, floor_cent(min(power_usd, own)))


def net_deployable(gross_usd: Decimal, safety_buffer_usd: Decimal) -> Decimal:
    """Spec 2.1 `C_net`: gross less the safety buffer, never below zero."""
    return max(ZERO, gross_usd - safety_buffer_usd)


@dataclass(frozen=True)
class UsableCash:
    gross_usd: Decimal
    net_usd: Decimal


def usable_cash(snapshot: AccountReviewSnapshot) -> UsableCash:
    """The cash a plan may use: the lower of the snapshot's figure and this module's formula.

    The frozen contract accepts any gross figure up to spec 2.1's ceiling, which floors a
    ringgit debt at zero. Planning and gates G2 and G9 must use the stricter F2 figure,
    so a debt is never borrowed against the reserve.
    """
    strict = unleveraged_gross_cash(
        power_usd=snapshot.broker_power_usd,
        us_cash=snapshot.us_cash,
        my_cash=snapshot.my_cash,
        myr_net_cash_power=snapshot.myr_net_cash_power,
        frozen_cash_usd=snapshot.frozen_cash_usd,
        fx=snapshot.implied_usdmyr_fx,
    )
    gross = min(snapshot.unleveraged_gross_cash_usd, strict)
    return UsableCash(
        gross, min(snapshot.net_deployable_usd, net_deployable(gross, snapshot.safety_buffer_usd))
    )


def deployable_now(
    *,
    power_usd: Decimal,
    us_cash: Decimal,
    my_cash: Decimal,
    my_avl_withdrawal_cash: Decimal,
    myr_net_cash_power: Decimal,
    frozen_cash_usd: Decimal,
    fx: Decimal,
    safety_buffer_usd: Decimal,
    unreconciled_fill_36h: bool,
) -> Decimal:
    """What may be deployed right now: `C_net`, or zero while a float is pending."""
    if float_pending(
        us_cash=us_cash,
        my_cash=my_cash,
        my_avl_withdrawal_cash=my_avl_withdrawal_cash,
        unreconciled_fill_36h=unreconciled_fill_36h,
    ):
        return ZERO
    gross = unleveraged_gross_cash(
        power_usd=power_usd,
        us_cash=us_cash,
        my_cash=my_cash,
        myr_net_cash_power=myr_net_cash_power,
        frozen_cash_usd=frozen_cash_usd,
        fx=fx,
    )
    return net_deployable(gross, safety_buffer_usd)


# ---------------------------------------------------------------------------
# Deploy budget and reserve (plan 6.9, amendment A10)
# ---------------------------------------------------------------------------

MAX_RESERVE_SHRINKS: Final = 3


def reserve_met(
    gross_usd: Decimal, deployed_usd: Decimal, fees_usd: Decimal, reserve: Decimal
) -> bool:
    """Gate G9: what is left after buying covers the fees and the drift reserve."""
    return gross_usd - deployed_usd >= fees_usd + reserve * deployed_usd


@dataclass(frozen=True)
class DeploymentPlan:
    budget_usd: Decimal
    limited_by: BudgetLimit
    allocation: Allocation
    reserve_met: bool


def plan_deployment(
    *,
    gross_usd: Decimal,
    net_usd: Decimal,
    max_cycle_usd: Decimal,
    drift_reserve: Decimal,
    optimize: Callable[[Decimal], Allocation],
) -> DeploymentPlan:
    """Pick the budget (plan 6.9): the net cash, capped, then shrunk until the reserve holds.

    `optimize` turns a budget into an allocation. The budget shrinks at most three times;
    if the reserve still fails, the plan says so and gate G9 fails.
    """
    limit: BudgetLimit
    if net_usd <= max_cycle_usd:
        budget, limit = floor_cent(net_usd), "NET_CASH"
    else:
        budget, limit = floor_cent(max_cycle_usd), "CYCLE_CAP"
    allocation = optimize(budget)
    for _ in range(MAX_RESERVE_SHRINKS):
        if not allocation.legs or reserve_met(
            gross_usd, allocation.total_usd, allocation.fees_usd, drift_reserve
        ):
            return DeploymentPlan(budget, limit, allocation, True)
        smaller = max(ZERO, floor_cent((gross_usd - allocation.fees_usd) / (1 + drift_reserve)))
        if smaller >= budget:  # the formula cannot help; stop instead of looping
            break
        budget, limit = smaller, "RESERVE"
        allocation = optimize(budget)
    met = not allocation.legs or reserve_met(
        gross_usd, allocation.total_usd, allocation.fees_usd, drift_reserve
    )
    return DeploymentPlan(budget, limit, allocation, met)


# ---------------------------------------------------------------------------
# Settlement (plan 6.15 with the F2 rules)
# ---------------------------------------------------------------------------


def sweep_needed(us_cash_before_usd: Decimal, executed_usd: Decimal, fees_usd: Decimal) -> bool:
    """Plan 6.15: a cycle needs the ringgit sweep when USD cash did not cover the purchase."""
    return us_cash_before_usd < executed_usd + fees_usd


@dataclass(frozen=True)
class SettlementCheck:
    observation: T1Observation
    fpx_topup_required_myr: Decimal  # whole ringgit; zero unless money must be sent
    debit_carried_myr: Decimal  # a micro-debit left for the next deposit (F2 rule 3)


def observe_settlement(
    *, us_cash: Decimal, my_cash: Decimal, fx: Decimal, overdue: bool
) -> SettlementCheck:
    """One 09:05 MYT check while a cycle waits for the sweep (plan 6.15, F2 rules 1, 3, 4).

    - USD still negative and the ringgit covers it: the sweep has not run yet.
    - USD still negative and the ringgit cannot cover it: shortfall.
    - USD clear, ringgit not negative: clean.
    - USD clear, ringgit owed up to RM 5.00: clean; the debit is carried to the next deposit.
    - USD clear, ringgit owed beyond RM 5.00: shortfall.
    Anything not clean by the overdue date is overdue. The debit field is not consulted.
    """
    if fx <= 0:
        raise CashFormulaError("the exchange rate must be positive")
    owed_usd_in_myr = max(ZERO, -us_cash) * fx
    owed_myr = max(ZERO, -my_cash)
    shortfall_myr = max(ZERO, owed_usd_in_myr - max(ZERO, my_cash)) + owed_myr

    if us_cash < SWEPT_US_CASH_MIN:
        state = T1Observation.PENDING if shortfall_myr == 0 else T1Observation.SHORTFALL
    elif owed_myr > MICRO_DEBIT_MYR:
        state = T1Observation.SHORTFALL
    else:
        return SettlementCheck(T1Observation.CLEAN, ZERO, owed_myr)

    topup = ZERO
    if state is T1Observation.SHORTFALL:
        topup = (shortfall_myr + TOPUP_MARGIN_MYR).to_integral_value(rounding=ROUND_CEILING)
    if overdue:
        state = T1Observation.OVERDUE
    return SettlementCheck(state, topup, ZERO)


def debit_field_agrees(
    *, interest_charged_amount_usd: Decimal, us_cash: Decimal, my_cash: Decimal, fx: Decimal
) -> bool | None:
    """F2 rule 2: does `debtCash` match the debit the balances show? None during a float.

    A mismatch is an alert, not a halt, until a normal float has been observed.
    """
    if fx <= 0:
        raise CashFormulaError("the exchange rate must be positive")
    if us_cash < FLOAT_PENDING_BELOW_USD:
        return None  # not yet known what the field shows during a covered float
    expected = max(ZERO, -my_cash) / fx + max(ZERO, -us_cash)
    return abs(interest_charged_amount_usd - expected) <= DEBIT_FIELD_TOLERANCE_USD
