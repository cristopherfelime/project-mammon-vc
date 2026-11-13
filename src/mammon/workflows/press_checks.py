"""The checks on every button press (plan 6.12), in one place, before anything happens.

The interaction port (frozen) says the Discord adapter does not decide who may press:
it acknowledges within Discord's 3 seconds (check 6) and hands the press over. Checks 1
to 5 run here, in order. Any failure is a private reply that changes nothing.

1. The presser is the approver. A press by anyone else is also reported to `#alerts`.
2. Server and channel are the configured ones.
3. The cycle exists and is in the state the button belongs to, and the button sits on the
   message the ledger recorded for it (an old brief's or card's button is refused).
4. Approve, Abort and Confirm: the token's hash matches the stored one, the approval is
   still undecided, and the stored brief hash still matches the stored report.
5. Approve, Abort and Confirm before `approve_by`; Done and Recheck before `execute_by`
   (strictly).

Also refused: any press on a SHADOW cycle (it never had buttons), any press while the bot
runs at another stage than the cycle's, and Confirm unless the cycle uses the API channel
at a stage that may place orders. `check_command` applies
checks 1 and 2 to the `/mammon` commands.

The function only reads the ledger. It never decides, transitions or sends anything.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol

from mammon.config.settings import Settings
from mammon.domain.contracts import BotState, ExecChannel, Stage, hash_approval_token
from mammon.ports.interactions import (
    ButtonAction,
    ButtonPress,
    CommandRequest,
    InteractionReply,
)
from mammon.ports.notifier import NOTICE_BUTTONS
from mammon.ports.repo import (
    ApprovalRecord,
    CycleRecord,
    OrderCardRecord,
    StoredInterrogation,
)

# The state each button belongs to (plan 6.12 table, plus the follow-ups of 6.13).
BUTTON_STATE: Final[Mapping[ButtonAction, BotState]] = {
    ButtonAction.APPROVE: BotState.AWAITING_APPROVAL,
    ButtonAction.ABORT: BotState.AWAITING_APPROVAL,
    ButtonAction.CONFIRM: BotState.AWAITING_APPROVAL,
    ButtonAction.DONE: BotState.AWAITING_MANUAL_FILL,
    ButtonAction.CANCEL: BotState.AWAITING_MANUAL_FILL,
    ButtonAction.RECHECK: BotState.AWAITING_MANUAL_FILL,
    ButtonAction.FINISH: BotState.AWAITING_MANUAL_FILL,
}
TOKEN_BUTTONS: Final = frozenset({ButtonAction.APPROVE, ButtonAction.ABORT, ButtonAction.CONFIRM})


class PressLedger(Protocol):
    """The ledger reads the checks need. `RepoPort` provides all four."""

    def get_cycle(self, cycle_id: str) -> CycleRecord | None: ...

    def get_approval(self, cycle_id: str) -> ApprovalRecord | None: ...

    def get_interrogation(self, cycle_id: str) -> StoredInterrogation | None: ...

    def get_order_card(self, cycle_id: str) -> OrderCardRecord | None: ...


@dataclass(frozen=True)
class Place:
    """Who may press and where, from the settings."""

    approver_id: int
    guild_id: int
    approvals_channel_id: int
    alerts_channel_id: int
    stage: Stage = Stage.DEV  # the stage the bot runs at now, not the cycle's

    @classmethod
    def from_settings(cls, settings: Settings) -> Place | None:
        """None while Discord is not configured: then every press is refused."""
        values = (
            settings.discord_approver_user_id,
            settings.discord_guild_id,
            settings.discord_ch_approvals_id,
            settings.discord_ch_alerts_id,
        )
        if any(value is None for value in values):
            return None
        approver, guild, approvals, alerts = values
        assert approver and guild and approvals and alerts  # narrowed above
        return cls(approver, guild, approvals, alerts, settings.stage)

    def channels_for(self, action: ButtonAction) -> frozenset[int]:
        """Briefs and cards live in #approvals; the follow-up notices may sit in #alerts."""
        if action in NOTICE_BUTTONS:
            return frozenset({self.approvals_channel_id, self.alerts_channel_id})
        return frozenset({self.approvals_channel_id})


@dataclass(frozen=True)
class Refusal:
    """A press that must change nothing. `report_to_owner` means: tell #alerts as well."""

    code: str
    reply: InteractionReply
    report_to_owner: bool = False


def _refuse(code: str, text: str, *, report: bool = False) -> Refusal:
    return Refusal(code=code, reply=InteractionReply(text=text), report_to_owner=report)


def is_approver(user_id: int, place: Place | None) -> bool:
    return place is not None and user_id == place.approver_id


def check_press(
    press: ButtonPress, *, place: Place | None, ledger: PressLedger, now_utc: datetime
) -> Refusal | None:
    """None when the press may be acted on; otherwise why not, as a private reply."""
    # 1. Who.
    if not is_approver(press.user_id, place):
        return _refuse(
            "NOT_APPROVER",
            "Only the approver can use Mammon's buttons. Nothing was changed.",
            report=place is not None,
        )
    assert place is not None
    # 2. Where.
    if press.guild_id != place.guild_id or press.channel_id not in place.channels_for(press.action):
        return _refuse(
            "WRONG_PLACE", "This button only works in Mammon's own channels. Nothing was changed."
        )
    # 3. Which cycle, in which state, on which message.
    cycle = ledger.get_cycle(press.cycle_id)
    if cycle is None:
        return _refuse("UNKNOWN_CYCLE", "I do not know this cycle. Nothing was changed.")
    if not cycle.stage.posts_actionable_cards and cycle.stage is not Stage.DEV:
        # A SHADOW cycle never had buttons (plan 6.2; Phase 4 review M2).
        return _refuse("NO_BUTTONS", "This cycle has no buttons. Nothing was changed.")
    if press.action is ButtonAction.CONFIRM and not (
        cycle.exec_channel is ExecChannel.API and cycle.stage.may_place_orders
    ):
        # Confirm is the API channel's second step only (plan 6.12; review M2).
        return _refuse("NO_CONFIRM_STEP", "This cycle has no confirm step. Nothing was changed.")
    wanted = BUTTON_STATE[press.action]
    if cycle.state is not wanted:
        return _refuse(
            "STALE_BUTTON",
            f"This button is no longer current: the cycle is {cycle.state.value}. "
            "Nothing was changed.",
        )
    if press.action in (ButtonAction.APPROVE, ButtonAction.ABORT):
        approval = ledger.get_approval(press.cycle_id)
        if approval is None or approval.message.message_id != press.message_id:
            return _refuse(
                "STALE_BUTTON", "This brief is not the current one. Nothing was changed."
            )
    if press.action is ButtonAction.DONE:
        card = ledger.get_order_card(press.cycle_id)
        if card is None or card.message.message_id != press.message_id:
            return _refuse(
                "STALE_BUTTON", "This order card is not the current one. Nothing was changed."
            )
    # The stage now (Phase 4 review N1, Phase 5 review): a cycle is worked only at the stage
    # it was created at. Lowered, a brief is not approved; changed either way, a fill is not
    # judged with another stage's broker (DEV's is simulated).
    if place.stage is not cycle.stage:
        return _refuse(
            "STAGE_CHANGED",
            f"The bot now runs at {place.stage.value}; this cycle belongs to "
            f"{cycle.stage.value}. Nothing was changed.",
        )
    # 4. Token and brief.
    if press.action in TOKEN_BUTTONS:
        refusal = _check_token(press, ledger)
        if refusal is not None:
            return refusal
    # 5. Deadline: strictly before it (plan 6.12 says "before"; review L3).
    if press.action in TOKEN_BUTTONS:
        approval = ledger.get_approval(press.cycle_id)
        stored = ledger.get_interrogation(press.cycle_id)
        assert approval is not None and stored is not None  # checked in step 4
        # The earlier of the two, in case they ever disagree (review L4).
        deadline = min(approval.approve_by_utc, stored.report.approve_by_utc)
        if now_utc >= deadline:
            return _refuse(
                "PAST_DEADLINE", "The approval deadline has passed. Nothing was changed."
            )
    if press.action in (ButtonAction.DONE, ButtonAction.RECHECK):
        stored = ledger.get_interrogation(press.cycle_id)
        if stored is None:
            return _refuse("NO_REPORT", "I have no plan for this cycle. Nothing was changed.")
        if now_utc >= stored.report.execute_by_utc:
            return _refuse(
                "PAST_DEADLINE",
                "The time to place these orders has passed; I keep watching for fills. "
                "Nothing was changed.",
            )
    return None


def _check_token(press: ButtonPress, ledger: PressLedger) -> Refusal | None:
    approval = ledger.get_approval(press.cycle_id)
    stored = ledger.get_interrogation(press.cycle_id)
    if approval is None or stored is None or press.token is None:
        return _refuse(
            "NO_APPROVAL", "There is no approval request for this button. Nothing was changed."
        )
    presented = hash_approval_token(press.token)
    if not hmac.compare_digest(presented, approval.token_hash):
        return _refuse(
            "TOKEN_MISMATCH",
            "This button does not belong to the current brief. Nothing was changed.",
            report=True,
        )
    if approval.decision is not None:
        return _refuse(
            "ALREADY_DECIDED",
            f"This brief was already {approval.decision.value.lower()}. Nothing was changed.",
        )
    if (
        not stored.intact
        or approval.brief_hash != stored.brief_hash
        or stored.report.approval_token_hash != approval.token_hash
    ):
        # The stored brief no longer matches what was shown: never act on it.
        return _refuse(
            "BRIEF_CHANGED",
            "The stored brief no longer matches the one you saw. Nothing was changed.",
            report=True,
        )
    return None


def check_command(request: CommandRequest, *, place: Place | None) -> Refusal | None:
    """`/mammon` commands are the approver's only, in the configured server (plan 6.12).

    Checks 1 and 2 of the press checks, for commands: the presser is the approver and the
    command came from the Mammon server. `resume` and `review` act on the cycle, so a
    workflow must not run any command this refuses.
    """
    if not is_approver(request.user_id, place):
        return _refuse(
            "NOT_APPROVER",
            "Only the approver can use Mammon's commands. Nothing was changed.",
            report=place is not None,
        )
    assert place is not None
    if request.guild_id != place.guild_id:
        return _refuse(
            "WRONG_PLACE", "Mammon's commands only work in its own server. Nothing was changed."
        )
    return None
