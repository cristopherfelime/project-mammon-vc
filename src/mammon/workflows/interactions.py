"""`InteractionPort`: what the owner's presses and commands do (plan 6.12 to 6.14).

Every press first goes through `press_checks.check_press` (checks 1 to 5 of 6.12) and
every command through `check_command`. A refusal changes nothing; a press by anyone else
is also reported to `#alerts`.

Approve (6.13 step 1) re-runs the plan and every gate on fresh data. If a gate fails,
the set of legs changes, a leg moves by more than USD 1.00, or (quantity cards) an ask
moves more than 1%, the brief is superseded and a new one raised, at most three a day.
A failure that only means "could not check right now" (the broker unreadable, a quote
momentarily stale, the market state or the clock not right yet) keeps the brief: the
press is answered privately, nothing is recorded, and Approve can be pressed again
(second plan WP-03). Nothing is ever approved without a re-check that passed.
Otherwise, in this order: the decision, the intents (A14), the transition, then the card.
On the API channel Approve only offers the Confirm step; Confirm re-checks again,
records the decision and the intents, and sends the orders.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Final

from mammon import __version__
from mammon.domain.calendar import expected_sweep_date, to_malaysia
from mammon.domain.contracts import (
    TARGET_WEIGHTS,
    TRADE_UNIVERSE,
    BotState,
    CardEntryMode,
    ExecChannel,
    InterrogationReport,
    OutcomeClass,
    Stage,
    intents_from_report,
)
from mammon.domain.gates import GateFailure, build_report, evaluate_gates, quote_age_limit
from mammon.domain.optimizer import min_leg_usd
from mammon.ports.errors import PortError
from mammon.ports.interactions import (
    ButtonAction,
    ButtonPress,
    CommandName,
    CommandRequest,
    InteractionReply,
)
from mammon.ports.notifier import MessageStatus, NoticeKind
from mammon.ports.repo import (
    FACT_PAUSED,
    ApprovalDecision,
    CycleRecord,
    IntentStatus,
    StoredInterrogation,
)
from mammon.workflows.context import (
    FACT_LAST_BROKER_READ,
    FACT_STANDING_HALT,
    REASON_ABORTED,
    Deps,
    announce,
    close,
    last_review,
    log,
    notify,
    raise_standing_halt,
    session_day,
    session_facts,
    session_for,
    standing_halt,
)
from mammon.workflows.execute_api import execute_api
from mammon.workflows.execute_manual import check_fills, finish
from mammon.workflows.order_card import post_card, remember_baseline
from mammon.workflows.press_checks import Place, check_command, check_press
from mammon.workflows.review import run_review
from mammon.workflows.snapshot import SnapshotFailure, take_snapshot

MAX_LEG_MOVE_USD: Final = Decimal("1.00")
MAX_ASK_MOVE: Final = Decimal("0.01")
# Re-check failures that mean "could not check right now" (WP-03): the brief is kept.
TRANSIENT_SNAPSHOT_REASONS: Final = frozenset(
    {"OPEND_UNAVAILABLE", "QUOTES_UNAVAILABLE", "SNAPSHOT_UNAVAILABLE"}
)
TRANSIENT_GATE_REASONS: Final = frozenset(
    {
        "QUOTE_STALE",
        "QUOTE_NO_BID",
        "QUOTE_CROSSED",
        "QUOTE_SPREAD_TOO_WIDE",
        "MARKET_NOT_LIVE",
        "CLOCK_SKEW",
    }
)


@dataclass(frozen=True)
class RecheckProblem:
    """Why a re-check did not pass. `transient`: try again; the brief stands."""

    text: str
    transient: bool = False


def _only_transient(failures: tuple[GateFailure, ...] | list[GateFailure]) -> bool:
    return bool(failures) and all(
        f.reason in TRANSIENT_GATE_REASONS and f.outcome is OutcomeClass.WAIT for f in failures
    )


def transient_reply(problem: RecheckProblem) -> InteractionReply:
    return reply(
        f"I could not re-check just now ({problem.text}). Nothing was changed. "
        "Press the button again in a minute."
    )


HELP: Final = (
    "/mammon status: what I am doing now\n"
    "/mammon review: run a review now\n"
    "/mammon pause and /mammon resume: stop and restart new cycles; resume also clears a halt\n"
    "/mammon cycle <id>: one cycle in detail\n"
    "/mammon positions: holdings and weights\n"
    "Buttons: Approve and Abort on a brief; Done and Cancel on an order card."
)


def reply(text: str, *buttons: ButtonAction) -> InteractionReply:
    return InteractionReply(text=text[:1900], buttons=tuple(buttons))


class Interactions:
    """`InteractionPort` on the workflows. `deps` may be set after the bot is built."""

    def __init__(self, deps: Deps | None = None) -> None:
        self.deps = deps

    def _deps(self) -> Deps:
        if self.deps is None:
            raise RuntimeError("the workflows are not wired yet")
        return self.deps

    # --- buttons ---------------------------------------------------------------------------

    async def on_button(self, press: ButtonPress) -> InteractionReply:
        deps = self._deps()
        async with deps.lock:
            return await self._on_button(deps, press)

    async def _on_button(self, deps: Deps, press: ButtonPress) -> InteractionReply:
        now = deps.clock.now_utc()
        refusal = check_press(
            press, place=Place.from_settings(deps.settings), ledger=deps.repo, now_utc=now
        )
        if refusal is not None:
            who = f"…{str(press.user_id)[-4:]}"
            # Always in the log; in #alerts once per code, user and day (review M3).
            log.warning(
                "press refused: %s %s by %s on %s",
                refusal.code,
                press.action.value,
                who,
                press.cycle_id,
            )
            if refusal.code == "BRIEF_CHANGED":
                # The stored brief no longer matches the one shown: possible tampering.
                await raise_standing_halt(
                    deps, "BRIEF_CHANGED", (f"Cycle {press.cycle_id}: the stored brief changed.",)
                )
            elif refusal.report_to_owner:
                await notify(
                    deps,
                    NoticeKind.WAIT,
                    f"PRESS_REFUSED:{refusal.code}:{who[1:]}:{session_day(now):%Y%m%d}",
                    f"A {press.action.value} press was refused ({refusal.code})",
                    (f"By user {who} on cycle {press.cycle_id}.",),
                )
            return refusal.reply
        cycle = deps.repo.get_cycle(press.cycle_id)
        assert cycle is not None  # checked by check_press
        handlers = {
            ButtonAction.APPROVE: self._approve,
            ButtonAction.CONFIRM: self._confirm,
            ButtonAction.ABORT: self._abort,
            ButtonAction.DONE: self._done,
            ButtonAction.RECHECK: self._done,
            ButtonAction.FINISH: self._finish,
            ButtonAction.CANCEL: self._cancel,
        }
        return await handlers[press.action](deps, cycle, press.user_id, now)

    async def _approve(
        self, deps: Deps, cycle: CycleRecord, user_id: int, now: datetime
    ) -> InteractionReply:
        stored = deps.repo.get_interrogation(cycle.cycle_id)
        assert stored is not None  # checked by check_press
        problem = await recheck(deps, cycle, stored, now)
        if problem is not None:
            if problem.transient:
                return transient_reply(problem)
            return await self._supersede(deps, cycle, problem.text)
        if cycle.exec_channel is ExecChannel.API:
            total = stored.report.total_notional_usd
            legs = len(stored.report.orders)
            return reply(f"Confirm buy of ${total} in {legs} order(s)?", ButtonAction.CONFIRM)
        return await approve_manual(deps, cycle, stored, user_id, now)

    async def _confirm(
        self, deps: Deps, cycle: CycleRecord, user_id: int, now: datetime
    ) -> InteractionReply:
        stored = deps.repo.get_interrogation(cycle.cycle_id)
        assert stored is not None
        problem = await recheck(deps, cycle, stored, now)
        if problem is not None:
            if problem.transient:
                return transient_reply(problem)
            return await self._supersede(deps, cycle, problem.text)
        try:
            await remember_baseline(deps, cycle.cycle_id)
        except PortError:
            return reply(
                "I cannot read the broker's orders right now. Nothing was changed; try again."
            )
        repo = deps.repo
        repo.decide_approval(
            cycle.cycle_id, decision=ApprovalDecision.APPROVED, approver_id=user_id, at_utc=now
        )
        repo.save_intents(intents_from_report(stored.report), now)
        updated = repo.transition(
            cycle.cycle_id,
            from_state=BotState.AWAITING_APPROVAL,
            to_state=BotState.EXECUTING,
            reason="APPROVED_API",
            payload_json="{}",
            at_utc=now,
        )
        approval = repo.get_approval(cycle.cycle_id)
        if approval is not None:
            await close(deps, approval.message, MessageStatus.APPROVED, "orders being sent")
        return reply(await execute_api(deps, updated))

    async def _supersede(self, deps: Deps, cycle: CycleRecord, problem: str) -> InteractionReply:
        repo = deps.repo
        now = deps.clock.now_utc()
        repo.decide_approval(
            cycle.cycle_id, decision=ApprovalDecision.SUPERSEDED, approver_id=None, at_utc=now
        )
        repo.transition(
            cycle.cycle_id,
            from_state=BotState.AWAITING_APPROVAL,
            to_state=BotState.IDLE,
            reason="RECHECK_FAILED",
            payload_json="{}",
            at_utc=now,
            outcome_class=OutcomeClass.SKIP,
        )
        approval = repo.get_approval(cycle.cycle_id)
        if approval is not None:
            await close(deps, approval.message, MessageStatus.SUPERSEDED, problem)
        result = await run_review(deps, trigger="RECHECK")
        follow = (
            "A new brief follows."
            if result.briefed
            else f"No new brief now ({result.code}). Nothing was bought."
        )
        return reply(f"Not approved: {problem}. {follow}")

    async def _abort(
        self, deps: Deps, cycle: CycleRecord, user_id: int, now: datetime
    ) -> InteractionReply:
        repo = deps.repo
        repo.decide_approval(
            cycle.cycle_id, decision=ApprovalDecision.ABORTED, approver_id=user_id, at_utc=now
        )
        repo.transition(
            cycle.cycle_id,
            from_state=BotState.AWAITING_APPROVAL,
            to_state=BotState.IDLE,
            reason=REASON_ABORTED,
            payload_json="{}",
            at_utc=now,
            outcome_class=OutcomeClass.SKIP,
        )
        approval = repo.get_approval(cycle.cycle_id)
        if approval is not None:
            await close(deps, approval.message, MessageStatus.ABORTED, "aborted by the owner")
        return reply("Aborted. No other brief today. Nothing was bought.")

    async def _done(
        self, deps: Deps, cycle: CycleRecord, user_id: int, now: datetime
    ) -> InteractionReply:
        report = await check_fills(deps, cycle)
        if not report.missing:
            await finish(deps, cycle, report)
            return reply("All legs filled. Recorded.")
        missing = ", ".join(report.missing)
        await notify(
            deps,
            NoticeKind.WAIT,
            f"LEGS_MISSING:{cycle.cycle_id}",
            f"Still missing: {missing}",
            ("Recheck after placing them, Finish with what filled, or Cancel.",),
            cycle_id=cycle.cycle_id,
            buttons=(ButtonAction.RECHECK, ButtonAction.FINISH, ButtonAction.CANCEL),
        )
        return reply(f"I do not see fills for: {missing}. Recheck, Finish or Cancel in #alerts.")

    async def _finish(
        self, deps: Deps, cycle: CycleRecord, user_id: int, now: datetime
    ) -> InteractionReply:
        report = await check_fills(deps, cycle)
        await finish(deps, cycle, report)
        return reply("Finished with what filled.")

    async def _cancel(
        self, deps: Deps, cycle: CycleRecord, user_id: int, now: datetime
    ) -> InteractionReply:
        report = await check_fills(deps, cycle)
        if report.any_order or any(
            i.status is IntentStatus.SUBMITTED for i in deps.repo.intents(cycle.cycle_id)
        ):
            return reply(
                "I see orders for this cycle (filled or still open), so it cannot be "
                "cancelled. Use Finish, or cancel them in the Moomoo app first."
            )
        await finish(deps, cycle, report)  # no fill: back to IDLE
        return reply("Cancelled. Nothing was bought.")

    # --- commands ---------------------------------------------------------------------------

    async def on_command(self, request: CommandRequest) -> InteractionReply:
        deps = self._deps()
        async with deps.lock:
            return await self._on_command(deps, request)

    async def _on_command(self, deps: Deps, request: CommandRequest) -> InteractionReply:
        now = deps.clock.now_utc()
        refusal = check_command(request, place=Place.from_settings(deps.settings))
        if refusal is not None:
            who = f"…{str(request.user_id)[-4:]}"
            log.warning(
                "command refused: /mammon %s (%s) by %s",
                request.name.value,
                refusal.code,
                who,
            )
            if refusal.report_to_owner:
                await notify(
                    deps,
                    NoticeKind.WAIT,
                    f"COMMAND_REFUSED:{refusal.code}:{who[1:]}:{session_day(now):%Y%m%d}",
                    f"A /mammon {request.name.value} was refused ({refusal.code})",
                    (f"By user {who}.",),
                )
            return refusal.reply
        repo = deps.repo
        if request.name is CommandName.HELP:
            return reply(HELP)
        if request.name is CommandName.PAUSE:
            repo.set_fact(FACT_PAUSED, "true", now)
            return reply("Paused: no new cycle until /mammon resume. An open cycle continues.")
        if request.name is CommandName.RESUME:
            return reply(await resume(deps, now))
        if request.name is CommandName.REVIEW:
            result = await run_review(deps, trigger="COMMAND")
            return reply(f"Review: {result.code}.")
        if request.name is CommandName.STATUS:
            return reply(await live_status_text(deps))
        if request.name is CommandName.CYCLE:
            return reply(cycle_text(deps, request.argument or ""))
        return reply(await positions_text(deps))


async def recheck(
    deps: Deps, cycle: CycleRecord, stored: StoredInterrogation, now: datetime
) -> RecheckProblem | None:
    """6.13 step 1: None when the fresh plan still matches the approved one.

    A problem is `transient` only when the account or the broker could not be read, or
    when every failing gate is one of TRANSIENT_GATE_REASONS (a wait). Anything else
    means the plan no longer holds, and the caller supersedes the brief.
    """
    old = stored.report
    try:
        snapshot = await take_snapshot(deps, cycle.cycle_id, now)
        lookup = await session_for(deps, session_day(now))
    except SnapshotFailure as failure:
        return RecheckProblem(
            f"the re-check could not read the account ({failure.reason})",
            transient=failure.reason in TRANSIENT_SNAPSHOT_REASONS,
        )
    except PortError:
        return RecheckProblem("the re-check could not read the broker", transient=True)
    if lookup.windows is None:
        return RecheckProblem("the market is closed")
    deps.repo.save_snapshot(snapshot)
    facts = session_facts(deps, cycle.session_date_et, excluding=cycle.cycle_id, now_utc=now)
    interrogation = build_report(
        snapshot,
        channel=cycle.exec_channel,
        session_windows=lookup.windows,
        now_utc=now,
        limits=deps.limits,
        facts=facts,
        entry_mode=deps.settings.card_entry_mode,
    )
    fresh = interrogation.report
    if not fresh.is_actionable:
        return RecheckProblem(
            f"a check failed on fresh data ({fresh.halt_reason})",
            # Transient only when the plan itself still has legs (money review MINOR).
            transient=bool(fresh.orders) and _only_transient(interrogation.gates.failures),
        )
    moved = plan_moved(old, fresh, deps.settings.card_entry_mode)
    if moved is not None:
        return RecheckProblem(moved)
    fresh_asks = {p.code: p.ask_price for p in snapshot.positions}
    for leg in old.orders:
        if leg.target_notional_usd < min_leg_usd(fresh_asks[leg.code], leg.qty_decimals):
            return RecheckProblem(
                f"the {leg.code.split('.')[1]} leg is now below its minimum order"
            )
    # The approved legs themselves, not only the fresh plan, must pass the gates on fresh
    # data: zero leverage (G2: legs plus fees within the cash), the reserve (G9), friction
    # (G5), session and quotes.
    #
    # Legs the owner places by amount cost what the card says, so the plan-time safety
    # buffer is not demanded again on top of them: a one-cent move in the exchange rate
    # would otherwise refuse every approval of a plan limited by the net cash. Legs sent
    # as a fixed quantity (the API channel, a Quantity-mode card) can cost up to 1% more
    # than their target, so they keep the whole buffer as before (review L1).
    fixed_quantity = (
        cycle.exec_channel is ExecChannel.API or deps.settings.card_entry_mode is CardEntryMode.QTY
    )
    approved = evaluate_gates(
        snapshot,
        old.orders,
        session_windows=lookup.windows,
        now_utc=now,
        limits=deps.limits,
        facts=facts,
        require_buffer=fixed_quantity,
        max_quote_age=quote_age_limit(cycle.exec_channel, deps.settings.card_entry_mode),
    )
    if not approved.all_passed:
        first = approved.failures[0]
        if first.gate in ("G2", "G9"):
            return RecheckProblem(f"the approved amounts no longer fit your cash ({first.reason})")
        return RecheckProblem(
            f"a check failed on the approved amounts ({first.reason})",
            transient=_only_transient(approved.failures),
        )
    return None


def plan_moved(
    old: InterrogationReport, fresh: InterrogationReport, mode: CardEntryMode
) -> str | None:
    old_legs = {leg.code: leg for leg in old.orders}
    new_legs = {leg.code: leg for leg in fresh.orders}
    if set(old_legs) != set(new_legs):
        return "the set of ETFs to buy changed"
    for code, leg in old_legs.items():
        new = new_legs[code]
        if abs(new.target_notional_usd - leg.target_notional_usd) > MAX_LEG_MOVE_USD:
            return f"{code.split('.')[1]} moved by more than $1.00"
        if (mode is CardEntryMode.QTY or old.exec_channel is ExecChannel.API) and (
            abs(new.ref_ask_price - leg.ref_ask_price) > MAX_ASK_MOVE * leg.ref_ask_price
        ):
            return f"the {code.split('.')[1]} price moved by more than 1%"
    return None


async def approve_manual(
    deps: Deps,
    cycle: CycleRecord,
    stored: StoredInterrogation,
    user_id: int,
    now: datetime,
    *,
    reason: str = "APPROVED_MANUAL",
) -> InteractionReply:
    """The approved amounts, exactly, on a card (6.13 step 2); intents first (A14).

    The broker's current orders are stored as the baseline before anything is decided,
    so the owner's fills can never be mistaken for older orders (review M3).
    """
    repo = deps.repo
    try:
        await remember_baseline(deps, cycle.cycle_id)
    except PortError:
        return reply("I cannot read the broker's orders right now. Nothing was changed; try again.")
    repo.decide_approval(
        cycle.cycle_id, decision=ApprovalDecision.APPROVED, approver_id=user_id, at_utc=now
    )
    intents = intents_from_report(stored.report)
    repo.save_intents(intents, now)
    repo.transition(
        cycle.cycle_id,
        from_state=BotState.AWAITING_APPROVAL,
        to_state=BotState.AWAITING_MANUAL_FILL,
        reason=reason,
        payload_json="{}",
        at_utc=now,
    )
    try:
        await post_card(deps, cycle.cycle_id, intents)
    except PortError:
        return reply("Approved, but the order card could not be posted yet; I will retry.")
    return reply("Approved. The order card is in #approvals.")


async def resume(deps: Deps, now: datetime) -> str:
    """Clear the pause and a standing halt, and release a halted cycle (plan 6.16)."""
    repo = deps.repo
    repo.set_fact(FACT_PAUSED, "false", now)
    cleared = standing_halt(deps)
    if cleared:
        repo.set_fact(FACT_STANDING_HALT, "", now)
        deps.desk.resolve(f"HALT:{cleared}")
    cycle = repo.open_cycle()
    if cycle is not None and cycle.state is BotState.HALTED_RISK_GUARD:
        repo.transition(
            cycle.cycle_id,
            from_state=BotState.HALTED_RISK_GUARD,
            to_state=BotState.IDLE,
            reason="RESUMED",
            payload_json="{}",
            at_utc=now,
        )
        if cycle.outcome:
            deps.desk.resolve(f"HALT:{cycle.outcome}")
        await announce(deps, OutcomeClass.SKIP, "RESUMED", cycle.cycle_id)
        return f"Resumed. Cycle {cycle.cycle_id} is closed; the next review checks the cause again."
    return "Resumed." + (f" The standing halt ({cleared}) is cleared." if cleared else "")


def _myt(moment: datetime) -> str:
    return f"{to_malaysia(moment):%Y-%m-%d %H:%M} MYT"


def _next_deadline(deps: Deps, cycle: CycleRecord) -> str | None:
    stored = deps.repo.get_interrogation(cycle.cycle_id)
    if cycle.state is BotState.AWAITING_APPROVAL and stored is not None:
        return f"approve by {_myt(stored.report.approve_by_utc)}"
    if cycle.state is BotState.AWAITING_MANUAL_FILL and stored is not None:
        return f"place the orders by {_myt(stored.report.execute_by_utc)}"
    if cycle.state is BotState.AWAITING_T1_FX_SWEEP:
        calendar = deps.calendars.get(cycle.session_date_et)
        return f"conversion expected {expected_sweep_date(cycle.session_date_et, calendar)}"
    return None


def status_text(deps: Deps) -> str:
    """From the ledger only (the terminal's `mammon status`, and the start of Discord's)."""
    repo = deps.repo
    lines = [f"Stage {deps.settings.stage.value}. Mammon {__version__}."]
    if repo.get_fact(FACT_PAUSED) == "true":
        lines.append("Paused.")
    if halted := standing_halt(deps):
        lines.append(f"Halted: {halted}. /mammon resume after you have looked.")
    cycle = repo.open_cycle()
    if cycle is None:
        lines.append("No cycle is open.")
    else:
        line = f"Cycle {cycle.cycle_id} is {cycle.state.value} since {_myt(cycle.updated_at_utc)}."
        deadline = _next_deadline(deps, cycle)
        lines.append(f"{line} Next: {deadline}." if deadline else line)
    review = last_review(deps)
    if review is None:
        lines.append("No review attempt recorded yet.")
    else:
        lines.append(
            f"Last review: {_myt(review.at_utc)}, {review.code} "
            f"(attempt {review.attempts} of session {review.session}, {review.trigger})."
        )
    read = repo.get_fact(FACT_LAST_BROKER_READ)
    lines.append(
        f"Last broker read: {_myt(datetime.fromisoformat(read))}."
        if read
        else "Last broker read: none yet."
    )
    return "\n".join(lines)


async def live_status_text(deps: Deps) -> str:
    """Discord's `/mammon status`: the ledger's view, OpenD now, and the host's memory."""
    lines = [status_text(deps)]
    health = await deps.call(deps.broker.health)
    lines.append(
        f"OpenD: {'reachable' if health.reachable else 'not reachable'}, "
        f"logged in: {'yes' if health.usable else 'no'} ({health.program_status})."
    )
    lines.extend(deps.host_info())
    return "\n".join(lines)


def cycle_text(deps: Deps, cycle_id: str) -> str:
    cycle = deps.repo.get_cycle(cycle_id.strip())
    if cycle is None:
        return "No such cycle."
    lines = [f"Cycle {cycle.cycle_id}: {cycle.state.value}, outcome {cycle.outcome or '-'}."]
    for row in deps.repo.transitions(cycle.cycle_id):
        lines.append(
            f"{row.created_at_utc:%m-%d %H:%M}Z "
            f"{row.from_state.value} -> {row.to_state.value} ({row.reason})"
        )
    for tracked in deps.repo.intents(cycle.cycle_id):
        lines.append(
            f"{tracked.intent.code} ${tracked.intent.target_notional_usd}: {tracked.status.value}"
        )
    return "\n".join(lines)


async def positions_text(deps: Deps) -> str:
    try:
        account = await deps.account()
        held = await deps.call(deps.broker.positions, account)
    except PortError as error:
        return f"I cannot read the positions now ({type(error).__name__})."
    values = {p.code: p.market_val for p in held if p.code in TRADE_UNIVERSE}
    total = sum(values.values(), start=Decimal(0))
    lines = []
    for code in TRADE_UNIVERSE:
        value = values.get(code, Decimal(0))
        weight = Decimal(0) if total == 0 else value / total * 100
        lines.append(
            f"{code.split('.')[1]}: ${value:.2f}, {weight:.1f}% "
            f"(target {TARGET_WEIGHTS[code] * 100:.0f}%)"
        )
    return "\n".join(lines)


async def terminal_approve(deps: Deps, cycle_id: str) -> str:
    """`mammon approve <cycle>`: the fallback when Discord cannot be reached (amendment A3).

    The person at the terminal is the owner, so check 1 is the terminal itself and the
    button token (which only exists on the Discord message) is not asked for. Everything
    else is checked as for a press: the cycle is awaiting approval, the approval is
    undecided, the stored brief is intact and matches it, the deadline has not passed,
    and the plan still holds on fresh data.
    """
    async with deps.lock:
        approver = deps.settings.discord_approver_user_id
        if approver is None:
            return "DISCORD_APPROVER_USER_ID is not set: the approval needs the approver's id."
        cycle = deps.repo.get_cycle(cycle_id)
        if cycle is None or cycle.state is not BotState.AWAITING_APPROVAL:
            return "That cycle is not awaiting approval. Nothing was changed."
        if not cycle.stage.posts_actionable_cards and cycle.stage is not Stage.DEV:
            return "That cycle has no approval step. Nothing was changed."
        if deps.settings.stage is not cycle.stage:
            # The same rule as a press (review M2): never across a stage change.
            return (
                f"That cycle belongs to stage {cycle.stage.value}; the settings say "
                f"{deps.settings.stage.value}. Nothing was changed."
            )
        if cycle.exec_channel is ExecChannel.API:
            return (
                "API cycles are approved in Discord only (the Confirm step). Nothing was changed."
            )
        approval = deps.repo.get_approval(cycle_id)
        stored = deps.repo.get_interrogation(cycle_id)
        now = deps.clock.now_utc()
        if approval is None or stored is None or approval.decision is not None:
            return "There is no undecided approval for that cycle. Nothing was changed."
        if (
            not stored.intact
            or approval.brief_hash != stored.brief_hash
            or stored.report.approval_token_hash != approval.token_hash
        ):
            return "The stored brief no longer matches the one shown. Nothing was changed."
        if now >= min(approval.approve_by_utc, stored.report.approve_by_utc):
            return "The approval deadline has passed. Nothing was changed."
        problem = await recheck(deps, cycle, stored, now)
        if problem is not None:
            if problem.transient:
                return transient_reply(problem).text
            return f"Not approved: {problem.text}. Nothing was bought."
        answer = await approve_manual(
            deps, cycle, stored, approver, now, reason="APPROVED_TERMINAL"
        )
        return answer.text
