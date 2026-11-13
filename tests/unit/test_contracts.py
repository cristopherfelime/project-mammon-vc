"""Contracts: strictness, shapes and the rules that are not one of the eight invariants.

The invariant rules themselves (buy only, universe, caps, cash) are in tests/invariants.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, get_args
from zoneinfo import ZoneInfo

import pytest
from builders import (
    CYCLE_ID,
    NOW,
    make_leg,
    make_no_action_report,
    make_position,
    make_report,
    make_snapshot,
    plan_a_legs,
)
from pydantic import ValidationError

from mammon.domain.contracts import (
    APPROVED_STATES,
    GATE_FIELDS,
    TARGET_WEIGHTS,
    TRADE_UNIVERSE,
    WATCHLIST_ONLY,
    AccountReviewSnapshot,
    AllowedTradeTicker,
    BotState,
    ContractViolation,
    InterrogationReport,
    Stage,
    T1Observation,
    T1SweepAuditRecord,
    hash_approval_token,
)

D = Decimal


def test_builders_produce_valid_objects() -> None:
    snapshot = make_snapshot()
    report = make_report()
    assert snapshot.net_deployable_usd == D("103.50")
    assert report.is_actionable
    assert report.total_notional_usd == D("103.50")


# --- strictness -------------------------------------------------------------


@pytest.mark.parametrize("bad", [1.5, "1.50", 2, None])
def test_money_must_be_a_decimal(bad: Any) -> None:
    with pytest.raises(ValidationError):
        make_snapshot(us_cash=bad)


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_numbers_are_rejected(bad: str) -> None:
    with pytest.raises(ValidationError):
        make_snapshot(us_cash=D(bad))


@pytest.mark.parametrize(
    "bad",
    [
        datetime(2026, 12, 3, 15, 0),  # noqa: DTZ001 - a naive time is the case under test
        datetime(2026, 12, 3, 23, 0, tzinfo=timezone(timedelta(hours=8))),
    ],
)
def test_times_must_be_aware_utc(bad: datetime) -> None:
    with pytest.raises(ValidationError):
        make_snapshot(captured_at_utc=bad)


def test_a_zero_offset_zone_is_stored_as_plain_utc() -> None:
    london = datetime(2026, 12, 3, 15, 0, tzinfo=ZoneInfo("Europe/London"))
    assert make_snapshot(captured_at_utc=london).captured_at_utc.tzinfo is UTC


def test_validation_errors_do_not_print_the_input() -> None:
    with pytest.raises(ValidationError) as caught:
        make_snapshot(net_deployable_usd=D("999.00"))
    assert "281756400000003003" not in str(caught.value)
    assert "440.64" not in str(caught.value)


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        make_snapshot(surprise=D("1"))


def test_objects_are_immutable() -> None:
    snapshot = make_snapshot()
    with pytest.raises(ValidationError):
        snapshot.us_cash = D("5")  # type: ignore[misc]


def test_enum_fields_need_the_enum_not_its_text() -> None:
    with pytest.raises(ValidationError):
        make_report(exec_channel="MANUAL_CARD")


def test_json_round_trip_gives_an_equal_object() -> None:
    snapshot = make_snapshot()
    report = make_report()
    assert AccountReviewSnapshot.model_validate_json(snapshot.canonical_json()) == snapshot
    assert InterrogationReport.model_validate_json(report.canonical_json()) == report


def test_canonical_json_writes_utc_with_z_and_decimals_as_text() -> None:
    text = make_snapshot().canonical_json()
    assert '"captured_at_utc":"2026-12-03T15:00:00Z"' in text
    assert '"net_deployable_usd":"103.50"' in text


def test_model_copy_skips_validation_and_revalidated_does_not() -> None:
    snapshot = make_snapshot()
    # The pydantic shortcut lets an impossible object exist. This is why revalidated() is there.
    broken = snapshot.model_copy(update={"net_deployable_usd": D("999.00")})
    assert broken.net_deployable_usd == D("999.00")
    with pytest.raises(ValidationError):
        snapshot.revalidated(net_deployable_usd=D("999.00"))
    assert snapshot.revalidated(us_market_rth_open=False).us_market_rth_open is False


def test_revalidated_rejects_an_unknown_field() -> None:
    with pytest.raises(ContractViolation):
        make_snapshot().revalidated(no_such_field=1)


# --- constants and enumerations ----------------------------------------------


def test_trade_universe_is_the_literal_and_nothing_else() -> None:
    assert get_args(AllowedTradeTicker) == TRADE_UNIVERSE
    assert TRADE_UNIVERSE == ("US.IVV", "US.CIBR", "US.ARTY")
    assert set(TARGET_WEIGHTS) == set(TRADE_UNIVERSE)
    assert sum(TARGET_WEIGHTS.values()) == D("1.00")
    assert not set(WATCHLIST_ONLY) & set(TRADE_UNIVERSE)


def test_stage_ladder_is_ordered_and_only_the_top_rung_trades() -> None:
    assert [stage.rank for stage in Stage] == [0, 1, 2, 3]
    assert [stage for stage in Stage if stage.may_place_orders] == [Stage.LIVE_API]
    assert [stage for stage in Stage if not stage.reads_real_account] == [Stage.DEV]
    assert [s for s in Stage if s.posts_actionable_cards] == [Stage.LIVE_MANUAL, Stage.LIVE_API]


def test_bot_state_has_the_ten_states_of_the_plan() -> None:
    assert len(BotState) == 10
    assert BotState.AWAITING_MANUAL_FILL in APPROVED_STATES
    assert BotState.EXECUTING in APPROVED_STATES
    assert len(APPROVED_STATES) == 2


def test_gate_fields_cover_g1_to_g10_and_exist_on_the_report() -> None:
    assert [gate for gate, _ in GATE_FIELDS] == [f"G{n}" for n in range(1, 11)]
    for _, field in GATE_FIELDS:
        assert InterrogationReport.model_fields[field].annotation is bool


# --- position and snapshot ----------------------------------------------------


def test_target_weight_must_be_the_strategy_weight() -> None:
    with pytest.raises(ValidationError):
        make_position("US.IVV", target_weight=D("0.50"))


def test_spread_is_in_basis_points_of_the_ask() -> None:
    position = make_position("US.CIBR", ask_price=D("100.00"), bid_price=D("99.90"))
    assert position.spread_bps == D("10")


def test_the_ask_must_be_positive_and_a_bad_bid_is_left_to_the_gates() -> None:
    with pytest.raises(ValidationError):
        make_position("US.IVV", ask_price=D("0"))
    # A missing bid makes a valid snapshot with a huge spread. Gate G8 then refuses it.
    assert make_position("US.IVV", bid_price=D("0")).spread_bps == D("10000")
    for field in ("bid_price", "prev_close_price"):
        with pytest.raises(ValidationError):
            make_position("US.IVV", **{field: D("-0.01")})


def test_snapshot_needs_the_three_etfs_in_universe_order() -> None:
    positions = make_snapshot().positions
    with pytest.raises(ValidationError):
        make_snapshot(positions=positions[:2])
    with pytest.raises(ValidationError):
        make_snapshot(positions=(positions[1], positions[0], positions[2]))
    assert make_snapshot().position("US.ARTY").code == "US.ARTY"


@pytest.mark.parametrize("rate", ["2.5", "7.0", "0", "12.3"])
def test_exchange_rate_outside_the_sanity_band_is_rejected(rate: str) -> None:
    with pytest.raises(ValidationError):
        make_snapshot(implied_usdmyr_fx=D(rate))


def test_fallback_rate_must_carry_the_bnm_rate() -> None:
    with pytest.raises(ValidationError):
        make_snapshot(fx_source="BNM_FALLBACK", bnm_usdmyr_fx=None)
    assert make_snapshot(fx_source="BNM_FALLBACK").fx_source == "BNM_FALLBACK"


def test_cash_figures_are_whole_cents() -> None:
    with pytest.raises(ValidationError):
        make_snapshot(unleveraged_gross_cash_usd=D("108.001"), net_deployable_usd=D("103.501"))


def test_account_number_is_not_in_the_text_form() -> None:
    snapshot = make_snapshot()
    assert str(snapshot.acc_id) not in repr(snapshot)
    assert str(snapshot.acc_id) not in str(snapshot)


def test_debit_balance_cannot_be_negative() -> None:
    with pytest.raises(ValidationError):
        make_snapshot(interest_charged_amount=D("-0.01"))


# --- leg and report -------------------------------------------------------------


def test_leg_quantity_must_fit_the_channel_precision() -> None:
    assert make_leg("US.IVV", "40.16").qty_fractional == D("0.0548")
    assert make_leg("US.IVV", "40.16", qty_decimals=3).qty_fractional == D("0.054")
    with pytest.raises(ValidationError):
        make_leg("US.IVV", "40.16", qty_fractional=D("0.0548"), qty_decimals=3)
    with pytest.raises(ValidationError):
        make_leg("US.IVV", "40.16", qty_fractional=D("0.05489"))


@pytest.mark.parametrize("qty", ["10.0000", "0.0549", "0.0547", "0.0001"])
def test_leg_quantity_must_be_the_amount_divided_by_the_ask(qty: str) -> None:
    # The broker fills by quantity. 40.16 / 731.68 rounds down to 0.0548; any other
    # quantity would spend a different sum than the one the caps were checked against.
    with pytest.raises(ValidationError):
        make_leg("US.IVV", "40.16", qty_fractional=D(qty))


def test_a_low_ask_cannot_hide_a_quantity_that_is_too_far_from_the_amount() -> None:
    with pytest.raises(ValidationError):
        make_leg("US.IVV", "40.16", qty_fractional=D("1000.0000"), ref_ask_price=D("0.01"))


def test_leg_estimate_cannot_exceed_its_target() -> None:
    with pytest.raises(ValidationError):
        make_leg("US.IVV", "40.16", est_notional_post_trunc_usd=D("40.17"))


def test_leg_total_fee_adds_the_three_estimates() -> None:
    leg = make_leg("US.IVV", "40.16")
    assert leg.est_total_fee_usd == D("0.40") + D("0.2451")


def test_legs_follow_the_universe_order() -> None:
    legs = plan_a_legs()
    with pytest.raises(ValidationError):
        make_report(orders=(legs[1], legs[0], legs[2]))


def test_a_copied_leg_cannot_ride_inside_a_valid_report() -> None:
    # model_copy skips validation. The parent validates its children again, so the
    # impossible leg is caught there.
    legs = plan_a_legs()
    impossible = legs[0].model_copy(update={"side": "SELL", "code": "US.NVDA"})
    with pytest.raises(ValidationError):
        make_report(orders=(impossible, legs[1], legs[2]))
    with pytest.raises(ValidationError):
        make_report().revalidated(orders=(impossible, legs[1], legs[2]))


def test_friction_cannot_be_called_clear_above_the_hard_ceiling() -> None:
    legs = plan_a_legs()
    costly = make_leg("US.IVV", "40.16", est_settlement_fee_usd=D("20.00"))
    with pytest.raises(ValidationError):
        make_report(orders=(costly, legs[1], legs[2]))
    honest = make_report(orders=(costly, legs[1], legs[2]), friction_cap_clear=False)
    assert not honest.is_actionable


def test_equal_amounts_written_differently_give_one_hash() -> None:
    plain = make_report()
    odd = make_report(
        deploy_budget_usd=D("1.035E+2"),
        orders=(
            make_leg("US.IVV", "40.160"),
            make_leg("US.CIBR", "42.23"),
            make_leg("US.ARTY", "21.11"),
        ),
    )
    assert odd.deploy_budget_usd == D("103.50")
    assert odd.canonical_json() == plain.canonical_json()
    assert odd.brief_hash() == plain.brief_hash()


def test_verdict_must_match_the_gates() -> None:
    with pytest.raises(ValidationError):
        make_report(quote_sanity_clear=False, passed_all_gates=True, halt_reason=None)
    failed = make_report(quote_sanity_clear=False)
    assert failed.passed_all_gates is False
    assert not failed.is_actionable
    assert dict(failed.gate_results)["G8"] is False


@pytest.mark.parametrize("mode", ["NO_ACTION", "NO_ACTION_FRICTION_HOLD"])
def test_no_action_reports_carry_no_orders(mode: str) -> None:
    assert make_no_action_report(routing_mode=mode).orders == ()
    with pytest.raises(ValidationError):
        make_report(routing_mode=mode, halt_reason="FRICTION_HOLD")


def test_micro_cash_is_one_ivv_leg() -> None:
    one = (make_leg("US.IVV", "20.00"),)
    report = make_report(
        routing_mode="MICRO_CASH_IVV_100", orders=one, deploy_budget_usd=D("20.00")
    )
    assert report.is_actionable
    with pytest.raises(ValidationError):
        make_report(
            routing_mode="MICRO_CASH_IVV_100",
            orders=(make_leg("US.CIBR", "20.00"),),
            deploy_budget_usd=D("20.00"),
        )


def test_rebalance_needs_at_least_one_leg() -> None:
    with pytest.raises(ValidationError):
        make_report(orders=(), halt_reason="BELOW_MINIMUM")


def test_reason_is_present_exactly_when_the_report_is_not_actionable() -> None:
    with pytest.raises(ValidationError):
        make_report(halt_reason="SOMETHING")
    with pytest.raises(ValidationError):
        make_no_action_report(halt_reason=None)
    with pytest.raises(ValidationError):
        make_no_action_report(halt_reason="not a code")


def test_only_an_actionable_report_can_carry_a_token() -> None:
    token_hash = hash_approval_token("tok_ABCdef123456")
    with pytest.raises(ValidationError):
        make_no_action_report(approval_token_hash=token_hash)
    assert make_report().with_approval_token_hash(token_hash).approval_token_hash == token_hash


@pytest.mark.parametrize(
    "bad",
    [
        "2026-12-03",
        "20261203-7C1E",
        "20261203-7c1",
        "x0261203-7c1e",
        "\u0662\u0660\u0662\u0666\u0661\u0662\u0660\u0663-7c1e",
    ],
)
def test_cycle_id_format(bad: str) -> None:
    with pytest.raises(ValidationError):
        make_report(cycle_id=bad)


def test_approval_token_hash_is_sha256_hex() -> None:
    digest = hash_approval_token("tok_ABCdef123456")
    assert len(digest) == 64
    assert digest == hash_approval_token("tok_ABCdef123456")
    assert digest != hash_approval_token("tok_ABCdef123457")


# --- settlement record ------------------------------------------------------------


def _t1(**overrides: Any) -> T1SweepAuditRecord:
    fields: dict[str, Any] = {
        "cycle_id": CYCLE_ID,
        "audited_at_utc": NOW,
        "post_sweep_us_cash": D("0.00"),
        "post_sweep_my_cash": D("12.40"),
        "post_sweep_my_withdrawable": D("12.40"),
        "interest_charged_amount": D("0"),
        "observation": T1Observation.CLEAN,
        "sweep_cleared_cleanly": True,
        "fpx_topup_required_myr": D("0"),
    }
    fields.update(overrides)
    return T1SweepAuditRecord(**fields)


def test_settlement_record_fields_must_agree() -> None:
    assert _t1().sweep_cleared_cleanly
    pending = _t1(observation=T1Observation.PENDING, sweep_cleared_cleanly=False)
    assert pending.observation is T1Observation.PENDING
    with pytest.raises(ValidationError):
        _t1(observation=T1Observation.PENDING)  # still claims a clean sweep
    with pytest.raises(ValidationError):
        _t1(fpx_topup_required_myr=D("5"))  # clean, yet asks for money
    with pytest.raises(ValidationError):
        _t1(observation=T1Observation.SHORTFALL, sweep_cleared_cleanly=False)  # no amount
    shortfall = _t1(
        observation=T1Observation.SHORTFALL,
        sweep_cleared_cleanly=False,
        post_sweep_my_cash=D("-2.09"),
        fpx_topup_required_myr=D("5"),
    )
    assert shortfall.fpx_topup_required_myr == D("5")


def test_settlement_record_time_is_utc() -> None:
    assert _t1().audited_at_utc.tzinfo is UTC
