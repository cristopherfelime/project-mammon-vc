"""Bank Negara's reference rate (plan 6.9, finding F12). Served by a mock transport: no network."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from mammon.adapters.fx_oracle import BNM_USD_URL, REQUEST_TIMEOUT_S, BnmFxOracle, parse_bnm
from mammon.ports.fx import FxRatePort

D = Decimal
NOW = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)


def payload(middle: object = 4.0805, buying: object = 4.0700, selling: object = 4.0910,
            day: str = "2026-11-12", unit: object = 1) -> dict[str, Any]:  # fmt: skip
    return {
        "data": {
            "currency_code": "USD",
            "unit": unit,
            "rate": {
                "date": day,
                "buying_rate": buying,
                "selling_rate": selling,
                "middle_rate": middle,
            },
        },
        "meta": {"quote": "rm", "session": "1700", "last_updated": "2026-11-12 17:05:01"},
    }


class Server:
    def __init__(self, answer: Any = None, status: int = 200, fail: bool = False) -> None:
        self.answer = payload() if answer is None else answer
        self.status = status
        self.fail = fail
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            raise httpx.ConnectError("unreachable", request=request)
        return httpx.Response(self.status, json=self.answer)


def oracle(server: Server, clock: list[datetime] | None = None) -> BnmFxOracle:
    times = clock or [NOW]
    return BnmFxOracle(
        client=httpx.Client(transport=httpx.MockTransport(server)), now_utc=lambda: times[0]
    )


def test_it_implements_the_port() -> None:
    assert isinstance(oracle(Server()), FxRatePort)


def test_the_middle_rate_of_the_1700_session() -> None:
    server = Server()
    rate = oracle(server).reference_usdmyr()
    assert rate is not None
    assert (rate.usdmyr, rate.rate_date, rate.session) == (D("4.0805"), date(2026, 11, 12), "1700")
    assert rate.fetched_at_utc == NOW
    (request,) = server.requests
    assert str(request.url).startswith(BNM_USD_URL)
    assert request.url.params["session"] == "1700"
    assert request.url.params["quote"] == "rm"
    assert request.headers["Accept"] == "application/vnd.BNM.API.v1+json"
    assert "mammon" in request.headers["User-Agent"]


def test_a_null_middle_rate_falls_back_to_the_mean() -> None:
    rate = parse_bnm(payload(middle=None), NOW)
    assert rate is not None
    assert rate.usdmyr == D("4.0805")


def test_a_rate_quoted_per_hundred_units_is_scaled() -> None:
    rate = parse_bnm(payload(middle=408.05, unit=100), NOW)
    assert rate is not None
    assert rate.usdmyr == D("4.0805")


@pytest.mark.parametrize(
    "answer",
    [
        payload(middle=None, buying=None),
        payload(middle=9.5),  # outside the sanity band
        payload(middle="N/A", buying="N/A"),
        payload(day="2026-10-01"),  # older than ten days
        payload(day="not a date"),
        payload(unit=0),
        {"data": []},
        {"data": {"currency_code": "EUR", "rate": {}}},
        ["not", "a", "mapping"],
    ],
)
def test_no_usable_rate_is_none(answer: Any) -> None:
    assert parse_bnm(answer, NOW) is None


@pytest.mark.parametrize("server", [Server(status=503), Server(fail=True), Server(answer="x")])
def test_a_failure_returns_none_and_never_raises(server: Server) -> None:
    assert oracle(server).reference_usdmyr() is None


def test_a_rate_is_kept_for_fifteen_minutes() -> None:
    server = Server()
    clock = [NOW]
    fx = oracle(server, clock)
    first = fx.reference_usdmyr()
    clock[0] = NOW + timedelta(minutes=14)
    assert fx.reference_usdmyr() == first
    assert len(server.requests) == 1
    clock[0] = NOW + timedelta(minutes=16)
    fx.reference_usdmyr()
    assert len(server.requests) == 2


def test_transient_transport_error_retries_once_and_succeeds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = 0

    def flaky(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, json=payload())

    fx = BnmFxOracle(client=httpx.Client(transport=httpx.MockTransport(flaky)), now_utc=lambda: NOW)
    with caplog.at_level(logging.WARNING, logger="mammon.fx_oracle"):
        rate = fx.reference_usdmyr()
    assert rate is not None and rate.usdmyr == D("4.0805")
    assert calls == 2
    assert caplog.records == []


def test_persistent_transport_error_logs_warning_after_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = Server(fail=True)
    with caplog.at_level(logging.WARNING, logger="mammon.fx_oracle"):
        assert oracle(server).reference_usdmyr() is None
    assert len(server.requests) == 2
    assert any("ConnectError" in record.getMessage() for record in caplog.records)


def test_http_status_error_does_not_retry_and_logs_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = Server(status=503)
    with caplog.at_level(logging.WARNING, logger="mammon.fx_oracle"):
        assert oracle(server).reference_usdmyr() is None
    assert len(server.requests) == 1
    assert any(
        "HTTPStatusError" in record.getMessage() and "503" in record.getMessage()
        for record in caplog.records
    )


def test_uninjected_oracle_uses_fresh_client_per_fetch_and_closes_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[dict[str, Any]] = []
    exited = 0
    clock = [NOW]

    class FakeClient:
        def __init__(self, *, timeout: float) -> None:
            created.append({"timeout": timeout})

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_: object) -> None:
            nonlocal exited
            exited += 1

        def get(
            self, url: str, *, params: dict[str, str], headers: dict[str, str]
        ) -> httpx.Response:
            req = httpx.Request("GET", url, params=params, headers=headers)
            return httpx.Response(200, json=payload(), request=req)

    monkeypatch.setattr(httpx, "Client", FakeClient)
    fx = BnmFxOracle(now_utc=lambda: clock[0])
    assert fx.reference_usdmyr() is not None
    clock[0] = NOW + timedelta(minutes=16)
    assert fx.reference_usdmyr() is not None
    assert created == [{"timeout": REQUEST_TIMEOUT_S}, {"timeout": REQUEST_TIMEOUT_S}]
    assert exited == 2
    fx.close()  # safe no-op when no persistent client was injected
