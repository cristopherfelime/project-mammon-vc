"""I1. No code path builds a trade side other than buy.

Plan section 7; spec invariant 1. One test scans the source, others exercise the types,
the port and (from phase 3) the gateway.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from builders import CYCLE_ID, EXECUTE_BY, api_intents, forged, make_leg, make_report
from fake_moomoo import ORDER_CHANGING_TRADE_CALLS
from harness import CardHarness, GatewayHarness
from pydantic import ValidationError

from mammon.domain.contracts import CardEntryMode, ContractViolation, Stage, intents_from_report
from mammon.ports.broker import BROKER_PRIVILEGED_METHODS, BROKER_READ_METHODS
from mammon.ports.notifier import OrderCard

SRC = Path(__file__).resolve().parents[2] / "src" / "mammon"
GATEWAY = SRC / "adapters" / "opend_gateway.py"

# The broker's words for every side that is not a plain buy.
FORBIDDEN_SIDES = {"SELL", "SELL_SHORT", "BUY_BACK"}
# SDK calls that create or change orders or unlock trading. Only the gateway may name them.
ORDER_CHANGING_CALLS = set(ORDER_CHANGING_TRADE_CALLS)
# The gateway may use exactly these two of them, and no other.
GATEWAY_MAY_CALL = {"place_order", "unlock_trade"}


def _docstrings(tree: ast.AST) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                found.add(id(body[0].value))
    return found


def _names_and_strings(path: Path) -> set[str]:
    """Every identifier, attribute name and string constant in a file, docstrings left out."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    skip = _docstrings(tree)
    words: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            words.add(node.id)
        elif isinstance(node, ast.Attribute):
            words.add(node.attr)
        elif isinstance(node, ast.keyword) and node.arg is not None:
            words.add(node.arg)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            words.add(node.name)
        elif (
            isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip
        ):
            words.add(node.value)
    return words


def _source_files() -> list[Path]:
    files = sorted(SRC.rglob("*.py"))
    assert files, "no source files found: the scan would pass without checking anything"
    return files


def test_no_source_file_names_a_side_other_than_buy() -> None:
    for path in _source_files():
        found = _names_and_strings(path) & FORBIDDEN_SIDES
        assert not found, f"{path.relative_to(SRC)} names a forbidden trade side: {sorted(found)}"


def test_only_the_gateway_names_an_order_changing_sdk_call() -> None:
    for path in _source_files():
        found = _names_and_strings(path) & ORDER_CHANGING_CALLS
        if path == GATEWAY:
            assert found <= GATEWAY_MAY_CALL, (
                f"the gateway names {sorted(found - GATEWAY_MAY_CALL)}"
            )
        else:
            assert not found, f"{path.relative_to(SRC)} names an SDK order call: {sorted(found)}"


@pytest.mark.parametrize("side", [*sorted(FORBIDDEN_SIDES), "buy", ""])
def test_a_leg_and_an_intent_can_only_be_a_buy(side: str) -> None:
    leg = make_leg("US.IVV", "40.16")
    intent = intents_from_report(make_report())[0]
    assert (leg.side, intent.side) == ("BUY", "BUY")
    with pytest.raises(ValidationError):
        leg.revalidated(side=side)
    with pytest.raises(ValidationError):
        intent.revalidated(side=side)


@pytest.mark.parametrize(
    ("field", "other"),
    [("order_type", "NORMAL"), ("session", "ETH"), ("session", "ALL"), ("time_in_force", "GTC")],
)
def test_a_leg_is_always_a_market_day_order_in_regular_hours(field: str, other: str) -> None:
    with pytest.raises(ValidationError):
        make_leg("US.IVV", "40.16", **{field: other})


def test_every_intent_made_from_a_report_is_a_market_buy() -> None:
    for intent in intents_from_report(make_report()):
        assert (intent.side, intent.order_type) == ("BUY", "MARKET")
        assert (intent.session, intent.time_in_force) == ("RTH", "DAY")


def test_the_broker_port_has_no_way_to_sell_cancel_or_convert() -> None:
    risky = ("sell", "short", "cancel", "modify", "exchange", "convert", "withdraw", "transfer")
    for name in BROKER_READ_METHODS | BROKER_PRIVILEGED_METHODS:
        assert not any(word in name for word in risky), name
    assert {"unlock", "lock", "place_market_buy"} == BROKER_PRIVILEGED_METHODS


def test_the_gateway_sends_only_market_buys(gateway_harness: GatewayHarness) -> None:
    """Phase 3. At LIVE_API the one order call carries BUY, MARKET, RTH, DAY and nothing else."""
    gateway = gateway_harness.build(Stage.LIVE_API)
    intent = api_intents()[0]
    gateway.unlock()
    try:
        gateway.place_market_buy(gateway_harness.account, intent)
    finally:
        gateway.lock()
    sent = gateway_harness.last_order_kwargs()
    assert str(sent["trd_side"]) == "BUY"
    assert str(sent["order_type"]) == "MARKET"
    assert str(sent["session"]) == "RTH"
    assert str(sent["time_in_force"]) == "DAY"
    assert sent["fill_outside_rth"] is False
    assert sent["code"] == intent.code
    assert sent["qty"] == float(intent.ref_qty)
    assert sent["remark"] == intent.remark
    used = set(gateway_harness.sdk_calls()) & ORDER_CHANGING_CALLS
    assert used == GATEWAY_MAY_CALL


# What a careless gateway would copy from the intent straight into the SDK call.
FORGED_FIELDS = [
    {"side": "SELL"},
    {"side": "SELL_SHORT"},
    {"side": "BUY_BACK"},
    {"order_type": "NORMAL"},
    {"session": "ETH"},
    {"time_in_force": "GTC"},
]


@pytest.mark.parametrize("change", FORGED_FIELDS, ids=lambda change: str(change))
def test_the_gateway_refuses_an_intent_that_is_not_a_plain_market_buy(
    gateway_harness: GatewayHarness, change: dict[str, str]
) -> None:
    """Phase 3. The gateway validates the intent again; it does not trust what it is handed."""
    gateway = gateway_harness.build(Stage.LIVE_API)
    gateway.unlock()
    try:
        with pytest.raises((ContractViolation, ValidationError)):
            gateway.place_market_buy(gateway_harness.account, forged(api_intents()[0], **change))
    finally:
        gateway.lock()
    assert "place_order" not in gateway_harness.sdk_calls()


@pytest.mark.parametrize("change", FORGED_FIELDS[:3], ids=lambda change: str(change))
def test_the_card_builder_refuses_an_intent_that_is_not_a_buy(
    card_harness: CardHarness, change: dict[str, str]
) -> None:
    """Phase 4."""
    intents = intents_from_report(make_report())
    card = OrderCard.model_construct(
        cycle_id=CYCLE_ID,
        intents=(forged(intents[0], **change), *intents[1:]),
        entry_mode=CardEntryMode.AMOUNT,
        execute_by_utc=EXECUTE_BY,
        after_api_rejection=False,
    )
    with pytest.raises((ContractViolation, ValidationError)):
        card_harness.order_card_text(card)
