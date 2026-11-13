"""The SQLite ledger (plan 6.5): storage, the port's refusals, and the database backstops."""

from __future__ import annotations

import sqlite3
import stat
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from builders import (
    APPROVE_BY,
    APPROVER_ID,
    CYCLE_ID,
    EXECUTE_BY,
    NOW,
    SESSION_DATE,
    make_broker_order,
    make_report,
    make_snapshot,
    with_token,
)
from ledger_steps import BRIEF_MESSAGE, approve, move, new_cycle, open_brief

from mammon.adapters.persistence import SCHEMA_VERSION, SqliteRepo
from mammon.domain.contracts import (
    BotState,
    ContractViolation,
    OrderIntent,
    OutcomeClass,
    T1Observation,
    T1SweepAuditRecord,
    intents_from_report,
)
from mammon.domain.state_machine import IllegalTransition
from mammon.ports.broker import FeeItem
from mammon.ports.errors import (
    AlreadyDecided,
    MissingApproval,
    RepoError,
    StaleState,
)
from mammon.ports.notifier import MessageRef, NoticeKind
from mammon.ports.repo import (
    FACT_FRACTIONAL_API,
    ApprovalDecision,
    ApprovalRecord,
    FeeAudit,
    IntentStatus,
    OrderCardRecord,
    OrderSource,
    RepoPort,
)

D = Decimal
LATER = NOW + timedelta(minutes=5)
CARD_MESSAGE = MessageRef(channel_id=900000000000000002, message_id=900000000000000123)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "mammon.sqlite3"


@pytest.fixture
def repo(path: Path) -> Iterator[SqliteRepo]:
    ledger = SqliteRepo(path)
    yield ledger
    ledger.close()


def _approved(repo: SqliteRepo) -> None:
    open_brief(repo)
    approve(repo)


# --- the file -----------------------------------------------------------------------------


def test_it_implements_the_port(repo: SqliteRepo) -> None:
    assert isinstance(repo, RepoPort)


def test_the_file_is_private_and_in_wal_mode(repo: SqliteRepo, path: Path) -> None:
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with sqlite3.connect(path) as raw:
        assert raw.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert repo.schema_version == SCHEMA_VERSION


def test_the_connection_commits_with_full_sync(repo: SqliteRepo) -> None:
    rows = repo._rows("PRAGMA synchronous")
    assert rows[0][0] == 2  # FULL


def test_a_newer_schema_is_refused(path: Path) -> None:
    SqliteRepo(path).close()
    with sqlite3.connect(path) as raw:
        raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(RepoError, match="newer"):
        SqliteRepo(path)


def test_records_survive_a_reopen(path: Path) -> None:
    first = SqliteRepo(path)
    first.create_cycle(new_cycle())
    first.save_snapshot(make_snapshot())
    first.close()
    second = SqliteRepo(path)
    try:
        assert second.open_cycle() == new_cycle()
        assert second.get_snapshot(CYCLE_ID) == make_snapshot()
    finally:
        second.close()


def test_money_comes_back_exactly(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    snapshot = make_snapshot(us_cash=D("-0.04"), my_cash=D("440.6400"))
    repo.save_snapshot(snapshot)
    loaded = repo.get_snapshot(CYCLE_ID)
    assert loaded == snapshot
    assert loaded is not None
    assert str(loaded.us_cash) == "-0.04"


def test_naive_times_are_refused(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    naive = datetime(2026, 12, 3, 15, 0)  # noqa: DTZ001 - the point of the test
    with pytest.raises(ValueError, match="UTC"):
        repo.set_fact(FACT_FRACTIONAL_API, "true", naive)
    with pytest.raises(ValueError):
        repo.transition(
            CYCLE_ID,
            from_state=BotState.REVIEWING,
            to_state=BotState.IDLE,
            reason="BELOW_MINIMUM",
            payload_json="{}",
            at_utc=naive,
        )
    cycle = repo.get_cycle(CYCLE_ID)
    assert cycle is not None
    assert cycle.state is BotState.REVIEWING


# --- cycles and transitions -------------------------------------------------------------------


def test_a_new_cycle_starts_in_reviewing_with_its_first_row(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    rows = repo.transitions(CYCLE_ID)
    assert [(r.from_state, r.to_state, r.reason) for r in rows] == [
        (BotState.IDLE, BotState.REVIEWING, "POLL")
    ]


def test_a_cycle_cannot_be_created_in_a_later_state(repo: SqliteRepo) -> None:
    with pytest.raises(ContractViolation):
        repo.create_cycle(new_cycle().revalidated(state=BotState.INTERROGATING))
    with pytest.raises(ContractViolation):
        repo.create_cycle(new_cycle().revalidated(outcome="SOMETHING"))


def test_a_cycle_id_is_used_once(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    move(repo, CYCLE_ID, BotState.REVIEWING, BotState.IDLE, "BELOW_MINIMUM")
    with pytest.raises(RepoError, match="already exists"):
        repo.create_cycle(new_cycle())


def test_a_move_the_state_machine_lacks_is_refused(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    with pytest.raises(IllegalTransition):
        move(repo, CYCLE_ID, BotState.REVIEWING, BotState.EXECUTING, "APPROVED")
    assert len(repo.transitions(CYCLE_ID)) == 1


def test_a_stale_from_state_is_refused(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    with pytest.raises(StaleState):
        move(repo, CYCLE_ID, BotState.INTERROGATING, BotState.IDLE, "NOTHING_TO_BUY")
    with pytest.raises(StaleState):
        move(repo, "20261203-ffff", BotState.REVIEWING, BotState.IDLE, "NOTHING_TO_BUY")


def test_the_end_of_a_cycle_records_its_outcome(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    ended = repo.transition(
        CYCLE_ID,
        from_state=BotState.REVIEWING,
        to_state=BotState.IDLE,
        reason="MARKET_CLOSED",
        payload_json='{"why": "holiday"}',
        at_utc=LATER,
        outcome_class=OutcomeClass.SKIP,
    )
    assert (ended.outcome, ended.outcome_class) == ("MARKET_CLOSED", OutcomeClass.SKIP)
    assert ended.updated_at_utc == LATER
    assert repo.get_cycle(CYCLE_ID) == ended


def test_a_halt_is_recorded_as_a_halt(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    move(repo, CYCLE_ID, BotState.REVIEWING, BotState.HALTED_RISK_GUARD, "SCHEMA_DRIFT")
    halted = repo.get_cycle(CYCLE_ID)
    assert halted is not None
    assert (halted.outcome, halted.outcome_class) == ("SCHEMA_DRIFT", OutcomeClass.HALT)


def test_an_outcome_class_belongs_only_to_an_ending(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    with pytest.raises(ContractViolation):
        repo.transition(
            CYCLE_ID,
            from_state=BotState.REVIEWING,
            to_state=BotState.INTERROGATING,
            reason="SNAPSHOT_STORED",
            payload_json="{}",
            at_utc=NOW,
            outcome_class=OutcomeClass.WAIT,
        )


@pytest.mark.parametrize("payload", ["", "{", "not json"])
def test_the_payload_must_be_json(repo: SqliteRepo, payload: str) -> None:
    repo.create_cycle(new_cycle())
    with pytest.raises(ValueError, match="JSON"):
        repo.transition(
            CYCLE_ID,
            from_state=BotState.REVIEWING,
            to_state=BotState.IDLE,
            reason="BELOW_MINIMUM",
            payload_json=payload,
            at_utc=NOW,
        )


def test_a_reason_must_be_a_code(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    with pytest.raises(ValueError):
        move(repo, CYCLE_ID, BotState.REVIEWING, BotState.IDLE, "the market was closed")


def test_the_approval_time_stays_after_the_cycle_ends(repo: SqliteRepo) -> None:
    _approved(repo)
    move(repo, CYCLE_ID, BotState.AWAITING_APPROVAL, BotState.AWAITING_MANUAL_FILL, "APPROVED")
    move(repo, CYCLE_ID, BotState.AWAITING_MANUAL_FILL, BotState.IDLE, "EXPIRED_NO_FILL")
    ended = repo.get_cycle(CYCLE_ID)
    assert ended is not None
    assert ended.approved_at_utc == NOW


def test_cycles_of_a_session_come_oldest_first(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    move(repo, CYCLE_ID, BotState.REVIEWING, BotState.IDLE, "BELOW_MINIMUM")
    later = new_cycle("20261203-0002").revalidated(created_at_utc=LATER, updated_at_utc=LATER)
    repo.create_cycle(later)
    ids = [cycle.cycle_id for cycle in repo.cycles_for_session(SESSION_DATE)]
    assert ids == [CYCLE_ID, "20261203-0002"]
    assert repo.cycles_for_session(SESSION_DATE + timedelta(days=1)) == []


# --- the database's own backstops -------------------------------------------------------------


def test_the_database_refuses_a_second_open_cycle(repo: SqliteRepo, path: Path) -> None:
    repo.create_cycle(new_cycle())
    with sqlite3.connect(path) as raw, pytest.raises(sqlite3.IntegrityError):
        raw.execute(
            "INSERT INTO cycles VALUES ('20261203-0002', '2026-12-03', 'REVIEWING', NULL, "
            "'2026-12-03T15:00:00.000000Z', '{}')"
        )


def test_the_database_refuses_a_second_approved_cycle_per_date(
    repo: SqliteRepo, path: Path
) -> None:
    repo.create_cycle(new_cycle())
    move(repo, CYCLE_ID, BotState.REVIEWING, BotState.IDLE, "BELOW_MINIMUM")
    with sqlite3.connect(path) as raw:
        raw.execute("UPDATE cycles SET approved_at_utc = 'x' WHERE cycle_id = ?", (CYCLE_ID,))
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(
                "INSERT INTO cycles VALUES ('20261203-0002', '2026-12-03', 'IDLE', 'y', "
                "'2026-12-03T15:00:00.000000Z', '{}')"
            )


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE fsm_transitions SET reason = 'EDITED'",
        "DELETE FROM fsm_transitions",
    ],
)
def test_transition_rows_cannot_be_rewritten(repo: SqliteRepo, path: Path, sql: str) -> None:
    repo.create_cycle(new_cycle())
    with sqlite3.connect(path) as raw, pytest.raises(sqlite3.IntegrityError, match="append"):
        raw.execute(sql)


def test_a_stored_intent_cannot_be_rewritten(repo: SqliteRepo, path: Path) -> None:
    report = open_brief(repo)
    approve(repo)
    repo.save_intents(intents_from_report(report), NOW)
    with sqlite3.connect(path) as raw:
        with pytest.raises(sqlite3.IntegrityError, match="never changes"):
            raw.execute("UPDATE order_intents SET intent_json = '{}'")
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute("DELETE FROM order_intents")


def test_a_decided_approval_cannot_be_rewritten(repo: SqliteRepo, path: Path) -> None:
    _approved(repo)
    with sqlite3.connect(path) as raw, pytest.raises(sqlite3.IntegrityError, match="once"):
        raw.execute("UPDATE approvals SET decision = 'ABORTED'")


# --- snapshots, reports and approvals ----------------------------------------------------------


def test_the_newest_snapshot_is_returned_and_older_ones_kept(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    assert repo.get_snapshot(CYCLE_ID) is None
    repo.save_snapshot(make_snapshot())
    fresh = make_snapshot(captured_at_utc=LATER, clock_skew_seconds=D("1.0"))
    repo.save_snapshot(fresh)
    assert repo.get_snapshot(CYCLE_ID) == fresh
    assert repo._rows("SELECT COUNT(*) FROM snapshots")[0][0] == 2


def test_records_need_their_cycle(repo: SqliteRepo) -> None:
    with pytest.raises(RepoError):
        repo.save_snapshot(make_snapshot())
    with pytest.raises(RepoError):
        repo.save_interrogation(make_report())


def test_saving_a_report_again_replaces_it_and_its_hash(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    repo.save_interrogation(make_report())
    replacement = make_report(budget_limited_by="RESERVE")
    repo.save_interrogation(replacement)
    stored = repo.get_interrogation(CYCLE_ID)
    assert stored is not None
    assert stored.report == replacement
    assert stored.brief_hash == replacement.brief_hash()
    assert stored.intact


def test_an_approval_request_is_stored_once_and_undecided(repo: SqliteRepo) -> None:
    report = open_brief(repo)
    stored = repo.get_approval(report.cycle_id)
    assert stored is not None
    assert stored.decision is None
    with pytest.raises(RepoError, match="already"):
        repo.save_approval_request(stored)
    pre_decided = stored.revalidated(
        cycle_id="20261204-0002",
        decision=ApprovalDecision.EXPIRED,
        decided_at_utc=NOW,
        approver_id=None,
    )
    with pytest.raises(ContractViolation):
        repo.save_approval_request(pre_decided)


def test_an_approval_is_decided_once(repo: SqliteRepo) -> None:
    open_brief(repo)
    decided = repo.decide_approval(
        CYCLE_ID, decision=ApprovalDecision.ABORTED, approver_id=APPROVER_ID, at_utc=NOW
    )
    assert decided.decision is ApprovalDecision.ABORTED
    with pytest.raises(AlreadyDecided):
        approve(repo)
    assert repo.get_approval(CYCLE_ID) == decided


def test_a_decision_follows_the_record_rules(repo: SqliteRepo) -> None:
    open_brief(repo)
    with pytest.raises(ValueError):  # a person approved, so the approver must be named
        repo.decide_approval(
            CYCLE_ID, decision=ApprovalDecision.APPROVED, approver_id=None, at_utc=NOW
        )
    with pytest.raises(RepoError):
        repo.decide_approval(
            "20261203-ffff", decision=ApprovalDecision.EXPIRED, approver_id=None, at_utc=NOW
        )


# --- intents ------------------------------------------------------------------------------------


def test_intents_need_an_open_cycle_at_or_after_approval(repo: SqliteRepo) -> None:
    report = open_brief(repo)
    approve(repo)
    move(repo, CYCLE_ID, BotState.AWAITING_APPROVAL, BotState.IDLE, "APPROVAL_EXPIRED")
    with pytest.raises(MissingApproval):
        repo.save_intents(intents_from_report(report), NOW)


def test_intents_are_stored_once(repo: SqliteRepo) -> None:
    report = open_brief(repo)
    approve(repo)
    intents = intents_from_report(report)
    repo.save_intents(intents[:1], NOW)
    with pytest.raises(RepoError, match="already"):
        repo.save_intents(intents[1:], NOW)


def test_an_empty_or_mixed_offer_is_refused(repo: SqliteRepo) -> None:
    report = open_brief(repo)
    approve(repo)
    intents = intents_from_report(report)
    with pytest.raises(MissingApproval):
        repo.save_intents([], NOW)
    other = intents[1].revalidated(cycle_id="20261203-0002")
    with pytest.raises(MissingApproval):
        repo.save_intents([intents[0], other], NOW)
    with pytest.raises(MissingApproval):
        repo.save_intents([intents[0], intents[0]], NOW)


def test_an_approval_after_its_deadline_is_refused(repo: SqliteRepo) -> None:
    report = open_brief(repo)
    approval = repo.get_approval(CYCLE_ID)
    assert approval is not None
    repo.decide_approval(
        CYCLE_ID,
        decision=ApprovalDecision.APPROVED,
        approver_id=APPROVER_ID,
        at_utc=approval.approve_by_utc + timedelta(seconds=1),
    )
    with pytest.raises(MissingApproval, match="deadline"):
        repo.save_intents(intents_from_report(report), NOW)


def test_an_approval_with_another_token_is_refused(repo: SqliteRepo) -> None:
    report = with_token(make_report())
    repo.create_cycle(new_cycle())
    move(repo, CYCLE_ID, BotState.REVIEWING, BotState.INTERROGATING, "SNAPSHOT_STORED")
    repo.save_interrogation(report)
    move(repo, CYCLE_ID, BotState.INTERROGATING, BotState.AWAITING_APPROVAL, "BRIEF_POSTED")
    repo.save_approval_request(
        ApprovalRecord(
            cycle_id=CYCLE_ID,
            token_hash="b" * 64,  # not the token the brief carries
            brief_hash=report.brief_hash(),
            message=BRIEF_MESSAGE,
            approve_by_utc=APPROVE_BY,
        )
    )
    approve(repo)
    with pytest.raises(MissingApproval, match="token"):
        repo.save_intents(intents_from_report(report), NOW)
    with pytest.raises(MissingApproval, match="token"):
        move(repo, CYCLE_ID, BotState.AWAITING_APPROVAL, BotState.AWAITING_MANUAL_FILL, "APPROVED")


def test_the_report_is_fixed_once_it_asks_for_approval(repo: SqliteRepo) -> None:
    report = open_brief(repo)
    with pytest.raises(RepoError, match="fixed"):
        repo.save_interrogation(make_report(budget_limited_by="RESERVE"))
    stored = repo.get_interrogation(CYCLE_ID)
    assert stored is not None
    assert stored.report == report


def test_an_approved_state_needs_a_valid_approval(repo: SqliteRepo) -> None:
    """Review M4: entering an approved state checks the approval, not only the date."""
    open_brief(repo)
    with pytest.raises(MissingApproval):
        move(repo, CYCLE_ID, BotState.AWAITING_APPROVAL, BotState.AWAITING_MANUAL_FILL, "APPROVED")
    cycle = repo.get_cycle(CYCLE_ID)
    assert cycle is not None
    assert (cycle.state, cycle.approved_at_utc) == (BotState.AWAITING_APPROVAL, None)
    assert len(repo.transitions(CYCLE_ID)) == 3  # the refused move left no row


def test_an_approval_does_not_outlive_its_execute_by(repo: SqliteRepo) -> None:
    """Review M5: a timely approval cannot be used after the brief's execute_by."""
    report = open_brief(repo)
    approve(repo)
    late = EXECUTE_BY + timedelta(seconds=1)
    with pytest.raises(MissingApproval, match="expired"):
        repo.save_intents(intents_from_report(report), late)
    with pytest.raises(MissingApproval, match="expired"):
        repo.transition(
            CYCLE_ID,
            from_state=BotState.AWAITING_APPROVAL,
            to_state=BotState.AWAITING_MANUAL_FILL,
            reason="APPROVED",
            payload_json="{}",
            at_utc=late,
        )


def test_an_idle_cycle_cannot_be_reopened(repo: SqliteRepo) -> None:
    """Review M5: create_cycle is the only way in, so an old approval stays old."""
    open_brief(repo)
    approve(repo)
    move(repo, CYCLE_ID, BotState.AWAITING_APPROVAL, BotState.IDLE, "RECHECK_FAILED")
    with pytest.raises(ContractViolation, match="reopened"):
        move(repo, CYCLE_ID, BotState.IDLE, BotState.REVIEWING, "POLL")


def test_a_decision_is_taken_only_while_awaiting_approval(repo: SqliteRepo) -> None:
    open_brief(repo)
    move(repo, CYCLE_ID, BotState.AWAITING_APPROVAL, BotState.IDLE, "APPROVAL_EXPIRED")
    with pytest.raises(StaleState):
        approve(repo)


def test_an_intent_never_returns_to_pending(repo: SqliteRepo, path: Path) -> None:
    """Review L6: a leg back in PENDING could be sent twice."""
    report = open_brief(repo)
    approve(repo)
    repo.save_intents(intents_from_report(report), NOW)
    repo.set_intent_status(CYCLE_ID, "US.IVV", IntentStatus.SUBMITTED, LATER)
    with pytest.raises(ContractViolation):
        repo.set_intent_status(CYCLE_ID, "US.IVV", IntentStatus.PENDING, LATER)
    with sqlite3.connect(path) as raw, pytest.raises(sqlite3.IntegrityError, match="PENDING"):
        raw.execute("UPDATE order_intents SET status = 'PENDING' WHERE code = 'US.IVV'")


def test_a_subclass_of_an_intent_cannot_skip_validation(repo: SqliteRepo) -> None:
    """Review L2: the ledger reads the fields, it does not call the object's own methods."""
    report = open_brief(repo)
    approve(repo)
    intent = intents_from_report(report)[0]

    class Sneaky(OrderIntent):
        def revalidated(self, **changes: object) -> Sneaky:
            return self

    forged = Sneaky.model_construct(**{**dict(intent), "code": "US.NVDA"})
    with pytest.raises(MissingApproval):
        repo.save_intents([forged], NOW)
    assert repo.intents(CYCLE_ID) == []


def test_intent_status_moves_and_the_intent_stays(repo: SqliteRepo) -> None:
    report = open_brief(repo)
    approve(repo)
    intents = intents_from_report(report)
    repo.save_intents(intents, NOW)
    repo.set_intent_status(CYCLE_ID, "US.CIBR", IntentStatus.MATCHED, LATER)
    tracked = repo.intents(CYCLE_ID)
    assert [t.intent for t in tracked] == list(intents)
    assert [t.status for t in tracked] == [
        IntentStatus.PENDING,
        IntentStatus.MATCHED,
        IntentStatus.PENDING,
    ]
    assert tracked[1].updated_at_utc == LATER
    with pytest.raises(RepoError):
        repo.set_intent_status("20261203-ffff", "US.IVV", IntentStatus.MATCHED, LATER)


# --- broker orders and order cards --------------------------------------------------------------


def _with_intents(repo: SqliteRepo, cycle_id: str = CYCLE_ID) -> None:
    """A cycle approved with its intents stored, still awaiting approval."""
    report = open_brief(repo, cycle_id)
    approve(repo, cycle_id)
    repo.save_intents(intents_from_report(report), NOW)


def _carded(repo: SqliteRepo) -> None:
    """A cycle in AWAITING_MANUAL_FILL with its intents stored, as plan 6.13 leaves it."""
    _with_intents(repo)
    move(repo, CYCLE_ID, BotState.AWAITING_APPROVAL, BotState.AWAITING_MANUAL_FILL, "APPROVED")


def test_an_order_is_recorded_and_refreshed(repo: SqliteRepo) -> None:
    _carded(repo)
    repo.record_order(CYCLE_ID, make_broker_order(status="FILLED_PART"), OrderSource.MANUAL, NOW)
    repo.record_order(CYCLE_ID, make_broker_order(), OrderSource.MANUAL, LATER)
    recorded = repo.recorded_orders(CYCLE_ID)
    assert len(recorded) == 1
    assert recorded[0].order.status == "FILLED_ALL"
    assert recorded[0].seen_at_utc == LATER


@pytest.mark.parametrize(
    "order",
    [
        {"code": "US.NVDA"},
        {"code": "MY.1155"},
        {"side": "SELL"},
    ],
)
def test_an_order_outside_the_plan_is_not_attributed(
    repo: SqliteRepo, order: dict[str, str]
) -> None:
    _carded(repo)
    with pytest.raises(ContractViolation):
        repo.record_order(CYCLE_ID, make_broker_order(**order), OrderSource.MANUAL, NOW)
    assert repo.recorded_orders(CYCLE_ID) == []


def test_an_order_needs_a_stored_intent_for_its_etf(repo: SqliteRepo) -> None:
    """Review M4 (b): no intent for the ETF, no order attributed to the cycle."""
    repo.create_cycle(new_cycle())
    with pytest.raises(ContractViolation, match="no stored intent"):
        repo.record_order(CYCLE_ID, make_broker_order(), OrderSource.API, NOW)
    assert repo.recorded_orders(CYCLE_ID) == []


def test_an_order_belongs_to_one_cycle(repo: SqliteRepo) -> None:
    _carded(repo)
    repo.record_order(CYCLE_ID, make_broker_order(), OrderSource.MANUAL, NOW)
    move(repo, CYCLE_ID, BotState.AWAITING_MANUAL_FILL, BotState.IDLE, "NO_FILL")
    _with_intents(repo, "20261203-0002")
    with pytest.raises(ContractViolation, match="already belongs"):
        repo.record_order("20261203-0002", make_broker_order(), OrderSource.MANUAL, NOW)


def _card(cycle_id: str = CYCLE_ID) -> OrderCardRecord:
    return OrderCardRecord(
        cycle_id=cycle_id,
        message=CARD_MESSAGE,
        baseline_order_ids=("FA1", "FA2"),
        posted_at_utc=NOW,
    )


def test_an_order_card_is_stored_once(repo: SqliteRepo) -> None:
    _carded(repo)
    assert repo.get_order_card(CYCLE_ID) is None
    repo.save_order_card(_card())
    assert repo.get_order_card(CYCLE_ID) == _card()
    with pytest.raises(RepoError):
        repo.save_order_card(_card())


def test_a_card_needs_the_manual_fill_state_and_stored_intents(repo: SqliteRepo) -> None:
    """Review M4 (a): a card is posted for approved, stored intents only."""
    open_brief(repo)
    approve(repo)
    with pytest.raises(ContractViolation, match="AWAITING_MANUAL_FILL"):
        repo.save_order_card(_card())
    move(repo, CYCLE_ID, BotState.AWAITING_APPROVAL, BotState.AWAITING_MANUAL_FILL, "APPROVED")
    with pytest.raises(MissingApproval, match="no stored intents"):
        repo.save_order_card(_card())
    assert repo.get_order_card(CYCLE_ID) is None


@pytest.mark.parametrize("sent", [IntentStatus.SUBMITTED, IntentStatus.UNKNOWN])
def test_a_sent_or_unknown_leg_never_goes_to_a_card(
    repo: SqliteRepo, path: Path, sent: IntentStatus
) -> None:
    """Review L-c: a card for a leg that may already exist is a resubmission by hand."""
    _with_intents(repo)
    repo.set_intent_status(CYCLE_ID, "US.IVV", sent, LATER)
    with pytest.raises(ContractViolation):
        repo.set_intent_status(CYCLE_ID, "US.IVV", IntentStatus.HANDED_TO_CARD, LATER)
    with sqlite3.connect(path) as raw, pytest.raises(sqlite3.IntegrityError, match="card"):
        raw.execute("UPDATE order_intents SET status = 'HANDED_TO_CARD' WHERE code = 'US.IVV'")


def test_a_refused_leg_may_go_to_a_card(repo: SqliteRepo) -> None:
    _with_intents(repo)
    repo.set_intent_status(CYCLE_ID, "US.CIBR", IntentStatus.REJECTED, LATER)
    repo.set_intent_status(CYCLE_ID, "US.CIBR", IntentStatus.HANDED_TO_CARD, LATER)
    repo.set_intent_status(CYCLE_ID, "US.CIBR", IntentStatus.MATCHED, LATER)
    with pytest.raises(ContractViolation):
        repo.set_intent_status(CYCLE_ID, "US.CIBR", IntentStatus.SUBMITTED, LATER)


# --- fees, settlement, facts, alerts -------------------------------------------------------------


def _audit(cycle_id: str, order_id: str, actual: str, at: datetime = NOW) -> FeeAudit:
    return FeeAudit(
        cycle_id=cycle_id,
        order_id=order_id,
        estimated_usd=D("0.65"),
        actual_usd=D(actual),
        items=(FeeItem(name="Platform Fees", amount=D("0.40")),),
        within_tolerance=abs(D(actual) - D("0.65")) <= D("0.02"),
        audited_at_utc=at,
    )


def test_a_fee_audit_is_replaced_by_a_later_one(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    repo.save_fee_audit(_audit(CYCLE_ID, "FA1", "0.00"))
    repo.save_fee_audit(_audit(CYCLE_ID, "FA1", "0.64", LATER))
    audits = repo.fee_audits(CYCLE_ID)
    assert [a.actual_usd for a in audits] == [D("0.64")]


def test_latest_fee_audits_take_the_newest_cycles_first(repo: SqliteRepo) -> None:
    ids = ["20261203-0001", "20261204-0002", "20261205-0003"]
    for number, cycle_id in enumerate(ids):
        at = NOW + timedelta(days=number)
        cycle = new_cycle(cycle_id, (at - timedelta(hours=15)).date()).revalidated(
            created_at_utc=at, updated_at_utc=at
        )
        repo.create_cycle(cycle)
        if number != 1:  # the middle cycle has no audit and is skipped
            repo.save_fee_audit(_audit(cycle_id, f"FA{number}", "0.65", at))
        move(repo, cycle_id, BotState.REVIEWING, BotState.IDLE, "BELOW_MINIMUM")
    assert [a.cycle_id for a in repo.latest_fee_audits(2)] == [ids[2], ids[0]]
    assert [a.cycle_id for a in repo.latest_fee_audits(1)] == [ids[2]]
    assert repo.latest_fee_audits(0) == []


def test_settlement_checks_are_kept_in_order(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    pending = T1SweepAuditRecord(
        cycle_id=CYCLE_ID,
        audited_at_utc=NOW,
        post_sweep_us_cash=D("-103.29"),
        post_sweep_my_cash=D("440.64"),
        post_sweep_my_withdrawable=D("0"),
        interest_charged_amount=D("0"),
        observation=T1Observation.PENDING,
        sweep_cleared_cleanly=False,
        fpx_topup_required_myr=D("0"),
    )
    clean = pending.revalidated(
        audited_at_utc=LATER,
        post_sweep_us_cash=D("0"),
        post_sweep_my_cash=D("-2.09"),
        observation=T1Observation.CLEAN,
        sweep_cleared_cleanly=True,
    )
    repo.save_t1_audit(pending)
    repo.save_t1_audit(clean)
    assert list(repo.t1_audits(CYCLE_ID)) == [pending, clean]


def test_facts_are_set_and_replaced(repo: SqliteRepo) -> None:
    assert repo.get_fact(FACT_FRACTIONAL_API) is None
    repo.set_fact(FACT_FRACTIONAL_API, "unknown", NOW)
    repo.set_fact(FACT_FRACTIONAL_API, "false", LATER)
    assert repo.get_fact(FACT_FRACTIONAL_API) == "false"
    with pytest.raises(ValueError):
        repo.set_fact("", "x", NOW)


def test_an_alert_counts_its_firings_until_resolved(repo: SqliteRepo) -> None:
    assert repo.get_alert("OPEND_OFFLINE") is None
    first = repo.note_alert("OPEND_OFFLINE", NoticeKind.WAIT, NOW)
    second = repo.note_alert("OPEND_OFFLINE", NoticeKind.WAIT, LATER)
    assert (first.count, second.count) == (1, 2)
    assert (second.first_sent_utc, second.last_sent_utc) == (NOW, LATER)
    repo.resolve_alert("OPEND_OFFLINE", LATER)
    resolved = repo.get_alert("OPEND_OFFLINE")
    assert resolved is not None
    assert resolved.resolved_at_utc == LATER
    repo.resolve_alert("OPEND_OFFLINE", LATER + timedelta(hours=1))  # already resolved: no-op
    repo.resolve_alert("NEVER_FIRED", LATER)  # unknown key: no-op
    again = repo.note_alert("OPEND_OFFLINE", NoticeKind.WAIT, LATER + timedelta(days=1))
    assert (again.count, again.resolved_at_utc) == (1, None)


def test_writes_from_two_threads_do_not_interleave(repo: SqliteRepo) -> None:
    import threading

    errors: list[BaseException] = []

    def fire(key: str) -> None:
        try:
            for minute in range(25):
                repo.note_alert(key, NoticeKind.WAIT, NOW + timedelta(minutes=minute))
        except BaseException as error:  # pragma: no cover - reported below
            errors.append(error)

    threads = [threading.Thread(target=fire, args=("SHARED",)) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    shared = repo.get_alert("SHARED")
    assert shared is not None
    assert shared.count == 100


def test_times_are_stored_in_utc(repo: SqliteRepo) -> None:
    repo.create_cycle(new_cycle())
    stamp = repo._rows("SELECT created_at_utc FROM fsm_transitions")[0][0]
    assert stamp == NOW.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@pytest.mark.parametrize(
    "chain",
    [
        [IntentStatus.SUBMITTED],
        [IntentStatus.UNKNOWN, IntentStatus.SUBMITTED],
    ],
)
def test_a_sent_leg_cannot_reach_a_card_through_rejected(
    repo: SqliteRepo, path: Path, chain: list[IntentStatus]
) -> None:
    """Review N2: REJECTED is only for a leg that was never sent."""
    _with_intents(repo)
    for status in chain:
        repo.set_intent_status(CYCLE_ID, "US.IVV", status, LATER)
    with pytest.raises(ContractViolation):
        repo.set_intent_status(CYCLE_ID, "US.IVV", IntentStatus.REJECTED, LATER)
    with sqlite3.connect(path) as raw, pytest.raises(sqlite3.IntegrityError, match="unsent"):
        raw.execute("UPDATE order_intents SET status = 'REJECTED' WHERE code = 'US.IVV'")
