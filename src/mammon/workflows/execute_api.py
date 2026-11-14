"""The API channel (plan 6.14). Locked below LIVE_API: the gateway refuses, and so does this.

Only reached from EXECUTING, after the second (Confirm) step. For each stored intent, in
leg order, still PENDING:

- `place_market_buy`; the leg becomes SUBMITTED;
- refused for the quantity (fractional shares): `fractional_api` becomes false, the leg
  becomes REJECTED, and it and every leg not yet sent go to an order card
  (EXECUTING -> HALTED_API_LIMITATION -> AWAITING_MANUAL_FILL);
- refused for another reason: an ORDER_REJECTED halt;
- anything else (the answer was lost, the gateway refused, an error of a kind nobody
  planned for, the ledger failing after a send): the leg becomes UNKNOWN and the cycle
  halts with ORDER_STATE_UNKNOWN. Nothing is ever resubmitted, and the cycle never
  stays in EXECUTING.

Trading is locked again in `finally`, whatever happened. Sent orders are then followed
to a terminal status (up to 5 minutes, polling) and the cycle finishes like a manual one.
"""

from __future__ import annotations

from typing import Final

from mammon.domain.contracts import AllowedTradeTicker, BotState, ContractViolation, OutcomeClass
from mammon.ports.errors import OrderRejected, PortError
from mammon.ports.repo import FACT_FRACTIONAL_API, CycleRecord, IntentStatus
from mammon.workflows.context import Deps, end_cycle, log
from mammon.workflows.execute_manual import check_fills, finish
from mammon.workflows.order_card import post_card

TERMINAL: Final = frozenset(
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
FOLLOW_POLL_S: Final = 15.0
FOLLOW_LIMIT_S: Final = 300.0


async def execute_api(deps: Deps, cycle: CycleRecord) -> str:
    """Send the legs of an approved API cycle. Returns what happened, for the reply."""
    if not deps.settings.stage.may_place_orders or cycle.state is not BotState.EXECUTING:
        raise ContractViolation("the API channel runs only at LIVE_API from EXECUTING")
    repo = deps.repo
    account = await deps.account()
    broker = deps.broker
    try:
        await deps.call(broker.unlock)
    except PortError as error:
        await end_cycle(
            deps,
            cycle.cycle_id,
            from_state=BotState.EXECUTING,
            reason="UNLOCK_FAILED",
            outcome=OutcomeClass.HALT,
            lines=(str(error),),
        )
        return "Trading could not be unlocked; nothing was placed. Halted."
    outcome = "SENT"
    detail = ""
    in_flight: AllowedTradeTicker | None = None  # sent or being sent, not yet recorded
    try:
        for tracked in repo.intents(cycle.cycle_id):
            if tracked.status is not IntentStatus.PENDING:
                continue
            intent = tracked.intent
            in_flight = intent.code
            try:
                await deps.call(broker.place_market_buy, account, intent)
            except OrderRejected as refusal:
                repo.set_intent_status(
                    cycle.cycle_id, intent.code, IntentStatus.REJECTED, deps.clock.now_utc()
                )
                outcome = "FRACTIONAL" if refusal.fractional_related else "REJECTED"
                detail = str(refusal)
                break
            except Exception as error:  # whatever it was, the order may exist
                outcome = "UNKNOWN"
                if isinstance(error, PortError | ContractViolation):
                    detail = f"{type(error).__name__}: {error}"  # the gateway masks its own
                else:  # unplanned: its text is not masked, so only its type is shown
                    log.exception("unexpected error while sending %s", intent.code)
                    detail = type(error).__name__
                _mark_unknown(deps, cycle.cycle_id, intent.code)
                break
            repo.set_intent_status(
                cycle.cycle_id, intent.code, IntentStatus.SUBMITTED, deps.clock.now_utc()
            )
            in_flight = None
    except Exception as error:  # the ledger failed between sends: what was sent is unclear
        log.exception("the send loop of %s failed", cycle.cycle_id)
        outcome = "UNKNOWN"
        detail = f"{type(error).__name__} while recording the orders"
        if in_flight is not None:  # its order may exist although the ledger does not say so
            _mark_unknown(deps, cycle.cycle_id, in_flight)
    finally:
        try:
            await deps.call(broker.lock)
        except Exception as error:  # the halt below must still be reached
            log.error("trading could not be locked again: %s", error)

    if outcome == "FRACTIONAL":
        return await _hand_to_card(deps, cycle)
    if outcome in ("REJECTED", "UNKNOWN"):
        reason = "ORDER_REJECTED" if outcome == "REJECTED" else "ORDER_STATE_UNKNOWN"
        await end_cycle(
            deps,
            cycle.cycle_id,
            from_state=BotState.EXECUTING,
            reason=reason,
            outcome=OutcomeClass.HALT,
            lines=(detail, "Check the Moomoo app's order list before resuming."),
        )
        return f"Halted: {reason}. Nothing will be sent again automatically."
    await follow_and_finish(deps, cycle.cycle_id)
    return "The orders were sent; I am following the fills."


async def follow_and_finish(deps: Deps, cycle_id: str) -> None:
    """Follow sent orders until every one is listed and ended, or 5 minutes pass (6.14).

    An order not yet in the broker's list is still followed (review H2). Any failure
    while following is an ORDER_STATE_UNKNOWN halt: orders were sent, so the cycle never
    just closes.
    """
    waited = 0.0
    try:
        while True:
            cycle = deps.repo.get_cycle(cycle_id)
            assert cycle is not None
            report = await check_fills(deps, cycle)
            sent = {
                t.intent.remark
                for t in deps.repo.intents(cycle_id)
                if t.status
                in (IntentStatus.SUBMITTED, IntentStatus.MATCHED, IntentStatus.DEVIATION)
            }
            seen = {o.remark: o for leg in report.legs for o in leg.orders}
            pending = [r for r in sent if r not in seen or seen[r].status not in TERMINAL]
            if not pending or waited >= FOLLOW_LIMIT_S:
                break
            await deps.clock.sleep(FOLLOW_POLL_S)
            waited += FOLLOW_POLL_S
        await finish(deps, cycle, report)
    except Exception as error:  # orders were sent: no error may leave the cycle EXECUTING
        if not isinstance(error, PortError | ContractViolation):
            log.exception("unexpected error while following the orders of %s", cycle_id)
        current = deps.repo.get_cycle(cycle_id)
        if current is not None and current.state is BotState.EXECUTING:
            await end_cycle(
                deps,
                cycle_id,
                from_state=BotState.EXECUTING,
                reason="ORDER_STATE_UNKNOWN",
                outcome=OutcomeClass.HALT,
                lines=(f"Following the sent orders failed: {type(error).__name__}.",),
            )


def _mark_unknown(deps: Deps, cycle_id: str, code: AllowedTradeTicker) -> None:
    """Record that this leg's order may exist. Best effort: the halt follows either way."""
    try:
        deps.repo.set_intent_status(cycle_id, code, IntentStatus.UNKNOWN, deps.clock.now_utc())
    except Exception:
        log.exception("could not mark %s of %s as UNKNOWN", code, cycle_id)


async def _hand_to_card(deps: Deps, cycle: CycleRecord) -> str:
    """The broker refused fractional quantities: the rest goes to an order card (6.14)."""
    repo = deps.repo
    now = deps.clock.now_utc()
    repo.set_fact(FACT_FRACTIONAL_API, "false", now)
    for tracked in repo.intents(cycle.cycle_id):
        if tracked.status in (IntentStatus.PENDING, IntentStatus.REJECTED):
            repo.set_intent_status(
                cycle.cycle_id, tracked.intent.code, IntentStatus.HANDED_TO_CARD, now
            )
    repo.transition(
        cycle.cycle_id,
        from_state=BotState.EXECUTING,
        to_state=BotState.HALTED_API_LIMITATION,
        reason="FRACTIONAL_REJECTED",
        payload_json="{}",
        at_utc=now,
        outcome_class=OutcomeClass.HALT,
    )
    repo.transition(
        cycle.cycle_id,
        from_state=BotState.HALTED_API_LIMITATION,
        to_state=BotState.AWAITING_MANUAL_FILL,
        reason="FALLBACK_CARD_POSTED",
        payload_json="{}",
        at_utc=now,
    )
    handed = tuple(
        t.intent for t in repo.intents(cycle.cycle_id) if t.status is IntentStatus.HANDED_TO_CARD
    )
    try:
        await post_card(deps, cycle.cycle_id, handed, after_api_rejection=True)
    except PortError as error:  # the tick posts it, or a notice, later
        log.warning("fallback card not posted yet: %s", error)
    return "The broker refused fractional orders; the remaining legs are on an order card."
