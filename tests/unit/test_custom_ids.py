"""Button ids that survive a restart (plan 6.12)."""

from __future__ import annotations

import pytest

from mammon.adapters.discord_bot.custom_ids import (
    MAX_CUSTOM_ID_LENGTH,
    custom_id,
    new_approval_token,
    parse_custom_id,
)
from mammon.ports.interactions import ButtonAction

CYCLE = "20261203-7c1e"
TOKEN = "tok_ABCdef123456"


def test_the_ids_of_plan_6_12() -> None:
    assert custom_id(ButtonAction.APPROVE, CYCLE, TOKEN) == f"mammon:approve:{CYCLE}:{TOKEN}"
    assert custom_id(ButtonAction.DONE, CYCLE) == f"mammon:done:{CYCLE}"


@pytest.mark.parametrize("action", list(ButtonAction))
def test_every_button_round_trips(action: ButtonAction) -> None:
    token = TOKEN if action in ("approve", "abort", "confirm") else None
    parsed = parse_custom_id(custom_id(action, CYCLE, token))
    assert parsed is not None
    assert (parsed.action, parsed.cycle_id, parsed.token) == (action, CYCLE, token)
    assert TOKEN not in repr(parsed)


def test_a_token_exactly_where_it_belongs() -> None:
    with pytest.raises(ValueError):
        custom_id(ButtonAction.APPROVE, CYCLE)
    with pytest.raises(ValueError):
        custom_id(ButtonAction.DONE, CYCLE, TOKEN)
    assert parse_custom_id(f"mammon:approve:{CYCLE}") is None
    assert parse_custom_id(f"mammon:done:{CYCLE}:{TOKEN}") is None


@pytest.mark.parametrize(
    "text",
    [
        "",
        "mammon:sell:20261203-7c1e",
        "mammon:approve:2026-12-03:tok_ABCdef123456",
        "mammon:approve:20261203-7c1e:short",
        "mammon:done:20261203-7c1e:",
        "MAMMON:done:20261203-7c1e",
        "mammon-smoke:abcdef01:1",
        "xmammon:done:20261203-7c1e",
        "mammon:done:20261203-7c1e ",
    ],
)
def test_anything_else_is_not_ours(text: str) -> None:
    assert parse_custom_id(text) is None


def test_a_new_token_is_twelve_url_safe_characters() -> None:
    tokens = {new_approval_token() for _ in range(50)}
    assert len(tokens) == 50
    for token in tokens:
        assert len(token) == 12
        assert parse_custom_id(custom_id(ButtonAction.APPROVE, CYCLE, token)) is not None
    longest = custom_id(ButtonAction.CONFIRM, CYCLE, "x" * 64)
    assert len(longest) <= MAX_CUSTOM_ID_LENGTH
