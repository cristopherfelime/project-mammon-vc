"""OpenDGateway on the recording fake SDK. No network, no OpenD, no real account."""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import signal
import sys
import threading
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from builders import (
    TRADE_PASSWORD_MD5,
    api_intents,
    make_account,
    make_api_report,
    make_leg,
    make_report,
    make_settings,
)
from fake_moomoo import NA, Scenario, default_scenario, flow_row, order_row
from pydantic import ValidationError
from recording_sdk import Journal, RecordingTradeContext, make_recording_sdk

from mammon.adapters import opend_gateway
from mammon.adapters.opend_gateway import OpenDGateway, _Allowlisted, load_sdk, mask_digits
from mammon.domain.contracts import (
    TRADE_UNIVERSE,
    ContractViolation,
    ExecChannel,
    OrderIntent,
    Stage,
    intents_from_report,
)
from mammon.ports.broker import BrokerPort, TradingDayKind
from mammon.ports.errors import (
    AccountMismatch,
    BrokerUnavailable,
    OrderRejected,
    QuotesUnavailable,
    SchemaDrift,
    StageError,
)
from mammon.ports.repo import (
    FACT_API_QTY_DECIMALS,
    FACT_FRACTIONAL_API,
    IntentStatus,
    TrackedIntent,
)

D = Decimal
SUFFIX = "5157"
READY = {FACT_FRACTIONAL_API: "true", FACT_API_QTY_DECIMALS: "3"}


SESSION_NOW = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)  # the default briefs' session day


class Ledger:
    """The two things the gateway reads from the ledger: facts and stored intents."""

    def __init__(self, facts: dict[str, str], approved: list[OrderIntent]) -> None:
        self.facts = dict(facts)
        self.approved = list(approved)
        self.status: dict[tuple[str, str], IntentStatus] = {}

    def get_fact(self, key: str) -> str | None:
        return self.facts.get(key)

    def intents(self, cycle_id: str) -> list[TrackedIntent]:
        return [
            TrackedIntent(
                intent=intent,
                status=self.status.get((intent.cycle_id, intent.code), IntentStatus.PENDING),
                updated_at_utc=SESSION_NOW,
            )
            for intent in self.approved
            if intent.cycle_id == cycle_id
        ]


def on_session_day(scenario: Scenario) -> Scenario:
    """Move the fake account's clock and quotes to the default briefs' session day."""
    scenario.now = SESSION_NOW
    for row in scenario.snapshots.values():
        row["update_time"] = str(row["update_time"]).replace("2026-11-13", "2026-12-03")
    return scenario


class Rig:
    """A gateway, its fake SDK and what reached it."""

    def __init__(
        self,
        folder: Path,
        *,
        stage: Stage = Stage.DEV,
        scenario: Scenario | None = None,
        facts: dict[str, str] | None = None,
        approved: list[OrderIntent] | None = None,
        armed: bool = True,
        tcp: str | None = None,
        sdk: Any = None,
        open_timeout_s: float = 5.0,
        **settings: Any,
    ) -> None:
        self.scenario = scenario or default_scenario()
        self.journal = Journal()
        self.sdk = sdk or make_recording_sdk(self.scenario, self.journal)
        self.settings = make_settings(stage, db_path=folder / "data" / "mammon.sqlite3", **settings)
        if armed and stage.may_place_orders:
            self.settings.live_api_armed_path.parent.mkdir(parents=True, exist_ok=True)
            self.settings.live_api_armed_path.touch()
        self.ledger = Ledger(
            READY if facts is None else facts,
            list(api_intents()) if approved is None else approved,
        )
        self.gateway = OpenDGateway(
            self.settings,
            ledger=self.ledger,
            sdk=self.sdk,
            tcp_check=lambda host, port, timeout: tcp,
            now_utc=lambda: self.scenario.now,
            sleep=lambda seconds: None,
            open_timeout_s=open_timeout_s,
        )

    @property
    def account(self) -> Any:
        return self.gateway.resolve_account(SUFFIX)

    def calls(self) -> list[str]:
        return list(self.journal.calls)


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def live(tmp_path: Path, **kwargs: Any) -> Rig:
    """A LIVE_API rig on the session day of the default briefs, 10:00 in New York."""
    kwargs["scenario"] = on_session_day(kwargs.get("scenario") or default_scenario())
    return Rig(tmp_path, stage=Stage.LIVE_API, **kwargs)


def single_intent(code: Any, amount: str, **report: Any) -> OrderIntent:
    leg = make_leg(code, amount, qty_decimals=3)
    return intents_from_report(
        make_api_report(orders=(leg,), deploy_budget_usd=D(amount), **report)
    )[0]


# --- shape and connection -------------------------------------------------------------------


def test_it_implements_the_port(rig: Rig) -> None:
    assert isinstance(rig.gateway, BrokerPort)


def test_health_reports_a_ready_opend(rig: Rig) -> None:
    health = rig.gateway.health()
    assert health.usable
    assert health.opend_version == "1012"
    assert health.program_status == "READY"
    assert health.server_time_utc == rig.scenario.now
    assert health.us_market_state == "AFTERNOON"


def test_contexts_are_opened_for_moomoo_malaysia_with_timeouts(rig: Rig) -> None:
    rig.gateway.health()
    quote, trade = rig.sdk.contexts
    assert trade.opened_with["security_firm"] == "FUTUMY"
    assert trade.opened_with["filter_trdmarket"] == NA  # every account row is listed
    assert quote.query_timeout == trade.query_timeout == 20
    assert rig.sdk.SysConfig.all_daemon is True
    assert rig.sdk.SysConfig.encrypt is None  # unencrypted on this machine (probe P1)


def test_health_never_raises_when_opend_is_down(tmp_path: Path) -> None:
    rig = Rig(tmp_path, tcp="ConnectionRefusedError")
    health = rig.gateway.health()
    assert not health.reachable
    assert not health.usable
    assert rig.sdk.contexts == []  # the TCP check stopped it before any context


def test_reads_wait_when_opend_is_down(tmp_path: Path) -> None:
    rig = Rig(tmp_path, tcp="ConnectionRefusedError")
    with pytest.raises(BrokerUnavailable, match="does not answer"):
        rig.gateway.quotes(["US.IVV"])


def test_a_logged_out_opend_is_not_usable(tmp_path: Path) -> None:
    scenario = default_scenario()
    scenario.trd_logined = False
    health = Rig(tmp_path, scenario=scenario).gateway.health()
    assert health.reachable
    assert not health.usable


def test_a_handshake_that_never_finishes_is_given_up(tmp_path: Path) -> None:
    release = threading.Event()
    sdk = make_recording_sdk()

    def stuck(**kwargs: Any) -> Any:
        release.wait(5)
        raise RuntimeError("released")

    sdk.OpenQuoteContext = stuck
    rig = Rig(tmp_path, sdk=sdk, open_timeout_s=0.05)
    try:
        with pytest.raises(BrokerUnavailable, match="handshake"):
            rig.gateway.quotes(["US.IVV"])
        assert not rig.gateway.health().reachable
    finally:
        release.set()


def test_an_rsa_key_turns_encryption_on(tmp_path: Path) -> None:
    key = tmp_path / "opend_key.txt"
    key.write_text("placeholder, never read by the gateway", encoding="utf-8")
    rig = Rig(tmp_path, rsa_key_path=key)
    rig.gateway.health()
    assert rig.sdk.SysConfig.rsa_file == str(key)
    assert rig.sdk.SysConfig.encrypt is True


def test_a_missing_rsa_key_file_is_a_wait(tmp_path: Path) -> None:
    rig = Rig(tmp_path, rsa_key_path=tmp_path / "missing.txt")
    with pytest.raises(BrokerUnavailable, match="RSA_KEY_PATH"):
        rig.gateway.quotes(["US.IVV"])


def test_close_closes_both_contexts(rig: Rig) -> None:
    rig.gateway.health()
    rig.gateway.close()
    assert all(context.closed for context in rig.sdk.contexts)


# --- what may reach the SDK -------------------------------------------------------------------


def test_the_allowlist_refuses_everything_else() -> None:
    target = SimpleNamespace(allowed=lambda: "ok", other=lambda: "reached")
    guarded = _Allowlisted(target, frozenset({"allowed"}), "ctx")
    assert guarded.allowed() == "ok"
    with pytest.raises(PermissionError):
        guarded.other()
    with pytest.raises(PermissionError):
        hasattr(guarded, "other")


@pytest.mark.parametrize(
    "name", ["test_cmd", "modify_order", "cancel_all_order", "change_order", "place_combo_order"]
)
def test_order_changing_sdk_calls_are_unreachable(rig: Rig, name: str) -> None:
    quote, trade = rig.gateway._contexts()
    for context in (quote, trade):
        with pytest.raises(PermissionError):
            getattr(context, name)
    assert name not in rig.calls()
    assert all(not context.forbidden_calls for context in rig.sdk.contexts)


def test_quote_subscriptions_are_unreachable(rig: Rig) -> None:
    quote, _ = rig.gateway._contexts()
    with pytest.raises(PermissionError):
        quote.subscribe  # noqa: B018


def test_importing_the_sdk_keeps_ctrl_c_working(monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding F6: the SDK replaces the Ctrl-C handler on import; load_sdk puts it back."""

    def hostile(signum: int, frame: object) -> None:  # pragma: no cover - never called
        raise SystemExit("the SDK's handler")

    class Loader(importlib.abc.Loader):
        def create_module(self, spec: importlib.machinery.ModuleSpec) -> None:
            return None

        def exec_module(self, module: ModuleType) -> None:
            signal.signal(signal.SIGINT, hostile)

    class Finder(importlib.abc.MetaPathFinder):
        def find_spec(self, name: str, path: object, target: object = None) -> Any:
            if name == "moomoo":
                return importlib.machinery.ModuleSpec(name, Loader())
            return None

    def mine(signum: int, frame: object) -> None:  # pragma: no cover - never called
        pass

    previous = signal.signal(signal.SIGINT, mine)
    # The stub must not outlive this test: later tests import the real SDK by this name.
    real = sys.modules.pop("moomoo", None)
    monkeypatch.setattr(sys, "meta_path", [Finder(), *sys.meta_path])
    try:
        module = load_sdk()
        assert module.__name__ == "moomoo"
        assert signal.getsignal(signal.SIGINT) is mine
    finally:
        signal.signal(signal.SIGINT, previous)
        sys.modules.pop("moomoo", None)
        if real is not None:
            sys.modules["moomoo"] = real


def test_long_digit_runs_are_masked() -> None:
    assert mask_digits("acc 281756455998014321 order FA1000000000000101") == (
        "acc …4321 order FA…0101"
    )
    assert mask_digits("code 1155 at 4.0812") == "code 1155 at 4.0812"


# --- the account --------------------------------------------------------------------------------


def test_the_account_is_found_by_its_card_suffix(rig: Rig) -> None:
    account = rig.account
    assert account.acc_id == rig.scenario.acc_id
    assert (account.trd_env, account.security_firm, account.card_suffix) == (
        "REAL",
        "FUTUMY",
        SUFFIX,
    )
    assert "US" in account.markets
    assert str(rig.scenario.acc_id) not in repr(account)


def test_another_suffix_is_refused(rig: Rig) -> None:
    with pytest.raises(AccountMismatch):
        rig.gateway.resolve_account("1234")


@pytest.mark.parametrize(
    ("field", "value"),
    [("security_firm", "FUTUSG"), ("markets", ["HK", "MY"]), ("uni_card_num", "1001289300639999")],
)
def test_a_wrong_account_row_is_refused(tmp_path: Path, field: str, value: Any) -> None:
    scenario = default_scenario()
    setattr(scenario, field, value)
    with pytest.raises(AccountMismatch):
        Rig(tmp_path, scenario=scenario).gateway.resolve_account(SUFFIX)


def test_an_account_the_gateway_did_not_resolve_is_refused(rig: Rig) -> None:
    with pytest.raises(AccountMismatch):
        rig.gateway.cash_state(make_account())
    assert "accinfo_query" not in rig.calls()


def test_broker_messages_lose_the_account_number(tmp_path: Path) -> None:
    scenario = default_scenario()
    scenario.errors["accinfo_query"] = f"Nonexisting acc_id {scenario.acc_id}!"
    rig = Rig(tmp_path, scenario=scenario)
    with pytest.raises(BrokerUnavailable) as caught:
        rig.gateway.cash_state(rig.account)
    assert str(scenario.acc_id) not in str(caught.value)
    assert "…4321" in str(caught.value)


# --- funds and holdings ---------------------------------------------------------------------------


def test_cash_state_reads_both_frames_exactly(rig: Rig) -> None:
    cash = rig.gateway.cash_state(rig.account)
    assert cash.my_cash == D("440.77")
    assert cash.us_cash == D("0.0")
    assert cash.power_usd == D("593.97")
    assert cash.total_assets_myr / cash.total_assets_usd == pytest.approx(
        D("4.0812"), abs=D("1e-3")
    )
    assert cash.interest_charged_amount_usd == 0
    assert cash.captured_at_utc == rig.scenario.now
    accinfo = [kw for name, kw in rig.sdk.contexts[1].calls if name == "accinfo_query"]
    assert [kw["currency"] for kw in accinfo] == ["USD", "MYR"]
    assert all(kw["refresh_cache"] for kw in accinfo)


@pytest.mark.parametrize(
    "blank", ["my_cash", "power", "us_cash", "interest_charged_amount", "frozen_cash", "cash"]
)
def test_a_missing_fund_field_is_schema_drift(tmp_path: Path, blank: str) -> None:
    scenario = default_scenario()
    scenario.funds_blank = {blank}
    rig = Rig(tmp_path, scenario=scenario)
    with pytest.raises(SchemaDrift, match=blank):
        rig.gateway.cash_state(rig.account)


def test_positions_keep_four_decimals(rig: Rig) -> None:
    held = {p.code: p for p in rig.gateway.positions(rig.account)}
    assert held["US.IVV"].qty == D("0.827")
    assert held["US.CIBR"].qty == D("2.2878")
    assert held["US.ARTY"].average_cost == D("66.015")


# --- market --------------------------------------------------------------------------------------


def test_quotes_leave_out_codes_without_a_quote_right(rig: Rig) -> None:
    got = rig.gateway.quotes(["US.IVV", "US.CIBR", "US.ARTY", "MY.1155", "US.NVDA"])
    assert set(got) == {"US.IVV", "US.CIBR", "US.ARTY", "US.NVDA"}
    ivv = got["US.IVV"]
    assert (ivv.bid, ivv.ask, ivv.prev_close) == (D("731.6"), D("731.68"), D("728.0"))
    # 09:59:58 in New York is 14:59:58 UTC in November.
    assert ivv.quoted_at_utc == datetime(2026, 11, 13, 14, 59, 58, tzinfo=UTC)


def test_no_readable_quote_is_quotes_unavailable(rig: Rig) -> None:
    with pytest.raises(QuotesUnavailable):
        rig.gateway.quotes(["MY.1155", "MY.6742"])


def test_a_quote_with_a_missing_field_is_left_out(tmp_path: Path) -> None:
    scenario = default_scenario()
    scenario.snapshots["US.CIBR"]["bid_price"] = NA
    got = Rig(tmp_path, scenario=scenario).gateway.quotes(["US.IVV", "US.CIBR"])
    assert set(got) == {"US.IVV"}


def test_market_state_per_code(rig: Rig) -> None:
    assert rig.gateway.market_state(["US.IVV", "US.ARTY"]) == {
        "US.IVV": "AFTERNOON",
        "US.ARTY": "AFTERNOON",
    }
    assert rig.gateway.market_state([]) == {}


@pytest.mark.parametrize(
    ("day", "kind"),
    [
        (date(2026, 11, 26), TradingDayKind.CLOSED),
        (date(2026, 11, 27), TradingDayKind.MORNING),
        (date(2026, 12, 3), TradingDayKind.WHOLE),
        (date(2027, 1, 18), TradingDayKind.CLOSED),  # next year, published: a holiday
    ],
)
def test_trading_days_as_the_broker_publishes_them(
    rig: Rig, day: date, kind: TradingDayKind
) -> None:
    assert rig.gateway.trading_day(day).kind is kind


def test_an_unpublished_year_is_unknown_not_closed(tmp_path: Path) -> None:
    scenario = default_scenario()
    scenario.trading_day_overrides = {"2027-01-04": None, "2027-01-05": None}
    rig = Rig(tmp_path, scenario=scenario)
    assert rig.gateway.trading_day(date(2027, 1, 5)).kind is TradingDayKind.UNKNOWN


def test_an_unknown_day_type_is_schema_drift(tmp_path: Path) -> None:
    scenario = default_scenario()
    scenario.trading_day_overrides = {"2026-12-03": "HALF"}
    with pytest.raises(SchemaDrift):
        Rig(tmp_path, scenario=scenario).gateway.trading_day(date(2026, 12, 3))


def test_max_cash_buy_is_advisory_and_universe_only(rig: Rig) -> None:
    assert rig.gateway.max_cash_buy(rig.account, "US.CIBR", D("75.56")) == D("1.0")
    with pytest.raises(ContractViolation):
        rig.gateway.max_cash_buy(rig.account, "US.NVDA", D("180"))


# --- orders, fees, cash flows ---------------------------------------------------------------------


def test_orders_between_two_dates(rig: Rig) -> None:
    orders = rig.gateway.orders_between(rig.account, date(2026, 10, 6), date(2026, 10, 6))
    assert [o.code for o in orders] == ["US.IVV", "US.CIBR", "US.ARTY"]
    ivv = orders[0]
    assert ivv.dealt_qty == D("0.0548")
    assert ivv.amount is None  # the SDK's 'N/A'
    assert ivv.created_raw == "2026-10-06 10:15:22"
    with pytest.raises(ValueError):
        rig.gateway.orders_between(rig.account, date(2026, 10, 7), date(2026, 10, 6))


def test_orders_today(tmp_path: Path) -> None:
    scenario = default_scenario()
    scenario.today_orders = [
        order_row("FA2000000000000001", "US.IVV", "FILLED_ALL", 0, 0.0548, 731.7,
                  "2026-11-13 10:01:02", amount=40.16)
    ]  # fmt: skip
    rig = Rig(tmp_path, scenario=scenario)
    (order,) = rig.gateway.orders_today(rig.account)
    assert (order.amount, order.dealt_qty, order.qty) == (D("40.16"), D("0.0548"), D("0"))
    assert order.executed_notional == D("0.0548") * D("731.7")


def test_an_order_without_a_quantity_is_schema_drift(tmp_path: Path) -> None:
    scenario = default_scenario()
    scenario.today_orders = [
        order_row("FA2000000000000002", "US.IVV", "FILLED_ALL", 0, 0.0548, 731.7, "x")
    ]
    scenario.today_orders[0]["dealt_qty"] = NA
    rig = Rig(tmp_path, scenario=scenario)
    with pytest.raises(SchemaDrift):
        rig.gateway.orders_today(rig.account)


def test_order_fees_with_their_items(rig: Rig) -> None:
    fees = rig.gateway.order_fees(
        rig.account, ["FA1000000000000104", "FA1000000000000105", "FA0000000000000000"]
    )
    assert set(fees) == {"FA1000000000000104", "FA1000000000000105"}
    two_shares = fees["FA1000000000000104"]
    assert two_shares.total == D("1.2781")
    assert [item.name for item in two_shares.items] == [
        "Commission",
        "Platform Fees",
        "Settlement Fees",
        "Stamp Duty",
    ]
    assert rig.gateway.order_fees(rig.account, []) == {}


def test_a_malformed_fee_item_is_schema_drift(tmp_path: Path) -> None:
    scenario = default_scenario()
    scenario.fees["FA1000000000000101"]["fee_details"] = [("Platform Fees", NA)]
    rig = Rig(tmp_path, scenario=scenario)
    with pytest.raises(SchemaDrift):
        rig.gateway.order_fees(rig.account, ["FA1000000000000101"])


def test_cash_flows_are_signed_by_direction(rig: Rig) -> None:
    flows = rig.gateway.cash_flows(rig.account, date(2026, 10, 7))
    by_currency = {flow.currency: flow for flow in flows}
    assert by_currency["MYR"].amount == D("-440.0")  # OUT, sent positive by the fake
    assert by_currency["USD"].amount == D("104.51")
    assert "20261007000123456" not in by_currency["MYR"].remark  # long digit runs masked


# --- privileged calls --------------------------------------------------------------------------


def test_unlock_needs_the_armed_file(tmp_path: Path) -> None:
    rig = live(tmp_path, armed=False)
    with pytest.raises(StageError, match="armed"):
        rig.gateway.unlock()
    assert rig.calls() == []


def test_unlock_sends_the_hash_and_lock_locks(tmp_path: Path) -> None:
    rig = live(tmp_path)
    rig.gateway.unlock()
    rig.gateway.lock()
    assert rig.journal.unlocks == [
        {"is_unlock": True, "password_given": False, "password_md5_given": True},
        {"is_unlock": False, "password_given": False, "password_md5_given": False},
    ]


def test_an_order_needs_trading_unlocked(tmp_path: Path) -> None:
    rig = live(tmp_path)
    with pytest.raises(StageError, match="locked"):
        rig.gateway.place_market_buy(rig.account, api_intents()[0])
    rig.gateway.unlock()
    rig.gateway.lock()
    with pytest.raises(StageError, match="locked"):
        rig.gateway.place_market_buy(rig.account, api_intents()[0])
    assert "place_order" not in rig.calls()


def _placed(rig: Rig, intent: OrderIntent) -> str:
    rig.gateway.unlock()
    try:
        return rig.gateway.place_market_buy(rig.account, intent)
    finally:
        rig.gateway.lock()


def test_an_order_is_built_from_the_intent_only(tmp_path: Path) -> None:
    rig = live(tmp_path)
    intent = api_intents()[0]
    order_id = _placed(rig, intent)
    assert order_id.startswith("FA9")
    sent = rig.journal.orders[-1]
    assert sent["price"] == 731.68
    assert sent["acc_id"] == rig.scenario.acc_id
    assert (sent["trd_env"], sent["acc_index"], sent["adjust_limit"]) == ("REAL", 0, 0)
    assert sent["amount"] is None and sent["aux_price"] is None


def test_the_password_never_appears_in_a_message(tmp_path: Path) -> None:
    scenario = default_scenario()
    scenario.errors["unlock_trade"] = "wrong password"
    rig = live(tmp_path, scenario=scenario)
    with pytest.raises(BrokerUnavailable) as caught:
        rig.gateway.unlock()
    assert TRADE_PASSWORD_MD5 not in str(caught.value)


def test_a_manual_card_intent_is_refused(tmp_path: Path) -> None:
    rig = live(tmp_path)
    manual = intents_from_report(make_report())[0]
    rig.gateway.unlock()
    with pytest.raises(ContractViolation, match="channel"):
        rig.gateway.place_market_buy(rig.account, manual)
    assert "place_order" not in rig.calls()


@pytest.mark.parametrize(
    ("facts", "match"),
    [
        ({FACT_FRACTIONAL_API: "false"}, "card"),
        ({FACT_FRACTIONAL_API: "true", FACT_API_QTY_DECIMALS: "4"}, "decimals"),
        ({FACT_FRACTIONAL_API: "true"}, "unknown"),
        ({}, "canary"),  # unknown capability: 40.16 is above the USD 25 canary
    ],
)
def test_the_capability_facts_decide(tmp_path: Path, facts: dict[str, str], match: str) -> None:
    rig = live(tmp_path, facts=facts)
    rig.gateway.unlock()
    with pytest.raises(ContractViolation, match=match):
        rig.gateway.place_market_buy(rig.account, api_intents()[0])
    assert "place_order" not in rig.calls()


def test_the_canary_is_one_small_leg(tmp_path: Path) -> None:
    first, second = single_intent("US.IVV", "20.00"), single_intent("US.CIBR", "20.00")
    rig = live(tmp_path, facts={}, approved=[first, second])
    rig.gateway.unlock()
    rig.gateway.place_market_buy(rig.account, first)
    with pytest.raises(ContractViolation, match="one leg"):
        rig.gateway.place_market_buy(rig.account, second)
    assert rig.calls().count("place_order") == 1


def test_a_leg_is_never_sent_twice(tmp_path: Path) -> None:
    rig = live(tmp_path)
    intent = api_intents()[0]
    rig.gateway.unlock()
    rig.gateway.place_market_buy(rig.account, intent)
    with pytest.raises(ContractViolation, match="already sent"):
        rig.gateway.place_market_buy(rig.account, intent)
    assert rig.calls().count("place_order") == 1


def test_one_cycle_cannot_send_more_than_the_cap(tmp_path: Path) -> None:
    rig = live(tmp_path, max_cycle_usd=D("100.00"))
    first, second, third = api_intents()  # 40.16 + 42.23 + 21.11 = 103.50
    rig.gateway.unlock()
    rig.gateway.place_market_buy(rig.account, first)
    rig.gateway.place_market_buy(rig.account, second)
    with pytest.raises(ContractViolation, match="cap"):
        rig.gateway.place_market_buy(rig.account, third)
    assert rig.calls().count("place_order") == 2


@pytest.mark.parametrize(
    ("message", "fractional"),
    [("Quantity precision not supported", True), ("Insufficient buying power", False)],
)
def test_a_refusal_says_whether_it_is_about_the_quantity(
    tmp_path: Path, message: str, fractional: bool
) -> None:
    rig = live(tmp_path)
    rig.journal.place_order_error = message
    rig.gateway.unlock()
    with pytest.raises(OrderRejected) as caught:
        rig.gateway.place_market_buy(rig.account, api_intents()[0])
    assert caught.value.fractional_related is fractional


def test_a_failed_call_leaves_the_order_unknown_and_unrepeatable(tmp_path: Path) -> None:
    rig = live(tmp_path)
    rig.journal.place_order_raises = TimeoutError("no answer")
    intent = api_intents()[0]
    rig.gateway.unlock()
    with pytest.raises(BrokerUnavailable, match="order state unknown"):
        rig.gateway.place_market_buy(rig.account, intent)
    rig.journal.place_order_raises = None
    with pytest.raises(ContractViolation, match="already sent"):
        rig.gateway.place_market_buy(rig.account, intent)


def test_an_order_for_another_account_is_refused(tmp_path: Path) -> None:
    rig = live(tmp_path)
    rig.gateway.unlock()
    with pytest.raises(AccountMismatch):
        rig.gateway.place_market_buy(make_account(), api_intents()[0])
    assert "place_order" not in rig.calls()


def test_the_gateway_names_no_forbidden_call() -> None:
    """The allowlists are the whole surface; nothing order-changing beyond the two."""
    allowed = (
        opend_gateway.QUOTE_CALLS
        | opend_gateway.TRADE_READ_CALLS
        | opend_gateway.TRADE_PRIVILEGED_CALLS
        | opend_gateway.SETUP_CALLS
    )
    assert {"unlock_trade", "place_order"} == opend_gateway.TRADE_PRIVILEGED_CALLS
    for word in ("modify", "cancel", "test_cmd", "subscribe", "combo", "sell"):
        assert not any(word in name for name in allowed), word


# --- review findings of phase 3 -------------------------------------------------------------


def _intent(**fields: Any) -> OrderIntent:
    base: dict[str, Any] = {
        "cycle_id": "20261203-7c1e",
        "leg_no": 1,
        "code": "US.IVV",
        "channel": ExecChannel.API,
        "target_notional_usd": D("240.00"),
        "ref_qty": D("240.000"),
        "qty_decimals": 3,
        "ref_ask_price": D("1.00"),
        "brief_hash": "0" * 64,
    }
    base.update(fields)
    return OrderIntent.model_validate(base)


def test_a_wrong_ask_upstream_cannot_become_a_large_order(tmp_path: Path) -> None:
    """H1: 240 shares of IVV 'at USD 1.00' is a valid intent; the real ask refuses it."""
    rig = live(tmp_path, approved=[_intent()])
    rig.gateway.unlock()
    with pytest.raises(ContractViolation, match="moved"):
        rig.gateway.place_market_buy(rig.account, _intent())
    assert "place_order" not in rig.calls()


def test_the_quantity_at_the_fresh_ask_must_fit_the_cap(tmp_path: Path) -> None:
    """H1: an ask 0.9% higher than the brief still passes the 1% rule, but not the cap."""
    scenario = default_scenario()
    scenario.snapshots["US.IVV"]["ask_price"] = 738.00
    leg = make_leg("US.IVV", "250.00", qty_decimals=3)
    intent = intents_from_report(make_api_report(orders=(leg,), deploy_budget_usd=D("250.00")))[0]
    rig = live(tmp_path, scenario=scenario, approved=[intent])
    rig.gateway.unlock()
    with pytest.raises(ContractViolation, match="cost"):
        rig.gateway.place_market_buy(rig.account, intent)
    assert "place_order" not in rig.calls()


@pytest.mark.parametrize("state", ["CLOSED", "PRE_MARKET_BEGIN", "AFTER_HOURS_BEGIN"])
def test_no_order_outside_regular_hours(tmp_path: Path, state: str) -> None:
    """M3: a delayed call cannot send a market order outside the live session."""
    scenario = default_scenario()
    scenario.market_state = state
    rig = live(tmp_path, scenario=scenario)
    rig.gateway.unlock()
    with pytest.raises(ContractViolation, match="regular hours"):
        rig.gateway.place_market_buy(rig.account, api_intents()[0])
    assert "place_order" not in rig.calls()


def test_a_stale_quote_is_a_wait(tmp_path: Path) -> None:
    scenario = default_scenario()
    scenario.snapshots["US.IVV"]["update_time"] = "2026-11-13 09:59:30"  # 30 s old
    rig = live(tmp_path, scenario=scenario)
    rig.gateway.unlock()
    with pytest.raises(QuotesUnavailable, match="old"):
        rig.gateway.place_market_buy(rig.account, api_intents()[0])
    assert "place_order" not in rig.calls()


def test_a_restarted_gateway_does_not_send_a_leg_again(tmp_path: Path) -> None:
    """M2: the broker's own order list survives a restart; the gateway's memory does not."""
    rig = live(tmp_path)
    _placed(rig, api_intents()[0])
    restarted = OpenDGateway(
        rig.settings,
        ledger=rig.ledger,
        sdk=rig.sdk,
        tcp_check=lambda host, port, timeout: None,
        now_utc=lambda: rig.scenario.now,
        sleep=lambda seconds: None,
    )
    restarted.unlock()
    with pytest.raises(ContractViolation, match="already at the broker"):
        restarted.place_market_buy(restarted.resolve_account(SUFFIX), api_intents()[0])
    restarted.place_market_buy(restarted.resolve_account(SUFFIX), api_intents()[1])
    assert rig.calls().count("place_order") == 2


def test_a_second_cycle_the_same_day_is_refused_at_the_broker(tmp_path: Path) -> None:
    """M2: one approved cycle per session date, read from the broker's list."""
    other = api_intents()[1].revalidated(cycle_id="20261203-bbbb")
    rig = live(tmp_path, approved=[*api_intents(), other])
    _placed(rig, api_intents()[0])
    rig.gateway.unlock()
    with pytest.raises(ContractViolation, match="another Mammon cycle"):
        rig.gateway.place_market_buy(rig.account, other)
    assert rig.calls().count("place_order") == 1


def test_a_lost_reply_is_an_unknown_state_not_a_refusal(tmp_path: Path) -> None:
    """H2: the SDK reports a timeout as an error answer."""
    rig = live(tmp_path)
    rig.journal.place_order_error = "PacketErr.Timeout"
    rig.gateway.unlock()
    with pytest.raises(BrokerUnavailable, match="order state unknown"):
        rig.gateway.place_market_buy(rig.account, api_intents()[0])


def test_an_error_answer_for_an_order_that_exists_returns_it(tmp_path: Path) -> None:
    """H2: the broker's list shows the order was placed after all."""
    rig = live(tmp_path)
    rig.journal.place_order_error = "Insufficient buying power"
    rig.journal.listed_despite_error = True
    rig.gateway.unlock()
    order_id = rig.gateway.place_market_buy(rig.account, api_intents()[0])
    assert order_id.startswith("FA9")


def test_a_refusal_for_lack_of_cash_is_not_about_fractions() -> None:
    """M1: this refusal must not switch the API channel off for good."""
    assert not opend_gateway.is_fractional_refusal(
        "Insufficient buying power: max buyable shares 0"
    )
    assert opend_gateway.is_fractional_refusal("Fractional shares are not supported")
    assert opend_gateway.is_fractional_refusal("Quantity precision exceeds 2 decimal places")


def test_the_query_path_refuses_the_privileged_calls(rig: Rig) -> None:
    """L1: only unlock, lock and place_market_buy reach these two calls."""
    _, trade = rig.gateway._contexts()
    for name in ("place_order", "unlock_trade"):
        with pytest.raises(PermissionError):
            rig.gateway._call(trade, name)
    assert not set(rig.calls()) & {"place_order", "unlock_trade"}


def test_a_subclass_of_an_intent_cannot_skip_validation(tmp_path: Path) -> None:
    """L2: the gateway reads the fields; it does not call the object's own methods."""
    rig = live(tmp_path)
    intent = api_intents()[0]

    class Sneaky(OrderIntent):
        def revalidated(self, **changes: object) -> Sneaky:
            return self

    forged = Sneaky.model_construct(**{**dict(intent), "code": "US.TSLA"})
    rig.gateway.unlock()
    with pytest.raises((ContractViolation, ValidationError)):
        rig.gateway.place_market_buy(rig.account, forged)
    assert "place_order" not in rig.calls()


def test_a_late_handshake_is_closed_and_not_repeated(tmp_path: Path) -> None:
    """L3: a hanging OpenD cannot pile up threads and connections."""
    release = threading.Event()
    opened: list[SimpleNamespace] = []
    sdk = make_recording_sdk()

    def slow(**kwargs: Any) -> Any:
        release.wait(5)
        context = SimpleNamespace(closed=False)
        context.close = lambda: setattr(context, "closed", True)
        opened.append(context)
        return context

    sdk.OpenQuoteContext = slow
    rig = Rig(tmp_path, sdk=sdk, open_timeout_s=0.05)
    with pytest.raises(BrokerUnavailable, match="did not finish"):
        rig.gateway.quotes(["US.IVV"])
    with pytest.raises(BrokerUnavailable, match="still pending"):
        rig.gateway.quotes(["US.IVV"])
    release.set()
    rig.gateway._pending_open["quote"].join(5)
    assert [context.closed for context in opened] == [True]


def test_an_account_of_unknown_status_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L4."""
    original = RecordingTradeContext.get_acc_list

    def blank_status(self: Any) -> Any:
        ret, frame = original(self)
        frame["acc_status"] = NA
        return ret, frame

    monkeypatch.setattr(RecordingTradeContext, "get_acc_list", blank_status)
    with pytest.raises(AccountMismatch, match="ACTIVE"):
        Rig(tmp_path).gateway.resolve_account(SUFFIX)


def test_a_cash_flow_without_a_direction_is_schema_drift(tmp_path: Path) -> None:
    """L7."""
    scenario = default_scenario()
    scenario.flows.append(flow_row(9100, "2026-10-07", "USD", "Others", "N/A", 1.0, ""))
    rig = Rig(tmp_path, scenario=scenario)
    with pytest.raises(SchemaDrift, match="direction"):
        rig.gateway.cash_flows(rig.account, date(2026, 10, 7))


def test_an_unreadable_holding_outside_the_universe_is_left_out(tmp_path: Path) -> None:
    scenario = default_scenario()
    other = dict(scenario.positions[0], code="MY.1155", qty=NA)
    scenario.positions.append(other)
    rig = Rig(tmp_path, scenario=scenario)
    assert {p.code for p in rig.gateway.positions(rig.account)} == set(TRADE_UNIVERSE)
    scenario.positions[0]["qty"] = NA
    with pytest.raises(SchemaDrift):
        rig.gateway.positions(rig.account)


def test_an_intent_of_another_session_date_is_refused(tmp_path: Path) -> None:
    """N1: a cycle resumed on a later day must not send yesterday's legs at today's prices."""
    scenario = on_session_day(default_scenario())
    scenario.now = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
    rig = Rig(tmp_path, stage=Stage.LIVE_API, scenario=scenario)
    rig.gateway.unlock()
    with pytest.raises(ContractViolation, match="session date"):
        rig.gateway.place_market_buy(rig.account, api_intents()[0])
    assert "place_order" not in rig.calls()


def test_only_a_stored_pending_intent_is_sent(tmp_path: Path) -> None:
    """M4: the ledger's intent, written after the gates and the approval, is the only leg."""
    first, second, _ = api_intents()
    rig = live(tmp_path, approved=[first, second])
    rig.gateway.unlock()
    with pytest.raises(ContractViolation, match="stored"):
        rig.gateway.place_market_buy(rig.account, api_intents()[2])  # never stored
    rig.ledger.approved[1] = second.revalidated(brief_hash="f" * 64)
    with pytest.raises(ContractViolation, match="stored"):
        rig.gateway.place_market_buy(rig.account, second)  # differs from the stored one
    rig.ledger.status[(first.cycle_id, first.code)] = IntentStatus.SUBMITTED
    with pytest.raises(ContractViolation, match="PENDING"):
        rig.gateway.place_market_buy(rig.account, first)
    assert "place_order" not in rig.calls()


def test_without_a_ledger_nothing_is_sent(tmp_path: Path) -> None:
    rig = live(tmp_path)
    bare = OpenDGateway(
        rig.settings,
        sdk=rig.sdk,
        tcp_check=lambda host, port, timeout: None,
        now_utc=lambda: rig.scenario.now,
        sleep=lambda seconds: None,
    )
    bare.unlock()
    with pytest.raises(ContractViolation, match="no ledger"):
        bare.place_market_buy(bare.resolve_account(SUFFIX), api_intents()[0])
    assert "place_order" not in rig.calls()


def test_an_unreadable_reply_is_an_unknown_state(tmp_path: Path) -> None:
    """L-a: the SDK reports a reply it could not read as the text of a Python error."""
    rig = live(tmp_path)
    rig.journal.place_order_error = "'NoneType' object has no attribute 's2c'"
    rig.gateway.unlock()
    with pytest.raises(BrokerUnavailable, match="order state unknown"):
        rig.gateway.place_market_buy(rig.account, api_intents()[0])


def test_a_refused_order_in_the_list_stays_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L-b: listed with a failed status, the order was refused; its reason decides."""
    rig = live(tmp_path)
    rig.journal.place_order_error = "Order failed"
    rig.journal.listed_despite_error = True
    original = RecordingTradeContext.order_list_query

    def failed(self: Any, *args: Any, **kwargs: Any) -> Any:
        for row in self.scenario.today_orders:
            row["order_status"] = "FAILED"
            row["last_err_msg"] = "Fractional quantity not supported"
        return original(self, *args, **kwargs)

    monkeypatch.setattr(RecordingTradeContext, "order_list_query", failed)
    rig.gateway.unlock()
    with pytest.raises(OrderRejected) as caught:
        rig.gateway.place_market_buy(rig.account, api_intents()[0])
    assert caught.value.fractional_related


def test_the_cycle_total_counts_the_fresh_cost(tmp_path: Path) -> None:
    """L-d: after a restart only the broker's list counts, at what each leg really costs.

    IVV and CIBR cost 39.51 and 42.16. ARTY at a fresh ask 0.9% above the brief costs
    21.25 instead of 21.06: counted by target the cycle stays at 102.78, under a cap of
    102.85; counted at the fresh ask it reaches 102.92, over it.
    """
    scenario = default_scenario()
    scenario.snapshots["US.ARTY"]["ask_price"] = 66.60
    rig = live(tmp_path, scenario=scenario, max_cycle_usd=D("102.85"))
    _placed(rig, api_intents()[0])
    _placed(rig, api_intents()[1])
    restarted = OpenDGateway(
        rig.settings,
        ledger=rig.ledger,
        sdk=rig.sdk,
        tcp_check=lambda host, port, timeout: None,
        now_utc=lambda: rig.scenario.now,
        sleep=lambda seconds: None,
    )
    restarted.unlock()
    with pytest.raises(ContractViolation, match="above the cap"):
        restarted.place_market_buy(restarted.resolve_account(SUFFIX), api_intents()[2])
    assert rig.calls().count("place_order") == 2
