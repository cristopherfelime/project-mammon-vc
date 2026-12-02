"""Gates G1 to G10 and the interrogation report (plan 6.7, 6.16, amendments A5, A11).

Every gate must pass before a brief is posted, again when Approve is pressed, and (API
channel) again right before submission. A failing gate carries a reason code and an
outcome class:

- SKIP: nothing to do today (closed, outside the window, already done today).
- WAIT: an outside condition that clears by itself (quotes, rate, clock, a float).
- HALT: something planning should have made impossible, or that needs the owner's eyes.

`build_report` assembles the frozen `InterrogationReport` from a snapshot. It is pure: the
workflows supply the snapshot, the session, the time and the ledger facts.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from mammon.domain.calendar import SessionWindows, in_review_window
from mammon.domain.cash import (
    MICRO_DEBIT_MYR,
    float_pending,
    fx_in_band,
    plan_deployment,
    reserve_met,
    usable_cash,
)
from mammon.domain.contracts import (
    GATE_FIELDS,
    HARD_CYCLE_CEILING_USD,
    MAX_FRICTION_CEILING,
    MAX_LEGS,
    MIN_ORDER_USD,
    SAFETY_BUFFER_MAX_USD,
    SAFETY_BUFFER_MIN_USD,
    TRADE_UNIVERSE,
    AccountReviewSnapshot,
    AllowedTradeTicker,
    CardEntryMode,
    ExecChannel,
    InterrogationReport,
    OutcomeClass,
    ProposedOrderLeg,
)
from mammon.domain.fees import FEE_MODEL_V1, FeeModel
from mammon.domain.money import ZERO, ceil_cent
from mammon.domain.optimizer import Allocation, min_leg_usd, optimize

LIVE_MARKET_STATE: Final = "AFTERNOON"  # the broker's word for US regular hours (plan 6.8)
MAX_CLOCK_SKEW: Final = Decimal(60)  # seconds (G3)
MAX_QUOTE_AGE: Final = timedelta(seconds=60)  # G8
MAX_QUOTE_AGE_MANUAL_AMOUNT: Final = timedelta(seconds=300)  # G8 (WP-11)
MAX_SPREAD_BPS: Final[dict[AllowedTradeTicker, Decimal]] = {
    "US.IVV": Decimal(15),
    "US.CIBR": Decimal(60),
    "US.ARTY": Decimal(60),
}
MAX_JUMP_FROM_PREV_CLOSE: Final = Decimal("0.08")  # G8
MAX_FX_GAP_FROM_BNM: Final = Decimal("0.02")  # G10
MAX_BRIEFS_PER_SESSION: Final = 3  # G7
# F2 rule 5: an interest entry this small is a notice when a micro-debit was carried.
INTEREST_NOTICE_LIMIT_MYR: Final = Decimal("0.05")
MAX_DRIFT_RESERVE: Final = Decimal("0.10")

_SEVERITY: Final = {OutcomeClass.SKIP: 0, OutcomeClass.WAIT: 1, OutcomeClass.HALT: 2}


@dataclass(frozen=True)
class GateLimits:
    """The configured limits gates use (from `Settings`; domain cannot import config)."""

    max_cycle_usd: Decimal
    max_friction: Decimal
    drift_reserve: Decimal
    safety_buffer_usd: Decimal

    def __post_init__(self) -> None:
        # Settings bound these already; the domain does not rely on that.
        if not MIN_ORDER_USD <= self.max_cycle_usd <= HARD_CYCLE_CEILING_USD:
            raise ValueError("max_cycle_usd must be between USD 5 and the hard ceiling")
        if not ZERO < self.max_friction <= MAX_FRICTION_CEILING:
            raise ValueError("max_friction must be above 0 and at most the 2.5% ceiling")
        if not ZERO < self.drift_reserve <= MAX_DRIFT_RESERVE:
            raise ValueError("drift_reserve must be above 0 and at most 10%")
        if not SAFETY_BUFFER_MIN_USD <= self.safety_buffer_usd <= SAFETY_BUFFER_MAX_USD:
            raise ValueError("safety_buffer_usd must be within the spec's 4.00 to 4.65")


@dataclass(frozen=True)
class CycleFacts:
    """What the ledger knows about today, for gates G1 and G7.

    `approved` must come from the ledger's state of this cycle, never from a button
    payload: it extends the window to `execute_by` and lifts the per-session brief limits.
    """

    other_cycle_open: bool = False
    approved_this_session: bool = False
    briefs_this_session: int = 0
    aborted_this_session: bool = False
    unreconciled_fill_36h: bool = False
    approved: bool = False  # this cycle is approved: the window runs to `execute_by`

    def __post_init__(self) -> None:
        if self.approved and not self.approved_this_session:
            raise ValueError("an approved cycle means this session has an approval")
        if self.briefs_this_session < 0:
            raise ValueError("a brief count cannot be negative")


@dataclass(frozen=True)
class GateFailure:
    gate: str
    reason: str
    outcome: OutcomeClass


@dataclass(frozen=True)
class GateResults:
    failures: tuple[GateFailure, ...]

    def passed(self, gate: str) -> bool:
        return all(failure.gate != gate for failure in self.failures)

    @property
    def all_passed(self) -> bool:
        return not self.failures

    @property
    def outcome(self) -> OutcomeClass | None:
        """The most severe class among the failures; None when every gate passed."""
        if not self.failures:
            return None
        return max((f.outcome for f in self.failures), key=_SEVERITY.__getitem__)

    @property
    def first_reason(self) -> str | None:
        """The reason of the most severe failure, earliest gate first."""
        worst = self.outcome
        if worst is None:
            return None
        return next(f.reason for f in self.failures if f.outcome is worst)

    def report_fields(self) -> dict[str, bool]:
        return {field: self.passed(gate) for gate, field in GATE_FIELDS}


def quote_age_limit(
    channel: ExecChannel, entry_mode: CardEntryMode = CardEntryMode.QTY
) -> timedelta:
    """G8 quote-age limit: 300 s strictly for manual amount cards (WP-11), 60 s otherwise."""
    if channel is ExecChannel.MANUAL_CARD and entry_mode is CardEntryMode.AMOUNT:
        return MAX_QUOTE_AGE_MANUAL_AMOUNT
    return MAX_QUOTE_AGE


def evaluate_gates(
    snapshot: AccountReviewSnapshot,
    legs: Sequence[ProposedOrderLeg],
    *,
    session_windows: SessionWindows | None,
    now_utc: datetime,
    limits: GateLimits,
    facts: CycleFacts,
    require_buffer: bool = True,
    max_quote_age: timedelta = MAX_QUOTE_AGE,
) -> GateResults:
    """Run G1 to G10 on a snapshot and a set of legs (plan 6.7).

    `require_buffer` is True for legs planned from this snapshot: they must fit inside
    the net cash, which leaves the safety buffer whole. It is False only when legs the
    owner was shown are checked again on a later snapshot (6.13 step 1). Their buffer was
    set aside when they were planned, and it is there to absorb small moves in prices and
    the exchange rate since then, so it is not demanded a second time. Zero leverage
    (legs plus fees within the gross cash) and the reserve of G9 hold either way.
    """
    if not timedelta(0) < max_quote_age <= MAX_QUOTE_AGE_MANUAL_AMOUNT:
        raise ValueError("max_quote_age must be positive and at most 300 seconds")
    failures: list[GateFailure] = []

    def fail(gate: str, reason: str, outcome: OutcomeClass) -> None:
        failures.append(GateFailure(gate, reason, outcome))

    total = sum((leg.target_notional_usd for leg in legs), start=ZERO)
    fees = sum((leg.est_total_fee_usd for leg in legs), start=ZERO)
    cash = usable_cash(snapshot)  # the stricter F2 figure, never more than the snapshot's

    # G1 float clear: the spec's IsFloatPending, without the debit field (F2).
    if float_pending(
        us_cash=snapshot.us_cash,
        my_cash=snapshot.my_cash,
        my_avl_withdrawal_cash=snapshot.my_avl_withdrawal_cash,
        unreconciled_fill_36h=facts.unreconciled_fill_36h,
    ):
        fail("G1", "FLOAT_PENDING", OutcomeClass.WAIT)

    # G2 zero leverage: the plan fits in the account's own cash, and no ringgit debt
    # beyond a micro-debit is outstanding (F2 rules 3 and 4).
    if snapshot.my_cash < -MICRO_DEBIT_MYR:
        fail("G2", "RINGGIT_DEBIT_ABOVE_LIMIT", OutcomeClass.WAIT)
    eats_buffer = require_buffer and total > cash.net_usd
    if eats_buffer or total + fees > cash.gross_usd:
        fail("G2", "PLAN_EXCEEDS_CASH", OutcomeClass.HALT)

    # G3 session: the window, the live state of all three ETFs, and the clock.
    if session_windows is None:
        fail("G3", "MARKET_CLOSED", OutcomeClass.SKIP)
    elif not in_review_window(now_utc, session_windows, approved=facts.approved):
        fail("G3", "OUTSIDE_SESSION_WINDOW", OutcomeClass.SKIP)
    if any(p.market_state != LIVE_MARKET_STATE for p in snapshot.positions):
        fail("G3", "MARKET_NOT_LIVE", OutcomeClass.WAIT)
    if abs(snapshot.clock_skew_seconds) > MAX_CLOCK_SKEW:
        fail("G3", "CLOCK_SKEW", OutcomeClass.WAIT)

    # G4 minimum order: every leg at least its truncation-safe floor for its channel.
    if any(
        leg.target_notional_usd < min_leg_usd(leg.ref_ask_price, leg.qty_decimals) for leg in legs
    ):
        fail("G4", "LEG_BELOW_FLOOR", OutcomeClass.HALT)

    # G5 friction: estimated fees at most the configured share of the amount.
    if legs and fees > limits.max_friction * total:
        fail("G5", "FRICTION_ABOVE_CAP", OutcomeClass.HALT)

    # G6 universe: the contract already makes other orders unrepresentable; checked anyway.
    codes = [leg.code for leg in legs]
    if (
        len(codes) > MAX_LEGS
        or len(set(codes)) != len(codes)
        or any(code not in TRADE_UNIVERSE for code in codes)
        or any(
            (leg.side, leg.order_type, leg.session, leg.time_in_force)
            != ("BUY", "MARKET", "RTH", "DAY")
            for leg in legs
        )
    ):
        fail("G6", "OUTSIDE_UNIVERSE", OutcomeClass.HALT)

    # G7 caps: the configured cycle cap, one cycle at a time, one approval per session,
    # at most three briefs per session, nothing after an Abort.
    if total > limits.max_cycle_usd:
        fail("G7", "ABOVE_CYCLE_CAP", OutcomeClass.HALT)
    if facts.other_cycle_open:
        fail("G7", "CYCLE_ALREADY_OPEN", OutcomeClass.SKIP)
    if facts.approved_this_session and not facts.approved:
        fail("G7", "ALREADY_APPROVED_THIS_SESSION", OutcomeClass.SKIP)
    if facts.briefs_this_session >= MAX_BRIEFS_PER_SESSION and not facts.approved:
        fail("G7", "BRIEF_LIMIT_REACHED", OutcomeClass.SKIP)
    if facts.aborted_this_session:
        fail("G7", "ABORTED_THIS_SESSION", OutcomeClass.SKIP)

    # G8 quote sanity, for all three ETFs: their asks price the whole portfolio.
    reason = _quote_problem(snapshot, now_utc, max_quote_age)
    if reason is not None:
        fail("G8", reason, OutcomeClass.WAIT)

    # G9 reserve: what is left covers the fees and the drift reserve (amendment A10).
    if legs and not reserve_met(cash.gross_usd, total, fees, limits.drift_reserve):
        fail("G9", "RESERVE_NOT_MET", OutcomeClass.HALT)

    # G10 exchange rate: inside the band, and within 2% of Bank Negara when it answered.
    rate = snapshot.implied_usdmyr_fx
    if not fx_in_band(rate):
        fail("G10", "FX_OUT_OF_BAND", OutcomeClass.WAIT)
    elif snapshot.bnm_usdmyr_fx is not None and (
        abs(rate - snapshot.bnm_usdmyr_fx) > MAX_FX_GAP_FROM_BNM * snapshot.bnm_usdmyr_fx
    ):
        fail("G10", "FX_MISMATCH_BNM", OutcomeClass.WAIT)

    return GateResults(tuple(failures))


def _quote_problem(
    snapshot: AccountReviewSnapshot,
    now_utc: datetime,
    max_quote_age: timedelta = MAX_QUOTE_AGE,
) -> str | None:
    for p in snapshot.positions:
        if p.bid_price <= 0:
            return "QUOTE_NO_BID"
        if p.ask_price < p.bid_price:
            return "QUOTE_CROSSED"
        if p.spread_bps > MAX_SPREAD_BPS[p.code]:
            return "QUOTE_SPREAD_TOO_WIDE"
        if abs(now_utc - p.quoted_at_utc) > max_quote_age:
            return "QUOTE_STALE"
        if p.prev_close_price <= 0:
            return "QUOTE_NO_PREVIOUS_CLOSE"
        if abs(p.ask_price - p.prev_close_price) > MAX_JUMP_FROM_PREV_CLOSE * p.prev_close_price:
            return "QUOTE_PRICE_JUMP"
    return None


# ---------------------------------------------------------------------------
# The report (spec 3.2 plus amendment A15)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Interrogation:
    report: InterrogationReport
    gates: GateResults
    allocation: Allocation

    @property
    def outcome(self) -> OutcomeClass | None:
        """None when the report is actionable; otherwise how the cycle should end."""
        if self.report.is_actionable:
            return None
        return self.gates.outcome or OutcomeClass.SKIP


def build_report(
    snapshot: AccountReviewSnapshot,
    *,
    channel: ExecChannel,
    session_windows: SessionWindows,
    now_utc: datetime,
    limits: GateLimits,
    facts: CycleFacts,
    model: FeeModel = FEE_MODEL_V1,
    entry_mode: CardEntryMode = CardEntryMode.QTY,
) -> Interrogation:
    """Plan the legs for a snapshot, run the gates, and assemble the report.

    The budget starts from the snapshot's net deployable cash, or zero while a float is
    pending, and follows plan 6.9 from there.
    """
    if snapshot.safety_buffer_usd != limits.safety_buffer_usd:
        raise ValueError("the snapshot was taken with a different safety buffer")
    qty_decimals = 4 if channel is ExecChannel.MANUAL_CARD else 3
    holdings = {p.code: p.qty for p in snapshot.positions}
    asks = {p.code: p.ask_price for p in snapshot.positions}
    pending = float_pending(
        us_cash=snapshot.us_cash,
        my_cash=snapshot.my_cash,
        my_avl_withdrawal_cash=snapshot.my_avl_withdrawal_cash,
        unreconciled_fill_36h=facts.unreconciled_fill_36h,
    )
    cash = usable_cash(snapshot)  # the stricter F2 figure (review finding M1)
    net = ZERO if pending else cash.net_usd

    def run(budget: Decimal) -> Allocation:
        return optimize(
            budget,
            holdings,
            asks,
            snapshot.implied_usdmyr_fx,
            qty_decimals=qty_decimals,
            max_friction=limits.max_friction,
            model=model,
        )

    deployment = plan_deployment(
        gross_usd=cash.gross_usd,
        net_usd=net,
        max_cycle_usd=limits.max_cycle_usd,
        drift_reserve=limits.drift_reserve,
        optimize=run,
    )
    allocation = deployment.allocation
    legs = allocation.proposed_legs()
    gates = evaluate_gates(
        snapshot,
        legs,
        session_windows=session_windows,
        now_utc=now_utc,
        limits=limits,
        facts=facts,
        max_quote_age=quote_age_limit(channel, entry_mode),
    )
    passed = gates.all_passed
    actionable = passed and bool(legs)
    reason = None if actionable else (gates.first_reason or allocation.reason or "NOTHING_TO_BUY")
    friction_pct = ceil_cent(allocation.friction * 100) if legs else ZERO
    fields: dict[str, object] = {
        "cycle_id": snapshot.cycle_id,
        "routing_mode": allocation.routing_mode,
        "exec_channel": channel,
        "deploy_budget_usd": deployment.budget_usd,
        "budget_limited_by": deployment.limited_by,
        "approve_by_utc": session_windows.approve_by_utc,
        "execute_by_utc": session_windows.execute_by_utc,
        "friction_ratio_pct": friction_pct,
        "pre_trade_l2_drift": allocation.pre_trade_l2_drift,
        "post_trade_l2_drift": allocation.post_trade_l2_drift,
        "orders": legs,
        "passed_all_gates": passed,
        "halt_reason": reason,
        **gates.report_fields(),
    }
    report = InterrogationReport.model_validate(fields)
    return Interrogation(report, gates, allocation)


# ---------------------------------------------------------------------------
# Interest (F2 rule 5, approved by the owner 2026-11-13)
# ---------------------------------------------------------------------------


def interest_entry_halts(amount_myr: Decimal, *, micro_debit_carried: bool) -> bool:
    """Whether a real interest entry in the cash flow is a `MARGIN_INTEREST_CHARGED` halt.

    An entry of RM 0.05 or less is a notice only when a micro-debit (RM 5.00 or less) was
    carried during the period. Any other interest entry halts.
    """
    if amount_myr <= 0:
        raise ValueError("an interest entry has a positive amount")
    return not (micro_debit_carried and amount_myr <= INTEREST_NOTICE_LIMIT_MYR)
