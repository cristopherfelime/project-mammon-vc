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
from harness import (
    CardHarness,
    CashHarness,
    CashInputs,
    CycleHarness,
    GatewayHarness,
    RepoHarness,
    pending,
)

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


@pytest.fixture
def gateway_harness() -> GatewayHarness:
    pending("mammon.adapters.opend_gateway", 3, "gateway_harness")


@pytest.fixture
def repo_harness() -> RepoHarness:
    pending("mammon.adapters.persistence", 3, "repo_harness")


@pytest.fixture(scope="session")
def card_harness() -> CardHarness:
    pending("mammon.adapters.discord_bot.cards", 4, "card_harness")


@pytest.fixture
def cycle_harness() -> CycleHarness:
    pending("mammon.workflows.review", 5, "cycle_harness")
