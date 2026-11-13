"""The recording notifier builds every message with the real card builders."""

from __future__ import annotations

from decimal import Decimal

import pytest
from builders import (
    APPROVAL_TOKEN,
    CYCLE_ID,
    EXECUTE_BY,
    make_report,
    make_settings,
    make_snapshot,
    with_token,
)

from mammon.adapters.discord_bot.fake_notifier import RecordingNotifier
from mammon.domain.contracts import CardEntryMode, ContractViolation, intents_from_report
from mammon.ports.errors import NotifierUnavailable
from mammon.ports.notifier import (
    BriefCard,
    MessageStatus,
    Notice,
    NoticeKind,
    NotifierPort,
    OrderCard,
)


def test_it_implements_the_port() -> None:
    assert isinstance(RecordingNotifier(make_settings()), NotifierPort)


async def test_it_records_what_the_owner_would_read() -> None:
    notifier = RecordingNotifier(make_settings())
    brief = BriefCard(
        snapshot=make_snapshot(),
        report=with_token(make_report()),
        shadow=False,
        approval_token=APPROVAL_TOKEN,
    )
    first = await notifier.post_brief(brief)
    card = OrderCard(
        cycle_id=CYCLE_ID,
        intents=intents_from_report(make_report()),
        entry_mode=CardEntryMode.AMOUNT,
        execute_by_utc=EXECUTE_BY,
    )
    second = await notifier.post_order_card(card)
    third = await notifier.post_notice(Notice(kind=NoticeKind.LOG, key="DAILY", title="Daily line"))
    assert [ref.message_id for ref in (first, second, third)] == [1, 2, 3]
    assert notifier.briefs() == [brief]
    assert notifier.order_cards() == [card]
    assert [n.key for n in notifier.notices()] == ["DAILY"]
    await notifier.close_message(first, MessageStatus.APPROVED, "order card posted")
    assert notifier.posted[0].text.endswith("[Approve]  [Abort]\nApproved: order card posted")


async def test_it_refuses_what_the_bot_would_refuse() -> None:
    notifier = RecordingNotifier(make_settings(max_cycle_usd=Decimal("100.00")))
    card = OrderCard(
        cycle_id=CYCLE_ID,
        intents=intents_from_report(make_report()),
        entry_mode=CardEntryMode.AMOUNT,
        execute_by_utc=EXECUTE_BY,
    )
    with pytest.raises(ContractViolation):
        await notifier.post_order_card(card)
    assert notifier.posted == []


async def test_an_unreachable_discord_is_simulated() -> None:
    notifier = RecordingNotifier(make_settings(), unavailable=True)
    with pytest.raises(NotifierUnavailable):
        await notifier.post_notice(Notice(kind=NoticeKind.HALT, key="K", title="T"))


async def test_it_uses_the_configured_channel_ids() -> None:
    """Phase 4 review L12: the press checks compare channel ids, so they must agree."""
    from builders import DISCORD_VALUES

    from mammon.domain.contracts import Stage

    notifier = RecordingNotifier(make_settings(Stage.LIVE_MANUAL))
    ref = await notifier.post_notice(Notice(kind=NoticeKind.HALT, key="K", title="T"))
    assert ref.channel_id == DISCORD_VALUES["discord_ch_alerts_id"]
