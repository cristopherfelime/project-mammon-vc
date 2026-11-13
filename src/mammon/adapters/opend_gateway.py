"""`BrokerPort` against Moomoo OpenD. The only module that imports the broker SDK (plan 6.1).

Money-critical. Read the safety layers before changing anything here:

1. The SDK contexts sit behind `_Allowlisted`, which lets through the query methods named
   in `QUOTE_CALLS` and `TRADE_READ_CALLS`, the two privileged ones in
   `TRADE_PRIVILEGED_CALLS`, and two set-up calls. Everything else the SDK offers,
   including its generic command passthrough (finding F10) and every way to change or
   cancel an order, raises PermissionError without reaching the SDK. No such method is
   named in this file (invariant I1 scans for them).
2. `unlock`, `lock` and `place_market_buy` raise StageError before any SDK call unless the
   stage is LIVE_API (plan 6.2, invariant I3). `unlock` and `place_market_buy` also need
   the armed file and the trade password.
3. `place_market_buy` trusts nothing it is handed. It validates the intent again as a
   plain `OrderIntent` (a forged side, ticker or order type fails here, invariants I1 and
   I2), holds the leg to the configured cycle cap (A9, I8), requires the API channel and
   the capability facts in the ledger (6.2: canary only while `fractional_api` is
   unknown), and checks the account against the one it resolved itself. The leg must be
   for today's New York session date and must be in the ledger, unchanged and still
   PENDING (A14, I5): only an intent written after the gates and the approval is sent.
   Just before
   sending it reads the market: the ETF must be in AFTERNOON (I7), the quote at most 15 s
   old, the ask within 1% of the brief, and the quantity at that ask must cost no more than
   the target plus 1% and the cap, so a wrong ask upstream cannot become a large order.
   It reads the broker's order list too, which survives a restart: a remark already there
   is never sent again (A14), another Mammon cycle's order the same day refuses this one
   (I8), and the cycle's orders may not exceed three legs or the cap. The order sent is
   built from the validated intent only: BUY, MARKET, regular session, DAY.
4. An error answer to `place_order` is a refusal only when the broker's order list shows
   no order with that remark and the error is not about the connection; otherwise the
   order's state is unknown (BrokerUnavailable) and the workflow must reconcile first.
5. Every broker number goes through `domain.money.to_decimal`: the SDK's 'N/A' text (F1),
   NaN and numpy floats (F13) become a SchemaDrift instead of a wrong figure.
6. OpenD is checked with a short TCP connection before a context is built, and contexts
   are built on a helper thread with a deadline, because the SDK retries for ever (F5).
   A handshake given up on is closed when it finishes late. Importing the SDK replaces
   the Ctrl-C handler; `load_sdk` puts it back (F6).
7. Messages never carry an account number: runs of five or more digits are masked.

Calls are blocking. Workflows call them through `asyncio.to_thread`; one lock serialises
them, because the SDK contexts are not documented as thread-safe.
"""

from __future__ import annotations

import contextlib
import re
import signal
import socket
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Final, Protocol
from zoneinfo import ZoneInfo

from mammon.config.settings import Settings
from mammon.domain.contracts import (
    API_REMARK_PREFIX,
    MAX_LEGS,
    TRADE_UNIVERSE,
    ContractViolation,
    ExecChannel,
    OrderIntent,
)
from mammon.domain.gates import LIVE_MARKET_STATE
from mammon.domain.money import CENT, ZERO, NotANumber, to_decimal
from mammon.ports.broker import (
    AccountRef,
    BrokerHealth,
    BrokerOrder,
    CashFlow,
    FeeBreakdown,
    FeeItem,
    Quote,
    RawCashState,
    RawPosition,
    TradingDayInfo,
    TradingDayKind,
)
from mammon.ports.errors import (
    AccountMismatch,
    BrokerUnavailable,
    OrderRejected,
    PortError,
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

# --- what may reach the SDK -------------------------------------------------------------

QUOTE_CALLS: Final[frozenset[str]] = frozenset(
    {"get_global_state", "get_market_snapshot", "get_market_state", "request_trading_days"}
)
TRADE_READ_CALLS: Final[frozenset[str]] = frozenset(
    {
        "get_acc_list",
        "accinfo_query",
        "position_list_query",
        "order_list_query",
        "history_order_list_query",
        "order_fee_query",
        "acctradinginfo_query",
        "get_acc_cash_flow",
    }
)
# Reached only from unlock, lock and place_market_buy, after the stage check.
TRADE_PRIVILEGED_CALLS: Final[frozenset[str]] = frozenset({"unlock_trade", "place_order"})
SETUP_CALLS: Final[frozenset[str]] = frozenset({"set_sync_query_connect_timeout", "close"})

# --- limits -----------------------------------------------------------------------------

CANARY_MAX_USD: Final = Decimal("25.00")  # plan 6.2: one leg, at most USD 25
MAX_QUOTE_AGE_S: Final = 15  # plan 6.14: gates run on quotes no older than 15 s
MAX_ASK_MOVE: Final = Decimal("0.01")  # plan 6.13/6.14: the 1% rule against the brief
TCP_CHECK_TIMEOUT_S: Final = 3.0
OPEN_TIMEOUT_S: Final = 25.0
QUERY_TIMEOUT_S: Final = 20
# Seconds between two calls of one API, inside OpenD's limits (plan 4.1: most trade
# queries 10 per 30 s, cash flow 20 per 30 s, snapshot 60 per 30 s).
MIN_INTERVAL_S: Final[Mapping[str, float]] = {
    "accinfo_query": 3.2,
    "position_list_query": 3.2,
    "order_list_query": 3.2,
    "history_order_list_query": 3.2,
    "order_fee_query": 3.2,
    "acctradinginfo_query": 3.2,
    "get_acc_cash_flow": 1.6,
    "get_market_snapshot": 0.6,
    "get_market_state": 0.6,
    "request_trading_days": 0.6,
    "unlock_trade": 3.2,
    "place_order": 1.0,
}

NEW_YORK: Final = ZoneInfo("America/New_York")
# Zone of a quote's `update_time`, by market prefix (API documentation: exchange time).
QUOTE_ZONES: Final[Mapping[str, ZoneInfo]] = {
    "US": NEW_YORK,
    "MY": ZoneInfo("Asia/Kuala_Lumpur"),
    "HK": ZoneInfo("Asia/Hong_Kong"),
    "SG": ZoneInfo("Asia/Singapore"),
}
_QUOTE_TIME_FORMATS: Final = ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S")
_DAY_KINDS: Final[Mapping[str, TradingDayKind]] = {
    "WHOLE": TradingDayKind.WHOLE,
    "MORNING": TradingDayKind.MORNING,
    "AFTERNOON": TradingDayKind.AFTERNOON,
}
# Words in a broker refusal that point at the quantity: the API channel then hands the
# remaining legs to a manual card (plan 6.14).
# Kept narrow on purpose (review finding M1): "insufficient buying power: max buyable shares
# 0" is a refusal for cash, and must not switch the API channel off for good.
_QUANTITY_WORDS: Final = ("fraction", "decimal", "precision", "lot size")
# Words in a failure that mean the request may have reached the broker and the answer was
# lost (the SDK returns these as an error, not as an exception): the order's fate is unknown.
_TRANSPORT_WORDS: Final = (
    "packeterr",
    "timeout",
    "timed out",
    "disconnect",
    "connection",
    "closed",
    "unpack",
    "network",
    # A reply the SDK failed to read comes back as the text of a Python error (finding L-a).
    "exception",
    "attribute",
    "nonetype",
    "traceback",
)
# Statuses with which the broker lists an order it refused (plan 6.14's terminal list).
_REFUSED_STATUSES: Final = frozenset({"FAILED", "SUBMIT_FAILED", "DISABLED", "DELETED"})
_MISSING: Final = "N/A"


class LedgerView(Protocol):
    """What the gateway reads from the ledger. `RepoPort` provides both methods.

    The capability facts decide the canary (plan 6.2); the stored intents are the only
    legs the gateway will send (amendment A14, review finding M4).
    """

    def get_fact(self, key: str) -> str | None: ...

    def intents(self, cycle_id: str) -> Sequence[TrackedIntent]: ...


def mask_digits(text: object) -> str:
    """The text with every run of five or more digits cut to its last four."""
    return re.sub(r"\d{5,}", lambda match: "…" + match.group()[-4:], str(text))


def load_sdk() -> Any:
    """Import the broker SDK and keep Ctrl-C working (finding F6).

    On import the SDK replaces the Ctrl-C handler with one that ends the process at once,
    which would skip every `finally`, including the one that locks trading again.
    """
    previous = signal.getsignal(signal.SIGINT)
    import moomoo

    with contextlib.suppress(ValueError, TypeError):  # not the main thread, or no handler
        signal.signal(signal.SIGINT, previous)
    return moomoo


def tcp_reachable(host: str, port: int, timeout: float = TCP_CHECK_TIMEOUT_S) -> str | None:
    """None when something listens on host:port, otherwise why not (finding F5)."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return None
    except OSError as error:
        return type(error).__name__


class _Allowlisted:
    """Lets through the named methods of an SDK context and nothing else."""

    __slots__ = ("_allowed", "_label", "_target")

    def __init__(self, target: Any, allowed: frozenset[str], label: str) -> None:
        self._target = target
        self._allowed = allowed
        self._label = label

    def __getattr__(self, name: str) -> Any:
        if name not in self._allowed:
            # PermissionError, not AttributeError: hasattr() must not swallow a refusal.
            raise PermissionError(f"{self._label}.{name} is not allowed by the gateway")
        return getattr(self._target, name)


class _Pacer:
    def __init__(self, sleep: Callable[[float], None], clock: Callable[[], float]) -> None:
        self._sleep = sleep
        self._clock = clock
        self._last: dict[str, float] = {}

    def wait(self, api: str) -> None:
        last = self._last.get(api)
        if last is not None:
            remaining = MIN_INTERVAL_S.get(api, 0.3) - (self._clock() - last)
            if remaining > 0:
                self._sleep(remaining)
        self._last[api] = self._clock()


def _system_now() -> datetime:
    return datetime.now(UTC)


# --- reading SDK answers ------------------------------------------------------------------


def _records(data: object, api: str) -> list[dict[str, Any]]:
    to_dict = getattr(data, "to_dict", None)
    if callable(to_dict):
        return [dict(row) for row in to_dict("records")]
    if isinstance(data, list) and all(isinstance(row, Mapping) for row in data):
        return [dict(row) for row in data]
    raise SchemaDrift(f"{api} returned {type(data).__name__}, not a table")


def _number(row: Mapping[str, Any], field: str, what: str) -> Decimal:
    if field not in row:
        raise SchemaDrift(f"{what}: the field {field} is missing")
    try:
        return to_decimal(row[field])
    except NotANumber:
        raise SchemaDrift(f"{what}: the field {field} is not a finite number") from None


def _optional_number(row: Mapping[str, Any], field: str, what: str) -> Decimal | None:
    value = row.get(field)
    if value is None or (isinstance(value, str) and value.strip() in ("", _MISSING)):
        return None
    return _number(row, field, what)


def _text(row: Mapping[str, Any], field: str) -> str:
    value = row.get(field)
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text in (_MISSING, "nan", "None") else text


def _flag(value: object) -> bool:
    return value is True or str(value).strip().lower() in ("true", "1")


def _markets(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    if isinstance(value, Iterable):
        return tuple(str(part) for part in value)
    return ()


def _quote_time(code: str, text: str) -> datetime | None:
    zone = QUOTE_ZONES.get(code.split(".", 1)[0])
    if zone is None:
        return None
    for layout in _QUOTE_TIME_FORMATS:
        try:
            local = datetime.strptime(text, layout)  # noqa: DTZ007 - the zone is set below
        except ValueError:
            continue
        return local.replace(tzinfo=zone).astimezone(UTC)
    return None


def _mentions_quantity(message: str) -> bool:
    lowered = message.lower()
    return any(word in lowered for word in _QUANTITY_WORDS)


def is_fractional_refusal(message: str) -> bool:
    """True when a broker refusal concerns fractional quantities (plan 6.14)."""
    return _mentions_quantity(message)


def _mentions_transport(message: str) -> bool:
    lowered = message.lower()
    return any(word in lowered for word in _TRANSPORT_WORDS)


def revalidated_intent(intent: OrderIntent) -> OrderIntent:
    """The intent validated again as a plain `OrderIntent` (review finding L2).

    Read field by field and validated by the base class, so neither `model_construct` nor a
    subclass that overrides a method can carry a forged field past the validators.
    """
    data = {name: getattr(intent, name) for name in OrderIntent.model_fields}
    leg = OrderIntent.model_validate(data)
    if type(leg) is not OrderIntent or leg.code not in TRADE_UNIVERSE or leg.side != "BUY":
        raise ContractViolation("the intent is not a plain market buy of the trade universe")
    return leg


# --- the gateway ------------------------------------------------------------------------


class OpenDGateway:
    """`BrokerPort` on OpenD. Build one per process; it opens its connections on first use."""

    def __init__(
        self,
        settings: Settings,
        *,
        ledger: LedgerView | None = None,
        sdk: Any = None,
        tcp_check: Callable[[str, int, float], str | None] = tcp_reachable,
        now_utc: Callable[[], datetime] = _system_now,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        open_timeout_s: float = OPEN_TIMEOUT_S,
    ) -> None:
        self._settings = settings
        self._ledger = ledger
        self._sdk = sdk
        self._tcp_check = tcp_check
        self._now = now_utc
        self._pacer = _Pacer(sleep, monotonic)
        self._open_timeout_s = open_timeout_s
        self._lock = threading.RLock()
        self._quote: _Allowlisted | None = None
        self._trade: _Allowlisted | None = None
        self._account: AccountRef | None = None
        self._unlocked = False
        self._pending_open: dict[str, threading.Thread] = {}
        # Legs sent by this gateway, by (cycle id, ticker), and dollars sent per cycle.
        # A leg is entered before its call, so even a call that fails is never repeated.
        # Across restarts the broker's own order list is checked as well (`_send_checks`).
        self._sent: set[tuple[str, str]] = set()
        self._sent_usd: dict[str, Decimal] = {}

    # --- connection -------------------------------------------------------------------

    def _sdk_module(self) -> Any:
        if self._sdk is None:
            self._sdk = load_sdk()
        return self._sdk

    def _contexts(self) -> tuple[_Allowlisted, _Allowlisted]:
        with self._lock:
            if self._quote is not None and self._trade is not None:
                return self._quote, self._trade
            host, port = self._settings.moomoo_host, self._settings.moomoo_port
            reason = self._tcp_check(host, port, TCP_CHECK_TIMEOUT_S)
            if reason is not None:
                raise BrokerUnavailable(f"OpenD does not answer on port {port}: {reason}")
            sdk = self._sdk_module()
            sdk.SysConfig.set_all_thread_daemon(True)
            key = self._settings.rsa_key_path
            if key is not None:  # optional on 127.0.0.1 (probe P1); required elsewhere
                if not key.is_file():
                    raise BrokerUnavailable("RSA_KEY_PATH does not point to a file")
                sdk.SysConfig.set_init_rsa_file(str(key))
                sdk.SysConfig.enable_proto_encrypt(True)
            quote = self._open(lambda: sdk.OpenQuoteContext(host=host, port=port), "quote")
            try:
                trade = self._open(
                    lambda: sdk.OpenSecTradeContext(
                        filter_trdmarket=sdk.TrdMarket.NONE,
                        host=host,
                        port=port,
                        security_firm=sdk.SecurityFirm.FUTUMY,
                    ),
                    "trade",
                )
            except BaseException:
                quote.close()
                raise
            for context in (quote, trade):
                context.set_sync_query_connect_timeout(QUERY_TIMEOUT_S)
            self._quote = _Allowlisted(quote, QUOTE_CALLS | SETUP_CALLS, "quote")
            self._trade = _Allowlisted(
                trade, TRADE_READ_CALLS | TRADE_PRIVILEGED_CALLS | SETUP_CALLS, "trade"
            )
            return self._quote, self._trade

    def _open(self, factory: Callable[[], Any], what: str) -> Any:
        """Build a context on a helper thread, giving up after a deadline (finding F5).

        A handshake given up on may still finish later: the helper then closes what it
        opened. While it is still running, no second attempt is started, so a hanging
        OpenD cannot pile up threads and connections.
        """
        pending = self._pending_open.get(what)
        if pending is not None and pending.is_alive():
            raise BrokerUnavailable(f"an earlier {what} handshake with OpenD is still pending")
        box: dict[str, Any] = {}
        guard = threading.Lock()

        def run() -> None:
            try:
                context = factory()
            except Exception as error:
                with guard:
                    box["error"] = error
                return
            with guard:
                if box.get("abandoned"):
                    with contextlib.suppress(Exception):
                        context.close()
                    return
                box["context"] = context

        worker = threading.Thread(target=run, name=f"opend-open-{what}", daemon=True)
        worker.start()
        worker.join(self._open_timeout_s)
        with guard:
            if "error" in box:
                raise BrokerUnavailable(
                    mask_digits(f"could not open the {what} connection: {box['error']}")
                ) from None
            if "context" not in box:
                box["abandoned"] = True
                self._pending_open[what] = worker
                raise BrokerUnavailable(
                    f"the {what} handshake did not finish in {self._open_timeout_s:.0f} s; "
                    "OpenD may still be logging in, or RSA_KEY_PATH does not match OpenD.xml"
                )
            self._pending_open.pop(what, None)
            return box["context"]

    def close(self) -> None:
        with self._lock:
            for context in (self._quote, self._trade):
                if context is not None:
                    with contextlib.suppress(Exception):
                        context.close()
            self._quote = self._trade = None
            self._unlocked = False

    def _call(self, context: _Allowlisted, api: str, **kwargs: Any) -> Any:
        """One SDK query. A refusal or a failure becomes BrokerUnavailable, masked."""
        if api in TRADE_PRIVILEGED_CALLS:  # reached only through unlock, lock, place_market_buy
            raise PermissionError(f"{api} is not a query")
        with self._lock:
            method = getattr(context, api)  # PermissionError for anything not allowlisted
            self._pacer.wait(api)
            try:
                ret, data = method(**kwargs)
            except Exception as error:
                raise BrokerUnavailable(
                    mask_digits(f"{api} failed: {type(error).__name__}: {error}")
                ) from None
            if ret != self._sdk_module().RET_OK:
                raise BrokerUnavailable(mask_digits(f"{api} was refused: {data}"))
            return data

    # --- reads --------------------------------------------------------------------------

    def health(self) -> BrokerHealth:
        try:
            quote, _ = self._contexts()
            state = self._call(quote, "get_global_state")
            if not isinstance(state, Mapping):
                raise SchemaDrift("get_global_state did not return a mapping")
            stamp = _optional_number(state, "timestamp", "global state")
            return BrokerHealth(
                reachable=True,
                quote_logged_in=_flag(state.get("qot_logined")),
                trade_logged_in=_flag(state.get("trd_logined")),
                program_status=_text(state, "program_status_type") or "UNKNOWN",
                opend_version=_text(state, "server_ver") or "UNKNOWN",
                server_time_utc=None
                if stamp is None
                else datetime.fromtimestamp(float(stamp), tz=UTC),
                us_market_state=_text(state, "market_us") or None,
            )
        except Exception as error:  # health() reports trouble; it never raises
            return BrokerHealth(
                reachable=False,
                quote_logged_in=False,
                trade_logged_in=False,
                program_status=mask_digits(type(error).__name__),
                opend_version="UNKNOWN",
                server_time_utc=None,
                us_market_state=None,
            )

    def resolve_account(self, suffix: str) -> AccountRef:
        if suffix != self._settings.acc_suffix:
            raise AccountMismatch("this build serves one account; the suffix does not match it")
        _, trade = self._contexts()
        rows = _records(self._call(trade, "get_acc_list"), "get_acc_list")
        matches = [
            row
            for row in rows
            if _text(row, "trd_env") == "REAL"
            and (
                _text(row, "uni_card_num").endswith(suffix)
                or _text(row, "card_num").endswith(suffix)
            )
        ]
        if len(matches) != 1:
            raise AccountMismatch(
                f"{len(matches)} real accounts have a card ending {suffix}; expected exactly one"
            )
        row = matches[0]
        status = _text(row, "acc_status")
        if status != "ACTIVE":
            raise AccountMismatch(
                f"the account ending {suffix} is {status or 'of unknown status'}, not ACTIVE"
            )
        firm = _text(row, "security_firm")
        if firm != "FUTUMY":
            raise AccountMismatch(f"the account ending {suffix} is at {firm or 'no broker'}")
        markets = _markets(row.get("trdmarket_auth"))
        if "US" not in markets:
            raise AccountMismatch(f"the account ending {suffix} has no US market right")
        try:
            acc_id = int(row["acc_id"])
        except (KeyError, TypeError, ValueError):
            raise SchemaDrift("get_acc_list: acc_id is missing or not a number") from None
        account = AccountRef(
            acc_id=acc_id,
            trd_env="REAL",
            acc_type=_text(row, "acc_type") or "UNKNOWN",
            security_firm=firm,
            card_suffix=suffix,
            markets=markets,
        )
        with self._lock:
            self._account = account
        return account

    def _checked(self, account: AccountRef) -> tuple[_Allowlisted, int]:
        """The trade context, after making sure `account` is the one this gateway resolved."""
        _, trade = self._contexts()
        with self._lock:
            known = self._account
        if known is None:
            known = self.resolve_account(self._settings.acc_suffix)
        if account != known:
            raise AccountMismatch("the account handed in is not the one the gateway resolved")
        return trade, known.acc_id

    def cash_state(self, account: AccountRef) -> RawCashState:
        trade, acc_id = self._checked(account)
        sdk = self._sdk_module()
        frames = {}
        for currency in (sdk.Currency.USD, sdk.Currency.MYR):
            rows = _records(
                self._call(
                    trade,
                    "accinfo_query",
                    trd_env=sdk.TrdEnv.REAL,
                    acc_id=acc_id,
                    refresh_cache=True,
                    currency=currency,
                ),
                "accinfo_query",
            )
            if len(rows) != 1:
                raise SchemaDrift(f"accinfo_query in {currency} returned {len(rows)} rows")
            reported = _text(rows[0], "currency")
            if reported and reported != str(currency):
                raise SchemaDrift(f"accinfo_query asked for {currency} but answered {reported}")
            frames[str(currency)] = rows[0]
        usd, myr = frames[str(sdk.Currency.USD)], frames[str(sdk.Currency.MYR)]
        what = "funds"
        return RawCashState(
            captured_at_utc=self._now(),
            power_usd=_number(usd, "power", what),
            total_assets_usd=_number(usd, "total_assets", what),
            total_assets_myr=_number(myr, "total_assets", what),
            net_cash_usd=_number(usd, "cash", what),
            us_cash=_number(usd, "us_cash", what),
            my_cash=_number(usd, "my_cash", what),
            my_avl_withdrawal_cash=_number(usd, "my_avl_withdrawal_cash", what),
            myr_net_cash_power=_number(usd, "myr_net_cash_power", what),
            frozen_cash_usd=_number(usd, "frozen_cash", what),
            interest_charged_amount_usd=_number(usd, "interest_charged_amount", what),
        )

    def positions(self, account: AccountRef) -> Sequence[RawPosition]:
        trade, acc_id = self._checked(account)
        sdk = self._sdk_module()
        rows = _records(
            self._call(
                trade,
                "position_list_query",
                trd_env=sdk.TrdEnv.REAL,
                acc_id=acc_id,
                refresh_cache=True,
            ),
            "position_list_query",
        )
        found = []
        for row in rows:
            code = _text(row, "code")
            what = f"position {code or '?'}"
            try:
                found.append(
                    RawPosition(
                        code=code,
                        qty=_number(row, "qty", what),
                        can_sell_qty=_number(row, "can_sell_qty", what),
                        average_cost=_optional_number(row, "average_cost", what),
                        diluted_cost=_optional_number(row, "diluted_cost", what),
                        nominal_price=_number(row, "nominal_price", what),
                        market_val=_number(row, "market_val", what),
                        currency=_text(row, "currency"),
                        position_side=_text(row, "position_side"),
                    )
                )
            except SchemaDrift:
                if code in TRADE_UNIVERSE:
                    raise  # the formulas need these rows: a halt
                # Another holding (the Malaysian watchlist, say) is telemetry only.
        return found

    def quotes(self, codes: Sequence[str]) -> Mapping[str, Quote]:
        wanted = list(dict.fromkeys(codes))
        if not wanted:
            return {}
        quote, _ = self._contexts()
        try:
            rows = _records(
                self._call(quote, "get_market_snapshot", code_list=wanted), "get_market_snapshot"
            )
        except BrokerUnavailable:
            # One code without a quote right fails the whole call (probe P5: the Malaysian
            # watchlist). Ask one by one and leave out the codes that fail.
            rows = []
            for code in wanted:
                with contextlib.suppress(BrokerUnavailable, SchemaDrift):
                    rows.extend(
                        _records(
                            self._call(quote, "get_market_snapshot", code_list=[code]),
                            "get_market_snapshot",
                        )
                    )
        found: dict[str, Quote] = {}
        for row in rows:
            parsed = self._parse_quote(row)
            if parsed is not None and parsed.code in wanted:
                found[parsed.code] = parsed
        if not found:
            raise QuotesUnavailable(f"no quote could be read for {', '.join(wanted)}")
        return found

    @staticmethod
    def _parse_quote(row: Mapping[str, Any]) -> Quote | None:
        """A quote, or None when a field is missing (a wait for that code, not a halt)."""
        code = _text(row, "code")
        stamp = _quote_time(code, _text(row, "update_time"))
        if not code or stamp is None:
            return None
        try:
            return Quote(
                code=code,
                bid=_number(row, "bid_price", code),
                ask=_number(row, "ask_price", code),
                last=_number(row, "last_price", code),
                prev_close=_number(row, "prev_close_price", code),
                quoted_at_utc=stamp,
                sec_status=_text(row, "sec_status") or "UNKNOWN",
            )
        except SchemaDrift:
            return None

    def market_state(self, codes: Sequence[str]) -> Mapping[str, str]:
        wanted = list(dict.fromkeys(codes))
        if not wanted:
            return {}
        quote, _ = self._contexts()
        rows = _records(self._call(quote, "get_market_state", code_list=wanted), "get_market_state")
        return {
            _text(row, "code"): _text(row, "market_state") or "UNKNOWN"
            for row in rows
            if _text(row, "code") in wanted
        }

    def trading_day(self, day_et: date) -> TradingDayInfo:
        quote, _ = self._contexts()
        sdk = self._sdk_module()
        text = day_et.isoformat()
        rows = self._trading_days(quote, sdk, text, text)
        for row in rows:
            if _text(row, "time")[:10] == text:
                kind = _DAY_KINDS.get(_text(row, "trade_date_type").upper())
                if kind is None:
                    raise SchemaDrift(
                        f"request_trading_days: unknown day type {_text(row, 'trade_date_type')!r}"
                    )
                return TradingDayInfo(day=day_et, kind=kind)
        # Absent. The broker publishes one year at a time (probe P6): a date in a year it
        # has not published yet is unknown, not closed.
        this_year = self._now().astimezone(NEW_YORK).year
        if day_et.year <= this_year:
            return TradingDayInfo(day=day_et, kind=TradingDayKind.CLOSED)
        published = self._trading_days(quote, sdk, f"{day_et.year}-01-01", text)
        kind = TradingDayKind.CLOSED if published else TradingDayKind.UNKNOWN
        return TradingDayInfo(day=day_et, kind=kind)

    def _trading_days(
        self, quote: _Allowlisted, sdk: Any, start: str, end: str
    ) -> list[dict[str, Any]]:
        data = self._call(
            quote, "request_trading_days", market=sdk.TradeDateMarket.US, start=start, end=end
        )
        return _records(data, "request_trading_days")

    def max_cash_buy(self, account: AccountRef, code: str, price: Decimal) -> Decimal | None:
        if code not in TRADE_UNIVERSE:
            raise ContractViolation(f"{code} is outside the trade universe")
        if price <= 0:
            raise ValueError("the price must be positive")
        trade, acc_id = self._checked(account)
        sdk = self._sdk_module()
        try:
            rows = _records(
                self._call(
                    trade,
                    "acctradinginfo_query",
                    order_type=sdk.OrderType.NORMAL,
                    code=code,
                    price=float(price),
                    trd_env=sdk.TrdEnv.REAL,
                    acc_id=acc_id,
                ),
                "acctradinginfo_query",
            )
        except BrokerUnavailable:
            return None  # advisory only (finding F9)
        if len(rows) != 1:
            return None
        return _optional_number(rows[0], "max_cash_buy", f"max cash buy {code}")

    def orders_today(self, account: AccountRef) -> Sequence[BrokerOrder]:
        trade, acc_id = self._checked(account)
        sdk = self._sdk_module()
        data = self._call(
            trade, "order_list_query", trd_env=sdk.TrdEnv.REAL, acc_id=acc_id, refresh_cache=True
        )
        return [self._order(row) for row in _records(data, "order_list_query")]

    def orders_between(
        self, account: AccountRef, first_day: date, last_day: date
    ) -> Sequence[BrokerOrder]:
        if first_day > last_day:
            raise ValueError("first_day is after last_day")
        trade, acc_id = self._checked(account)
        sdk = self._sdk_module()
        data = self._call(
            trade,
            "history_order_list_query",
            start=f"{first_day.isoformat()} 00:00:00",
            end=f"{last_day.isoformat()} 23:59:59",
            trd_env=sdk.TrdEnv.REAL,
            acc_id=acc_id,
        )
        return [self._order(row) for row in _records(data, "history_order_list_query")]

    @staticmethod
    def _order(row: Mapping[str, Any]) -> BrokerOrder:
        order_id = _text(row, "order_id")
        if not order_id:
            raise SchemaDrift("an order arrived without an order id")
        what = f"order …{order_id[-4:]}"
        return BrokerOrder(
            order_id=order_id,
            code=_text(row, "code"),
            side=_text(row, "trd_side"),
            order_type=_text(row, "order_type"),
            status=_text(row, "order_status"),
            qty=_number(row, "qty", what),
            dealt_qty=_number(row, "dealt_qty", what),
            dealt_avg_price=_number(row, "dealt_avg_price", what),
            amount=_optional_number(row, "amount", what),
            currency=_text(row, "currency"),
            created_raw=_text(row, "create_time"),
            updated_raw=_text(row, "updated_time"),
            remark=_text(row, "remark"),
            last_error=mask_digits(_text(row, "last_err_msg")),
        )

    def order_fees(
        self, account: AccountRef, order_ids: Sequence[str]
    ) -> Mapping[str, FeeBreakdown]:
        wanted = list(dict.fromkeys(order_ids))
        if not wanted:
            return {}
        trade, acc_id = self._checked(account)
        sdk = self._sdk_module()
        data = self._call(
            trade, "order_fee_query", order_id_list=wanted, trd_env=sdk.TrdEnv.REAL, acc_id=acc_id
        )
        found: dict[str, FeeBreakdown] = {}
        for row in _records(data, "order_fee_query"):
            order_id = _text(row, "order_id")
            what = f"fees of order …{order_id[-4:]}"
            total = _optional_number(row, "fee_amount", what)
            if order_id not in wanted or total is None:
                continue  # not ready yet: left out, as the port says
            items = []
            details = row.get("fee_details")
            for entry in details if isinstance(details, list | tuple) else ():
                if not isinstance(entry, list | tuple) or len(entry) != 2:
                    raise SchemaDrift(f"{what}: a fee item is not a (name, amount) pair")
                try:
                    amount = to_decimal(entry[1])
                except NotANumber:
                    raise SchemaDrift(f"{what}: a fee item is not a finite number") from None
                items.append(FeeItem(name=str(entry[0]), amount=amount))
            found[order_id] = FeeBreakdown(order_id=order_id, total=total, items=tuple(items))
        return found

    def cash_flows(self, account: AccountRef, clearing_day: date) -> Sequence[CashFlow]:
        trade, acc_id = self._checked(account)
        sdk = self._sdk_module()
        data = self._call(
            trade,
            "get_acc_cash_flow",
            clearing_date=clearing_day.isoformat(),
            trd_env=sdk.TrdEnv.REAL,
            acc_id=acc_id,
        )
        flows = []
        for row in _records(data, "get_acc_cash_flow"):
            what = "cash flow"
            direction = _text(row, "cashflow_direction").upper()
            amount = _number(row, "cashflow_amount", what)
            # The port's sign: positive in, negative out. The real account already signs
            # OUT entries negative (probe P9); the direction decides either way.
            if direction == "OUT":
                amount = -abs(amount)
            elif direction == "IN":
                amount = abs(amount)
            else:
                raise SchemaDrift(f"{what}: unknown direction {direction or 'missing'!r}")
            try:
                cleared = date.fromisoformat(_text(row, "clearing_date")[:10])
            except ValueError:
                raise SchemaDrift(f"{what}: clearing_date is not a date") from None
            settled_text = _text(row, "settlement_date")[:10]
            try:
                settled = date.fromisoformat(settled_text) if settled_text else None
            except ValueError:
                raise SchemaDrift(f"{what}: settlement_date is not a date") from None
            flows.append(
                CashFlow(
                    clearing_date=cleared,
                    settlement_date=settled,
                    currency=_text(row, "currency"),
                    kind=_text(row, "cashflow_type"),
                    direction=direction,
                    amount=amount,
                    remark=mask_digits(_text(row, "cashflow_remark")),
                )
            )
        return flows

    # --- privileged: LIVE_API only --------------------------------------------------------

    def _require_live_api(self, action: str) -> None:
        stage = self._settings.stage
        if not stage.may_place_orders:
            raise StageError(f"{action} needs stage LIVE_API; the stage is {stage.value}")

    def _require_armed(self, action: str) -> str:
        """The trade password hash, once the stage, the armed file and the password agree."""
        self._require_live_api(action)
        if not self._settings.live_api_armed_path.is_file():
            raise StageError(f"{action}: LIVE_API is not armed (the owner runs `mammon arm`)")
        secret = self._settings.trd_pwd_md5
        if secret is None:  # settings refuse this already; checked again on purpose
            raise StageError(f"{action}: no trade password is configured")
        return secret.get_secret_value()

    def unlock(self) -> None:
        password_md5 = self._require_armed("unlock")
        _, trade = self._contexts()
        with self._lock:
            self._pacer.wait("unlock_trade")
            try:
                ret, data = trade.unlock_trade(password_md5=password_md5, is_unlock=True)
            except Exception as error:
                raise BrokerUnavailable(
                    mask_digits(f"unlock failed: {type(error).__name__}")
                ) from None
            if ret != self._sdk_module().RET_OK:
                raise BrokerUnavailable(mask_digits(f"unlock was refused: {data}"))
            self._unlocked = True

    def lock(self) -> None:
        self._require_live_api("lock")
        _, trade = self._contexts()
        with self._lock:
            try:
                self._pacer.wait("unlock_trade")
                ret, data = trade.unlock_trade(password=None, is_unlock=False)
            except Exception as error:
                raise BrokerUnavailable(
                    mask_digits(f"lock failed: {type(error).__name__}")
                ) from None
            finally:
                self._unlocked = False
            if ret != self._sdk_module().RET_OK:
                raise BrokerUnavailable(mask_digits(f"lock was refused: {data}"))

    def place_market_buy(self, account: AccountRef, intent: OrderIntent) -> str:
        """Send one market buy built from the validated intent. Never retries.

        Raises OrderRejected when the broker refuses the order. Any other failure after
        the call has started raises BrokerUnavailable: the order's fate is then unknown,
        and the caller must check the broker's order list for the remark before anything
        else (plan 6.14, ORDER_STATE_UNKNOWN).
        """
        self._require_armed("place_market_buy")
        if not self._unlocked:
            raise StageError("place_market_buy: trading is locked; unlock first")
        leg = revalidated_intent(intent)  # a forged side, ticker or order type fails here
        if leg.channel is not ExecChannel.API:
            raise ContractViolation(f"the intent is for the {leg.channel.value} channel, not API")
        cap = self._settings.max_cycle_usd
        if leg.target_notional_usd > cap:
            raise ContractViolation(
                f"{leg.code} for {leg.target_notional_usd} exceeds the cycle cap {cap}"
            )
        today = self._now().astimezone(NEW_YORK).strftime("%Y%m%d")
        if leg.cycle_id[:8] != today:
            # Finding N1: a cycle resumed on a later day must not send yesterday's legs.
            raise ContractViolation(
                f"cycle {leg.cycle_id} belongs to another session date than today ({today})"
            )
        self._check_stored(leg)
        canary = self._check_capability(leg)
        trade, acc_id = self._checked(account)
        sdk = self._sdk_module()
        with self._lock:
            key = (leg.cycle_id, leg.code)
            if key in self._sent:
                raise ContractViolation(
                    f"{leg.code} of cycle {leg.cycle_id} was already sent; nothing is resubmitted"
                )
            spent = self._sent_usd.get(leg.cycle_id, Decimal(0)) + leg.target_notional_usd
            if spent > cap:
                raise ContractViolation(f"cycle {leg.cycle_id} would send {spent}, above the cap")
            asks = self._market_check(leg, cap)
            self._broker_order_checks(account, leg, asks, cap, canary=canary)
            self._sent.add(key)
            self._sent_usd[leg.cycle_id] = spent
            self._pacer.wait("place_order")
            try:
                ret, data = trade.place_order(
                    price=float(leg.ref_ask_price.quantize(CENT)),  # the SDK needs one
                    qty=float(leg.ref_qty),
                    code=leg.code,
                    trd_side=sdk.TrdSide.BUY,
                    order_type=sdk.OrderType.MARKET,
                    adjust_limit=0,
                    trd_env=sdk.TrdEnv.REAL,
                    acc_id=acc_id,
                    acc_index=0,
                    remark=leg.remark,
                    time_in_force=sdk.TimeInForce.DAY,
                    fill_outside_rth=False,
                    session=sdk.Session.RTH,
                )
            except Exception as error:
                raise BrokerUnavailable(
                    mask_digits(
                        f"order state unknown for {leg.remark}: {type(error).__name__}: {error}"
                    )
                ) from None
        if ret != sdk.RET_OK:
            return self._after_error(account, leg, mask_digits(str(data)))
        try:
            order_id = _text(_records(data, "place_order")[0], "order_id")
        except (SchemaDrift, IndexError):
            order_id = ""
        if not order_id:
            raise BrokerUnavailable(f"order state unknown for {leg.remark}: no order id returned")
        return order_id

    def _market_check(self, leg: OrderIntent, cap: Decimal) -> dict[str, Decimal]:
        """Fresh quotes and the live session, just before sending (review findings H1, M3).

        The quantity sent is fixed, so what it costs depends on the real ask, not the one
        written in the intent. A wrong ask upstream must not turn into a large order, and
        a delayed call must not send an order outside regular hours. Returns the fresh ask
        of every ETF that has one.
        """
        states = self.market_state([leg.code])
        if states.get(leg.code) != LIVE_MARKET_STATE:
            raise ContractViolation(
                f"{leg.code} is {states.get(leg.code, 'unknown')}, not {LIVE_MARKET_STATE}: "
                "no order outside regular hours"
            )
        quotes = self.quotes(TRADE_UNIVERSE)
        quote = quotes.get(leg.code)
        if quote is None or quote.ask <= 0:
            raise QuotesUnavailable(f"no usable ask for {leg.code} just before sending")
        age = (self._now() - quote.quoted_at_utc).total_seconds()
        if not -MAX_QUOTE_AGE_S <= age <= MAX_QUOTE_AGE_S:
            raise QuotesUnavailable(f"the {leg.code} quote is {age:.0f} s old; at most 15 s")
        if abs(quote.ask - leg.ref_ask_price) > leg.ref_ask_price * MAX_ASK_MOVE:
            raise ContractViolation(
                f"{leg.code} ask moved from {leg.ref_ask_price} to {quote.ask}, more than 1%"
            )
        cost = leg.ref_qty * quote.ask
        limit = min(leg.target_notional_usd * (1 + MAX_ASK_MOVE), cap)
        if cost > limit:
            raise ContractViolation(f"{leg.code} would cost {cost:.2f}, above {limit:.2f}")
        return {code: q.ask for code, q in quotes.items() if q.ask > 0}

    def _broker_order_checks(
        self,
        account: AccountRef,
        leg: OrderIntent,
        asks: Mapping[str, Decimal],
        cap: Decimal,
        *,
        canary: bool,
    ) -> None:
        """Limits that survive a restart, read from the broker's own order list (finding M2).

        The in-memory record above is lost when the process restarts; the broker's list
        of today's orders is not. Every API order carries the remark MAMMON_<cycle>_<ETF>.
        """
        mine = [o for o in self.orders_today(account) if o.remark.startswith(API_REMARK_PREFIX)]
        if any(order.remark == leg.remark for order in mine):
            raise ContractViolation(
                f"{leg.remark} is already at the broker; nothing is resubmitted"
            )
        this_cycle = f"{API_REMARK_PREFIX}{leg.cycle_id}_"
        if any(not order.remark.startswith(this_cycle) for order in mine):
            raise ContractViolation(
                "the broker already holds an order of another Mammon cycle today: "
                "one approved cycle per session date"
            )
        if canary and mine:
            raise ContractViolation("fractional_api is unknown: the canary is one leg")
        if len(mine) >= MAX_LEGS:
            raise ContractViolation(f"cycle {leg.cycle_id} already has {len(mine)} orders")
        committed = sum(
            (order.qty * max(order.dealt_avg_price, asks.get(order.code, ZERO)) for order in mine),
            start=ZERO,
        )
        # This leg at its fresh ask, not its target (finding L-d): it may cost up to 1% more.
        total = committed + leg.ref_qty * asks[leg.code]
        if total > cap:
            raise ContractViolation(
                f"cycle {leg.cycle_id} would reach {total:.2f}, above the cap {cap}"
            )

    def _after_error(self, account: AccountRef, leg: OrderIntent, message: str) -> str:
        """Decide what an error answer to `place_order` means (review finding H2).

        The SDK reports a lost or timed-out answer as an error, the same way as a real
        refusal, although the order may have reached the broker. So the broker's list is
        read first: an order with this remark means it was placed after all. Only a
        refusal that the list confirms, and that is not about the connection, is
        OrderRejected; anything else is an unknown order state.
        """
        unknown = f"order state unknown for {leg.remark}: {message}"
        try:
            found = [o for o in self.orders_today(account) if o.remark == leg.remark]
        except PortError:
            raise BrokerUnavailable(unknown + " (the order list could not be read)") from None
        if found:
            listed = found[0]
            if listed.status in _REFUSED_STATUSES:
                # Listed, but as refused (finding L-b): still a refusal, with the broker's
                # own reason deciding the fractional question.
                reason = listed.last_error or message
                raise OrderRejected(
                    f"{leg.code} was refused: {reason}",
                    fractional_related=is_fractional_refusal(reason),
                )
            return listed.order_id
        if _mentions_transport(message):
            raise BrokerUnavailable(unknown)
        raise OrderRejected(
            f"{leg.code} was refused: {message}", fractional_related=is_fractional_refusal(message)
        )

    def _check_stored(self, leg: OrderIntent) -> None:
        """Send only a leg the ledger holds, unchanged and not yet sent (finding M4, A14).

        The intent is written to the ledger before any side effect and only after the
        gates passed and the approval matched (invariant I5). An intent that is not there,
        differs from it, or has moved past PENDING is refused.
        """
        if self._ledger is None:
            raise ContractViolation("the gateway has no ledger to check the intent against")
        stored = [t for t in self._ledger.intents(leg.cycle_id) if t.intent.code == leg.code]
        if len(stored) != 1 or stored[0].intent != leg:
            raise ContractViolation(
                f"{leg.code} of cycle {leg.cycle_id} is not the stored, approved intent"
            )
        if stored[0].status is not IntentStatus.PENDING:
            raise ContractViolation(
                f"{leg.code} of cycle {leg.cycle_id} is {stored[0].status.value}, not PENDING"
            )

    def _check_capability(self, leg: OrderIntent) -> bool:
        """Plan 6.2: `false` refuses the API channel; unknown allows one canary leg only.

        Returns True when this leg is the canary.
        """
        fractional = None if self._ledger is None else self._ledger.get_fact(FACT_FRACTIONAL_API)
        decimals = None if self._ledger is None else self._ledger.get_fact(FACT_API_QTY_DECIMALS)
        if fractional == "false":
            raise ContractViolation("the broker refused fractional API orders; use the card")
        if decimals is not None and decimals != str(leg.qty_decimals):
            raise ContractViolation(
                f"the API takes {decimals} quantity decimals; the intent has {leg.qty_decimals}"
            )
        if fractional == "true":
            if decimals is None:
                raise ContractViolation("fractional_api is true but api_qty_decimals is unknown")
            return False
        # Unknown: the canary. One leg of at most USD 25, three-decimal quantity.
        if leg.target_notional_usd > CANARY_MAX_USD:
            raise ContractViolation(
                f"fractional_api is unknown: a canary leg is at most {CANARY_MAX_USD}"
            )
        if leg.qty_decimals != 3:
            raise ContractViolation("fractional_api is unknown: the canary uses 3 decimals")
        with self._lock:
            if any(cycle == leg.cycle_id for cycle, _ in self._sent):
                raise ContractViolation("fractional_api is unknown: the canary is one leg")
        return True
