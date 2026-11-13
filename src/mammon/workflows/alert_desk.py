"""Alert de-duplication (plan 6.16): say each thing once, and the right number of times.

Every notice goes through `AlertDesk.send`, which decides from the ledger's `alerts` table
whether to post it. A record there means "posted, not yet resolved"; its count is the
number of times it was posted.

| Kind | Posted |
|---|---|
| LOG, DIGEST | every time (the daily line and the digest are not repeats) |
| SUMMARY | once per key |
| WAIT | the first time, and once more if it still holds 2 trading days later |
| HALT, TOPUP | once per key until it is resolved; these ping the approver |

`resolve(key)` marks a condition as cleared, so the next firing posts again.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Final, Protocol

from mammon.domain.calendar import add_business_days, to_new_york
from mammon.ports.notifier import MessageRef, Notice, NoticeKind, NotifierPort
from mammon.ports.repo import AlertRecord

ALWAYS_POSTED: Final = frozenset({NoticeKind.LOG, NoticeKind.DIGEST})
# A wait is posted again once if it still holds this many trading days later.
WAIT_REMINDER_TRADING_DAYS: Final = 2


class AlertLedger(Protocol):
    """The ledger's alert table. `RepoPort` provides all three."""

    def get_alert(self, key: str) -> AlertRecord | None: ...

    def note_alert(self, key: str, kind: NoticeKind, at_utc: datetime) -> AlertRecord: ...

    def resolve_alert(self, key: str, at_utc: datetime) -> None: ...


class AlertDesk:
    def __init__(
        self, notifier: NotifierPort, ledger: AlertLedger, now_utc: Callable[[], datetime]
    ) -> None:
        self._notifier = notifier
        self._ledger = ledger
        self._now = now_utc

    def due(self, notice: Notice, now: datetime) -> bool:
        """Whether this notice should be posted now."""
        if notice.kind in ALWAYS_POSTED:
            return True
        current = self._ledger.get_alert(notice.key)
        if current is None or current.resolved_at_utc is not None:
            return True
        if notice.kind is NoticeKind.WAIT and current.count == 1:
            # Trading days counted Monday to Friday in New York; holidays are not modelled,
            # which can only make the reminder come a day early.
            first_day = to_new_york(current.first_sent_utc).date()
            due_day = add_business_days(first_day, WAIT_REMINDER_TRADING_DAYS)
            return to_new_york(now).date() >= due_day
        return False

    async def send(self, notice: Notice) -> MessageRef | None:
        """Post the notice if it is due; None when it was held back as a repeat."""
        now = self._now()
        if not self.due(notice, now):
            return None
        ref = await self._notifier.post_notice(notice)
        if notice.kind not in ALWAYS_POSTED:
            # Recorded only once it was really posted, so a Discord failure posts again later.
            self._ledger.note_alert(notice.key, notice.kind, now)
        return ref

    def resolve(self, key: str) -> None:
        """The condition behind `key` cleared: the next firing is news again."""
        self._ledger.resolve_alert(key, self._now())


class MemoryAlerts:
    """An alert table that forgets: for one-off runs (the terminal CLI) whose notices must
    not mark an alert as already sent for the running bot (Phase 5 review)."""

    def __init__(self) -> None:
        self._records: dict[str, AlertRecord] = {}

    def get_alert(self, key: str) -> AlertRecord | None:
        return self._records.get(key)

    def note_alert(self, key: str, kind: NoticeKind, at_utc: datetime) -> AlertRecord:
        current = self._records.get(key)
        count = 1 if current is None or current.resolved_at_utc else current.count + 1
        first = at_utc if current is None or current.resolved_at_utc else current.first_sent_utc
        record = AlertRecord(
            key=key, kind=kind, first_sent_utc=first, last_sent_utc=at_utc, count=count
        )
        self._records[key] = record
        return record

    def resolve_alert(self, key: str, at_utc: datetime) -> None:
        current = self._records.get(key)
        if current is not None and current.resolved_at_utc is None:
            self._records[key] = current.revalidated(resolved_at_utc=at_utc)
