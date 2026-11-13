"""Shared test setup.

Two rules are enforced here for every test:

1. No test opens a network connection. A test that tries gets an OSError. The only
   exception is the owner-run `opend` marker, which is deselected by default.
2. No test reads the real `.env`. Settings are built from explicit values.
"""

from __future__ import annotations

import importlib.util
import os
import socket
import sys
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from builders import NOW, make_api_report, make_settings
from cycle_world import CycleWorld
from fake_moomoo import default_scenario
from harness import (
    CardHarness,
    CashHarness,
    CashInputs,
    CycleHarness,
    GatewayHarness,
    RepoHarness,
)
from ledger_steps import approve, open_brief
from recording_sdk import Journal, make_recording_sdk

from mammon.adapters.discord_bot.cards import brief_view, order_card_view
from mammon.adapters.opend_gateway import OpenDGateway
from mammon.adapters.persistence import SqliteRepo
from mammon.domain.contracts import ExecChannel, Stage, intents_from_report
from mammon.ports.notifier import BriefCard, OrderCard
from mammon.ports.repo import FACT_API_QTY_DECIMALS, FACT_FRACTIONAL_API

REPO_ROOT = Path(__file__).resolve().parents[1]
PROBE_PATH = REPO_ROOT / "scripts" / "probe_opend.py"

# Variables the application reads. Tests start without them so the owner's shell or a
# stray export cannot change a result.
APP_ENV_PREFIXES = ("MAMMON_", "MOOMOO_", "DISCORD_")
APP_ENV_NAMES = ("TRD_PWD_MD5", "RSA_KEY_PATH")


class NetworkBlockedError(OSError):
    """Raised when a test tries to open a network connection."""


@pytest.fixture(autouse=True)
def _no_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.node.get_closest_marker("opend") is not None:
        return

    def refuse(self: socket.socket, address: Any, *args: Any, **kwargs: Any) -> None:
        raise NetworkBlockedError(f"tests must not open network connections (tried {address!r})")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)


@pytest.fixture(autouse=True)
def _clean_app_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(APP_ENV_PREFIXES) or name in APP_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)


def _load_probe() -> ModuleType:
    spec = importlib.util.spec_from_file_location("probe_opend", PROBE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["probe_opend"] = module  # dataclasses look the module up while it loads
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def probe_module() -> ModuleType:
    """scripts/probe_opend.py as a module. Loading it does not import the broker SDK."""
    return _load_probe()


@pytest.fixture(scope="session")
def real_sdk(
    probe_module: ModuleType, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[ModuleType]:
    """The installed broker SDK, imported without touching the home folder or OpenD.

    The SDK creates a log folder under $HOME when it is first imported, so HOME points
    at a temporary folder for that moment. No connection object is ever created.
    """
    home = tmp_path_factory.mktemp("sdk_home")
    previous = os.environ.get("HOME")
    os.environ["HOME"] = str(home)
    try:
        module = probe_module.load_sdk()
    finally:
        if previous is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = previous
    yield module


# ---------------------------------------------------------------------------
# Invariant harnesses (tests/invariants). Each is a placeholder until the phase named in
# it builds the module: it skips while the module is missing and FAILS once the module
# exists, so a later phase has to wire it. tests/support/harness.py says what to supply.
# They live here, not in a second conftest, because mypy rejects two modules of one name.
# ---------------------------------------------------------------------------


class _DomainCash:
    """Phase 2: `domain/cash.py` as the I4 property test sees it."""

    def net_deployable_usd(self, inputs: CashInputs) -> Decimal:
        from mammon.domain.cash import deployable_now

        return deployable_now(
            power_usd=inputs.power_usd,
            us_cash=inputs.us_cash,
            my_cash=inputs.my_cash,
            # Nothing locked and no recent fill: the float is judged on USD cash alone.
            my_avl_withdrawal_cash=inputs.my_cash,
            myr_net_cash_power=inputs.myr_net_cash_power,
            frozen_cash_usd=inputs.frozen_cash_usd,
            fx=inputs.usdmyr_fx,
            safety_buffer_usd=inputs.safety_buffer_usd,
            unreconciled_fill_36h=False,
        )


@pytest.fixture(scope="session")
def cash_harness() -> CashHarness:
    return _DomainCash()


class _GatewayOnRecordingSdk:
    """Phase 3: a real `OpenDGateway` on the recording fake SDK. No network, no OpenD.

    At LIVE_API the gateway is armed (the file exists in a temporary data folder), has a
    trade password (`make_settings`), and its ledger says `fractional_api` is true with
    three-decimal quantities. The clock and the quotes are on the session day of the
    default API brief (2026-12-03, 10:00 in New York), and the ledger holds that brief's
    intents, stored through the normal approval steps, so an ordinary API intent reaches
    the SDK while anything else is refused.
    """

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._scenario = default_scenario()
        self._scenario.now = NOW  # the session day of the default brief
        for row in self._scenario.snapshots.values():
            row["update_time"] = "2026-12-03 09:59:58"  # New York time, 2 s before NOW
        self._journal = Journal()
        self.ledger = SqliteRepo(folder / "ledger.sqlite3")
        self.ledger.set_fact(FACT_FRACTIONAL_API, "true", NOW)
        self.ledger.set_fact(FACT_API_QTY_DECIMALS, "3", NOW)
        report = open_brief(
            self.ledger, exec_channel=ExecChannel.API, orders=make_api_report().orders
        )
        approve(self.ledger)
        self.ledger.save_intents(intents_from_report(report), NOW)
        self.account = self.build(Stage.DEV).resolve_account("5157")

    def build(self, stage: Stage) -> OpenDGateway:
        settings = make_settings(stage, db_path=self._folder / "data" / "mammon.sqlite3")
        if stage.may_place_orders:
            settings.live_api_armed_path.parent.mkdir(parents=True, exist_ok=True)
            settings.live_api_armed_path.touch()
        return OpenDGateway(
            settings,
            ledger=self.ledger,
            sdk=make_recording_sdk(self._scenario, self._journal),
            tcp_check=lambda host, port, timeout: None,
            now_utc=lambda: self._scenario.now,
            sleep=lambda seconds: None,
        )

    def sdk_calls(self) -> list[str]:
        return list(self._journal.calls)

    def last_order_kwargs(self) -> dict[str, object]:
        assert self._journal.orders, "place_order was never called"
        return dict(self._journal.orders[-1])


@pytest.fixture
def gateway_harness(tmp_path: Path) -> Iterator[GatewayHarness]:
    harness = _GatewayOnRecordingSdk(tmp_path)
    yield harness
    harness.ledger.close()


class _SqliteLedgers:
    """Phase 3: a new, empty SQLite ledger per `make()`, each in its own file."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self.made: list[SqliteRepo] = []

    def make(self) -> SqliteRepo:
        repo = SqliteRepo(self._folder / f"ledger-{len(self.made)}.sqlite3")
        self.made.append(repo)
        return repo


@pytest.fixture
def repo_harness(tmp_path: Path) -> Iterator[RepoHarness]:
    ledgers = _SqliteLedgers(tmp_path)
    yield ledgers
    for repo in ledgers.made:
        repo.close()


class _CardBuilders:
    """Phase 4: the Discord card builders with the default settings (cycle cap USD 250)."""

    def __init__(self) -> None:
        self.settings = make_settings()

    def brief_text(self, card: BriefCard) -> str:
        return brief_view(card, self.settings).text

    def order_card_text(self, card: OrderCard) -> str:
        return order_card_view(card, self.settings).text


@pytest.fixture(scope="session")
def card_harness() -> CardHarness:
    return _CardBuilders()


@pytest.fixture
def cycle_harness(tmp_path: Path) -> Iterator[CycleHarness]:
    """Phase 5: the workflows on FakeBroker, a recording notifier, a ledger and a set clock."""
    world = CycleWorld(tmp_path)
    yield world
    world.close()
