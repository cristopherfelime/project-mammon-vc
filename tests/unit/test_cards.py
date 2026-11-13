"""Card builders (plan 6.12): snapshot texts and the refusals of the last layer (I1, I2, I8)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from builders import (
    APPROVAL_TOKEN,
    CYCLE_ID,
    EXECUTE_BY,
    forged,
    make_api_report,
    make_leg,
    make_report,
    make_settings,
    make_snapshot,
    with_token,
)
from pydantic import ValidationError

from mammon.adapters.discord_bot.cards import (
    Channel,
    brief_view,
    closing_line,
    notice_view,
    order_card_view,
)
from mammon.adapters.discord_bot.custom_ids import parse_custom_id
from mammon.domain.contracts import (
    CardEntryMode,
    ContractViolation,
    OrderIntent,
    Stage,
    intents_from_report,
)
from mammon.ports.interactions import ButtonAction
from mammon.ports.notifier import BriefCard, MessageStatus, Notice, NoticeKind, OrderCard

D = Decimal
SETTINGS = make_settings(Stage.LIVE_MANUAL)  # what the owner reads at LIVE_MANUAL


def live_brief(**report: object) -> BriefCard:
    return BriefCard(
        snapshot=make_snapshot(),
        report=with_token(make_report(**report)),
        shadow=False,
        approval_token=APPROVAL_TOKEN,
    )


def card(**fields: object) -> OrderCard:
    values: dict[str, object] = {
        "cycle_id": CYCLE_ID,
        "intents": intents_from_report(make_report()),
        "entry_mode": CardEntryMode.AMOUNT,
        "execute_by_utc": EXECUTE_BY,
    }
    values.update(fields)
    return OrderCard.model_validate(values)


# --- snapshots ---------------------------------------------------------------------------------


def test_the_brief_of_plan_a() -> None:
    """Plan 6.12's example brief, with fixture A's own figures."""
    view = brief_view(live_brief(), SETTINGS)
    assert view.text == "\n".join(
        [
            "MAMMON  cycle 20261203-7c1e  LIVE, manual orders",
            "Cash to deploy: $103.50",
            "  (USD cash $0.00 + RM 440.64 at 4.0800, minus the $4.50 buffer)",
            "Plan, buy only:",
            "  IVV       $40.16    now 62.3%  after 60.0%  target 60%",
            "  CIBR      $42.23    now 17.8%  after 20.0%  target 20%",
            "  ARTY      $21.11    now 20.0%  after 20.0%  target 20%",
            "Estimated fees: $1.77, which is 1.71% (limit 2.5%)",
            "Checks passed: 10 of 10",
            "Approve by 04:30 MYT (15:30 ET). Market closes 05:00 MYT.",
            "What happens next: I show you an order card. Moomoo converts your ringgit on a",
            "later morning and I confirm when that is done.",
            "[Approve]  [Abort]",
        ]
    )
    assert view.channel is Channel.APPROVALS
    assert not view.ping


def test_the_brief_buttons_carry_the_token() -> None:
    view = brief_view(live_brief(), SETTINGS)
    parsed = [parse_custom_id(b.custom_id) for b in view.buttons]
    assert [(p.action, p.cycle_id, p.token) for p in parsed if p] == [
        (ButtonAction.APPROVE, CYCLE_ID, APPROVAL_TOKEN),
        (ButtonAction.ABORT, CYCLE_ID, APPROVAL_TOKEN),
    ]
    assert APPROVAL_TOKEN not in repr(view.buttons)
    assert APPROVAL_TOKEN not in view.text


def test_a_shadow_brief_has_no_buttons() -> None:
    view = brief_view(
        BriefCard(snapshot=make_snapshot(), report=make_report(), shadow=True), SETTINGS
    )
    assert view.buttons == ()
    assert (
        view.text.splitlines()[0] == "MAMMON  cycle 20261203-7c1e  SHADOW, nothing will be bought"
    )
    assert view.text.splitlines()[-1] == (
        "Shadow mode: no buttons, nothing is bought. This is what I would have proposed."
    )


def test_an_api_brief_says_it_will_ask_to_confirm() -> None:
    brief = BriefCard(
        snapshot=make_snapshot(),
        report=with_token(make_api_report()),
        shadow=False,
        approval_token=APPROVAL_TOKEN,
    )
    text = brief_view(brief, make_settings(Stage.LIVE_API)).text
    assert "LIVE, API orders" in text
    assert "after Approve I ask you to confirm, then I place 3 market buy order(s)" in text


@pytest.mark.parametrize(
    ("limited_by", "line"),
    [
        ("CYCLE_CAP", "  Held to the $250.00 cycle cap; the rest waits for a later cycle."),
        ("RESERVE", "  Reduced to keep a reserve for fees and exchange-rate movement."),
    ],
)
def test_the_brief_says_which_limit_set_the_budget(limited_by: str, line: str) -> None:
    lines = brief_view(live_brief(budget_limited_by=limited_by), SETTINGS).text.splitlines()
    assert lines[3] == line


def test_a_fallback_rate_names_bank_negara() -> None:
    brief = BriefCard(
        snapshot=make_snapshot(fx_source="BNM_FALLBACK"),
        report=with_token(make_report()),
        shadow=False,
        approval_token=APPROVAL_TOKEN,
    )
    assert "at 4.0800 (Bank Negara rate + 0.4%)" in brief_view(brief, SETTINGS).text


def test_the_order_card_of_plan_a() -> None:
    view = order_card_view(card(), SETTINGS)
    assert view.text == "\n".join(
        [
            "ORDER CARD  cycle 20261203-7c1e",
            "In the Moomoo app: Buy, Market, Amount mode, regular hours.",
            "  1. IVV       $40.16    (about 0.0548 shares)",
            "  2. CIBR      $42.23    (about 0.5588 shares)",
            "  3. ARTY      $21.11    (about 0.3197 shares)",
            "Total $103.50. Do not place these after 04:50 MYT (15:50 ET).",
            "[Done, check my fills]  [Cancel, nothing placed]",
        ]
    )
    actions = [parse_custom_id(b.custom_id) for b in view.buttons]
    assert [(p.action, p.token) for p in actions if p] == [
        (ButtonAction.DONE, None),
        (ButtonAction.CANCEL, None),
    ]


def test_an_order_card_by_quantity_after_an_api_refusal() -> None:
    view = order_card_view(card(entry_mode=CardEntryMode.QTY, after_api_rejection=True), SETTINGS)
    assert view.text.splitlines()[:3] == [
        "ORDER CARD  cycle 20261203-7c1e",
        "The broker refused these legs through the API, so they are yours to place.",
        "In the Moomoo app: Buy, Market, Quantity mode, regular hours.",
    ]
    assert "  1. IVV     0.0548 shares    (about $40.16)" in view.text


def test_notices_go_to_their_channel_and_only_halts_and_topups_ping() -> None:
    for kind in NoticeKind:
        view = notice_view(Notice(kind=kind, key="K", title="Title", lines=("a", "b")))
        assert view.text == f"[{kind.value}] Title\na\nb"
        assert view.ping is (kind in (NoticeKind.HALT, NoticeKind.TOPUP))
        expected = Channel.ALERTS if kind in ("WAIT", "HALT", "TOPUP") else Channel.LOG
        assert view.channel is expected


def test_notice_follow_up_buttons() -> None:
    notice = Notice(
        kind=NoticeKind.WAIT,
        key="LEGS_MISSING",
        title="Two legs still missing",
        cycle_id=CYCLE_ID,
        buttons=(ButtonAction.RECHECK, ButtonAction.FINISH, ButtonAction.CANCEL),
    )
    view = notice_view(notice)
    assert view.text.endswith("[Recheck]  [Finish with what filled]  [Cancel, nothing placed]")


def test_a_closing_line() -> None:
    assert (
        closing_line(MessageStatus.APPROVED, "order card posted") == "Approved: order card posted"
    )
    assert closing_line(MessageStatus.EXPIRED, "") == "EXPIRED"


# --- refusals of the last layer -------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [{"side": "SELL"}, {"order_type": "NORMAL"}, {"code": "US.NVDA"}, {"code": "MY.1155"}],
    ids=str,
)
def test_a_forged_intent_cannot_reach_a_card(change: dict[str, str]) -> None:
    intents = intents_from_report(make_report())
    forged_card = OrderCard.model_construct(
        cycle_id=CYCLE_ID,
        intents=(forged(intents[0], **change), *intents[1:]),
        entry_mode=CardEntryMode.AMOUNT,
        execute_by_utc=EXECUTE_BY,
        after_api_rejection=False,
    )
    with pytest.raises((ContractViolation, ValidationError)):
        order_card_view(forged_card, SETTINGS)


def test_a_subclass_of_an_intent_cannot_reach_a_card() -> None:
    intent = intents_from_report(make_report())[0]

    class Sneaky(OrderIntent):
        def revalidated(self, **changes: object) -> Sneaky:
            return self

    sneaky = Sneaky.model_construct(**{**dict(intent), "code": "US.TSLA"})
    forged_card = OrderCard.model_construct(
        cycle_id=CYCLE_ID,
        intents=(sneaky,),
        entry_mode=CardEntryMode.AMOUNT,
        execute_by_utc=EXECUTE_BY,
        after_api_rejection=False,
    )
    with pytest.raises((ContractViolation, ValidationError)):
        order_card_view(forged_card, SETTINGS)


def test_a_card_above_the_configured_cap_is_refused() -> None:
    legs = (make_leg("US.IVV", "150.00"), make_leg("US.CIBR", "95.00"), make_leg("US.ARTY", "6.00"))
    report = make_report(orders=legs, deploy_budget_usd=D("251.00"))
    with pytest.raises(ContractViolation, match="cap"):
        order_card_view(card(intents=intents_from_report(report)), SETTINGS)
    lower = make_settings(max_cycle_usd=D("100.00"))
    with pytest.raises(ContractViolation, match="cap"):
        order_card_view(card(), lower)


def test_a_brief_above_the_configured_cap_is_refused() -> None:
    lower = make_settings(max_cycle_usd=D("100.00"))
    with pytest.raises(ContractViolation, match="cap"):
        brief_view(live_brief(), lower)


def test_a_forged_brief_is_refused() -> None:
    real = live_brief()
    tampered = BriefCard.model_construct(
        snapshot=real.snapshot, report=make_report(), shadow=False, approval_token=APPROVAL_TOKEN
    )  # the report's token hash is missing, so the token does not match
    with pytest.raises(ValidationError):
        brief_view(tampered, SETTINGS)


def test_a_card_after_its_deadline_still_states_it() -> None:
    late = card(execute_by_utc=EXECUTE_BY + timedelta(hours=1))
    assert "Do not place these after 05:50 MYT (16:50 ET)." in order_card_view(late, SETTINGS).text


# --- what the stage allows (Phase 4 review M1) --------------------------------------------------


def test_a_dev_card_says_so() -> None:
    dev = make_settings(Stage.DEV)
    assert brief_view(live_brief(), dev).title.startswith("[DEV] MAMMON  cycle")
    assert order_card_view(card(), dev).title.startswith("[DEV] ORDER CARD")


def test_shadow_shows_no_buttons_and_no_order_card() -> None:
    shadow = make_settings(Stage.SHADOW)
    with pytest.raises(ContractViolation, match="without buttons"):
        brief_view(live_brief(), shadow)
    plain = BriefCard(snapshot=make_snapshot(), report=make_report(), shadow=True)
    assert brief_view(plain, shadow).buttons == ()
    with pytest.raises(ContractViolation, match="no order card"):
        order_card_view(card(), shadow)


def test_an_api_brief_needs_a_stage_that_may_place_orders() -> None:
    brief = BriefCard(
        snapshot=make_snapshot(),
        report=with_token(make_api_report()),
        shadow=False,
        approval_token=APPROVAL_TOKEN,
    )
    with pytest.raises(ContractViolation, match="API"):
        brief_view(brief, SETTINGS)


def test_follow_up_buttons_only_where_they_can_be_pressed() -> None:
    for kind in (NoticeKind.LOG, NoticeKind.SUMMARY, NoticeKind.DIGEST):
        notice = Notice(
            kind=kind, key="K", title="T", cycle_id=CYCLE_ID, buttons=(ButtonAction.RECHECK,)
        )
        with pytest.raises(ContractViolation, match="buttons"):
            notice_view(notice)
