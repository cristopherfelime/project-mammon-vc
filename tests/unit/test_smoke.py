"""`mammon discord-smoke`: the verdicts on a test press, and the command line."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from builders import APPROVER_ID, DISCORD_VALUES, STRANGER_ID, make_settings

from mammon.__main__ import main
from mammon.adapters.discord_bot.custom_ids import parse_custom_id
from mammon.adapters.discord_bot.smoke import (
    SMOKE_PATTERN,
    SmokeButton,
    mask_user,
    missing_settings,
    smoke_card,
    smoke_verdict,
)
from mammon.domain.contracts import Stage

LIVE = make_settings(Stage.LIVE_MANUAL)
GUILD = DISCORD_VALUES["discord_guild_id"]
LOG = DISCORD_VALUES["discord_ch_log_id"]


def test_the_approver_on_the_test_card_is_told_it_works() -> None:
    verdict = smoke_verdict(user_id=APPROVER_ID, guild_id=GUILD, channel_id=LOG, settings=LIVE)
    assert verdict.reply.startswith("Works.")
    assert not verdict.stranger


def test_a_second_account_is_refused_and_reported() -> None:
    verdict = smoke_verdict(user_id=STRANGER_ID, guild_id=GUILD, channel_id=LOG, settings=LIVE)
    assert verdict.reply.startswith("Refused: only the approver")
    assert verdict.stranger


def test_the_approver_elsewhere_is_refused_quietly() -> None:
    verdict = smoke_verdict(user_id=APPROVER_ID, guild_id=None, channel_id=LOG, settings=LIVE)
    assert verdict.reply.startswith("Refused")
    assert not verdict.stranger


def test_the_smoke_settings_are_named_when_missing() -> None:
    assert missing_settings(LIVE) == []
    assert missing_settings(make_settings(Stage.DEV)) == [
        "DISCORD_BOT_TOKEN",
        "DISCORD_GUILD_ID",
        "DISCORD_APPROVER_USER_ID",
        "DISCORD_CH_APPROVALS_ID",
        "DISCORD_CH_ALERTS_ID",
        "DISCORD_CH_LOG_ID",
    ]


def test_the_test_card_says_nothing_is_bought() -> None:
    text = smoke_card("abcdef01", 10).text
    assert "Nothing is bought and nothing is changed." in text
    assert "after 10 minute(s)" in text


async def test_a_test_button_is_not_one_of_mammons_real_buttons() -> None:
    custom = "mammon-smoke:abcdef01:2"
    assert parse_custom_id(custom) is None  # the real bot ignores it
    match = re.fullmatch(SMOKE_PATTERN, custom)
    rebuilt = await SmokeButton.from_custom_id(None, SimpleNamespace(custom_id=custom), match)  # type: ignore[arg-type]
    assert rebuilt.number == 2


def test_a_user_id_is_masked_in_the_alert() -> None:
    assert mask_user(222222222222222222) == "…2222"


def test_the_command_line_needs_the_discord_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here: the owner's file is never read by a test
    assert main(["discord-smoke"]) == 2
    assert "DISCORD_BOT_TOKEN" in capsys.readouterr().err


@pytest.mark.parametrize("minutes", ["0", "61", "x"])
def test_the_listening_time_is_bounded(minutes: str) -> None:
    with pytest.raises(SystemExit):
        main(["discord-smoke", "--minutes", minutes])
