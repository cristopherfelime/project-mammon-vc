"""The minute tick: deadlines and the fill watch (plan 6.12, 6.13 steps 3 and 7).

- AWAITING_APPROVAL: at `approve_by` the brief expires (EXPIRED, IDLE). One reminder 45
  minutes after the brief, unless quiet hours have begun.
- AWAITING_MANUAL_FILL: a card that could not be posted is posted again before
  `execute_by`; fills are read each tick and the cycle finishes when every leg filled;
  at `execute_by` the card is closed ("do not place these orders"); 15 minutes after the
  close the watch ends and the cycle finishes with what filled.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Final

from mammon.domain.calendar import to_malaysia
from mammon.domain.contracts import BotState, OutcomeClass
from mammon.ports.errors import PortError
from mammon.ports.notifier import MessageStatus, NoticeKind
from mammon.ports.repo import ApprovalDecision, CycleRecord, IntentStatus
from mammon.workflows.context import (
    REASON_BRIEF_POSTED,
    Deps,
    announce,
    close,
    log,
    notify,
    stage_matches,
    stage_mismatch,
    standing_halt,
)
from mammon.workflows.execute_manual import (
    audit_fees,
    check_fills,
    fees_outstanding,
    finish,
    retry_outstanding_fees,
)
from mammon.workflows.order_card import post_card

REMINDER_AFTER: Final = timedelta(minutes=45)
# execute_by is 10 minutes before the close; the fill watch ends 15 minutes after it.
WATCH_AFTER_EXECUTE_BY: Final = timedelta(minutes=25)
FACT_REMINDED: Final = "reminded"
FACT_CARD_EXPIRED: Final = "card_expired"


async def tick(deps: Deps) -> str:
    if halted := standing_halt(deps):
        await announce(deps, OutcomeClass.HALT, halted, None)
    cycle = deps.repo.open_cycle()
    if cycle is None:
        if await retry_outstanding_fees(deps):
            return "FEES_RETRIED"
        return "IDLE"
    if not stage_matches(deps, cycle):
        await stage_mismatch(deps, cycle)
        return "STAGE_MISMATCH"
    if cycle.state is BotState.HALTED_RISK_GUARD and cycle.outcome:
        await announce(deps, OutcomeClass.HALT, cycle.outcome, cycle.cycle_id)
    if cycle.state is BotState.AWAITING_APPROVAL:
        return await _awaiting_approval(deps, cycle)
    if cycle.state is BotState.AWAITING_MANUAL_FILL:
        return await _awaiting_fill(deps, cycle)
    if cycle.state is BotState.AWAITING_T1_FX_SWEEP and fees_outstanding(deps, cycle.cycle_id):
        await audit_fees(deps, cycle)  # fees not ready at fill time (review M6)
        return "FEES_RETRIED"
    return cycle.state.value


async def _awaiting_approval(deps: Deps, cycle: CycleRecord) -> str:
    repo = deps.repo
    now = deps.clock.now_utc()
    approval = repo.get_approval(cycle.cycle_id)
    stored = repo.get_interrogation(cycle.cycle_id)
    deadline = stored.report.approve_by_utc if stored else now
    if approval is not None:
        deadline = min(deadline, approval.approve_by_utc)
    if now >= deadline or approval is None:
        if approval is not None and approval.decision is None:
            repo.decide_approval(
                cycle.cycle_id, decision=ApprovalDecision.EXPIRED, approver_id=None, at_utc=now
            )
        repo.transition(
            cycle.cycle_id,
            from_state=BotState.AWAITING_APPROVAL,
            to_state=BotState.IDLE,
            reason="APPROVAL_EXPIRED",
            payload_json="{}",
            at_utc=now,
            outcome_class=OutcomeClass.SKIP,
        )
        if approval is not None:
            await close(deps, approval.message, MessageStatus.EXPIRED, "not approved in time")
        return "EXPIRED"
    key = f"{FACT_REMINDED}:{cycle.cycle_id}"
    posted = next(
        (
            r.created_at_utc
            for r in repo.transitions(cycle.cycle_id)
            if r.reason == REASON_BRIEF_POSTED
        ),
        None,
    )
    quiet = deps.settings.quiet_hours_myt.contains(to_malaysia(now).time().replace(tzinfo=None))
    if posted and now - posted >= REMINDER_AFTER and not quiet and repo.get_fact(key) != "true":
        sent = await notify(
            deps,
            NoticeKind.WAIT,
            f"REMINDER:{cycle.cycle_id}",
            f"Reminder: the brief for cycle {cycle.cycle_id} waits for you",
            ("Approve or Abort in #approvals before the deadline.",),
        )
        if sent is not None:  # marked only once it reached Discord (review L1)
            repo.set_fact(key, "true", now)
    return "WAITING"


async def _awaiting_fill(deps: Deps, cycle: CycleRecord) -> str:
    repo = deps.repo
    now = deps.clock.now_utc()
    stored = repo.get_interrogation(cycle.cycle_id)
    if stored is None:
        return "NO_REPORT"
    execute_by = stored.report.execute_by_utc
    card = repo.get_order_card(cycle.cycle_id)
    if card is None and now < execute_by:
        legs = tuple(
            t.intent
            for t in repo.intents(cycle.cycle_id)
            if t.status in (IntentStatus.PENDING, IntentStatus.HANDED_TO_CARD)
        )
        handed = any(t.status is IntentStatus.HANDED_TO_CARD for t in repo.intents(cycle.cycle_id))
        try:
            await post_card(deps, cycle.cycle_id, legs, after_api_rejection=handed)
        except PortError as error:
            log.warning("order card still not posted: %s", error)
        return "CARD_POSTED"
    try:
        report = await check_fills(deps, cycle)
    except PortError as error:
        log.warning("fills not read: %s", error)
        return "UNREADABLE"
    if not report.missing:
        await finish(deps, cycle, report)
        return "FILLED"
    expired_key = f"{FACT_CARD_EXPIRED}:{cycle.cycle_id}"
    expire_now = now >= execute_by and card is not None and repo.get_fact(expired_key) != "true"
    note = "expired: do not place these orders"
    if (
        expire_now
        and card is not None
        and await close(deps, card.message, MessageStatus.EXPIRED, note)
    ):
        repo.set_fact(expired_key, "true", now)  # only once Discord shows it (review L1)
    if now >= execute_by + WATCH_AFTER_EXECUTE_BY:
        await finish(deps, cycle, report)
        return "WATCH_ENDED"
    return "WATCHING"
