"""domain/gates.py: gates G1 to G10, their outcome classes, and the report (plan 6.7, 6.16)."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

import pytest
from builders import CYCLE_ID, NOW, PLAN_A, make_leg, make_position, make_snapshot, plan_a_legs

from mammon.domain.calendar import SessionWindows, UsCalendar, windows
from mammon.domain.contracts import (
    TRADE_UNIVERSE,
    AccountReviewSnapshot,
    CardEntryMode,
    ExecChannel,
    OutcomeClass,
    intents_from_report,
    verify_plan_within_cash,
)
from mammon.domain.gates import (
    MAX_QUOTE_AGE,
    MAX_QUOTE_AGE_MANUAL_AMOUNT,
    CycleFacts,
    GateLimits,
    GateResults,
    build_report,
    evaluate_gates,
    interest_entry_halts,
    quote_age_limit,
)

D = Decimal
LIMITS = GateLimits(
    max_cycle_usd=D("250.00"),
    max_friction=D("0.025"),
    drift_reserve=D("0.015"),
    safety_buffer_usd=D("4.50"),
)


@pytest.fixture(scope="module")
def session_windows() -> SessionWindows:
    session = UsCalendar(date(2026, 1, 1), date(2027, 12, 31)).session(date(2026, 12, 3))
    assert session is not None
    return windows(session, 30)


def gates(
    session_windows: SessionWindows | None,
    snapshot: AccountReviewSnapshot | None = None,
    legs: Any = None,
    **facts: Any,
) -> GateResults:
    return evaluate_gates(
        snapshot or make_snapshot(),
        plan_a_legs() if legs is None else legs,
        session_windows=session_windows,
        now_utc=facts.pop("now", NOW),
        limits=facts.pop("limits", LIMITS),
        require_buffer=facts.pop("require_buffer", True),
        max_quote_age=facts.pop("max_quote_age", MAX_QUOTE_AGE),
        facts=CycleFacts(**facts),
    )


def single_failure(results: GateResults) -> tuple[str, str, OutcomeClass]:
    assert len(results.failures) == 1, results.failures
    failure = results.failures[0]
    return failure.gate, failure.reason, failure.outcome


def snapshot_with_positions(**changes: Any) -> AccountReviewSnapshot:
    positions = tuple(make_position(code, **changes) for code in TRADE_UNIVERSE)
    return make_snapshot(positions=positions)


def test_plan_a_passes_every_gate(session_windows: SessionWindows) -> None:
    results = gates(session_windows)
    assert results.all_passed
    assert results.outcome is None
    assert all(results.report_fields().values())


# --- one test per gate, with its outcome class ------------------------------------------


FITS_A_MICRO_DEBIT = (
    make_leg("US.IVV", "40.16"),
    make_leg("US.CIBR", "42.23"),
    make_leg("US.ARTY", "19.00"),
)


def test_g1_a_usd_float_is_a_wait(session_windows: SessionWindows) -> None:
    # No legs: during a float the planner deploys nothing; the gate alone reports it.
    snap = make_snapshot(
        us_cash=D("-50.00"), unleveraged_gross_cash_usd=D("58.00"), net_deployable_usd=D("53.50")
    )
    assert single_failure(gates(session_windows, snap, ())) == (
        "G1",
        "FLOAT_PENDING",
        OutcomeClass.WAIT,
    )


def test_g1_locked_ringgit_with_a_recent_fill_is_a_wait(session_windows: SessionWindows) -> None:
    snap = make_snapshot(my_avl_withdrawal_cash=D("0"))
    assert gates(session_windows, snap).all_passed
    assert (
        single_failure(gates(session_windows, snap, unreconciled_fill_36h=True))[1]
        == "FLOAT_PENDING"
    )


def test_g2_a_micro_debit_does_not_block(session_windows: SessionWindows) -> None:
    snap = make_snapshot(
        us_cash=D("108.00"),
        my_cash=D("-5.00"),
        my_avl_withdrawal_cash=D("0"),
        myr_net_cash_power=D("0"),
        interest_charged_amount=D("1.2255"),  # the debit field (F2), not interest
    )
    # Legs inside the stricter figure: 108.00 - RM 5.00 / 4.08 = 106.77 gross, 102.27 net.
    assert gates(session_windows, snap, FITS_A_MICRO_DEBIT).all_passed


def test_g2_a_debit_above_five_ringgit_is_a_wait(session_windows: SessionWindows) -> None:
    snap = make_snapshot(
        us_cash=D("108.00"),
        my_cash=D("-5.01"),
        my_avl_withdrawal_cash=D("0"),
        myr_net_cash_power=D("0"),
    )
    assert single_failure(gates(session_windows, snap, FITS_A_MICRO_DEBIT)) == (
        "G2",
        "RINGGIT_DEBIT_ABOVE_LIMIT",
        OutcomeClass.WAIT,
    )


def test_g2_a_plan_above_the_cash_is_a_halt(session_windows: SessionWindows) -> None:
    poorer = make_snapshot(unleveraged_gross_cash_usd=D("100.00"), net_deployable_usd=D("95.50"))
    failures = gates(session_windows, poorer).failures
    assert ("G2", "PLAN_EXCEEDS_CASH", OutcomeClass.HALT) in [
        (f.gate, f.reason, f.outcome) for f in failures
    ]


def _cash_of(gross: Decimal) -> AccountReviewSnapshot:
    """Plan A's account after its cash moved to `gross` (buffer 4.50 as planned)."""
    return make_snapshot(
        unleveraged_gross_cash_usd=gross, net_deployable_usd=max(D("0"), gross - D("4.50"))
    )


def _plan_a_total_and_fees() -> tuple[Decimal, Decimal]:
    legs = plan_a_legs()
    total = sum((leg.target_notional_usd for leg in legs), start=D("0"))
    fees = sum((leg.est_total_fee_usd for leg in legs), start=D("0"))
    return total, fees


def test_g2_legs_planned_from_the_snapshot_must_leave_the_buffer_whole(
    session_windows: SessionWindows,
) -> None:
    # One cent less cash than the plan was made from: the legs no longer fit the net cash.
    failures = gates(session_windows, _cash_of(D("107.99"))).failures
    assert [(f.gate, f.reason) for f in failures] == [("G2", "PLAN_EXCEEDS_CASH")]


def test_g2_approved_legs_may_use_the_buffer_they_were_planned_inside(
    session_windows: SessionWindows,
) -> None:
    # The same cent, and then a dollar, on legs already shown to the owner: the buffer
    # absorbs it. Zero leverage and the reserve still hold, so every gate passes.
    for gross in (D("107.99"), D("107.00")):
        assert gates(session_windows, _cash_of(gross), require_buffer=False).all_passed, gross


def test_g9_still_refuses_approved_legs_that_leave_too_little(
    session_windows: SessionWindows,
) -> None:
    # Legs plus fees still fit the cash (no leverage), but fees and the 1.5% reserve do not.
    total, fees = _plan_a_total_and_fees()
    gross = (total + fees).quantize(D("0.01"), rounding=ROUND_CEILING) + D("0.50")
    assert total + fees <= gross and gross - total < fees + D("0.015") * total
    results = gates(session_windows, _cash_of(gross), require_buffer=False)
    assert single_failure(results) == ("G9", "RESERVE_NOT_MET", OutcomeClass.HALT)


def test_g2_zero_leverage_still_refuses_approved_legs_above_the_cash(
    session_windows: SessionWindows,
) -> None:
    # One cent short of legs plus fees: buying would borrow. G2 fails with or without
    # the buffer clause, and so does G9.
    total, fees = _plan_a_total_and_fees()
    gross = (total + fees).quantize(D("0.01"), rounding=ROUND_FLOOR) - D("0.01")
    for require_buffer in (True, False):
        failures = gates(session_windows, _cash_of(gross), require_buffer=require_buffer).failures
        assert [(f.gate, f.reason, f.outcome) for f in failures] == [
            ("G2", "PLAN_EXCEEDS_CASH", OutcomeClass.HALT),
            ("G9", "RESERVE_NOT_MET", OutcomeClass.HALT),
        ]


def test_g3_a_closed_market_is_a_skip() -> None:
    assert single_failure(gates(None)) == ("G3", "MARKET_CLOSED", OutcomeClass.SKIP)


@pytest.mark.parametrize("minutes", [-330, 400])  # 04:30 and 16:40 New York
def test_g3_outside_the_window_is_a_skip(session_windows: SessionWindows, minutes: int) -> None:
    now = NOW + timedelta(minutes=minutes)
    snap = snapshot_with_positions(quoted_at_utc=now)
    assert single_failure(gates(session_windows, snap, now=now))[:2] == (
        "G3",
        "OUTSIDE_SESSION_WINDOW",
    )


def test_g3_a_market_not_in_regular_hours_is_a_wait(session_windows: SessionWindows) -> None:
    snap = make_snapshot(
        positions=(
            make_position("US.IVV"),
            make_position("US.CIBR", market_state="HALTED"),
            make_position("US.ARTY"),
        )
    )
    assert single_failure(gates(session_windows, snap)) == (
        "G3",
        "MARKET_NOT_LIVE",
        OutcomeClass.WAIT,
    )


@pytest.mark.parametrize(
    ("skew", "passes"), [("60", True), ("-60", True), ("60.1", False), ("-90", False)]
)
def test_g3_clock_skew_beyond_60_seconds_is_a_wait(
    session_windows: SessionWindows, skew: str, passes: bool
) -> None:
    results = gates(session_windows, make_snapshot(clock_skew_seconds=D(skew)))
    assert results.all_passed is passes
    if not passes:
        assert single_failure(results) == ("G3", "CLOCK_SKEW", OutcomeClass.WAIT)


def test_g4_a_leg_below_its_floor_is_a_halt(session_windows: SessionWindows) -> None:
    legs = (make_leg("US.IVV", "5.05"), make_leg("US.CIBR", "42.23"), make_leg("US.ARTY", "21.11"))
    failures = {(f.gate, f.outcome) for f in gates(session_windows, legs=legs).failures}
    assert ("G4", OutcomeClass.HALT) in failures


def test_g5_friction_above_the_cap_is_a_halt(session_windows: SessionWindows) -> None:
    legs = (make_leg("US.IVV", "6.00"), make_leg("US.CIBR", "6.00"), make_leg("US.ARTY", "6.00"))
    failures = {(f.gate, f.reason, f.outcome) for f in gates(session_windows, legs=legs).failures}
    assert ("G5", "FRICTION_ABOVE_CAP", OutcomeClass.HALT) in failures


def test_g7_a_total_above_the_configured_cap_is_a_halt(session_windows: SessionWindows) -> None:
    rich = make_snapshot(
        my_cash=D("2040.00"),
        my_avl_withdrawal_cash=D("2040.00"),
        myr_net_cash_power=D("2040.00"),
        broker_power_usd=D("1000.00"),
        unleveraged_gross_cash_usd=D("500.00"),
        net_deployable_usd=D("495.50"),
    )
    legs = (
        make_leg("US.IVV", "150.00"),
        make_leg("US.CIBR", "100.00"),
        make_leg("US.ARTY", "49.00"),
    )
    assert single_failure(gates(session_windows, rich, legs)) == (
        "G7",
        "ABOVE_CYCLE_CAP",
        OutcomeClass.HALT,
    )


@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        ({"other_cycle_open": True}, "CYCLE_ALREADY_OPEN"),
        ({"approved_this_session": True}, "ALREADY_APPROVED_THIS_SESSION"),
        ({"briefs_this_session": 3}, "BRIEF_LIMIT_REACHED"),
        ({"aborted_this_session": True}, "ABORTED_THIS_SESSION"),
    ],
)
def test_g7_ledger_limits_are_skips(
    session_windows: SessionWindows, facts: dict[str, Any], reason: str
) -> None:
    assert single_failure(gates(session_windows, **facts)) == ("G7", reason, OutcomeClass.SKIP)


def test_g7_the_approved_cycle_itself_is_not_blocked_by_its_own_approval(
    session_windows: SessionWindows,
) -> None:
    assert gates(
        session_windows, approved=True, approved_this_session=True, briefs_this_session=3
    ).all_passed


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"bid_price": D("0")}, "QUOTE_NO_BID"),
        ({"bid_price": D("800.00")}, "QUOTE_CROSSED"),
        ({"bid_price": D("729.00")}, "QUOTE_SPREAD_TOO_WIDE"),  # 36.6 bps on IVV, limit 15
        ({"quoted_at_utc": NOW - timedelta(seconds=61)}, "QUOTE_STALE"),
        ({"prev_close_price": D("0")}, "QUOTE_NO_PREVIOUS_CLOSE"),
        ({"prev_close_price": D("670.00")}, "QUOTE_PRICE_JUMP"),  # ask 9.2% above
    ],
)
def test_g8_insane_quotes_are_a_wait(
    session_windows: SessionWindows, changes: dict[str, Any], reason: str
) -> None:
    positions = (
        make_position("US.IVV", **changes),
        make_position("US.CIBR"),
        make_position("US.ARTY"),
    )
    assert single_failure(gates(session_windows, make_snapshot(positions=positions))) == (
        "G8",
        reason,
        OutcomeClass.WAIT,
    )


def test_g8_the_wider_spread_limit_of_cibr_and_arty(session_windows: SessionWindows) -> None:
    ok = make_position("US.CIBR", bid_price=D("75.12"))  # 58 bps
    wide = make_position("US.CIBR", bid_price=D("75.10"))  # 61 bps
    base = (make_position("US.IVV"), make_position("US.ARTY"))
    assert gates(session_windows, make_snapshot(positions=(base[0], ok, base[1]))).all_passed
    assert not gates(session_windows, make_snapshot(positions=(base[0], wide, base[1]))).all_passed


@pytest.mark.parametrize(
    ("channel", "entry_mode", "expected"),
    [
        (ExecChannel.MANUAL_CARD, CardEntryMode.AMOUNT, MAX_QUOTE_AGE_MANUAL_AMOUNT),
        (ExecChannel.MANUAL_CARD, CardEntryMode.QTY, MAX_QUOTE_AGE),
        (ExecChannel.API, CardEntryMode.AMOUNT, MAX_QUOTE_AGE),
        (ExecChannel.API, CardEntryMode.QTY, MAX_QUOTE_AGE),
    ],
)
def test_quote_age_limit_allows_300s_only_for_manual_amount_cards(
    channel: ExecChannel, entry_mode: CardEntryMode, expected: timedelta
) -> None:
    assert quote_age_limit(channel, entry_mode) == expected


def test_g8_300s_limit_and_bounds_on_evaluate_gates(session_windows: SessionWindows) -> None:
    snap_300 = snapshot_with_positions(quoted_at_utc=NOW - timedelta(seconds=300))
    snap_301 = snapshot_with_positions(quoted_at_utc=NOW - timedelta(seconds=301))
    assert gates(session_windows, snap_300, max_quote_age=MAX_QUOTE_AGE_MANUAL_AMOUNT).all_passed
    assert single_failure(
        gates(session_windows, snap_301, max_quote_age=MAX_QUOTE_AGE_MANUAL_AMOUNT)
    ) == ("G8", "QUOTE_STALE", OutcomeClass.WAIT)
    for bad in (timedelta(0), timedelta(seconds=-1), timedelta(seconds=301)):
        with pytest.raises(ValueError):
            gates(session_windows, max_quote_age=bad)


def test_build_report_scopes_300s_quote_age_to_manual_amount(
    session_windows: SessionWindows,
) -> None:
    stale_180 = snapshot_with_positions(quoted_at_utc=NOW - timedelta(seconds=180))
    stale_301 = snapshot_with_positions(quoted_at_utc=NOW - timedelta(seconds=301))

    ok = build_report(
        stale_180,
        channel=ExecChannel.MANUAL_CARD,
        session_windows=session_windows,
        now_utc=NOW,
        limits=LIMITS,
        facts=CycleFacts(),
        entry_mode=CardEntryMode.AMOUNT,
    )
    assert ok.report.is_actionable

    for channel, entry_mode in (
        (ExecChannel.MANUAL_CARD, CardEntryMode.QTY),
        (ExecChannel.API, CardEntryMode.AMOUNT),
        (ExecChannel.API, CardEntryMode.QTY),
    ):
        failed = build_report(
            stale_180,
            channel=channel,
            session_windows=session_windows,
            now_utc=NOW,
            limits=LIMITS,
            facts=CycleFacts(),
            entry_mode=entry_mode,
        )
        assert not failed.report.is_actionable
        assert failed.report.halt_reason == "QUOTE_STALE"

    too_old = build_report(
        stale_301,
        channel=ExecChannel.MANUAL_CARD,
        session_windows=session_windows,
        now_utc=NOW,
        limits=LIMITS,
        facts=CycleFacts(),
        entry_mode=CardEntryMode.AMOUNT,
    )
    assert not too_old.report.is_actionable
    assert too_old.report.halt_reason == "QUOTE_STALE"


def test_g9_too_little_left_for_fees_and_reserve_is_a_halt(session_windows: SessionWindows) -> None:
    # USD 105.00 gross with the smallest buffer, 4.00: legs of 101.00 leave 4.00. Fees are
    # about 1.75; a 3% drift reserve adds 3.03, so 4.78 is needed and G9 fails while G2
    # (legs plus fees within the cash) still passes.
    snap = make_snapshot(
        my_cash=D("428.40"),
        my_avl_withdrawal_cash=D("428.40"),
        myr_net_cash_power=D("428.40"),
        unleveraged_gross_cash_usd=D("105.00"),
        safety_buffer_usd=D("4.00"),
        net_deployable_usd=D("101.00"),
    )
    legs = (make_leg("US.IVV", "38.00"), make_leg("US.CIBR", "42.00"), make_leg("US.ARTY", "21.00"))
    assert gates(session_windows, snap, legs).all_passed  # with the default 1.5% reserve
    wide = GateLimits(
        max_cycle_usd=D("250.00"),
        max_friction=D("0.025"),
        drift_reserve=D("0.03"),
        safety_buffer_usd=D("4.00"),
    )
    assert single_failure(gates(session_windows, snap, legs, limits=wide)) == (
        "G9",
        "RESERVE_NOT_MET",
        OutcomeClass.HALT,
    )


def test_g10_a_rate_far_from_bank_negara_is_a_wait(session_windows: SessionWindows) -> None:
    snap = make_snapshot(bnm_usdmyr_fx=D("4.20"))  # 4.08 is 2.9% below
    assert single_failure(gates(session_windows, snap)) == (
        "G10",
        "FX_MISMATCH_BNM",
        OutcomeClass.WAIT,
    )
    assert gates(session_windows, make_snapshot(bnm_usdmyr_fx=None)).all_passed


def test_the_worst_outcome_wins_and_names_its_reason(session_windows: SessionWindows) -> None:
    results = gates(
        session_windows, make_snapshot(clock_skew_seconds=D("90")), other_cycle_open=True
    )
    assert results.outcome is OutcomeClass.WAIT
    assert results.first_reason == "CLOCK_SKEW"


def test_limits_refuse_a_friction_cap_above_the_ceiling() -> None:
    with pytest.raises(ValueError):
        GateLimits(
            max_cycle_usd=D("250"),
            max_friction=D("0.03"),
            drift_reserve=D("0.015"),
            safety_buffer_usd=D("4.50"),
        )


# --- the report -------------------------------------------------------------------------


def report(
    session_windows: SessionWindows, snapshot: AccountReviewSnapshot | None = None, **facts: Any
) -> Any:
    return build_report(
        snapshot or make_snapshot(),
        channel=ExecChannel.MANUAL_CARD,
        session_windows=session_windows,
        now_utc=NOW,
        limits=LIMITS,
        facts=CycleFacts(**facts),
    )


def test_fixture_a_gives_an_actionable_report(session_windows: SessionWindows) -> None:
    result = report(session_windows)
    r = result.report
    assert r.is_actionable
    assert result.outcome is None
    assert r.cycle_id == CYCLE_ID
    assert r.deploy_budget_usd == D("103.50")
    assert r.budget_limited_by == "NET_CASH"
    assert {leg.code: str(leg.target_notional_usd) for leg in r.orders} == PLAN_A
    assert r.total_est_fee_usd == D("1.7653")
    assert r.friction_ratio_pct == D("1.71")
    assert r.approve_by_utc == session_windows.approve_by_utc
    # The report feeds the frozen contracts downstream.
    verify_plan_within_cash(make_snapshot(), r)
    assert len(intents_from_report(r)) == 3


def test_a_pending_float_gives_no_legs_and_a_wait(session_windows: SessionWindows) -> None:
    snap = make_snapshot(us_cash=D("-50.00"))
    result = report(session_windows, snap)
    assert not result.report.orders
    assert result.report.halt_reason == "FLOAT_PENDING"
    assert result.outcome is OutcomeClass.WAIT


def test_too_little_cash_is_a_silent_skip(session_windows: SessionWindows) -> None:
    small = make_snapshot(
        my_cash=D("38.76"), my_avl_withdrawal_cash=D("38.76"), myr_net_cash_power=D("38.76"),
        unleveraged_gross_cash_usd=D("9.50"), net_deployable_usd=D("5.00"),
    )  # fmt: skip
    result = report(session_windows, small)
    assert result.report.routing_mode == "NO_ACTION"
    assert result.report.halt_reason == "BELOW_MINIMUM"
    assert result.outcome is OutcomeClass.SKIP


def test_a_friction_hold_is_a_silent_skip(session_windows: SessionWindows) -> None:
    held = make_snapshot(
        my_cash=D("67.32"), my_avl_withdrawal_cash=D("67.32"), myr_net_cash_power=D("67.32"),
        unleveraged_gross_cash_usd=D("16.50"), net_deployable_usd=D("12.00"),
    )  # fmt: skip
    result = report(session_windows, held)
    assert result.report.routing_mode == "NO_ACTION_FRICTION_HOLD"
    assert result.report.halt_reason == "FRICTION_HOLD"
    assert result.outcome is OutcomeClass.SKIP


def test_the_api_channel_plans_three_decimal_quantities(session_windows: SessionWindows) -> None:
    result = build_report(
        make_snapshot(),
        channel=ExecChannel.API,
        session_windows=session_windows,
        now_utc=NOW,
        limits=LIMITS,
        facts=CycleFacts(),
    )
    assert {leg.qty_decimals for leg in result.report.orders} == {3}


def test_a_buffer_mismatch_is_refused(session_windows: SessionWindows) -> None:
    with pytest.raises(ValueError):
        build_report(
            make_snapshot(),
            channel=ExecChannel.MANUAL_CARD,
            session_windows=session_windows,
            now_utc=NOW,
            limits=GateLimits(
                max_cycle_usd=D("250"),
                max_friction=D("0.025"),
                drift_reserve=D("0.015"),
                safety_buffer_usd=D("4.00"),
            ),
            facts=CycleFacts(),
        )


# --- interest (F2 rule 5) ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "carried", "halts"),
    [
        ("0.01", True, False),
        ("0.05", True, False),
        ("0.06", True, True),
        ("0.01", False, True),  # interest with no debit carried always halts
    ],
)
def test_a_small_interest_entry_is_a_notice_only_with_a_carried_micro_debit(
    amount: str, carried: bool, halts: bool
) -> None:
    assert interest_entry_halts(D(amount), micro_debit_carried=carried) is halts


def test_an_interest_entry_must_be_positive() -> None:
    with pytest.raises(ValueError):
        interest_entry_halts(D("0"), micro_debit_carried=True)


# --- review findings M1, L2, L3 ----------------------------------------------------------


def test_the_report_plans_inside_the_stricter_cash_figure(session_windows: SessionWindows) -> None:
    # The snapshot says 108.00 gross / 103.50 net while RM 5.00 is owed. The budget must
    # come from 106.77 / 102.27, and the reserve must hold against 106.77.
    snap = make_snapshot(
        us_cash=D("108.00"),
        my_cash=D("-5.00"),
        my_avl_withdrawal_cash=D("0"),
        myr_net_cash_power=D("0"),
    )
    r = report(session_windows, snap).report
    assert r.is_actionable
    assert r.deploy_budget_usd <= D("102.27")
    assert (
        D("106.77") - r.total_notional_usd
        >= r.total_est_fee_usd + D("0.015") * r.total_notional_usd
    )


def test_the_gates_refuse_legs_that_only_fit_the_looser_figure(
    session_windows: SessionWindows,
) -> None:
    snap = make_snapshot(
        us_cash=D("108.00"),
        my_cash=D("-5.00"),
        my_avl_withdrawal_cash=D("0"),
        myr_net_cash_power=D("0"),
    )
    failures = {(f.gate, f.reason) for f in gates(session_windows, snap).failures}  # plan A: 103.50
    assert ("G2", "PLAN_EXCEEDS_CASH") in failures


@pytest.mark.parametrize(
    "changes",
    [
        {"max_cycle_usd": D("1000.01")},
        {"max_cycle_usd": D("4.99")},
        {"drift_reserve": D("0")},
        {"drift_reserve": D("0.11")},
        {"safety_buffer_usd": D("3.99")},
        {"safety_buffer_usd": D("4.66")},
    ],
)
def test_limits_outside_their_bounds_are_refused(changes: dict[str, Decimal]) -> None:
    fields = {
        "max_cycle_usd": D("250.00"),
        "max_friction": D("0.025"),
        "drift_reserve": D("0.015"),
        "safety_buffer_usd": D("4.50"),
    }
    fields.update(changes)
    with pytest.raises(ValueError):
        GateLimits(**fields)


def test_an_approved_cycle_implies_an_approval_this_session() -> None:
    with pytest.raises(ValueError):
        CycleFacts(approved=True)
    with pytest.raises(ValueError):
        CycleFacts(briefs_this_session=-1)
