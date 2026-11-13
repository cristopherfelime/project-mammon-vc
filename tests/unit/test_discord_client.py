"""The Discord bot on fake Discord objects: no network, no token, no gateway connection."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from builders import (
    APPROVAL_TOKEN,
    APPROVER_ID,
    CYCLE_ID,
    DISCORD_VALUES,
    EXECUTE_BY,
    make_report,
    make_settings,
    make_snapshot,
    with_token,
)

from mammon.adapters.discord_bot.cards import Channel, notice_view
from mammon.adapters.discord_bot.client import (
    FAILED_REPLY,
    NOT_HERE_REPLY,
    MammonBot,
    MammonButton,
    build_commands,
    embed_for,
    view_for,
)
from mammon.adapters.discord_bot.custom_ids import CUSTOM_ID_PATTERN, custom_id, parse_custom_id
from mammon.domain.contracts import CardEntryMode, Stage, intents_from_report
from mammon.ports.errors import NotifierUnavailable
from mammon.ports.interactions import (
    ButtonAction,
    ButtonPress,
    CommandName,
    CommandRequest,
    InteractionReply,
)
from mammon.ports.notifier import (
    BriefCard,
    MessageRef,
    MessageStatus,
    Notice,
    NoticeKind,
    NotifierPort,
    OrderCard,
)

NOW = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
GUILD = DISCORD_VALUES["discord_guild_id"]
APPROVALS = DISCORD_VALUES["discord_ch_approvals_id"]
ALERTS = DISCORD_VALUES["discord_ch_alerts_id"]
LOG = DISCORD_VALUES["discord_ch_log_id"]


class Port:
    """A recording InteractionPort."""

    def __init__(self, steps: list[str], reply: InteractionReply | None = None) -> None:
        self.steps = steps
        self.reply = reply or InteractionReply(text="done")
        self.presses: list[ButtonPress] = []
        self.requests: list[CommandRequest] = []
        self.fail = False

    async def on_button(self, press: ButtonPress) -> InteractionReply:
        self.steps.append("on_button")
        self.presses.append(press)
        if self.fail:
            raise RuntimeError("boom")
        return self.reply

    async def on_command(self, request: CommandRequest) -> InteractionReply:
        self.steps.append("on_command")
        self.requests.append(request)
        return self.reply


def bot(steps: list[str], **settings: Any) -> tuple[MammonBot, Port]:
    port = Port(steps)
    return MammonBot(make_settings(Stage.LIVE_MANUAL, **settings), port, now_utc=lambda: NOW), port


def interaction(client: MammonBot, steps: list[str], **fields: Any) -> Any:
    sent: list[dict[str, Any]] = []

    async def defer(*, ephemeral: bool, thinking: bool) -> None:
        steps.append(f"defer ephemeral={ephemeral}")

    async def send(content: str, *, ephemeral: bool, view: Any = None) -> None:
        steps.append("followup")
        sent.append({"content": content, "ephemeral": ephemeral, "view": view})

    values: dict[str, Any] = {
        "client": client,
        "user": SimpleNamespace(id=APPROVER_ID),
        "guild_id": GUILD,
        "channel_id": APPROVALS,
        "message": SimpleNamespace(id=900000000000000099),
        "response": SimpleNamespace(defer=defer),
        "followup": SimpleNamespace(send=send),
        "sent": sent,
    }
    values.update(fields)
    return SimpleNamespace(**values)


# --- presses -------------------------------------------------------------------------------


async def test_a_press_is_acknowledged_first_then_handed_over() -> None:
    steps: list[str] = []
    client, port = bot(steps)
    pressed = interaction(client, steps)
    parsed = parse_custom_id(custom_id(ButtonAction.APPROVE, CYCLE_ID, APPROVAL_TOKEN))
    assert parsed is not None
    await client.handle_press(pressed, parsed)
    assert steps == ["defer ephemeral=True", "on_button", "followup"]  # check 6 first
    (press,) = port.presses
    assert (press.action, press.cycle_id, press.token) == (
        ButtonAction.APPROVE,
        CYCLE_ID,
        APPROVAL_TOKEN,
    )
    assert (press.user_id, press.guild_id, press.channel_id) == (APPROVER_ID, GUILD, APPROVALS)
    assert press.pressed_at_utc == NOW
    assert pressed.sent == [{"content": "done", "ephemeral": True, "view": None}]


async def test_a_failure_behind_the_port_answers_nothing_changed() -> None:
    steps: list[str] = []
    client, port = bot(steps)
    port.fail = True
    pressed = interaction(client, steps)
    parsed = parse_custom_id(custom_id(ButtonAction.DONE, CYCLE_ID))
    assert parsed is not None
    await client.handle_press(pressed, parsed)
    assert pressed.sent[0]["content"] == FAILED_REPLY


async def test_a_press_outside_a_channel_is_refused_without_the_port() -> None:
    steps: list[str] = []
    client, port = bot(steps)
    pressed = interaction(client, steps, channel_id=None)
    parsed = parse_custom_id(custom_id(ButtonAction.DONE, CYCLE_ID))
    assert parsed is not None
    await client.handle_press(pressed, parsed)
    assert port.presses == []
    assert pressed.sent[0]["content"] == NOT_HERE_REPLY


async def test_the_confirm_step_carries_the_same_token() -> None:
    steps: list[str] = []
    client, port = bot(steps)
    port.reply = InteractionReply(
        text="Confirm buy of $103.50 in 3 orders?", buttons=(ButtonAction.CONFIRM,)
    )
    pressed = interaction(client, steps)
    parsed = parse_custom_id(custom_id(ButtonAction.APPROVE, CYCLE_ID, APPROVAL_TOKEN))
    assert parsed is not None
    await client.handle_press(pressed, parsed)
    view = pressed.sent[0]["view"]
    assert isinstance(view, discord.ui.View)
    (item,) = view.children
    assert isinstance(item, MammonButton)
    assert item.parsed.action is ButtonAction.CONFIRM
    assert item.parsed.token == APPROVAL_TOKEN


async def test_a_command_is_acknowledged_then_handed_over() -> None:
    steps: list[str] = []
    client, port = bot(steps)
    issued = interaction(client, steps)
    await client.handle_command(issued, CommandName.CYCLE, CYCLE_ID)
    assert steps == ["defer ephemeral=True", "on_command", "followup"]
    (request,) = port.requests
    assert (request.name, request.argument, request.user_id) == (
        CommandName.CYCLE,
        CYCLE_ID,
        APPROVER_ID,
    )


def test_the_commands_of_plan_6_12() -> None:
    client, _ = bot([])
    group = build_commands(client)
    assert group.name == "mammon"
    assert sorted(command.name for command in group.commands) == sorted(
        c.value for c in CommandName
    )


# --- buttons -----------------------------------------------------------------------------------


async def test_a_button_is_rebuilt_from_its_id_after_a_restart() -> None:
    text = custom_id(ButtonAction.ABORT, CYCLE_ID, APPROVAL_TOKEN)
    match = re.fullmatch(CUSTOM_ID_PATTERN, text)
    item = SimpleNamespace(custom_id=text, label="Abort", style=discord.ButtonStyle.danger)
    rebuilt = await MammonButton.from_custom_id(None, item, match)  # type: ignore[arg-type]
    assert (rebuilt.parsed.action, rebuilt.parsed.token) == (ButtonAction.ABORT, APPROVAL_TOKEN)


async def test_an_id_that_breaks_the_token_rule_is_not_rebuilt() -> None:
    text = f"mammon:approve:{CYCLE_ID}"
    match = re.fullmatch(CUSTOM_ID_PATTERN, text)
    with pytest.raises(ValueError):
        await MammonButton.from_custom_id(None, SimpleNamespace(custom_id=text), match)  # type: ignore[arg-type]


def test_buttons_are_persistent() -> None:
    card = OrderCard(
        cycle_id=CYCLE_ID,
        intents=intents_from_report(make_report()),
        entry_mode=CardEntryMode.AMOUNT,
        execute_by_utc=EXECUTE_BY,
    )
    from mammon.adapters.discord_bot.cards import order_card_view

    holder = view_for(order_card_view(card, make_settings()))
    assert holder is not None
    assert holder.timeout is None
    assert [item.custom_id for item in holder.children] == [  # type: ignore[attr-defined]
        f"mammon:done:{CYCLE_ID}",
        f"mammon:cancel:{CYCLE_ID}",
    ]


def test_the_embed_keeps_columns_in_a_monospace_block() -> None:
    view = notice_view(Notice(kind=NoticeKind.WAIT, key="K", title="Title", lines=("a", "b")))
    embed = embed_for(view)
    assert embed.title == "[WAIT] Title"
    assert embed.description == "```\na\nb\n```"


# --- posting -------------------------------------------------------------------------------------


class FakeChannel(discord.abc.Messageable):
    def __init__(self, channel_id: int, fail: bool = False) -> None:
        self.id = channel_id
        self.fail = fail
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []

    async def send(self, **kwargs: Any) -> Any:  # type: ignore[override]
        if self.fail:
            raise discord.DiscordException("refused")
        self.sent.append(kwargs)
        return SimpleNamespace(id=777)

    async def fetch_message(self, message_id: int) -> Any:
        async def edit(**kwargs: Any) -> None:
            self.edited.append(kwargs)

        embed = discord.Embed(title="t", description="d")
        return SimpleNamespace(id=message_id, embeds=[embed], edit=edit)


def with_channels(client: MammonBot, fail: bool = False) -> dict[int, FakeChannel]:
    channels = {cid: FakeChannel(cid, fail) for cid in (APPROVALS, ALERTS, LOG)}
    client.get_channel = channels.get  # type: ignore[method-assign, assignment]
    client.is_ready = lambda: True  # type: ignore[method-assign]
    return channels


def test_it_implements_the_port() -> None:
    client, _ = bot([])
    assert isinstance(client, NotifierPort)


async def test_a_brief_goes_to_approvals_with_its_buttons() -> None:
    client, _ = bot([])
    channels = with_channels(client)
    brief = BriefCard(
        snapshot=make_snapshot(),
        report=with_token(make_report()),
        shadow=False,
        approval_token=APPROVAL_TOKEN,
    )
    ref = await client.post_brief(brief)
    assert ref == MessageRef(channel_id=APPROVALS, message_id=777)
    (sent,) = channels[APPROVALS].sent
    assert sent["content"] is None  # a brief never pings
    assert sent["view"].children[0].custom_id.startswith("mammon:approve:")
    assert sent["allowed_mentions"].everyone is False


async def test_a_halt_pings_only_the_approver_in_alerts() -> None:
    client, _ = bot([])
    channels = with_channels(client)
    await client.post_notice(Notice(kind=NoticeKind.HALT, key="K", title="Schema drift"))
    (sent,) = channels[ALERTS].sent
    assert sent["content"] == f"<@{APPROVER_ID}>"
    assert [user.id for user in sent["allowed_mentions"].users] == [APPROVER_ID]
    assert sent["allowed_mentions"].roles is False
    assert "view" not in sent


async def test_a_log_line_goes_to_log_and_pings_nobody() -> None:
    client, _ = bot([])
    channels = with_channels(client)
    await client.post_notice(Notice(kind=NoticeKind.LOG, key="DAILY", title="Daily line"))
    (sent,) = channels[LOG].sent
    assert sent["content"] is None
    assert sent["allowed_mentions"].users == []


async def test_a_discord_failure_is_notifier_unavailable() -> None:
    client, _ = bot([])
    with_channels(client, fail=True)
    with pytest.raises(NotifierUnavailable):
        await client.post_notice(Notice(kind=NoticeKind.LOG, key="DAILY", title="Daily line"))


async def test_without_channels_nothing_is_posted() -> None:
    client = MammonBot(make_settings(Stage.DEV), Port([]))
    with pytest.raises(NotifierUnavailable, match="not configured"):
        client.channel_id(Channel.APPROVALS)


async def test_the_card_builder_still_refuses_on_the_real_bot() -> None:
    client, _ = bot([], max_cycle_usd=Decimal("100.00"))
    with_channels(client)
    card = OrderCard(
        cycle_id=CYCLE_ID,
        intents=intents_from_report(make_report()),
        entry_mode=CardEntryMode.AMOUNT,
        execute_by_utc=EXECUTE_BY,
    )
    from mammon.domain.contracts import ContractViolation

    with pytest.raises(ContractViolation):
        await client.post_order_card(card)


async def test_closing_removes_the_buttons_and_says_how_it_ended() -> None:
    client, _ = bot([])
    channels = with_channels(client)
    await client.close_message(
        MessageRef(channel_id=APPROVALS, message_id=5), MessageStatus.APPROVED, "card posted"
    )
    (edit,) = channels[APPROVALS].edited
    assert edit["view"] is None
    assert edit["embeds"][0].fields[0].value == "Approved: card posted"


async def test_a_message_outside_mammon_channels_is_not_touched() -> None:
    client, _ = bot([])
    with_channels(client)
    with pytest.raises(NotifierUnavailable):
        await client.close_message(
            MessageRef(channel_id=12345, message_id=5), MessageStatus.APPROVED, "x"
        )


# --- Phase 4 review fixes --------------------------------------------------------------------


@pytest.mark.parametrize("error", [ConnectionResetError("reset"), TimeoutError(), OSError("down")])
async def test_network_errors_are_notifier_unavailable(error: Exception) -> None:
    """M3: below discord.py, a lost connection is not a DiscordException."""
    client, _ = bot([])
    channels = with_channels(client)

    async def broken(**kwargs: Any) -> Any:
        raise error

    channels[LOG].send = broken  # type: ignore[method-assign]
    with pytest.raises(NotifierUnavailable):
        await client.post_notice(Notice(kind=NoticeKind.LOG, key="DAILY", title="Daily line"))


def test_a_failure_does_not_claim_nothing_changed() -> None:
    """L1: the workflow may have recorded something before it failed."""
    assert "Nothing was changed" not in FAILED_REPLY
    assert "/mammon status" in FAILED_REPLY


async def test_confirm_follows_approve_only() -> None:
    """L6: a reply asking for Confirm after Abort gets no Confirm button."""
    steps: list[str] = []
    client, port = bot(steps)
    port.reply = InteractionReply(text="Confirm?", buttons=(ButtonAction.CONFIRM,))
    pressed = interaction(client, steps)
    parsed = parse_custom_id(custom_id(ButtonAction.ABORT, CYCLE_ID, APPROVAL_TOKEN))
    assert parsed is not None
    await client.handle_press(pressed, parsed)
    assert pressed.sent == [{"content": FAILED_REPLY, "ephemeral": True, "view": None}]


def test_a_cut_embed_says_so() -> None:
    """L10."""
    lines = tuple("x" * 90 for _ in range(60))
    embed = embed_for(notice_view(Notice(kind=NoticeKind.LOG, key="K", title="Long", lines=lines)))
    assert embed.description is not None
    assert len(embed.description) <= 4096
    assert embed.description.endswith("\n[cut]\n```")


async def test_before_login_posting_is_notifier_unavailable() -> None:
    """Phase 5 review C1: a client not connected yet must not raise odd errors."""
    client, _ = bot([])
    with pytest.raises(NotifierUnavailable, match="not connected"):
        await client.post_notice(Notice(kind=NoticeKind.LOG, key="K", title="T"))
    with pytest.raises(NotifierUnavailable, match="not connected"):
        await client.close_message(
            MessageRef(channel_id=APPROVALS, message_id=5), MessageStatus.DONE, "x"
        )


async def test_any_error_below_discord_is_notifier_unavailable() -> None:
    client, _ = bot([])
    channels = with_channels(client)

    async def odd(**kwargs: Any) -> Any:
        raise AttributeError("'_MissingSentinel' object has no attribute 'is_set'")

    channels[LOG].send = odd  # type: ignore[method-assign]
    with pytest.raises(NotifierUnavailable):
        await client.post_notice(Notice(kind=NoticeKind.LOG, key="DAILY", title="Daily line"))
