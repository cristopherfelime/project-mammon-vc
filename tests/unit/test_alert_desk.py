"""Alert de-duplication (plan 6.16) on a real ledger and the recording notifier."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from builders import make_settings

from mammon.adapters.discord_bot.fake_notifier import RecordingNotifier
from mammon.adapters.persistence import SqliteRepo
from mammon.ports.errors import NotifierUnavailable
from mammon.ports.notifier import Notice, NoticeKind
from mammon.workflows.alert_desk import AlertDesk

Parts = tuple[AlertDesk, RecordingNotifier, "Clock", SqliteRepo]
MONDAY = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)  # 10:00 in New York


class Clock:
    def __init__(self) -> None:
        self.now = MONDAY

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def parts(tmp_path: Path) -> Iterator[Parts]:
    repo = SqliteRepo(tmp_path / "ledger.sqlite3")
    notifier = RecordingNotifier(make_settings())
    clock = Clock()
    yield AlertDesk(notifier, repo, clock), notifier, clock, repo
    repo.close()


def notice(kind: NoticeKind, key: str = "OPEND_OFFLINE") -> Notice:
    return Notice(kind=kind, key=key, title="OpenD is offline")


async def test_a_wait_is_posted_once_then_again_two_trading_days_later(parts: Parts) -> None:
    desk, notifier, clock, _ = parts
    assert await desk.send(notice(NoticeKind.WAIT)) is not None
    clock.now = MONDAY + timedelta(days=1)
    assert await desk.send(notice(NoticeKind.WAIT)) is None
    clock.now = MONDAY + timedelta(days=2)  # Wednesday: two trading days on
    assert await desk.send(notice(NoticeKind.WAIT)) is not None
    clock.now = MONDAY + timedelta(days=9)
    assert await desk.send(notice(NoticeKind.WAIT)) is None  # twice is enough
    assert len(notifier.notices()) == 2


async def test_a_weekend_does_not_count(parts: Parts) -> None:
    desk, _, clock, _ = parts
    clock.now = MONDAY + timedelta(days=4)  # Friday
    await desk.send(notice(NoticeKind.WAIT))
    clock.now = MONDAY + timedelta(days=7)  # the next Monday: one trading day on
    assert await desk.send(notice(NoticeKind.WAIT)) is None
    clock.now = MONDAY + timedelta(days=8)  # Tuesday: two
    assert await desk.send(notice(NoticeKind.WAIT)) is not None


@pytest.mark.parametrize("kind", [NoticeKind.HALT, NoticeKind.TOPUP, NoticeKind.SUMMARY])
async def test_once_per_key_until_resolved(parts: Parts, kind: NoticeKind) -> None:
    desk, notifier, clock, _ = parts
    assert await desk.send(notice(kind)) is not None
    clock.now = MONDAY + timedelta(days=5)
    assert await desk.send(notice(kind)) is None
    assert await desk.send(notice(kind, key="ANOTHER")) is not None
    desk.resolve("OPEND_OFFLINE")
    assert await desk.send(notice(kind)) is not None
    assert len(notifier.notices()) == 3


@pytest.mark.parametrize("kind", [NoticeKind.LOG, NoticeKind.DIGEST])
async def test_log_lines_are_never_held_back(parts: Parts, kind: NoticeKind) -> None:
    desk, notifier, _, repo = parts
    for _ in range(3):
        assert await desk.send(notice(kind, key="DAILY")) is not None
    assert len(notifier.notices()) == 3
    assert repo.get_alert("DAILY") is None


async def test_a_failed_post_is_not_counted(parts: Parts) -> None:
    desk, notifier, _, repo = parts
    notifier.unavailable = True
    with pytest.raises(NotifierUnavailable):
        await desk.send(notice(NoticeKind.HALT))
    assert repo.get_alert("OPEND_OFFLINE") is None
    notifier.unavailable = False
    assert await desk.send(notice(NoticeKind.HALT)) is not None
