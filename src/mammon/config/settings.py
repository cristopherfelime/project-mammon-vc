"""Settings: the stage ladder and the risk bounds, read once at start (plan 6.2 and 6.4).

Values come from the process environment first, then from the `.env` file, then from the
defaults below. Agents never read `.env`; the names are listed in `env_example.py`.

Three things in this file are safety rules, not conveniences:

1. A trade password below stage LIVE_API is refused (invariant I3). Below that stage the
   bot cannot place an order because the one secret it would need is not there.
2. Every risk setting has bounds enforced in code. A setting can be made stricter than
   its default, never looser than the bound.
3. An unknown MAMMON_, MOOMOO_, DISCORD_, TRD_ or RSA_ name is refused, in any letter
   case. A typo in a risk setting then fails at start instead of leaving the default in
   force without anyone noticing.

Error messages name the setting and never show its value, so a token or the password
hash cannot reach a log through a start-up failure.
"""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from datetime import time
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Final, Literal, Self

from dotenv import dotenv_values
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from mammon.domain.contracts import (
    HARD_CYCLE_CEILING_USD,
    MAX_FRICTION_CEILING,
    MIN_ORDER_USD,
    SAFETY_BUFFER_DEFAULT_USD,
    SAFETY_BUFFER_MAX_USD,
    SAFETY_BUFFER_MIN_USD,
    CardEntryMode,
    Cents,
    Stage,
)

DEFAULT_ENV_FILE: Final = Path(".env")

# Names in these families belong to Mammon. An unknown one is a mistake, not noise.
APP_ENV_PREFIXES: Final = ("MAMMON_", "MOOMOO_", "DISCORD_", "TRD_", "RSA_")

DRIFT_RESERVE_MIN: Final = Decimal("0.010")
DRIFT_RESERVE_MAX: Final = Decimal("0.030")
DRIFT_RESERVE_DEFAULT: Final = Decimal("0.015")
APPROVAL_CUTOFF_MIN_MINUTES: Final = 15
APPROVAL_CUTOFF_MAX_MINUTES: Final = 30
REPOLL_MIN_DEFAULT: Final = 15
REPOLL_MIN_LOWEST: Final = 5  # 0 switches re-polling off
REPOLL_MIN_HIGHEST: Final = 120
MAX_CYCLE_DEFAULT_USD: Final = Decimal("250")

_MD5_HEX: Final = re.compile(r"[0-9a-f]{32}")
_QUIET_HOURS: Final = re.compile(r"([0-9]{2}:[0-9]{2})-([0-9]{2}:[0-9]{2})")


class SettingsError(ValueError):
    """The configuration is unusable. The message names settings and never shows values."""


class QuietHours(BaseModel):
    """A daily window in Malaysia time during which no new brief is raised (plan 6.8).

    The times are wall-clock times in Malaysia, so they carry no time zone. The window
    includes its start and excludes its end, and it may run past midnight.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: time
    end: time

    @model_validator(mode="after")
    def _window_is_not_empty(self) -> Self:
        if self.start == self.end:
            raise ValueError("quiet hours need a start and an end that differ")
        return self

    @classmethod
    def parse(cls, text: str) -> QuietHours:
        """Read `HH:MM-HH:MM`, for example `00:30-08:00`."""
        match = _QUIET_HOURS.fullmatch(text.strip())
        if match is None:
            raise ValueError("quiet hours must look like 00:30-08:00")
        return cls(start=time.fromisoformat(match[1]), end=time.fromisoformat(match[2]))

    def contains(self, moment: time) -> bool:
        if moment.tzinfo is not None:
            raise ValueError("quiet hours are compared with a plain Malaysia wall-clock time")
        if self.start < self.end:
            return self.start <= moment < self.end
        return moment >= self.start or moment < self.end  # the window crosses midnight

    def __str__(self) -> str:
        return f"{self.start:%H:%M}-{self.end:%H:%M}"


def _is_this_machine(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Settings(BaseSettings):
    """Everything the bot is configured with. Immutable once built.

    There is deliberately no default `.env` path here: building `Settings` directly
    never reads a file. `load_settings` is the one place that names the file, so a test
    cannot read the owner's real `.env` by accident.
    """

    model_config = SettingsConfigDict(
        extra="ignore",  # unrelated names in .env are not ours to judge; ours are checked below
        frozen=True,
        populate_by_name=True,
        case_sensitive=True,
        env_ignore_empty=True,  # `NAME=` means "not set", so the default applies
        hide_input_in_errors=True,  # a wrong value must not be echoed into a log
    )

    # --- stage (plan 6.2). The default is the lowest rung. ---
    stage: Stage = Field(default=Stage.DEV, validation_alias="MAMMON_STAGE")

    # --- OpenD (names kept from the spec) ---
    moomoo_host: str = Field(default="127.0.0.1", min_length=1, validation_alias="MOOMOO_HOST")
    moomoo_port: int = Field(default=11111, ge=1, le=65535, validation_alias="MOOMOO_PORT")
    # Optional on this machine: the owner runs OpenD unencrypted on 127.0.0.1 (probe P1).
    rsa_key_path: Path | None = Field(default=None, validation_alias="RSA_KEY_PATH")
    # This build serves one account (spec 1.2). Another suffix needs a contract change.
    acc_suffix: Literal["5157"] = Field(default="5157", validation_alias="MOOMOO_ACC_SUFFIX")
    trd_pwd_md5: SecretStr | None = Field(default=None, validation_alias="TRD_PWD_MD5")

    # --- Discord (required from SHADOW upward) ---
    discord_bot_token: SecretStr | None = Field(default=None, validation_alias="DISCORD_BOT_TOKEN")
    discord_guild_id: int | None = Field(default=None, gt=0, validation_alias="DISCORD_GUILD_ID")
    discord_approver_user_id: int | None = Field(
        default=None, gt=0, validation_alias="DISCORD_APPROVER_USER_ID"
    )
    discord_ch_approvals_id: int | None = Field(
        default=None, gt=0, validation_alias="DISCORD_CH_APPROVALS_ID"
    )
    discord_ch_alerts_id: int | None = Field(
        default=None, gt=0, validation_alias="DISCORD_CH_ALERTS_ID"
    )
    discord_ch_log_id: int | None = Field(default=None, gt=0, validation_alias="DISCORD_CH_LOG_ID")

    # --- risk: defaults with bounds enforced here ---
    safety_buffer_usd: Cents = Field(
        default=SAFETY_BUFFER_DEFAULT_USD,
        ge=SAFETY_BUFFER_MIN_USD,
        le=SAFETY_BUFFER_MAX_USD,
        validation_alias="MAMMON_SAFETY_BUFFER_USD",
    )
    max_friction: Decimal = Field(
        default=MAX_FRICTION_CEILING,
        gt=0,
        le=MAX_FRICTION_CEILING,  # may be lowered, never raised
        validation_alias="MAMMON_MAX_FRICTION",
    )
    max_cycle_usd: Cents = Field(
        default=MAX_CYCLE_DEFAULT_USD,
        ge=MIN_ORDER_USD,  # a cap under the broker's minimum order could never buy
        le=HARD_CYCLE_CEILING_USD,
        validation_alias="MAMMON_MAX_CYCLE_USD",
    )
    drift_reserve: Decimal = Field(
        default=DRIFT_RESERVE_DEFAULT,
        ge=DRIFT_RESERVE_MIN,
        le=DRIFT_RESERVE_MAX,
        validation_alias="MAMMON_DRIFT_RESERVE",
    )
    approval_cutoff_min: int = Field(
        default=APPROVAL_CUTOFF_MAX_MINUTES,
        ge=APPROVAL_CUTOFF_MIN_MINUTES,
        le=APPROVAL_CUTOFF_MAX_MINUTES,
        validation_alias="MAMMON_APPROVAL_CUTOFF_MIN",
    )
    card_entry_mode: CardEntryMode = Field(
        default=CardEntryMode.AMOUNT, validation_alias="MAMMON_CARD_ENTRY_MODE"
    )
    # Minutes between review attempts inside a session (second plan WP-02 d); 0: off.
    repoll_min: int = Field(default=REPOLL_MIN_DEFAULT, validation_alias="MAMMON_REPOLL_MIN")
    # NoDecode: without it the loader tries to read the text 00:30-08:00 as JSON.
    quiet_hours_myt: Annotated[QuietHours, NoDecode] = Field(
        default=QuietHours(start=time(0, 30), end=time(8, 0)),
        validation_alias="MAMMON_QUIET_HOURS_MYT",
    )

    # --- operations ---
    db_path: Path = Field(default=Path("data/mammon.sqlite3"), validation_alias="MAMMON_DB_PATH")
    # A ping address usually embeds a key, so it is treated as a secret.
    heartbeat_url: SecretStr | None = Field(default=None, validation_alias="MAMMON_HEARTBEAT_URL")

    @field_validator(
        "rsa_key_path", "trd_pwd_md5", "discord_bot_token", "heartbeat_url", mode="before"
    )
    @classmethod
    def _blank_means_not_set(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("repoll_min")
    @classmethod
    def _repoll_in_bounds(cls, value: int) -> int:
        if value != 0 and not REPOLL_MIN_LOWEST <= value <= REPOLL_MIN_HIGHEST:
            raise ValueError(
                f"MAMMON_REPOLL_MIN must be 0 (off) or {REPOLL_MIN_LOWEST} to "
                f"{REPOLL_MIN_HIGHEST} minutes"
            )
        return value

    @field_validator("quiet_hours_myt", mode="before")
    @classmethod
    def _read_quiet_hours(cls, value: object) -> object:
        return QuietHours.parse(value) if isinstance(value, str) else value

    @model_validator(mode="after")
    def _trade_password_only_at_live_api(self) -> Self:
        if self.trd_pwd_md5 is not None and not self.stage.may_place_orders:
            raise ValueError(
                f"TRD_PWD_MD5 is set but the stage is {self.stage.value}. Remove it: the trade "
                "password is only allowed at stage LIVE_API (plan 6.2)."
            )
        if self.stage.may_place_orders:
            if self.trd_pwd_md5 is None:
                raise ValueError("stage LIVE_API needs TRD_PWD_MD5")
            if _MD5_HEX.fullmatch(self.trd_pwd_md5.get_secret_value()) is None:
                raise ValueError("TRD_PWD_MD5 must be 32 lowercase hexadecimal characters")
        return self

    @model_validator(mode="after")
    def _discord_is_complete_from_shadow(self) -> Self:
        if not self.stage.reads_real_account:
            return self
        required = {
            "DISCORD_BOT_TOKEN": self.discord_bot_token,
            "DISCORD_GUILD_ID": self.discord_guild_id,
            "DISCORD_APPROVER_USER_ID": self.discord_approver_user_id,
            "DISCORD_CH_APPROVALS_ID": self.discord_ch_approvals_id,
            "DISCORD_CH_ALERTS_ID": self.discord_ch_alerts_id,
            "DISCORD_CH_LOG_ID": self.discord_ch_log_id,
        }
        missing = sorted(name for name, value in required.items() if value is None)
        if missing:
            raise ValueError(f"stage {self.stage.value} needs these settings: {', '.join(missing)}")
        return self

    @model_validator(mode="after")
    def _remote_opend_must_be_encrypted(self) -> Self:
        if self.rsa_key_path is None and not _is_this_machine(self.moomoo_host):
            raise ValueError(
                "MOOMOO_HOST is not this machine, so RSA_KEY_PATH is required: account data "
                "must not cross a network unencrypted"
            )
        return self

    @model_validator(mode="after")
    def _heartbeat_is_https(self) -> Self:
        url = None if self.heartbeat_url is None else self.heartbeat_url.get_secret_value()
        if url is not None and not url.startswith("https://"):
            raise ValueError("MAMMON_HEARTBEAT_URL must start with https://")
        return self

    @property
    def opend_encrypted(self) -> bool:
        return self.rsa_key_path is not None

    @property
    def live_api_armed_path(self) -> Path:
        """The file the owner creates with `mammon arm` before LIVE_API may trade (plan 6.2)."""
        return self.db_path.parent / "LIVE_API_ARMED"


# Every name the settings read, taken from the fields so the two cannot drift apart.
ENV_NAMES: Final[frozenset[str]] = frozenset(
    str(field.validation_alias) for field in Settings.model_fields.values()
)


def unknown_setting_names(env_file: Path | None, environ: Mapping[str, str]) -> list[str]:
    """Names in Mammon's families that no setting reads, from the environment and the file.

    Only names are looked at. Values are not kept, compared or returned.
    """
    names = set(environ)
    if env_file is not None and env_file.is_file():
        names.update(dotenv_values(env_file))
    # Compared in upper case: the loader is case-sensitive, so `mammon_max_cycle_usd`
    # would be ignored just as silently as a misspelling.
    return sorted(
        name
        for name in names
        if name not in ENV_NAMES
        and (name.upper().startswith(APP_ENV_PREFIXES) or name.upper() in ENV_NAMES)
    )


def load_settings(env_file: Path | None = DEFAULT_ENV_FILE) -> Settings:
    """Build the settings from the environment and `env_file`. Pass None to skip the file.

    Raises SettingsError with a message that names what is wrong and shows no value.
    """
    unknown = unknown_setting_names(env_file, os.environ)
    if unknown:
        raise SettingsError(
            f"unknown setting name(s): {', '.join(unknown)}. Check the spelling against "
            ".env.example; a misspelt name would otherwise be ignored."
        )
    try:
        return Settings(_env_file=env_file)
    except ValidationError as error:
        problems = [
            ": ".join(
                part for part in (".".join(str(step) for step in item["loc"]), item["msg"]) if part
            )
            for item in error.errors(include_input=False, include_url=False)
        ]
        # `from None` drops the original error, which still carries the rejected values.
        raise SettingsError("invalid settings: " + "; ".join(problems)) from None
