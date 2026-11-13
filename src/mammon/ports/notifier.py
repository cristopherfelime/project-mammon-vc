"""The notifier port: what Mammon tells the owner, and through which kind of message.

The Discord adapter (phase 4) implements it; tests use a recording fake. Workflows hand
over structured data and the adapter builds the wording and picks the channel, so card
text can be tested without Discord (plan 6.12).

FROZEN after phase 1 (AGENTS.md section 6). Propose a change to the owner before editing.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol, Self, runtime_checkable

from pydantic import Field, model_validator

from mammon.domain.contracts import (
    HARD_CYCLE_CEILING_USD,
    MAX_LEGS,
    TRADE_UNIVERSE,
    AccountReviewSnapshot,
    CardEntryMode,
    Contract,
    CycleId,
    InterrogationReport,
    OrderIntent,
    UtcDatetime,
    hash_approval_token,
    verify_plan_within_cash,
)
from mammon.ports.interactions import ButtonAction


class MessageRef(Contract):
    """Where a posted message lives, so it can be closed later."""

    channel_id: int = Field(gt=0)
    message_id: int = Field(gt=0)


class BriefCard(Contract):
    """The brief for one cycle: the account, the plan and the gate results (plan 6.12).

    A brief can only be built for an actionable report whose plan fits inside the
    snapshot's own cash. At stage SHADOW it carries no token and gets no buttons.
    """

    snapshot: AccountReviewSnapshot
    report: InterrogationReport
    shadow: bool
    # Kept out of the text form and of every dump; the adapter reads the attribute.
    approval_token: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9_-]{12,64}$", repr=False, exclude=True
    )

    @model_validator(mode="after")
    def _brief_is_consistent(self) -> Self:
        if not self.report.is_actionable:
            raise ValueError("a brief needs an actionable report")
        verify_plan_within_cash(self.snapshot, self.report)
        if self.shadow:
            if self.approval_token is not None or self.report.approval_token_hash is not None:
                raise ValueError("a shadow brief has no approval token and no buttons")
        else:
            if self.approval_token is None:
                raise ValueError("a live brief needs an approval token for its buttons")
            if self.report.approval_token_hash != hash_approval_token(self.approval_token):
                raise ValueError("the approval token does not match the hash stored in the report")
        return self


class OrderCard(Contract):
    """The card the owner places orders from (plan 6.12 and 6.13).

    It is built from stored order intents, never from loose numbers. Every intent names
    the approved brief it came from, so a card cannot show an order that was not approved
    (invariant I5), and the total cannot pass the hard ceiling (amendment A9). The card
    builder checks the total against the configured cap as well.
    """

    cycle_id: CycleId
    intents: tuple[OrderIntent, ...]
    entry_mode: CardEntryMode
    execute_by_utc: UtcDatetime
    after_api_rejection: bool = False  # true when the API channel refused these legs (6.14)

    @model_validator(mode="after")
    def _intents_are_one_approved_set(self) -> Self:
        codes = [intent.code for intent in self.intents]
        if not 1 <= len(codes) <= MAX_LEGS:
            raise ValueError(f"an order card carries 1 to {MAX_LEGS} legs, got {len(codes)}")
        if codes != [code for code in TRADE_UNIVERSE if code in codes] or len(set(codes)) != len(
            codes
        ):
            raise ValueError(f"each ETF once, in the order {TRADE_UNIVERSE}, got {codes}")
        if {intent.cycle_id for intent in self.intents} != {self.cycle_id}:
            raise ValueError("every intent on a card must belong to the card's cycle")
        if len({intent.brief_hash for intent in self.intents}) != 1:
            raise ValueError("every intent on a card must come from the same approved brief")
        if self.total_notional_usd > HARD_CYCLE_CEILING_USD:
            raise ValueError(
                f"card total {self.total_notional_usd} exceeds the hard ceiling "
                f"{HARD_CYCLE_CEILING_USD}"
            )
        return self

    @property
    def total_notional_usd(self) -> Decimal:
        return sum((intent.target_notional_usd for intent in self.intents), start=Decimal(0))

    @property
    def brief_hash(self) -> str:
        return self.intents[0].brief_hash


class NoticeKind(StrEnum):
    """What sort of message a notice is. The adapter maps each kind to a channel and a ping."""

    LOG = "LOG"  # one line in the log channel; never pings
    DIGEST = "DIGEST"  # the weekly digest in the log channel
    SUMMARY = "SUMMARY"  # what happened to a cycle: fills, fees, settlement
    WAIT = "WAIT"  # something that clears by itself; alerts channel
    HALT = "HALT"  # needs the owner; alerts channel, pings
    TOPUP = "TOPUP"  # send ringgit by FPX; alerts channel, pings


# The only buttons a notice may carry: the follow-ups to "Done" with legs missing (6.13).
NOTICE_BUTTONS: Final[frozenset[ButtonAction]] = frozenset(
    {ButtonAction.RECHECK, ButtonAction.FINISH, ButtonAction.CANCEL}
)


class Notice(Contract):
    """Any message that is not a brief or an order card. The workflow writes the lines."""

    kind: NoticeKind
    key: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,80}$")  # stable, for de-duplication
    title: str = Field(min_length=1, max_length=200)
    lines: tuple[str, ...] = ()
    cycle_id: CycleId | None = None
    buttons: tuple[ButtonAction, ...] = ()

    @model_validator(mode="after")
    def _buttons_are_follow_ups_of_a_cycle(self) -> Self:
        if not self.buttons:
            return self
        if self.cycle_id is None:
            raise ValueError("buttons need the cycle they act on")
        extra = sorted(set(self.buttons) - NOTICE_BUTTONS)
        if extra:
            raise ValueError(f"a notice cannot carry these buttons: {extra}")
        return self


class MessageStatus(StrEnum):
    """How a brief or card ended. Closing a message disables its buttons and adds a note."""

    APPROVED = "APPROVED"
    ABORTED = "ABORTED"
    EXPIRED = "EXPIRED"
    SUPERSEDED = "SUPERSEDED"  # the plan changed; a new brief replaces this one
    DONE = "DONE"
    CANCELLED = "CANCELLED"


@runtime_checkable
class NotifierPort(Protocol):
    """Every method raises NotifierUnavailable when Discord cannot be reached."""

    async def post_brief(self, card: BriefCard) -> MessageRef:
        """Post a brief. With a token it carries Approve and Abort; a shadow brief has none."""
        ...

    async def post_order_card(self, card: OrderCard) -> MessageRef:
        """Post an order card with its Done and Cancel buttons."""
        ...

    async def post_notice(self, notice: Notice) -> MessageRef:
        """Post any other message, in the channel that belongs to its kind."""
        ...

    async def close_message(self, ref: MessageRef, status: MessageStatus, note: str) -> None:
        """Disable the buttons of a brief or card and show how it ended."""
        ...
