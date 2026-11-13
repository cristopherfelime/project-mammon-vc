"""Validate what an adapter is handed again, as the plain contract type.

Shared by the broker gateway, the fake broker and the Discord card builders. Each of
them is a last layer before something irreversible (an order, or a card the owner acts
on), so none trusts the object it receives.
"""

from __future__ import annotations

from mammon.domain.contracts import TRADE_UNIVERSE, ContractViolation, OrderIntent


def revalidated_intent(intent: OrderIntent) -> OrderIntent:
    """The intent validated again as a plain `OrderIntent` (Phase 3 review finding L2).

    Read field by field and validated by the base class, so neither `model_construct` nor a
    subclass that overrides a method can carry a forged field past the validators.
    """
    data = {name: getattr(intent, name) for name in OrderIntent.model_fields}
    leg = OrderIntent.model_validate(data)
    if (
        type(leg) is not OrderIntent
        or leg.code not in TRADE_UNIVERSE
        or leg.side != "BUY"
        or leg.order_type != "MARKET"
    ):
        raise ContractViolation("the intent is not a plain market buy of the trade universe")
    return leg
