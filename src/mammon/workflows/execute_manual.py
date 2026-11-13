"""After approval: find the orders, judge the fills, and finish the cycle (plan 6.13, 6.15).

Matching (6.13 steps 4 and 5):

- a leg sent through the API is found by its remark `MAMMON_<cycle>_<ETF>`;
- a leg the owner places by hand is any buy of that ETF that was not in the broker's list
  at approval (the stored baseline; order times have no reliable zone, finding F7). With
  no baseline at all, hand-placed orders are not attributed;
- the broker's list of the session's own date is read: today's list on the day, the
  dated history once the broker's day has rolled over, and orders the ledger already
  recorded are never forgotten (Phase 5 review M7);
- a leg is MATCHED within the larger of USD 0.50 or 1.5% of its target, otherwise
  DEVIATION; an order placed but not filled yet is WORKING, never "nothing placed"
  (review M4).

Orders for other tickers, or of another side, are reported as outside the plan and never
attributed (step 8).

Finishing: fees are audited (and read again later while missing, review M6); two cycles
in a row with fees above the estimate is a FEE_MODEL_DRIFT standing halt (A12); fills
plus fees above the unleveraged cash ask for a top-up at once (step 9); then the sweep,
or not (6.15). A cycle whose orders are still working, or whose API orders never filled,
halts for the owner instead of closing (review H2, M4).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Final

from mammon.domain.cash import sweep_needed
from mammon.domain.contracts import API_REMARK_PREFIX, BotState, OrderIntent, OutcomeClass
from mammon.domain.fees import FeeAudit as FeeCheck
from mammon.domain.fees import cycle_missed, fee_model_drifted
from mammon.domain.money import ZERO, ceil_cent
from mammon.ports.broker import BrokerOrder
from mammon.ports.errors import PortError
from mammon.ports.notifier import MessageStatus, NoticeKind
from mammon.ports.repo import (
    CycleRecord,
    FeeAudit,
    IntentStatus,
    OrderSource,
    TrackedIntent,
)
from mammon.workflows.context import (
    Deps,
    close,
    end_cycle,
    log,
    notify,
    raise_standing_halt,
    session_day,
)
from mammon.workflows.order_card import stored_baseline

MATCH_ABSOLUTE_USD: Final = Decimal("0.50")
MATCH_RELATIVE: Final = Decimal("0.015")
TOPUP_MARGIN_MYR: Final = Decimal("2.00")
FEE_TOLERANCE_USD: Final = Decimal("0.02")
# Statuses after which an order can no longer fill (plan 6.14's terminal list).
ENDED: Final = frozenset(
    {
        "FILLED_ALL",
        "CANCELLED_ALL",
        "CANCELLED_PART",
        "FAILED",
        "DISABLED",
        "SUBMIT_FAILED",
        "TIMEOUT",
        "DELETED",
        "FILL_CANCELLED",
    }
)


@dataclass
class LegFill:
    intent: OrderIntent
    orders: list[BrokerOrder] = field(default_factory=list)

    @property
    def executed_usd(self) -> Decimal:
        return sum((o.executed_notional for o in self.orders), start=ZERO)

    @property
    def filled(self) -> bool:
        return self.executed_usd > 0

    @property
    def working(self) -> bool:
        """An order of this leg that can still fill."""
        return any(o.status not in ENDED for o in self.orders)

    @property
    def status(self) -> IntentStatus:
        if not self.filled:
            return IntentStatus.MISSING
        target = self.intent.target_notional_usd
        allowed = max(MATCH_ABSOLUTE_USD, MATCH_RELATIVE * target)
        if abs(self.executed_usd - target) <= allowed:
            return IntentStatus.MATCHED
        return IntentStatus.DEVIATION


@dataclass
class FillReport:
    legs: list[LegFill]
    outside_plan: list[BrokerOrder]

    @property
    def any_filled(self) -> bool:
        return any(leg.filled for leg in self.legs)

    @property
    def any_working(self) -> bool:
        return any(leg.working for leg in self.legs)

    @property
    def any_order(self) -> bool:
        """Any order at all for the plan, filled or not: the owner placed something."""
        return any(leg.orders for leg in self.legs)

    @property
    def missing(self) -> list[str]:
        return [leg.intent.code.split(".")[1] for leg in self.legs if not leg.filled]

    @property
    def executed_usd(self) -> Decimal:
        return sum((leg.executed_usd for leg in self.legs), start=ZERO)


async def _session_orders(deps: Deps, cycle: CycleRecord) -> list[BrokerOrder]:
    """The broker's orders of the cycle's session date, plus those already recorded."""
    account = await deps.account()
    day = cycle.session_date_et
    if session_day(deps.clock.now_utc()) == day:
        listed = list(await deps.call(deps.broker.orders_today, account))
    else:
        listed = list(await deps.call(deps.broker.orders_between, account, day, day))
    known = {o.order_id for o in listed}
    for recorded in deps.repo.recorded_orders(cycle.cycle_id):
        if recorded.order.order_id not in known:
            listed.append(recorded.order)
    return listed


async def check_fills(deps: Deps, cycle: CycleRecord) -> FillReport:
    """Read the session's orders, match them to the legs, and record what was found."""
    repo = deps.repo
    tracked = list(repo.intents(cycle.cycle_id))
    baseline = stored_baseline(deps, cycle.cycle_id)
    orders = await _session_orders(deps, cycle)
    now = deps.clock.now_utc()

    legs: dict[str, LegFill] = {t.intent.code: LegFill(t.intent) for t in tracked}
    by_remark = {t.intent.remark: t for t in tracked}
    outside: list[BrokerOrder] = []
    for order in orders:
        mine = by_remark.get(order.remark)
        if mine is not None:
            legs[mine.intent.code].orders.append(order)
            repo.record_order(cycle.cycle_id, order, OrderSource.API, now)
            continue
        if baseline is None or order.order_id in baseline:
            continue  # there before approval, or no baseline to judge by
        if order.remark.startswith(API_REMARK_PREFIX):
            continue  # another cycle's API order
        leg = legs.get(order.code)
        if leg is None or order.side != "BUY" or not _manual_leg(tracked, order.code):
            if order.dealt_qty > 0 or order.status not in ENDED:
                outside.append(order)
            continue
        if order.dealt_qty <= 0 and order.status in ENDED:
            continue  # cancelled without a fill: nothing was bought
        leg.orders.append(order)
        repo.record_order(cycle.cycle_id, order, OrderSource.MANUAL, now)

    for item in tracked:
        fill = legs[item.intent.code]
        if fill.filled:
            _move(deps, cycle, item, fill.status)
    return FillReport(list(legs.values()), outside)


def _manual_leg(tracked: list[TrackedIntent], code: str) -> bool:
    """Only a leg on the card is matched by ticker; an API leg only by its remark."""
    return any(
        t.intent.code == code and t.status not in (IntentStatus.SUBMITTED, IntentStatus.UNKNOWN)
        for t in tracked
    )


def _move(deps: Deps, cycle: CycleRecord, item: TrackedIntent, status: IntentStatus) -> None:
    if item.status is status:
        return
    try:
        deps.repo.set_intent_status(cycle.cycle_id, item.intent.code, status, deps.clock.now_utc())
    except (ValueError, PortError) as error:  # a move the ledger refuses: keep the old one
        log.warning("intent status not moved: %s", error)


async def finish(deps: Deps, cycle: CycleRecord, report: FillReport) -> None:
    """End the fill watch with what filled: fees, over-buy, then the sweep or not."""
    repo = deps.repo
    now = deps.clock.now_utc()
    card = repo.get_order_card(cycle.cycle_id)

    if report.any_working:
        # Placed or sent, not filled, not ended: never "nothing placed" (review M4).
        await end_cycle(
            deps,
            cycle.cycle_id,
            from_state=cycle.state,
            reason="ORDERS_STILL_WORKING",
            outcome=OutcomeClass.HALT,
            lines=("Orders for this cycle are still open at the broker. Check the Moomoo app.",),
        )
        return
    submitted = {
        t.intent.code for t in repo.intents(cycle.cycle_id) if t.status is IntentStatus.SUBMITTED
    }
    unfilled_api = any(not leg.filled and leg.intent.code in submitted for leg in report.legs)
    for leg in report.legs:
        if not leg.filled:
            tracked = [t for t in repo.intents(cycle.cycle_id) if t.intent.code == leg.intent.code]
            if tracked and tracked[0].status in (
                IntentStatus.PENDING,
                IntentStatus.HANDED_TO_CARD,
                IntentStatus.SUBMITTED,
            ):
                _move(deps, cycle, tracked[0], IntentStatus.MISSING)

    if not report.any_filled:
        if cycle.state is BotState.EXECUTING or unfilled_api:
            # Sent through the API and nothing filled: the owner looks (review H2).
            await end_cycle(
                deps,
                cycle.cycle_id,
                from_state=cycle.state,
                reason="API_ORDERS_UNFILLED",
                outcome=OutcomeClass.HALT,
                lines=("No fill was seen for the orders sent. Check the Moomoo app.",),
            )
            return
        repo.transition(
            cycle.cycle_id,
            from_state=cycle.state,
            to_state=BotState.IDLE,
            reason="NO_FILL",
            payload_json="{}",
            at_utc=now,
            outcome_class=OutcomeClass.SKIP,
        )
        if card is not None:
            await close(deps, card.message, MessageStatus.CANCELLED, "nothing was placed")
        await notify(
            deps,
            NoticeKind.LOG,
            f"NO_FILL:{cycle.cycle_id}",
            f"Cycle {cycle.cycle_id}: nothing was placed.",
        )
        return

    fees_usd = await audit_fees(deps, cycle)
    snapshot = repo.get_snapshot(cycle.cycle_id)
    executed = report.executed_usd
    lines = [
        f"{leg.intent.code.split('.')[1]}: target ${leg.intent.target_notional_usd}, "
        f"filled ${ceil_cent(leg.executed_usd)} ({leg.status.value})"
        for leg in report.legs
    ]
    if report.outside_plan:
        lines.append(
            "Outside the plan, not counted: "
            + ", ".join(f"{o.code} {o.side}" for o in report.outside_plan)
        )
    if snapshot is not None and executed + fees_usd > snapshot.unleveraged_gross_cash_usd:
        excess = executed + fees_usd - snapshot.unleveraged_gross_cash_usd
        ringgit = (excess * snapshot.implied_usdmyr_fx + TOPUP_MARGIN_MYR).to_integral_value(
            rounding=ROUND_CEILING
        )
        await notify(
            deps,
            NoticeKind.TOPUP,
            f"TOPUP:OVERBUY:{cycle.cycle_id}",
            f"Top up RM {ringgit} by FPX before the sweep",
            (f"The fills (${ceil_cent(executed)} plus fees) exceed your own cash.",),
        )
    if unfilled_api:
        if card is not None:
            await close(deps, card.message, MessageStatus.DONE, "partial fills recorded; halted")
        await end_cycle(
            deps,
            cycle.cycle_id,
            from_state=cycle.state,
            reason="API_ORDERS_UNFILLED",
            outcome=OutcomeClass.HALT,
            lines=(*lines, "An order sent through the API did not fill. Check the Moomoo app."),
        )
        return

    needs_sweep = snapshot is None or sweep_needed(snapshot.us_cash, executed, fees_usd)
    target = BotState.AWAITING_T1_FX_SWEEP if needs_sweep else BotState.RECONCILED
    reason = "FILLS_DONE_SWEEP_NEEDED" if needs_sweep else "FILLS_DONE_NO_SWEEP"
    repo.transition(
        cycle.cycle_id,
        from_state=cycle.state,
        to_state=target,
        reason=reason,
        payload_json="{}",
        at_utc=now,
    )
    if card is not None:
        await close(deps, card.message, MessageStatus.DONE, "fills recorded")
    title = f"Cycle {cycle.cycle_id}: fills recorded"
    if needs_sweep:
        lines.append("Moomoo converts your ringgit on a later morning; I check at 09:05 MYT.")
    await notify(deps, NoticeKind.SUMMARY, f"SUMMARY:FILLS:{cycle.cycle_id}", title, tuple(lines))
    if not needs_sweep:
        await post_summary_and_close(deps, cycle.cycle_id)


async def post_summary_and_close(deps: Deps, cycle_id: str) -> None:
    """RECONCILED to IDLE once the summary is out (plan 6.6)."""
    await notify(
        deps, NoticeKind.SUMMARY, f"SUMMARY:DONE:{cycle_id}", f"Cycle {cycle_id} is reconciled."
    )
    deps.repo.transition(
        cycle_id,
        from_state=BotState.RECONCILED,
        to_state=BotState.IDLE,
        reason="SUMMARY_POSTED",
        payload_json="{}",
        at_utc=deps.clock.now_utc(),
    )


async def audit_fees(deps: Deps, cycle: CycleRecord) -> Decimal:
    """Audit every filled order not yet audited; returns the fees counted for the cycle.

    Called at finish, then again on the tick and at the settlement check while some
    filled order still has no audit (plan 6.13 step 10; review M6). An order whose fees
    are not ready yet counts at its leg's estimate until they are.
    """
    repo = deps.repo
    stored = repo.get_interrogation(cycle.cycle_id)
    estimates: dict[str, Decimal] = {}
    if stored is not None:
        estimates = {leg.code: ceil_cent(leg.est_total_fee_usd) for leg in stored.report.orders}
    filled = [r.order for r in repo.recorded_orders(cycle.cycle_id) if r.order.dealt_qty > 0]
    audited = {a.order_id: a for a in repo.fee_audits(cycle.cycle_id)}
    waiting = [o.order_id for o in filled if o.order_id not in audited]
    actual = {}
    if waiting:
        try:
            account = await deps.account()
            actual = dict(await deps.call(deps.broker.order_fees, account, waiting))
        except PortError as error:
            log.warning("fees not read yet: %s", error)
    now = deps.clock.now_utc()
    new_audits = 0
    for order in filled:
        if order.order_id in audited or order.order_id not in actual:
            continue
        fee = actual[order.order_id]
        estimate = estimates.get(order.code, ZERO)
        audit = FeeAudit(
            cycle_id=cycle.cycle_id,
            order_id=order.order_id,
            estimated_usd=estimate,
            actual_usd=fee.total,
            items=fee.items,
            within_tolerance=abs(fee.total - estimate) <= FEE_TOLERANCE_USD,
            audited_at_utc=now,
        )
        repo.save_fee_audit(audit)
        audited[order.order_id] = audit
        new_audits += 1
    counted = sum(
        (
            audited[o.order_id].actual_usd if o.order_id in audited else estimates.get(o.code, ZERO)
            for o in filled
        ),
        start=ZERO,
    )
    if new_audits:
        this_missed = cycle_missed(
            tuple(FeeCheck(a.estimated_usd, a.actual_usd) for a in audited.values())
        )
        previous = [a for a in repo.latest_fee_audits(2) if a.cycle_id != cycle.cycle_id]
        previous_missed = any(a.actual_usd - a.estimated_usd > FEE_TOLERANCE_USD for a in previous)
        if fee_model_drifted(previous_missed, this_missed):
            await raise_standing_halt(
                deps,
                "FEE_MODEL_DRIFT",
                ("Two cycles in a row paid more fees than the model estimated.",),
            )
    return counted


def fees_outstanding(deps: Deps, cycle_id: str) -> bool:
    """A filled order of the cycle still has no fee audit."""
    audited = {a.order_id for a in deps.repo.fee_audits(cycle_id)}
    return any(
        r.order.dealt_qty > 0 and r.order.order_id not in audited
        for r in deps.repo.recorded_orders(cycle_id)
    )


async def retry_outstanding_fees(deps: Deps, *, excluding: str | None = None) -> bool:
    """Retry fee audits for any recent cycle at this stage whose filled orders lack one."""
    today = session_day(deps.clock.now_utc())
    seen: set[str] = set()
    retried = False
    for offset in range(7):
        for cycle in deps.repo.cycles_for_session(today - timedelta(days=offset)):
            if (
                cycle.cycle_id == excluding
                or cycle.cycle_id in seen
                or cycle.stage is not deps.settings.stage
            ):
                continue
            seen.add(cycle.cycle_id)
            if fees_outstanding(deps, cycle.cycle_id):
                await audit_fees(deps, cycle)
                retried = True
    return retried
