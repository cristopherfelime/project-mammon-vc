"""Bank Negara's reference rate (plan 6.9, finding F12). Served by a mock transport: no network."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from mammon.adapters.fx_oracle import (
    BNM_HEADERS,
    BNM_PARAMS,
    BNM_USD_URL,
    CURL_TIMEOUT_PAD_S,
    REQUEST_TIMEOUT_S,
    BnmFxOracle,
    _curl_bnm_json,
    parse_bnm,
)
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
    def __init__(
        self,
        answer: Any = None,
        status: int = 200,
        fail: bool = False,
        headers: dict[str, str] | None = None,
        text: str | None = None,
    ) -> None:
        self.answer = payload() if answer is None else answer
        self.status = status
        self.fail = fail
        self.headers = headers
        self.text = text
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            raise httpx.ConnectError("unreachable", request=request)
        if self.text is not None:
            return httpx.Response(self.status, text=self.text, headers=self.headers)
        return httpx.Response(self.status, json=self.answer, headers=self.headers)


def oracle(
    server: Server,
    clock: list[datetime] | None = None,
    fallback_fetch: Callable[[], object] | None = None,
) -> BnmFxOracle:
    times = clock or [NOW]
    return BnmFxOracle(
        client=httpx.Client(transport=httpx.MockTransport(server)),
        now_utc=lambda: times[0],
        fallback_fetch=fallback_fetch,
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
        def __init__(self, *, http2: bool = False, timeout: float) -> None:
            created.append({"http2": http2, "timeout": timeout})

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
    assert created == [
        {"http2": True, "timeout": REQUEST_TIMEOUT_S},
        {"http2": True, "timeout": REQUEST_TIMEOUT_S},
    ]
    assert exited == 2
    fx.close()  # safe no-op when no persistent client was injected


def test_http_403_uses_fallback_caches_and_logs_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = Server(
        status=403,
        headers={"cf-mitigated": "challenge", "set-cookie": "__cf_bm=secret-cookie"},
        text="<html>Just a moment...</html>",
    )
    clock = [NOW]
    fallback_calls = 0

    def fake_fallback() -> object:
        nonlocal fallback_calls
        fallback_calls += 1
        return payload(middle=4.1845, day="2026-12-04")

    fx = oracle(server, clock, fallback_fetch=fake_fallback)
    with caplog.at_level(logging.INFO, logger="mammon.fx_oracle"):
        first = fx.reference_usdmyr()
        clock[0] = NOW + timedelta(minutes=10)
        second = fx.reference_usdmyr()

    assert first is not None
    assert second == first
    assert (first.usdmyr, first.rate_date, first.session) == (
        D("4.1845"),
        date(2026, 12, 4),
        "1700",
    )
    assert len(server.requests) == 1
    assert fallback_calls == 1

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("HTTP 403" in msg and "cf-mitigated=challenge" in msg for msg in warnings)
    assert all("Just a moment" not in msg and "secret-cookie" not in msg for msg in warnings)
    assert any("fallback succeeded" in msg and "2026-12-04" in msg for msg in infos)


@pytest.mark.parametrize(
    ("fallback_fetch", "expected_fragment"),
    [
        (lambda: None, "no payload"),
        (lambda: (_ for _ in ()).throw(RuntimeError("boom")), "RuntimeError"),
    ],
)
def test_http_403_with_failing_or_none_fallback_logs_warning_and_returns_none(
    caplog: pytest.LogCaptureFixture,
    fallback_fetch: Callable[[], object],
    expected_fragment: str,
) -> None:
    server = Server(status=403, headers={"cf-mitigated": "challenge"}, text="blocked")
    fx = oracle(server, fallback_fetch=fallback_fetch)
    with caplog.at_level(logging.WARNING, logger="mammon.fx_oracle"):
        assert fx.reference_usdmyr() is None
    messages = [r.getMessage() for r in caplog.records]
    assert any("HTTP 403" in msg for msg in messages)
    assert any(expected_fragment in msg for msg in messages)


def test_non_403_http_error_does_not_invoke_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = Server(status=503)

    def fail_if_called() -> object:
        raise AssertionError("fallback must not run on HTTP 503")

    fx = oracle(server, fallback_fetch=fail_if_called)
    with caplog.at_level(logging.WARNING, logger="mammon.fx_oracle"):
        assert fx.reference_usdmyr() is None
    assert len(server.requests) == 1
    assert any("HTTP 503" in r.getMessage() for r in caplog.records)


def test_injected_client_403_without_fallback_never_invokes_system_curl(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail_which(_: str) -> str | None:
        raise AssertionError("shutil.which must not run when client is injected")

    def fail_run(*_: object, **__: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError("subprocess.run must not run when client is injected")

    monkeypatch.setattr(shutil, "which", fail_which)
    monkeypatch.setattr(subprocess, "run", fail_run)
    server = Server(status=403, headers={"cf-mitigated": "challenge"}, text="challenge")
    with caplog.at_level(logging.WARNING, logger="mammon.fx_oracle"):
        assert oracle(server).reference_usdmyr() is None
    assert any("HTTP 403" in r.getMessage() for r in caplog.records)


def test_uninjected_403_invokes_default_curl_fallback_and_parses_json(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class ChallengeClient:
        def __init__(self, *, http2: bool = False, timeout: float) -> None:
            self.http2 = http2
            self.timeout = timeout

        def __enter__(self) -> ChallengeClient:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def get(
            self, url: str, *, params: dict[str, str], headers: dict[str, str]
        ) -> httpx.Response:
            req = httpx.Request("GET", url, params=params, headers=headers)
            return httpx.Response(
                403,
                text="<html>Just a moment...</html>",
                headers={"cf-mitigated": "challenge"},
                request=req,
            )

    seen_calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps(payload(middle=4.1845, day="2026-12-04")),
            stderr="",
        )

    monkeypatch.setattr(httpx, "Client", ChallengeClient)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/curl" if name == "curl" else None)
    monkeypatch.setattr(subprocess, "run", fake_run)

    fx = BnmFxOracle(now_utc=lambda: NOW)
    with caplog.at_level(logging.INFO, logger="mammon.fx_oracle"):
        rate = fx.reference_usdmyr()

    assert rate is not None
    assert rate.usdmyr == D("4.1845")
    assert rate.rate_date == date(2026, 12, 4)
    assert len(seen_calls) == 1
    cmd, kwargs = seen_calls[0]
    assert kwargs["shell"] is False
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["check"] is False
    assert kwargs["timeout"] == REQUEST_TIMEOUT_S + CURL_TIMEOUT_PAD_S
    expected_url = str(httpx.URL(BNM_USD_URL, params=BNM_PARAMS))
    assert cmd[0] == "/usr/bin/curl"
    for flag in ("--http2", "--silent", "--show-error", "--fail"):
        assert flag in cmd
    assert cmd[cmd.index("--max-time") + 1] == str(int(REQUEST_TIMEOUT_S))
    assert cmd[cmd.index("--proto") + 1] == "=https"
    assert cmd[cmd.index("--proto-redir") + 1] == "=https"
    for name, value in BNM_HEADERS.items():
        assert f"{name}: {value}" in cmd
    assert cmd[-1] == expected_url
    assert any("fallback succeeded" in r.getMessage() for r in caplog.records)


def test_curl_fallback_handles_missing_curl_nonzero_exit_timeout_and_bad_json(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with caplog.at_level(logging.WARNING, logger="mammon.fx_oracle"):
        assert _curl_bnm_json() is None
    assert any("not found" in r.getMessage() for r in caplog.records)

    caplog.clear()
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/curl")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_: subprocess.CompletedProcess(
            args=cmd, returncode=22, stdout="", stderr="secret-stderr-body"
        ),
    )
    with caplog.at_level(logging.WARNING, logger="mammon.fx_oracle"):
        assert _curl_bnm_json() is None
    assert any("exit 22" in r.getMessage() for r in caplog.records)
    assert all("secret-stderr-body" not in r.getMessage() for r in caplog.records)

    caplog.clear()

    def raise_timeout(*_: object, **__: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["curl"], timeout=17)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    with caplog.at_level(logging.WARNING, logger="mammon.fx_oracle"):
        assert _curl_bnm_json() is None
    assert any("TimeoutExpired" in r.getMessage() for r in caplog.records)

    caplog.clear()
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_: subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="{bad-json", stderr=""
        ),
    )
    with caplog.at_level(logging.WARNING, logger="mammon.fx_oracle"):
        assert _curl_bnm_json() is None
    assert any("JSONDecodeError" in r.getMessage() for r in caplog.records)
