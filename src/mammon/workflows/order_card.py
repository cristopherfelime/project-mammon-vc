"""Posting the order card exactly once (plan 6.13 steps 2 and 4; Phase 5 review H1, M3).

Two facts make a card safe to post and to match against:

- the baseline: the broker's orders that existed when the cycle was approved. It is read
  and stored once, at approval, so a later post cannot swallow the owner's fills into it;
- the posting marker: written before the card is posted, with the message once Discord
  confirms it. A post whose outcome is unknown is never repeated blind: if the card may
  be on Discord already, a notice with the same legs goes out instead (once), with the
  follow-up buttons, and the fill watch carries on from the stored baseline.
"""

from __future__ import annotations

import json

from mammon.domain.contracts import OrderIntent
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
        await _fallback_notice(deps, cycle_id, legs, baseline)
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


async def _fallback_notice(
    deps: Deps, cycle_id: str, legs: tuple[OrderIntent, ...], baseline: tuple[str, ...]
) -> None:
    """The card may already be on Discord: send the legs once as a notice instead."""
    lines = tuple(
        f"{leg.code.split('.')[1]}: ${leg.target_notional_usd} (about {leg.ref_qty} shares)"
        for leg in legs
    )
    ref = await notify(
        deps,
        NoticeKind.WAIT,
        f"CARD_UNCONFIRMED:{cycle_id}",
        f"Cycle {cycle_id}: the order card may not have been posted",
        (
            "If the card is in #approvals, use it. Otherwise place these, by amount:",
            *lines,
            "I watch the fills either way. Recheck, Finish or Cancel here.",
        ),
        cycle_id=cycle_id,
        buttons=(ButtonAction.RECHECK, ButtonAction.FINISH, ButtonAction.CANCEL),
    )
    if ref is not None:
        _record(deps, cycle_id, ref, baseline)
