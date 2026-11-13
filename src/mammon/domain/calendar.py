"""Sessions, deadlines and settlement dates (plan 6.8, 6.15, amendment A7).

Three sources, in rising order of authority: the `XNYS` exchange calendar, the broker's
trading-day list, and the live market state. This module merges the first two; the live
state is gate G3's business. Where calendar and broker disagree, the more cautious answer
wins (closed, or the earlier close) and the disagreement is reported for one alert.

Pure: the calendar is built for explicit dates, never "from today" (finding F11), and no
function reads the clock. Time arrives as an argument.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Final, Literal
from zoneinfo import ZoneInfo

import exchange_calendars

NEW_YORK: Final = ZoneInfo("America/New_York")
MALAYSIA: Final = timezone(timedelta(hours=8), "MYT")  # no daylight saving since 1982

EARLY_CLOSE_NY: Final = time(13, 0)
REVIEW_OPENS_AFTER: Final = timedelta(minutes=5)
EXECUTE_BEFORE_CLOSE: Final = timedelta(minutes=10)
FILL_WATCH_AFTER_CLOSE: Final = timedelta(minutes=15)
SWEEP_OVERDUE_BUSINESS_DAYS: Final = 3

# The broker's view of a date (`ports.broker.TradingDayKind` values; domain cannot import
# ports, so the values are spelled here).
BrokerDayKind = Literal["WHOLE", "MORNING", "AFTERNOON", "CLOSED", "UNKNOWN"]


class CalendarRangeError(ValueError):
    """A date outside the range the calendar was built for."""


@dataclass(frozen=True)
class Session:
    day: date  # the New York trade date
    open_utc: datetime
    close_utc: datetime

    @property
    def early_close(self) -> bool:
        return self.close_utc.astimezone(NEW_YORK).time() < time(16, 0)


@dataclass(frozen=True)
class SessionWindows:
    """The deadlines of one session (plan 6.8)."""

    session: Session
    review_from_utc: datetime  # open + 5 minutes
    approve_by_utc: datetime  # close - the approval cutoff
    execute_by_utc: datetime  # close - 10 minutes
    fill_watch_end_utc: datetime  # close + 15 minutes


def windows(session: Session, approval_cutoff_min: int) -> SessionWindows:
    if not 15 <= approval_cutoff_min <= 30:
        raise ValueError("the approval cutoff must be 15 to 30 minutes (amendment A7)")
    return SessionWindows(
        session=session,
        review_from_utc=session.open_utc + REVIEW_OPENS_AFTER,
        approve_by_utc=session.close_utc - timedelta(minutes=approval_cutoff_min),
        execute_by_utc=session.close_utc - EXECUTE_BEFORE_CLOSE,
        fill_watch_end_utc=session.close_utc + FILL_WATCH_AFTER_CLOSE,
    )


def in_review_window(now_utc: datetime, session_windows: SessionWindows, *, approved: bool) -> bool:
    """Gate G3's time part: from open + 5 minutes to `approve_by`, or `execute_by` once approved."""
    end = session_windows.execute_by_utc if approved else session_windows.approve_by_utc
    return session_windows.review_from_utc <= now_utc < end


def to_malaysia(moment: datetime) -> datetime:
    _require_aware(moment)
    return moment.astimezone(MALAYSIA)


def to_new_york(moment: datetime) -> datetime:
    _require_aware(moment)
    return moment.astimezone(NEW_YORK)


def _require_aware(moment: datetime) -> None:
    if moment.utcoffset() is None:
        raise ValueError("a time without a zone cannot be placed on a calendar")


class UsCalendar:
    """The `XNYS` calendar for an explicit range of dates."""

    def __init__(self, first: date, last: date) -> None:
        if last <= first:
            raise ValueError("the calendar range must run forwards")
        self._first = first
        self._last = last
        self._calendar = exchange_calendars.get_calendar(
            "XNYS", start=first.isoformat(), end=last.isoformat()
        )

    @classmethod
    def around(cls, day: date, days: int = 400) -> UsCalendar:
        """A calendar from `days` before to `days` after `day`."""
        return cls(day - timedelta(days=days), day + timedelta(days=days))

    def _check(self, day: date) -> None:
        if not self._first <= day <= self._last:
            raise CalendarRangeError(f"{day} is outside {self._first} to {self._last}")

    def session(self, day: date) -> Session | None:
        """The session on New York date `day`, or None when the market is closed."""
        self._check(day)
        if not self._calendar.is_session(day.isoformat()):
            return None
        return Session(
            day=day,
            open_utc=self._calendar.session_open(day.isoformat()).to_pydatetime().astimezone(UTC),
            close_utc=self._calendar.session_close(day.isoformat()).to_pydatetime().astimezone(UTC),
        )

    def next_session_day(self, day: date) -> date:
        """The first session date strictly after `day`."""
        probe = day + timedelta(days=1)
        while self.session(probe) is None:
            probe += timedelta(days=1)
        return probe


@dataclass(frozen=True)
class MergedDay:
    session: Session | None
    disagreement: bool  # calendar and broker differ: one alert (plan 6.8)


def merge_with_broker(
    day: date, calendar_session: Session | None, broker: BrokerDayKind
) -> MergedDay:
    """The cautious merge of the calendar and the broker's trading-day list (plan 6.8).

    - The broker has not published the date (finding P6): use the calendar, no alert.
    - Either source says closed: closed.
    - The broker says the session opens late: closed. The bot does not guess the opening.
    - Either source says early close: close at 13:00 New York time.
    """
    if broker == "UNKNOWN":
        return MergedDay(calendar_session, False)
    if calendar_session is None:
        return MergedDay(None, broker != "CLOSED")
    if broker in ("CLOSED", "AFTERNOON"):
        return MergedDay(None, True)
    if broker == "MORNING" and not calendar_session.early_close:
        early = datetime.combine(day, EARLY_CLOSE_NY, NEW_YORK).astimezone(UTC)
        return MergedDay(Session(day, calendar_session.open_utc, early), True)
    if broker == "WHOLE" and calendar_session.early_close:
        return MergedDay(calendar_session, True)  # keep the earlier close
    return MergedDay(calendar_session, False)


# ---------------------------------------------------------------------------
# Settlement dates (plan 6.15; provisional until a real sweep is observed)
# ---------------------------------------------------------------------------


def expected_sweep_date(trade_day: date, calendar: UsCalendar) -> date:
    """The Malaysian date of the first check expected to see the sweep.

    US settlement is the next US business day after the trade date; the sweep is seen the
    Malaysian morning after that. A Friday trade settles Monday and clears Tuesday. A
    settlement day must be a session day and a bank day: the exchange opens on Columbus
    Day and Veterans Day, but settlement does not happen then.
    """
    settles = calendar.next_session_day(trade_day)
    while is_us_bank_holiday_with_open_market(settles):
        settles = calendar.next_session_day(settles)
    return settles + timedelta(days=1)


def is_us_bank_holiday_with_open_market(day: date) -> bool:
    """Columbus Day (2nd Monday of October) and Veterans Day (11 November, moved to Monday
    the 12th when it falls on a Sunday): banks close, the stock exchange does not."""
    if day.month == 10 and day.weekday() == 0 and 8 <= day.day <= 14:
        return True
    if day.month == 11:
        if day.day == 11 and day.weekday() < 5:
            return True
        if day.day == 12 and day.weekday() == 0:
            return True
    return False


def add_business_days(day: date, count: int) -> date:
    """`count` Monday-to-Friday days after `day`. Malaysian holidays are not modelled."""
    current = day
    added = 0
    while added < count:
        current += timedelta(days=1)
        if current.weekday() < 5:
            added += 1
    return current


def sweep_overdue(expected: date, today_myt: date) -> bool:
    """Plan 6.15: still not clear 3 Malaysian business days after the expected date."""
    return today_myt >= add_business_days(expected, SWEEP_OVERDUE_BUSINESS_DAYS)
