"""Button ids that survive a restart (plan 6.12).

A button's `custom_id` carries everything needed to act on it later, so the bot can be
restarted between the brief and the press: `mammon:<action>:<cycle_id>[:<token>]`.

Approve, Abort and Confirm carry the approval token: 12 random URL-safe characters
created with the brief. The ledger stores only its SHA-256 (`approval_token_hash`).
The other buttons carry no token; the cycle state decides whether they still apply.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import Final

from mammon.ports.interactions import ButtonAction

PREFIX: Final = "mammon"
# Discord's limit for a custom_id.
MAX_CUSTOM_ID_LENGTH: Final = 100
TOKEN_ACTIONS: Final = frozenset({ButtonAction.APPROVE, ButtonAction.ABORT, ButtonAction.CONFIRM})
_ACTIONS: Final = "|".join(action.value for action in ButtonAction)
# The one pattern the bot listens for. Anything else is not Mammon's button.
CUSTOM_ID_PATTERN: Final = (
    rf"{PREFIX}:(?P<action>{_ACTIONS}):(?P<cycle_id>[0-9]{{8}}-[0-9a-f]{{4}})"
    r"(?::(?P<token>[A-Za-z0-9_-]{12,64}))?"
)
_COMPILED: Final = re.compile(CUSTOM_ID_PATTERN)


@dataclass(frozen=True)
class ParsedId:
    action: ButtonAction
    cycle_id: str
    token: str | None

    def __repr__(self) -> str:  # the token stays out of logs and tracebacks
        return f"ParsedId(action={self.action.value}, cycle_id={self.cycle_id})"


def new_approval_token() -> str:
    """12 random URL-safe characters (72 bits), created once per brief."""
    return secrets.token_urlsafe(9)


def custom_id(action: ButtonAction, cycle_id: str, token: str | None = None) -> str:
    """The id of one button. A token is required exactly for Approve, Abort and Confirm."""
    action = ButtonAction(action)
    if (action in TOKEN_ACTIONS) != (token is not None):
        raise ValueError(
            f"the {action.value} button {'needs' if token is None else 'takes no'} token"
        )
    text = f"{PREFIX}:{action.value}:{cycle_id}" + ("" if token is None else f":{token}")
    if len(text) > MAX_CUSTOM_ID_LENGTH or parse_custom_id(text) is None:
        raise ValueError("not a valid Mammon button id")
    return text


def parse_custom_id(text: str) -> ParsedId | None:
    """The parts of a Mammon button id, or None when the id is not one of ours."""
    match = _COMPILED.fullmatch(text)
    if match is None:
        return None
    action = ButtonAction(match["action"])
    token = match["token"]
    if (action in TOKEN_ACTIONS) != (token is not None):
        return None
    return ParsedId(action=action, cycle_id=match["cycle_id"], token=token)
