"""The app wiring, the terminal approval and the command line. No network, no real `.env`."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from builders import APPROVE_BY, DISCORD_VALUES, NOW, TRADE_PASSWORD_MD5, make_settings
from cycle_world import CycleWorld

from mammon.__main__ import main
from mammon.adapters.discord_bot.fake_notifier import RecordingNotifier
from mammon.adapters.fake_broker import FakeBroker
from mammon.app import build_app, catch_up, guarded, schedule
from mammon.domain.contracts import BotState, Stage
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
