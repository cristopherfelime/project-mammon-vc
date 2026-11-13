#!/usr/bin/env python3
"""Read-only probe of OpenD and the brokerage account (plan section 8, phase 0).

The owner runs it, nobody else:

    uv run python scripts/probe_opend.py

What it does: asks OpenD a fixed list of read-only questions (P1 to P11 in
AGENTS/FABLE_PLANS.md) and writes

  * the raw answers to data/probe/<timestamp>/ (gitignored, full account data), and
  * a summary to AGENTS/PROBE_REPORT.md (gitignored, identifiers masked).

What it cannot do: it never unlocks trading and never creates, changes or cancels an
order. The broker objects are wrapped in proxies that expose a short allowlist of query
methods and refuse every other attribute (READ_ONLY_TRADE_CALLS, READ_ONLY_QUOTE_CALLS).
tests/invariants/test_probe_read_only.py keeps it that way.

The only outside request is one public exchange-rate lookup at Bank Negara Malaysia.
It carries no account data, and --no-bnm switches it off.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import resource
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
NY = ZoneInfo("America/New_York")
KL = ZoneInfo("Asia/Kuala_Lumpur")
NA = "N/A"  # the SDK's marker for a field the server did not send

TRADE_UNIVERSE: tuple[str, ...] = ("US.IVV", "US.CIBR", "US.ARTY")
WATCHLIST: tuple[str, ...] = ("US.QTUM", "US.NVDA", "MY.1155", "MY.6742")
TARGET_WEIGHTS: dict[str, Decimal] = {
    "US.IVV": Decimal("0.60"),
    "US.CIBR": Decimal("0.20"),
    "US.ARTY": Decimal("0.20"),
}
SPEC_BASELINE_QTY: dict[str, str] = {"US.IVV": "0.8270", "US.CIBR": "2.2878", "US.ARTY": "2.9381"}
SAFETY_BUFFER_USD = Decimal("4.50")
SPREAD_LIMIT_BPS: dict[str, Decimal] = {
    "US.IVV": Decimal(15),
    "US.CIBR": Decimal(60),
    "US.ARTY": Decimal(60),
}
FEE_TOLERANCE_USD = Decimal("0.02")
CLOCK_SKEW_LIMIT_S = 60.0

# The complete list of broker methods this script may touch. Every one is a query.
READ_ONLY_TRADE_CALLS: frozenset[str] = frozenset(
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
READ_ONLY_QUOTE_CALLS: frozenset[str] = frozenset(
    {
        "get_global_state",
        "get_market_snapshot",
        "get_market_state",
        "request_trading_days",
        "close",
    }
)

# Seconds between two calls of the same API, chosen to stay inside OpenD's limits
# (plan 4.1: most trade queries 10 per 30 s, cash flow 20 per 30 s, snapshot 60 per 30 s).
MIN_INTERVAL_S: dict[str, float] = {
    "accinfo_query": 3.2,
    "position_list_query": 3.2,
    "order_list_query": 3.2,
    "history_order_list_query": 3.2,
    "order_fee_query": 3.2,
    "acctradinginfo_query": 3.2,
    "get_acc_cash_flow": 1.6,
    "get_market_snapshot": 0.6,
    "get_market_state": 3.2,
    "request_trading_days": 1.1,
}

SPEC_FIELDS_USD: tuple[str, ...] = (
    "power",
    "total_assets",
    "us_cash",
    "frozen_cash",
    "interest_charged_amount",
)
SPEC_FIELDS_MYR: tuple[str, ...] = (
    "total_assets",
    "my_cash",
    "my_avl_withdrawal_cash",
    "myr_net_cash_power",
)
PER_CURRENCY_FIELDS: tuple[str, ...] = (
    "us_cash",
    "us_avl_withdrawal_cash",
    "usd_net_cash_power",
    "usd_assets",
    "my_cash",
    "my_avl_withdrawal_cash",
    "myr_net_cash_power",
    "myr_assets",
)

ENV_KEYS: tuple[str, ...] = ("MOOMOO_HOST", "MOOMOO_PORT", "RSA_KEY_PATH", "MOOMOO_ACC_SUFFIX")

STEPS: tuple[tuple[str, str, str], ...] = (
    ("P1", "OpenD state and clock", "p1_global_state"),
    ("P2", "Accounts", "p2_accounts"),
    ("P3", "Funds in USD and MYR", "p3_funds"),
    ("P4", "Positions", "p4_positions"),
    ("P5", "Quotes", "p5_quotes"),
    ("P6", "Market state and trading days", "p6_calendar"),
    ("P7", "Maximum buy quantities", "p7_max_buy"),
    ("P8", "Past orders and their fees", "p8_orders_and_fees"),
    ("P9", "Cash flows after past purchases", "p9_cash_flows"),
    ("P10", "Orders today", "p10_today_orders"),
    ("P11", "Memory", "p11_memory"),
)
ALWAYS_RUN: frozenset[str] = frozenset({"P1", "P2"})

UNKNOWNS: tuple[tuple[str, str], ...] = (
    ("U3", "Do real fees match fee model v1 to the cent?"),
    ("U4", "When does the ringgit-to-dollar sweep run, and at what rate?"),
    ("U5", "Is total assets in MYR / total assets in USD the broker's conversion rate?"),
    ("U6", "Does max_cash_buy count ringgit cash for a US purchase?"),
    ("U7", "Is the account MARGIN or CASH? Is a US paper account listed?"),
    ("U9", "How much memory does OpenD use?"),
)


class ProbeAbort(Exception):
    """The probe cannot start: OpenD is unreachable or the API handshake failed."""


class StepSkipped(Exception):
    """A step cannot run because something it needs is missing."""


# --------------------------------------------------------------------------------------
# Small pure helpers
# --------------------------------------------------------------------------------------


def to_dec(value: object) -> Decimal | None:
    """Decimal from an SDK value. None when the value is missing or not a finite number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        number = float(value)  # numpy floats print as "np.float64(...)", plain floats do not
        return Decimal(repr(number)) if math.isfinite(number) else None
    if isinstance(value, str):
        text = value.strip()
        if not text or text == NA:
            return None
        try:
            parsed = Decimal(text)
        except InvalidOperation:
            return None
        return parsed if parsed.is_finite() else None
    item = getattr(value, "item", None)  # numpy scalars
    if callable(item):
        inner = item()
        return None if inner is value else to_dec(inner)
    return None


def decimals_of(value: object) -> int | None:
    """How many decimal places the value carries, for example 4 for 0.0548."""
    number = to_dec(value)
    if number is None:
        return None
    exponent = number.normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else None


def fmt(value: Decimal | None, places: int = 2) -> str:
    return "n/a" if value is None else format(value, f",.{places}f")


def raw_text(value: object) -> str:
    """An SDK value as text, without numpy wrappers."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return repr(float(value))
    if isinstance(value, (list, tuple)):
        return ", ".join(raw_text(v) for v in value)
    return str(value)


def truthy(value: object) -> bool:
    return value in (True, 1, "1", "true", "True")


def ceil_cent(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def mask_tail(value: object, keep: int = 4) -> str:
    """Only the last characters of an identifier, for the report."""
    if value is None:
        return NA
    text = str(value).strip()
    if not text or text == NA:
        return NA
    return "…" + text[-keep:]


def mask_digit_runs(text: object) -> str:
    """Hide long digit runs (account and reference numbers) inside free text."""
    return re.sub(r"\d{6,}", lambda match: "…" + match.group(0)[-4:], str(text))


def ends_with(value: object, suffix: str) -> bool:
    text = str(value).strip() if value is not None else ""
    return bool(text) and text != NA and text.endswith(suffix)


def parse_local(text: object, zone: ZoneInfo) -> datetime | None:
    """'YYYY-MM-DD HH:MM:SS[.fff]' read as wall-clock time in the given zone."""
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    for pattern in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned, pattern).replace(tzinfo=zone)
        except ValueError:
            continue
    return None


def minute_of_day(text: object) -> int | None:
    """Minutes after midnight from 'YYYY-MM-DD HH:MM:SS', without assuming a zone."""
    if not isinstance(text, str) or len(text) < 16:
        return None
    try:
        return int(text[11:13]) * 60 + int(text[14:16])
    except ValueError:
        return None


def infer_order_time_zone(create_times: Sequence[object]) -> str:
    """Guess the zone of order timestamps from orders that can only exist in regular hours.

    Orders under one share are accepted only between 09:30 and 16:00 New York time. That
    is 13:30 to 21:00 UTC and 21:30 to 05:00 in Malaysia, across both US clock seasons.
    """
    minutes = [m for m in (minute_of_day(t) for t in create_times) if m is not None]
    if not minutes:
        return "undetermined (no order under one share to judge from)"
    fits = {
        "US Eastern": sum(570 <= m <= 960 for m in minutes),
        "UTC": sum(810 <= m <= 1260 for m in minutes),
        "Malaysia": sum(m >= 1290 or m <= 300 for m in minutes),
    }
    winners = [zone for zone, count in fits.items() if count == len(minutes)]
    detail = ", ".join(f"{zone} fits {count} of {len(minutes)}" for zone, count in fits.items())
    if len(winners) == 1:
        return f"{winners[0]} ({detail})"
    if winners:
        return f"ambiguous between {' and '.join(winners)} ({detail})"
    return f"undetermined ({detail})"


def md_table(headers: Sequence[str], rows: Iterable[Sequence[object]]) -> list[str]:
    def cell(value: object) -> str:
        return str(value).replace("|", "\\|").replace("\n", " ")

    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out.extend("| " + " | ".join(cell(v) for v in row) + " |" for row in rows)
    return out


def json_default(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    if isinstance(value, Path):
        return str(value)
    item = getattr(value, "item", None)
    if callable(item):
        return item()
    try:
        return vars(value)
    except TypeError:
        return repr(value)


def plain_arg(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [plain_arg(v) for v in value]
    return str(value)


def normalise(data: object) -> tuple[list[str], list[dict[str, Any]]]:
    """Columns and rows of whatever an SDK call returned: frame, dict or list of dicts."""
    if data is None:
        return [], []
    to_dict = getattr(data, "to_dict", None)
    columns = getattr(data, "columns", None)
    if callable(to_dict) and columns is not None:
        records = to_dict(orient="records")
        return [str(c) for c in columns], [{str(k): v for k, v in r.items()} for r in records]
    if isinstance(data, Mapping):
        return [str(k) for k in data], [{str(k): v for k, v in data.items()}]
    if isinstance(data, (list, tuple)):
        rows = [
            {str(k): v for k, v in item.items()} if isinstance(item, Mapping) else {"value": item}
            for item in data
        ]
        return (list(rows[0]) if rows else []), rows
    return ["value"], [{"value": data}]


# --------------------------------------------------------------------------------------
# Fee model v1 (plan 6.10). A copy for calibration; phase 2 owns mammon.domain.fees.
# --------------------------------------------------------------------------------------

FEE_MODEL_VERSION = "MY-US-2026-11"


@dataclass(frozen=True)
class FeeEstimate:
    commission: Decimal
    platform: Decimal
    settlement: Decimal
    stamp_myr: Decimal
    stamp_usd: Decimal

    @property
    def total_ex_stamp(self) -> Decimal:
        return self.commission + self.platform + self.settlement

    @property
    def total(self) -> Decimal:
        return self.total_ex_stamp + self.stamp_usd


def fee_model_v1(amount_usd: Decimal, qty: Decimal, fx: Decimal) -> FeeEstimate:
    """Estimated fees for one filled US ETF buy order of `qty` shares worth `amount_usd`."""
    if qty < 1:
        commission = Decimal(0)
        platform = min(Decimal("0.99"), ceil_cent(Decimal("0.0099") * amount_usd))
        settlement = Decimal(0)
    else:
        commission = max(Decimal("0.01"), ceil_cent(Decimal("0.0003") * amount_usd))
        platform = Decimal("0.99")
        settlement = min(
            ceil_cent(Decimal("0.01") * amount_usd),
            ceil_cent(Decimal("0.003003") * qty),
        )
    thousands = (amount_usd * fx / 1000).to_integral_value(rounding=ROUND_CEILING)
    stamp_myr = min(Decimal(200), thousands)
    stamp_usd = (stamp_myr / fx).quantize(Decimal("0.0001"))
    return FeeEstimate(commission, platform, settlement, stamp_myr, stamp_usd)


FEE_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("stamp", "stamp"),
    ("platform", "platform"),
    ("commission", "commission"),
    ("settle", "settlement"),
    ("clearing", "settlement"),
    ("audit", "cat"),
    ("taf", "taf"),
    ("activity", "taf"),
    ("sec ", "sec"),
    ("tax", "tax"),
)


def classify_fee(title: str) -> str:
    low = title.lower() + " "
    for needle, kind in FEE_KEYWORDS:
        if needle in low:
            return kind
    return "other"


@dataclass(frozen=True)
class FeeCheck:
    """One past order: the fee the broker charged against the model's estimate."""

    order_tail: str
    when: str
    code: str
    qty: Decimal
    avg_price: Decimal
    amount_usd: Decimal
    actual: Decimal | None
    model: FeeEstimate
    items: tuple[tuple[str, Decimal | None], ...]

    @property
    def stamp_actual(self) -> Decimal | None:
        stamps = [v for title, v in self.items if classify_fee(title) == "stamp" and v is not None]
        return sum(stamps, Decimal(0)) if stamps else None

    @property
    def expected(self) -> Decimal:
        """Model total. Where the broker itemises stamp duty, its figure replaces the
        model's, because the model cannot know the exchange rate used on that day."""
        stamp = self.stamp_actual
        return self.model.total if stamp is None else self.model.total_ex_stamp + stamp

    @property
    def diff(self) -> Decimal | None:
        return None if self.actual is None else self.actual - self.expected

    @property
    def matches(self) -> bool | None:
        gap = self.diff
        return None if gap is None else abs(gap) <= FEE_TOLERANCE_USD

    @property
    def stamp_rate(self) -> Decimal | None:
        """Ringgit per dollar implied by the itemised stamp duty."""
        stamp = self.stamp_actual
        if stamp is None or stamp <= 0 or self.model.stamp_myr <= 0:
            return None
        return self.model.stamp_myr / stamp


def check_order_fee(
    order: Mapping[str, Any], fee_row: Mapping[str, Any] | None, fx: Decimal
) -> FeeCheck | None:
    qty = to_dec(order.get("dealt_qty"))
    price = to_dec(order.get("dealt_avg_price"))
    if qty is None or price is None or qty <= 0 or price <= 0:
        return None
    amount = qty * price
    items: list[tuple[str, Decimal | None]] = []
    actual: Decimal | None = None
    if fee_row is not None:
        actual = to_dec(fee_row.get("fee_amount"))
        for entry in fee_row.get("fee_details") or ():
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                items.append((str(entry[0]), to_dec(entry[1])))
    return FeeCheck(
        order_tail=mask_tail(order.get("order_id"), 6),
        when=str(order.get("create_time", "")),
        code=str(order.get("code", "")),
        qty=qty,
        avg_price=price,
        amount_usd=amount,
        actual=actual,
        model=fee_model_v1(amount, qty, fx),
        items=tuple(items),
    )


# --------------------------------------------------------------------------------------
# Bank Negara reference rate (public, no account data in the request)
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class BnmRate:
    day: str
    session: str
    buying: Decimal | None
    selling: Decimal | None
    middle: Decimal | None

    @property
    def rate(self) -> Decimal | None:
        if self.middle is not None:
            return self.middle
        if self.buying is not None and self.selling is not None:
            return (self.buying + self.selling) / 2
        return None


def parse_bnm(payload: object) -> BnmRate | None:
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data")
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, Mapping):
        return None
    rate = data.get("rate")
    if not isinstance(rate, Mapping):
        return None
    meta = payload.get("meta")
    session = str(meta.get("session", "")) if isinstance(meta, Mapping) else ""
    return BnmRate(
        day=str(rate.get("date", "")),
        session=session,
        buying=to_dec(rate.get("buying_rate")),
        selling=to_dec(rate.get("selling_rate")),
        middle=to_dec(rate.get("middle_rate")),
    )


def fetch_bnm_usd(day: str | None = None, timeout: float = 10.0) -> BnmRate | None:
    """BNM's 17:00 USD rate in ringgit, for a date or the latest one. None on any failure."""
    base = "https://api.bnm.gov.my/public/exchange-rate/USD"
    url = (f"{base}/date/{day}" if day else base) + "?session=1700&quote=rm"
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.BNM.API.v1+json", "User-Agent": "opend-probe/1"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    return parse_bnm(payload)


# --------------------------------------------------------------------------------------
# Exchange calendar (second opinion on the broker's trading days)
# --------------------------------------------------------------------------------------


def calendar_view(start: date, end: date) -> tuple[set[str], set[str]] | None:
    """(session dates, early-close dates) for XNYS between two dates, or None."""
    try:
        import exchange_calendars as xcals

        calendar = xcals.get_calendar("XNYS")
        sessions = {
            stamp.date().isoformat()
            for stamp in calendar.sessions_in_range(start.isoformat(), end.isoformat())
        }
        early = {
            stamp.date().isoformat()
            for stamp in calendar.early_closes
            if start <= stamp.date() <= end
        }
    except Exception:
        return None
    return sessions, early


# --------------------------------------------------------------------------------------
# Process memory
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ProcMem:
    pid: int
    name: str
    rss_kb: int
    vsz_kb: int
    uptime_s: int
    peak_rss_kb: int | None = None
    swap_kb: int | None = None


def _proc_status_kb(pid: int, key: str) -> int | None:
    try:
        text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith(key + ":"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return None


def read_opend_processes() -> list[ProcMem]:
    """OpenD processes visible on this machine. Command-line arguments are never read:
    they can hold the login account."""
    try:
        done = subprocess.run(
            ["ps", "-eo", "pid=,rss=,vsz=,etimes=,comm="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    found: list[ProcMem] = []
    for line in done.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5 or "opend" not in parts[4].lower():
            continue
        try:
            pid, rss, vsz, uptime = (int(p) for p in parts[:4])
        except ValueError:
            continue
        found.append(
            ProcMem(
                pid=pid,
                name=parts[4].strip(),
                rss_kb=rss,
                vsz_kb=vsz,
                uptime_s=uptime,
                peak_rss_kb=_proc_status_kb(pid, "VmHWM"),
                swap_kb=_proc_status_kb(pid, "VmSwap"),
            )
        )
    return found


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    acc_suffix: str
    rsa_key_path: str | None
    out_dir: Path
    report_path: Path
    history_days: int
    max_cashflow_days: int
    skip_bnm: bool
    trade_password_configured: bool  # a flag only; the value itself is never kept


def _clean_env_value(rest: str) -> str:
    value = rest.strip()
    if not value or value.startswith("#"):
        return ""
    if value[0] in ("'", '"'):
        closing = value.find(value[0], 1)
        if closing != -1:
            return value[1:closing]
    comment = value.find(" #")
    if comment != -1:
        value = value[:comment]
    return value.strip()


def read_env_file(path: Path) -> tuple[dict[str, str], bool]:
    """The four connection settings from an env file, and whether a trade password is set.

    Every other line is skipped, so tokens and passwords in the file are never kept.
    """
    values: dict[str, str] = {}
    trade_password = False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values, False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, rest = line.partition("=")
        key = key.strip()
        if key == "TRD_PWD_MD5":
            trade_password = bool(_clean_env_value(rest))
        elif key in ENV_KEYS:
            values[key] = _clean_env_value(rest)
    return values, trade_password


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only probe of OpenD and the account. It cannot place orders.",
    )
    parser.add_argument("--host", help="OpenD address (default: MOOMOO_HOST or 127.0.0.1)")
    parser.add_argument("--port", type=int, help="OpenD port (default: MOOMOO_PORT or 11111)")
    parser.add_argument("--acc-suffix", help="last digits of the universal account card")
    parser.add_argument("--rsa-key-path", help="RSA key file, if OpenD requires encryption")
    parser.add_argument("--env-file", type=Path, default=REPO_ROOT / ".env")
    parser.add_argument("--no-env-file", action="store_true", help="do not read an env file")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / "data" / "probe")
    parser.add_argument("--report", type=Path, default=REPO_ROOT / "AGENTS" / "PROBE_REPORT.md")
    parser.add_argument("--history-days", type=int, default=365, help="order history to read")
    parser.add_argument("--max-cashflow-days", type=int, default=45, help="cash-flow days to read")
    parser.add_argument("--no-bnm", action="store_true", help="skip the public BNM rate lookup")
    parser.add_argument("--only", default="", help="comma-separated probes, for example P8,P9")
    return parser.parse_args(argv)


def build_config(args: argparse.Namespace, environ: Mapping[str, str]) -> Config:
    """Command line first, then the environment, then the env file, then defaults."""
    file_values: dict[str, str] = {}
    trade_password = False
    if not args.no_env_file:
        file_values, trade_password = read_env_file(args.env_file)
    if environ.get("TRD_PWD_MD5", "").strip():
        trade_password = True

    def pick(cli: object, key: str, default: str) -> str:
        if cli not in (None, ""):
            return str(cli)
        return environ.get(key, "").strip() or file_values.get(key, "") or default

    port_text = pick(args.port, "MOOMOO_PORT", "11111")
    try:
        port = int(port_text)
    except ValueError as exc:
        raise ProbeAbort(f"MOOMOO_PORT is not a number: {port_text!r}") from exc
    return Config(
        host=pick(args.host, "MOOMOO_HOST", "127.0.0.1"),
        port=port,
        acc_suffix=pick(args.acc_suffix, "MOOMOO_ACC_SUFFIX", "5157"),
        rsa_key_path=pick(args.rsa_key_path, "RSA_KEY_PATH", "") or None,
        out_dir=args.out_dir,
        report_path=args.report,
        history_days=max(1, args.history_days),
        max_cashflow_days=max(1, args.max_cashflow_days),
        skip_bnm=bool(args.no_bnm),
        trade_password_configured=trade_password,
    )


def selected_steps(only: str) -> frozenset[str]:
    known = {key for key, _, _ in STEPS}
    wanted = {part.strip().upper() for part in only.split(",") if part.strip()}
    unknown = wanted - known
    if unknown:
        raise ProbeAbort(f"unknown probe name(s): {', '.join(sorted(unknown))}")
    return frozenset(wanted or known)


# --------------------------------------------------------------------------------------
# Broker access: read-only proxies, pacing, connection
# --------------------------------------------------------------------------------------


class ReadOnlyProxy:
    """Lets through the allowlisted query methods of a broker object and nothing else."""

    __slots__ = ("_allowed", "_label", "_target")

    def __init__(self, target: Any, allowed: frozenset[str], label: str) -> None:
        self._target = target
        self._allowed = allowed
        self._label = label

    def __getattr__(self, name: str) -> Any:
        if name not in self._allowed:
            raise PermissionError(f"{self._label}.{name} is not on the probe's read-only list")
        return getattr(self._target, name)


class Pacer:
    """Spaces out calls to the same API so the probe stays inside OpenD's rate limits."""

    def __init__(
        self,
        intervals: Mapping[str, float],
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._intervals = dict(intervals)
        self._sleep = sleep
        self._clock = clock
        self._last: dict[str, float] = {}

    def wait(self, api: str) -> None:
        last = self._last.get(api)
        if last is not None:
            remaining = self._intervals.get(api, 0.5) - (self._clock() - last)
            if remaining > 0:
                self._sleep(remaining)
        self._last[api] = self._clock()


def load_sdk() -> Any:
    """Import the broker SDK and keep Ctrl-C working.

    On import the SDK replaces the Ctrl-C handler with one that kills the process at
    once, which would skip the report. The previous handler is put back.
    """
    previous = signal.getsignal(signal.SIGINT)
    import moomoo

    with contextlib.suppress(ValueError, TypeError):  # not the main thread, or no handler
        signal.signal(signal.SIGINT, previous)
    return moomoo


def tcp_reachable(host: str, port: int, timeout: float = 3.0) -> str | None:
    """None when something listens on host:port, otherwise the reason."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return None
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"


def _open_with_timeout(factory: Callable[[], Any], timeout_s: float, what: str) -> Any:
    """Build an SDK context, giving up after a while.

    The SDK constructor retries for ever when the handshake fails (wrong RSA key, OpenD
    still logging in). Running it on a helper thread lets the probe stop with advice.
    """
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["ctx"] = factory()
        except Exception as exc:
            box["err"] = exc

    worker = threading.Thread(target=run, name=f"probe-open-{what}", daemon=True)
    worker.start()
    worker.join(timeout_s)
    if "err" in box:
        raise ProbeAbort(
            mask_digit_runs(f"could not open the {what} connection: {box['err']}")
        ) from box["err"]
    if "ctx" not in box:
        raise ProbeAbort(
            f"OpenD accepted the connection but the {what} handshake did not finish in "
            f"{timeout_s:.0f} s. Check that OpenD has finished logging in, and that "
            "RSA_KEY_PATH is set exactly when OpenD.xml has rsa_private_key set."
        )
    return box["ctx"]


def open_contexts(sdk: Any, cfg: Config, timeout_s: float = 25.0) -> tuple[Any, Any]:
    """Raw quote and trade contexts. The caller wraps them in ReadOnlyProxy at once."""
    sdk.SysConfig.set_all_thread_daemon(True)
    if cfg.rsa_key_path:
        if not Path(cfg.rsa_key_path).is_file():
            raise ProbeAbort(f"RSA_KEY_PATH does not point to a file: {cfg.rsa_key_path}")
        sdk.SysConfig.set_init_rsa_file(cfg.rsa_key_path)
        sdk.SysConfig.enable_proto_encrypt(True)
    quote = _open_with_timeout(
        lambda: sdk.OpenQuoteContext(host=cfg.host, port=cfg.port), timeout_s, "quote"
    )
    try:
        # No market filter and no broker filter: the probe wants to see every account
        # row, then checks the matching row's broker and markets itself (P2).
        trade = _open_with_timeout(
            lambda: sdk.OpenSecTradeContext(
                filter_trdmarket=sdk.TrdMarket.NONE,
                host=cfg.host,
                port=cfg.port,
                security_firm=sdk.SecurityFirm.NONE,
            ),
            timeout_s,
            "trade",
        )
    except ProbeAbort:
        quote.close()
        raise
    for context in (quote, trade):
        set_timeout = getattr(context, "set_sync_query_connect_timeout", None)
        if callable(set_timeout):
            set_timeout(20)
    return quote, trade


# --------------------------------------------------------------------------------------
# The probe
# --------------------------------------------------------------------------------------


@dataclass
class Call:
    api: str
    args: dict[str, Any]
    ok: bool = False
    error: str | None = None
    columns: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Step:
    key: str
    title: str
    status: str = "pending"  # ok, partial, failed or skipped
    lines: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)

    def add(self, *lines: str) -> None:
        self.lines.extend(lines)

    def problem(self, text: str) -> None:
        self.problems.append(mask_digit_runs(text))


@dataclass
class Facts:
    """What earlier steps learned and later steps need."""

    acc_id: int | None = None
    acc_type: str | None = None
    server_ver: str | None = None
    skew_s: float | None = None
    fx_implied: Decimal | None = None
    bnm: BnmRate | None = None
    fx_ref: Decimal | None = None
    us_cash: Decimal | None = None
    myr_tradable: Decimal | None = None
    gross_usd: Decimal | None = None
    prices: dict[str, dict[str, Decimal | None]] = field(default_factory=dict)
    nominal: dict[str, Decimal] = field(default_factory=dict)
    filled_orders: list[dict[str, Any]] = field(default_factory=list)
    order_time_zone: str | None = None


class Probe:
    def __init__(
        self,
        sdk: Any,
        quote: Any,
        trade: Any,
        cfg: Config,
        *,
        pacer: Pacer,
        now_utc: Callable[[], datetime] = lambda: datetime.now(UTC),
        wall: Callable[[], float] = time.time,
        bnm: Callable[[str | None], BnmRate | None] = fetch_bnm_usd,
        processes: Callable[[], list[ProcMem]] = read_opend_processes,
    ) -> None:
        self.sdk = sdk
        self.quote = quote
        self.trade = trade
        self.cfg = cfg
        self.pacer = pacer
        self.now_utc = now_utc
        self.wall = wall
        self.bnm = bnm
        self.processes = processes
        self.started_utc = now_utc()
        self.facts = Facts()
        self.steps: list[Step] = []
        self.answers: dict[str, str] = {}
        self.extras: list[str] = []

    # ---- plumbing ----

    def call(self, step: Step, target: Any, api: str, **kwargs: Any) -> Call:
        """One paced query. Never raises for a broker error: the Call records it."""
        self.pacer.wait(api)
        record = Call(api=api, args={k: plain_arg(v) for k, v in kwargs.items()})
        step.calls.append(record)
        method = getattr(target, api)
        try:
            ret, data = method(**kwargs)
        except Exception as exc:
            record.error = mask_digit_runs(f"{type(exc).__name__}: {exc}")
            return record
        if ret != self.sdk.RET_OK:
            record.error = mask_digit_runs(data)
            return record
        record.ok = True
        record.columns, record.rows = normalise(data)
        return record

    def need_account(self) -> int:
        if self.facts.acc_id is None:
            raise StepSkipped("the account was not resolved in P2")
        return self.facts.acc_id

    def run(
        self, selected: frozenset[str], on_step_done: Callable[[Step], None] | None = None
    ) -> None:
        for key, title, method_name in STEPS:
            step = Step(key, title)
            self.steps.append(step)
            if key not in selected and key not in ALWAYS_RUN:
                step.status = "skipped"
                step.add("Not selected for this run.")
                continue
            print(f"{key:>3}  {title} ...", flush=True)
            try:
                getattr(self, method_name)(step)
            except StepSkipped as exc:
                step.status = "skipped"
                step.add(f"Skipped: {exc}.")
            except Exception as exc:
                step.status = "failed"
                step.problem(f"{type(exc).__name__}: {exc}")
            else:
                step.status = "partial" if step.problems else "ok"
            print(f"     {step.status}, {len(step.calls)} call(s)", flush=True)
            if on_step_done is not None:
                on_step_done(step)

    # ---- P1 ----

    def p1_global_state(self, step: Step) -> None:
        before = self.wall()
        call = self.call(step, self.quote, "get_global_state")
        after = self.wall()
        if not call.ok or not call.rows:
            raise RuntimeError(f"get_global_state failed: {call.error or 'empty answer'}")
        state = call.rows[0]
        local_mid = (before + after) / 2
        server = to_dec(state.get("timestamp"))
        opend_clock = to_dec(state.get("local_timestamp"))
        self.facts.server_ver = raw_text(state.get("server_ver"))
        rows: list[tuple[str, str]] = [
            ("OpenD version (server_ver)", self.facts.server_ver),
            ("Program status", raw_text(state.get("program_status_type"))),
            ("Quote server logged in", "yes" if truthy(state.get("qot_logined")) else "NO"),
            ("Trade server logged in", "yes" if truthy(state.get("trd_logined")) else "NO"),
            ("US market state now", raw_text(state.get("market_us"))),
            ("Malaysia market state now", raw_text(state.get("market_my"))),
        ]
        if server is not None:
            skew = local_mid - float(server)
            self.facts.skew_s = skew
            server_time = datetime.fromtimestamp(float(server), tz=UTC)
            rows.append(("Broker server time", server_time.strftime("%Y-%m-%d %H:%M:%S UTC")))
            verdict = "inside" if abs(skew) <= CLOCK_SKEW_LIMIT_S else "OUTSIDE"
            rows.append(
                (
                    "This machine's clock minus server time",
                    f"{skew:+.1f} s ({verdict} the 60 s limit of gate G3; "
                    "the server time has one-second steps)",
                )
            )
            if abs(skew) > CLOCK_SKEW_LIMIT_S:
                step.problem(f"clock differs from the broker's by {skew:+.1f} s")
        else:
            step.problem("the answer has no server timestamp")
        if opend_clock is not None:
            rows.append(
                ("OpenD host clock minus this machine", f"{float(opend_clock) - local_mid:+.1f} s")
            )
        step.add(*md_table(("Item", "Value"), rows))
        if not truthy(state.get("qot_logined")):
            step.problem("OpenD is not logged in to the quote server")
        if not truthy(state.get("trd_logined")):
            step.problem("OpenD is not logged in to the trade server")

    # ---- P2 ----

    def p2_accounts(self, step: Step) -> None:
        call = self.call(step, self.trade, "get_acc_list")
        if not call.ok:
            raise RuntimeError(f"get_acc_list failed: {call.error}")
        suffix = self.cfg.acc_suffix
        table = [
            (
                mask_tail(row.get("acc_id")),
                raw_text(row.get("trd_env")),
                raw_text(row.get("acc_type")),
                raw_text(row.get("sim_acc_type")),
                raw_text(row.get("security_firm")),
                raw_text(row.get("trdmarket_auth")),
                raw_text(row.get("acc_status")),
                raw_text(row.get("acc_role")),
                mask_tail(row.get("uni_card_num")),
                mask_tail(row.get("card_num")),
            )
            for row in call.rows
        ]
        step.add(
            f"{len(call.rows)} account row(s). Identifiers show their last four characters.",
            "",
            *md_table(
                (
                    "acc_id",
                    "trd_env",
                    "acc_type",
                    "sim_acc_type",
                    "security_firm",
                    "trdmarket_auth",
                    "acc_status",
                    "acc_role",
                    "uni_card_num",
                    "card_num",
                ),
                table,
            ),
            "",
        )
        real = self.sdk.TrdEnv.REAL
        matches = [
            row
            for row in call.rows
            if raw_text(row.get("trd_env")) == real
            and (
                ends_with(row.get("uni_card_num"), suffix)
                or ends_with(row.get("card_num"), suffix)
                or ends_with(row.get("acc_id"), suffix)
            )
        ]
        paper = [row for row in call.rows if raw_text(row.get("trd_env")) != real]
        paper_us = [row for row in paper if "US" in (row.get("trdmarket_auth") or [])]
        paper_note = (
            f"{len(paper)} paper account row(s), {len(paper_us)} with US market access"
            if paper
            else "no paper account is listed"
        )
        if not matches:
            self.answers["U7"] = f"No real account ending in {suffix} was found; {paper_note}."
            raise RuntimeError(f"no real account row ends in {suffix}")
        us_capable = [row for row in matches if "US" in (row.get("trdmarket_auth") or [])]
        chosen = (us_capable or matches)[0]
        if len(matches) > 1:
            step.add(
                f"{len(matches)} real rows end in {suffix}. Using the first one with US market "
                "access. The executor must confirm this choice."
            )
        acc_id = to_dec(chosen.get("acc_id"))
        if acc_id is None:
            raise RuntimeError("the matching row has no usable acc_id")
        self.facts.acc_id = int(acc_id)
        self.facts.acc_type = raw_text(chosen.get("acc_type"))
        firm = raw_text(chosen.get("security_firm"))
        markets = chosen.get("trdmarket_auth") or []
        checks = [
            ("Broker is FUTUMY", firm == "FUTUMY", firm),
            ("US market access", "US" in markets, raw_text(markets)),
            (
                "Account active",
                raw_text(chosen.get("acc_status")) == "ACTIVE",
                raw_text(chosen.get("acc_status")),
            ),
        ]
        step.add(
            f"Chosen account: {mask_tail(self.facts.acc_id)}, type {self.facts.acc_type}.",
            "",
            *md_table(
                ("Check", "Result", "Value"),
                [(name, "pass" if ok else "FAIL", value) for name, ok, value in checks],
            ),
        )
        for name, ok, value in checks:
            if not ok:
                step.problem(f"{name}: got {value!r}")
        self.answers["U7"] = f"Account type is {self.facts.acc_type}; {paper_note}."

    # ---- P3 ----

    def p3_funds(self, step: Step) -> None:
        acc_id = self.need_account()
        sdk = self.sdk
        frames: dict[str, dict[str, Any]] = {}
        columns: list[str] = []
        for label, currency in (("USD", sdk.Currency.USD), ("MYR", sdk.Currency.MYR)):
            call = self.call(
                step,
                self.trade,
                "accinfo_query",
                trd_env=sdk.TrdEnv.REAL,
                acc_id=acc_id,
                refresh_cache=True,
                currency=currency,
            )
            if not call.ok or not call.rows:
                step.problem(f"accinfo_query in {label} failed: {call.error or 'no row'}")
                continue
            frames[label] = call.rows[0]
            columns = columns or call.columns
        if not frames:
            raise RuntimeError("no funds frame could be read")
        usd = frames.get("USD", {})
        myr = frames.get("MYR", {})

        sent = [
            c for c in columns if raw_text(usd.get(c, NA)) != NA or raw_text(myr.get(c, NA)) != NA
        ]
        unsent = [c for c in columns if c not in sent]
        step.add(
            f"{len(columns)} columns. {len(sent)} carry a value in at least one frame:",
            "",
            *md_table(
                ("Field", "USD frame", "MYR frame"),
                [(c, raw_text(usd.get(c, NA)), raw_text(myr.get(c, NA))) for c in sent],
            ),
            "",
            "Columns the server did not send (the SDK shows them as the text `N/A`): "
            + (", ".join(unsent) or "none")
            + ".",
            "",
        )

        missing = [
            f"{name} ({label} frame)"
            for label, names in (("USD", SPEC_FIELDS_USD), ("MYR", SPEC_FIELDS_MYR))
            for name in names
            if to_dec(frames.get(label, {}).get(name)) is None
        ]
        if missing:
            step.problem("fields the cash formula needs are missing: " + ", ".join(missing))
            self.extras.append(
                "Schema: the cash formula (spec 2.1) cannot be computed, missing "
                + ", ".join(missing)
                + "."
            )
        if usd and myr:
            differing = [
                name
                for name in PER_CURRENCY_FIELDS
                if raw_text(usd.get(name, NA)) != raw_text(myr.get(name, NA))
            ]
            step.add(
                "Per-currency fields (us_cash, my_cash and the like) are "
                + (
                    "identical in both frames."
                    if not differing
                    else "NOT identical in both frames: " + ", ".join(differing) + "."
                ),
                "",
            )
            if differing:
                self.extras.append(
                    "Per-currency cash fields differ between the USD and MYR frames: "
                    + ", ".join(differing)
                    + ". The gateway must read each from a named frame."
                )

        a_usd = to_dec(usd.get("total_assets"))
        a_myr = to_dec(myr.get("total_assets"))
        if a_usd is not None and a_myr is not None and a_usd > 1:
            self.facts.fx_implied = a_myr / a_usd
        if not self.cfg.skip_bnm:
            self.facts.bnm = self.bnm(None)
        bnm_rate = self.facts.bnm.rate if self.facts.bnm else None
        fallback = bnm_rate * Decimal("1.004") if bnm_rate is not None else None
        self.facts.fx_ref = self.facts.fx_implied or fallback

        rate_rows: list[tuple[str, str]] = [
            ("Implied rate, total_assets MYR / USD", fmt(self.facts.fx_implied, 4)),
        ]
        if self.facts.bnm is not None and bnm_rate is not None:
            rate_rows.append(
                (f"BNM {self.facts.bnm.session} rate for {self.facts.bnm.day}", fmt(bnm_rate, 4))
            )
            rate_rows.append(("Spec fallback, BNM x 1.004", fmt(fallback, 4)))
        else:
            rate_rows.append(("BNM rate", "not fetched" if self.cfg.skip_bnm else "lookup failed"))
        gap_pct: Decimal | None = None
        if self.facts.fx_implied is not None and bnm_rate is not None:
            gap_pct = (self.facts.fx_implied / bnm_rate - 1) * 100
            rate_rows.append(("Implied against BNM", f"{gap_pct:+.3f}% (gate G10 allows 2%)"))
        step.add(*md_table(("Exchange rate", "Value"), rate_rows), "")
        if gap_pct is not None:
            self.answers["U5"] = (
                f"Implied rate {fmt(self.facts.fx_implied, 4)} is {gap_pct:+.3f}% against BNM "
                f"{fmt(bnm_rate, 4)}."
            )
        elif self.facts.fx_implied is not None:
            self.answers["U5"] = (
                f"Implied rate {fmt(self.facts.fx_implied, 4)}; no BNM rate to compare with."
            )

        self._cash_math(step, usd, myr)

    def _cash_math(self, step: Step, usd: Mapping[str, Any], myr: Mapping[str, Any]) -> None:
        """Spec section 2.1 on the numbers just read."""
        fx = self.facts.fx_ref
        power = to_dec(usd.get("power"))
        us_cash = to_dec(usd.get("us_cash"))
        frozen = to_dec(usd.get("frozen_cash"))
        interest = to_dec(usd.get("interest_charged_amount"))
        my_cash = to_dec(myr.get("my_cash"))
        my_withdraw = to_dec(myr.get("my_avl_withdrawal_cash"))
        my_power = to_dec(myr.get("myr_net_cash_power"))
        self.facts.us_cash = us_cash
        needed = (fx, power, us_cash, frozen, my_cash, my_power)
        if any(value is None for value in needed):
            step.add("The cash formula of spec 2.1 could not be computed from this answer.")
            return
        assert fx is not None and power is not None and us_cash is not None
        assert frozen is not None and my_cash is not None and my_power is not None
        zero = Decimal(0)
        myr_tradable = max(zero, min(my_cash, my_power))
        unleveraged = max(zero, us_cash) + myr_tradable / fx - frozen
        gross = max(zero, min(power, unleveraged))
        net = max(zero, gross - SAFETY_BUFFER_USD)
        self.facts.myr_tradable = myr_tradable
        self.facts.gross_usd = gross
        locked = my_cash - my_withdraw if my_withdraw is not None else None
        rows = [
            ("Rate used", fmt(fx, 4)),
            ("Tradable ringgit, max(0, min(my_cash, myr_net_cash_power))", fmt(myr_tradable)),
            ("Unleveraged cash in USD, before the power cap", fmt(unleveraged)),
            ("Broker `power` in USD (includes borrowing)", fmt(power)),
            ("Gross cash, min(power, unleveraged)", fmt(gross)),
            (f"Net deployable, gross minus {SAFETY_BUFFER_USD} buffer", fmt(net)),
            ("Float test: us_cash < -0.05", "TRUE" if us_cash < Decimal("-0.05") else "false"),
            (
                "Float test: interest_charged_amount > 0",
                "n/a" if interest is None else ("TRUE" if interest > 0 else "false"),
            ),
            ("my_cash minus my_avl_withdrawal_cash (locked ringgit)", fmt(locked)),
        ]
        step.add(
            "Cash formula of spec 2.1 on these numbers:", "", *md_table(("Step", "Value"), rows)
        )
        if power < unleveraged:
            self.extras.append(
                "`power` is below the unleveraged cash figure, so `power` is the binding limit "
                "in the cash formula today."
            )

    # ---- P4 ----

    def p4_positions(self, step: Step) -> None:
        acc_id = self.need_account()
        call = self.call(
            step,
            self.trade,
            "position_list_query",
            trd_env=self.sdk.TrdEnv.REAL,
            acc_id=acc_id,
            refresh_cache=True,
        )
        if not call.ok:
            raise RuntimeError(f"position_list_query failed: {call.error}")
        step.add(f"{len(call.rows)} position(s). Columns: {', '.join(call.columns)}.", "")
        table = []
        values: dict[str, Decimal] = {}
        max_decimals = 0
        for row in call.rows:
            code = raw_text(row.get("code"))
            places = decimals_of(row.get("qty"))
            max_decimals = max(max_decimals, places or 0)
            nominal = to_dec(row.get("nominal_price"))
            value = to_dec(row.get("market_val"))
            if code in TRADE_UNIVERSE:
                if nominal is not None:
                    self.facts.nominal[code] = nominal
                if value is not None:
                    values[code] = value
            table.append(
                (
                    code,
                    raw_text(row.get("qty")),
                    "" if places is None else places,
                    SPEC_BASELINE_QTY.get(code, ""),
                    raw_text(row.get("can_sell_qty")),
                    raw_text(row.get("cost_price")),
                    raw_text(row.get("average_cost")),
                    raw_text(row.get("diluted_cost")),
                    raw_text(row.get("nominal_price")),
                    raw_text(row.get("market_val")),
                    raw_text(row.get("currency")),
                    raw_text(row.get("position_market")),
                )
            )
        step.add(
            *md_table(
                (
                    "code",
                    "qty",
                    "decimals",
                    "qty in spec",
                    "can_sell_qty",
                    "cost_price",
                    "average_cost",
                    "diluted_cost",
                    "nominal_price",
                    "market_val",
                    "currency",
                    "position_market",
                ),
                table,
            ),
            "",
            f"Most decimal places seen in a position quantity: {max_decimals}.",
        )
        total = sum(values.values(), Decimal(0))
        if total > 0:
            weights = [
                (
                    code,
                    fmt(values.get(code)),
                    f"{values.get(code, Decimal(0)) / total * 100:.2f}%",
                    f"{TARGET_WEIGHTS[code] * 100:.0f}%",
                )
                for code in TRADE_UNIVERSE
            ]
            step.add("", *md_table(("ETF", "market_val", "weight now", "target"), weights))
        absent = [code for code in TRADE_UNIVERSE if code not in values]
        if absent:
            step.add("", "No position found for: " + ", ".join(absent) + ".")

    # ---- P5 ----

    def p5_quotes(self, step: Step) -> None:
        now = self.now_utc()
        got: dict[str, dict[str, Any]] = {}
        core = self.call(step, self.quote, "get_market_snapshot", code_list=list(TRADE_UNIVERSE))
        if core.ok:
            got.update({raw_text(row.get("code")): row for row in core.rows})
        else:
            step.problem(f"snapshot of the three ETFs failed: {core.error}")
        failures: list[tuple[str, str]] = []
        for code in WATCHLIST:  # one call each, so a missing quote right stays isolated
            single = self.call(step, self.quote, "get_market_snapshot", code_list=[code])
            if single.ok and single.rows:
                got[code] = single.rows[0]
            else:
                failures.append((code, single.error or "no row returned"))

        table = []
        for code in (*TRADE_UNIVERSE, *WATCHLIST):
            row = got.get(code)
            if row is None:
                continue
            bid = to_dec(row.get("bid_price"))
            ask = to_dec(row.get("ask_price"))
            last = to_dec(row.get("last_price"))
            prev = to_dec(row.get("prev_close_price"))
            self.facts.prices[code] = {"bid": bid, "ask": ask, "last": last, "prev": prev}
            spread = (ask - bid) / ask * 10000 if bid is not None and ask and ask > 0 else None
            jump = (ask / prev - 1) * 100 if ask is not None and prev and prev > 0 else None
            stamp = parse_local(row.get("update_time"), KL if code.startswith("MY.") else NY)
            age = (now - stamp).total_seconds() if stamp is not None else None
            table.append(
                (
                    code,
                    raw_text(row.get("bid_price")),
                    raw_text(row.get("ask_price")),
                    raw_text(row.get("last_price")),
                    raw_text(row.get("prev_close_price")),
                    "n/a" if spread is None else f"{spread:.1f}",
                    "n/a" if jump is None else f"{jump:+.2f}%",
                    raw_text(row.get("update_time")),
                    "n/a" if age is None else f"{age:,.0f}",
                    raw_text(row.get("sec_status")),
                )
            )
            if code in TRADE_UNIVERSE:
                self._quote_gate_preview(step, code, bid, ask, spread, jump, age)
        step.add(
            "",
            "Quote age assumes `update_time` is New York time for US codes and Malaysia time "
            "for MY codes. A large or negative age outside market hours is expected.",
            "",
            *md_table(
                (
                    "code",
                    "bid",
                    "ask",
                    "last",
                    "prev close",
                    "spread bps",
                    "ask vs prev close",
                    "update_time",
                    "age s",
                    "sec_status",
                ),
                table,
            ),
        )
        if failures:
            step.add(
                "",
                "Watchlist quotes that failed (this must never block a purchase):",
                "",
                *md_table(("code", "error"), failures),
            )
        missing_core = [code for code in TRADE_UNIVERSE if code not in got]
        if missing_core:
            step.problem("no quote for " + ", ".join(missing_core))

    def _quote_gate_preview(
        self,
        step: Step,
        code: str,
        bid: Decimal | None,
        ask: Decimal | None,
        spread: Decimal | None,
        jump: Decimal | None,
        age: float | None,
    ) -> None:
        """Gate G8 on this quote. Outside market hours failures are normal."""
        failed = []
        if bid is None or ask is None or bid <= 0 or ask <= 0:
            failed.append("bid or ask missing or not positive")
        elif ask < bid:
            failed.append("ask below bid")
        if spread is not None and spread > SPREAD_LIMIT_BPS[code]:
            failed.append(f"spread {spread:.1f} bps above {SPREAD_LIMIT_BPS[code]}")
        if jump is not None and abs(jump) > 8:
            failed.append(f"ask {jump:+.2f}% from the previous close")
        if age is not None and age > 60:
            failed.append(f"quote {age:,.0f} s old")
        verdict = "would pass" if not failed else "would fail: " + "; ".join(failed)
        step.add(f"- Gate G8 for {code} right now: {verdict}.")

    # ---- P6 ----

    def p6_calendar(self, step: Step) -> None:
        now = self.now_utc()
        state = self.call(step, self.quote, "get_market_state", code_list=list(TRADE_UNIVERSE))
        if state.ok:
            step.add(
                f"Now: {now.astimezone(NY):%Y-%m-%d %H:%M} New York, "
                f"{now.astimezone(KL):%Y-%m-%d %H:%M} Malaysia.",
                "",
                *md_table(
                    ("code", "market_state"),
                    [
                        (raw_text(r.get("code")), raw_text(r.get("market_state")))
                        for r in state.rows
                    ],
                ),
                "",
            )
        else:
            step.problem(f"get_market_state failed: {state.error}")

        start = now.astimezone(NY).date()
        end = start + timedelta(days=60)
        days_call = self.call(
            step,
            self.quote,
            "request_trading_days",
            market=self.sdk.TradeDateMarket.US,
            start=start.isoformat(),
            end=end.isoformat(),
        )
        if not days_call.ok:
            raise RuntimeError(f"request_trading_days failed: {days_call.error}")
        broker = {
            raw_text(row.get("time"))[:10]: raw_text(row.get("trade_date_type"))
            for row in days_call.rows
        }
        partial = sorted(day for day, kind in broker.items() if kind != "WHOLE")
        weekdays = [
            (start + timedelta(days=offset)).isoformat()
            for offset in range((end - start).days + 1)
            if (start + timedelta(days=offset)).weekday() < 5
        ]
        closed = [day for day in weekdays if day not in broker]
        step.add(
            f"Broker trading days from {start} to {end}: {len(broker)}.",
            "Days that are not `WHOLE`: "
            + (", ".join(f"{day} {broker[day]}" for day in partial) or "none")
            + ".",
            "Weekdays the broker lists as closed: " + (", ".join(closed) or "none") + ".",
            "",
        )
        expectations = (
            ("2026-11-26", None, "closed (Thanksgiving)"),
            ("2026-11-27", "MORNING", "half-day"),
            ("2026-12-24", "MORNING", "half-day"),
            ("2026-12-25", None, "closed (Christmas)"),
        )
        rows = []
        for day, expected_kind, meaning in expectations:
            if not start.isoformat() <= day <= end.isoformat():
                rows.append((day, meaning, "outside this window", ""))
                continue
            seen = broker.get(day)
            ok = seen == expected_kind
            rows.append((day, meaning, seen or "absent", "pass" if ok else "FAIL"))
            if not ok:
                step.problem(f"{day}: expected {meaning}, broker says {seen or 'absent'}")
        step.add(*md_table(("Date", "Plan expects", "Broker says", "Result"), rows), "")

        view = calendar_view(start, end)
        if view is None:
            step.add("exchange-calendars was not available, so no second opinion.")
            return
        sessions, early = view
        only_calendar = sorted(sessions - set(broker))
        only_broker = sorted(set(broker) - sessions)
        early_mismatch = sorted(
            day for day in sessions & set(broker) if (day in early) != (broker[day] != "WHOLE")
        )
        if only_calendar or only_broker or early_mismatch:
            step.problem("the broker's trading days differ from exchange-calendars XNYS")
            step.add(
                "Against exchange-calendars XNYS: open only in the calendar: "
                + (", ".join(only_calendar) or "none")
                + "; open only at the broker: "
                + (", ".join(only_broker) or "none")
                + "; early-close disagreement: "
                + (", ".join(early_mismatch) or "none")
                + "."
            )
            self.extras.append("Broker trading days disagree with exchange-calendars; see P6.")
        else:
            step.add("exchange-calendars XNYS agrees with the broker on every day of the window.")

    # ---- P7 ----

    def p7_max_buy(self, step: Step) -> None:
        acc_id = self.need_account()
        sdk = self.sdk
        observed: list[tuple[str, Decimal, Decimal]] = []
        table = []
        for code in TRADE_UNIVERSE:
            quote = self.facts.prices.get(code, {})
            price = quote.get("ask") or quote.get("last") or self.facts.nominal.get(code)
            if price is None or price <= 0:
                step.problem(f"no price for {code}, so its maximum quantity was not asked")
                continue
            call = self.call(
                step,
                self.trade,
                "acctradinginfo_query",
                order_type=sdk.OrderType.MARKET,
                code=code,
                price=float(price),
                trd_env=sdk.TrdEnv.REAL,
                acc_id=acc_id,
                session=sdk.Session.RTH,
            )
            asked_as = "market, regular session"
            if not call.ok:
                first_error = call.error
                call = self.call(
                    step,
                    self.trade,
                    "acctradinginfo_query",
                    order_type=sdk.OrderType.NORMAL,
                    code=code,
                    price=float(price),
                    trd_env=sdk.TrdEnv.REAL,
                    acc_id=acc_id,
                )
                asked_as = f"limit (the market-order form failed: {first_error})"
            if not call.ok or not call.rows:
                step.problem(f"acctradinginfo_query for {code} failed: {call.error}")
                continue
            row = call.rows[0]
            cash_qty = to_dec(row.get("max_cash_buy"))
            margin_qty = to_dec(row.get("max_cash_and_margin_buy"))
            if cash_qty is not None:
                observed.append((code, price, cash_qty))
            table.append(
                (
                    code,
                    fmt(price, 3),
                    raw_text(row.get("max_cash_buy")),
                    fmt(cash_qty * price if cash_qty is not None else None),
                    raw_text(row.get("max_cash_and_margin_buy")),
                    fmt(margin_qty * price if margin_qty is not None else None),
                    asked_as,
                )
            )
        if not table:
            raise RuntimeError("no maximum quantity could be read")
        step.add(
            *md_table(
                (
                    "code",
                    "price used",
                    "max_cash_buy",
                    "in USD",
                    "max_cash_and_margin_buy",
                    "in USD",
                    "asked as",
                ),
                table,
            ),
            "",
        )
        self._judge_max_cash_buy(step, observed)

    def _judge_max_cash_buy(
        self, step: Step, observed: Sequence[tuple[str, Decimal, Decimal]]
    ) -> None:
        """U6: which cash figure does max_cash_buy reflect, USD only or USD plus ringgit?"""
        gross = self.facts.gross_usd
        us_cash = self.facts.us_cash
        if not observed or gross is None or us_cash is None:
            self.answers["U6"] = (
                "Not determined: the cash figures of P3 or the quantities are missing."
            )
            return
        usd_only = max(Decimal(0), us_cash)
        whole = all(qty == qty.to_integral_value() for _, _, qty in observed)
        code, price, qty = min(observed, key=lambda item: item[1])
        low = qty * price
        high = (qty + 1) * price if whole else low * Decimal("1.03")
        if not whole:
            low *= Decimal("0.97")
        fits_usd = low <= usd_only < high
        fits_both = low <= gross < high
        if fits_both and not fits_usd:
            verdict = "Yes: it matches USD cash plus ringgit"
        elif fits_usd and not fits_both:
            verdict = "No: it matches USD cash alone"
        elif fits_usd and fits_both:
            verdict = "Cannot tell: both cash figures fall in the same step"
        else:
            verdict = "Unclear: neither cash figure fits"
        detail = (
            f"{code} max_cash_buy {qty} at {fmt(price, 3)} means cash between {fmt(low)} and "
            f"{fmt(high)} USD; USD cash alone is {fmt(usd_only)}, USD plus ringgit is {fmt(gross)}"
        )
        units = "whole shares only" if whole else "fractional quantities"
        self.answers["U6"] = f"{verdict}. {detail}. The API answers in {units}."
        step.add(f"{verdict}. {detail}.", f"The quantities come back as {units}.")
        if whole:
            self.extras.append(
                "max_cash_buy is in whole shares, so it cannot confirm a purchase of less "
                "than one share (plan 6.14 uses it as a check)."
            )

    # ---- P8 ----

    def p8_orders_and_fees(self, step: Step) -> None:
        acc_id = self.need_account()
        sdk = self.sdk
        now_ny = self.now_utc().astimezone(NY)
        window_end = now_ny + timedelta(days=1)
        oldest = now_ny - timedelta(days=self.cfg.history_days)
        orders: dict[str, dict[str, Any]] = {}
        columns: list[str] = []
        while window_end > oldest:
            window_start = max(oldest, window_end - timedelta(days=90))
            call = self.call(
                step,
                self.trade,
                "history_order_list_query",
                status_filter_list=[],
                code="",
                start=window_start.strftime("%Y-%m-%d %H:%M:%S"),
                end=window_end.strftime("%Y-%m-%d %H:%M:%S"),
                trd_env=sdk.TrdEnv.REAL,
                acc_id=acc_id,
            )
            if call.ok:
                columns = columns or call.columns
                for row in call.rows:
                    orders.setdefault(raw_text(row.get("order_id")), row)
            else:
                step.problem(
                    f"order history {window_start:%Y-%m-%d} to {window_end:%Y-%m-%d} failed: "
                    f"{call.error}"
                )
            window_end = window_start
        if not columns and not orders:
            raise RuntimeError("no order history window could be read")

        ordered = sorted(
            orders.values(), key=lambda r: raw_text(r.get("create_time")), reverse=True
        )
        filled = [r for r in ordered if (to_dec(r.get("dealt_qty")) or Decimal(0)) > 0]
        self.facts.filled_orders = filled
        tally = Counter(
            (raw_text(r.get("trd_side")), raw_text(r.get("order_status"))) for r in ordered
        )
        step.add(
            f"{len(ordered)} order(s) in the last {self.cfg.history_days} days, "
            f"{len(filled)} with a fill. Columns: {', '.join(columns)}.",
            "",
            *md_table(
                ("trd_side", "order_status", "count"),
                [(side, status, count) for (side, status), count in sorted(tally.items())],
            ),
            "",
        )
        if not filled:
            self.answers["U3"] = "Not determined: no filled order in the history that was read."
            return

        fees: dict[str, dict[str, Any]] = {}
        ids = [raw_text(r.get("order_id")) for r in filled][:800]
        for offset in range(0, len(ids), 400):
            fee_call = self.call(
                step,
                self.trade,
                "order_fee_query",
                order_id_list=ids[offset : offset + 400],
                trd_env=sdk.TrdEnv.REAL,
                acc_id=acc_id,
            )
            if fee_call.ok:
                fees.update({raw_text(row.get("order_id")): row for row in fee_call.rows})
            else:
                step.problem(f"order_fee_query failed: {fee_call.error}")

        self._order_shape(step, filled)
        fx = self.facts.fx_ref
        if fx is None:
            step.problem("no exchange rate from P3, so the fee model was not evaluated")
            self.answers["U3"] = "Not determined: no exchange rate for the stamp-duty estimate."
            return
        buy = "BUY"
        checks = [
            check
            for order in filled
            if raw_text(order.get("code")) in TRADE_UNIVERSE
            and raw_text(order.get("trd_side")) == buy
            and (check := check_order_fee(order, fees.get(raw_text(order.get("order_id"))), fx))
            is not None
        ]
        self._fee_report(step, checks, fx)
        others = [
            order
            for order in filled
            if raw_text(order.get("code")) not in TRADE_UNIVERSE
            or raw_text(order.get("trd_side")) != buy
        ]
        if others:
            rows = []
            for order in others[:15]:
                fee = fees.get(raw_text(order.get("order_id")), {})
                rows.append(
                    (
                        raw_text(order.get("create_time")),
                        raw_text(order.get("code")),
                        raw_text(order.get("trd_side")),
                        raw_text(order.get("dealt_qty")),
                        raw_text(order.get("dealt_avg_price")),
                        raw_text(fee.get("fee_amount", NA)),
                        self._fee_items_text(fee.get("fee_details") or ()),
                    )
                )
            step.add(
                "",
                f"Other filled orders, not compared with the model ({len(others)}, newest 15):",
                "",
                *md_table(
                    ("create_time", "code", "side", "dealt_qty", "avg price", "fee", "fee items"),
                    rows,
                ),
            )

    @staticmethod
    def _fee_items_text(details: Iterable[Any]) -> str:
        parts = []
        for entry in details:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                parts.append(f"{entry[0]}={raw_text(entry[1])}")
        return "; ".join(parts) or "none"

    def _order_shape(self, step: Step, filled: Sequence[Mapping[str, Any]]) -> None:
        """What order rows look like: quantity precision, the amount field, the time zone."""
        fractional = [r for r in filled if (to_dec(r.get("dealt_qty")) or Decimal(0)) < 1]
        qty_places = max((decimals_of(r.get("qty")) or 0 for r in filled), default=0)
        dealt_places = max((decimals_of(r.get("dealt_qty")) or 0 for r in filled), default=0)
        with_amount = sum(to_dec(r.get("amount")) is not None for r in filled)
        self.facts.order_time_zone = infer_order_time_zone(
            [r.get("create_time") for r in fractional]
        )
        sessions = Counter(raw_text(r.get("session")) for r in filled)
        types = Counter(raw_text(r.get("order_type")) for r in filled)
        step.add(
            *md_table(
                ("Order record property", "Value"),
                [
                    ("Filled orders under one share", len(fractional)),
                    ("Most decimals in `qty`", qty_places),
                    ("Most decimals in `dealt_qty`", dealt_places),
                    ("Orders with an `amount` value", f"{with_amount} of {len(filled)}"),
                    ("`order_type` values", dict(types)),
                    ("`session` values", dict(sessions)),
                    ("Zone of `create_time`", self.facts.order_time_zone),
                ],
            ),
            "",
        )
        self.extras.append(
            f"Order records: `dealt_qty` carries up to {dealt_places} decimals and `qty` up to "
            f"{qty_places}; `amount` is filled on {with_amount} of {len(filled)} filled orders. "
            "Manual-fill matching (plan 6.13) multiplies dealt_qty by dealt_avg_price, so it "
            "needs 4 decimals here."
        )
        self.extras.append(f"Order timestamps look like {self.facts.order_time_zone}.")

    def _fee_report(self, step: Step, checks: Sequence[FeeCheck], fx: Decimal) -> None:
        if not checks:
            self.answers["U3"] = "Not determined: no filled buy order of IVV, CIBR or ARTY found."
            step.add("No filled buy order of the three ETFs was found, so no fee comparison.")
            return
        judged = [c for c in checks if c.matches is not None]
        matched = [c for c in judged if c.matches]
        rows = []
        for check in checks[:40]:
            rows.append(
                (
                    check.when,
                    check.code,
                    check.qty,
                    fmt(check.avg_price, 4),
                    fmt(check.amount_usd),
                    "under 1 share" if check.qty < 1 else "1 share or more",
                    fmt(check.actual, 4),
                    fmt(check.expected, 4),
                    "n/a" if check.diff is None else f"{check.diff:+.4f}",
                    {True: "match", False: "MISS", None: "no fee data"}[check.matches],
                    "; ".join(f"{title}={fmt(value, 4)}" for title, value in check.items) or "none",
                )
            )
        step.add(
            f"Fee model {FEE_MODEL_VERSION} against real fees, tolerance USD {FEE_TOLERANCE_USD}. "
            f"Stamp duty in the model uses the rate {fmt(fx, 4)} unless the broker itemises it.",
            "",
            *md_table(
                (
                    "create_time",
                    "code",
                    "dealt_qty",
                    "avg price",
                    "amount USD",
                    "tier",
                    "actual fee",
                    "model fee",
                    "diff",
                    "result",
                    "fee items from the broker",
                ),
                rows,
            ),
            "",
        )
        titles = Counter(title for check in checks for title, _ in check.items)
        if titles:
            step.add(
                "Fee item names seen: "
                + ", ".join(f"{title} ({count})" for title, count in titles.most_common())
                + ".",
            )
        rates = [c.stamp_rate for c in checks if c.stamp_rate is not None]
        if rates:
            step.add(
                "Ringgit per dollar implied by itemised stamp duty: "
                + ", ".join(fmt(rate, 4) for rate in rates[:10])
                + "."
            )
        else:
            step.add("No fee item looked like stamp duty, so its rate could not be derived.")
        self.answers["U3"] = (
            f"{len(matched)} of {len(judged)} past buy orders of the three ETFs match fee model "
            f"{FEE_MODEL_VERSION} within USD {FEE_TOLERANCE_USD}"
            + (
                f"; {len(checks) - len(judged)} had no fee data"
                if len(judged) < len(checks)
                else ""
            )
            + ". Details in P8."
        )
        if len(matched) < len(judged):
            step.problem(f"{len(judged) - len(matched)} order(s) miss the fee model")

    # ---- P9 ----

    def p9_cash_flows(self, step: Step) -> None:
        acc_id = self.need_account()
        today = self.now_utc().astimezone(NY).date()
        trade_days = sorted(
            {
                raw_text(o.get("create_time"))[:10]
                for o in self.facts.filled_orders
                if raw_text(o.get("code")).startswith("US.")
            },
            reverse=True,
        )[:8]
        wanted: set[date] = set()
        for text in trade_days:
            try:
                first = date.fromisoformat(text)
            except ValueError:
                continue
            wanted.update(first + timedelta(days=offset) for offset in range(6))
        if not wanted:
            wanted = {today - timedelta(days=offset) for offset in range(10)}
            step.add("No past US purchase was found, so the last 10 days were read instead.", "")
        days = sorted(day for day in wanted if day <= today)[-self.cfg.max_cashflow_days :]
        if not days:
            raise StepSkipped("no clearing date to read")
        flows: list[dict[str, Any]] = []
        failures = 0
        for day in days:
            call = self.call(
                step,
                self.trade,
                "get_acc_cash_flow",
                clearing_date=day.isoformat(),
                trd_env=self.sdk.TrdEnv.REAL,
                acc_id=acc_id,
            )
            if call.ok:
                flows.extend(call.rows)
            else:
                failures += 1
                if failures <= 3:
                    step.problem(f"cash flow for {day} failed: {call.error}")
        if failures == len(days) and days:
            raise RuntimeError("every cash-flow request failed")
        step.add(
            f"Read {len(days)} clearing date(s) from {days[0]} to {days[-1]}: "
            f"{len(flows)} entr{'y' if len(flows) == 1 else 'ies'}.",
            "",
        )
        if not flows:
            self.answers["U4"] = "Not determined: no cash-flow entry on the dates that were read."
            return

        kinds = Counter(
            (
                raw_text(f.get("cashflow_type")),
                raw_text(f.get("currency")),
                raw_text(f.get("cashflow_direction")),
            )
            for f in flows
        )
        step.add(
            "Kinds of entry seen:",
            "",
            *md_table(
                ("cashflow_type", "currency", "direction", "count"),
                [(kind, cur, way, count) for (kind, cur, way), count in sorted(kinds.items())],
            ),
            "",
            "Entries, newest first (long digit runs in remarks are masked):",
            "",
            *md_table(
                (
                    "clearing_date",
                    "settlement_date",
                    "currency",
                    "cashflow_type",
                    "direction",
                    "amount",
                    "remark",
                ),
                [
                    (
                        raw_text(f.get("clearing_date")),
                        raw_text(f.get("settlement_date")),
                        raw_text(f.get("currency")),
                        raw_text(f.get("cashflow_type")),
                        raw_text(f.get("cashflow_direction")),
                        raw_text(f.get("cashflow_amount")),
                        mask_digit_runs(raw_text(f.get("cashflow_remark"))),
                    )
                    for f in sorted(
                        flows, key=lambda f: raw_text(f.get("clearing_date")), reverse=True
                    )[:120]
                ],
            ),
            "",
        )
        self._judge_sweeps(step, flows, trade_days)

    @staticmethod
    def _flow_text(flow: Mapping[str, Any]) -> str:
        return (
            f"{raw_text(flow.get('cashflow_type'))} {raw_text(flow.get('cashflow_remark'))}".lower()
        )

    def _judge_sweeps(
        self, step: Step, flows: Sequence[Mapping[str, Any]], trade_days: Sequence[str]
    ) -> None:
        """U4: find currency-conversion entries, their dates and their rates."""
        fx_words = ("exchang", "conver", "forex", "fx", "换汇", "兑换")
        interest_words = ("interest", "financing", "利息")
        conversions: dict[str, dict[str, Decimal]] = {}
        interest_rows = []
        for flow in flows:
            text = self._flow_text(flow)
            amount = to_dec(flow.get("cashflow_amount"))
            day = raw_text(flow.get("clearing_date"))[:10]
            if any(word in text for word in interest_words):
                interest_rows.append(
                    (day, raw_text(flow.get("currency")), raw_text(flow.get("cashflow_amount")))
                )
            if amount is None or not any(word in text for word in fx_words):
                continue
            bucket = conversions.setdefault(day, {})
            currency = raw_text(flow.get("currency"))
            bucket[currency] = bucket.get(currency, Decimal(0)) + abs(amount)

        if interest_rows:
            step.problem("interest-like cash-flow entries exist")
            step.add(
                "Entries that look like interest:",
                "",
                *md_table(("clearing_date", "currency", "amount"), interest_rows),
                "",
            )
            self.extras.append(
                f"{len(interest_rows)} past cash-flow entr"
                f"{'y looks' if len(interest_rows) == 1 else 'ies look'} like interest. See P9."
            )
        else:
            step.add("No entry looks like interest.", "")

        rows = []
        notes: list[str] = []
        for day in sorted(conversions):
            sides = conversions[day]
            myr = sides.get("MYR")
            usd = sides.get("USD")
            rate = myr / usd if myr and usd else None
            earlier = [d for d in trade_days if d <= day]
            trade_day = max(earlier) if earlier else None
            gap = ""
            if trade_day is not None:
                gap_days = (date.fromisoformat(day) - date.fromisoformat(trade_day)).days
                gap = f"{gap_days} day(s) after the purchase of {trade_day}"
            bnm_text = ""
            if rate is not None and not self.cfg.skip_bnm and len(notes) < 6:
                reference = self.bnm(day)
                ref_rate = reference.rate if reference else None
                if ref_rate is not None:
                    bnm_text = f"{fmt(ref_rate, 4)} ({(rate / ref_rate - 1) * 100:+.3f}%)"
            rows.append((day, fmt(myr), fmt(usd), fmt(rate, 4), bnm_text, gap))
            if rate is not None:
                notes.append(f"{day} at {fmt(rate, 4)}" + (f", {gap}" if gap else ""))
        if rows:
            step.add(
                "Entries that look like currency conversion, by clearing date:",
                "",
                *md_table(
                    ("clearing_date", "MYR", "USD", "MYR per USD", "BNM that day", "timing"), rows
                ),
            )
        if notes:
            self.answers["U4"] = "Conversions found: " + "; ".join(notes[:6]) + "."
            if self.facts.fx_implied is not None:
                self.answers["U5"] = (
                    self.answers.get("U5", "") + " Sweep rates for comparison are in P9."
                ).strip()
        else:
            self.answers["U4"] = (
                "Not determined automatically: no entry was recognised as a currency conversion. "
                "The kinds of entry are listed in P9 for the executor to read."
            )
            step.add("No entry was recognised as a currency conversion by its name.")

    # ---- P10 ----

    def p10_today_orders(self, step: Step) -> None:
        acc_id = self.need_account()
        call = self.call(
            step,
            self.trade,
            "order_list_query",
            order_id="",
            status_filter_list=[],
            trd_env=self.sdk.TrdEnv.REAL,
            acc_id=acc_id,
            refresh_cache=True,
        )
        if not call.ok:
            raise RuntimeError(f"order_list_query failed: {call.error}")
        now = self.now_utc()
        step.add(
            f"{len(call.rows)} order(s) today. Columns: {', '.join(call.columns)}.",
            f"Read at {now.astimezone(NY):%Y-%m-%d %H:%M:%S} New York, "
            f"{now.astimezone(KL):%Y-%m-%d %H:%M:%S} Malaysia.",
            "Zone of order timestamps, judged from past orders in P8: "
            + (self.facts.order_time_zone or "not judged (P8 did not run)")
            + ".",
        )
        if call.rows:
            step.add(
                "",
                *md_table(
                    (
                        "order_id",
                        "code",
                        "trd_side",
                        "order_type",
                        "order_status",
                        "qty",
                        "dealt_qty",
                        "dealt_avg_price",
                        "amount",
                        "create_time",
                        "updated_time",
                        "session",
                        "remark set",
                    ),
                    [
                        (
                            mask_tail(row.get("order_id"), 6),
                            raw_text(row.get("code")),
                            raw_text(row.get("trd_side")),
                            raw_text(row.get("order_type")),
                            raw_text(row.get("order_status")),
                            raw_text(row.get("qty")),
                            raw_text(row.get("dealt_qty")),
                            raw_text(row.get("dealt_avg_price")),
                            raw_text(row.get("amount")),
                            raw_text(row.get("create_time")),
                            raw_text(row.get("updated_time")),
                            raw_text(row.get("session")),
                            "yes" if raw_text(row.get("remark")) else "no",
                        )
                        for row in call.rows[:30]
                    ],
                ),
            )

    # ---- P11 ----

    def p11_memory(self, step: Step) -> None:
        found = self.processes()
        own_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if found:
            step.add(
                *md_table(
                    ("process", "pid", "RSS MB", "peak RSS MB", "swap MB", "virtual MB", "up for"),
                    [
                        (
                            p.name,
                            p.pid,
                            f"{p.rss_kb / 1024:.0f}",
                            "n/a" if p.peak_rss_kb is None else f"{p.peak_rss_kb / 1024:.0f}",
                            "n/a" if p.swap_kb is None else f"{p.swap_kb / 1024:.0f}",
                            f"{p.vsz_kb / 1024:.0f}",
                            str(timedelta(seconds=p.uptime_s)),
                        )
                        for p in found
                    ],
                ),
            )
            total = sum(p.rss_kb for p in found) / 1024
            self.answers["U9"] = (
                f"OpenD uses {total:.0f} MB of memory (RSS) now, "
                f"{len(found)} process(es); this probe peaked at {own_kb / 1024:.0f} MB."
            )
        else:
            step.add(
                "No OpenD process is visible on this Linux side. If OpenD runs on Windows, "
                "read its memory in Task Manager."
            )
            self.answers["U9"] = (
                "Not determined: no OpenD process visible here "
                f"(this probe itself peaked at {own_kb / 1024:.0f} MB)."
            )
        step.add(
            "",
            f"This probe's own peak memory: {own_kb / 1024:.0f} MB. The bot loads the same SDK, "
            "so it is a first hint of the bot's size.",
        )


# --------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------


def write_step_raw(directory: Path, step: Step) -> Path:
    """Full answers of one step. data/ is gitignored; agents do not read it."""
    name = re.sub(r"[^a-z0-9]+", "_", step.title.lower()).strip("_")
    path = directory / f"{step.key[0]}{int(step.key[1:]):02d}_{name}.json"
    payload = {
        "probe": step.key,
        "title": step.title,
        "status": step.status,
        "problems": step.problems,
        "calls": [vars(call) for call in step.calls],
    }
    path.write_text(
        json.dumps(payload, default=json_default, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )
    return path


def build_report(probe: Probe, raw_dir: Path, interrupted: bool) -> str:
    cfg = probe.cfg
    start = probe.started_utc
    counts = Counter(step.status for step in probe.steps)
    summary = ", ".join(f"{count} {status}" for status, count in sorted(counts.items()))
    try:
        raw_shown = raw_dir.relative_to(REPO_ROOT)
    except ValueError:
        raw_shown = raw_dir
    lines = [
        "# Mammon probe report",
        "",
        "This file holds account figures. It stays in the gitignored `AGENTS/` folder and is "
        "never pasted into a web search or an outside tool. Account and order identifiers "
        "show only their last characters.",
        "",
        *md_table(
            ("", ""),
            [
                (
                    "Run at",
                    f"{start:%Y-%m-%d %H:%M:%S} UTC, {start.astimezone(KL):%Y-%m-%d %H:%M} "
                    f"Malaysia, {start.astimezone(NY):%Y-%m-%d %H:%M} New York",
                ),
                (
                    "OpenD",
                    f"{cfg.host}:{cfg.port}, encrypted channel: "
                    f"{'yes' if cfg.rsa_key_path else 'no'}, version {probe.facts.server_ver}",
                ),
                ("SDK", f"moomoo-api {getattr(probe.sdk, '__version__', 'unknown')}"),
                (
                    "Account",
                    mask_tail(probe.facts.acc_id) if probe.facts.acc_id else "not resolved",
                ),
                ("Probes", summary + (" (interrupted with Ctrl-C)" if interrupted else "")),
                ("Raw answers", f"`{raw_shown}/`"),
            ],
        ),
        "",
    ]
    if cfg.trade_password_configured:
        lines += [
            "**Warning:** `TRD_PWD_MD5` is set. The plan keeps it empty until phase 8, and the "
            "bot will refuse to start below `LIVE_API` while it is set. This probe never uses it.",
            "",
        ]
    lines += [
        "## Answers to plan section 4.3",
        "",
        *md_table(
            ("#", "Question", "Answer from this run"),
            [
                (key, question, probe.answers.get(key, "Not determined in this run."))
                for key, question in UNKNOWNS
            ],
        ),
        "",
        "## Other observations",
        "",
        *([f"- {note}" for note in probe.extras] or ["- None."]),
        "",
    ]
    for step in probe.steps:
        lines += [f"## {step.key}: {step.title}", "", f"Status: **{step.status}**."]
        if step.calls:
            tally = Counter((call.api, "ok" if call.ok else "error") for call in step.calls)
            lines.append(
                "Calls: "
                + ", ".join(
                    f"{api} x{count} {state}" for (api, state), count in sorted(tally.items())
                )
                + "."
            )
        if step.problems:
            lines += ["", "Problems:", "", *[f"- {text}" for text in step.problems]]
        lines += ["", *step.lines, ""]
    return "\n".join(lines).rstrip() + "\n"


def run_probe(
    sdk: Any,
    cfg: Config,
    selected: frozenset[str],
    *,
    pacer: Pacer | None = None,
    **probe_kwargs: Any,
) -> tuple[int, Probe]:
    """Open the contexts, run the steps, write the outputs. Returns (exit code, probe)."""
    quote_raw, trade_raw = open_contexts(sdk, cfg)
    probe = Probe(
        sdk,
        ReadOnlyProxy(quote_raw, READ_ONLY_QUOTE_CALLS, "quote"),
        ReadOnlyProxy(trade_raw, READ_ONLY_TRADE_CALLS, "trade"),
        cfg,
        pacer=pacer or Pacer(MIN_INTERVAL_S),
        **probe_kwargs,
    )
    raw_dir = cfg.out_dir / probe.started_utc.strftime("%Y%m%dT%H%M%SZ")
    raw_dir.mkdir(parents=True, exist_ok=True)
    interrupted = False

    def save_step(step: Step) -> None:
        write_step_raw(raw_dir, step)  # after every step, so an interrupted run keeps its data

    try:
        probe.run(selected, on_step_done=save_step)
    except KeyboardInterrupt:
        interrupted = True
        print("\nInterrupted. Writing what was collected so far.", flush=True)
    finally:
        for context in (probe.quote, probe.trade):
            try:
                context.close()
            except Exception as exc:
                print(f"note: closing a connection failed: {exc}", file=sys.stderr)
    report = build_report(probe, raw_dir, interrupted)
    cfg.report_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.report_path.write_text(report, encoding="utf-8")
    (raw_dir / "PROBE_REPORT.md").write_text(report, encoding="utf-8")
    if interrupted:
        return 130, probe
    return (1 if any(step.status == "failed" for step in probe.steps) else 0), probe


def main(argv: Sequence[str] | None = None) -> int:
    os.umask(0o077)  # probe output holds account data: owner-only files
    args = parse_args(argv)
    try:
        cfg = build_config(args, os.environ)
        selected = selected_steps(args.only)
    except ProbeAbort as exc:
        print(f"Cannot start: {exc}", file=sys.stderr)
        return 2
    print(
        f"Read-only probe of OpenD at {cfg.host}:{cfg.port}, account ending {cfg.acc_suffix}.\n"
        "It reads state and history. It cannot unlock trading or touch an order.\n",
        flush=True,
    )
    reason = tcp_reachable(cfg.host, cfg.port)
    if reason is not None:
        print(
            f"Nothing answers at {cfg.host}:{cfg.port} ({reason}).\n"
            "Start OpenD and wait until it says the login succeeded, then run this again.\n"
            "If OpenD runs on Windows, set MOOMOO_HOST to the Windows address as seen from WSL2.",
            file=sys.stderr,
        )
        return 2
    try:
        code, probe = run_probe(load_sdk(), cfg, selected)
    except ProbeAbort as exc:
        print(f"Cannot start: {exc}", file=sys.stderr)
        return 2
    print()
    for key, question in UNKNOWNS:
        print(f"{key}  {question}\n    {probe.answers.get(key, 'Not determined in this run.')}")
    failed = [step.key for step in probe.steps if step.status == "failed"]
    partial = [step.key for step in probe.steps if step.status == "partial"]
    print(
        f"\nReport: {cfg.report_path}\nRaw answers: {cfg.out_dir}/\n"
        + (f"Failed: {', '.join(failed)}\n" if failed else "")
        + (f"Completed with remarks: {', '.join(partial)}\n" if partial else "")
        + "Next: tell the executor the probe has run. Do not paste the report into outside tools."
    )
    return code


if __name__ == "__main__":
    sys.exit(main())
