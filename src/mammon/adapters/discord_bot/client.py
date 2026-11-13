"""The Discord bot (plan 6.12): posts cards, receives presses and commands.

It is thin on purpose. It turns a `CardView` into an embed and buttons, and a press or a
command into the port's `ButtonPress` or `CommandRequest`. It decides nothing: who may
press, and whether the press still applies, is checked behind `InteractionPort`
(`workflows/press_checks.py`). Its own duty is check 6 of plan 6.12: acknowledge within
Discord's 3 seconds, privately, before any slow work.

Safety properties of this module:

- no privileged gateway intents; slash commands are synced to the one configured server;
- messages go only to the three configured channels, and only the approver is pinged;
- every reply is private (ephemeral); a failure answers "nothing was changed";
- buttons are `DynamicItem`s keyed on their `custom_id`, so they still work after a
  restart; any other custom id is ignored.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

import aiohttp
import discord
from discord import app_commands
from pydantic import ValidationError

from mammon.adapters.discord_bot.cards import (
    ButtonStyle,
    CardView,
    Channel,
    brief_view,
    button,
    closing_line,
    notice_view,
    order_card_view,
)
from mammon.adapters.discord_bot.custom_ids import CUSTOM_ID_PATTERN, ParsedId, parse_custom_id
from mammon.config.settings import Settings
from mammon.ports.errors import NotifierUnavailable
from mammon.ports.interactions import (
    ButtonAction,
    ButtonPress,
    CommandName,
    CommandRequest,
    InteractionPort,
    InteractionReply,
)
from mammon.ports.notifier import BriefCard, MessageRef, MessageStatus, Notice, OrderCard

log = logging.getLogger("mammon.discord")

# A failure behind the port may come after something was recorded, so this reply does not
# claim that nothing changed (Phase 4 review L1).
FAILED_REPLY: Final = (
    "I could not finish this. Check /mammon status before pressing or typing again."
)
NOT_HERE_REPLY: Final = "This cannot be used here. Nothing was changed."
# What Discord cannot be reached looks like below discord.py: aiohttp and socket errors
# and timeouts are not DiscordException (Phase 4 review M3).
UNREACHABLE: Final = (discord.DiscordException, aiohttp.ClientError, OSError, TimeoutError)
EMBED_LIMIT: Final = 4096
EMBED_COLOURS: Final[dict[Channel, int]] = {
    Channel.APPROVALS: 0x2E7D32,
    Channel.ALERTS: 0xC62828,
    Channel.LOG: 0x546E7A,
}
STYLES: Final[dict[ButtonStyle, discord.ButtonStyle]] = {
    ButtonStyle.PRIMARY: discord.ButtonStyle.primary,
    ButtonStyle.SECONDARY: discord.ButtonStyle.secondary,
    ButtonStyle.SUCCESS: discord.ButtonStyle.success,
    ButtonStyle.DANGER: discord.ButtonStyle.danger,
}


def _system_now() -> datetime:
    return datetime.now(UTC)


def embed_for(view: CardView, extra_line: str | None = None) -> discord.Embed:
    """The embed of a card: the title, then the lines in a monospace block so columns align."""
    body = "\n".join(view.lines if extra_line is None else (*view.lines, extra_line))
    room = EMBED_LIMIT - len("```\n\n```")
    if len(body) > room:  # say so instead of cutting silently (review L10)
        body = body[: room - len("\n[cut]")] + "\n[cut]"
    return discord.Embed(
        title=view.title[:256],
        description=f"```\n{body}\n```",
        colour=EMBED_COLOURS[view.channel],
    )


class MammonButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.View]], template=CUSTOM_ID_PATTERN
):
    """One of Mammon's buttons, rebuilt from its custom id after any restart."""

    def __init__(
        self, parsed: ParsedId, label: str, style: discord.ButtonStyle, custom_id: str
    ) -> None:
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=custom_id))
        self.parsed = parsed

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction[discord.Client],
        item: discord.ui.Item[Any],
        match: Any,
        /,
    ) -> MammonButton:
        custom_id = getattr(item, "custom_id", None) or match.group(0)
        parsed = parse_custom_id(custom_id)
        if parsed is None:  # the template matched but the token rule did not
            raise ValueError("not a Mammon button")
        return cls(
            parsed,
            label=getattr(item, "label", None) or parsed.action.value,
            style=getattr(item, "style", None) or discord.ButtonStyle.secondary,
            custom_id=custom_id,
        )

    async def callback(self, interaction: discord.Interaction[discord.Client]) -> None:
        bot = interaction.client
        if not isinstance(bot, MammonBot):
            return
        await bot.handle_press(interaction, self.parsed)


def view_for(view: CardView) -> discord.ui.View | None:
    """The buttons of a card, persistent (no timeout)."""
    if not view.buttons:
        return None
    holder = discord.ui.View(timeout=None)
    for spec in view.buttons:
        parsed = parse_custom_id(spec.custom_id)
        assert parsed is not None  # built by custom_ids.custom_id
        holder.add_item(MammonButton(parsed, spec.label, STYLES[spec.style], spec.custom_id))
    return holder


class MammonBot(discord.Client):
    """`NotifierPort` towards Discord, and the receiver of presses and commands."""

    def __init__(
        self,
        settings: Settings,
        interactions: InteractionPort,
        *,
        now_utc: Callable[[], datetime] = _system_now,
    ) -> None:
        intents = discord.Intents.none()
        intents.guilds = True  # channels by id; not a privileged intent
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.settings = settings
        self.interactions = interactions
        self._now = now_utc
        self.tree = app_commands.CommandTree(self)
        self.tree.add_command(build_commands(self))

    # --- start-up -------------------------------------------------------------------------

    async def setup_hook(self) -> None:
        self.add_dynamic_items(MammonButton)
        guild_id = self.settings.discord_guild_id
        if guild_id is None:
            raise NotifierUnavailable("DISCORD_GUILD_ID is not set")
        guild = discord.Object(id=guild_id)
        self.tree.copy_global_to(guild=guild)
        self.tree.clear_commands(guild=None)  # commands live in the one server only
        await self.tree.sync(guild=guild)

    # --- NotifierPort -----------------------------------------------------------------------

    def channel_id(self, channel: Channel) -> int:
        ids = {
            Channel.APPROVALS: self.settings.discord_ch_approvals_id,
            Channel.ALERTS: self.settings.discord_ch_alerts_id,
            Channel.LOG: self.settings.discord_ch_log_id,
        }
        found = ids[channel]
        if found is None:
            raise NotifierUnavailable(f"the {channel.value} channel is not configured")
        return found

    async def _channel(self, channel_id: int) -> discord.abc.Messageable:
        found = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        if not isinstance(found, discord.abc.Messageable):
            raise NotifierUnavailable("a configured channel cannot hold messages")
        return found

    def _require_ready(self) -> None:
        """Before login, discord.py raises odd errors; say plainly that Discord is not there."""
        if not self.is_ready():
            raise NotifierUnavailable("the Discord client is not connected yet")

    async def send_view(self, view: CardView) -> MessageRef:
        self._require_ready()
        channel_id = self.channel_id(view.channel)
        approver = self.settings.discord_approver_user_id
        # Only the approver is ever pinged, and only for a halt or a top-up (plan 6.16).
        pinged = [discord.Object(id=approver)] if view.ping and approver is not None else []
        buttons = view_for(view)
        try:
            channel = await self._channel(channel_id)
            mentions = discord.AllowedMentions(everyone=False, roles=False, users=pinged)
            content = f"<@{approver}>" if pinged else None
            if buttons is None:
                message = await channel.send(
                    content=content, embed=embed_for(view), allowed_mentions=mentions
                )
            else:
                message = await channel.send(
                    content=content, embed=embed_for(view), view=buttons, allowed_mentions=mentions
                )
        except NotifierUnavailable:
            raise
        except Exception as error:  # the port promises NotifierUnavailable (Phase 5 review C1)
            raise NotifierUnavailable(
                f"Discord refused the message: {type(error).__name__}"
            ) from None
        return MessageRef(channel_id=channel_id, message_id=message.id)

    async def post_brief(self, card: BriefCard) -> MessageRef:
        return await self.send_view(brief_view(card, self.settings))

    async def post_order_card(self, card: OrderCard) -> MessageRef:
        return await self.send_view(order_card_view(card, self.settings))

    async def post_notice(self, notice: Notice) -> MessageRef:
        return await self.send_view(notice_view(notice))

    async def close_message(self, ref: MessageRef, status: MessageStatus, note: str) -> None:
        self._require_ready()
        if ref.channel_id not in {self.channel_id(channel) for channel in Channel}:
            raise NotifierUnavailable("that message is not in a Mammon channel")
        try:
            channel = await self._channel(ref.channel_id)
            fetch = getattr(channel, "fetch_message", None)
            if fetch is None:
                raise NotifierUnavailable("that channel cannot be edited")
            message = await fetch(ref.message_id)
            embeds = list(message.embeds)
            line = closing_line(status, note)
            if embeds:
                embeds[0] = embeds[0].copy()
                embeds[0].add_field(name="Closed", value=line[:1024], inline=False)
            await message.edit(embeds=embeds, view=None)
        except NotifierUnavailable:
            raise
        except Exception as error:
            raise NotifierUnavailable(f"Discord refused the edit: {type(error).__name__}") from None

    # --- inbound: presses and commands ------------------------------------------------------

    async def handle_press(
        self, interaction: discord.Interaction[discord.Client], parsed: ParsedId
    ) -> None:
        # Check 6 of plan 6.12: acknowledge at once, privately, then do the slow work.
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            message_id = interaction.message.id if interaction.message is not None else 0
            press = ButtonPress(
                action=parsed.action,
                cycle_id=parsed.cycle_id,
                token=parsed.token,
                user_id=interaction.user.id,
                guild_id=interaction.guild_id,
                channel_id=interaction.channel_id or 0,
                message_id=message_id,
                pressed_at_utc=self._now(),
            )
        except ValidationError:
            await interaction.followup.send(NOT_HERE_REPLY, ephemeral=True)
            return
        try:
            reply = await self.interactions.on_button(press)
        except Exception as error:  # never leave the presser without an answer
            log.error("button %s failed: %s", parsed.action.value, type(error).__name__)
            reply = InteractionReply(text=FAILED_REPLY)
        await self._answer(interaction, reply, parsed)

    async def handle_command(
        self,
        interaction: discord.Interaction[discord.Client],
        name: CommandName,
        argument: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            request = CommandRequest(
                name=name,
                argument=argument,
                user_id=interaction.user.id,
                guild_id=interaction.guild_id,
                channel_id=interaction.channel_id or 0,
                issued_at_utc=self._now(),
            )
        except ValidationError:
            await interaction.followup.send(NOT_HERE_REPLY, ephemeral=True)
            return
        try:
            reply = await self.interactions.on_command(request)
        except Exception as error:
            log.error("command %s failed: %s", name.value, type(error).__name__)
            reply = InteractionReply(text=FAILED_REPLY)
        await self._answer(interaction, reply, None)

    async def _answer(
        self,
        interaction: discord.Interaction[discord.Client],
        reply: InteractionReply,
        pressed: ParsedId | None,
    ) -> None:
        follow_up: discord.ui.View | None = None
        if reply.buttons:
            # The Confirm step after Approve (API channel), and only after Approve (review
            # L6): it carries the same token.
            if pressed is None or pressed.action is not ButtonAction.APPROVE or not pressed.token:
                reply = InteractionReply(text=FAILED_REPLY)
            else:
                follow_up = view_for(
                    CardView(
                        title="",
                        lines=(),
                        channel=Channel.APPROVALS,
                        buttons=(button(ButtonAction.CONFIRM, pressed.cycle_id, pressed.token),),
                    )
                )
        if follow_up is None:
            await interaction.followup.send(reply.text, ephemeral=True)
        else:
            await interaction.followup.send(reply.text, ephemeral=True, view=follow_up)


def build_commands(bot: MammonBot) -> app_commands.Group:
    """`/mammon status|review|pause|resume|cycle|positions|help` (plan 6.12)."""
    group = app_commands.Group(name="mammon", description="Mammon, the DCA bot", guild_only=True)

    def simple(name: CommandName, description: str) -> None:
        async def run(interaction: discord.Interaction[discord.Client]) -> None:
            await bot.handle_command(interaction, name)

        group.add_command(
            app_commands.Command(name=name.value, description=description, callback=run)
        )

    simple(CommandName.STATUS, "What Mammon is doing now")
    simple(CommandName.REVIEW, "Run a review now")
    simple(CommandName.PAUSE, "Pause: no new cycle until resumed")
    simple(CommandName.RESUME, "Resume after a pause or a halt")
    simple(CommandName.POSITIONS, "Holdings and weights")
    simple(CommandName.HELP, "What each command does")

    async def cycle(interaction: discord.Interaction[discord.Client], cycle_id: str) -> None:
        await bot.handle_command(interaction, CommandName.CYCLE, cycle_id.strip())

    group.add_command(
        app_commands.Command(
            name=CommandName.CYCLE.value, description="One cycle in detail", callback=cycle
        )
    )
    return group
