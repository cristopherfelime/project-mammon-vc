"""What later phases must supply to the invariant tests, and the tripwire that enforces it.

Every invariant test states its rule against something frozen in phase 1: a contract or
a port. Some rules can only be exercised once a later phase has built the module that
has to obey them. Until then the fixture that supplies that module skips the test.

A skip cannot outlive its reason. `pending` FAILS as soon as the module exists while its
fixture is still a placeholder. The moment phase 3 creates `mammon.adapters.opend_gateway`,
the gateway invariants go red until its fixture in tests/conftest.py builds a
real harness and the tests pass. Replacing a placeholder with a real harness is wiring,
not weakening: the test bodies and their assertions stay as written.

What each later phase must supply is described by the harness classes below.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import NoReturn, Protocol

import pytest

from mammon.domain.contracts import OrderIntent, Stage
from mammon.ports.broker import AccountRef, BrokerPort
from mammon.ports.interactions import ButtonAction
from mammon.ports.notifier import BriefCard, OrderCard
from mammon.ports.repo import RepoPort


def module_exists(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:  # a parent package does not exist yet
        return False


def pending(module: str, phase: int, harness: str) -> NoReturn:
    """Skip while `module` does not exist; fail once it does and the fixture is unwired."""
    if not module_exists(module):
        pytest.skip(f"phase {phase} builds {module}; this invariant runs once it exists")
    pytest.fail(
        f"{module} exists but the `{harness}` fixture in tests/conftest.py is "
        "still a placeholder. Wire it to the real module. Do not skip or delete the test."
    )


# ---------------------------------------------------------------------------
# Phase 2: the cash formula (domain/cash.py)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CashInputs:
    """The numbers of spec 2.1, already in USD except the two ringgit fields."""

    power_usd: Decimal
    us_cash: Decimal
    my_cash: Decimal
    myr_net_cash_power: Decimal
    frozen_cash_usd: Decimal
    usdmyr_fx: Decimal
    safety_buffer_usd: Decimal


class CashHarness(Protocol):
    def net_deployable_usd(self, inputs: CashInputs) -> Decimal:
        """The net deployable cash that `domain/cash.py` computes for these inputs."""
        ...


# ---------------------------------------------------------------------------
# Phase 3: the gateway on a recording fake SDK, and the ledger
# ---------------------------------------------------------------------------


class GatewayHarness(Protocol):
    """A real `OpenDGateway` whose SDK is a recording fake. No network, no OpenD."""

    account: AccountRef

    def build(self, stage: Stage) -> BrokerPort:
        """A gateway at `stage`, with the default settings (cycle cap USD 250).

        At LIVE_API it is armed, has a trade password, and its ledger facts say
        `fractional_api` is true with three-decimal quantities, so an ordinary API
        intent is allowed to reach the SDK.
        """
        ...

    def sdk_calls(self) -> Sequence[str]:
        """The name of every SDK method called since the harness was made, in order."""
        ...

    def last_order_kwargs(self) -> Mapping[str, object]:
        """Every argument of the last `place_order` call, by parameter name."""
        ...


class RepoHarness(Protocol):
    def make(self) -> RepoPort:
        """A new, empty ledger in a temporary folder."""
        ...


# ---------------------------------------------------------------------------
# Phase 4: card text
# ---------------------------------------------------------------------------


class CardHarness(Protocol):
    def brief_text(self, card: BriefCard) -> str:
        """Everything a person can read on the brief the Discord adapter would post."""
        ...

    def order_card_text(self, card: OrderCard) -> str:
        """Everything a person can read on the order card, built with the default settings.

        The builder must refuse a card it should not show: a ticker outside the universe,
        a side other than buy, or a total above the configured cycle cap (USD 250).
        """
        ...


# ---------------------------------------------------------------------------
# Phase 5: a whole cycle on the fake broker, a recording notifier and a set clock
# ---------------------------------------------------------------------------


class CycleHarness(Protocol):
    """The workflows wired to `FakeBroker`, a recording notifier, a ledger and a test clock.

    The fake account holds enough unleveraged cash for a three-leg purchase unless a
    test says otherwise. The stage is LIVE_MANUAL.
    """

    approver_id: int

    async def poll(
        self, *, now_utc: datetime, market_state: str = "AFTERNOON", float_pending: bool = False
    ) -> None:
        """Run one daily poll at `now_utc` with all three ETFs in `market_state`.

        The fake broker keeps reporting that state until the next poll, so a later
        button press sees it too.
        """
        ...

    async def press(self, action: ButtonAction, *, user_id: int, at_utc: datetime) -> str:
        """Press a button on the newest brief or card as `user_id`; return the reply text."""
        ...

    def briefs(self) -> Sequence[BriefCard]: ...

    def order_cards(self) -> Sequence[OrderCard]: ...

    def intents(self) -> Sequence[OrderIntent]:
        """Every order intent in the ledger."""
        ...

    def open_cycle_count(self) -> int: ...
