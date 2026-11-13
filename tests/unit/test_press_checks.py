"""The checks on every button press (plan 6.12), in their order, on a real SQLite ledger."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from builders import (
    APPROVAL_TOKEN,
    APPROVE_BY,
    APPROVER_ID,
    CYCLE_ID,
    DISCORD_VALUES,
    EXECUTE_BY,
    NOW,
    SESSION_DATE,
    STRANGER_ID,
    make_api_report,
    make_report,
    make_settings,
    with_token,
)
from ledger_steps import BRIEF_MESSAGE, approve, move, open_brief

from mammon.adapters.persistence import SqliteRepo
from mammon.domain.contracts import BotState, ExecChannel, Stage, intents_from_report
from mammon.ports.interactions import ButtonAction, ButtonPress, CommandName, CommandRequest
from mammon.ports.notifier import MessageRef
from mammon.ports.repo import ApprovalRecord, CycleRecord, OrderCardRecord
from mammon.workflows.press_checks import Place, check_command, check_press

GUILD = DISCORD_VALUES["discord_guild_id"]
APPROVALS = DISCORD_VALUES["discord_ch_approvals_id"]
ALERTS = DISCORD_VALUES["discord_ch_alerts_id"]
CARD_MESSAGE = MessageRef(channel_id=APPROVALS, message_id=900000000000000555)
PLACE = Place.from_settings(make_settings(Stage.LIVE_MANUAL))


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[SqliteRepo]:
    ledger = SqliteRepo(tmp_path / "ledger.sqlite3")
    yield ledger
    ledger.close()


def press(action: ButtonAction = ButtonAction.APPROVE, **fields: Any) -> ButtonPress:
    values: dict[str, Any] = {
        "action": action,
        "cycle_id": CYCLE_ID,
        "token": APPROVAL_TOKEN if action in ("approve", "abort", "confirm") else None,
        "user_id": APPROVER_ID,
        "guild_id": GUILD,
        "channel_id": APPROVALS,
        "message_id": BRIEF_MESSAGE.message_id,
        "pressed_at_utc": NOW,
    }
    values.update(fields)
    return ButtonPress.model_validate(values)


def code(repo: SqliteRepo, pressed: ButtonPress) -> str | None:
    refusal = check_press(pressed, place=PLACE, ledger=repo, now_utc=pressed.pressed_at_utc)
    return None if refusal is None else refusal.code


def carded(repo: SqliteRepo) -> None:
    report = open_brief(repo)
    approve(repo)
    repo.save_intents(intents_from_report(report), NOW)
    move(repo, CYCLE_ID, BotState.AWAITING_APPROVAL, BotState.AWAITING_MANUAL_FILL, "APPROVED")
    repo.save_order_card(
        OrderCardRecord(
            cycle_id=CYCLE_ID, message=CARD_MESSAGE, baseline_order_ids=(), posted_at_utc=NOW
        )
    )


# --- passing presses ------------------------------------------------------------------------


@pytest.mark.parametrize("action", [ButtonAction.APPROVE, ButtonAction.ABORT])
def test_a_valid_press_on_the_brief_passes(repo: SqliteRepo, action: ButtonAction) -> None:
    open_brief(repo)
    assert code(repo, press(action)) is None


def test_a_valid_done_on_the_card_passes(repo: SqliteRepo) -> None:
    carded(repo)
    assert code(repo, press(ButtonAction.DONE, message_id=CARD_MESSAGE.message_id)) is None


@pytest.mark.parametrize("action", [ButtonAction.RECHECK, ButtonAction.FINISH, ButtonAction.CANCEL])
def test_follow_ups_may_sit_in_alerts(repo: SqliteRepo, action: ButtonAction) -> None:
    carded(repo)
    assert code(repo, press(action, channel_id=ALERTS, message_id=12345)) is None


# --- check 1: who -------------------------------------------------------------------------------


def test_a_stranger_is_refused_and_reported(repo: SqliteRepo) -> None:
    open_brief(repo)
    refusal = check_press(press(user_id=STRANGER_ID), place=PLACE, ledger=repo, now_utc=NOW)
    assert refusal is not None
    assert (refusal.code, refusal.report_to_owner) == ("NOT_APPROVER", True)
    assert "Nothing was changed" in refusal.reply.text


def test_without_discord_settings_every_press_is_refused(repo: SqliteRepo) -> None:
    open_brief(repo)
    assert Place.from_settings(make_settings(Stage.DEV)) is None
    refusal = check_press(press(), place=None, ledger=repo, now_utc=NOW)
    assert refusal is not None
    assert (refusal.code, refusal.report_to_owner) == ("NOT_APPROVER", False)


# --- check 2: where ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "where",
    [{"guild_id": 123456789}, {"guild_id": None}, {"channel_id": ALERTS}, {"channel_id": 42}],
    ids=str,
)
def test_the_wrong_place_is_refused(repo: SqliteRepo, where: dict[str, Any]) -> None:
    open_brief(repo)
    assert code(repo, press(**where)) == "WRONG_PLACE"


# --- check 3: which cycle, state and message ---------------------------------------------------


def test_an_unknown_cycle_is_refused(repo: SqliteRepo) -> None:
    assert code(repo, press(cycle_id="20261203-ffff")) == "UNKNOWN_CYCLE"


def test_a_button_of_another_state_is_refused(repo: SqliteRepo) -> None:
    open_brief(repo)
    assert code(repo, press(ButtonAction.DONE)) == "STALE_BUTTON"
    move(repo, CYCLE_ID, BotState.AWAITING_APPROVAL, BotState.IDLE, "APPROVAL_EXPIRED")
    assert code(repo, press()) == "STALE_BUTTON"


def test_a_button_from_an_old_message_is_refused(repo: SqliteRepo) -> None:
    open_brief(repo)
    assert code(repo, press(message_id=BRIEF_MESSAGE.message_id + 1)) == "STALE_BUTTON"


def test_done_from_another_message_is_refused(repo: SqliteRepo) -> None:
    carded(repo)
    assert code(repo, press(ButtonAction.DONE, message_id=1)) == "STALE_BUTTON"


# --- check 4: token and brief ------------------------------------------------------------------


def test_another_token_is_refused_and_reported(repo: SqliteRepo) -> None:
    open_brief(repo)
    refusal = check_press(press(token="xxxxxxxxxxxx"), place=PLACE, ledger=repo, now_utc=NOW)
    assert refusal is not None
    assert (refusal.code, refusal.report_to_owner) == ("TOKEN_MISMATCH", True)


def test_a_missing_token_is_refused(repo: SqliteRepo) -> None:
    open_brief(repo)
    assert code(repo, press(token=None)) == "NO_APPROVAL"


def test_a_decided_brief_is_refused(repo: SqliteRepo) -> None:
    open_brief(repo)
    approve(repo)
    assert code(repo, press(ButtonAction.ABORT)) == "ALREADY_DECIDED"


def test_a_brief_changed_in_the_ledger_is_refused(repo: SqliteRepo, tmp_path: Path) -> None:
    open_brief(repo)
    with sqlite3.connect(tmp_path / "ledger.sqlite3") as raw:
        raw.execute(
            "UPDATE interrogations SET report_json = replace(report_json, ?, ?)",
            ('"friction_ratio_pct":"1.71"', '"friction_ratio_pct":"1.72"'),
        )
    refusal = check_press(press(), place=PLACE, ledger=repo, now_utc=NOW)
    assert refusal is not None
    assert (refusal.code, refusal.report_to_owner) == ("BRIEF_CHANGED", True)


# --- check 5: deadline --------------------------------------------------------------------------


def test_approve_after_approve_by_is_refused(repo: SqliteRepo) -> None:
    open_brief(repo)
    late = APPROVE_BY + timedelta(seconds=1)
    assert code(repo, press(pressed_at_utc=late)) == "PAST_DEADLINE"
    assert code(repo, press(pressed_at_utc=APPROVE_BY)) == "PAST_DEADLINE"  # "before" (L3)
    just_in_time = APPROVE_BY - timedelta(microseconds=1)
    assert code(repo, press(pressed_at_utc=just_in_time)) is None


def test_done_after_execute_by_is_refused(repo: SqliteRepo) -> None:
    carded(repo)
    late = EXECUTE_BY
    pressed = press(ButtonAction.DONE, message_id=CARD_MESSAGE.message_id, pressed_at_utc=late)
    assert code(repo, pressed) == "PAST_DEADLINE"
    cancel = press(ButtonAction.CANCEL, message_id=CARD_MESSAGE.message_id, pressed_at_utc=late)
    assert code(repo, cancel) is None  # cancelling late changes nothing that could buy


def test_the_checks_run_in_order(repo: SqliteRepo) -> None:
    """A press failing several checks gets the first one's answer: identity before all."""
    open_brief(repo)
    everything_wrong = press(
        user_id=STRANGER_ID,
        guild_id=None,
        token="xxxxxxxxxxxx",
        pressed_at_utc=APPROVE_BY + timedelta(hours=1),
    )
    assert code(repo, everything_wrong) == "NOT_APPROVER"


# --- Phase 4 review fixes ------------------------------------------------------------------------


def open_cycle_at(
    repo: SqliteRepo, stage: Stage, channel: ExecChannel, approve_by: datetime = APPROVE_BY
) -> None:
    """A cycle awaiting approval at `stage` on `channel`, its brief and approval stored."""
    repo.create_cycle(
        CycleRecord(
            cycle_id=CYCLE_ID,
            session_date_et=SESSION_DATE,
            stage=stage,
            exec_channel=channel,
            state=BotState.REVIEWING,
            created_at_utc=NOW,
            updated_at_utc=NOW,
        )
    )
    move(repo, CYCLE_ID, BotState.REVIEWING, BotState.INTERROGATING, "SNAPSHOT_STORED")
    maker = make_api_report if channel is ExecChannel.API else make_report
    report = with_token(maker())
    repo.save_interrogation(report)
    move(repo, CYCLE_ID, BotState.INTERROGATING, BotState.AWAITING_APPROVAL, "BRIEF_POSTED")
    assert report.approval_token_hash is not None
    repo.save_approval_request(
        ApprovalRecord(
            cycle_id=CYCLE_ID,
            token_hash=report.approval_token_hash,
            brief_hash=report.brief_hash(),
            message=BRIEF_MESSAGE,
            approve_by_utc=approve_by,
        )
    )


def test_confirm_belongs_to_the_api_channel_only(repo: SqliteRepo, tmp_path: Path) -> None:
    """M2: on a manual cycle there is no confirm step to press."""
    open_brief(repo)
    assert code(repo, press(ButtonAction.CONFIRM, message_id=1)) == "NO_CONFIRM_STEP"
    api = SqliteRepo(tmp_path / "api.sqlite3")
    try:
        open_cycle_at(api, Stage.LIVE_API, ExecChannel.API)
        at_live_api = Place.from_settings(make_settings(Stage.LIVE_API))
        confirm = press(ButtonAction.CONFIRM, message_id=1)
        assert check_press(confirm, place=at_live_api, ledger=api, now_utc=NOW) is None
    finally:
        api.close()


def test_a_shadow_cycle_has_no_buttons(repo: SqliteRepo) -> None:
    """M2: a SHADOW brief never had buttons, so a press on its cycle is refused."""
    open_cycle_at(repo, Stage.SHADOW, ExecChannel.MANUAL_CARD)
    assert code(repo, press()) == "NO_BUTTONS"


def test_the_earlier_deadline_wins(repo: SqliteRepo) -> None:
    """L4: the approval record's deadline cannot extend the brief's."""
    open_cycle_at(repo, Stage.LIVE_MANUAL, ExecChannel.MANUAL_CARD, APPROVE_BY + timedelta(hours=1))
    assert code(repo, press(pressed_at_utc=APPROVE_BY + timedelta(minutes=1))) == "PAST_DEADLINE"


def command(**fields: Any) -> CommandRequest:
    values: dict[str, Any] = {
        "name": CommandName.RESUME,
        "user_id": APPROVER_ID,
        "guild_id": GUILD,
        "channel_id": APPROVALS,
        "issued_at_utc": NOW,
    }
    values.update(fields)
    return CommandRequest.model_validate(values)


def test_commands_are_the_approvers_only() -> None:
    """L5: /mammon resume and the rest, approver only, in the Mammon server."""
    assert check_command(command(), place=PLACE) is None
    stranger = check_command(command(user_id=STRANGER_ID), place=PLACE)
    assert stranger is not None
    assert (stranger.code, stranger.report_to_owner) == ("NOT_APPROVER", True)
    elsewhere = check_command(command(guild_id=123456789), place=PLACE)
    assert elsewhere is not None
    assert elsewhere.code == "WRONG_PLACE"
    unconfigured = check_command(command(), place=None)
    assert unconfigured is not None
    assert unconfigured.code == "NOT_APPROVER"


def test_a_lowered_stage_decides_nothing(repo: SqliteRepo) -> None:
    """N1: after the owner lowers MAMMON_STAGE, an older brief's buttons are refused."""
    open_brief(repo)  # a LIVE_MANUAL cycle
    for lower in (Stage.SHADOW, Stage.DEV):
        place = Place.from_settings(make_settings(lower, **DISCORD_VALUES))
        refusal = check_press(press(), place=place, ledger=repo, now_utc=NOW)
        assert refusal is not None
        assert refusal.code == "STAGE_LOWERED"
    higher = Place.from_settings(make_settings(Stage.LIVE_API))
    assert check_press(press(), place=higher, ledger=repo, now_utc=NOW) is None
