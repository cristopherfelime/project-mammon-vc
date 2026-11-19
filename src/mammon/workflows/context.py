"""What every workflow needs: the ports, the settings, and a few shared steps.

Workflows depend on ports, config and the pure domain only (plan 6.1); no adapter is
imported here. The broker port is blocking, so every broker and exchange-rate call goes
through `asyncio.to_thread` (plan 6.3).
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Final, TypeVar

from mammon.config.settings import Settings
from mammon.domain.calendar import (
    CalendarRangeError,
    SessionWindows,
    UsCalendar,
    merge_with_broker,
    to_new_york,
    windows,
)
from mammon.domain.contracts import BotState, ExecChannel, OutcomeClass, Stage
from mammon.domain.gates import CycleFacts, GateLimits
from mammon.ports.broker import AccountRef, BrokerPort
from mammon.ports.clock import ClockPort
from mammon.ports.errors import NotifierUnavailable
from mammon.ports.fx import FxRatePort
from mammon.ports.interactions import ButtonAction
from mammon.ports.notifier import MessageRef, MessageStatus, Notice, NoticeKind, NotifierPort
from mammon.ports.repo import FACT_FRACTIONAL_API, CycleRecord, RepoPort
from mammon.workflows.alert_desk import AlertDesk, MemoryAlerts

log = logging.getLogger("mammon.workflows")
T = TypeVar("T")

# Small facts the workflows keep in the ledger's kv table, beside the port's three.
FACT_STANDING_HALT: Final = "standing_halt"  # a halt not tied to an open cycle (6.16)
FACT_MICRO_DEBIT: Final = "micro_debit_carried"  # F2 rule 3: a ringgit debit was carried
FACT_LAST_REVIEW: Final = "last_review"  # every review attempt, JSON (second plan WP-02 d)
FACT_LAST_BROKER_READ: Final = "last_broker_read"  # the last snapshot that read the broker
REASON_BRIEF_POSTED: Final = "BRIEF_POSTED"
REASON_SHADOW_BRIEF: Final = "SHADOW_BRIEF_POSTED"
REASON_ABORTED: Final = "ABORTED"


def new_token() -> str:
    """12 random URL-safe characters for a brief's buttons (plan 6.12)."""
    return secrets.token_urlsafe(9)


def new_suffix() -> str:
    return secrets.token_hex(2)


def no_host_info() -> Sequence[str]:
    return ()


class Calendars:
    """The exchange calendar, rebuilt when a date falls outside its range (finding F11)."""

    def __init__(self) -> None:
        self._calendar: UsCalendar | None = None

    def get(self, day: date) -> UsCalendar:
        if self._calendar is None:
            self._calendar = UsCalendar.around(day)
        try:
            self._calendar.session(day)
        except CalendarRangeError:
            self._calendar = UsCalendar.around(day)
        return self._calendar


@dataclass
class Deps:
    settings: Settings
    broker: BrokerPort
    repo: RepoPort
    notifier: NotifierPort
    fx: FxRatePort
    clock: ClockPort
    calendars: Calendars = field(default_factory=Calendars)
    token: Callable[[], str] = new_token
    suffix: Callable[[], str] = new_suffix
    # One workflow step at a time: a press, a job and a command never interleave.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # False for one-off terminal runs: their notices do not count as sent for the bot.
    record_alerts: bool = True
    # Lines about the machine (memory) for /mammon status; an adapter supplies them.
    host_info: Callable[[], Sequence[str]] = no_host_info
    _account: AccountRef | None = None
    _memory_alerts: MemoryAlerts = field(default_factory=MemoryAlerts)

    @property
    def desk(self) -> AlertDesk:
        ledger = self.repo if self.record_alerts else self._memory_alerts
        return AlertDesk(self.notifier, ledger, self.clock.now_utc)

    async def call(self, function: Callable[..., T], *args: Any) -> T:
        """A blocking port call, off the event loop."""
        return await asyncio.to_thread(function, *args)

    async def account(self) -> AccountRef:
        if self._account is None:
            self._account = await self.call(self.broker.resolve_account, self.settings.acc_suffix)
        return self._account

    @property
    def limits(self) -> GateLimits:
        s = self.settings
        return GateLimits(
            max_cycle_usd=s.max_cycle_usd,
            max_friction=s.max_friction,
            drift_reserve=s.drift_reserve,
            safety_buffer_usd=s.safety_buffer_usd,
        )

    def channel(self) -> ExecChannel:
        """The API channel only at LIVE_API with fractional orders proven (plan 6.2)."""
        if self.settings.stage.may_place_orders and (
            self.repo.get_fact(FACT_FRACTIONAL_API) == "true"
        ):
            return ExecChannel.API
        return ExecChannel.MANUAL_CARD


# --- the session ------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionLookup:
    windows: SessionWindows | None
    disagreement: bool


async def session_for(deps: Deps, day: date) -> SessionLookup:
    """Today's session, the calendar merged cautiously with the broker (plan 6.8)."""
    calendar_session = deps.calendars.get(day).session(day)
    broker_day = await deps.call(deps.broker.trading_day, day)
    merged = merge_with_broker(day, calendar_session, broker_day.kind.value)
    if merged.session is None:
        return SessionLookup(None, merged.disagreement)
    return SessionLookup(
        windows(merged.session, deps.settings.approval_cutoff_min), merged.disagreement
    )


def session_day(moment: datetime) -> date:
    return to_new_york(moment).date()


# --- what the ledger says about a session ----------------------------------------------------


@dataclass(frozen=True)
class LastReview:
    """The newest review attempt, kept in one fact: not every attempt creates a cycle."""

    at_utc: datetime
    session: date
    code: str
    attempts: int  # attempts for `session` so far
    trigger: str


def last_review(deps: Deps) -> LastReview | None:
    raw = deps.repo.get_fact(FACT_LAST_REVIEW)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return LastReview(
            at_utc=datetime.fromisoformat(data["at_utc"]),
            session=date.fromisoformat(data["session"]),
            code=str(data["code"]),
            attempts=int(data["attempts"]),
            trigger=str(data["trigger"]),
        )
    except (ValueError, KeyError, TypeError):
        log.warning("the last_review fact is unreadable; starting the count again")
        return None


def record_review(deps: Deps, *, at_utc: datetime, session: date, code: str, trigger: str) -> None:
    previous = last_review(deps)
    attempts = previous.attempts + 1 if previous and previous.session == session else 1
    value = json.dumps(
        {
            "at_utc": at_utc.isoformat(),
            "session": session.isoformat(),
            "code": code,
            "attempts": attempts,
            "trigger": trigger,
        }
    )
    deps.repo.set_fact(FACT_LAST_REVIEW, value, at_utc)


def briefed(deps: Deps, cycle: CycleRecord) -> bool:
    """A brief that reached the owner: its approval request is stored, or it was a shadow
    brief. A brief whose post failed does not use up one of the day's three (review L5)."""
    if deps.repo.get_approval(cycle.cycle_id) is not None:
        return True
    return any(row.reason == REASON_SHADOW_BRIEF for row in deps.repo.transitions(cycle.cycle_id))


UNRECONCILED_WINDOW: Final = timedelta(hours=36)
SETTLED_REASONS: Final = frozenset({"SWEEP_CLEAR", "FILLS_DONE_NO_SWEEP"})


def unreconciled_fill(deps: Deps, day: date, now_utc: datetime) -> bool:
    """G1's third clause (spec 2.1): a fill in the last 36 hours that never settled.

    A cycle that recorded orders but ended without SWEEP_CLEAR or FILLS_DONE_NO_SWEEP
    (cancelled, resumed after a halt) may still leave ringgit locked (review M7).
    """
    for offset in range(3):
        for cycle in deps.repo.cycles_for_session(day - timedelta(days=offset)):
            orders = deps.repo.recorded_orders(cycle.cycle_id)
            if not any(
                o.order.dealt_qty > 0 and now_utc - o.seen_at_utc <= UNRECONCILED_WINDOW
                for o in orders
            ):
                continue
            reasons = {row.reason for row in deps.repo.transitions(cycle.cycle_id)}
            if not reasons & SETTLED_REASONS:
                return True
    return False


def session_facts(
    deps: Deps, day: date, *, excluding: str | None = None, now_utc: datetime | None = None
) -> CycleFacts:
    """G1's and G7's facts from the ledger, never from a button (Phase 2 review)."""
    cycles = [c for c in deps.repo.cycles_for_session(day) if c.cycle_id != excluding]
    now = deps.clock.now_utc() if now_utc is None else now_utc
    return CycleFacts(
        other_cycle_open=any(c.is_open for c in cycles),
        approved_this_session=any(c.approved_at_utc is not None for c in cycles),
        briefs_this_session=sum(1 for c in cycles if briefed(deps, c)),
        aborted_this_session=any(c.outcome == REASON_ABORTED for c in cycles),
        unreconciled_fill_36h=unreconciled_fill(deps, day, now),
    )


def stage_matches(deps: Deps, cycle: CycleRecord) -> bool:
    """A cycle is worked only at the stage it was created at (review: stage mismatch).

    The ledger outlives a stage change; acting on a real cycle with another stage's broker
    (DEV's fake one, say) could close it with simulated data.
    """
    return cycle.stage is deps.settings.stage


async def stage_mismatch(deps: Deps, cycle: CycleRecord) -> None:
    await notify(
        deps,
        NoticeKind.WAIT,
        f"STAGE_MISMATCH:{cycle.cycle_id}",
        f"Cycle {cycle.cycle_id} belongs to stage {cycle.stage.value}; "
        f"the bot runs at {deps.settings.stage.value}",
        (f"I leave it alone. Restart at stage {cycle.stage.value} to finish it.",),
    )


# --- telling the owner --------------------------------------------------------------------------


async def notify(
    deps: Deps,
    kind: NoticeKind,
    key: str,
    title: str,
    lines: tuple[str, ...] = (),
    *,
    cycle_id: str | None = None,
    buttons: tuple[ButtonAction, ...] = (),
) -> MessageRef | None:
    """Post a notice through the alert desk. Discord being down is logged, never raised."""
    notice = Notice(
        kind=kind, key=key[:80], title=title[:200], lines=lines, cycle_id=cycle_id, buttons=buttons
    )
    try:
        return await deps.desk.send(notice)
    except NotifierUnavailable as error:
        log.warning("notice %s not posted: %s", key, error)
        return None


async def close(deps: Deps, ref: MessageRef, status: MessageStatus, note: str) -> bool:
    """Close a brief or card; False when Discord could not be reached (logged)."""
    try:
        await deps.notifier.close_message(ref, status, note)
    except NotifierUnavailable as error:
        log.warning("message not closed: %s", error)
        return False
    return True


OUTCOME_KIND: Final = {
    OutcomeClass.SKIP: NoticeKind.LOG,
    OutcomeClass.WAIT: NoticeKind.WAIT,
    OutcomeClass.HALT: NoticeKind.HALT,
}


async def end_cycle(
    deps: Deps,
    cycle_id: str,
    *,
    from_state: BotState,
    reason: str,
    outcome: OutcomeClass,
    lines: tuple[str, ...] = (),
    quiet: bool = False,
) -> None:
    """End a cycle as a skip or wait (IDLE) or a halt (HALTED_RISK_GUARD), and say so.

    `quiet` leaves out the message (a re-poll that ended as the attempt before it)."""
    target = BotState.HALTED_RISK_GUARD if outcome is OutcomeClass.HALT else BotState.IDLE
    deps.repo.transition(
        cycle_id,
        from_state=from_state,
        to_state=target,
        reason=reason,
        payload_json="{}",
        at_utc=deps.clock.now_utc(),
        outcome_class=outcome,
    )
    if not quiet:
        await announce(deps, outcome, reason, cycle_id, lines)


async def announce(
    deps: Deps,
    outcome: OutcomeClass,
    reason: str,
    cycle_id: str | None,
    lines: tuple[str, ...] = (),
) -> None:
    kind = OUTCOME_KIND[outcome]
    where = f" (cycle {cycle_id})" if cycle_id else ""
    if outcome is OutcomeClass.SKIP:
        title = f"Skipped: {reason}{where}"
    elif outcome is OutcomeClass.WAIT:
        title = f"Waiting: {reason}{where}. This clears by itself."
    else:
        title = f"Halted: {reason}{where}. Look, then /mammon resume."
    key = f"{outcome.value}:{reason}" if outcome is not OutcomeClass.SKIP else f"LOG:{reason}"
    await notify(deps, kind, key, title, lines, cycle_id=None)


def standing_halt(deps: Deps) -> str | None:
    value = deps.repo.get_fact(FACT_STANDING_HALT)
    return value or None


async def raise_standing_halt(deps: Deps, reason: str, lines: tuple[str, ...] = ()) -> None:
    """A halt not tied to one open cycle: no new cycle until `/mammon resume` (plan 6.16)."""
    deps.repo.set_fact(FACT_STANDING_HALT, reason, deps.clock.now_utc())
    await announce(deps, OutcomeClass.HALT, reason, None, lines)


def stage_label(stage: Stage) -> str:
    return stage.value
