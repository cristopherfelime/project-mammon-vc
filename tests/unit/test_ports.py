"""Ports: the frozen method lists, and the rules of the records that cross them.

The method lists are written out on purpose. Ports are frozen after phase 1, so adding,
removing or renaming a method must fail a test and be a deliberate, approved change.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from builders import (
    APPROVAL_TOKEN,
    APPROVE_BY,
    CYCLE_ID,
    EXECUTE_BY,
    NOW,
    SESSION_DATE,
    make_account,
    make_api_report,
    make_broker_order,
    make_no_action_report,
    make_report,
    make_snapshot,
    with_token,
)
from pydantic import ValidationError

from mammon.domain.contracts import (
    BotState,
    CardEntryMode,
    ExecChannel,
    Stage,
    intents_from_report,
)
from mammon.ports.broker import (
    BROKER_PRIVILEGED_METHODS,
    BROKER_READ_METHODS,
    BrokerHealth,
    BrokerPort,
    TradingDayInfo,
    TradingDayKind,
)
from mammon.ports.clock import ClockPort
from mammon.ports.errors import OrderRejected, PortError, RepoError, StageError
from mammon.ports.fx import FxRatePort
from mammon.ports.interactions import (
    ButtonAction,
    ButtonPress,
    InteractionPort,
    InteractionReply,
)
from mammon.ports.notifier import (
    BriefCard,
    MessageRef,
    Notice,
    NoticeKind,
    NotifierPort,
    OrderCard,
)
from mammon.ports.repo import (
    ApprovalDecision,
    ApprovalRecord,
    CycleRecord,
    RepoPort,
    StoredInterrogation,
)

D = Decimal


def public_methods(port: type) -> set[str]:
    return {name for name, value in vars(port).items() if callable(value) and name[0] != "_"}


# --- the frozen surfaces ------------------------------------------------------


def test_broker_port_is_exactly_the_reviewed_methods() -> None:
    assert public_methods(BrokerPort) == BROKER_READ_METHODS | BROKER_PRIVILEGED_METHODS
    assert not BROKER_READ_METHODS & BROKER_PRIVILEGED_METHODS
    assert len(BROKER_READ_METHODS) == 12


def test_notifier_interaction_and_clock_ports_are_frozen() -> None:
    assert public_methods(NotifierPort) == {
        "post_brief",
        "post_order_card",
        "post_notice",
        "close_message",
    }
    assert public_methods(InteractionPort) == {"on_button", "on_command"}
    assert public_methods(ClockPort) == {"now_utc", "sleep"}
    assert public_methods(FxRatePort) == {"reference_usdmyr"}


def test_repo_port_is_frozen() -> None:
    assert public_methods(RepoPort) == {
        "create_cycle",
        "get_cycle",
        "open_cycle",
        "cycles_for_session",
        "transition",
        "transitions",
        "save_snapshot",
        "get_snapshot",
        "save_interrogation",
        "get_interrogation",
        "save_approval_request",
        "get_approval",
        "decide_approval",
        "save_intents",
        "intents",
        "set_intent_status",
        "record_order",
        "recorded_orders",
        "save_order_card",
        "get_order_card",
        "save_fee_audit",
        "fee_audits",
        "latest_fee_audits",
        "save_t1_audit",
        "t1_audits",
        "get_fact",
        "set_fact",
        "get_alert",
        "note_alert",
        "resolve_alert",
    }


def test_errors_share_one_base() -> None:
    assert issubclass(StageError, PortError)
    assert issubclass(RepoError, PortError)
    rejected = OrderRejected("quantity not allowed", fractional_related=True)
    assert rejected.fractional_related is True
    assert isinstance(rejected, PortError)


# --- broker records ---------------------------------------------------------------


def test_health_is_usable_only_when_everything_is_up() -> None:
    fields: dict[str, Any] = {
        "reachable": True,
        "quote_logged_in": True,
        "trade_logged_in": True,
        "program_status": "READY",
        "opend_version": "1012",
        "server_time_utc": NOW,
        "us_market_state": "AFTERNOON",
    }
    assert BrokerHealth(**fields).usable
    for name in ("reachable", "quote_logged_in", "trade_logged_in"):
        assert not BrokerHealth(**{**fields, name: False}).usable


def test_account_number_is_not_in_the_text_form() -> None:
    account = make_account()
    assert str(account.acc_id) not in repr(account)


def test_executed_notional_is_filled_quantity_times_average_price() -> None:
    order = make_broker_order(dealt_qty=D("0.0336"), dealt_avg_price=D("756.82"))
    assert order.executed_notional == D("25.429152")


def test_broker_records_refuse_floats() -> None:
    with pytest.raises(ValidationError):
        make_broker_order(dealt_qty=0.0336)


def test_api_intents_carry_three_decimal_quantities() -> None:
    intents = intents_from_report(make_api_report())
    assert {intent.qty_decimals for intent in intents} == {3}
    assert {intent.channel for intent in intents} == {ExecChannel.API}


def test_trading_day_can_be_unknown() -> None:
    info = TradingDayInfo(day=date(2027, 1, 4), kind=TradingDayKind.UNKNOWN)
    assert info.kind is not TradingDayKind.CLOSED


# --- notifier records ----------------------------------------------------------------


def test_live_brief_needs_the_token_that_the_report_stores() -> None:
    snapshot = make_snapshot()
    report = with_token(make_report())
    card = BriefCard(snapshot=snapshot, report=report, shadow=False, approval_token=APPROVAL_TOKEN)
    assert APPROVAL_TOKEN not in repr(card)
    with pytest.raises(ValidationError):
        BriefCard(snapshot=snapshot, report=report, shadow=False, approval_token="tok_another_1234")
    with pytest.raises(ValidationError):
        BriefCard(snapshot=snapshot, report=report, shadow=False)
    with pytest.raises(ValidationError):
        BriefCard(
            snapshot=snapshot, report=make_report(), shadow=False, approval_token=APPROVAL_TOKEN
        )


def test_shadow_brief_has_no_token() -> None:
    snapshot = make_snapshot()
    assert BriefCard(snapshot=snapshot, report=make_report(), shadow=True).approval_token is None
    with pytest.raises(ValidationError):
        BriefCard(snapshot=snapshot, report=with_token(make_report()), shadow=True)


def test_no_brief_for_a_report_that_is_not_actionable() -> None:
    with pytest.raises(ValidationError):
        BriefCard(snapshot=make_snapshot(), report=make_no_action_report(), shadow=True)


def _card(**overrides: Any) -> OrderCard:
    fields: dict[str, Any] = {
        "cycle_id": CYCLE_ID,
        "intents": intents_from_report(make_report()),
        "entry_mode": CardEntryMode.AMOUNT,
        "execute_by_utc": EXECUTE_BY,
    }
    fields.update(overrides)
    return OrderCard(**fields)


def test_order_card_is_built_from_the_intents_of_one_approved_brief() -> None:
    card = _card()
    intents = card.intents
    assert card.after_api_rejection is False
    assert card.total_notional_usd == D("103.50")
    assert card.brief_hash == make_report().brief_hash()
    assert _card(intents=intents[:1]).total_notional_usd == D("40.16")
    other_brief = intents[1].revalidated(brief_hash="0" * 64)
    other_cycle = intents[1].revalidated(cycle_id="20261204-0001")
    for bad in (
        (),
        (intents[0], intents[0]),
        (intents[1], intents[0]),  # out of the universe order
        (intents[0], other_brief),
        (intents[0], other_cycle),
    ):
        with pytest.raises(ValidationError):
            _card(intents=bad)


def test_order_card_refuses_an_intent_that_skipped_validation() -> None:
    intents = intents_from_report(make_report())
    impossible = intents[0].model_copy(update={"side": "SELL"})
    with pytest.raises(ValidationError):
        _card(intents=(impossible, intents[1]))


def test_tokens_stay_out_of_every_dump() -> None:
    card = BriefCard(
        snapshot=make_snapshot(),
        report=with_token(make_report()),
        shadow=False,
        approval_token=APPROVAL_TOKEN,
    )
    assert card.approval_token == APPROVAL_TOKEN
    assert APPROVAL_TOKEN not in card.model_dump_json()
    assert APPROVAL_TOKEN not in str(card.model_dump())


def test_a_reply_may_offer_only_the_confirm_step() -> None:
    assert InteractionReply(text="Approved.").buttons == ()
    confirm = InteractionReply(text="Confirm buy?", buttons=(ButtonAction.CONFIRM,))
    assert confirm.buttons == (ButtonAction.CONFIRM,)
    with pytest.raises(ValidationError):
        InteractionReply(text="x", buttons=(ButtonAction.APPROVE,))


def test_notice_buttons_are_only_the_follow_ups_and_need_a_cycle() -> None:
    follow_ups = (ButtonAction.RECHECK, ButtonAction.FINISH, ButtonAction.CANCEL)
    notice = Notice(
        kind=NoticeKind.SUMMARY,
        key="fills:20261203-7c1e",
        title="Two of three orders found",
        cycle_id=CYCLE_ID,
        buttons=follow_ups,
    )
    assert notice.buttons == follow_ups
    with pytest.raises(ValidationError):
        Notice(kind=NoticeKind.SUMMARY, key="k", title="t", buttons=follow_ups)
    with pytest.raises(ValidationError):
        Notice(
            kind=NoticeKind.HALT,
            key="k",
            title="t",
            cycle_id=CYCLE_ID,
            buttons=(ButtonAction.APPROVE,),
        )


def test_button_press_keeps_the_token_out_of_its_text_form() -> None:
    press = ButtonPress(
        action=ButtonAction.APPROVE,
        cycle_id=CYCLE_ID,
        token=APPROVAL_TOKEN,
        user_id=111111111111111111,
        guild_id=900000000000000001,
        channel_id=900000000000000002,
        message_id=900000000000000099,
        pressed_at_utc=NOW,
    )
    assert APPROVAL_TOKEN not in repr(press)


# --- ledger records --------------------------------------------------------------------


def _cycle(**overrides: Any) -> CycleRecord:
    fields: dict[str, Any] = {
        "cycle_id": CYCLE_ID,
        "session_date_et": SESSION_DATE,
        "stage": Stage.LIVE_MANUAL,
        "exec_channel": ExecChannel.MANUAL_CARD,
        "state": BotState.REVIEWING,
        "created_at_utc": NOW,
        "updated_at_utc": NOW,
    }
    fields.update(overrides)
    return CycleRecord(**fields)


def test_cycle_id_must_start_with_its_session_date() -> None:
    assert _cycle().is_open
    with pytest.raises(ValidationError):
        _cycle(session_date_et=date(2026, 12, 4))


def test_cycle_record_refuses_impossible_combinations() -> None:
    with pytest.raises(ValidationError):  # approved states carry the approval time
        _cycle(state=BotState.AWAITING_MANUAL_FILL)
    approved = _cycle(state=BotState.AWAITING_MANUAL_FILL, approved_at_utc=NOW)
    assert approved.approved_at_utc == NOW
    with pytest.raises(ValidationError):  # the API channel exists only at LIVE_API
        _cycle(exec_channel=ExecChannel.API)
    assert _cycle(stage=Stage.LIVE_API, exec_channel=ExecChannel.API).is_open


def test_approval_record_decision_fields_agree() -> None:
    fields: dict[str, Any] = {
        "cycle_id": CYCLE_ID,
        "token_hash": "a" * 64,
        "brief_hash": make_report().brief_hash(),
        "message": MessageRef(channel_id=900000000000000002, message_id=900000000000000099),
        "approve_by_utc": APPROVE_BY,
    }
    assert ApprovalRecord(**fields).decision is None
    approved = ApprovalRecord(
        **fields, decision=ApprovalDecision.APPROVED, approver_id=1, decided_at_utc=NOW
    )
    assert approved.approver_id == 1
    with pytest.raises(ValidationError):  # a decision needs its time
        ApprovalRecord(**fields, decision=ApprovalDecision.APPROVED, approver_id=1)
    with pytest.raises(ValidationError):  # a person's decision needs the person
        ApprovalRecord(**fields, decision=ApprovalDecision.ABORTED, decided_at_utc=NOW)
    with pytest.raises(ValidationError):  # nobody expires a request
        ApprovalRecord(
            **fields, decision=ApprovalDecision.EXPIRED, approver_id=1, decided_at_utc=NOW
        )


def test_stored_interrogation_knows_when_it_was_altered() -> None:
    report = make_report()
    stored = StoredInterrogation(report=report, brief_hash=report.brief_hash())
    assert stored.intact
    assert not StoredInterrogation(report=report, brief_hash="0" * 64).intact
