"""Fee model v1, `MY-US-2026-11` (plan 6.10, amendment A12).

The broker only quotes fees for orders that exist, so a plan is priced with this model.
Every item rounds up: the estimate may overstate a fee, never understate it, because the
zero-leverage rule spends the estimate.

Calibration (probe P8, 2026-11-13): 11 of 11 past orders under one share matched within
USD 0.01. The 2 orders of one share or more were charged USD 0.04 less than this model,
with commission, settlement and CAT all zero. The model keeps those items: an estimate
above the real fee is safe, one below is not. The audit therefore counts only fees ABOVE
the estimate toward `FEE_MODEL_DRIFT`; fees below it are reported and nothing more.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Final

from mammon.domain.money import ZERO, ceil_cent, ceil_places, trunc_qty


@dataclass(frozen=True)
class FeeModel:
    """Parameters of one fee schedule. A new schedule is a new version string."""

    version: str
    fractional_platform_rate: Decimal  # under one share: platform fee as a share of the amount
    platform_fee_cap_usd: Decimal  # ... capped here
    whole_share_platform_usd: Decimal  # one share or more: a flat platform fee
    commission_rate: Decimal  # one share or more
    commission_min_usd: Decimal
    settlement_rate: Decimal  # settlement and CAT: the lower of a share of the amount ...
    settlement_per_share_usd: Decimal  # ... and a fee per share
    stamp_myr_per_thousand: Decimal  # Malaysian stamp duty per RM 1,000 or part of it
    stamp_cap_myr: Decimal


FEE_MODEL_V1: Final = FeeModel(
    version="MY-US-2026-11",
    fractional_platform_rate=Decimal("0.0099"),
    platform_fee_cap_usd=Decimal("0.99"),
    whole_share_platform_usd=Decimal("0.99"),
    commission_rate=Decimal("0.0003"),
    commission_min_usd=Decimal("0.01"),
    settlement_rate=Decimal("0.01"),
    settlement_per_share_usd=Decimal("0.003003"),
    stamp_myr_per_thousand=Decimal("1"),
    stamp_cap_myr=Decimal("200"),
)

# Stamp duty is charged in ringgit; its USD figure is rounded up to this many places.
STAMP_USD_PLACES: Final = 4


@dataclass(frozen=True)
class FeeEstimate:
    """Estimated fees of one buy order, in USD unless named otherwise."""

    commission_usd: Decimal
    platform_usd: Decimal  # platform fee only
    settlement_usd: Decimal  # settlement plus CAT
    stamp_myr: Decimal
    stamp_usd: Decimal

    @property
    def platform_plus_commission_usd(self) -> Decimal:
        """The figure `ProposedOrderLeg.est_platform_fee_usd` carries."""
        return self.platform_usd + self.commission_usd

    @property
    def total_usd(self) -> Decimal:
        return self.commission_usd + self.platform_usd + self.settlement_usd + self.stamp_usd


def estimate_order_fees(
    amount_usd: Decimal,
    qty: Decimal,
    fx: Decimal,
    model: FeeModel = FEE_MODEL_V1,
    *,
    stamp_fx_margin: Decimal = ZERO,
) -> FeeEstimate:
    """Fees of one buy order of `qty` shares worth `amount_usd`, at USDMYR `fx` (plan 6.10).

    Pass the planned amount, not the truncated one: every item grows with the amount, so
    the larger figure gives the larger, safer estimate. `stamp_fx_margin` counts the
    ringgit thousands at a rate that much higher, since the broker's own rate decides
    which RM 1,000 band the order falls in.
    """
    if amount_usd <= 0 or qty <= 0 or fx <= 0:
        raise ValueError("amount, quantity and rate must all be positive")
    if qty < 1:
        commission = ZERO
        platform = min(
            model.platform_fee_cap_usd, ceil_cent(model.fractional_platform_rate * amount_usd)
        )
        settlement = ZERO
    else:
        commission = max(model.commission_min_usd, ceil_cent(model.commission_rate * amount_usd))
        platform = model.whole_share_platform_usd
        settlement = min(
            ceil_cent(model.settlement_rate * amount_usd),
            ceil_cent(model.settlement_per_share_usd * qty),
        )
    if stamp_fx_margin < 0:
        raise ValueError("the stamp-duty rate margin cannot be negative")
    ringgit = amount_usd * fx * (1 + stamp_fx_margin)
    thousands = (ringgit / 1000).to_integral_value(rounding=ROUND_CEILING)
    stamp_myr = min(model.stamp_cap_myr, thousands * model.stamp_myr_per_thousand)
    stamp_usd = ceil_places(stamp_myr / fx, STAMP_USD_PLACES)
    return FeeEstimate(commission, platform, settlement, stamp_myr, stamp_usd)


# A fill may come in up to this factor below the ask (spec 2.3's 50 bps allowance).
FILL_SLIPPAGE_ALLOWANCE: Final = Decimal("1.005")
# The broker's conversion rate ran 0.31% to 0.72% above Bank Negara's (probe U4).
STAMP_FX_MARGIN: Final = Decimal("0.01")


def estimate_leg_fees(
    amount_usd: Decimal,
    ask: Decimal,
    qty_decimals: int,
    fx: Decimal,
    model: FeeModel = FEE_MODEL_V1,
) -> FeeEstimate:
    """The plan-time estimate for one leg: the dearer of what the fill can turn out to be.

    In the app's Amount mode the quantity is the amount divided by the FILL price. A leg
    just under one share at the ask becomes one share or more if the fill comes in a
    little lower, and then pays the standard tier. Both quantities are priced and the
    higher estimate is kept, with stamp duty counted at a rate 1% above `fx`.
    """
    at_ask = trunc_qty(amount_usd, ask, qty_decimals)
    lower_fill = trunc_qty(amount_usd, ask / FILL_SLIPPAGE_ALLOWANCE, qty_decimals)
    estimates = [
        estimate_order_fees(amount_usd, qty, fx, model, stamp_fx_margin=STAMP_FX_MARGIN)
        for qty in (at_ask, lower_fill)
        if qty > 0
    ]
    if not estimates:
        raise ValueError("the amount does not buy the smallest quantity at this ask")
    return max(estimates, key=lambda estimate: estimate.total_usd)


# ---------------------------------------------------------------------------
# Audit: estimate against what the broker charged (plan 6.10)
# ---------------------------------------------------------------------------

FEE_MISS_TOLERANCE_USD: Final = Decimal("0.02")


@dataclass(frozen=True)
class FeeAudit:
    """One filled order: the estimate against the broker's `order_fee_query` total."""

    estimate_usd: Decimal
    actual_usd: Decimal

    @property
    def difference_usd(self) -> Decimal:
        """Actual minus estimate: positive when the broker charged more than planned."""
        return self.actual_usd - self.estimate_usd

    @property
    def reported(self) -> bool:
        """A miss larger than USD 0.02 either way is shown in the cycle summary."""
        return abs(self.difference_usd) > FEE_MISS_TOLERANCE_USD

    @property
    def counts_toward_drift(self) -> bool:
        """Only an under-estimate threatens the cash rule, so only it counts toward a halt."""
        return self.difference_usd > FEE_MISS_TOLERANCE_USD


def cycle_missed(audits: tuple[FeeAudit, ...]) -> bool:
    """A cycle misses when any of its orders cost more than estimated beyond the tolerance."""
    return any(audit.counts_toward_drift for audit in audits)


def fee_model_drifted(previous_cycle_missed: bool, this_cycle_missed: bool) -> bool:
    """Two cycles in a row with a miss is a `FEE_MODEL_DRIFT` halt (plan 6.10)."""
    return previous_cycle_missed and this_cycle_missed
