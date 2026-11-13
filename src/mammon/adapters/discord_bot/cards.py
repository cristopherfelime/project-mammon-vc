"""What the owner reads on Discord, built by pure functions (plan 6.12).

Every brief, order card and notice is first turned into a `CardView`: a title, lines of
text, the buttons and the channel. The bot turns a view into an embed; tests read its
`text`, which is everything a person can read on the message. No Discord object is
needed to build or check a card.

The builders are a last layer before the owner acts, so they trust nothing they are
handed (invariants I1, I2, I8):

- every order intent is validated again as a plain `OrderIntent`, field by field, so a
  forged side, order type or ticker fails here even on an object that skipped validation;
- the card or brief is rebuilt and validated again as a whole;
- an order card or brief whose total is above the configured cycle cap is refused, even
  though it is valid as data up to the hard ceiling.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from typing import Final

from mammon.adapters.discord_bot.custom_ids import custom_id
from mammon.adapters.revalidate import revalidated_intent
from mammon.config.settings import Settings
from mammon.domain.calendar import to_malaysia, to_new_york
from mammon.domain.contracts import (
    TARGET_WEIGHTS,
    TRADE_UNIVERSE,
    CardEntryMode,
    ContractViolation,
    ExecChannel,
    Stage,
)
from mammon.domain.money import ceil_cent
from mammon.ports.interactions import ButtonAction
from mammon.ports.notifier import BriefCard, MessageStatus, Notice, NoticeKind, OrderCard

# Execute_by is 10 minutes before the close (amendment A7), so the close is 10 after it.
CLOSE_AFTER_EXECUTE_BY: Final = timedelta(minutes=10)
_TENTH: Final = Decimal("0.1")


class Channel(StrEnum):
    """Where a card goes (plan 6.12)."""

    APPROVALS = "approvals"  # briefs and order cards
    ALERTS = "alerts"  # waits, halts, top-up requests
    LOG = "log"  # one line per cycle, the daily line, the weekly digest


class ButtonStyle(StrEnum):
    PRIMARY = "primary"
    SECONDARY = "secondary"
    SUCCESS = "success"
    DANGER = "danger"


BUTTON_LOOK: Final[dict[ButtonAction, tuple[str, ButtonStyle]]] = {
    ButtonAction.APPROVE: ("Approve", ButtonStyle.SUCCESS),
    ButtonAction.ABORT: ("Abort", ButtonStyle.DANGER),
    ButtonAction.CONFIRM: ("Confirm buy", ButtonStyle.SUCCESS),
    ButtonAction.DONE: ("Done, check my fills", ButtonStyle.PRIMARY),
    ButtonAction.CANCEL: ("Cancel, nothing placed", ButtonStyle.SECONDARY),
    ButtonAction.RECHECK: ("Recheck", ButtonStyle.PRIMARY),
    ButtonAction.FINISH: ("Finish with what filled", ButtonStyle.SECONDARY),
}

NOTICE_CHANNEL: Final[dict[NoticeKind, Channel]] = {
    NoticeKind.LOG: Channel.LOG,
    NoticeKind.DIGEST: Channel.LOG,
    NoticeKind.SUMMARY: Channel.LOG,
    NoticeKind.WAIT: Channel.ALERTS,
    NoticeKind.HALT: Channel.ALERTS,
    NoticeKind.TOPUP: Channel.ALERTS,
}
# A top-up request and any halt ping the approver; nothing else does (plan 6.16).
PINGING_KINDS: Final = frozenset({NoticeKind.HALT, NoticeKind.TOPUP})


@dataclass(frozen=True)
class ButtonSpec:
    action: ButtonAction
    label: str
    custom_id: str
    style: ButtonStyle

    def __repr__(self) -> str:  # the custom id may carry the approval token
        return f"ButtonSpec(action={self.action.value}, label={self.label!r})"


@dataclass(frozen=True)
class CardView:
    """A message as the owner reads it, before it becomes a Discord embed."""

    title: str
    lines: tuple[str, ...]
    channel: Channel
    buttons: tuple[ButtonSpec, ...] = ()
    ping: bool = False

    @property
    def text(self) -> str:
        """Everything a person can read on the message, buttons included."""
        parts = [self.title, *self.lines]
        if self.buttons:
            parts.append("  ".join(f"[{button.label}]" for button in self.buttons))
        return "\n".join(parts)


def button(action: ButtonAction, cycle_id: str, token: str | None = None) -> ButtonSpec:
    label, style = BUTTON_LOOK[action]
    return ButtonSpec(action, label, custom_id(action, cycle_id, token), style)


# --- formatting ---------------------------------------------------------------------------


def usd(amount: Decimal) -> str:
    sign = "-" if amount < 0 else ""
    return f"{sign}${abs(amount):,.2f}"


def percent(fraction: Decimal) -> str:
    return f"{(fraction * 100).quantize(_TENTH, rounding=ROUND_HALF_EVEN)}%"


def whole_percent(fraction: Decimal) -> str:
    return f"{(fraction * 100).normalize():f}%"


def ticker(code: str) -> str:
    return code.split(".", 1)[1]


def myt(moment: datetime) -> str:
    return to_malaysia(moment).strftime("%H:%M")


def et(moment: datetime) -> str:
    return to_new_york(moment).strftime("%H:%M")


# --- the checks every builder runs first ----------------------------------------------------


def checked_order_card(card: OrderCard, max_cycle_usd: Decimal) -> OrderCard:
    """The card rebuilt from validated intents and held to the configured cap (I1, I2, I8)."""
    intents = tuple(revalidated_intent(intent) for intent in card.intents)
    fresh = OrderCard.model_validate(
        {
            "cycle_id": card.cycle_id,
            "intents": intents,
            "entry_mode": card.entry_mode,
            "execute_by_utc": card.execute_by_utc,
            "after_api_rejection": card.after_api_rejection,
        }
    )
    if fresh.total_notional_usd > max_cycle_usd:
        raise ContractViolation(
            f"the card totals {usd(fresh.total_notional_usd)}, above the cycle cap "
            f"{usd(max_cycle_usd)}"
        )
    return fresh


def checked_brief(card: BriefCard, max_cycle_usd: Decimal) -> BriefCard:
    """The brief rebuilt and validated again, and held to the configured cap (I8)."""
    fresh = BriefCard.model_validate({name: getattr(card, name) for name in BriefCard.model_fields})
    for leg in fresh.report.orders:
        if leg.code not in TRADE_UNIVERSE or leg.side != "BUY" or leg.order_type != "MARKET":
            raise ContractViolation(f"a brief can only show market buys of {TRADE_UNIVERSE}")
    if fresh.report.total_notional_usd > max_cycle_usd:
        raise ContractViolation(
            f"the brief totals {usd(fresh.report.total_notional_usd)}, above the cycle cap "
            f"{usd(max_cycle_usd)}"
        )
    return fresh


def stage_tag(stage: Stage) -> str:
    """DEV cards say so in their title, so a test card can never pass for a live one."""
    return "[DEV] " if stage is Stage.DEV else ""


def check_stage_allows_brief(brief: BriefCard, stage: Stage) -> None:
    """What the stage allows a brief to show (plan 6.2; Phase 4 review finding M1).

    SHADOW: a brief without buttons only. A brief with buttons needs a stage that posts
    actionable cards, and an API brief a stage that may place orders. DEV allows every
    form, tagged [DEV], for tests and the fake notifier.
    """
    if stage is Stage.DEV:
        return
    if not brief.shadow and not stage.posts_actionable_cards:
        raise ContractViolation(f"stage {stage.value} posts briefs without buttons only")
    api = not brief.shadow and brief.report.exec_channel is ExecChannel.API
    if api and not stage.may_place_orders:
        raise ContractViolation(f"stage {stage.value} cannot offer API orders")


# --- the builders -------------------------------------------------------------------------------


def brief_view(card: BriefCard, settings: Settings) -> CardView:
    """The brief of plan 6.12: cash, plan, fees, checks, deadline, buttons."""
    brief = checked_brief(card, settings.max_cycle_usd)
    snapshot, report = brief.snapshot, brief.report
    check_stage_allows_brief(brief, settings.stage)
    if brief.shadow:
        mode = "SHADOW, nothing will be bought"
    elif report.exec_channel is ExecChannel.API:
        mode = "LIVE, API orders"
    else:
        mode = "LIVE, manual orders"
    title = f"{stage_tag(settings.stage)}MAMMON  cycle {report.cycle_id}  {mode}"

    rate = f"{snapshot.implied_usdmyr_fx:.4f}"
    if snapshot.fx_source == "BNM_FALLBACK":
        rate += " (Bank Negara rate + 0.4%)"
    lines = [
        f"Cash to deploy: {usd(report.deploy_budget_usd)}",
        f"  (USD cash {usd(snapshot.us_cash)} + RM {snapshot.my_cash:,.2f} at {rate}, "
        f"minus the {usd(snapshot.safety_buffer_usd)} buffer)",
    ]
    if report.budget_limited_by == "CYCLE_CAP":
        lines.append(
            f"  Held to the {usd(settings.max_cycle_usd)} cycle cap; the rest waits for a "
            "later cycle."
        )
    elif report.budget_limited_by == "RESERVE":
        lines.append("  Reduced to keep a reserve for fees and exchange-rate movement.")

    held = {code: snapshot.position(code).market_val_usd for code in TRADE_UNIVERSE}
    spend = {leg.code: leg.target_notional_usd for leg in report.orders}
    total_after = sum(held.values(), start=Decimal(0)) + report.total_notional_usd
    lines.append("Plan, buy only:")
    for leg in report.orders:
        now = snapshot.position(leg.code).current_weight
        after = (held[leg.code] + spend[leg.code]) / total_after
        lines.append(
            f"  {ticker(leg.code):<6} {usd(leg.target_notional_usd):>9}    now {percent(now)}  "
            f"after {percent(after)}  target {whole_percent(TARGET_WEIGHTS[leg.code])}"
        )
    passed = sum(1 for _, ok in report.gate_results if ok)
    lines += [
        f"Estimated fees: {usd(ceil_cent(report.total_est_fee_usd))}, which is "
        f"{report.friction_ratio_pct}% (limit {whole_percent(settings.max_friction)})",
        f"Checks passed: {passed} of {len(report.gate_results)}",
    ]
    close = report.execute_by_utc + CLOSE_AFTER_EXECUTE_BY
    if brief.shadow:
        lines += [
            f"The approval deadline would be {myt(report.approve_by_utc)} MYT "
            f"({et(report.approve_by_utc)} ET). Market closes {myt(close)} MYT.",
            "Shadow mode: no buttons, nothing is bought. This is what I would have proposed.",
        ]
        return CardView(title=title, lines=tuple(lines), channel=Channel.APPROVALS)

    lines.append(
        f"Approve by {myt(report.approve_by_utc)} MYT ({et(report.approve_by_utc)} ET). "
        f"Market closes {myt(close)} MYT."
    )
    if report.exec_channel is ExecChannel.API:
        lines += [
            "What happens next: after Approve I ask you to confirm, then I place "
            f"{len(report.orders)} market buy order(s) through OpenD and report the fills.",
        ]
    else:
        lines += [
            "What happens next: I show you an order card. Moomoo converts your ringgit on a",
            "later morning and I confirm when that is done.",
        ]
    token = brief.approval_token
    assert token is not None  # BriefCard requires it for a live brief
    buttons = (
        button(ButtonAction.APPROVE, report.cycle_id, token),
        button(ButtonAction.ABORT, report.cycle_id, token),
    )
    return CardView(title=title, lines=tuple(lines), channel=Channel.APPROVALS, buttons=buttons)


def order_card_view(card: OrderCard, settings: Settings) -> CardView:
    """The order card of plan 6.12: what to type in the Moomoo app, leg by leg."""
    checked = checked_order_card(card, settings.max_cycle_usd)
    if settings.stage is Stage.SHADOW:
        raise ContractViolation("stage SHADOW shows no order card: nothing is to be placed")
    by_amount = checked.entry_mode is CardEntryMode.AMOUNT
    mode = "Amount mode" if by_amount else "Quantity mode"
    lines = []
    if checked.after_api_rejection:
        lines.append("The broker refused these legs through the API, so they are yours to place.")
    lines.append(f"In the Moomoo app: Buy, Market, {mode}, regular hours.")
    for number, intent in enumerate(checked.intents, start=1):
        shares = f"{intent.ref_qty} shares"
        amount = usd(intent.target_notional_usd)
        if by_amount:
            lines.append(f"  {number}. {ticker(intent.code):<6} {amount:>9}    (about {shares})")
        else:
            lines.append(f"  {number}. {ticker(intent.code):<6} {shares:>14}    (about {amount})")
    execute_by = checked.execute_by_utc
    lines.append(
        f"Total {usd(checked.total_notional_usd)}. Do not place these after "
        f"{myt(execute_by)} MYT ({et(execute_by)} ET)."
    )
    buttons = (
        button(ButtonAction.DONE, checked.cycle_id),
        button(ButtonAction.CANCEL, checked.cycle_id),
    )
    return CardView(
        title=f"{stage_tag(settings.stage)}ORDER CARD  cycle {checked.cycle_id}",
        lines=tuple(lines),
        channel=Channel.APPROVALS,
        buttons=buttons,
    )


def notice_view(notice: Notice) -> CardView:
    """Any other message: the workflow writes the lines; the kind picks channel and ping."""
    checked = Notice.model_validate({name: getattr(notice, name) for name in Notice.model_fields})
    buttons: tuple[ButtonSpec, ...] = ()
    if checked.buttons:
        assert checked.cycle_id is not None  # Notice requires it
        if NOTICE_CHANNEL[checked.kind] is not Channel.ALERTS:
            # Follow-up buttons are only accepted in #approvals and #alerts (press checks).
            raise ContractViolation(f"a {checked.kind.value} notice cannot carry buttons")
        buttons = tuple(button(action, checked.cycle_id) for action in checked.buttons)
    return CardView(
        title=f"[{checked.kind.value}] {checked.title}",
        lines=checked.lines,
        channel=NOTICE_CHANNEL[checked.kind],
        buttons=buttons,
        ping=checked.kind in PINGING_KINDS,
    )


def closing_line(status: MessageStatus, note: str) -> str:
    """The line added to a brief or card when it ends; its buttons are removed."""
    return f"{MessageStatus(status).value.capitalize()}: {note}" if note else status.value
