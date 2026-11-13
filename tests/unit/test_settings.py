"""Settings: defaults, bounds, the stage rules, and that nothing secret leaks.

No test here reads the owner's `.env`. Files are written to a temporary folder.
"""

from __future__ import annotations

import re
from datetime import UTC, time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from builders import DISCORD_VALUES, TRADE_PASSWORD_MD5, make_settings
from pydantic import ValidationError

from mammon.config.env_example import ENV_EXAMPLE
from mammon.config.settings import (
    ENV_NAMES,
    QuietHours,
    Settings,
    SettingsError,
    load_settings,
    unknown_setting_names,
)
from mammon.domain.contracts import CardEntryMode, Stage

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[2]

SHADOW_FILE = """\
MAMMON_STAGE=SHADOW
DISCORD_BOT_TOKEN=not-a-real-token
DISCORD_GUILD_ID=900000000000000001
DISCORD_APPROVER_USER_ID=111111111111111111
DISCORD_CH_APPROVALS_ID=900000000000000002
DISCORD_CH_ALERTS_ID=900000000000000003
DISCORD_CH_LOG_ID=900000000000000004
"""


def write_env(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "test.env"
    path.write_text(text, encoding="utf-8")
    return path


# --- defaults ---------------------------------------------------------------


def test_defaults_are_the_plan_values_and_the_lowest_stage() -> None:
    settings = make_settings()
    assert settings.stage is Stage.DEV
    assert (settings.moomoo_host, settings.moomoo_port) == ("127.0.0.1", 11111)
    assert settings.rsa_key_path is None
    assert settings.opend_encrypted is False
    assert settings.acc_suffix == "5157"
    assert settings.trd_pwd_md5 is None
    assert settings.safety_buffer_usd == D("4.50")
    assert settings.max_friction == D("0.025")
    assert settings.max_cycle_usd == D("250")
    assert settings.drift_reserve == D("0.015")
    assert settings.approval_cutoff_min == 30
    assert settings.card_entry_mode is CardEntryMode.AMOUNT
    assert str(settings.quiet_hours_myt) == "00:30-08:00"
    assert settings.db_path == Path("data/mammon.sqlite3")
    assert settings.live_api_armed_path == Path("data/LIVE_API_ARMED")
    assert settings.heartbeat_url is None


def test_settings_class_names_no_env_file_of_its_own() -> None:
    # Building Settings directly must never read a file; only load_settings names one.
    assert Settings.model_config.get("env_file") is None


def test_settings_are_immutable() -> None:
    settings = make_settings()
    with pytest.raises(ValidationError):
        settings.max_cycle_usd = D("999")  # type: ignore[misc]


# --- bounds -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("safety_buffer_usd", D("3.99")),
        ("safety_buffer_usd", D("4.66")),
        ("safety_buffer_usd", D("4.555")),
        ("max_cycle_usd", D("250.005")),
        ("max_friction", D("0.0251")),
        ("max_friction", D("0")),
        ("max_cycle_usd", D("1000.01")),
        ("max_cycle_usd", D("4.99")),
        ("drift_reserve", D("0.009")),
        ("drift_reserve", D("0.031")),
        ("approval_cutoff_min", 14),
        ("approval_cutoff_min", 31),
        ("moomoo_port", 0),
        ("moomoo_port", 70000),
        ("acc_suffix", "1234"),
        ("card_entry_mode", "SHARES"),
        ("stage", "PRODUCTION"),
        ("quiet_hours_myt", "0:30-8"),
        ("quiet_hours_myt", "08:00-08:00"),
        ("heartbeat_url", "http://example.test/ping"),
    ],
)
def test_out_of_bounds_values_are_refused(field: str, bad: Any) -> None:
    with pytest.raises(ValidationError):
        make_settings(**{field: bad})


@pytest.mark.parametrize(
    ("field", "good"),
    [
        ("safety_buffer_usd", D("4.00")),
        ("safety_buffer_usd", D("4.65")),
        ("max_friction", D("0.02")),
        ("max_cycle_usd", D("1000")),
        ("max_cycle_usd", D("5.00")),
        ("drift_reserve", D("0.030")),
        ("approval_cutoff_min", 15),
    ],
)
def test_values_on_the_bounds_are_accepted(field: str, good: Any) -> None:
    assert getattr(make_settings(**{field: good}), field) == good


def test_heartbeat_address_is_kept_as_a_secret() -> None:
    settings = make_settings(heartbeat_url="https://example.test/ping/abc123")
    assert settings.heartbeat_url is not None
    assert settings.heartbeat_url.get_secret_value() == "https://example.test/ping/abc123"
    assert "abc123" not in repr(settings)


# --- stage rules ---------------------------------------------------------------


@pytest.mark.parametrize("stage", [Stage.SHADOW, Stage.LIVE_MANUAL, Stage.LIVE_API])
@pytest.mark.parametrize("missing", sorted(DISCORD_VALUES))
def test_discord_settings_are_required_above_dev(stage: Stage, missing: str) -> None:
    with pytest.raises(ValidationError) as caught:
        make_settings(stage, **{missing: None})
    assert missing.upper() in str(caught.value)


def test_dev_needs_no_discord_settings() -> None:
    assert make_settings(Stage.DEV).discord_bot_token is None


def test_opend_on_another_machine_needs_the_rsa_key() -> None:
    with pytest.raises(ValidationError):
        make_settings(moomoo_host="10.0.0.5")
    with pytest.raises(ValidationError):
        make_settings(moomoo_host="opend.example.test")
    remote = make_settings(moomoo_host="10.0.0.5", rsa_key_path=Path("/keys/opend.pem"))
    assert remote.opend_encrypted
    for local in ("127.0.0.1", "localhost", "::1"):
        assert make_settings(moomoo_host=local).rsa_key_path is None


@pytest.mark.parametrize("field", ["rsa_key_path", "trd_pwd_md5", "discord_bot_token"])
def test_blank_optional_values_count_as_not_set(field: str) -> None:
    blank: dict[str, Any] = {field: "   "}
    assert getattr(make_settings(**blank), field) is None


# --- loading from the environment and a file --------------------------------------


def test_load_without_a_file_gives_defaults() -> None:
    assert load_settings(None).stage is Stage.DEV


def test_load_reads_the_file_and_empty_lines_mean_not_set(tmp_path: Path) -> None:
    text = SHADOW_FILE + "RSA_KEY_PATH=\nTRD_PWD_MD5=\nMAMMON_MAX_CYCLE_USD=150\n"
    settings = load_settings(write_env(tmp_path, text))
    assert settings.stage is Stage.SHADOW
    assert settings.max_cycle_usd == D("150")
    assert settings.rsa_key_path is None
    assert settings.trd_pwd_md5 is None
    assert settings.discord_approver_user_id == 111111111111111111


def test_environment_beats_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAMMON_MAX_CYCLE_USD", "99")
    settings = load_settings(write_env(tmp_path, "MAMMON_MAX_CYCLE_USD=150\n"))
    assert settings.max_cycle_usd == D("99")


def test_a_missing_file_is_not_an_error(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "absent.env").stage is Stage.DEV


@pytest.mark.parametrize("typo", ["MAMMON_MAX_CYCLE_US", "MOOMOO_PROT", "DISCORD_APPROVER_ID"])
def test_a_misspelt_name_in_the_file_stops_the_start(tmp_path: Path, typo: str) -> None:
    with pytest.raises(SettingsError) as caught:
        load_settings(write_env(tmp_path, f"{typo}=1\n"))
    assert typo in str(caught.value)


def test_a_misspelt_name_in_the_environment_stops_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAMMON_STAGEE", "DEV")
    with pytest.raises(SettingsError, match="MAMMON_STAGEE"):
        load_settings(None)


@pytest.mark.parametrize(
    "name",
    ["mammon_max_cycle_usd", "Mammon_Stage", "trd_pwd_md5", "TRD_PWD", "RSA_KEY", "rsa_key_path"],
)
def test_a_wrong_case_or_a_near_miss_of_an_unprefixed_name_stops_the_start(
    tmp_path: Path, name: str
) -> None:
    # The loader is case-sensitive, so a lower-case name would be ignored as silently as a typo.
    with pytest.raises(SettingsError) as caught:
        load_settings(write_env(tmp_path, f"{name}=1\n"))
    assert name in str(caught.value)


def test_names_outside_our_families_are_left_alone(tmp_path: Path) -> None:
    path = write_env(tmp_path, "TG_BOT_TOKEN=leftover\nPATH_EXTRA=x\n")
    assert unknown_setting_names(path, {"HOME": "/home/x"}) == []
    assert load_settings(path).stage is Stage.DEV


# --- secrets never leak -------------------------------------------------------------


def test_secrets_are_masked_in_the_text_form() -> None:
    settings = make_settings(Stage.LIVE_API)
    text = repr(settings) + str(settings)
    assert TRADE_PASSWORD_MD5 not in text
    assert "not-a-real-token" not in text
    assert settings.trd_pwd_md5 is not None
    assert settings.trd_pwd_md5.get_secret_value() == TRADE_PASSWORD_MD5


def test_load_errors_name_the_setting_and_hide_the_value(tmp_path: Path) -> None:
    secret = "f" * 31 + "Z"  # the wrong shape for the password hash
    text = SHADOW_FILE.replace("SHADOW", "LIVE_API") + f"TRD_PWD_MD5={secret}\n"
    with pytest.raises(SettingsError) as caught:
        load_settings(write_env(tmp_path, text))
    message = str(caught.value)
    assert "TRD_PWD_MD5" in message
    assert secret not in message
    assert caught.value.__cause__ is None  # the original error, which holds the value, is dropped

    with pytest.raises(SettingsError) as caught:
        load_settings(write_env(tmp_path, "MAMMON_SAFETY_BUFFER_USD=9.87654\n"))
    assert "MAMMON_SAFETY_BUFFER_USD" in str(caught.value)
    assert "9.87654" not in str(caught.value)


def test_validation_errors_do_not_echo_the_input() -> None:
    with pytest.raises(ValidationError) as caught:
        make_settings(Stage.LIVE_API, trd_pwd_md5="NOT-A-HASH-VALUE")
    assert "NOT-A-HASH-VALUE" not in str(caught.value)


# --- quiet hours ----------------------------------------------------------------------


def test_quiet_hours_window_includes_start_and_excludes_end() -> None:
    quiet = QuietHours.parse("00:30-08:00")
    assert quiet.contains(time(0, 30))
    assert quiet.contains(time(7, 59))
    assert not quiet.contains(time(8, 0))
    assert not quiet.contains(time(0, 29))
    assert not quiet.contains(time(22, 40))


def test_quiet_hours_refuse_a_time_with_a_zone() -> None:
    with pytest.raises(ValueError, match="wall-clock"):
        QuietHours.parse("00:30-08:00").contains(time(1, 0, tzinfo=UTC))


def test_quiet_hours_may_cross_midnight() -> None:
    quiet = QuietHours.parse("23:00-06:00")
    assert quiet.contains(time(23, 0))
    assert quiet.contains(time(2, 0))
    assert not quiet.contains(time(6, 0))
    assert not quiet.contains(time(12, 0))


# --- the .env.example text ---------------------------------------------------------------


def _example_pairs() -> dict[str, str]:
    return dict(re.findall(r"^([A-Z0-9_]+)=(.*)$", ENV_EXAMPLE, flags=re.MULTILINE))


def test_env_example_lists_exactly_the_names_the_settings_read() -> None:
    assert set(_example_pairs()) == set(ENV_NAMES)


def test_env_example_holds_no_secret_and_no_trailing_comment() -> None:
    pairs = _example_pairs()
    for name in ("TRD_PWD_MD5", "DISCORD_BOT_TOKEN", "RSA_KEY_PATH", "MAMMON_HEARTBEAT_URL"):
        assert pairs[name] == ""
    assert all("#" not in value for value in pairs.values())


def test_env_example_values_load_as_the_defaults(tmp_path: Path) -> None:
    loaded = load_settings(write_env(tmp_path, ENV_EXAMPLE))
    assert loaded == make_settings()


def test_env_example_file_matches_the_text_in_code() -> None:
    path = REPO_ROOT / ".env.example"
    if not path.is_file():
        pytest.skip("the owner has not written .env.example yet (see mammon.config.env_example)")
    assert path.read_text(encoding="utf-8") == ENV_EXAMPLE
