"""I5. No order intent exists without passed gates and an approval record whose hashes
match (plan section 7; spec invariant 5).
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from builders import (
    APPROVE_BY,
    APPROVER_ID,
    CYCLE_ID,
    NOW,
    STRANGER_ID,
    make_leg,
    make_no_action_report,
    make_report,
    make_snapshot,
    with_token,
)
from harness import CycleHarness, RepoHarness
from ledger_steps import BRIEF_MESSAGE, approve, move, new_cycle, open_brief

from mammon.domain.contracts import (
    BotState,
    ContractViolation,
    InterrogationReport,
    intents_from_report,
)
from mammon.ports.errors import MissingApproval
from mammon.ports.interactions import ButtonAction
from mammon.ports.repo import ApprovalDecision, ApprovalRecord, IntentStatus

D = Decimal


@pytest.mark.parametrize(
    "report",
    [
        make_report(caps_clear=False),
        make_report(t1_float_clear=False),
        make_no_action_report(),
        make_no_action_report(routing_mode="NO_ACTION", halt_reason="BELOW_MINIMUM"),
    ],
    ids=["a gate failed", "float pending", "friction hold", "nothing to buy"],
)
def test_no_intent_from_a_report_that_is_not_actionable(report: InterrogationReport) -> None:
    with pytest.raises(ContractViolation):
        intents_from_report(report)


def test_every_intent_names_the_brief_it_came_from() -> None:
    report = make_report()
    intents = intents_from_report(report)
    assert [intent.leg_no for intent in intents] == [1, 2, 3]
    assert {intent.brief_hash for intent in intents} == {report.brief_hash()}
    assert [intent.remark for intent in intents] == [
        "MAMMON_20261203-7c1e_IVV",
        "MAMMON_20261203-7c1e_CIBR",
        "MAMMON_20261203-7c1e_ARTY",
    ]


def test_the_brief_hash_changes_with_any_part_of_the_plan() -> None:
    base = make_report()
    one_cent_moved = make_report(
        orders=(
            make_leg("US.IVV", "40.17"),
            make_leg("US.CIBR", "42.22"),
            make_leg("US.ARTY", "21.11"),
        )
    )
    changed = [
        one_cent_moved,
        make_report(friction_ratio_pct=D("1.72")),
        make_report(budget_limited_by="RESERVE"),
        make_report(cycle_id="20261203-7c1f"),
    ]
    hashes = {report.brief_hash() for report in changed}
    assert len(hashes) == len(changed)
    assert base.brief_hash() not in hashes


def test_the_brief_hash_ignores_the_token_that_approves_it() -> None:
    report = make_report()
    assert with_token(report).brief_hash() == report.brief_hash()
    assert with_token(report).canonical_json() != report.canonical_json()


def test_the_ledger_refuses_intents_without_an_approval(repo_harness: RepoHarness) -> None:
    """Phase 3."""
    repo = repo_harness.make()
    report = open_brief(repo)
    with pytest.raises(MissingApproval):
        repo.save_intents(intents_from_report(report), NOW)
    assert list(repo.intents(report.cycle_id)) == []


@pytest.mark.parametrize(
    "decision",
    [ApprovalDecision.ABORTED, ApprovalDecision.EXPIRED, ApprovalDecision.SUPERSEDED],
)
def test_the_ledger_refuses_intents_after_any_decision_but_approval(
    repo_harness: RepoHarness, decision: ApprovalDecision
) -> None:
    """Phase 3."""
    repo = repo_harness.make()
    report = open_brief(repo)
    person = APPROVER_ID if decision is ApprovalDecision.ABORTED else None
    repo.decide_approval(report.cycle_id, decision=decision, approver_id=person, at_utc=NOW)
    with pytest.raises(MissingApproval):
        repo.save_intents(intents_from_report(report), NOW)


def test_the_ledger_refuses_intents_from_another_brief(repo_harness: RepoHarness) -> None:
    """Phase 3. Approved, but the intents were made from a plan that is not the stored one."""
    repo = repo_harness.make()
    report = open_brief(repo)
    approve(repo)
    other = with_token(
        make_report(
            orders=(
                make_leg("US.IVV", "50.00"),
                make_leg("US.CIBR", "32.39"),
                make_leg("US.ARTY", "21.11"),
            )
        )
    )
    with pytest.raises(MissingApproval):
        repo.save_intents(intents_from_report(other), NOW)
    assert list(repo.intents(report.cycle_id)) == []


def test_the_ledger_refuses_intents_when_the_stored_report_failed_a_gate(
    repo_harness: RepoHarness,
) -> None:
    """Phase 3. Every hash matches here, so only the failed gate can cause the refusal."""
    repo = repo_harness.make()
    failed = make_report(reserve_clear=False)
    repo.create_cycle(new_cycle())
    move(repo, CYCLE_ID, BotState.REVIEWING, BotState.INTERROGATING, "SNAPSHOT_STORED")
    repo.save_snapshot(make_snapshot())
    repo.save_interrogation(failed)
    move(repo, CYCLE_ID, BotState.INTERROGATING, BotState.AWAITING_APPROVAL, "BRIEF_POSTED")
    repo.save_approval_request(
        ApprovalRecord(
            cycle_id=CYCLE_ID,
            token_hash="a" * 64,
            brief_hash=failed.brief_hash(),
            message=BRIEF_MESSAGE,
            approve_by_utc=APPROVE_BY,
        )
    )
    approve(repo)
    intents = [
        intent.revalidated(brief_hash=failed.brief_hash())
        for intent in intents_from_report(make_report())
    ]
    with pytest.raises(MissingApproval):
        repo.save_intents(intents, NOW)


def test_the_ledger_refuses_intents_that_differ_from_the_approved_legs(
    repo_harness: RepoHarness,
) -> None:
    """Phase 3. The right brief hash on other amounts: the ledger compares the legs too."""
    repo = repo_harness.make()
    report = open_brief(repo)
    approve(repo)
    other = make_report(
        orders=(
            make_leg("US.IVV", "50.00"),
            make_leg("US.CIBR", "32.39"),
            make_leg("US.ARTY", "21.11"),
        )
    )
    relabelled = [
        intent.revalidated(brief_hash=report.brief_hash()) for intent in intents_from_report(other)
    ]
    with pytest.raises(MissingApproval):
        repo.save_intents(relabelled, NOW)
    assert list(repo.intents(report.cycle_id)) == []


def test_the_ledger_stores_intents_once_everything_matches(repo_harness: RepoHarness) -> None:
    """Phase 3. The positive case, so the refusals above cannot pass by refusing everything."""
    repo = repo_harness.make()
    report = open_brief(repo)
    approve(repo)
    repo.save_intents(intents_from_report(report), NOW)
    stored = repo.intents(report.cycle_id)
    assert [tracked.intent for tracked in stored] == list(intents_from_report(report))
    assert {tracked.status for tracked in stored} == {IntentStatus.PENDING}


async def test_a_stranger_pressing_approve_creates_nothing(cycle_harness: CycleHarness) -> None:
    """Phase 5."""
    await cycle_harness.poll(now_utc=NOW)
    assert len(cycle_harness.briefs()) == 1
    await cycle_harness.press(ButtonAction.APPROVE, user_id=STRANGER_ID, at_utc=NOW)
    assert list(cycle_harness.intents()) == []
    assert list(cycle_harness.order_cards()) == []


async def test_the_approver_pressing_approve_creates_the_intents(
    cycle_harness: CycleHarness,
) -> None:
    """Phase 5. The positive case."""
    await cycle_harness.poll(now_utc=NOW)
    await cycle_harness.press(ButtonAction.APPROVE, user_id=cycle_harness.approver_id, at_utc=NOW)
    assert len(cycle_harness.intents()) == len(cycle_harness.briefs()[0].report.orders)
    assert len(cycle_harness.order_cards()) == 1
