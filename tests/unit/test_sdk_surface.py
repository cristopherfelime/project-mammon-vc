"""SDK surface tests checking `scripts/probe_opend.py` and `fake_moomoo.py` against `moomoo-api`.

All checks use the session-scoped `real_sdk` fixture (isolated `$HOME`, no socket or OpenD
instance needed) so signature or enum drift in `moomoo-api` fails fast in CI.
"""

from __future__ import annotations

import ast
import importlib
import inspect
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
PROBE_PATH = REPO_ROOT / "scripts" / "probe_opend.py"

fake_moomoo = importlib.import_module("fake_moomoo")

# Exhaustive partition of public methods on OpenSecTradeContext (moomoo-api 10.12.7208).
TRADE_READ_ONLY_METHODS: frozenset[str] = frozenset(
    {
        # Used by scripts/probe_opend.py:
        "get_acc_list",
        "accinfo_query",
        "position_list_query",
        "order_list_query",
        "history_order_list_query",
        "order_fee_query",
        "acctradinginfo_query",
        "get_acc_cash_flow",
        # Other read-only SDK queries not called by the probe:
        "deal_list_query",
        "history_deal_list_query",
        "get_margin_ratio",
        "comboorder_tradinginfo_query",
        "get_global_state",
        "get_login_user_id",
    }
)

TRADE_ORDER_OR_STATE_CHANGING_METHODS: frozenset[str] = frozenset(
    {
        "unlock_trade",
        "place_order",
        "modify_order",
        "cancel_all_order",
        "change_order",
        "place_combo_order",
        "test_cmd",
    }
)

TRADE_INFRASTRUCTURE_METHODS: frozenset[str] = frozenset(
    {
        "close",
        "start",
        "stop",
        "set_handler",
        "set_sync_query_connect_timeout",
        "conn_str",
        "get_sync_conn_id",
        "get_async_conn_id",
        "is_encrypt",
        "keep_alive",
        "can_send_proto",
        "is_futures_market_sim",
        "on_api_socket_reconnected",
        "on_async_sub_acc_push",
        "on_connect",
        "on_disconnect",
        "on_recv",
        "on_tick",
        "handle_push",
        "handle_packet",
        "packet_callback",
    }
)

# Exhaustive partition of non-read-only public methods on OpenQuoteContext (10.12.7208).
QUOTE_STATE_CHANGING_METHODS: frozenset[str] = frozenset(
    {
        "subscribe",
        "unsubscribe",
        "unsubscribe_all",
        "subscribe_event_contract",
        "unsubscribe_event_contract",
        "unsubscribe_all_event_contract",
        "modify_user_security",
        "set_price_reminder",
        "set_option_event_alert",
        "verification",
        "test_cmd",
    }
)

QUOTE_INFRASTRUCTURE_METHODS: frozenset[str] = frozenset(
    {
        "close",
        "start",
        "stop",
        "set_handler",
        "set_sync_query_connect_timeout",
        "conn_str",
        "get_sync_conn_id",
        "get_async_conn_id",
        "is_encrypt",
        "keep_alive",
        "can_send_proto",
        "on_api_socket_reconnected",
        "on_connect",
        "on_disconnect",
        "on_recv",
        "on_tick",
        "handle_push",
        "handle_packet",
        "packet_callback",
    }
)

QUOTE_READ_ONLY_METHODS: frozenset[str] = frozenset(
    {
        "filter_competition",
        "get_ark_active_transaction",
        "get_ark_fund_holding",
        "get_ark_stock_dynamic",
        "get_broker_queue",
        "get_capital_distribution",
        "get_capital_flow",
        "get_code_change",
        "get_company_executive_background",
        "get_company_executives",
        "get_company_operational_efficiency",
        "get_company_profile",
        "get_corporate_actions_buybacks",
        "get_corporate_actions_dividends",
        "get_corporate_actions_stock_splits",
        "get_cur_kline",
        "get_daily_short_volume",
        "get_delay_statistics",
        "get_derivative_unusual",
        "get_dividend_calendar",
        "get_dividend_rank",
        "get_earnings_beat_rank",
        "get_earnings_calendar",
        "get_economic_calendar",
        "get_event_contract",
        "get_event_contract_category",
        "get_event_contract_event_list",
        "get_event_contract_kline",
        "get_event_contract_milestone_list",
        "get_event_contract_order_book",
        "get_event_contract_series_list",
        "get_event_contract_snapshot",
        "get_event_contract_ticker",
        "get_fed_watch_dot_plot",
        "get_fed_watch_target_rate",
        "get_financial_unusual",
        "get_financials_earnings_price_history",
        "get_financials_earnings_price_move",
        "get_financials_revenue_breakdown",
        "get_financials_statements",
        "get_future_info",
        "get_global_state",
        "get_heat_map_data",
        "get_high_dividend_soe_rank",
        "get_history_kl_quota",
        "get_holding_change_list",
        "get_hot_list",
        "get_indicator_list",
        "get_industrial_chain_by_plate",
        "get_industrial_chain_detail",
        "get_industrial_chain_list",
        "get_industrial_plate_info",
        "get_industrial_plate_stock",
        "get_insider_holder_list",
        "get_insider_trade_list",
        "get_institution_distribution",
        "get_institution_holding_change",
        "get_institution_holding_list",
        "get_institution_list",
        "get_institution_profile",
        "get_ipo_list",
        "get_login_user_id",
        "get_macro_indicator_history",
        "get_macro_indicator_list",
        "get_market_snapshot",
        "get_market_state",
        "get_option_chain",
        "get_option_earnings_screener",
        "get_option_event",
        "get_option_event_alert",
        "get_option_exercise_probability",
        "get_option_expiration_date",
        "get_option_market_statistic",
        "get_option_quote",
        "get_option_rank",
        "get_option_screen",
        "get_option_seller_screener",
        "get_option_strategy",
        "get_option_strategy_analysis",
        "get_option_strategy_spread",
        "get_option_underlying_his_statistic",
        "get_option_underlying_his_volatility",
        "get_option_underlying_overview",
        "get_option_underlying_rank",
        "get_option_volatility",
        "get_option_zero_dte_contract",
        "get_option_zero_dte_screener",
        "get_order_book",
        "get_owner_plate",
        "get_period_change_rank",
        "get_plate_list",
        "get_plate_stock",
        "get_price_reminder",
        "get_rating_change",
        "get_referencestock_list",
        "get_rehab",
        "get_research_analyst_consensus",
        "get_research_morningstar_report",
        "get_research_rating_summary",
        "get_rise_fall_distribution",
        "get_rt_data",
        "get_rt_ticker",
        "get_search_news",
        "get_search_quote",
        "get_security_firm",
        "get_shareholders_holder_detail",
        "get_shareholders_holding_changes",
        "get_shareholders_institutional",
        "get_shareholders_overview",
        "get_short_interest",
        "get_short_selling_rank",
        "get_stock_basicinfo",
        "get_stock_filter",
        "get_stock_quote",
        "get_stock_screen",
        "get_technical_unusual",
        "get_top_movers_rank",
        "get_top_ten_buy_sell_brokers",
        "get_us_after_hours_rank",
        "get_us_overnight_rank",
        "get_us_pre_market_rank",
        "get_user_info",
        "get_user_security",
        "get_user_security_group",
        "get_valid_combo_list",
        "get_valuation_detail",
        "get_valuation_plate_stock_list",
        "get_warrant",
        "get_warrant_screen",
        "query_subscription",
        "request_combo_quotes",
        "request_history_event_contract_kline",
        "request_history_kline",
        "request_indicator_calc_async",
        "request_trading_days",
    }
)


def _public_methods(cls: type[Any]) -> set[str]:
    return {
        name
        for name in dir(cls)
        if not name.startswith("_") and inspect.isroutine(getattr(cls, name))
    }


def _assert_signatures_match(
    fake_callable: Callable[..., Any],
    real_callable: Callable[..., Any],
    *,
    drop_self_on_real: bool = False,
    label: str,
) -> None:
    fake_params = list(inspect.signature(fake_callable).parameters.values())
    real_params = list(inspect.signature(real_callable).parameters.values())
    if drop_self_on_real and real_params and real_params[0].name == "self":
        real_params = real_params[1:]

    assert [p.name for p in fake_params] == [p.name for p in real_params], (
        f"{label}: parameter names differ: {[p.name for p in fake_params]} vs "
        f"{[p.name for p in real_params]}"
    )
    assert [p.kind for p in fake_params] == [p.kind for p in real_params], (
        f"{label}: parameter kinds differ"
    )

    empty = inspect.Parameter.empty
    for f_param, r_param in zip(fake_params, real_params, strict=True):
        assert (f_param.default is empty) == (r_param.default is empty), (
            f"{label}.{f_param.name}: optionality mismatch"
        )
        if r_param.default is empty:
            continue
        if isinstance(r_param.default, list):
            # Fake uses None instead of mutable [] to satisfy Ruff B006.
            assert f_param.default is None or f_param.default == r_param.default, (
                f"{label}.{f_param.name}: unexpected default {f_param.default!r}"
            )
        elif f_param.name == "reason":
            # SDK defaults reason=CloseReason.Close (enum); fake accepts any default.
            assert f_param.default is not empty
        else:
            assert f_param.default == r_param.default, (
                f"{label}.{f_param.name}: default {f_param.default!r} != {r_param.default!r}"
            )


def _extract_probe_call_sites() -> list[tuple[str, str, list[str]]]:
    tree = ast.parse(PROBE_PATH.read_text(encoding="utf-8"), filename=str(PROBE_PATH))
    probe_cls = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Probe"
    )
    sites: list[tuple[str, str, list[str]]] = []
    for node in ast.walk(probe_cls):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "self"
            and node.func.attr == "call"
        ):
            assert len(node.args) >= 3
            target_node = node.args[1]
            api_node = node.args[2]
            assert isinstance(target_node, ast.Attribute)
            assert isinstance(api_node, ast.Constant) and isinstance(api_node.value, str)
            assert len(node.args) == 3, f"unexpected positional args at line {node.lineno}"
            kw_names = [kw.arg for kw in node.keywords if kw.arg is not None]
            assert len(kw_names) == len(node.keywords), f"**kwargs unpacking at line {node.lineno}"
            sites.append((target_node.attr, api_node.value, kw_names))
    return sites


def test_probe_sdk_symbols_and_enums(real_sdk: ModuleType) -> None:
    fake_sdk = fake_moomoo.make_fake_sdk()

    assert real_sdk.RET_OK == fake_sdk.RET_OK == 0
    assert real_sdk.RET_ERROR == fake_sdk.RET_ERROR == -1
    assert real_sdk.TrdEnv.REAL == fake_sdk.TrdEnv.REAL == "REAL"
    assert real_sdk.TrdEnv.SIMULATE == fake_sdk.TrdEnv.SIMULATE == "SIMULATE"
    assert real_sdk.Currency.USD == fake_sdk.Currency.USD == "USD"
    assert real_sdk.Currency.MYR == fake_sdk.Currency.MYR == "MYR"
    assert real_sdk.TrdMarket.NONE == fake_sdk.TrdMarket.NONE == "N/A"
    assert real_sdk.TrdMarket.US == fake_sdk.TrdMarket.US == "US"
    assert real_sdk.SecurityFirm.NONE == fake_sdk.SecurityFirm.NONE == "N/A"
    assert real_sdk.SecurityFirm.FUTUMY == fake_sdk.SecurityFirm.FUTUMY == "FUTUMY"
    assert real_sdk.OrderType.MARKET == fake_sdk.OrderType.MARKET == "MARKET"
    assert real_sdk.OrderType.NORMAL == fake_sdk.OrderType.NORMAL == "NORMAL"
    assert real_sdk.Session.NONE == fake_sdk.Session.NONE == "N/A"
    assert real_sdk.Session.RTH == fake_sdk.Session.RTH == "RTH"
    assert real_sdk.TradeDateMarket.US == fake_sdk.TradeDateMarket.US == "US"

    for method_name in ("set_all_thread_daemon", "set_init_rsa_file", "enable_proto_encrypt"):
        real_fn = getattr(real_sdk.SysConfig, method_name)
        fake_fn = getattr(fake_sdk.SysConfig, method_name)
        _assert_signatures_match(fake_fn, real_fn, label=f"SysConfig.{method_name}")


def test_probe_constructors_and_call_sites_match_real_sdk(
    real_sdk: ModuleType, probe_module: ModuleType
) -> None:
    inspect.signature(real_sdk.OpenQuoteContext).bind(host="127.0.0.1", port=11111)
    inspect.signature(real_sdk.OpenSecTradeContext).bind(
        filter_trdmarket=real_sdk.TrdMarket.NONE,
        host="127.0.0.1",
        port=11111,
        security_firm=real_sdk.SecurityFirm.NONE,
    )

    inspect.signature(real_sdk.SysConfig.set_all_thread_daemon).bind(True)
    inspect.signature(real_sdk.SysConfig.set_init_rsa_file).bind("key.pem")
    inspect.signature(real_sdk.SysConfig.enable_proto_encrypt).bind(True)

    for cls in (real_sdk.OpenQuoteContext, real_sdk.OpenSecTradeContext):
        inspect.signature(cls.set_sync_query_connect_timeout).bind(None, 20)
        inspect.signature(cls.close).bind(None)

    for method_name in probe_module.READ_ONLY_TRADE_CALLS:
        assert inspect.isroutine(getattr(real_sdk.OpenSecTradeContext, method_name))
    for method_name in probe_module.READ_ONLY_QUOTE_CALLS:
        assert inspect.isroutine(getattr(real_sdk.OpenQuoteContext, method_name))

    sites = _extract_probe_call_sites()
    assert len(sites) >= 14
    for target, api, kw_names in sites:
        cls = real_sdk.OpenQuoteContext if target == "quote" else real_sdk.OpenSecTradeContext
        method = getattr(cls, api)
        sig = inspect.signature(method)
        sig.bind(None, **{name: object() for name in kw_names})


def test_fake_context_signatures_match_real_sdk(real_sdk: ModuleType) -> None:
    fake_sdk = fake_moomoo.make_fake_sdk()
    _assert_signatures_match(
        fake_sdk.OpenQuoteContext,
        real_sdk.OpenQuoteContext,
        label="OpenQuoteContext.__init__",
    )
    _assert_signatures_match(
        fake_sdk.OpenSecTradeContext,
        real_sdk.OpenSecTradeContext,
        label="OpenSecTradeContext.__init__",
    )

    trade_forbidden = set(fake_moomoo.ORDER_CHANGING_TRADE_CALLS)
    quote_forbidden = set(fake_moomoo.STATE_CHANGING_QUOTE_CALLS)

    for name in sorted(_public_methods(fake_moomoo.FakeTradeContext)):
        if name in trade_forbidden:
            assert inspect.isroutine(getattr(real_sdk.OpenSecTradeContext, name))
            continue
        _assert_signatures_match(
            getattr(fake_moomoo.FakeTradeContext, name),
            getattr(real_sdk.OpenSecTradeContext, name),
            label=f"FakeTradeContext.{name}",
        )

    for name in sorted(_public_methods(fake_moomoo.FakeQuoteContext)):
        if name in quote_forbidden:
            assert inspect.isroutine(getattr(real_sdk.OpenQuoteContext, name))
            continue
        _assert_signatures_match(
            getattr(fake_moomoo.FakeQuoteContext, name),
            getattr(real_sdk.OpenQuoteContext, name),
            label=f"FakeQuoteContext.{name}",
        )


def test_open_sec_trade_context_public_method_classification(
    real_sdk: ModuleType, probe_module: ModuleType
) -> None:
    actual = _public_methods(real_sdk.OpenSecTradeContext)

    assert TRADE_READ_ONLY_METHODS.isdisjoint(TRADE_ORDER_OR_STATE_CHANGING_METHODS)
    assert TRADE_READ_ONLY_METHODS.isdisjoint(TRADE_INFRASTRUCTURE_METHODS)
    assert TRADE_ORDER_OR_STATE_CHANGING_METHODS.isdisjoint(TRADE_INFRASTRUCTURE_METHODS)

    classified = (
        TRADE_READ_ONLY_METHODS
        | TRADE_ORDER_OR_STATE_CHANGING_METHODS
        | TRADE_INFRASTRUCTURE_METHODS
    )
    assert actual == classified, (
        f"SDK drift on OpenSecTradeContext: "
        f"added={sorted(actual - classified)}, removed={sorted(classified - actual)}"
    )
    assert probe_module.READ_ONLY_TRADE_CALLS.issubset(TRADE_READ_ONLY_METHODS | {"close"})
    assert probe_module.READ_ONLY_TRADE_CALLS.isdisjoint(TRADE_ORDER_OR_STATE_CHANGING_METHODS)


def test_open_quote_context_public_method_classification(
    real_sdk: ModuleType, probe_module: ModuleType
) -> None:
    actual = _public_methods(real_sdk.OpenQuoteContext)

    assert QUOTE_READ_ONLY_METHODS.isdisjoint(QUOTE_STATE_CHANGING_METHODS)
    assert QUOTE_READ_ONLY_METHODS.isdisjoint(QUOTE_INFRASTRUCTURE_METHODS)
    assert QUOTE_STATE_CHANGING_METHODS.isdisjoint(QUOTE_INFRASTRUCTURE_METHODS)

    classified = (
        QUOTE_READ_ONLY_METHODS | QUOTE_STATE_CHANGING_METHODS | QUOTE_INFRASTRUCTURE_METHODS
    )
    assert actual == classified, (
        f"SDK drift on OpenQuoteContext: "
        f"added={sorted(actual - classified)}, removed={sorted(classified - actual)}"
    )
    assert probe_module.READ_ONLY_QUOTE_CALLS.issubset(QUOTE_READ_ONLY_METHODS | {"close"})
    assert probe_module.READ_ONLY_QUOTE_CALLS.isdisjoint(QUOTE_STATE_CHANGING_METHODS)
