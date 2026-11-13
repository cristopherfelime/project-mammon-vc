"""Restart recovery (plan 6.17): pick up the open cycle from the ledger, never repeat a side effect.

The buttons need nothing: they are rebuilt from their ids (plan 6.12). What a restart
can interrupt, and what happens (an approved cycle's card is then posted by the tick):

| State | After a restart |
|---|---|
| REVIEWING, INTERROGATING | the review ended without a brief: IDLE (it runs again later) |
| AWAITING_APPROVAL, no approval record | the brief was never confirmed posted: IDLE |
| AWAITING_APPROVAL, approved | intents stored if missing, then AWAITING_MANUAL_FILL |
| AWAITING_APPROVAL, otherwise decided | IDLE |
| AWAITING_MANUAL_FILL | the broker's order list is read first; the tick continues |
| EXECUTING | the order list is read and recorded, then a halt: never resumed by itself |
| RECONCILED | the summary, then IDLE |
| HALTED_API_LIMITATION | the fallback is finished: AWAITING_MANUAL_FILL, then the card |
| AWAITING_T1_FX_SWEEP, halted | nothing; the morning check or the owner continues |
| any cycle of another stage | left alone, with one alert (review: stage mismatch) |
"""

from __future__ import annotations

from mammon.domain.contracts import BotState, ExecChannel, OutcomeClass, intents_from_report
from mammon.ports.errors import PortError, RepoError
from mammon.ports.repo import FACT_FRACTIONAL_API, ApprovalDecision, IntentStatus
from mammon.workflows.context import (
    REASON_ABORTED,
    Deps,
    end_cycle,
    log,
    stage_matches,
    stage_mismatch,
)
from mammon.workflows.execute_manual import check_fills, post_summary_and_close


async def recover(deps: Deps) -> str:
    repo = deps.repo
    cycle = repo.open_cycle()
    if cycle is None:
        return "NOTHING_OPEN"
    now = deps.clock.now_utc()
    state = cycle.state
    if not stage_matches(deps, cycle):
        await stage_mismatch(deps, cycle)
        return "STAGE_MISMATCH"
    if state in (BotState.REVIEWING, BotState.INTERROGATING):
        await end_cycle(
            deps, cycle.cycle_id, from_state=state, reason="RESTARTED", outcome=OutcomeClass.SKIP
        )
        return "REVIEW_DROPPED"
    if state is BotState.AWAITING_APPROVAL:
        approval = repo.get_approval(cycle.cycle_id)
        stored = repo.get_interrogation(cycle.cycle_id)
        if approval is not None and approval.decision is None:
            return "BRIEF_STILL_OPEN"  # the tick expires it at approve_by
        if (
            approval is not None
            and approval.decision is ApprovalDecision.APPROVED
            and cycle.exec_channel is ExecChannel.API
        ):
            # Confirmed but not yet sending: an API run is never resumed or turned into a
            # card silently (review L2, L4). The owner decides.
            await end_cycle(
                deps,
                cycle.cycle_id,
                from_state=state,
                reason="RESTART_BEFORE_EXECUTION",
                outcome=OutcomeClass.HALT,
                lines=("Nothing was sent. /mammon resume, then a new brief follows.",),
            )
            return "HALTED"
        if approval is not None and approval.decision is ApprovalDecision.APPROVED and stored:
            try:
                if not repo.intents(cycle.cycle_id):
                    repo.save_intents(intents_from_report(stored.report), now)
                repo.transition(
                    cycle.cycle_id,
                    from_state=state,
                    to_state=BotState.AWAITING_MANUAL_FILL,
                    reason="APPROVED_MANUAL",
                    payload_json="{}",
                    at_utc=now,
                )
            except RepoError as error:  # e.g. past execute_by: the approval lapsed
                log.warning("approved cycle could not complete on restart: %s", error)
                await end_cycle(
                    deps,
                    cycle.cycle_id,
                    from_state=state,
                    reason="APPROVAL_LAPSED",
                    outcome=OutcomeClass.SKIP,
                )
                return "APPROVAL_LAPSED"
            return "APPROVAL_COMPLETED"
        # Keep what was decided: an Abort stays an Abort for gate G7 (review L3).
        reason = "RESTARTED"
        if approval is not None and approval.decision is ApprovalDecision.ABORTED:
            reason = REASON_ABORTED
        elif approval is not None and approval.decision is not None:
            reason = f"APPROVAL_{approval.decision.value}"
        await end_cycle(
            deps, cycle.cycle_id, from_state=state, reason=reason, outcome=OutcomeClass.SKIP
        )
        return "BRIEF_CLOSED"
    if state is BotState.AWAITING_MANUAL_FILL:
        try:
            await check_fills(deps, cycle)
        except PortError as error:
            log.warning("fills not read on restart: %s", error)
        return "WATCHING"
    if state is BotState.EXECUTING:
        try:
            await check_fills(deps, cycle)
        except PortError as error:
            log.warning("orders not read on restart: %s", error)
        await end_cycle(
            deps,
            cycle.cycle_id,
            from_state=state,
            reason="RESTART_DURING_EXECUTION",
            outcome=OutcomeClass.HALT,
            lines=("Check the Moomoo app's order list; nothing was or will be resent.",),
        )
        return "HALTED"
    if state is BotState.HALTED_API_LIMITATION:
        # The fallback was cut short: finish it; the tick posts the card (review M1).
        if repo.get_fact(FACT_FRACTIONAL_API) != "false":
            repo.set_fact(FACT_FRACTIONAL_API, "false", now)
        for tracked in repo.intents(cycle.cycle_id):
            if tracked.status in (IntentStatus.PENDING, IntentStatus.REJECTED):
                repo.set_intent_status(
                    cycle.cycle_id, tracked.intent.code, IntentStatus.HANDED_TO_CARD, now
                )
        repo.transition(
            cycle.cycle_id,
            from_state=state,
            to_state=BotState.AWAITING_MANUAL_FILL,
            reason="FALLBACK_CARD_POSTED",
            payload_json="{}",
            at_utc=now,
        )
        return "FALLBACK_RESUMED"
    if state is BotState.RECONCILED:
        await post_summary_and_close(deps, cycle.cycle_id)
        return "SUMMARY_POSTED"
    return state.value
