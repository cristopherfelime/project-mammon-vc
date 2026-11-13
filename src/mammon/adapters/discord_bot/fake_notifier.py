"""A notifier that records instead of posting, for stage DEV and the tests (plan 6.2, 6.12).

It builds every message with the same card builders as the real bot, so a card the bot
would refuse is refused here too, and the recorded `text` is what the owner would read.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from mammon.adapters.discord_bot.cards import (
    CardView,
    Channel,
    brief_view,
    closing_line,
    notice_view,
    order_card_view,
)
from mammon.config.settings import Settings
from mammon.ports.errors import NotifierUnavailable
from mammon.ports.notifier import (
    BriefCard,
    MessageRef,
    MessageStatus,
    Notice,
    OrderCard,
)

FAKE_CHANNEL_IDS = {"approvals": 1, "alerts": 2, "log": 3}


@dataclass
class Posted:
    ref: MessageRef
    view: CardView
    source: BriefCard | OrderCard | Notice
    closed: str | None = None  # the closing line, once closed

    @property
    def text(self) -> str:
        return self.view.text if self.closed is None else f"{self.view.text}\n{self.closed}"


@dataclass
class RecordingNotifier:
    """`NotifierPort` that keeps every message in memory."""

    settings: Settings
    posted: list[Posted] = field(default_factory=list)
    unavailable: bool = False  # every call raises NotifierUnavailable while true

    def _post(self, view: CardView, source: BriefCard | OrderCard | Notice) -> MessageRef:
        if self.unavailable:
            raise NotifierUnavailable("Discord cannot be reached (simulated)")
        ref = MessageRef(channel_id=self.channel_id(view.channel), message_id=len(self.posted) + 1)
        self.posted.append(Posted(ref=ref, view=view, source=source))
        return ref

    def channel_id(self, channel: Channel) -> int:
        """The configured channel id, as the real bot uses, or a stand-in when unset."""
        configured = {
            Channel.APPROVALS: self.settings.discord_ch_approvals_id,
            Channel.ALERTS: self.settings.discord_ch_alerts_id,
            Channel.LOG: self.settings.discord_ch_log_id,
        }[channel]
        return configured if configured is not None else FAKE_CHANNEL_IDS[channel.value]

    async def post_brief(self, card: BriefCard) -> MessageRef:
        return self._post(brief_view(card, self.settings), card)

    async def post_order_card(self, card: OrderCard) -> MessageRef:
        return self._post(order_card_view(card, self.settings), card)

    async def post_notice(self, notice: Notice) -> MessageRef:
        return self._post(notice_view(notice), notice)

    async def close_message(self, ref: MessageRef, status: MessageStatus, note: str) -> None:
        if self.unavailable:
            raise NotifierUnavailable("Discord cannot be reached (simulated)")
        for item in self.posted:
            if item.ref == ref:
                item.closed = closing_line(status, note)
                return
        raise NotifierUnavailable("no such message")

    # --- what tests read ------------------------------------------------------------------

    def briefs(self) -> list[BriefCard]:
        return [p.source for p in self.posted if isinstance(p.source, BriefCard)]

    def order_cards(self) -> list[OrderCard]:
        return [p.source for p in self.posted if isinstance(p.source, OrderCard)]

    def notices(self) -> list[Notice]:
        return [p.source for p in self.posted if isinstance(p.source, Notice)]
