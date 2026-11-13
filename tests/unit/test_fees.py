"""domain/fees.py: fee model v1 `MY-US-2026-11` and its audit (plan 6.10, probe P8)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from mammon.domain.fees import (
    FEE_MODEL_V1,
    FeeAudit,
    cycle_missed,
    estimate_leg_fees,
    estimate_order_fees,
    fee_model_drifted,
)

D = Decimal
FX = D("4.08")


def test_the_version_is_named() -> None:
    assert FEE_MODEL_V1.version == "MY-US-2026-11"


@pytest.mark.parametrize(
    ("amount", "qty", "platform", "total"),
    [
        ("30.00", "0.3970", "0.30", "0.5451"),  # fixture A, one CIBR leg
        ("40.16", "0.0548", "0.40", "0.6451"),
        ("9.45", "0.1431", "0.10", "0.3451"),
        ("128.07", "0.1750", "0.99", "1.2351"),  # the platform fee is capped at 0.99
        ("5.10", "0.0069", "0.06", "0.3051"),
    ],
)
def test_orders_under_one_share(amount: str, qty: str, platform: str, total: str) -> None:
    fees = estimate_order_fees(D(amount), D(qty), FX)
    assert fees.commission_usd == 0
    assert fees.settlement_usd == 0
    assert fees.platform_usd == D(platform)
    assert fees.stamp_myr == 1
    assert fees.stamp_usd == D("0.2451")
    assert fees.total_usd == D(total)


def test_an_order_of_one_share_or_more_pays_the_standard_tier() -> None:
    fees = estimate_order_fees(D("75.56"), D("1.0000"), FX)
    assert fees.platform_usd == D("0.99")
    assert fees.commission_usd == D("0.03")  # 0.0003 x 75.56 = 0.0227, up to the cent
    assert fees.settlement_usd == D("0.01")  # the lower of 0.76 and 0.003003 x 1, up
    assert fees.platform_plus_commission_usd == D("1.02")
    assert fees.total_usd == D("1.2751")


def test_the_commission_has_a_one_cent_minimum() -> None:
    assert estimate_order_fees(D("10.00"), D("2.0000"), FX).commission_usd == D("0.01")


def test_stamp_duty_counts_each_started_thousand_ringgit() -> None:
    # USD 245.10 at 4.08 is RM 1000.008: two thousands started, RM 2.
    assert estimate_order_fees(D("245.09"), D("0.3"), FX).stamp_myr == 1
    assert estimate_order_fees(D("245.10"), D("0.3"), FX).stamp_myr == 2


def test_stamp_duty_is_capped_at_200_ringgit() -> None:
    assert estimate_order_fees(D("1000000"), D("2000"), FX).stamp_myr == 200


@pytest.mark.parametrize(
    ("amount", "qty", "fx"), [("0", "0.1", "4.08"), ("10", "0", "4.08"), ("10", "0.1", "0")]
)
def test_nonsense_inputs_are_refused(amount: str, qty: str, fx: str) -> None:
    with pytest.raises(ValueError):
        estimate_order_fees(D(amount), D(qty), D(fx))


def test_a_lower_actual_fee_is_reported_but_never_counts_toward_drift() -> None:
    # Probe P8: orders of one share or more were charged USD 0.04 below the model.
    audit = FeeAudit(estimate_usd=D("1.2751"), actual_usd=D("1.2351"))
    assert audit.difference_usd == D("-0.0400")
    assert audit.reported
    assert not audit.counts_toward_drift


def test_a_higher_actual_fee_counts_toward_drift() -> None:
    audit = FeeAudit(estimate_usd=D("0.6451"), actual_usd=D("0.6700"))
    assert audit.reported
    assert audit.counts_toward_drift


def test_a_small_difference_is_neither_reported_nor_counted() -> None:
    audit = FeeAudit(estimate_usd=D("0.6451"), actual_usd=D("0.6651"))
    assert not audit.reported
    assert not audit.counts_toward_drift


def test_two_cycles_in_a_row_with_a_miss_is_drift() -> None:
    miss = (FeeAudit(D("0.50"), D("0.60")),)
    clean = (FeeAudit(D("0.50"), D("0.50")),)
    assert cycle_missed(miss)
    assert not cycle_missed(clean)
    assert fee_model_drifted(True, True)
    assert not fee_model_drifted(True, False)
    assert not fee_model_drifted(False, True)


# --- review finding M2: the estimate covers what the fill can turn out to be -------------


def test_a_leg_just_under_one_share_is_priced_at_the_standard_tier() -> None:
    # CIBR 75.50 at ask 75.56 is 0.9992 shares at the ask, but a fill 0.3% lower buys
    # 1.0022 shares and pays 0.99 platform plus commission and settlement.
    fees = estimate_leg_fees(D("75.50"), D("75.56"), 4, FX)
    assert fees.platform_usd == D("0.99")
    assert fees.commission_usd == D("0.03")
    assert fees.total_usd >= estimate_order_fees(D("75.50"), D("1.0022"), FX).total_usd


def test_a_leg_well_under_one_share_keeps_the_fractional_tier() -> None:
    fees = estimate_leg_fees(D("42.23"), D("75.56"), 4, FX)
    assert fees == estimate_order_fees(D("42.23"), D("0.5588"), FX)


def test_stamp_duty_is_counted_at_a_rate_one_percent_higher() -> None:
    # USD 245.00 at 4.08 is RM 999.60: one band at the implied rate, two at 1% above it.
    assert estimate_order_fees(D("245.00"), D("0.3"), FX).stamp_myr == 1
    assert estimate_leg_fees(D("245.00"), D("731.68"), 4, FX).stamp_myr == 2


def test_a_negative_stamp_margin_is_refused() -> None:
    with pytest.raises(ValueError):
        estimate_order_fees(D("10"), D("0.1"), FX, stamp_fx_margin=D("-0.01"))
