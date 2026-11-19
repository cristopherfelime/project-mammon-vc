"""The 09:05 MYT check, Monday to Friday (plan 6.15, F2 rules 1, 3, 4 and 5).

While a cycle waits for the sweep:

- CLEAN: the audit, the summary, then RECONCILED and IDLE. A micro-debit (RM 5.00 or
  less) left behind is recorded as carried (F2 rule 3);
- PENDING: the sweep has not run yet; nothing else;
- SHORTFALL: a top-up request for `ceil(shortfall + RM 2.00)`, pinging the owner;
- OVERDUE: still not clear 3 business days after the expected date: a T1_OVERDUE halt.

Every morning, cycle or not, the previous day's cash flows are read for an interest entry
(F2 rule 5): RM 0.05 or less while a micro-debit was carried is a notice; anything else is
a MARGIN_INTEREST_CHARGED standing halt. Fees not ready at fill time are read again.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Final

from pydantic import ValidationError

from mammon.domain.calendar import expected_sweep_date, sweep_overdue, to_malaysia
from mammon.domain.cash import CashFormulaError, choose_fx, observe_settlement
from mammon.domain.contracts import BotState, OutcomeClass, T1Observation, T1SweepAuditRecord
from mammon.domain.gates import interest_entry_halts
from mammon.ports.broker import CashFlow
from mammon.ports.errors import PortError
from mammon.ports.notifier import NoticeKind
from mammon.ports.repo import CycleRecord
from mammon.workflows.context import (
    FACT_MICRO_DEBIT,
    Deps,
    end_cycle,
    log,
    notify,
    raise_standing_halt,
    stage_matches,
    stage_mismatch,
)
from mammon.workflows.execute_manual import (
    audit_fees,
    fees_outstanding,
    post_summary_and_close,
    retry_outstanding_fees,
)

INTEREST_WORDS: Final = ("interest", "financing", "利息")


async def morning_check(deps: Deps) -> str:
    """The 09:05 MYT job. Returns what it saw, for the log."""
    cycle = deps.repo.open_cycle()
    if cycle is not None and not stage_matches(deps, cycle):
        await stage_mismatch(deps, cycle)
        return "STAGE_MISMATCH"
    await check_interest(deps)
    if cycle is None or cycle.state is not BotState.AWAITING_T1_FX_SWEEP:
        await retry_outstanding_fees(deps)
        return "NO_SWEEP_PENDING"
    if fees_outstanding(deps, cycle.cycle_id):
        await audit_fees(deps, cycle)  # fees not ready at fill time (6.13 step 10)
    await retry_outstanding_fees(deps, excluding=cycle.cycle_id)
    return await check_settlement(deps, cycle)


async def check_settlement(deps: Deps, cycle: CycleRecord) -> str:
    """Read the balances once and record what the sweep has done (one T1 audit record).

    Called by the 09:05 job and, when due, from the minute job (second plan WP-02 b).
    """
    now = deps.clock.now_utc()
    try:
        account = await deps.account()
        cash = await deps.call(deps.broker.cash_state, account)
        reference = await deps.call(deps.fx.reference_usdmyr)
        fx = choose_fx(
            cash.total_assets_usd,
            cash.total_assets_myr,
            None if reference is None else reference.usdmyr,
        ).rate
    except (PortError, CashFormulaError, ValidationError) as error:
        log.warning("settlement check could not read the account: %s", error)
        await notify(
            deps,
            NoticeKind.WAIT,
            "SETTLEMENT_UNREADABLE",
            f"The settlement check for cycle {cycle.cycle_id} could not read the account",
            ("I try again in a little while.",),
        )
        return "UNREADABLE"
    deps.desk.resolve("SETTLEMENT_UNREADABLE")  # the next failure is news again
    calendar = deps.calendars.get(cycle.session_date_et)
    expected = expected_sweep_date(cycle.session_date_et, calendar)
    today = to_malaysia(now).date()
    check = observe_settlement(
        us_cash=cash.us_cash,
        my_cash=cash.my_cash,
        fx=fx,
        overdue=sweep_overdue(expected, today),
    )
    deps.repo.save_t1_audit(
        T1SweepAuditRecord(
            cycle_id=cycle.cycle_id,
            audited_at_utc=now,
            post_sweep_us_cash=cash.us_cash,
            post_sweep_my_cash=cash.my_cash,
            post_sweep_my_withdrawable=cash.my_avl_withdrawal_cash,
            interest_charged_amount=max(Decimal(0), cash.interest_charged_amount_usd),
            observation=check.observation,
            sweep_cleared_cleanly=check.observation is T1Observation.CLEAN,
            fpx_topup_required_myr=check.fpx_topup_required_myr,
        )
    )
    observation = check.observation
    if observation is T1Observation.CLEAN:
        deps.repo.set_fact(FACT_MICRO_DEBIT, "true" if check.debit_carried_myr > 0 else "", now)
        deps.repo.transition(
            cycle.cycle_id,
            from_state=BotState.AWAITING_T1_FX_SWEEP,
            to_state=BotState.RECONCILED,
            reason="SWEEP_CLEAR",
            payload_json="{}",
            at_utc=now,
        )
        await post_summary_and_close(deps, cycle.cycle_id)
        deps.desk.resolve(f"TOPUP:SWEEP:{cycle.cycle_id}")
    elif observation is T1Observation.SHORTFALL:
        await notify(
            deps,
            NoticeKind.TOPUP,
            f"TOPUP:SWEEP:{cycle.cycle_id}",
            f"Top up RM {check.fpx_topup_required_myr} by FPX",
            ("Your ringgit did not cover the purchase. I check again every hour.",),
        )
    elif observation is T1Observation.OVERDUE:
        await end_cycle(
            deps,
            cycle.cycle_id,
            from_state=BotState.AWAITING_T1_FX_SWEEP,
            reason="T1_OVERDUE",
            outcome=OutcomeClass.HALT,
            lines=(f"Expected to clear on {expected}; still not clear on {today}.",),
        )
    return observation.value


FACT_INTEREST_READ: Final = "interest_read_through"
FACT_INTEREST_TRIED: Final = "interest_tried"  # the last failed read, for the retry delay
INTEREST_LOOKBACK_DAYS: Final = 10


async def check_interest(deps: Deps, *, through: date | None = None) -> bool:
    """F2 rule 5: an interest entry in any cash-flow day not read yet (Malaysian dates).

    Every day from the last one read up to yesterday is read, so Fridays, Saturdays and
    mornings the bot was down are not skipped (review M5/M6). False when the broker could
    not be read; the time of that failure is kept for the retry delay (WP-02 c).
    """
    now = deps.clock.now_utc()
    yesterday = to_malaysia(now).date() - timedelta(days=1) if through is None else through
    last = deps.repo.get_fact(FACT_INTEREST_READ)
    first = yesterday - timedelta(days=INTEREST_LOOKBACK_DAYS - 1)
    if last:
        try:
            first = max(first, date.fromisoformat(last) + timedelta(days=1))
        except ValueError:
            log.warning("interest_read_through is unreadable; reading the look-back again")
    day = first
    while day <= yesterday:
        try:
            account = await deps.account()
            flows = await deps.call(deps.broker.cash_flows, account, day)
        except (PortError, ValidationError) as error:
            log.warning("cash flows of %s not read: %s", day, error)
            deps.repo.set_fact(FACT_INTEREST_TRIED, now.isoformat(), now)
            return False  # read again later from this day
        halted = await _interest_in(deps, day, flows)
        deps.repo.set_fact(FACT_INTEREST_READ, day.isoformat(), now)
        if halted:
            return True
        day += timedelta(days=1)
    return True


async def _interest_in(deps: Deps, day: date, flows: Sequence[CashFlow]) -> bool:
    """True when a halt was raised for an interest entry of `day`."""
    carried = deps.repo.get_fact(FACT_MICRO_DEBIT) == "true"
    for flow in flows:
        text = f"{flow.kind} {flow.remark}".lower()
        if flow.amount >= 0 or not any(word in text for word in INTEREST_WORDS):
            continue
        amount = abs(flow.amount)
        # A notice only for ringgit interest within the limit on a carried micro-debit;
        # interest in any other currency, or more, always halts.
        if flow.currency == "MYR" and not interest_entry_halts(amount, micro_debit_carried=carried):
            await notify(
                deps,
                NoticeKind.LOG,
                f"INTEREST_NOTICE:{day}",
                f"Interest of RM {amount} on the carried micro-debit",
                ("It clears with your next deposit (F2 rule 5).",),
            )
            continue
        await raise_standing_halt(
            deps,
            "MARGIN_INTEREST_CHARGED",
            (f"{flow.currency} {amount} on {day}: {flow.kind}.",),
        )
        return True
    return False
