"""`mammon discord-smoke`: prove the Discord wiring by hand (plan 8, Phase 4 exit).

It posts one test card to `#log` with two test buttons and listens for a few minutes.

- Pressed by the approver, in the server: a private "works" reply.
- Pressed by anyone else: a private refusal, and a line in `#alerts`.

It never reads the ledger or the broker, and nothing it does can buy anything. The test
buttons use their own id (`mammon-smoke:...`), which the real bot ignores.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass
from typing import Any, Final

import discord

from mammon.adapters.discord_bot.cards import CardView, Channel
from mammon.adapters.discord_bot.client import embed_for
from mammon.config.settings import Settings
from mammon.workflows.press_checks import Place, is_approver

log = logging.getLogger("mammon.discord.smoke")

SMOKE_PATTERN: Final = r"mammon-smoke:(?P<nonce>[0-9a-f]{8}):(?P<number>[12])"
SMOKE_SETTINGS: Final = (
    "DISCORD_BOT_TOKEN",
    "DISCORD_GUILD_ID",
    "DISCORD_APPROVER_USER_ID",
    "DISCORD_CH_APPROVALS_ID",
    "DISCORD_CH_ALERTS_ID",
    "DISCORD_CH_LOG_ID",
)


def missing_settings(settings: Settings) -> list[str]:
    """The Discord settings the smoke test needs and does not have, by name."""
    values = {
        "DISCORD_BOT_TOKEN": settings.discord_bot_token,
        "DISCORD_GUILD_ID": settings.discord_guild_id,
        "DISCORD_APPROVER_USER_ID": settings.discord_approver_user_id,
        "DISCORD_CH_APPROVALS_ID": settings.discord_ch_approvals_id,
        "DISCORD_CH_ALERTS_ID": settings.discord_ch_alerts_id,
        "DISCORD_CH_LOG_ID": settings.discord_ch_log_id,
    }
    return [name for name in SMOKE_SETTINGS if values[name] is None]


@dataclass(frozen=True)
class SmokeVerdict:
    reply: str
    stranger: bool  # report the press to #alerts


def smoke_verdict(
    *, user_id: int, guild_id: int | None, channel_id: int | None, settings: Settings
) -> SmokeVerdict:
    """What to answer a press on the test card (checks 1 and 2 of plan 6.12)."""
    place = Place.from_settings(settings)
    if not is_approver(user_id, place):
        return SmokeVerdict(
            "Refused: only the approver can use Mammon's buttons. The owner has been told.",
            stranger=True,
        )
    assert place is not None
    if guild_id != place.guild_id or channel_id != settings.discord_ch_log_id:
        return SmokeVerdict("Refused: this test button only works on the test card.", False)
    return SmokeVerdict("Works. You are the approver, in the right server and channel.", False)


def smoke_card(nonce: str, minutes: int) -> CardView:
    return CardView(
        title="MAMMON  Discord smoke test",
        lines=(
            "This is a test card. Nothing is bought and nothing is changed.",
            "1. Press a button from your phone: you should get a private 'Works' reply.",
            "2. Press from a second account: it should be refused, and #alerts says so.",
            f"This test ends by itself after {minutes} minute(s).",
        ),
        channel=Channel.LOG,
    )


def mask_user(user_id: int) -> str:
    return f"…{str(user_id)[-4:]}"


class SmokeButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.View]], template=SMOKE_PATTERN
):
    def __init__(self, nonce: str, number: int) -> None:
        super().__init__(
            discord.ui.Button(
                label=f"Test button {number}",
                style=discord.ButtonStyle.primary,
                custom_id=f"mammon-smoke:{nonce}:{number}",
            )
        )
        self.number = number

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction[discord.Client],
        item: discord.ui.Item[Any],
        match: Any,
        /,
    ) -> SmokeButton:
        return cls(match["nonce"], int(match["number"]))

    async def callback(self, interaction: discord.Interaction[discord.Client]) -> None:
        bot = interaction.client
        if isinstance(bot, SmokeBot):
            await bot.handle_press(interaction)


class SmokeBot(discord.Client):
    def __init__(self, settings: Settings, minutes: int) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.settings = settings
        self.minutes = minutes
        self.nonce = secrets.token_hex(4)
        self.card_posted = False
        self.reported: set[int] = set()  # each other account is reported once (review L11)

    async def setup_hook(self) -> None:
        self.add_dynamic_items(SmokeButton)

    async def _send(self, channel_id: int | None, **kwargs: Any) -> discord.Message | None:
        if channel_id is None:
            return None
        channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            return None
        return await channel.send(**kwargs)

    async def on_ready(self) -> None:
        if self.card_posted:
            return
        self.card_posted = True
        buttons = discord.ui.View(timeout=None)
        buttons.add_item(SmokeButton(self.nonce, 1))
        buttons.add_item(SmokeButton(self.nonce, 2))
        await self._send(
            self.settings.discord_ch_log_id,
            embed=embed_for(smoke_card(self.nonce, self.minutes)),
            view=buttons,
        )
        log.info("smoke card posted to #log; waiting %s minute(s)", self.minutes)

    async def handle_press(self, interaction: discord.Interaction[discord.Client]) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)  # within 3 seconds
        verdict = smoke_verdict(
            user_id=interaction.user.id,
            guild_id=interaction.guild_id,
            channel_id=interaction.channel_id,
            settings=self.settings,
        )
        await interaction.followup.send(verdict.reply, ephemeral=True)
        if verdict.stranger and interaction.user.id not in self.reported:
            self.reported.add(interaction.user.id)
            await self._send(
                self.settings.discord_ch_alerts_id,
                content=(
                    f"Smoke test: a press by another account ({mask_user(interaction.user.id)}) "
                    "was refused. Nothing was changed."
                ),
            )


async def run_smoke(settings: Settings, minutes: int) -> int:
    """Post the test card and listen for `minutes`. Returns a process exit code."""
    missing = missing_settings(settings)
    if missing:
        log.error("missing settings: %s", ", ".join(missing))
        return 2
    token = settings.discord_bot_token
    assert token is not None
    bot = SmokeBot(settings, minutes)
    try:
        await asyncio.wait_for(bot.start(token.get_secret_value()), timeout=minutes * 60)
    except TimeoutError:
        log.info("smoke test finished")
    except discord.LoginFailure:
        log.error("Discord refused the bot token (DISCORD_BOT_TOKEN)")
        return 1
    finally:
        await bot.close()
    return 0
