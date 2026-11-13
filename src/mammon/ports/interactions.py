"""The interaction port: what the owner does to Mammon through Discord.

This is the inbound side. The Discord adapter (phase 4) receives a button press or a
slash command, acknowledges it within Discord's three seconds, and calls this port. The
workflows (phase 5) implement it.

The adapter passes on who pressed and where. It does not decide whether that person may
approve. Every check of plan 6.12 (approver identity, server and channel, cycle state,
token and brief hash, deadline) happens behind this port, in one place, so it can be
tested without Discord. A refusal comes back as an ordinary reply and changes nothing.

FROZEN after phase 1 (AGENTS.md section 6). Propose a change to the owner before editing.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol, Self, runtime_checkable

from pydantic import Field, model_validator

from mammon.domain.contracts import Contract, CycleId, UtcDatetime


class ButtonAction(StrEnum):
    """Every button Mammon can show (plan 6.12 and 6.13)."""

    APPROVE = "approve"  # on a brief
    ABORT = "abort"  # on a brief
    CONFIRM = "confirm"  # the second step after Approve, API channel only
    DONE = "done"  # on an order card: "check my fills"
    CANCEL = "cancel"  # on an order card: "nothing placed"
    RECHECK = "recheck"  # after Done with legs still missing
    FINISH = "finish"  # after Done: close the cycle with what filled


class CommandName(StrEnum):
    """The `/mammon` commands (plan 6.12)."""

    STATUS = "status"
    REVIEW = "review"
    PAUSE = "pause"
    RESUME = "resume"
    CYCLE = "cycle"
    POSITIONS = "positions"
    HELP = "help"


class ButtonPress(Contract):
    """One press, as Discord reported it. Nothing here has been checked yet."""

    action: ButtonAction
    cycle_id: CycleId
    # Carried by Approve, Abort and Confirm. Kept out of the text form and of every dump.
    token: str | None = Field(default=None, repr=False, exclude=True)
    user_id: int = Field(gt=0)
    guild_id: int | None = Field(default=None, gt=0)  # None when pressed outside a server
    channel_id: int = Field(gt=0)
    message_id: int = Field(gt=0)
    pressed_at_utc: UtcDatetime


class CommandRequest(Contract):
    """One slash command, as Discord reported it. Nothing here has been checked yet."""

    name: CommandName
    argument: str | None = None  # the cycle id for `/mammon cycle`
    user_id: int = Field(gt=0)
    guild_id: int | None = Field(default=None, gt=0)
    channel_id: int = Field(gt=0)
    issued_at_utc: UtcDatetime


class InteractionReply(Contract):
    """What to tell the person who pressed or typed. Always shown to that person only."""

    text: str = Field(min_length=1, max_length=1900)  # under Discord's 2000-character limit
    # The one follow-up a reply may offer: the Confirm step after Approve (API channel).
    buttons: tuple[ButtonAction, ...] = ()

    @model_validator(mode="after")
    def _only_confirm_may_follow(self) -> Self:
        if self.buttons not in ((), (ButtonAction.CONFIRM,)):
            raise ValueError("a reply may carry the Confirm button and nothing else")
        return self


@runtime_checkable
class InteractionPort(Protocol):
    async def on_button(self, press: ButtonPress) -> InteractionReply:
        """Check the press, act on it if it is valid, and say what happened."""
        ...

    async def on_command(self, request: CommandRequest) -> InteractionReply:
        """Check the command, run it if it is allowed, and return the answer."""
        ...
