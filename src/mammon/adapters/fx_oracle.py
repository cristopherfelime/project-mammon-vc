"""`FxRatePort` on Bank Negara Malaysia's public exchange-rate API (plan 6.9).

The broker's own rate comes from the two `total_assets` figures (`domain/cash.choose_fx`).
This adapter supplies the independent rate that gate G10 compares it with, and the
fallback when the account is too small to imply a rate.

Facts used (finding F12): the default answer is the 11:30 session, whose `middle_rate`
can be null, so the request asks for `session=1700&quote=rm`. When `middle_rate` is still
null, the mean of the buying and selling rates is used (plan 6.9).

The request carries no account data and a generic client name. A failure of any kind
returns None, because a missing cross-check is a normal case that G10 handles.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Final

import httpx

from mammon.domain.cash import fx_in_band
from mammon.domain.money import NotANumber, to_decimal
from mammon.ports.fx import ReferenceRate

log = logging.getLogger("mammon.fx_oracle")

BNM_USD_URL: Final = "https://api.bnm.gov.my/public/exchange-rate/USD"
BNM_PARAMS: Final[Mapping[str, str]] = {"session": "1700", "quote": "rm"}
BNM_HEADERS: Final[Mapping[str, str]] = {
    "Accept": "application/vnd.BNM.API.v1+json",
    "User-Agent": "mammon-fx/1",
}
REQUEST_TIMEOUT_S: Final = 15.0
CURL_TIMEOUT_PAD_S: Final = 2.0
MAX_ATTEMPTS: Final = 2
CACHE_FOR: Final = timedelta(minutes=15)
# A published rate older than this is treated as no rate: Malaysian holidays leave gaps of
# a few days, never this long.
MAX_RATE_AGE: Final = timedelta(days=10)


def _system_now() -> datetime:
    return datetime.now(UTC)


def _curl_bnm_json() -> object:
    """Fetch BNM's JSON via system `curl --http2` (read-only fallback on Cloudflare 403)."""
    curl_path = shutil.which("curl")
    if curl_path is None:
        log.warning("BNM FX curl fallback unavailable (curl not found)")
        return None
    url = str(httpx.URL(BNM_USD_URL, params=BNM_PARAMS))
    cmd = [
        curl_path,
        "--http2",
        "--silent",
        "--show-error",
        "--fail",
        "--max-time",
        str(int(REQUEST_TIMEOUT_S)),
        "--proto",
        "=https",
        "--proto-redir",
        "=https",
    ]
    for name, value in BNM_HEADERS.items():
        cmd.extend(["-H", f"{name}: {value}"])
    cmd.append(url)
    try:
        result = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            check=False,
            timeout=REQUEST_TIMEOUT_S + CURL_TIMEOUT_PAD_S,
        )
    except (OSError, subprocess.SubprocessError) as error:
        log.warning("BNM FX curl fallback failed (%s)", type(error).__name__)
        return None
    if result.returncode != 0:
        log.warning("BNM FX curl fallback failed (exit %d)", result.returncode)
        return None
    try:
        loaded: object = json.loads(result.stdout)
    except (TypeError, ValueError) as error:
        log.warning("BNM FX curl fallback failed (%s)", type(error).__name__)
        return None
    return loaded


def _optional(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return to_decimal(value)
    except NotANumber:
        return None


def parse_bnm(payload: object, fetched_at_utc: datetime) -> ReferenceRate | None:
    """The middle rate from one Bank Negara answer, or None when it holds no usable rate."""
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data")
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, Mapping) or data.get("currency_code", "USD") != "USD":
        return None
    unit = _optional(data.get("unit", 1))
    rate = data.get("rate")
    if unit is None or unit <= 0 or not isinstance(rate, Mapping):
        return None
    middle = _optional(rate.get("middle_rate"))
    if middle is None:
        buying, selling = _optional(rate.get("buying_rate")), _optional(rate.get("selling_rate"))
        if buying is None or selling is None:
            return None
        middle = (buying + selling) / 2
    middle = middle / unit
    if not fx_in_band(middle):
        return None
    try:
        rate_date = date.fromisoformat(str(rate.get("date", ""))[:10])
    except ValueError:
        return None
    if fetched_at_utc.date() - rate_date > MAX_RATE_AGE:
        return None
    meta = payload.get("meta")
    session = str(meta.get("session", "")) if isinstance(meta, Mapping) else ""
    return ReferenceRate(
        usdmyr=middle,
        rate_date=rate_date,
        session=session or BNM_PARAMS["session"],
        fetched_at_utc=fetched_at_utc,
    )


class BnmFxOracle:
    """Bank Negara's USD/MYR middle rate, fetched at most once per 15 minutes."""

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        now_utc: Callable[[], datetime] = _system_now,
        fallback_fetch: Callable[[], object] | None = None,
    ) -> None:
        self._client = client
        self._now = now_utc
        self._fallback_fetch = fallback_fetch
        self._cached: ReferenceRate | None = None

    def _fallback(self) -> Callable[[], object] | None:
        if self._fallback_fetch is not None:
            return self._fallback_fetch
        if self._client is None:
            return _curl_bnm_json
        return None

    def _get(self) -> httpx.Response:
        if self._client is not None:
            return self._client.get(BNM_USD_URL, params=dict(BNM_PARAMS), headers=dict(BNM_HEADERS))
        # Fresh HTTP/2 client per fetch avoids stale keep-alive sockets and Cloudflare challenges.
        with httpx.Client(http2=True, timeout=REQUEST_TIMEOUT_S) as client:
            return client.get(BNM_USD_URL, params=dict(BNM_PARAMS), headers=dict(BNM_HEADERS))

    def reference_usdmyr(self) -> ReferenceRate | None:
        now = self._now()
        cached = self._cached
        if cached is not None and now - cached.fetched_at_utc < CACHE_FOR:
            return cached
        payload: object = None
        used_fallback = False
        for attempt in range(MAX_ATTEMPTS):
            try:
                response = self._get()
                response.raise_for_status()
                payload = response.json()
                break
            except httpx.TransportError as error:
                if attempt + 1 < MAX_ATTEMPTS:
                    continue
                log.warning(
                    "BNM FX fetch failed after %d attempts (%s)",
                    MAX_ATTEMPTS,
                    type(error).__name__,
                )
                return None
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                if status != 403:
                    log.warning("BNM FX fetch failed (%s, HTTP %d)", type(error).__name__, status)
                    return None
                mitigated = error.response.headers.get("cf-mitigated")
                if mitigated:
                    safe_mitigated = " ".join(mitigated.split())[:64]
                    log.warning(
                        "BNM FX fetch failed (%s, HTTP 403, cf-mitigated=%s)",
                        type(error).__name__,
                        safe_mitigated,
                    )
                else:
                    log.warning("BNM FX fetch failed (%s, HTTP 403)", type(error).__name__)
                fallback = self._fallback()
                if fallback is None:
                    return None
                try:
                    payload = fallback()
                except Exception as fb_error:
                    log.warning("BNM FX fallback failed (%s)", type(fb_error).__name__)
                    return None
                if payload is None:
                    if self._fallback_fetch is not None:
                        log.warning("BNM FX fallback returned no payload")
                    return None
                used_fallback = True
                break
            except Exception as error:  # JSON/decoding error: still "no cross-check today"
                log.warning("BNM FX fetch failed (%s)", type(error).__name__)
                return None
        found = parse_bnm(payload, now)
        if found is None:
            log.warning("BNM FX response contained no usable USD/MYR rate")
            return None
        if used_fallback:
            log.info("BNM FX fallback succeeded (rate_date=%s)", found.rate_date)
        self._cached = found
        return found

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
