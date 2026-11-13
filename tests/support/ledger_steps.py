"""Steps that drive a ledger through its port, shared by the invariant tests.

They use only `RepoPort`, so they work against any implementation.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from builders import (
    APPROVE_BY,
    APPROVER_ID,
    CYCLE_ID,
    NOW,
    SESSION_DATE,
    make_report,
    make_snapshot,
    with_token,
)

from mammon.domain.contracts import BotState, ExecChannel, InterrogationReport, Stage
from mammon.ports.notifier import MessageRef
from mammon.ports.repo import ApprovalDecision, ApprovalRecord, CycleRecord, RepoPort

BRIEF_MESSAGE = MessageRef(channel_id=900000000000000002, message_id=900000000000000099)


def new_cycle(cycle_id: str = CYCLE_ID, session_date: date = SESSION_DATE) -> CycleRecord:
    return CycleRecord(
        cycle_id=cycle_id,
        session_date_et=session_date,
        stage=Stage.LIVE_MANUAL,
        exec_channel=ExecChannel.MANUAL_CARD,
        state=BotState.REVIEWING,
        created_at_utc=NOW,
        updated_at_utc=NOW,
    )


def move(repo: RepoPort, cycle_id: str, source: BotState, target: BotState, reason: str) -> None:
    repo.transition(
        cycle_id, from_state=source, to_state=target, reason=reason, payload_json="{}", at_utc=NOW
    )


def open_brief(
    repo: RepoPort, cycle_id: str = CYCLE_ID, **report_overrides: Any
) -> InterrogationReport:
    """Create a cycle and take it to AWAITING_APPROVAL with an undecided approval request."""
    repo.create_cycle(new_cycle(cycle_id))
    move(repo, cycle_id, BotState.REVIEWING, BotState.INTERROGATING, "SNAPSHOT_STORED")
    repo.save_snapshot(make_snapshot(cycle_id=cycle_id))
    report = with_token(make_report(cycle_id=cycle_id, **report_overrides))
    repo.save_interrogation(report)
    move(repo, cycle_id, BotState.INTERROGATING, BotState.AWAITING_APPROVAL, "BRIEF_POSTED")
    assert report.approval_token_hash is not None
    repo.save_approval_request(
        ApprovalRecord(
            cycle_id=cycle_id,
            token_hash=report.approval_token_hash,
            brief_hash=report.brief_hash(),
            message=BRIEF_MESSAGE,
            approve_by_utc=APPROVE_BY,
        )
    )
    return report


def approve(repo: RepoPort, cycle_id: str = CYCLE_ID) -> None:
    repo.decide_approval(
        cycle_id, decision=ApprovalDecision.APPROVED, approver_id=APPROVER_ID, at_utc=NOW
    )
