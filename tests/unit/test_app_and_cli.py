"""The app wiring, the terminal approval and the command line. No network, no real `.env`."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from builders import APPROVE_BY, APPROVER_ID, DISCORD_VALUES, NOW, TRADE_PASSWORD_MD5, make_settings
from cycle_world import CycleWorld

from mammon.__main__ import main
from mammon.adapters.discord_bot.fake_notifier import RecordingNotifier
from mammon.adapters.fake_broker import FakeBroker
from mammon.app import build_app, catch_up, guarded, minute, rehearse_step, run, schedule
from mammon.domain.contracts import BotState, Stage
from mammon.ports.interactions import ButtonAction
from mammon.ports.notifier import NoticeKind
from mammon.workflows.context import Deps
from mammon.workflows.interactions import terminal_approve


@pytest.fixture
def world(tmp_path: Path) -> Iterator[CycleWorld]:
    built = CycleWorld(tmp_path)
    yield built
    built.close()


# --- the app ---------------------------------------------------------------------------------


def test_dev_runs_on_the_fake_broker_and_logs_messages(tmp_path: Path) -> None:
    app = build_app(make_settings(Stage.DEV, db_path=tmp_path / "data" / "m.sqlite3"))
    try:
        assert isinstance(app.deps.broker, FakeBroker)
        assert isinstance(app.deps.notifier, RecordingNotifier)
        assert app.bot is None
    finally:
        app.repo.close()


def test_the_three_jobs_and_their_time_zones(world: CycleWorld) -> None:
    scheduler = schedule(world.deps)
    jobs = {job.id: job.trigger for job in scheduler.get_jobs()}
    assert set(jobs) == {"daily_poll", "settlement", "tick"}
    assert "hour='9', minute='40'" in str(jobs["daily_poll"])
    assert str(jobs["daily_poll"].timezone) == "America/New_York"
    assert "hour='9', minute='5'" in str(jobs["settlement"])
    assert str(jobs["settlement"].timezone) == "Asia/Kuala_Lumpur"


async def test_catch_up_runs_once_per_session(world: CycleWorld) -> None:
    result = await catch_up(world.deps)
    assert getattr(result, "briefed", False)
    world.clock.now = NOW + timedelta(minutes=5)
    assert await catch_up(world.deps) == "ALREADY_BRIEFED_TODAY"


async def test_an_unexpected_error_in_a_job_is_a_halt_notice(world: CycleWorld) -> None:
    async def broken(deps: Deps) -> None:
        raise RuntimeError("boom")

    await guarded(world.deps, "test job", broken)
    (notice,) = world.notifier.notices()
    assert notice.kind is NoticeKind.HALT
    assert "UNEXPECTED_ERROR" in notice.title


# --- the terminal approval (amendment A3) ------------------------------------------------------


async def test_the_terminal_approves_like_the_button(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    cycle_id = world.briefs()[0].report.cycle_id
    answer = await terminal_approve(world.deps, cycle_id)
    assert answer.startswith("Approved")
    assert len(world.order_cards()) == 1
    cycle = world.repo.get_cycle(cycle_id)
    assert cycle is not None and cycle.state is BotState.AWAITING_MANUAL_FILL


async def test_the_terminal_refuses_what_a_button_would(world: CycleWorld) -> None:
    assert "not awaiting approval" in await terminal_approve(world.deps, "20261203-ffff")
    await world.poll(now_utc=NOW)
    cycle_id = world.briefs()[0].report.cycle_id
    world.clock.now = APPROVE_BY
    assert "deadline has passed" in await terminal_approve(world.deps, cycle_id)
    assert world.intents() == []


async def test_the_terminal_never_approves_an_api_cycle(tmp_path: Path) -> None:
    world = CycleWorld(tmp_path, Stage.LIVE_API)
    try:
        await world.poll(now_utc=NOW)
        answer = await terminal_approve(world.deps, world.briefs()[0].report.cycle_id)
        assert "Discord only" in answer
    finally:
        world.close()


# --- the command line ------------------------------------------------------------------------


def env_file(folder: Path, stage: Stage = Stage.DEV, **extra: str) -> None:
    lines = [f"MAMMON_STAGE={stage.value}", f"MAMMON_DB_PATH={folder / 'data' / 'm.sqlite3'}"]
    if stage is not Stage.DEV:
        lines += [f"{name.upper()}={value}" for name, value in DISCORD_VALUES.items()]
    lines += [f"{name}={value}" for name, value in extra.items()]
    (folder / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def in_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)  # the test's own .env, never the owner's
    return tmp_path


def test_status_and_cycle_read_the_ledger(
    in_folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env_file(in_folder)
    assert main(["status"]) == 0
    assert "No cycle is open." in capsys.readouterr().out
    assert main(["cycle", "20261203-ffff"]) == 0
    assert "No such cycle." in capsys.readouterr().out


def test_doctor_at_dev(in_folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file(in_folder)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "Stage: DEV" in out and "reachable=True" in out


def test_arm_needs_live_api(in_folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file(in_folder)
    assert main(["arm"], ask=lambda prompt: "ARM") == 2
    assert not (in_folder / "data" / "LIVE_API_ARMED").exists()


def test_arm_at_live_api_needs_the_word(in_folder: Path) -> None:
    env_file(in_folder, Stage.LIVE_API, TRD_PWD_MD5=TRADE_PASSWORD_MD5)
    assert main(["arm"], ask=lambda prompt: "yes") == 1
    assert not (in_folder / "data" / "LIVE_API_ARMED").exists()
    assert main(["arm"], ask=lambda prompt: "ARM") == 0
    assert (in_folder / "data" / "LIVE_API_ARMED").is_file()


def test_approve_shows_the_legs_and_needs_the_id_typed_again(
    in_folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env_file(in_folder)
    assert main(["approve", "20261203-7c1e"], ask=lambda prompt: "20261203-0000") == 1
    assert "No such brief" in capsys.readouterr().out


def test_approve_beside_a_running_bot_is_refused_plainly(
    in_folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from mammon.app import acquire_lock, ledger_path, lock_path

    env_file(in_folder)
    settings = make_settings(Stage.DEV, db_path=in_folder / "data" / "m.sqlite3")
    held = acquire_lock(lock_path(settings))
    try:
        assert main(["approve", "20261203-7c1e"], ask=lambda prompt: "x") == 3
        assert "Mammon is running" in capsys.readouterr().err
    finally:
        held.close()
    assert ledger_path(settings) == settings.db_path  # a custom path is kept at DEV


def test_dev_keeps_its_own_ledger_by_default() -> None:
    from mammon.app import ledger_path

    assert ledger_path(make_settings(Stage.DEV)) == Path("data/mammon-dev.sqlite3")
    assert ledger_path(make_settings(Stage.SHADOW)) == Path("data/mammon.sqlite3")


def test_the_approval_token_is_blanked_from_logs() -> None:
    import logging

    from mammon.__main__ import RedactTokens

    record = logging.LogRecord(
        "asyncio", logging.ERROR, __file__, 1,
        "Task was destroyed: discord-ui-dynamic-item-MammonButton-%s",
        ("mammon:approve:20261203-7c1e:tok_ABCdef123456",), None,
    )  # fmt: skip
    RedactTokens().filter(record)
    assert "tok_ABCdef123456" not in record.getMessage()
    assert "mammon:approve:20261203-7c1e:[token]" in record.getMessage()


PRE_LOGIN_ERROR = (
    "Client has not been properly initialised. "
    "Please use the login method or asynchronous context manager before calling this method"
)


class _PreLoginBot:
    """Mimics discord.py's wait_until_ready() raising RuntimeError before login() initializes it."""

    def __init__(self, *, ready_after_s: float | None = 0.03) -> None:
        import asyncio

        self.ready_after_s = ready_after_s
        self.ready = asyncio.Event()
        self.closed_event = asyncio.Event()
        self.wait_calls = 0

    async def start(self, token: str) -> None:
        import asyncio

        if self.ready_after_s is not None:
            await asyncio.sleep(self.ready_after_s)
            self.ready.set()
        await self.closed_event.wait()

    async def wait_until_ready(self) -> None:
        self.wait_calls += 1
        if not self.ready.is_set():
            raise RuntimeError(PRE_LOGIN_ERROR)
        await self.ready.wait()

    def is_closed(self) -> bool:
        return self.closed_event.is_set()

    async def close(self) -> None:
        self.closed_event.set()


async def test_wait_for_discord_retries_pre_login_runtime_error_and_exits_on_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from typing import cast

    import mammon.app as app_mod
    from mammon.adapters.discord_bot.client import MammonBot
    from mammon.app import wait_for_discord

    monkeypatch.setattr(app_mod, "DISCORD_POLL_S", 0.01)

    bot = _PreLoginBot(ready_after_s=None)
    calls = 0

    async def flaky_wait() -> None:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RuntimeError(PRE_LOGIN_ERROR)

    monkeypatch.setattr(bot, "wait_until_ready", flaky_wait)
    await wait_for_discord(cast(MammonBot, bot), timeout_s=1.0)
    assert calls == 3

    # If the connection task ends early (e.g. LoginFailure), stop waiting immediately.
    never_bot = _PreLoginBot(ready_after_s=None)
    finished: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(0))
    await finished
    await wait_for_discord(cast(MammonBot, never_bot), finished, timeout_s=5.0)
    assert never_bot.wait_calls == 0


async def _run_app_until_catch_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ready_after_s: float | None,
    ready_wait_s: float = 2.0,
) -> _PreLoginBot:
    import asyncio
    from contextlib import suppress
    from typing import cast

    import mammon.app as app_mod
    from mammon.adapters.discord_bot.client import MammonBot
    from mammon.app import App, run
    from mammon.workflows.interactions import Interactions

    settings = make_settings(
        Stage.DEV,
        db_path=tmp_path / "data" / "m.sqlite3",
        **DISCORD_VALUES,
    )
    app = build_app(settings, use_discord=False)
    bot = _PreLoginBot(ready_after_s=ready_after_s)
    wrapped = App(
        deps=app.deps,
        interactions=Interactions(),
        bot=cast(MammonBot, bot),
        repo=app.repo,
    )
    wrapped.interactions.deps = app.deps

    catch_up_done = asyncio.Event()

    async def fake_recover(deps: Deps) -> str:
        return "OK"

    async def fake_catch_up(deps: Deps) -> str:
        catch_up_done.set()
        return "OK"

    monkeypatch.setattr(app_mod, "DISCORD_POLL_S", 0.01)
    monkeypatch.setattr(app_mod, "DISCORD_READY_WAIT_S", ready_wait_s)
    monkeypatch.setattr(app_mod, "build_app", lambda _settings: wrapped)
    monkeypatch.setattr(app_mod, "recover", fake_recover)
    monkeypatch.setattr(app_mod, "catch_up", fake_catch_up)

    task = asyncio.create_task(run(settings))
    try:
        await asyncio.wait_for(catch_up_done.wait(), timeout=2.0)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    return bot


async def test_app_run_handles_pre_login_wait_until_ready_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = await _run_app_until_catch_up(tmp_path, monkeypatch, ready_after_s=0.03)
    assert bot.ready.is_set()
    assert bot.wait_calls >= 2
    assert bot.is_closed()


async def test_app_run_respects_discord_ready_wait_s_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = await _run_app_until_catch_up(
        tmp_path, monkeypatch, ready_after_s=None, ready_wait_s=0.05
    )
    assert not bot.ready.is_set()
    assert bot.wait_calls >= 2
    assert bot.is_closed()


# --- WP-09 DEV rehearsal mode ----------------------------------------------------------------


@pytest.mark.parametrize("stage", [Stage.SHADOW, Stage.LIVE_MANUAL])
async def test_rehearse_mode_refuses_non_dev_stages(
    in_folder: Path, capsys: pytest.CaptureFixture[str], stage: Stage
) -> None:
    env_file(in_folder, stage)
    assert main(["run", "--rehearse"]) == 2
    assert "--rehearse is only allowed at stage DEV" in capsys.readouterr().err
    with pytest.raises(ValueError, match="DEV"):
        await run(make_settings(stage, db_path=in_folder / "data" / "m.sqlite3"), rehearse=True)
    world = CycleWorld(in_folder / f"w_{stage.value}", stage)
    try:
        with pytest.raises(ValueError, match="DEV"):
            schedule(world.deps, rehearse=True)
        with pytest.raises(ValueError, match="DEV"):
            await rehearse_step(world.deps, FakeBroker())
    finally:
        world.close()


async def test_rehearse_step_auto_fills_and_sweeps_full_dev_cycle(tmp_path: Path) -> None:
    world = CycleWorld(tmp_path, Stage.DEV, **DISCORD_VALUES)
    try:
        scheduler = schedule(world.deps, rehearse=True)
        assert {job.id for job in scheduler.get_jobs()} == {"daily_poll", "settlement", "tick"}

        await world.poll(now_utc=NOW)
        assert (
            await world.press(ButtonAction.APPROVE, user_id=APPROVER_ID, at_utc=NOW)
        ).startswith("Approved")
        cycle_id = world.briefs()[0].report.cycle_id

        world.clock.now = NOW + timedelta(seconds=59)
        assert await rehearse_step(world.deps, world.broker) == ""

        world.clock.now = NOW + timedelta(minutes=1)
        assert await rehearse_step(world.deps, world.broker) == "rehearse FILLED"

        world.clock.now = NOW + timedelta(minutes=1, seconds=5)
        await minute(world.deps)
        cycle = world.repo.get_cycle(cycle_id)
        assert cycle is not None and cycle.state is BotState.AWAITING_T1_FX_SWEEP

        world.clock.now = NOW + timedelta(minutes=2)
        assert await rehearse_step(world.deps, world.broker) == ""

        world.clock.now = NOW + timedelta(minutes=2, seconds=10)
        assert await rehearse_step(world.deps, world.broker) == "rehearse SWEEP CLEAN"
        assert world.repo.open_cycle() is None
        assert any("is reconciled." in n.title for n in world.notifier.notices())
    finally:
        world.close()
