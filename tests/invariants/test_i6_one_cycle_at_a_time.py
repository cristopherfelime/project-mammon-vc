"""I6. No cycle starts while a float is pending or another cycle is open
(plan section 7; spec invariant 3).
"""

from __future__ import annotations

import pytest
from builders import CYCLE_ID, NOW
from harness import CycleHarness, RepoHarness
from ledger_steps import move, new_cycle

from mammon.domain.contracts import APPROVED_STATES, BotState
from mammon.ports.errors import CycleAlreadyOpen

SECOND_ID = "20261203-0002"


@pytest.mark.parametrize("state", [state for state in BotState if state is not BotState.IDLE])
def test_every_state_but_idle_keeps_a_cycle_open(state: BotState) -> None:
    # An approved state always carries its approval time (CycleRecord's own rule).
    approved = NOW if state in APPROVED_STATES else None
    assert new_cycle().revalidated(state=state, approved_at_utc=approved).is_open


def test_an_idle_cycle_is_closed() -> None:
    assert not new_cycle().revalidated(state=BotState.IDLE).is_open


def test_the_ledger_refuses_a_second_cycle_while_one_is_open(repo_harness: RepoHarness) -> None:
    """Phase 3."""
    repo = repo_harness.make()
    repo.create_cycle(new_cycle())
    with pytest.raises(CycleAlreadyOpen):
        repo.create_cycle(new_cycle(SECOND_ID))
    open_now = repo.open_cycle()
    assert open_now is not None
    assert open_now.cycle_id == CYCLE_ID


def test_a_halted_cycle_still_blocks_the_next_one(repo_harness: RepoHarness) -> None:
    """Phase 3. A halt needs the owner; it must not be stepped over by a new cycle."""
    repo = repo_harness.make()
    repo.create_cycle(new_cycle())
    move(repo, CYCLE_ID, BotState.REVIEWING, BotState.HALTED_RISK_GUARD, "SCHEMA_DRIFT")
    with pytest.raises(CycleAlreadyOpen):
        repo.create_cycle(new_cycle(SECOND_ID))


def test_a_new_cycle_may_start_once_the_last_one_is_idle(repo_harness: RepoHarness) -> None:
    """Phase 3. The positive case."""
    repo = repo_harness.make()
    repo.create_cycle(new_cycle())
    move(repo, CYCLE_ID, BotState.REVIEWING, BotState.IDLE, "BELOW_MINIMUM")
    assert repo.open_cycle() is None
    repo.create_cycle(new_cycle(SECOND_ID))
    open_now = repo.open_cycle()
    assert open_now is not None
    assert open_now.cycle_id == SECOND_ID


async def test_no_brief_while_a_float_is_pending(cycle_harness: CycleHarness) -> None:
    """Phase 5."""
    await cycle_harness.poll(now_utc=NOW, float_pending=True)
    assert list(cycle_harness.briefs()) == []
    assert list(cycle_harness.intents()) == []


async def test_a_second_poll_does_not_raise_a_second_brief(cycle_harness: CycleHarness) -> None:
    """Phase 5. One cycle waits for approval; the next poll must leave it alone."""
    await cycle_harness.poll(now_utc=NOW)
    await cycle_harness.poll(now_utc=NOW)
    assert len(cycle_harness.briefs()) == 1
    assert cycle_harness.open_cycle_count() == 1
