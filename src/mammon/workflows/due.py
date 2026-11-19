"""Act when due, not when the clock strikes (second plan WP-02).

The minute job asks "what is due now?" after the timers, so a job missed while the host
was off or asleep is done at the next minute:

- **settlement**: while a cycle waits for the ringgit conversion, the balances are read
  from 09:05 Malaysia time on the morning after the trade (the 09:05 job's own moment:
  the sweep runs at about 09:00, so nothing earlier can tell CLEAN or OVERDUE apart from
  a funds display that lags the fills), then at most once an hour, and never between
  midnight and 09:05 (one T1 audit record each read); an unreadable account is tried
  again after 15 minutes;
- **interest**: a cash-flow day D is read from 09:05 Malaysia time on D+1, as the 09:05
  job always did, so a late booking is not missed; after a failed read, again after
  15 minutes;
- **review**: in an open session, from the poll time (09:40 New York) to the end of the
  review window and outside quiet hours, while no brief was raised, nothing approved or
  aborted, and no cycle is open: the first attempt of the session, then a re-poll every
  `MAMMON_REPOLL_MIN` minutes (0: no re-poll), at most 24 attempts a session;
- **status line**: once a session, one line in `#log` when the review cannot run at all
  (paused, halted, a cycle of an earlier session still open), cases that are otherwise
  silent.

Every check decides from the ledger and the exchange calendar first; the broker is read
only when something is due. Broker and Discord failures end as waits or log lines, never
as an exception (the minute job turns an exception into an UNEXPECTED_ERROR halt).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Final

from mammon.domain.calendar import NEW_YORK, in_review_window, to_malaysia, windows
from mammon.domain.contracts import BotState
from mammon.ports.notifier import NoticeKind
from mammon.ports.repo import FACT_PAUSED
from mammon.workflows.context import (
    Deps,
    last_review,
    notify,
    session_day,
    session_facts,
    stage_matches,
    standing_halt,
)
from mammon.workflows.review import REPOLL, ReviewResult, run_review
from mammon.workflows.t1_reconcile import (
    FACT_INTEREST_READ,
    FACT_INTEREST_TRIED,
    check_interest,
    check_settlement,
)

POLL_TIME_NY: Final = time(9, 40)
MORNING_CHECK_MYT: Final = time(9, 5)  # the settlement and interest job's own time
SETTLEMENT_EVERY: Final = timedelta(hours=1)
RETRY_AFTER: Final = timedelta(minutes=15)
MAX_ATTEMPTS: Final = 24
FACT_SETTLEMENT_TRIED: Final = "settlement_tried"  # "<cycle id>|<time>" of an unreadable try
FACT_STATUS_LINE: Final = "status_line_session"  # the session whose status line was posted


def after_morning_check(now: datetime) -> bool:
    return to_malaysia(now).time().replace(tzinfo=None) >= MORNING_CHECK_MYT


def _time_fact(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


# --- settlement -----------------------------------------------------------------------------


async def settlement_due(deps: Deps) -> str | None:
    """The settlement read, when a cycle waits for the sweep and a read is due."""
    repo = deps.repo
    cycle = repo.open_cycle()
    if cycle is None or cycle.state is not BotState.AWAITING_T1_FX_SWEEP:
        return None
    if not stage_matches(deps, cycle):
        return None  # the tick says so; the cycle is left alone
    now = deps.clock.now_utc()
    # Decisive reads only: on or after the morning after the trade, from 09:05 Malaysia
    # time (money review MAJOR-1 and MAJOR-2).
    if not after_morning_check(now):
        return None
    if to_malaysia(now).date() <= cycle.session_date_et:
        return None
    audits = repo.t1_audits(cycle.cycle_id)
    if audits and now - audits[-1].audited_at_utc < SETTLEMENT_EVERY:
        return None
    tried = repo.get_fact(FACT_SETTLEMENT_TRIED) or ""
    tried_cycle, _, tried_at = tried.partition("|")
    last_try = _time_fact(tried_at) if tried_cycle == cycle.cycle_id else None
    if last_try is not None and now - last_try < RETRY_AFTER:
        return None
    result = await check_settlement(deps, cycle)
    if result == "UNREADABLE":
        repo.set_fact(FACT_SETTLEMENT_TRIED, f"{cycle.cycle_id}|{now.isoformat()}", now)
    return f"settlement {result}"


# --- interest -------------------------------------------------------------------------------


async def interest_due(deps: Deps) -> str | None:
    """The cash-flow read for interest (F2 rule 5), when a day is still unread."""
    repo = deps.repo
    now = deps.clock.now_utc()
    # Day D is read from 09:05 Malaysia time on D+1 (money review MAJOR-3).
    lag = 1 if after_morning_check(now) else 2
    through = to_malaysia(now).date() - timedelta(days=lag)
    last = repo.get_fact(FACT_INTEREST_READ)
    if last:
        try:
            if date.fromisoformat(last) >= through:
                return None
        except ValueError:
            pass  # unreadable: read again; check_interest starts from the look-back
    last_try = _time_fact(repo.get_fact(FACT_INTEREST_TRIED))
    if last_try is not None and now - last_try < RETRY_AFTER:
        return None
    read = await check_interest(deps, through=through)
    return "interest READ" if read else "interest UNREADABLE"


# --- review ---------------------------------------------------------------------------------


def poll_time(day: date) -> datetime:
    return datetime.combine(day, POLL_TIME_NY, tzinfo=NEW_YORK)


def _in_reviewable_part_of_session(deps: Deps, now: datetime) -> bool:
    """From the calendar alone: an open session, at or after the poll time, inside the
    review window and outside quiet hours."""
    day = session_day(now)
    session = deps.calendars.get(day).session(day)
    if session is None or now < poll_time(day):
        return False
    if not in_review_window(
        now, windows(session, deps.settings.approval_cutoff_min), approved=False
    ):
        return False
    quiet = deps.settings.quiet_hours_myt
    return not quiet.contains(to_malaysia(now).time().replace(tzinfo=None))


async def review_due(
    deps: Deps, *, first_trigger: str = "DUE", at_start: bool = False
) -> ReviewResult | str:
    """A review when one is due; otherwise the reason it is not (for the log only).

    `at_start` (the catch-up after a restart) skips the re-poll interval, so a restart
    tries at once; the 24-attempt limit still applies, and systemd's start limit bounds
    a restart loop.
    """
    repo = deps.repo
    now = deps.clock.now_utc()
    if repo.open_cycle() is not None:
        return "CYCLE_OPEN"
    if repo.get_fact(FACT_PAUSED) == "true":
        return "PAUSED"
    if standing_halt(deps):
        return "HALTED"
    if not _in_reviewable_part_of_session(deps, now):
        return "NOT_IN_SESSION"
    day = session_day(now)
    facts = session_facts(deps, day, now_utc=now)
    if facts.briefs_this_session or facts.approved_this_session or facts.aborted_this_session:
        return "DONE_FOR_SESSION"
    previous = last_review(deps)
    if previous is not None and previous.session == day:
        if previous.attempts >= MAX_ATTEMPTS:
            return "ATTEMPTS_USED"
        if not at_start:
            if deps.settings.repoll_min == 0:
                return "REPOLL_OFF"
            if now - previous.at_utc < timedelta(minutes=deps.settings.repoll_min):
                return "NOT_YET"
        return await run_review(deps, trigger=first_trigger if at_start else REPOLL)
    return await run_review(deps, trigger=first_trigger)


# --- the daily status line ------------------------------------------------------------------


async def status_line(deps: Deps) -> str | None:
    """Once a session: say why no review can run (paused, halted, an older cycle open)."""
    repo = deps.repo
    now = deps.clock.now_utc()
    if not _in_reviewable_part_of_session(deps, now):
        return None
    day = session_day(now)
    if repo.get_fact(FACT_STATUS_LINE) == day.isoformat():
        return None
    cycle = repo.open_cycle()
    halted = standing_halt(deps)
    if repo.get_fact(FACT_PAUSED) == "true":
        text = "Paused: no review this session. /mammon resume to continue."
    elif halted:
        text = f"Halted ({halted}): no review this session. Look, then /mammon resume."
    elif cycle is not None and cycle.session_date_et != day:
        since = to_malaysia(cycle.updated_at_utc)
        text = (
            f"Cycle {cycle.cycle_id} is {cycle.state.value} since {since:%Y-%m-%d %H:%M} MYT: "
            "no new review until it closes."
        )
    else:
        return None  # the review speaks for itself
    sent = await notify(deps, NoticeKind.LOG, f"STATUS:{day:%Y%m%d}", text)
    if sent is not None:
        repo.set_fact(FACT_STATUS_LINE, day.isoformat(), now)
    return "STATUS_POSTED"


# --- the minute job's second half -----------------------------------------------------------


async def run_due(deps: Deps) -> str:
    """Everything due now, in order. Returns what ran, for the log ("" when nothing)."""
    done: list[str] = []
    for step in (settlement_due, interest_due):
        result = await step(deps)
        if result:
            done.append(result)
    review = await review_due(deps)
    if isinstance(review, ReviewResult):
        done.append(f"review {review.code}")
    if await status_line(deps):
        done.append("status line")
    return "; ".join(done)
