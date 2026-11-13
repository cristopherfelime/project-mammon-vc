"""The workflows wired to the fake broker, a recording notifier, a ledger and a set clock.

Used by `cycle_harness` (the phase 5 invariant tests) and by the integration scenarios.
Nothing here touches the network, OpenD, Discord or the owner's `.env`.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from builders import APPROVER_ID, DISCORD_VALUES, NOW, make_settings

from mammon.adapters.discord_bot.custom_ids import parse_custom_id
from mammon.adapters.discord_bot.fake_notifier import RecordingNotifier
from mammon.adapters.fake_broker import FakeBroker
from mammon.adapters.persistence import SqliteRepo
from mammon.domain.contracts import OrderIntent, Stage
from mammon.ports.fx import ReferenceRate
from mammon.ports.interactions import ButtonAction, ButtonPress
from mammon.ports.notifier import BriefCard, OrderCard
from mammon.ports.repo import FACT_API_QTY_DECIMALS, FACT_FRACTIONAL_API
from mammon.workflows.context import Deps
from mammon.workflows.interactions import Interactions
from mammon.workflows.review import ReviewResult, run_review

GUILD = DISCORD_VALUES["discord_guild_id"]


class TestClock:
    """`ClockPort` whose time the test sets; sleeping moves it forward at once."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def now_utc(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class FixedRate:
    """`FxRatePort` with Bank Negara's rate fixed, or down."""

    def __init__(self, clock: TestClock, rate: str = "4.0805") -> None:
        self.clock = clock
        self.rate = Decimal(rate)
        self.down = False

    def reference_usdmyr(self) -> ReferenceRate | None:
        if self.down:
            return None
        return ReferenceRate(
            usdmyr=self.rate,
            rate_date=self.clock.now.date(),
            session="1700",
            fetched_at_utc=self.clock.now,
        )


class CycleWorld:
    """The whole bot at `stage` (LIVE_MANUAL by default) on a simulated account."""

    def __init__(self, folder: Path, stage: Stage = Stage.LIVE_MANUAL, **settings: Any) -> None:
        self.clock = TestClock(NOW)
        self.settings = make_settings(stage, db_path=folder / "data" / "mammon.sqlite3", **settings)
        self.broker = FakeBroker(
            stage=stage,
            now_utc=self.clock.now_utc,
            armed=stage.may_place_orders,
            max_cycle_usd=self.settings.max_cycle_usd,
        )
        self.repo = SqliteRepo(self.settings.db_path)
        if stage.may_place_orders:
            self.repo.set_fact(FACT_FRACTIONAL_API, "true", NOW)
            self.repo.set_fact(FACT_API_QTY_DECIMALS, "3", NOW)
        self.notifier = RecordingNotifier(self.settings)
        self.fx = FixedRate(self.clock)
        self.deps = Deps(
            settings=self.settings,
            broker=self.broker,
            repo=self.repo,
            notifier=self.notifier,
            fx=self.fx,
            clock=self.clock,
        )
        self.interactions = Interactions(self.deps)
        self.approver_id = APPROVER_ID
        self.last: ReviewResult | None = None

    def close(self) -> None:
        self.repo.close()

    # --- the CycleHarness protocol -----------------------------------------------------------

    async def poll(
        self, *, now_utc: datetime, market_state: str = "AFTERNOON", float_pending: bool = False
    ) -> None:
        """One daily poll; its result is kept in `last`."""
        self.clock.now = now_utc
        self.broker.market = market_state
        if float_pending:  # a purchase from ringgit the bot did not make, not yet swept
            self.broker.us_cash = Decimal("-40.00")
            self.broker.my_locked = Decimal("164.00")
        self.last = await run_review(self.deps)

    async def press(self, action: ButtonAction, *, user_id: int, at_utc: datetime) -> str:
        """Press `action` on the newest message that carries it, as `user_id`."""
        self.clock.now = at_utc
        for posted in reversed(self.notifier.posted):
            for spec in posted.view.buttons:
                parsed = parse_custom_id(spec.custom_id)
                if parsed is None or parsed.action is not action:
                    continue
                press = ButtonPress(
                    action=action,
                    cycle_id=parsed.cycle_id,
                    token=parsed.token,
                    user_id=user_id,
                    guild_id=GUILD,
                    channel_id=posted.ref.channel_id,
                    message_id=posted.ref.message_id,
                    pressed_at_utc=at_utc,
                )
                return (await self.interactions.on_button(press)).text
        return "NO_SUCH_BUTTON"

    def briefs(self) -> Sequence[BriefCard]:
        return self.notifier.briefs()

    def order_cards(self) -> Sequence[OrderCard]:
        return self.notifier.order_cards()

    def intents(self) -> Sequence[OrderIntent]:
        cycles = dict.fromkeys(brief.report.cycle_id for brief in self.briefs())
        return [t.intent for cycle_id in cycles for t in self.repo.intents(cycle_id)]

    def open_cycle_count(self) -> int:
        return 0 if self.repo.open_cycle() is None else 1
