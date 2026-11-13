"""domain/calendar.py: the dates of plan 6.8 and the settlement dates of plan 6.15."""

from __future__ import annotations

from datetime import UTC, date, datetime, time

import pytest

from mammon.domain.calendar import (
    CalendarRangeError,
    UsCalendar,
    expected_sweep_date,
    in_review_window,
    is_us_bank_holiday_with_open_market,
    merge_with_broker,
    sweep_overdue,
    to_malaysia,
    to_new_york,
    windows,
)


@pytest.fixture(scope="module")
def cal() -> UsCalendar:
    # An explicit range past late 2027 (finding F11).
    return UsCalendar(date(2026, 1, 1), date(2028, 6, 30))


CLOSED = [
    "2026-11-26", "2026-12-25", "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26",
    "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
]  # fmt: skip
EARLY = ["2026-11-27", "2026-12-24", "2027-11-26"]


@pytest.mark.parametrize("day", CLOSED)
def test_the_closed_dates_of_plan_6_8(cal: UsCalendar, day: str) -> None:
    assert cal.session(date.fromisoformat(day)) is None


@pytest.mark.parametrize("day", EARLY)
def test_the_early_closes_of_plan_6_8(cal: UsCalendar, day: str) -> None:
    session = cal.session(date.fromisoformat(day))
    assert session is not None
    assert session.early_close
    assert to_new_york(session.close_utc).time() == time(13, 0)


def test_a_normal_day_closes_at_four(cal: UsCalendar) -> None:
    session = cal.session(date(2026, 12, 3))
    assert session is not None
    assert not session.early_close
    assert to_new_york(session.open_utc).time() == time(9, 30)


def test_the_us_clock_change_moves_the_malaysian_opening(cal: UsCalendar) -> None:
    before = cal.session(date(2027, 3, 12))
    after = cal.session(date(2027, 3, 15))
    assert before is not None and after is not None
    assert to_malaysia(before.open_utc).time() == time(22, 30)
    assert to_malaysia(after.open_utc).time() == time(21, 30)


def test_the_deadlines_of_a_normal_session(cal: UsCalendar) -> None:
    session = cal.session(date(2026, 12, 3))
    assert session is not None
    w = windows(session, 30)
    assert to_new_york(w.review_from_utc).time() == time(9, 35)
    assert to_new_york(w.approve_by_utc).time() == time(15, 30)
    assert to_new_york(w.execute_by_utc).time() == time(15, 50)
    assert to_new_york(w.fill_watch_end_utc).time() == time(16, 15)
    # US winter: approve by 04:30 the next morning in Malaysia.
    assert to_malaysia(w.approve_by_utc) == datetime(
        2026, 12, 4, 4, 30, tzinfo=to_malaysia(w.approve_by_utc).tzinfo
    )


def test_an_early_close_moves_approve_by_to_12_30(cal: UsCalendar) -> None:
    session = cal.session(date(2026, 11, 27))
    assert session is not None
    assert to_new_york(windows(session, 30).approve_by_utc).time() == time(12, 30)
    assert to_new_york(windows(session, 15).approve_by_utc).time() == time(12, 45)


@pytest.mark.parametrize("cutoff", [14, 31])
def test_the_cutoff_stays_within_15_to_30_minutes(cal: UsCalendar, cutoff: int) -> None:
    session = cal.session(date(2026, 12, 3))
    assert session is not None
    with pytest.raises(ValueError):
        windows(session, cutoff)


def test_the_review_window_runs_to_approve_by_or_execute_by(cal: UsCalendar) -> None:
    session = cal.session(date(2026, 12, 3))
    assert session is not None
    w = windows(session, 30)

    def at(hour: int, minute: int) -> datetime:
        return datetime(2026, 12, 3, hour, minute, tzinfo=UTC)

    assert not in_review_window(at(14, 34), w, approved=False)  # 09:34 New York
    assert in_review_window(at(14, 35), w, approved=False)
    assert not in_review_window(at(20, 30), w, approved=False)  # 15:30: approve_by
    assert in_review_window(at(20, 30), w, approved=True)
    assert not in_review_window(at(20, 50), w, approved=True)  # 15:50: execute_by


def test_a_date_outside_the_range_is_refused(cal: UsCalendar) -> None:
    with pytest.raises(CalendarRangeError):
        cal.session(date(2029, 1, 2))


def test_naive_times_are_refused() -> None:
    with pytest.raises(ValueError):
        to_malaysia(datetime(2026, 12, 3, 15, 0))  # noqa: DTZ001


# --- broker cross-check -----------------------------------------------------------------


def test_agreement_and_an_unpublished_date_raise_no_alert(cal: UsCalendar) -> None:
    day = date(2026, 12, 3)
    session = cal.session(day)
    assert merge_with_broker(day, session, "WHOLE") == merge_with_broker(day, session, "UNKNOWN")
    assert not merge_with_broker(day, session, "UNKNOWN").disagreement
    assert not merge_with_broker(day, cal.session(date(2026, 11, 26)), "CLOSED").disagreement
    assert not merge_with_broker(
        date(2026, 11, 27), cal.session(date(2026, 11, 27)), "MORNING"
    ).disagreement


def test_the_broker_closing_a_calendar_day_wins(cal: UsCalendar) -> None:
    day = date(2026, 12, 3)
    merged = merge_with_broker(day, cal.session(day), "CLOSED")
    assert merged.session is None and merged.disagreement


def test_the_calendar_closing_a_broker_day_wins(cal: UsCalendar) -> None:
    day = date(2026, 11, 26)
    merged = merge_with_broker(day, None, "WHOLE")
    assert merged.session is None and merged.disagreement


def test_a_late_opening_is_treated_as_closed(cal: UsCalendar) -> None:
    day = date(2026, 12, 3)
    merged = merge_with_broker(day, cal.session(day), "AFTERNOON")
    assert merged.session is None and merged.disagreement


def test_either_early_close_wins(cal: UsCalendar) -> None:
    day = date(2026, 12, 3)
    merged = merge_with_broker(day, cal.session(day), "MORNING")
    assert merged.session is not None and merged.disagreement
    assert to_new_york(merged.session.close_utc).time() == time(13, 0)
    early_day = date(2026, 11, 27)
    kept = merge_with_broker(early_day, cal.session(early_day), "WHOLE")
    assert kept.session is not None and kept.disagreement
    assert kept.session.early_close


# --- settlement dates (plan 6.15) -------------------------------------------------------


@pytest.mark.parametrize(
    ("trade", "expected"),
    [
        ("2026-12-03", "2026-12-05"),  # Thursday: settles Friday, seen Saturday (checked Monday)
        ("2026-12-04", "2026-12-08"),  # Friday: settles Monday, clears Tuesday (plan 6.15)
        ("2026-11-25", "2026-11-28"),  # before Thanksgiving: settles Friday the 27th
    ],
)
def test_the_expected_sweep_date(cal: UsCalendar, trade: str, expected: str) -> None:
    assert expected_sweep_date(date.fromisoformat(trade), cal) == date.fromisoformat(expected)


def test_overdue_is_three_business_days_after_the_expected_date() -> None:
    expected = date(2026, 12, 8)  # Tuesday
    assert not sweep_overdue(expected, date(2026, 12, 10))
    assert sweep_overdue(expected, date(2026, 12, 11))  # Friday
    friday = date(2026, 12, 11)
    assert not sweep_overdue(friday, date(2026, 12, 15))
    assert sweep_overdue(friday, date(2026, 12, 16))  # the weekend does not count


@pytest.mark.parametrize(
    ("trade", "expected"),
    [
        ("2026-10-09", "2026-10-14"),  # Friday before Columbus Day: settles Tuesday the 13th
        ("2026-11-10", "2026-11-13"),  # the day before Veterans Day: settles Thursday the 12th
    ],
)
def test_settlement_skips_bank_holidays_the_exchange_trades_on(
    cal: UsCalendar, trade: str, expected: str
) -> None:
    # Review finding L1: the exchange is open, banks are not, so settlement waits a day.
    assert cal.session(date.fromisoformat(trade)) is not None
    assert expected_sweep_date(date.fromisoformat(trade), cal) == date.fromisoformat(expected)


def test_the_bank_holidays_with_an_open_market() -> None:
    assert is_us_bank_holiday_with_open_market(date(2026, 10, 12))  # 2nd Monday of October
    assert not is_us_bank_holiday_with_open_market(date(2026, 10, 5))
    assert is_us_bank_holiday_with_open_market(date(2026, 11, 11))  # a Wednesday
    assert is_us_bank_holiday_with_open_market(date(2029, 11, 12))  # the 11th is a Sunday
    assert not is_us_bank_holiday_with_open_market(date(2028, 11, 11))  # a Saturday
