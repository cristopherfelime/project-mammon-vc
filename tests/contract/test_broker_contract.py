"""One broker test suite for every `BrokerPort` (plan 6.3, section 7 "Contract tests").

It runs against `FakeBroker` and against `OpenDGateway` on the recording fake SDK in every
test run. Marked `opend`, it also runs against the real OpenD and the real account,
read-only: that case is owner-run only (`uv run pytest -m opend tests/contract`) and is
deselected by default. It reads only the OpenD settings from `.env` (`read_only_settings`)
at stage DEV, so a Discord setting not yet ready cannot stop it and every privileged call
it makes is refused before the SDK is reached; a trade password in `.env` stops it.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from builders import TRADE_PASSWORD_MD5, api_intents, make_settings
from pydantic import ValidationError
from recording_sdk import make_recording_sdk

from mammon.adapters.fake_broker import FakeBroker
from mammon.adapters.opend_gateway import OpenDGateway
from mammon.config.settings import DEFAULT_ENV_FILE, Settings, SettingsError
from mammon.domain.contracts import FX_RATE_MAX, FX_RATE_MIN, TRADE_UNIVERSE, Stage
from mammon.ports.broker import (
    AccountRef,
    BrokerOrder,
    BrokerPort,
    RawPosition,
    TradingDayKind,
)
from mammon.ports.errors import StageError

NOW = datetime(2026, 11, 13, 15, 0, tzinfo=UTC)
SUFFIX = "5157"


@pytest.fixture(
    params=[
        "fake_broker",
        "gateway_on_fake_sdk",
        pytest.param("real_opend_read_only", marks=pytest.mark.opend),
    ]
)
def broker(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[BrokerPort]:
    if request.param == "fake_broker":
        yield FakeBroker(now_utc=lambda: NOW)
    elif request.param == "gateway_on_fake_sdk":
        gateway = OpenDGateway(
            make_settings(Stage.DEV, db_path=tmp_path / "data" / "mammon.sqlite3"),
            sdk=make_recording_sdk(),
            tcp_check=lambda host, port, timeout: None,
            now_utc=lambda: NOW,
            sleep=lambda seconds: None,
        )
        yield gateway
        gateway.close()
    else:  # pragma: no cover - owner-run only
        gateway = OpenDGateway(read_only_settings(DEFAULT_ENV_FILE))
        yield gateway
        gateway.close()


# Settings the broker contract does not need. Left out, so a value that is not ready yet
# (a Discord id for phase 4, say) cannot stop a read-only check of the broker.
NOT_NEEDED_HERE = (
    "discord_bot_token",
    "discord_guild_id",
    "discord_approver_user_id",
    "discord_ch_approvals_id",
    "discord_ch_alerts_id",
    "discord_ch_log_id",
    "heartbeat_url",
)


def read_only_settings(env_file: Path) -> Settings:
    """The OpenD settings from `env_file`, at stage DEV, for the read-only contract run.

    Only MOOMOO_HOST, MOOMOO_PORT, RSA_KEY_PATH and MOOMOO_ACC_SUFFIX matter here; the
    other risk settings are still checked. The stage is forced to DEV, so every
    privileged call is refused before the SDK, whatever the file says. A trade password
    in the file is still refused: the contract run never happens at LIVE_API. Errors name
    settings and never show a value.
    """
    overrides: dict[str, object] = dict.fromkeys(NOT_NEEDED_HERE)
    overrides["stage"] = Stage.DEV
    try:
        return Settings(_env_file=env_file, **overrides)  # type: ignore[arg-type]
    except ValidationError as error:
        problems = [
            ": ".join(part for part in (".".join(map(str, item["loc"])), item["msg"]) if part)
            for item in error.errors(include_input=False, include_url=False)
        ]
        raise SettingsError("invalid settings: " + "; ".join(problems)) from None


def test_the_read_only_settings_ignore_discord_and_force_dev(tmp_path: Path) -> None:
    env = tmp_path / "contract.env"
    env.write_text(
        "MAMMON_STAGE=SHADOW\n"
        "MOOMOO_HOST=127.0.0.1\n"
        "MOOMOO_PORT=11112\n"
        "DISCORD_APPROVER_USER_ID=not-a-discord-id\n"
        "DISCORD_GUILD_ID=@also-wrong\n",
        encoding="utf-8",
    )
    settings = read_only_settings(env)
    assert settings.stage is Stage.DEV
    assert settings.moomoo_port == 11112
    assert settings.discord_approver_user_id is None


def test_the_read_only_settings_still_refuse_a_trade_password(tmp_path: Path) -> None:
    env = tmp_path / "contract.env"
    env.write_text(f"MAMMON_STAGE=LIVE_API\nTRD_PWD_MD5={TRADE_PASSWORD_MD5}\n", encoding="utf-8")
    with pytest.raises(SettingsError, match="TRD_PWD_MD5") as caught:
        read_only_settings(env)
    assert TRADE_PASSWORD_MD5 not in str(caught.value)


def test_the_read_only_settings_name_a_bad_opend_setting(tmp_path: Path) -> None:
    env = tmp_path / "contract.env"
    env.write_text("MOOMOO_PORT=not-a-port\n", encoding="utf-8")
    with pytest.raises(SettingsError, match="MOOMOO_PORT") as caught:
        read_only_settings(env)
    assert "not-a-port" not in str(caught.value)


@pytest.fixture
def account(broker: BrokerPort) -> AccountRef:
    return broker.resolve_account(SUFFIX)


def test_health_is_usable(broker: BrokerPort) -> None:
    health = broker.health()
    assert health.usable, f"OpenD is not usable: {health.program_status}"


def test_the_account_is_the_moomoo_malaysia_one(account: AccountRef) -> None:
    assert account.card_suffix == SUFFIX
    assert account.security_firm == "FUTUMY"
    assert "US" in account.markets


def test_cash_state_is_finite_and_plausible(broker: BrokerPort, account: AccountRef) -> None:
    cash = broker.cash_state(account)
    assert cash.frozen_cash_usd >= 0
    assert cash.interest_charged_amount_usd >= 0
    assert cash.total_assets_usd >= 0
    if cash.total_assets_usd > 1:
        assert FX_RATE_MIN < cash.total_assets_myr / cash.total_assets_usd < FX_RATE_MAX


def test_positions_are_read(broker: BrokerPort, account: AccountRef) -> None:
    positions = broker.positions(account)
    assert all(isinstance(position, RawPosition) for position in positions)
    assert all(position.qty >= 0 for position in positions)


def test_quotes_for_the_three_etfs(broker: BrokerPort) -> None:
    quotes = broker.quotes(TRADE_UNIVERSE)
    assert set(quotes) == set(TRADE_UNIVERSE)
    for quote in quotes.values():
        assert quote.prev_close > 0
        assert quote.ask >= 0 and quote.bid >= 0


def test_a_malaysian_watchlist_code_does_not_fail_the_call(broker: BrokerPort) -> None:
    quotes = broker.quotes([*TRADE_UNIVERSE, "MY.1155"])
    assert set(TRADE_UNIVERSE) <= set(quotes)


def test_market_state_names_every_code(broker: BrokerPort) -> None:
    states = broker.market_state(TRADE_UNIVERSE)
    assert set(states) == set(TRADE_UNIVERSE)
    assert all(states.values())


@pytest.mark.parametrize(
    ("day", "kind"),
    [
        (date(2026, 11, 26), TradingDayKind.CLOSED),  # Thanksgiving
        (date(2026, 11, 27), TradingDayKind.MORNING),  # early close
        (date(2026, 12, 3), TradingDayKind.WHOLE),
    ],
)
def test_trading_days(broker: BrokerPort, day: date, kind: TradingDayKind) -> None:
    assert broker.trading_day(day).kind is kind


def test_max_cash_buy_is_whole_shares_or_nothing(broker: BrokerPort, account: AccountRef) -> None:
    found = broker.max_cash_buy(account, "US.CIBR", Decimal("75.56"))
    assert found is None or (found >= 0 and found == found.to_integral_value())


def test_orders_and_their_fees_can_be_read(broker: BrokerPort, account: AccountRef) -> None:
    orders = broker.orders_between(account, date(2026, 10, 1), date(2026, 10, 31))
    assert all(isinstance(order, BrokerOrder) for order in orders)
    assert all(isinstance(order, BrokerOrder) for order in broker.orders_today(account))
    assert broker.order_fees(account, []) == {}
    fees = broker.order_fees(account, [order.order_id for order in orders[:5]])
    assert set(fees) <= {order.order_id for order in orders}


def test_cash_flows_are_signed_by_direction(broker: BrokerPort, account: AccountRef) -> None:
    for flow in broker.cash_flows(account, date(2026, 11, 3)):
        if flow.direction == "OUT":
            assert flow.amount <= 0
        elif flow.direction == "IN":
            assert flow.amount >= 0


def test_privileged_calls_are_refused_below_live_api(
    broker: BrokerPort, account: AccountRef
) -> None:
    with pytest.raises(StageError):
        broker.unlock()
    with pytest.raises(StageError):
        broker.lock()
    with pytest.raises(StageError):
        broker.place_market_buy(account, api_intents()[0])
