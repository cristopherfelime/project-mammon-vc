"""Wiring, the scheduler and the single-instance lock (plan 6.17).

One process: the Discord client and an `AsyncIOScheduler` (APScheduler 3.x) on the same
event loop. Cron triggers carry their own time zone, so daylight saving needs no code:

- the daily poll at 09:40 New York time, Monday to Friday;
- the settlement and interest check at 09:05 Malaysia time, Monday to Friday;
- the minute tick: deadlines, reminders, the fill watch.

At start: an exclusive lock on `data/mammon.lock` (a second process exits, E22), restart
recovery, then a catch-up review if today's poll was missed (the review itself skips
outside the window and during quiet hours).

Stage decides the broker: DEV uses the simulated `FakeBroker`; every other stage the real
`OpenDGateway`, which reads the ledger before it sends anything.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from mammon.adapters.discord_bot.client import MammonBot
from mammon.adapters.discord_bot.fake_notifier import RecordingNotifier
from mammon.adapters.fake_broker import FakeBroker
from mammon.adapters.fx_oracle import BnmFxOracle
from mammon.adapters.opend_gateway import OpenDGateway
from mammon.adapters.persistence import SqliteRepo
from mammon.config.settings import Settings
from mammon.domain.contracts import BotState, OutcomeClass, Stage
from mammon.ports.broker import BrokerPort
from mammon.ports.notifier import NotifierPort
from mammon.workflows.context import FACT_STANDING_HALT, Deps, announce, briefed, session_day
from mammon.workflows.interactions import Interactions
from mammon.workflows.recovery import recover
from mammon.workflows.review import run_review
from mammon.workflows.t1_reconcile import morning_check
from mammon.workflows.timers import tick

log = logging.getLogger("mammon.app")


class AlreadyRunning(RuntimeError):
    """Another Mammon process holds the lock."""


class SystemClock:
    def now_utc(self) -> datetime:
        return datetime.now(UTC)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def lock_path(settings: Settings) -> Path:
    return settings.db_path.parent / "mammon.lock"


def acquire_lock(path: Path) -> IO[str]:
    """An exclusive, non-blocking lock held for the life of the process (E22)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise AlreadyRunning(f"another Mammon process holds {path}") from None
    return handle


DEFAULT_LEDGER = Path("data/mammon.sqlite3")


def ledger_path(settings: Settings) -> Path:
    """DEV keeps its own ledger, so the fake broker never touches a real cycle (review)."""
    if settings.stage is Stage.DEV and settings.db_path.resolve() == DEFAULT_LEDGER.resolve():
        return settings.db_path.with_name("mammon-dev.sqlite3")
    return settings.db_path


def discord_ready(settings: Settings) -> bool:
    return all(
        value is not None
        for value in (
            settings.discord_bot_token,
            settings.discord_guild_id,
            settings.discord_approver_user_id,
            settings.discord_ch_approvals_id,
            settings.discord_ch_alerts_id,
            settings.discord_ch_log_id,
        )
    )


@dataclass
class App:
    deps: Deps
    interactions: Interactions
    bot: MammonBot | None
    repo: SqliteRepo


def build_app(settings: Settings, *, use_discord: bool = True) -> App:
    """Wire the ports for `settings`. Opens the ledger; touches nothing else yet."""
    clock = SystemClock()
    repo = SqliteRepo(ledger_path(settings))
    broker: BrokerPort
    if settings.stage is Stage.DEV:
        broker = FakeBroker(now_utc=clock.now_utc)
    else:
        broker = OpenDGateway(settings, ledger=repo)
    interactions = Interactions()
    bot: MammonBot | None = None
    notifier: NotifierPort
    if use_discord and discord_ready(settings):
        bot = MammonBot(settings, interactions)
        notifier = bot
    else:
        notifier = RecordingNotifier(settings)
    deps = Deps(
        settings=settings,
        broker=broker,
        repo=repo,
        notifier=notifier,
        fx=BnmFxOracle(),
        clock=clock,
    )
    interactions.deps = deps
    return App(deps=deps, interactions=interactions, bot=bot, repo=repo)


async def guarded(deps: Deps, name: str, step: Callable[[Deps], Awaitable[Any]]) -> None:
    """Run one job under the workflow lock. An unexpected error is a real standing halt.

    The halt is recorded first (so no new cycle starts until `/mammon resume`), a cycle
    left in a working state is released, and the alert is best-effort: a failure to tell
    Discord never takes the process down (Phase 5 review C1, M2).
    """
    async with deps.lock:
        try:
            result = await step(deps)
            log.info("%s: %s", name, getattr(result, "code", result))
        except Exception as error:
            log.exception("%s failed", name)
            await _release_after_error(deps, name, error)


async def _release_after_error(deps: Deps, name: str, error: Exception) -> None:
    now = deps.clock.now_utc()
    try:
        deps.repo.set_fact(FACT_STANDING_HALT, "UNEXPECTED_ERROR", now)
        cycle = deps.repo.open_cycle()
        if cycle is not None and cycle.state in (BotState.REVIEWING, BotState.INTERROGATING):
            deps.repo.transition(
                cycle.cycle_id,
                from_state=cycle.state,
                to_state=BotState.IDLE,
                reason="UNEXPECTED_ERROR",
                payload_json="{}",
                at_utc=now,
                outcome_class=OutcomeClass.HALT,
            )
        elif cycle is not None and cycle.state is BotState.EXECUTING:
            deps.repo.transition(
                cycle.cycle_id,
                from_state=cycle.state,
                to_state=BotState.HALTED_RISK_GUARD,
                reason="UNEXPECTED_ERROR",
                payload_json="{}",
                at_utc=now,
            )
    except Exception:
        log.exception("could not record the halt after %s failed", name)
    try:
        await announce(
            deps,
            OutcomeClass.HALT,
            "UNEXPECTED_ERROR",
            None,
            (f"{name}: {type(error).__name__}. Check the log, then /mammon resume.",),
        )
    except Exception:
        log.exception("could not post the halt after %s failed", name)


async def catch_up(deps: Deps) -> Any:
    """The review at start, unless today's session already had a brief (6.17).

    A review that ended without a brief (a failed post, a restart mid-review, a wait)
    does not use up the day (Phase 5 review M4); the review's own checks still apply.
    """
    day = session_day(deps.clock.now_utc())
    if any(briefed(deps, cycle) for cycle in deps.repo.cycles_for_session(day)):
        return "ALREADY_BRIEFED_TODAY"
    return await run_review(deps, trigger="CATCH_UP")


def schedule(deps: Deps) -> Any:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    scheduler = AsyncIOScheduler(timezone=UTC)
    scheduler.add_job(
        guarded,
        CronTrigger(day_of_week="mon-fri", hour=9, minute=40, timezone="America/New_York"),
        args=(deps, "daily poll", run_review),
        id="daily_poll",
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        guarded,
        CronTrigger(day_of_week="mon-fri", hour=9, minute=5, timezone="Asia/Kuala_Lumpur"),
        args=(deps, "settlement check", morning_check),
        id="settlement",
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        guarded,
        IntervalTrigger(seconds=60),
        args=(deps, "tick", tick),
        id="tick",
        coalesce=True,
        max_instances=1,
    )
    return scheduler


DISCORD_READY_WAIT_S = 120.0
DISCORD_POLL_S = 0.05
DISCORD_RETRY_S = 60.0


async def wait_for_discord(
    bot: MammonBot,
    connection: asyncio.Task[None] | None = None,
    timeout_s: float | None = None,
) -> None:
    """Wait up to `timeout_s` for Discord to be ready, without racing `Client.login()`."""
    limit = DISCORD_READY_WAIT_S if timeout_s is None else timeout_s

    async def _until_ready() -> None:
        while True:
            if connection is not None and connection.done():
                return
            try:
                await bot.wait_until_ready()
                return
            except RuntimeError:
                # discord.py leaves Client._ready uninitialized until Client.login() runs.
                if connection is not None and connection.done():
                    return
                await asyncio.sleep(DISCORD_POLL_S)

    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(_until_ready(), limit)


async def keep_discord_connected(bot: MammonBot, token: str) -> None:
    """Connect, and reconnect after a failure, while the scheduler keeps working (review M8)."""
    import discord

    while True:
        try:
            await bot.start(token)
            return  # closed on purpose
        except discord.LoginFailure:
            log.error("Discord refused the bot token; messages are not delivered")
            return
        except Exception as error:
            log.warning("Discord connection failed (%s); retrying", type(error).__name__)
            if bot.is_closed():
                return
            await asyncio.sleep(DISCORD_RETRY_S)


async def run(settings: Settings) -> int:
    """`mammon run`: the bot until stopped. Returns a process exit code."""
    try:
        handle = acquire_lock(lock_path(settings))
    except AlreadyRunning as error:
        log.error("%s", error)
        return 3
    app = build_app(settings)
    connection: asyncio.Task[None] | None = None
    try:
        deps = app.deps
        if app.bot is not None:
            token = settings.discord_bot_token
            assert token is not None
            connection = asyncio.create_task(
                keep_discord_connected(app.bot, token.get_secret_value())
            )
            # Recovery and catch-up post messages: wait for Discord, but not for ever.
            await wait_for_discord(app.bot, connection, DISCORD_READY_WAIT_S)
        else:
            log.warning("Discord is not configured: messages are only logged (stage DEV)")
        await guarded(deps, "recovery", recover)
        await guarded(deps, "catch-up", catch_up)
        scheduler = schedule(deps)
        scheduler.start()
        try:
            await (connection if connection is not None else asyncio.Event().wait())
            if connection is not None:
                await asyncio.Event().wait()  # Discord gave up: keep the jobs running
        finally:
            scheduler.shutdown(wait=False)
    finally:
        if app.bot is not None:
            await app.bot.close()
        if connection is not None:
            connection.cancel()
        app.repo.close()
        with contextlib.suppress(OSError):
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()
    return 0
