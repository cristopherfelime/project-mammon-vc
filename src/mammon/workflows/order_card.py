"""Posting the order card exactly once (plan 6.13 steps 2 and 4; Phase 5 review H1, M3).

Two facts make a card safe to post and to match against:

- the baseline: the broker's orders that existed when the cycle was approved. It is read
  and stored once, at approval, so a later post cannot swallow the owner's fills into it;
- the posting marker: written before the card is posted, with the message once Discord
  confirms it. A post whose outcome is unknown is never repeated blind: if the card may
  be on Discord already, a notice with the same legs goes out instead (once), with the
  follow-up buttons, and the fill watch carries on from the stored baseline.

That notice is held to the card's own rules (review N3): the legs are validated again as
one approved set, the total is held to the configured cap, no stage that shows no order
card shows them, and the "do not place after" time is on it. Legs that fail are not shown.
"""

from __future__ import annotations

import json
from datetime import datetime

from mammon.domain.calendar import to_malaysia, to_new_york
from mammon.domain.contracts import CardEntryMode, ContractViolation, OrderIntent, Stage
from mammon.ports.errors import NotifierUnavailable
from mammon.ports.interactions import ButtonAction
from mammon.ports.notifier import MessageRef, MessageStatus, NoticeKind, OrderCard
from mammon.ports.repo import OrderCardRecord
from mammon.workflows.context import Deps, close, log, notify

FACT_CARD: str = "card"


def _key(cycle_id: str) -> str:
    return f"{FACT_CARD}:{cycle_id}"


def card_marker(deps: Deps, cycle_id: str) -> dict[str, object] | None:
    raw = deps.repo.get_fact(_key(cycle_id))
    if not raw:
        return None
    value = json.loads(raw)
    return value if isinstance(value, dict) else None


def _save_marker(deps: Deps, cycle_id: str, marker: dict[str, object]) -> None:
    deps.repo.set_fact(_key(cycle_id), json.dumps(marker, sort_keys=True), deps.clock.now_utc())


def stored_baseline(deps: Deps, cycle_id: str) -> tuple[str, ...] | None:
    """The approval-time baseline, or None when it was never taken."""
    card = deps.repo.get_order_card(cycle_id)
    if card is not None:
        return card.baseline_order_ids
    marker = card_marker(deps, cycle_id)
    if marker is None:
        return None
    baseline = marker.get("baseline")
    return tuple(str(i) for i in baseline) if isinstance(baseline, list) else None


async def remember_baseline(deps: Deps, cycle_id: str) -> None:
    """Store the broker's current orders as the baseline, once (at approval)."""
    if card_marker(deps, cycle_id) is not None:
        return
    account = await deps.account()
    orders = await deps.call(deps.broker.orders_today, account)
    _save_marker(
        deps, cycle_id, {"baseline": [o.order_id for o in orders], "attempted": False, "ref": None}
    )


async def post_card(
    deps: Deps,
    cycle_id: str,
    legs: tuple[OrderIntent, ...],
    *,
    after_api_rejection: bool = False,
) -> None:
    """Post the card once and record it. NotifierUnavailable leaves the outcome unknown."""
    repo = deps.repo
    stored = repo.get_interrogation(cycle_id)
    if not legs or stored is None or repo.get_order_card(cycle_id) is not None:
        return
    await remember_baseline(deps, cycle_id)
    marker = card_marker(deps, cycle_id) or {}
    baseline = stored_baseline(deps, cycle_id) or ()
    ref_value = marker.get("ref")
    if isinstance(ref_value, list) and len(ref_value) == 2:
        # Posted before, but the record was not saved: save it, never post again.
        _record(
            deps, cycle_id, MessageRef(channel_id=ref_value[0], message_id=ref_value[1]), baseline
        )
        return
    if marker.get("attempted"):
        await _fallback_notice(
            deps, cycle_id, legs, baseline, stored.report.execute_by_utc, after_api_rejection
        )
        return
    card = OrderCard(
        cycle_id=cycle_id,
        intents=legs,
        entry_mode=deps.settings.card_entry_mode,
        execute_by_utc=stored.report.execute_by_utc,
        after_api_rejection=after_api_rejection,
    )
    marker["attempted"] = True
    _save_marker(deps, cycle_id, marker)
    try:
        ref = await deps.notifier.post_order_card(card)
    except NotifierUnavailable:
        log.warning("order card for %s: outcome unknown; a notice follows next tick", cycle_id)
        raise
    marker["ref"] = [ref.channel_id, ref.message_id]
    _save_marker(deps, cycle_id, marker)
    _record(deps, cycle_id, ref, baseline)
    approval = repo.get_approval(cycle_id)
    if approval is not None and not after_api_rejection:
        await close(deps, approval.message, MessageStatus.APPROVED, "order card posted")


def _record(deps: Deps, cycle_id: str, ref: MessageRef, baseline: tuple[str, ...]) -> None:
    if deps.repo.get_order_card(cycle_id) is not None:
        return
    deps.repo.save_order_card(
        OrderCardRecord(
            cycle_id=cycle_id,
            message=ref,
            baseline_order_ids=baseline,
            posted_at_utc=deps.clock.now_utc(),
        )
    )


def checked_legs(
    deps: Deps,
    cycle_id: str,
    legs: tuple[OrderIntent, ...],
    execute_by: datetime,
    after_api_rejection: bool,
) -> OrderCard:
    """The legs as a card that passed the card's own checks, or ContractViolation.

    The same rules the card builder applies before it shows anything (I1, I2, I8): each
    intent validated again field by field as a plain `OrderIntent`, the set validated as
    one `OrderCard` (one cycle, one approved brief, each ETF once, the hard ceiling), the
    total within the configured cap, and never at SHADOW.
    """
    try:
        intents = tuple(
            OrderIntent.model_validate(
                {name: getattr(leg, name) for name in OrderIntent.model_fields}
            )
            for leg in legs
        )
        card = OrderCard.model_validate(
            {
                "cycle_id": cycle_id,
                "intents": intents,
                "entry_mode": deps.settings.card_entry_mode,
                "execute_by_utc": execute_by,
                "after_api_rejection": after_api_rejection,
            }
        )
    except ValueError as error:  # pydantic's ValidationError is a ValueError
        raise ContractViolation(f"the legs are not one valid approved set: {error}") from error
    if any(type(intent) is not OrderIntent for intent in card.intents):
        raise ContractViolation("a leg is not a plain order intent")
    if card.total_notional_usd > deps.settings.max_cycle_usd:
        raise ContractViolation(
            f"the legs total ${card.total_notional_usd}, above the cycle cap "
            f"${deps.settings.max_cycle_usd}"
        )
    if deps.settings.stage is Stage.SHADOW:
        raise ContractViolation("stage SHADOW shows no orders to place")
    return card


async def _fallback_notice(
    deps: Deps,
    cycle_id: str,
    legs: tuple[OrderIntent, ...],
    baseline: tuple[str, ...],
    execute_by: datetime,
    after_api_rejection: bool,
) -> None:
    """The card may already be on Discord: send the legs once as a notice instead."""
    deadline = f"{to_malaysia(execute_by):%H:%M} MYT ({to_new_york(execute_by):%H:%M} ET)"
    try:
        card = checked_legs(deps, cycle_id, legs, execute_by, after_api_rejection)
    except ContractViolation as error:
        log.error("the legs of %s failed the card checks: %s", cycle_id, error)
        lines: tuple[str, ...] = (
            "Its legs no longer pass my checks, so I do not show them.",
            "Do not place anything for this cycle. If the card is in #approvals, ignore it.",
            f"The cycle's deadline was {deadline}.",
            "I still watch for fills. Recheck, Finish or Cancel here.",
        )
    else:
        by_amount = card.entry_mode is CardEntryMode.AMOUNT
        lines = (
            *(
                ("The broker refused these legs through the API, so they are yours to place.",)
                if card.after_api_rejection
                else ()
            ),
            "If the card is in #approvals, use it. Otherwise place these, "
            f"by {'amount' if by_amount else 'quantity'}:",
            *(
                f"{leg.code.split('.')[1]}: ${leg.target_notional_usd} (about {leg.ref_qty} shares)"
                if by_amount
                else f"{leg.code.split('.')[1]}: {leg.ref_qty} shares "
                f"(about ${leg.target_notional_usd})"
                for leg in card.intents
            ),
            f"Total ${card.total_notional_usd}. Do not place these after {deadline}.",
            "I watch the fills either way. Recheck, Finish or Cancel here.",
        )
    # Like the card: a DEV notice says so, so fake legs can never pass for live ones.
    tag = "[DEV] " if deps.settings.stage is Stage.DEV else ""
    ref = await notify(
        deps,
        NoticeKind.WAIT,
        f"CARD_UNCONFIRMED:{cycle_id}",
        f"{tag}Cycle {cycle_id}: the order card may not have been posted",
        lines,
        cycle_id=cycle_id,
        buttons=(ButtonAction.RECHECK, ButtonAction.FINISH, ButtonAction.CANCEL),
    )
    if ref is not None:
        _record(deps, cycle_id, ref, baseline)
