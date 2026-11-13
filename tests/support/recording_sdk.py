"""The fake SDK of `fake_moomoo`, extended for the gateway tests.

`fake_moomoo` refuses `unlock_trade` and `place_order`, because the probe must never reach
them. The gateway at LIVE_API is allowed to, so its tests need contexts that accept those
two calls and record them. Everything else is the same fake, and every other order-changing
call still raises.

Every SDK method called on any context lands in one journal, in order, so a test can
prove what reached the SDK and what did not. The trade password is never recorded.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pandas as pd  # type: ignore[import-untyped]
from fake_moomoo import (
    NA,
    ORDER_CHANGING_TRADE_CALLS,
    RET_ERROR,
    RET_OK,
    STATE_CHANGING_QUOTE_CALLS,
    FakeQuoteContext,
    FakeTradeContext,
    Scenario,
    default_scenario,
    make_fake_sdk,
    order_row,
)

# The two order-changing calls the gateway may make at LIVE_API.
GATEWAY_PRIVILEGED = ("unlock_trade", "place_order")


@dataclass
class Journal:
    calls: list[str] = field(default_factory=list)
    orders: list[dict[str, Any]] = field(default_factory=list)
    unlocks: list[dict[str, Any]] = field(default_factory=list)
    place_order_error: str | None = None  # the broker's refusal for the next order
    place_order_raises: Exception | None = None  # the call itself fails
    # The answer is an error, yet the order reached the broker (a lost reply, finding H2).
    listed_despite_error: bool = False


class RecordingQuoteContext(FakeQuoteContext):
    def __init__(self, scenario: Scenario, journal: Journal, **opened_with: Any) -> None:
        super().__init__(scenario, **opened_with)
        self.journal = journal

    def _begin(self, api: str, **kwargs: Any) -> str | None:
        self.journal.calls.append(api)
        return super()._begin(api, **kwargs)


class RecordingTradeContext(FakeTradeContext):
    def __init__(self, scenario: Scenario, journal: Journal, **opened_with: Any) -> None:
        super().__init__(scenario, **opened_with)
        self.journal = journal
        self.placed = 0

    def _begin(self, api: str, **kwargs: Any) -> str | None:
        self.journal.calls.append(api)
        return super()._begin(api, **kwargs)

    def unlock_trade(
        self, password: str | None = None, password_md5: str | None = None, is_unlock: bool = True
    ) -> tuple[int, Any]:
        # Only whether a secret was passed is kept, never the secret itself.
        self.journal.unlocks.append(
            {
                "is_unlock": is_unlock,
                "password_given": password is not None,
                "password_md5_given": password_md5 is not None,
            }
        )
        if (error := self._begin("unlock_trade", is_unlock=is_unlock)) is not None:
            return RET_ERROR, error
        return RET_OK, "success"

    def place_order(
        self,
        price: float,
        qty: float,
        code: str,
        trd_side: str,
        order_type: str = "NORMAL",
        adjust_limit: float = 0,
        trd_env: str = "REAL",
        acc_id: int = 0,
        acc_index: int = 0,
        remark: str | None = None,
        time_in_force: str = "DAY",
        fill_outside_rth: bool = False,
        aux_price: float | None = None,
        trail_type: str | None = None,
        trail_value: float | None = None,
        trail_spread: float | None = None,
        session: str = NA,
        jp_acc_type: str = "JP_GENERAL",
        position_id: int | None = None,
        expire_time: str | None = None,
        amount: float | None = None,
        pred_side: str | None = None,
    ) -> tuple[int, Any]:
        sent = {
            "price": price,
            "qty": qty,
            "code": code,
            "trd_side": trd_side,
            "order_type": order_type,
            "adjust_limit": adjust_limit,
            "trd_env": trd_env,
            "acc_id": acc_id,
            "acc_index": acc_index,
            "remark": remark,
            "time_in_force": time_in_force,
            "fill_outside_rth": fill_outside_rth,
            "aux_price": aux_price,
            "trail_type": trail_type,
            "trail_value": trail_value,
            "trail_spread": trail_spread,
            "session": session,
            "jp_acc_type": jp_acc_type,
            "position_id": position_id,
            "expire_time": expire_time,
            "amount": amount,
            "pred_side": pred_side,
        }
        self.journal.orders.append(sent)
        error = self._begin("place_order", code=code, qty=qty)
        if self.journal.place_order_raises is not None:
            raise self.journal.place_order_raises
        error = error or self.journal.place_order_error
        order_id = f"FA90000000000{len(self.journal.orders):05d}"
        if error is None or self.journal.listed_despite_error:
            # A real broker lists the order from now on; the gateway reads that list.
            listed = order_row(order_id, code, "SUBMITTED", qty, 0.0, price, "2026-11-13 10:00:01")
            listed["remark"] = remark or ""
            self.scenario.today_orders.append(listed)
        if error is not None:
            return RET_ERROR, error
        self.placed += 1
        return RET_OK, pd.DataFrame([{"order_id": order_id, "code": code}])


def _journaled_forbidden(name: str) -> Any:
    def method(self: Any, *args: Any, **kwargs: Any) -> None:
        self.journal.calls.append(name)
        self.forbidden_calls.append(name)
        raise AssertionError(f"{name} must never be called")

    method.__name__ = name
    return method


for _name in ORDER_CHANGING_TRADE_CALLS:
    if _name not in GATEWAY_PRIVILEGED:
        setattr(RecordingTradeContext, _name, _journaled_forbidden(_name))
for _name in STATE_CHANGING_QUOTE_CALLS:
    setattr(RecordingQuoteContext, _name, _journaled_forbidden(_name))


def make_recording_sdk(
    scenario: Scenario | None = None, journal: Journal | None = None
) -> SimpleNamespace:
    """The fake SDK with recording contexts and the order constants the gateway uses."""
    chosen = scenario or default_scenario()
    book = journal or Journal()
    sdk = make_fake_sdk(chosen)

    def open_quote(host: str = "127.0.0.1", port: int = 11111, **kwargs: Any) -> Any:
        context = RecordingQuoteContext(chosen, book, host=host, port=port, **kwargs)
        sdk.contexts.append(context)
        return context

    def open_trade(
        filter_trdmarket: str = "HK", host: str = "127.0.0.1", port: int = 11111, **kwargs: Any
    ) -> Any:
        context = RecordingTradeContext(
            chosen, book, host=host, port=port, filter_trdmarket=filter_trdmarket, **kwargs
        )
        sdk.contexts.append(context)
        return context

    sdk.OpenQuoteContext = open_quote
    sdk.OpenSecTradeContext = open_trade
    sdk.TrdSide = SimpleNamespace(BUY="BUY")
    sdk.TimeInForce = SimpleNamespace(DAY="DAY")
    sdk.journal = book
    return sdk
