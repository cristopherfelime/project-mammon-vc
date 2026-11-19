"""The ledger: SQLite in WAL mode, implementing `RepoPort` (plan 6.5).

Every write is committed before its method returns (`synchronous=FULL`), so a crash can
lose at most a call that had not returned yet. Money and times are stored as text: each
record is kept as the canonical JSON of its contract (decimals exactly as written, times
in UTC) and read back with `model_validate_json`, because the strict contracts refuse
what `json.loads` produces.

The rules of the port are checked twice. The methods check them and raise the port's
errors. SQLite checks the most important ones again, so a bug in this file or a hand
edit of the database cannot break them silently:

- a partial unique index allows only one open cycle (invariant I6);
- a partial unique index allows only one approved cycle per session date (invariant I8);
- triggers keep the transition rows and settlement checks append-only, keep an order
  intent unchanged once written (amendment A14), and keep a decided approval decided.

Schema changes are migrations numbered by SQLite's `user_version`. A database written by
a newer version of Mammon is refused instead of being misread.

Ledger safety (second plan WP-06): only the process that holds the bot's lock migrates
(`migrate=True`, used by `mammon run`); other commands refuse an older schema. A copy is
taken before any migration, and once a day by the bot, with SQLite's own backup call into
`backups/` beside the ledger (folder 700, files 600, the newest 14 kept), each copy checked
with `PRAGMA quick_check`. `quick_check()` lets the bot refuse to start on a damaged file.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from mammon.domain.contracts import (
    APPROVED_STATES,
    TRADE_UNIVERSE,
    AccountReviewSnapshot,
    AllowedTradeTicker,
    BotState,
    ContractViolation,
    InterrogationReport,
    OrderIntent,
    OutcomeClass,
    T1SweepAuditRecord,
    intents_from_report,
)
from mammon.domain.state_machine import check_move
from mammon.ports.broker import BrokerOrder
from mammon.ports.errors import (
    AlreadyDecided,
    CycleAlreadyOpen,
    DuplicateApprovedCycle,
    MissingApproval,
    RepoError,
    StaleState,
)
from mammon.ports.notifier import NoticeKind
from mammon.ports.repo import (
    AlertRecord,
    ApprovalDecision,
    ApprovalRecord,
    CycleRecord,
    FeeAudit,
    IntentStatus,
    OrderCardRecord,
    OrderSource,
    RecordedOrder,
    StoredInterrogation,
    TrackedIntent,
    TransitionRecord,
)

# The reason written on the first transition row of every cycle (IDLE to REVIEWING).
FIRST_REASON: Final = "POLL"

# States in which a cycle has stopped and needs the owner (plan 6.16).
HALTED_STATES: Final = frozenset({BotState.HALTED_RISK_GUARD, BotState.HALTED_API_LIMITATION})

# States in which the intents of a cycle may be written: just before the approved state is
# entered (the intent comes first, amendment A14), or in it.
INTENT_STATES: Final = frozenset(
    {BotState.AWAITING_APPROVAL, BotState.AWAITING_MANUAL_FILL, BotState.EXECUTING}
)

_S = IntentStatus
# Where an intent's progress may go next (review findings L6, L-c). A leg that was sent,
# or may have been (UNKNOWN), never goes to a manual card: that would be a resubmission by
# hand (A14). A late fill may still turn MISSING or DEVIATION into MATCHED, and back.
STATUS_MOVES: Final[dict[IntentStatus, frozenset[IntentStatus]]] = {
    _S.PENDING: frozenset(
        {
            _S.SUBMITTED,
            _S.HANDED_TO_CARD,
            _S.MATCHED,
            _S.DEVIATION,
            _S.MISSING,
            _S.REJECTED,
            _S.UNKNOWN,
        }
    ),
    # REJECTED only from PENDING (review N2): a submitted order that ends without a fill
    # is MISSING, so no chain can take a sent leg through REJECTED to a card.
    _S.SUBMITTED: frozenset({_S.MATCHED, _S.DEVIATION, _S.MISSING, _S.UNKNOWN}),
    _S.REJECTED: frozenset({_S.HANDED_TO_CARD}),
    _S.UNKNOWN: frozenset({_S.SUBMITTED, _S.MATCHED, _S.DEVIATION, _S.MISSING}),
    _S.HANDED_TO_CARD: frozenset({_S.MATCHED, _S.DEVIATION, _S.MISSING}),
    _S.MATCHED: frozenset({_S.DEVIATION}),
    _S.DEVIATION: frozenset({_S.MATCHED}),
    _S.MISSING: frozenset({_S.MATCHED, _S.DEVIATION}),
}

_TIME_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"  # fixed width, so text order is time order

# Each entry moves the schema up by one version. Never edit an entry once released; add one.
MIGRATIONS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE cycles (
        cycle_id        TEXT PRIMARY KEY,
        session_date_et TEXT NOT NULL,
        state           TEXT NOT NULL,
        approved_at_utc TEXT,
        created_at_utc  TEXT NOT NULL,
        record_json     TEXT NOT NULL
    ) STRICT;
    -- Invariant I6: every open cycle has the same index value, so only one can exist.
    CREATE UNIQUE INDEX cycles_one_open ON cycles ((state <> 'IDLE')) WHERE state <> 'IDLE';
    -- Invariant I8: one approved cycle per New York session date.
    CREATE UNIQUE INDEX cycles_one_approved_per_session
        ON cycles (session_date_et) WHERE approved_at_utc IS NOT NULL;

    CREATE TABLE fsm_transitions (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        cycle_id       TEXT NOT NULL REFERENCES cycles (cycle_id),
        from_state     TEXT NOT NULL,
        to_state       TEXT NOT NULL,
        reason         TEXT NOT NULL,
        payload_json   TEXT NOT NULL,
        created_at_utc TEXT NOT NULL
    ) STRICT;
    CREATE INDEX fsm_transitions_by_cycle ON fsm_transitions (cycle_id, id);
    CREATE TRIGGER fsm_transitions_no_update BEFORE UPDATE ON fsm_transitions
        BEGIN SELECT RAISE(ABORT, 'transition rows are append-only'); END;
    CREATE TRIGGER fsm_transitions_no_delete BEFORE DELETE ON fsm_transitions
        BEGIN SELECT RAISE(ABORT, 'transition rows are append-only'); END;

    CREATE TABLE snapshots (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        cycle_id        TEXT NOT NULL REFERENCES cycles (cycle_id),
        captured_at_utc TEXT NOT NULL,
        snapshot_json   TEXT NOT NULL
    ) STRICT;
    CREATE INDEX snapshots_by_cycle ON snapshots (cycle_id, id);

    CREATE TABLE interrogations (
        cycle_id    TEXT PRIMARY KEY REFERENCES cycles (cycle_id),
        brief_hash  TEXT NOT NULL,
        report_json TEXT NOT NULL
    ) STRICT;

    CREATE TABLE approvals (
        cycle_id    TEXT PRIMARY KEY REFERENCES cycles (cycle_id),
        decision    TEXT,
        record_json TEXT NOT NULL
    ) STRICT;
    CREATE TRIGGER approvals_decided_once BEFORE UPDATE ON approvals
        WHEN OLD.decision IS NOT NULL
        BEGIN SELECT RAISE(ABORT, 'an approval is decided once'); END;
    CREATE TRIGGER approvals_no_delete BEFORE DELETE ON approvals
        BEGIN SELECT RAISE(ABORT, 'approvals are kept'); END;

    CREATE TABLE order_intents (
        cycle_id       TEXT NOT NULL REFERENCES cycles (cycle_id),
        code           TEXT NOT NULL,
        leg_no         INTEGER NOT NULL,
        status         TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL,
        intent_json    TEXT NOT NULL,
        PRIMARY KEY (cycle_id, code),
        UNIQUE (cycle_id, leg_no)
    ) STRICT;
    CREATE TRIGGER order_intents_frozen
        BEFORE UPDATE OF cycle_id, code, leg_no, intent_json ON order_intents
        BEGIN SELECT RAISE(ABORT, 'an order intent never changes'); END;
    CREATE TRIGGER order_intents_no_delete BEFORE DELETE ON order_intents
        BEGIN SELECT RAISE(ABORT, 'order intents are kept'); END;
    CREATE TRIGGER order_intents_forward_only BEFORE UPDATE OF status ON order_intents
        WHEN NEW.status = 'PENDING' AND OLD.status <> 'PENDING'
        BEGIN SELECT RAISE(ABORT, 'an intent never returns to PENDING'); END;
    -- A leg that was or may have been sent never goes to a manual card (A14).
    CREATE TRIGGER order_intents_card_only_if_unsent BEFORE UPDATE OF status ON order_intents
        WHEN NEW.status = 'HANDED_TO_CARD' AND OLD.status NOT IN ('PENDING', 'REJECTED',
            'HANDED_TO_CARD')
        BEGIN SELECT RAISE(ABORT, 'a sent or unknown leg cannot go to a card'); END;
    CREATE TRIGGER order_intents_rejected_only_if_unsent
        BEFORE UPDATE OF status ON order_intents
        WHEN NEW.status = 'REJECTED' AND OLD.status NOT IN ('PENDING', 'REJECTED')
        BEGIN SELECT RAISE(ABORT, 'only an unsent leg can be rejected'); END;

    CREATE TABLE broker_orders (
        order_id    TEXT PRIMARY KEY,
        cycle_id    TEXT NOT NULL REFERENCES cycles (cycle_id),
        source      TEXT NOT NULL,
        seen_at_utc TEXT NOT NULL,
        order_json  TEXT NOT NULL
    ) STRICT;
    CREATE INDEX broker_orders_by_cycle ON broker_orders (cycle_id, order_id);
    CREATE TRIGGER broker_orders_keep_cycle BEFORE UPDATE OF cycle_id ON broker_orders
        BEGIN SELECT RAISE(ABORT, 'an order belongs to one cycle'); END;

    CREATE TABLE order_cards (
        cycle_id  TEXT PRIMARY KEY REFERENCES cycles (cycle_id),
        card_json TEXT NOT NULL
    ) STRICT;

    CREATE TABLE fees (
        cycle_id       TEXT NOT NULL REFERENCES cycles (cycle_id),
        order_id       TEXT NOT NULL,
        audited_at_utc TEXT NOT NULL,
        audit_json     TEXT NOT NULL,
        PRIMARY KEY (cycle_id, order_id)
    ) STRICT;

    CREATE TABLE t1_audits (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        cycle_id       TEXT NOT NULL REFERENCES cycles (cycle_id),
        audited_at_utc TEXT NOT NULL,
        audit_json     TEXT NOT NULL
    ) STRICT;
    CREATE INDEX t1_audits_by_cycle ON t1_audits (cycle_id, id);
    CREATE TRIGGER t1_audits_no_update BEFORE UPDATE ON t1_audits
        BEGIN SELECT RAISE(ABORT, 'settlement checks are append-only'); END;
    CREATE TRIGGER t1_audits_no_delete BEFORE DELETE ON t1_audits
        BEGIN SELECT RAISE(ABORT, 'settlement checks are append-only'); END;

    CREATE TABLE kv (
        key            TEXT PRIMARY KEY,
        value          TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL
    ) STRICT;

    CREATE TABLE alerts (
        key        TEXT PRIMARY KEY,
        alert_json TEXT NOT NULL
    ) STRICT;
    """,
)
SCHEMA_VERSION: Final = len(MIGRATIONS)
BACKUPS_KEPT: Final = 14


def daily_backup_pattern(stem: str) -> re.Pattern[str]:
    return re.compile(re.escape(stem) + r"-[0-9]{8}\.sqlite3")


def newest_backup_in(folder: Path, stem: str) -> Path | None:
    """The newest daily copy of the ledger named `stem`, or None."""
    if not folder.is_dir():
        return None
    pattern = daily_backup_pattern(stem)
    found = sorted(p for p in folder.iterdir() if pattern.fullmatch(p.name))
    return found[-1] if found else None


def _stamp(moment: datetime) -> str:
    """A timezone-aware UTC time as fixed-width text. Refuses a naive or non-UTC time."""
    if moment.utcoffset() != timedelta(0):
        raise ValueError("the ledger takes timezone-aware UTC times only")
    return moment.astimezone(UTC).strftime(_TIME_FORMAT)


def _from_stamp(text: str) -> datetime:
    return datetime.strptime(text, _TIME_FORMAT).replace(tzinfo=UTC)


class SqliteRepo:
    """`RepoPort` on one SQLite file. Safe to call from several threads, one call at a time."""

    def __init__(self, path: Path, *, migrate: bool = True, backups: Path | None = None) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not path.exists()
        self._path = path
        self._backups = Path(backups) if backups is not None else path.parent / "backups"
        self._lock = threading.RLock()
        # Autocommit mode: every transaction below is opened and closed explicitly.
        self._db = sqlite3.connect(
            str(path), isolation_level=None, check_same_thread=False, timeout=10.0
        )
        if fresh:
            # The ledger holds account figures: readable by the owner only.
            os.chmod(path, 0o600)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA foreign_keys=ON")
        current = self.schema_version
        if 0 < current < SCHEMA_VERSION:
            if not migrate:
                self._db.close()
                raise RepoError(
                    f"the ledger has an older schema (version {current}); stop the bot and "
                    "start it once with this build"
                )
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            self.backup_to(self._backups / f"{path.stem}-v{current}-{stamp}.sqlite3")
        self._migrate()

    # --- safety: integrity check and backups (WP-06) ------------------------------

    def quick_check(self) -> str | None:
        """None when `PRAGMA quick_check` finds the file sound, else what it found."""
        with self._lock:
            rows = self._db.execute("PRAGMA quick_check").fetchall()
        found = [str(row[0]) for row in rows]
        return None if found == ["ok"] else "; ".join(found)[:300]

    def backup_to(self, destination: Path) -> Path:
        """A consistent copy with SQLite's backup call, checked, mode 600, folder 700."""
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(destination.parent, 0o700)
        partial = destination.with_name(destination.name + ".partial")
        with self._lock:
            self._db.execute("PRAGMA wal_checkpoint(PASSIVE)")
            target = sqlite3.connect(str(partial))
            try:
                self._db.backup(target)
                verdict = target.execute("PRAGMA quick_check").fetchone()
            finally:
                target.close()
        os.chmod(partial, 0o600)
        if verdict is None or verdict[0] != "ok":
            partial.unlink(missing_ok=True)
            raise sqlite3.DatabaseError(f"the backup copy failed its check: {verdict}")
        os.replace(partial, destination)
        return destination

    def backup_daily(self, day: date) -> Path | None:
        """The copy for `day`, unless it exists already; then keep the newest 14."""
        target = self._backups / f"{self._path.stem}-{day:%Y%m%d}.sqlite3"
        if target.exists():
            return None
        made = self.backup_to(target)
        pattern = daily_backup_pattern(self._path.stem)
        copies = sorted(p for p in self._backups.iterdir() if pattern.fullmatch(p.name))
        for old in copies[:-BACKUPS_KEPT]:
            old.unlink(missing_ok=True)
        return made

    def backup_latest(self) -> Path:
        """The rolling copy, refreshed by the bot every hour; stray partial files removed."""
        made = self.backup_to(self._backups / f"{self._path.stem}-latest.sqlite3")
        for stray in self._backups.glob("*.partial"):
            stray.unlink(missing_ok=True)
        return made

    def newest_backup(self) -> Path | None:
        latest = self._backups / f"{self._path.stem}-latest.sqlite3"
        return latest if latest.exists() else newest_backup_in(self._backups, self._path.stem)

    # --- read-only helpers for `mammon report` (not part of the port) ----------------

    def alerts_between(self, first_utc: datetime, last_utc: datetime) -> Sequence[AlertRecord]:
        """Alerts first or last posted in [first_utc, last_utc), oldest first."""
        with self._lock:
            rows = self._db.execute("SELECT alert_json FROM alerts").fetchall()
        records = [AlertRecord.model_validate_json(row[0]) for row in rows]
        return sorted(
            (
                r
                for r in records
                if first_utc <= r.first_sent_utc < last_utc
                or first_utc <= r.last_sent_utc < last_utc
            ),
            key=lambda r: r.first_sent_utc,
        )

    # --- plumbing ---------------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @property
    def schema_version(self) -> int:
        with self._lock:
            row = self._db.execute("PRAGMA user_version").fetchone()
        return int(row[0])

    def _migrate(self) -> None:
        with self._lock:
            current = self.schema_version
            if current > SCHEMA_VERSION:
                raise RepoError(
                    f"the ledger has schema version {current}, newer than this build "
                    f"({SCHEMA_VERSION}); refusing to read it"
                )
            for version in range(current, SCHEMA_VERSION):
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _statements(MIGRATIONS[version]):
                        self._db.execute(statement)
                    self._db.execute(f"PRAGMA user_version = {version + 1}")
                except BaseException:
                    self._db.execute("ROLLBACK")
                    raise
                self._db.execute("COMMIT")

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One write transaction, taken at once so two writers never interleave."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:  # also when COMMIT itself failed
                    self._db.execute("ROLLBACK")
                raise

    def _rows(self, sql: str, *params: object) -> list[tuple[object, ...]]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _cycle_in(self, db: sqlite3.Connection, cycle_id: str) -> CycleRecord | None:
        row = db.execute(
            "SELECT record_json FROM cycles WHERE cycle_id = ?", (cycle_id,)
        ).fetchone()
        return None if row is None else CycleRecord.model_validate_json(row[0])

    def _require_cycle(self, db: sqlite3.Connection, cycle_id: str) -> CycleRecord:
        cycle = self._cycle_in(db, cycle_id)
        if cycle is None:
            raise RepoError(f"no cycle {cycle_id} in the ledger")
        return cycle

    # --- cycles and the state machine ----------------------------------------------

    def create_cycle(self, cycle: CycleRecord) -> None:
        cycle = CycleRecord.model_validate(cycle)
        if cycle.state is not BotState.REVIEWING:
            raise ContractViolation(
                f"a new cycle starts in REVIEWING, not {cycle.state.value}; later states are "
                "reached through transition()"
            )
        if cycle.approved_at_utc is not None or cycle.outcome is not None:
            raise ContractViolation("a new cycle cannot carry an approval or an outcome")
        with self._write() as db:
            row = db.execute("SELECT cycle_id FROM cycles WHERE state <> 'IDLE'").fetchone()
            if row is not None:
                raise CycleAlreadyOpen(f"cycle {row[0]} is still open")
            if self._cycle_in(db, cycle.cycle_id) is not None:
                raise RepoError(f"cycle {cycle.cycle_id} already exists")
            try:
                db.execute(
                    "INSERT INTO cycles (cycle_id, session_date_et, state, approved_at_utc, "
                    "created_at_utc, record_json) VALUES (?, ?, ?, NULL, ?, ?)",
                    (
                        cycle.cycle_id,
                        cycle.session_date_et.isoformat(),
                        cycle.state.value,
                        _stamp(cycle.created_at_utc),
                        cycle.canonical_json(),
                    ),
                )
            except sqlite3.IntegrityError as error:  # the index caught what the check missed
                raise CycleAlreadyOpen("another cycle is still open") from error
            self._insert_transition(
                db,
                TransitionRecord(
                    cycle_id=cycle.cycle_id,
                    from_state=BotState.IDLE,
                    to_state=BotState.REVIEWING,
                    reason=FIRST_REASON,
                    payload_json="{}",
                    created_at_utc=cycle.created_at_utc,
                ),
            )

    def get_cycle(self, cycle_id: str) -> CycleRecord | None:
        with self._lock:
            return self._cycle_in(self._db, cycle_id)

    def open_cycle(self) -> CycleRecord | None:
        rows = self._rows("SELECT record_json FROM cycles WHERE state <> 'IDLE'")
        if len(rows) > 1:  # the unique index makes this impossible; say so loudly if not
            raise RepoError(f"{len(rows)} cycles are open at once")
        return None if not rows else CycleRecord.model_validate_json(str(rows[0][0]))

    def cycles_for_session(self, session_date_et: date) -> Sequence[CycleRecord]:
        rows = self._rows(
            "SELECT record_json FROM cycles WHERE session_date_et = ? "
            "ORDER BY created_at_utc, cycle_id",
            session_date_et.isoformat(),
        )
        return [CycleRecord.model_validate_json(str(row[0])) for row in rows]

    def transition(
        self,
        cycle_id: str,
        *,
        from_state: BotState,
        to_state: BotState,
        reason: str,
        payload_json: str,
        at_utc: datetime,
        outcome_class: OutcomeClass | None = None,
    ) -> CycleRecord:
        check_move(from_state, to_state)  # IllegalTransition for a move the plan lacks
        if from_state is BotState.IDLE:
            # An ended cycle stays ended; `create_cycle` is the only way in (review M5), so
            # an old approval can never be carried into a later day.
            raise ContractViolation("a cycle that returned to IDLE cannot be reopened")
        try:
            json.loads(payload_json)
        except ValueError as error:
            raise ValueError("payload_json must be valid JSON") from error
        ending = to_state is BotState.IDLE or to_state in HALTED_STATES
        if outcome_class is not None and not ending:
            raise ContractViolation("an outcome class is recorded only on IDLE or a halt")
        if to_state in HALTED_STATES and outcome_class is None:
            outcome_class = OutcomeClass.HALT
        row = TransitionRecord(
            cycle_id=cycle_id,
            from_state=from_state,
            to_state=to_state,
            reason=reason,
            payload_json=payload_json,
            created_at_utc=at_utc,
        )
        with self._write() as db:
            cycle = self._cycle_in(db, cycle_id)
            if cycle is None:
                raise StaleState(f"no cycle {cycle_id} in the ledger")
            if cycle.state is not from_state:
                raise StaleState(
                    f"cycle {cycle_id} is in {cycle.state.value}, not {from_state.value}"
                )
            changes: dict[str, object] = {"state": to_state, "updated_at_utc": row.created_at_utc}
            if to_state in APPROVED_STATES and cycle.approved_at_utc is None:
                taken = db.execute(
                    "SELECT cycle_id FROM cycles WHERE session_date_et = ? "
                    "AND approved_at_utc IS NOT NULL AND cycle_id <> ?",
                    (cycle.session_date_et.isoformat(), cycle_id),
                ).fetchone()
                if taken is not None:
                    raise DuplicateApprovedCycle(
                        f"cycle {taken[0]} was already approved for {cycle.session_date_et}"
                    )
                # The approval rules (review M4): a decided, matching, timely approval of a
                # brief that passed every gate, entered before the brief's execute_by.
                self._approved_intents(db, cycle_id, row.created_at_utc)
                changes["approved_at_utc"] = row.created_at_utc
            if ending:
                changes["outcome"] = row.reason
                changes["outcome_class"] = outcome_class
            updated = cycle.revalidated(**changes)
            self._insert_transition(db, row)
            try:
                db.execute(
                    "UPDATE cycles SET state = ?, approved_at_utc = ?, record_json = ? "
                    "WHERE cycle_id = ?",
                    (
                        updated.state.value,
                        None
                        if updated.approved_at_utc is None
                        else _stamp(updated.approved_at_utc),
                        updated.canonical_json(),
                        cycle_id,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise DuplicateApprovedCycle(
                    f"another cycle was already approved for {cycle.session_date_et}"
                ) from error
            return updated

    def _insert_transition(self, db: sqlite3.Connection, row: TransitionRecord) -> None:
        db.execute(
            "INSERT INTO fsm_transitions (cycle_id, from_state, to_state, reason, payload_json, "
            "created_at_utc) VALUES (?, ?, ?, ?, ?, ?)",
            (
                row.cycle_id,
                row.from_state.value,
                row.to_state.value,
                row.reason,
                row.payload_json,
                _stamp(row.created_at_utc),
            ),
        )

    def transitions(self, cycle_id: str) -> Sequence[TransitionRecord]:
        rows = self._rows(
            "SELECT cycle_id, from_state, to_state, reason, payload_json, created_at_utc "
            "FROM fsm_transitions WHERE cycle_id = ? ORDER BY id",
            cycle_id,
        )
        return [
            TransitionRecord(
                cycle_id=str(row[0]),
                from_state=BotState(str(row[1])),
                to_state=BotState(str(row[2])),
                reason=str(row[3]),
                payload_json=str(row[4]),
                created_at_utc=_from_stamp(str(row[5])),
            )
            for row in rows
        ]

    # --- what the bot saw and decided -------------------------------------------------

    def save_snapshot(self, snapshot: AccountReviewSnapshot) -> None:
        snapshot = AccountReviewSnapshot.model_validate(snapshot)
        with self._write() as db:
            self._require_cycle(db, snapshot.cycle_id)
            db.execute(
                "INSERT INTO snapshots (cycle_id, captured_at_utc, snapshot_json) VALUES (?, ?, ?)",
                (snapshot.cycle_id, _stamp(snapshot.captured_at_utc), snapshot.canonical_json()),
            )

    def get_snapshot(self, cycle_id: str) -> AccountReviewSnapshot | None:
        """The newest snapshot of the cycle. Earlier ones stay in the table for audit."""
        rows = self._rows(
            "SELECT snapshot_json FROM snapshots WHERE cycle_id = ? ORDER BY id DESC LIMIT 1",
            cycle_id,
        )
        return None if not rows else AccountReviewSnapshot.model_validate_json(str(rows[0][0]))

    def save_interrogation(self, report: InterrogationReport) -> None:
        report = InterrogationReport.model_validate(report)
        with self._write() as db:
            self._require_cycle(db, report.cycle_id)
            if self._approval_in(db, report.cycle_id) is not None:
                # The brief is fixed once it is out for approval (review L5): replacing it
                # would erase what was approved. A changed plan is a new cycle.
                raise RepoError(
                    f"cycle {report.cycle_id} already asked for approval; its report is fixed"
                )
            db.execute(
                "INSERT INTO interrogations (cycle_id, brief_hash, report_json) VALUES (?, ?, ?) "
                "ON CONFLICT (cycle_id) DO UPDATE SET brief_hash = excluded.brief_hash, "
                "report_json = excluded.report_json",
                (report.cycle_id, report.brief_hash(), report.canonical_json()),
            )

    def get_interrogation(self, cycle_id: str) -> StoredInterrogation | None:
        with self._lock:
            return self._interrogation_in(self._db, cycle_id)

    def _interrogation_in(
        self, db: sqlite3.Connection, cycle_id: str
    ) -> StoredInterrogation | None:
        row = db.execute(
            "SELECT report_json, brief_hash FROM interrogations WHERE cycle_id = ?", (cycle_id,)
        ).fetchone()
        if row is None:
            return None
        return StoredInterrogation(
            report=InterrogationReport.model_validate_json(row[0]), brief_hash=row[1]
        )

    # --- approval ------------------------------------------------------------------

    def save_approval_request(self, approval: ApprovalRecord) -> None:
        approval = ApprovalRecord.model_validate(approval)
        if approval.decision is not None:
            raise ContractViolation("an approval request is stored undecided")
        with self._write() as db:
            self._require_cycle(db, approval.cycle_id)
            if self._approval_in(db, approval.cycle_id) is not None:
                raise RepoError(f"cycle {approval.cycle_id} already has an approval request")
            db.execute(
                "INSERT INTO approvals (cycle_id, decision, record_json) VALUES (?, NULL, ?)",
                (approval.cycle_id, approval.canonical_json()),
            )

    def get_approval(self, cycle_id: str) -> ApprovalRecord | None:
        with self._lock:
            return self._approval_in(self._db, cycle_id)

    def _approval_in(self, db: sqlite3.Connection, cycle_id: str) -> ApprovalRecord | None:
        row = db.execute(
            "SELECT record_json FROM approvals WHERE cycle_id = ?", (cycle_id,)
        ).fetchone()
        return None if row is None else ApprovalRecord.model_validate_json(row[0])

    def decide_approval(
        self,
        cycle_id: str,
        *,
        decision: ApprovalDecision,
        approver_id: int | None,
        at_utc: datetime,
    ) -> ApprovalRecord:
        _stamp(at_utc)
        with self._write() as db:
            current = self._approval_in(db, cycle_id)
            if current is None:
                raise RepoError(f"cycle {cycle_id} has no approval request")
            cycle = self._require_cycle(db, cycle_id)
            if cycle.state is not BotState.AWAITING_APPROVAL:
                raise StaleState(
                    f"cycle {cycle_id} is in {cycle.state.value}; a decision is taken only "
                    "while it awaits approval"
                )
            if current.decision is not None:
                raise AlreadyDecided(
                    f"cycle {cycle_id} was already decided: {current.decision.value}"
                )
            decided = current.revalidated(
                decision=decision, approver_id=approver_id, decided_at_utc=at_utc
            )
            db.execute(
                "UPDATE approvals SET decision = ?, record_json = ? WHERE cycle_id = ?",
                (decision.value, decided.canonical_json(), cycle_id),
            )
            return decided

    # --- order intents and the orders seen at the broker ---------------------------------

    def save_intents(self, intents: Sequence[OrderIntent], at_utc: datetime) -> None:
        stamp = _stamp(at_utc)
        if not intents:
            raise MissingApproval("no intents were offered")
        try:
            # Validated again field by field as a plain OrderIntent: neither model_construct
            # nor a subclass can carry a forged field past the validators.
            checked = [
                OrderIntent.model_validate(
                    {name: getattr(intent, name) for name in OrderIntent.model_fields}
                )
                for intent in intents
            ]
        except (ValidationError, ContractViolation, AttributeError) as error:
            raise MissingApproval("an offered intent is not a valid intent") from error
        cycle_ids = {intent.cycle_id for intent in checked}
        if len(cycle_ids) != 1:
            raise MissingApproval(f"intents of several cycles offered together: {cycle_ids}")
        (cycle_id,) = cycle_ids
        with self._write() as db:
            cycle = self._cycle_in(db, cycle_id)
            if cycle is None:
                raise MissingApproval(f"no cycle {cycle_id} in the ledger")
            if cycle.state not in INTENT_STATES:
                raise MissingApproval(
                    f"cycle {cycle_id} is in {cycle.state.value}; intents are written only "
                    "at or after approval"
                )
            expected = self._approved_intents(db, cycle_id, at_utc)
            for intent in checked:
                if expected.get(intent.code) != intent:
                    raise MissingApproval(
                        f"the {intent.code} intent does not match a leg of the approved brief"
                    )
            if len({intent.code for intent in checked}) != len(checked):
                raise MissingApproval("an ETF appears twice among the intents")
            existing = db.execute(
                "SELECT COUNT(*) FROM order_intents WHERE cycle_id = ?", (cycle_id,)
            ).fetchone()[0]
            if existing:
                raise RepoError(f"the intents of cycle {cycle_id} are already stored")
            for intent in checked:
                db.execute(
                    "INSERT INTO order_intents (cycle_id, code, leg_no, status, updated_at_utc, "
                    "intent_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        intent.cycle_id,
                        intent.code,
                        intent.leg_no,
                        IntentStatus.PENDING.value,
                        stamp,
                        intent.canonical_json(),
                    ),
                )

    def _approved_intents(
        self, db: sqlite3.Connection, cycle_id: str, at_utc: datetime
    ) -> dict[AllowedTradeTicker, OrderIntent]:
        """The intents the stored, approved brief allows at `at_utc`, or MissingApproval (I5).

        After the brief's `execute_by` nothing may be prepared from it any more (review M5):
        an approval does not carry into a later session.
        """
        stored = self._interrogation_in(db, cycle_id)
        if stored is None:
            raise MissingApproval(f"cycle {cycle_id} has no stored report")
        if not stored.intact:
            raise MissingApproval(f"the stored report of cycle {cycle_id} fails its hash")
        report = stored.report
        if not report.passed_all_gates or not report.is_actionable:
            raise MissingApproval(f"the stored report of cycle {cycle_id} did not pass every gate")
        approval = self._approval_in(db, cycle_id)
        if approval is None or approval.decision is not ApprovalDecision.APPROVED:
            raise MissingApproval(f"cycle {cycle_id} has no approval")
        if approval.brief_hash != stored.brief_hash:
            raise MissingApproval(f"the approval of cycle {cycle_id} is for another brief")
        if approval.token_hash != report.approval_token_hash:
            raise MissingApproval(f"the approval token of cycle {cycle_id} is not the brief's")
        decided = approval.decided_at_utc
        if decided is None or decided > approval.approve_by_utc:
            raise MissingApproval(f"cycle {cycle_id} was approved after its deadline")
        if at_utc > report.execute_by_utc:
            raise MissingApproval(f"the brief of cycle {cycle_id} expired at its execute_by")
        try:
            allowed = intents_from_report(report)
        except ContractViolation as error:
            raise MissingApproval(str(error)) from error
        return {intent.code: intent for intent in allowed}

    def intents(self, cycle_id: str) -> Sequence[TrackedIntent]:
        rows = self._rows(
            "SELECT intent_json, status, updated_at_utc FROM order_intents "
            "WHERE cycle_id = ? ORDER BY leg_no",
            cycle_id,
        )
        return [
            TrackedIntent(
                intent=OrderIntent.model_validate_json(str(row[0])),
                status=IntentStatus(str(row[1])),
                updated_at_utc=_from_stamp(str(row[2])),
            )
            for row in rows
        ]

    def set_intent_status(
        self, cycle_id: str, code: AllowedTradeTicker, status: IntentStatus, at_utc: datetime
    ) -> None:
        stamp = _stamp(at_utc)
        status = IntentStatus(status)
        if status is IntentStatus.PENDING:
            # Progress only moves forward (review L6): a leg back in PENDING could be sent
            # again by a workflow that picks the legs still to send.
            raise ContractViolation("an intent never returns to PENDING")
        with self._write() as db:
            row = db.execute(
                "SELECT status FROM order_intents WHERE cycle_id = ? AND code = ?",
                (cycle_id, code),
            ).fetchone()
            if row is None:
                raise RepoError(f"cycle {cycle_id} has no intent for {code}")
            current = IntentStatus(row[0])
            if status is not current and status not in STATUS_MOVES[current]:
                raise ContractViolation(
                    f"the {code} intent cannot move from {current.value} to {status.value}"
                )
            db.execute(
                "UPDATE order_intents SET status = ?, updated_at_utc = ? "
                "WHERE cycle_id = ? AND code = ?",
                (status.value, stamp, cycle_id, code),
            )

    def record_order(
        self, cycle_id: str, order: BrokerOrder, source: OrderSource, at_utc: datetime
    ) -> None:
        order = BrokerOrder.model_validate(order)
        source = OrderSource(source)
        stamp = _stamp(at_utc)
        # Orders for other tickers, or of another side, are "outside the plan" (plan 6.13
        # step 8): they are reported, never attributed to a cycle.
        if order.code not in TRADE_UNIVERSE:
            raise ContractViolation(f"{order.code} is outside the trade universe")
        if order.side != "BUY":
            raise ContractViolation(f"order side {order.side!r} cannot belong to a cycle")
        with self._write() as db:
            self._require_cycle(db, cycle_id)
            planned = db.execute(
                "SELECT 1 FROM order_intents WHERE cycle_id = ? AND code = ?",
                (cycle_id, order.code),
            ).fetchone()
            if planned is None:
                # Only a leg the cycle planned can have an order (review M4, option b).
                raise ContractViolation(f"cycle {cycle_id} has no stored intent for {order.code}")
            owner = db.execute(
                "SELECT cycle_id FROM broker_orders WHERE order_id = ?", (order.order_id,)
            ).fetchone()
            if owner is not None and owner[0] != cycle_id:
                raise ContractViolation(
                    f"order {order.order_id} already belongs to cycle {owner[0]}"
                )
            record = RecordedOrder(
                cycle_id=cycle_id, source=source, order=order, seen_at_utc=at_utc
            )
            db.execute(
                "INSERT INTO broker_orders (order_id, cycle_id, source, seen_at_utc, order_json) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (order_id) DO UPDATE SET "
                "source = excluded.source, seen_at_utc = excluded.seen_at_utc, "
                "order_json = excluded.order_json",
                (order.order_id, cycle_id, source.value, stamp, record.canonical_json()),
            )

    def recorded_orders(self, cycle_id: str) -> Sequence[RecordedOrder]:
        rows = self._rows(
            "SELECT order_json FROM broker_orders WHERE cycle_id = ? ORDER BY order_id", cycle_id
        )
        return [RecordedOrder.model_validate_json(str(row[0])) for row in rows]

    def save_order_card(self, card: OrderCardRecord) -> None:
        card = OrderCardRecord.model_validate(card)
        with self._write() as db:
            cycle = self._require_cycle(db, card.cycle_id)
            # A card is posted for approved, stored intents only (review M4, option a).
            if cycle.state is not BotState.AWAITING_MANUAL_FILL:
                raise ContractViolation(
                    f"cycle {card.cycle_id} is in {cycle.state.value}; a card belongs to "
                    "AWAITING_MANUAL_FILL"
                )
            if not db.execute(
                "SELECT 1 FROM order_intents WHERE cycle_id = ?", (card.cycle_id,)
            ).fetchone():
                raise MissingApproval(f"cycle {card.cycle_id} has no stored intents")
            if db.execute(
                "SELECT 1 FROM order_cards WHERE cycle_id = ?", (card.cycle_id,)
            ).fetchone():
                raise RepoError(f"cycle {card.cycle_id} already has an order card")
            db.execute(
                "INSERT INTO order_cards (cycle_id, card_json) VALUES (?, ?)",
                (card.cycle_id, card.canonical_json()),
            )

    def get_order_card(self, cycle_id: str) -> OrderCardRecord | None:
        rows = self._rows("SELECT card_json FROM order_cards WHERE cycle_id = ?", cycle_id)
        return None if not rows else OrderCardRecord.model_validate_json(str(rows[0][0]))

    # --- fees and settlement ----------------------------------------------------------

    def save_fee_audit(self, audit: FeeAudit) -> None:
        """Store the audit of one order; a later audit of the same order replaces it."""
        audit = FeeAudit.model_validate(audit)
        with self._write() as db:
            self._require_cycle(db, audit.cycle_id)
            db.execute(
                "INSERT INTO fees (cycle_id, order_id, audited_at_utc, audit_json) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (cycle_id, order_id) DO UPDATE SET "
                "audited_at_utc = excluded.audited_at_utc, audit_json = excluded.audit_json",
                (
                    audit.cycle_id,
                    audit.order_id,
                    _stamp(audit.audited_at_utc),
                    audit.canonical_json(),
                ),
            )

    def fee_audits(self, cycle_id: str) -> Sequence[FeeAudit]:
        rows = self._rows(
            "SELECT audit_json FROM fees WHERE cycle_id = ? ORDER BY audited_at_utc, order_id",
            cycle_id,
        )
        return [FeeAudit.model_validate_json(str(row[0])) for row in rows]

    def latest_fee_audits(self, cycles: int) -> Sequence[FeeAudit]:
        if cycles <= 0:
            return []
        newest = self._rows(
            "SELECT c.cycle_id FROM cycles c WHERE EXISTS "
            "(SELECT 1 FROM fees f WHERE f.cycle_id = c.cycle_id) "
            "ORDER BY c.created_at_utc DESC, c.cycle_id DESC LIMIT ?",
            cycles,
        )
        found: list[FeeAudit] = []
        for (cycle_id,) in newest:
            found.extend(self.fee_audits(str(cycle_id)))
        return found

    def save_t1_audit(self, record: T1SweepAuditRecord) -> None:
        record = T1SweepAuditRecord.model_validate(record)
        with self._write() as db:
            self._require_cycle(db, record.cycle_id)
            db.execute(
                "INSERT INTO t1_audits (cycle_id, audited_at_utc, audit_json) VALUES (?, ?, ?)",
                (record.cycle_id, _stamp(record.audited_at_utc), record.canonical_json()),
            )

    def t1_audits(self, cycle_id: str) -> Sequence[T1SweepAuditRecord]:
        rows = self._rows(
            "SELECT audit_json FROM t1_audits WHERE cycle_id = ? ORDER BY id", cycle_id
        )
        return [T1SweepAuditRecord.model_validate_json(str(row[0])) for row in rows]

    # --- small facts --------------------------------------------------------------------

    def get_fact(self, key: str) -> str | None:
        rows = self._rows("SELECT value FROM kv WHERE key = ?", key)
        return None if not rows else str(rows[0][0])

    def set_fact(self, key: str, value: str, at_utc: datetime) -> None:
        if not key:
            raise ValueError("a fact needs a key")
        stamp = _stamp(at_utc)
        with self._write() as db:
            db.execute(
                "INSERT INTO kv (key, value, updated_at_utc) VALUES (?, ?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value, "
                "updated_at_utc = excluded.updated_at_utc",
                (key, value, stamp),
            )

    # --- alert de-duplication --------------------------------------------------------------

    def get_alert(self, key: str) -> AlertRecord | None:
        with self._lock:
            return self._alert_in(self._db, key)

    def _alert_in(self, db: sqlite3.Connection, key: str) -> AlertRecord | None:
        row = db.execute("SELECT alert_json FROM alerts WHERE key = ?", (key,)).fetchone()
        return None if row is None else AlertRecord.model_validate_json(row[0])

    def note_alert(self, key: str, kind: NoticeKind, at_utc: datetime) -> AlertRecord:
        """Count one more firing. A firing after the alert was resolved starts a new record."""
        _stamp(at_utc)
        with self._write() as db:
            current = self._alert_in(db, key)
            if current is None or current.resolved_at_utc is not None:
                record = AlertRecord(
                    key=key,
                    kind=NoticeKind(kind),
                    first_sent_utc=at_utc,
                    last_sent_utc=at_utc,
                    count=1,
                )
            else:
                record = current.revalidated(
                    kind=NoticeKind(kind), last_sent_utc=at_utc, count=current.count + 1
                )
            db.execute(
                "INSERT INTO alerts (key, alert_json) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET alert_json = excluded.alert_json",
                (key, record.canonical_json()),
            )
            return record

    def resolve_alert(self, key: str, at_utc: datetime) -> None:
        _stamp(at_utc)
        with self._write() as db:
            current = self._alert_in(db, key)
            if current is None or current.resolved_at_utc is not None:
                return
            resolved = current.revalidated(resolved_at_utc=at_utc)
            db.execute(
                "UPDATE alerts SET alert_json = ? WHERE key = ?", (resolved.canonical_json(), key)
            )


def _statements(script: str) -> list[str]:
    """Split a migration into statements, keeping trigger bodies whole."""
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        if line.strip().startswith("--"):
            continue
        buffer += line
        if sqlite3.complete_statement(buffer):
            if buffer.strip():
                statements.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        raise ValueError(f"incomplete SQL in a migration: {buffer.strip()[:60]}")
    return statements
