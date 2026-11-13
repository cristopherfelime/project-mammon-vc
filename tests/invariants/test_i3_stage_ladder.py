"""I3. Below LIVE_API, `unlock` and `place_market_buy` raise before any SDK call, and
settings refuse a configured trade password (plan section 7; spec invariant 5).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from builders import DISCORD_VALUES, TRADE_PASSWORD_MD5, api_intents, make_settings
from fake_moomoo import ORDER_CHANGING_TRADE_CALLS
from harness import GatewayHarness
from pydantic import ValidationError

from mammon.config.settings import SettingsError, load_settings
from mammon.domain.contracts import Stage
from mammon.ports.broker import BROKER_PRIVILEGED_METHODS
from mammon.ports.errors import StageError

BELOW_LIVE_API = [Stage.DEV, Stage.SHADOW, Stage.LIVE_MANUAL]


def test_only_live_api_may_place_orders() -> None:
    assert [stage for stage in Stage if stage.may_place_orders] == [Stage.LIVE_API]
    assert sorted(BROKER_PRIVILEGED_METHODS) == ["lock", "place_market_buy", "unlock"]


@pytest.mark.parametrize("stage", BELOW_LIVE_API)
def test_a_trade_password_below_live_api_is_refused(stage: Stage) -> None:
    with pytest.raises(ValidationError) as caught:
        make_settings(stage, trd_pwd_md5=TRADE_PASSWORD_MD5)
    assert "TRD_PWD_MD5" in str(caught.value)
    assert TRADE_PASSWORD_MD5 not in str(caught.value)


@pytest.mark.parametrize("stage", BELOW_LIVE_API)
def test_a_trade_password_in_the_env_file_is_refused_too(stage: Stage, tmp_path: Path) -> None:
    lines = [f"MAMMON_STAGE={stage.value}", f"TRD_PWD_MD5={TRADE_PASSWORD_MD5}"]
    lines += [f"{name.upper()}={value}" for name, value in DISCORD_VALUES.items()]
    path = tmp_path / "test.env"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(SettingsError) as caught:
        load_settings(path)
    assert TRADE_PASSWORD_MD5 not in str(caught.value)


def test_live_api_needs_a_well_formed_password_hash() -> None:
    assert make_settings(Stage.LIVE_API).trd_pwd_md5 is not None
    for bad in (None, "", "0123456789ABCDEF0123456789ABCDEF", "abc123", "g" * 32):
        with pytest.raises(ValidationError):
            make_settings(Stage.LIVE_API, trd_pwd_md5=bad)


@pytest.mark.parametrize("stage", BELOW_LIVE_API)
def test_privileged_calls_raise_before_the_sdk_is_touched(
    gateway_harness: GatewayHarness, stage: Stage
) -> None:
    """Phase 3."""
    gateway = gateway_harness.build(stage)
    intent = api_intents()[0]
    before = len(gateway_harness.sdk_calls())
    with pytest.raises(StageError):
        gateway.unlock()
    with pytest.raises(StageError):
        gateway.lock()
    with pytest.raises(StageError):
        gateway.place_market_buy(gateway_harness.account, intent)
    reached = set(gateway_harness.sdk_calls()[before:]) & set(ORDER_CHANGING_TRADE_CALLS)
    assert not reached, f"the SDK was reached below LIVE_API: {sorted(reached)}"
