"""Invariant tests proving `scripts/probe_opend.py` is strictly read-only.

Verifies four defenses in depth:
1. `READ_ONLY_TRADE_CALLS` and `READ_ONLY_QUOTE_CALLS` match the exact reviewed sets.
2. Source/AST/token scan shows no forbidden SDK mutating methods or wrappers.
3. Every `Probe` `self.call(...)` site passes a literal allowlisted method on the matching
   proxy, and no direct mutating calls exist anywhere in the probe.
4. `ReadOnlyProxy` resolves allowlisted methods and raises `PermissionError` for every
   non-allowlisted attribute (including `hasattr` / `getattr(..., None)`).
"""

from __future__ import annotations

import ast
import io
import tokenize
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PROBE_PATH = REPO_ROOT / "scripts" / "probe_opend.py"

EXPECTED_READ_ONLY_TRADE_CALLS: frozenset[str] = frozenset(
    {
        "get_acc_list",
        "accinfo_query",
        "position_list_query",
        "order_list_query",
        "history_order_list_query",
        "order_fee_query",
        "acctradinginfo_query",
        "get_acc_cash_flow",
        "close",
    }
)

EXPECTED_READ_ONLY_QUOTE_CALLS: frozenset[str] = frozenset(
    {
        "get_global_state",
        "get_market_snapshot",
        "get_market_state",
        "request_trading_days",
        "close",
    }
)

FORBIDDEN_TRADE_METHODS: frozenset[str] = frozenset(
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

FORBIDDEN_QUOTE_METHODS: frozenset[str] = frozenset(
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

FORBIDDEN_SDK_WRAPPERS: frozenset[str] = frozenset(
    {
        "OpenFutureTradeContext",
        "OpenCryptoTradeContext",
        "OpenTradeContextBase",
        "PlaceOrder",
        "ModifyOrder",
        "CancelOrder",
        "UnlockTrade",
        "PlaceComboOrder",
        "TestCmd",
    }
)

FORBIDDEN_NAMES: frozenset[str] = (
    FORBIDDEN_TRADE_METHODS | FORBIDDEN_QUOTE_METHODS | FORBIDDEN_SDK_WRAPPERS
)


def _probe_source() -> str:
    return PROBE_PATH.read_text(encoding="utf-8")


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
        ):
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                ids.add(id(first.value))
    return ids


def _self_attr_name(node: ast.AST) -> str | None:
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    ):
        return node.attr
    return None


def _find_class(tree: ast.Module, name: str) -> ast.ClassDef:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise AssertionError(f"class {name} not found in {PROBE_PATH}")


def _find_function(parent: ast.Module | ast.ClassDef, name: str) -> ast.FunctionDef:
    for node in parent.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"function {name} not found in {PROBE_PATH}")


class _RecordingTarget:
    """Target with both allowlisted and forbidden SDK methods to prove proxy gating."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def _record(
        self, name: str, *args: Any, **kwargs: Any
    ) -> tuple[str, tuple[Any, ...], dict[str, Any]]:
        self.calls.append((name, args, kwargs))
        return (name, args, kwargs)


for _method_name in (
    EXPECTED_READ_ONLY_TRADE_CALLS
    | EXPECTED_READ_ONLY_QUOTE_CALLS
    | FORBIDDEN_TRADE_METHODS
    | FORBIDDEN_QUOTE_METHODS
    | {"set_sync_query_connect_timeout", "deal_list_query", "get_margin_ratio"}
):

    def _make_stub(name: str) -> Any:
        def _stub(self: _RecordingTarget, *args: Any, **kwargs: Any) -> Any:
            return self._record(name, *args, **kwargs)

        _stub.__name__ = name
        return _stub

    setattr(_RecordingTarget, _method_name, _make_stub(_method_name))


def test_allowlists_match_reviewed_sets(probe_module: ModuleType) -> None:
    trade_calls = probe_module.READ_ONLY_TRADE_CALLS
    quote_calls = probe_module.READ_ONLY_QUOTE_CALLS

    assert isinstance(trade_calls, frozenset)
    assert isinstance(quote_calls, frozenset)
    assert trade_calls == EXPECTED_READ_ONLY_TRADE_CALLS
    assert quote_calls == EXPECTED_READ_ONLY_QUOTE_CALLS
    assert trade_calls.isdisjoint(FORBIDDEN_NAMES)
    assert quote_calls.isdisjoint(FORBIDDEN_NAMES)


def test_probe_source_has_no_forbidden_sdk_names_or_imports() -> None:
    source = _probe_source()
    tree = ast.parse(source, filename=str(PROBE_PATH))
    docstring_ids = _docstring_node_ids(tree)

    moomoo_import_lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name not in FORBIDDEN_NAMES, f"forbidden import {alias.name}"
                if alias.name == "moomoo" or alias.name.startswith("moomoo."):
                    assert alias.name == "moomoo", f"unexpected submodule import {alias.name}"
                    moomoo_import_lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            assert not (module == "moomoo" or module.startswith("moomoo.")), (
                f"forbidden from-import from {module}"
            )
            for alias in node.names:
                assert alias.name not in FORBIDDEN_NAMES, f"forbidden imported name {alias.name}"
        elif isinstance(node, ast.Attribute):
            assert node.attr not in FORBIDDEN_NAMES, f"forbidden attribute .{node.attr}"
        elif isinstance(node, ast.Name):
            assert node.id not in FORBIDDEN_NAMES, f"forbidden identifier {node.id}"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            assert node.name not in FORBIDDEN_NAMES, f"forbidden definition {node.name}"
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstring_ids
        ):
            assert node.value not in FORBIDDEN_NAMES, (
                f"forbidden string literal {node.value!r} at line {node.lineno}"
            )

    load_sdk_fn = _find_function(tree, "load_sdk")
    load_sdk_moomoo_lines = [
        n.lineno
        for n in ast.walk(load_sdk_fn)
        if isinstance(n, ast.Import) and any(a.name == "moomoo" for a in n.names)
    ]
    assert moomoo_import_lines == load_sdk_moomoo_lines
    assert len(moomoo_import_lines) == 1

    name_tokens = [
        tok.string
        for tok in tokenize.generate_tokens(io.StringIO(source).readline)
        if tok.type == tokenize.NAME and tok.string in FORBIDDEN_NAMES
    ]
    assert not name_tokens, f"forbidden token(s): {name_tokens}"


def test_probe_call_sites_only_use_verified_allowlisted_methods(
    probe_module: ModuleType,
) -> None:
    source = _probe_source()
    tree = ast.parse(source, filename=str(PROBE_PATH))
    probe_cls = _find_class(tree, "Probe")

    call_sites: list[tuple[int, str, str]] = []
    for method in probe_cls.body:
        if not isinstance(method, ast.FunctionDef):
            continue
        for node in ast.walk(method):
            if not isinstance(node, ast.Call):
                continue

            # No direct self.quote.<method>(...) or self.trade.<method>(...) calls in Probe.
            if isinstance(node.func, ast.Attribute):
                owner_attr = _self_attr_name(node.func.value)
                assert owner_attr not in ("quote", "trade"), (
                    f"direct call on self.{owner_attr}.{node.func.attr} at line {node.lineno}"
                )

            if _self_attr_name(node.func) != "call":
                continue

            kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}
            target_node = node.args[1] if len(node.args) >= 2 else kw_map.get("target")
            api_node = node.args[2] if len(node.args) >= 3 else kw_map.get("api")
            assert target_node is not None and api_node is not None, (
                f"malformed self.call at line {node.lineno}"
            )

            target_name = _self_attr_name(target_node)
            assert target_name in ("quote", "trade"), (
                f"self.call target must be self.quote or self.trade at line {node.lineno}"
            )
            assert isinstance(api_node, ast.Constant) and isinstance(api_node.value, str), (
                f"self.call api must be a string literal at line {node.lineno}"
            )

            api_name = api_node.value
            if target_name == "quote":
                assert api_name in EXPECTED_READ_ONLY_QUOTE_CALLS, (
                    f"{api_name!r} not in READ_ONLY_QUOTE_CALLS at line {node.lineno}"
                )
            else:
                assert api_name in EXPECTED_READ_ONLY_TRADE_CALLS, (
                    f"{api_name!r} not in READ_ONLY_TRADE_CALLS at line {node.lineno}"
                )
            call_sites.append((node.lineno, target_name, api_name))

    # P1-P10 make at least one query call per step (P5 makes 2, P7 makes 2).
    assert len(call_sites) >= 14
    called_quote = {api for _, target, api in call_sites if target == "quote"}
    called_trade = {api for _, target, api in call_sites if target == "trade"}
    assert called_quote == EXPECTED_READ_ONLY_QUOTE_CALLS - {"close"}
    assert called_trade == EXPECTED_READ_ONLY_TRADE_CALLS - {"close"}

    # Every STEPS entry resolves to an actual method on Probe and not a forbidden name.
    for _, _, step_method in probe_module.STEPS:
        assert step_method not in FORBIDDEN_NAMES
        assert callable(getattr(probe_module.Probe, step_method))

    # run_probe must wrap both raw contexts in ReadOnlyProxy with the two allowlists.
    run_probe_fn = _find_function(tree, "run_probe")
    proxy_args: list[tuple[str, str]] = []
    for node in ast.walk(run_probe_fn):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "ReadOnlyProxy"
            and len(node.args) >= 3
            and isinstance(node.args[1], ast.Name)
            and isinstance(node.args[2], ast.Constant)
            and isinstance(node.args[2].value, str)
        ):
            proxy_args.append((node.args[1].id, node.args[2].value))
    assert set(proxy_args) == {
        ("READ_ONLY_QUOTE_CALLS", "quote"),
        ("READ_ONLY_TRADE_CALLS", "trade"),
    }


def test_readonly_proxy_allows_only_allowlisted_methods(probe_module: ModuleType) -> None:
    trade_target = _RecordingTarget()
    quote_target = _RecordingTarget()
    trade_proxy = probe_module.ReadOnlyProxy(
        trade_target, probe_module.READ_ONLY_TRADE_CALLS, "trade"
    )
    quote_proxy = probe_module.ReadOnlyProxy(
        quote_target, probe_module.READ_ONLY_QUOTE_CALLS, "quote"
    )

    for name in sorted(EXPECTED_READ_ONLY_TRADE_CALLS):
        fn = getattr(trade_proxy, name)
        assert callable(fn)
        result = fn("arg1", kw=2)
        assert result == (name, ("arg1",), {"kw": 2})

    for name in sorted(EXPECTED_READ_ONLY_QUOTE_CALLS):
        fn = getattr(quote_proxy, name)
        assert callable(fn)
        result = fn("arg1", kw=2)
        assert result == (name, ("arg1",), {"kw": 2})

    trade_target.calls.clear()
    quote_target.calls.clear()

    blocked_for_trade = (
        FORBIDDEN_TRADE_METHODS
        | FORBIDDEN_QUOTE_METHODS
        | (EXPECTED_READ_ONLY_QUOTE_CALLS - {"close"})
        | {"set_sync_query_connect_timeout", "deal_list_query", "get_margin_ratio", "nonexistent"}
    )
    for name in sorted(blocked_for_trade):
        with pytest.raises(PermissionError, match="read-only list"):
            getattr(trade_proxy, name)
        with pytest.raises(PermissionError, match="read-only list"):
            getattr(trade_proxy, name, None)
        with pytest.raises(PermissionError, match="read-only list"):
            hasattr(trade_proxy, name)

    blocked_for_quote = (
        FORBIDDEN_QUOTE_METHODS
        | FORBIDDEN_TRADE_METHODS
        | (EXPECTED_READ_ONLY_TRADE_CALLS - {"close"})
        | {"set_sync_query_connect_timeout", "nonexistent"}
    )
    for name in sorted(blocked_for_quote):
        with pytest.raises(PermissionError, match="read-only list"):
            getattr(quote_proxy, name)
        with pytest.raises(PermissionError, match="read-only list"):
            getattr(quote_proxy, name, None)
        with pytest.raises(PermissionError, match="read-only list"):
            hasattr(quote_proxy, name)

    assert trade_target.calls == []
    assert quote_target.calls == []
