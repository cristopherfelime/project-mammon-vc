"""Second plan WP-01, WP-04, WP-05, WP-06 and the VM notice's memory lines.

The log file, the fuller status, `mammon report`, the ledger's backups and integrity
check, and `/proc` memory figures. Everything writes under `tmp_path`; nothing touches
the network, OpenD, Discord or the owner's `.env`.
"""

from __future__ import annotations

import logging
import sqlite3
import stat
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from builders import NOW, make_settings
from cycle_world import CycleWorld
from pydantic import ValidationError

from mammon.__main__ import PrivateRotatingFile, add_file_logging, main
from mammon.adapters.host_stats import memory_lines
from mammon.adapters.persistence import BACKUPS_KEPT, SCHEMA_VERSION, SqliteRepo
from mammon.domain.contracts import Stage
from mammon.ports.errors import RepoError
from mammon.ports.repo import FACT_PAUSED
from mammon.reporting import report_lines
from mammon.workflows.interactions import live_status_text, status_text

D = Decimal


@pytest.fixture
def world(tmp_path: Path) -> Iterator[CycleWorld]:
    built = CycleWorld(tmp_path)
    yield built
    built.close()


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# --- WP-01: the log file ------------------------------------------------------------------------


@pytest.fixture
def clean_root() -> Iterator[logging.Logger]:
    root = logging.getLogger()
    before = list(root.handlers)
    yield root
    for handler in root.handlers:
        if handler not in before:
            root.removeHandler(handler)
            handler.close()


def test_the_log_file_is_private_redacted_and_added_once(
    tmp_path: Path, clean_root: logging.Logger
) -> None:
    folder = tmp_path / "data" / "logs"
    handler = add_file_logging(folder, environ={})
    assert isinstance(handler, PrivateRotatingFile)
    assert add_file_logging(folder, environ={}) is None  # never twice
    logging.getLogger("asyncio").error(
        "Task was destroyed: %s", "mammon:approve:20261203-7c1e:tok_ABCdef123456"
    )
    handler.flush()
    written = (folder / "mammon.log").read_text(encoding="utf-8")
    assert "tok_ABCdef123456" not in written
    assert "mammon:approve:20261203-7c1e:[token]" in written
    assert mode(folder) == 0o700
    assert mode(folder / "mammon.log") == 0o600


def test_a_token_inside_a_traceback_is_blanked() -> None:
    from mammon.__main__ import RedactTokens

    try:
        raise RuntimeError("view failed: mammon:approve:20261203-7c1e:tok_ABCdef123456")
    except RuntimeError:
        import sys

        record = logging.LogRecord(
            "discord", logging.ERROR, __file__, 1, "callback failed", (), sys.exc_info()
        )
    RedactTokens().filter(record)
    text = logging.Formatter().format(record)
    assert "tok_ABCdef123456" not in text
    assert "mammon:approve:20261203-7c1e:[token]" in text


def test_no_log_file_under_systemd(tmp_path: Path, clean_root: logging.Logger) -> None:
    folder = tmp_path / "logs"
    assert add_file_logging(folder, environ={"JOURNAL_STREAM": "8:12345"}) is None
    assert not folder.exists()


# --- the re-poll setting -------------------------------------------------------------------------


@pytest.mark.parametrize("value", [0, 5, 15, 120])
def test_repoll_accepts_off_and_five_to_120(value: int, tmp_path: Path) -> None:
    assert make_settings(Stage.DEV, repoll_min=value).repoll_min == value


@pytest.mark.parametrize("value", [-1, 1, 4, 121])
def test_repoll_refuses_other_values(value: int) -> None:
    with pytest.raises(ValidationError):
        make_settings(Stage.DEV, repoll_min=value)


# --- WP-04: status -------------------------------------------------------------------------------


async def test_status_idle_shows_version_review_and_broker_read(world: CycleWorld) -> None:
    text = status_text(world.deps)
    assert "No cycle is open." in text and "Mammon 0.1.0" in text
    assert "No review attempt recorded yet." in text
    assert "Last broker read: none yet." in text
    world.broker.my_cash = D("30.00")
    await world.poll(now_utc=NOW)
    text = status_text(world.deps)
    assert "Last review: 2026-12-03 23:00 MYT, BELOW_MINIMUM (attempt 1 of session" in text
    assert "Last broker read: 2026-12-03 23:00 MYT." in text


async def test_status_awaiting_approval_names_the_deadline(world: CycleWorld) -> None:
    await world.poll(now_utc=NOW)
    text = status_text(world.deps)
    assert "is AWAITING_APPROVAL since 2026-12-03 23:00 MYT" in text
    assert "Next: approve by 2026-12-04 04:30 MYT." in text


async def test_status_paused_and_halted(world: CycleWorld) -> None:
    world.repo.set_fact(FACT_PAUSED, "true", NOW)
    world.repo.set_fact("standing_halt", "MARGIN_INTEREST_CHARGED", NOW)
    text = status_text(world.deps)
    assert "Paused." in text and "Halted: MARGIN_INTEREST_CHARGED." in text


async def test_discord_status_adds_opend_and_memory(world: CycleWorld) -> None:
    world.deps.host_info = lambda: ("Bot memory: 120 MB", "Swap used: 3 MB of 2048 MB")
    text = await live_status_text(world.deps)
    assert "OpenD: reachable, logged in: yes" in text
    assert text.endswith("Bot memory: 120 MB\nSwap used: 3 MB of 2048 MB")
    world.broker.online = False
    assert "OpenD: not reachable, logged in: no" in await live_status_text(world.deps)


# --- the memory lines ----------------------------------------------------------------------------


def fake_proc(root: Path) -> Path:
    proc = root / "proc"
    for pid, name, rss in (("100", "python3", 140_000), ("200", "OpenD", 30_000)):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "comm").write_text(name + "\n")
        (proc / pid / "status").write_text(f"Name:\t{name}\nVmRSS:\t  {rss} kB\n")
    (proc / "201").mkdir()
    (proc / "201" / "comm").write_text("OpenD\n")
    (proc / "201" / "status").write_text("VmRSS:\t  160000 kB\n")
    (proc / "meminfo").write_text(
        "MemTotal: 993280 kB\nMemAvailable: 387072 kB\nSwapTotal: 2097148 kB\n"
        "SwapFree: 1968124 kB\n"
    )
    return proc


def test_memory_lines_from_proc(tmp_path: Path) -> None:
    lines = memory_lines(fake_proc(tmp_path), pid=100)
    assert lines == (
        "Bot memory: 137 MB",
        "OpenD memory: 186 MB",
        "Machine memory available: 378 MB",
        "Swap used: 126 MB of 2048 MB",
    )


def test_memory_lines_without_proc_are_empty(tmp_path: Path) -> None:
    assert memory_lines(tmp_path / "nothing", pid=1) == ()


# --- WP-05: the report ---------------------------------------------------------------------------


async def test_report_shows_each_session_and_redacts_amounts(world: CycleWorld) -> None:
    world.broker.quote_age_s = 7
    await world.poll(now_utc=NOW)
    lines = report_lines(world.repo, date(2026, 12, 3), days=3, redact=False)
    text = "\n".join(lines)
    assert text.startswith("2026-12-03 (Thu): 1 cycle(s), final BRIEF")
    assert "oldest quote 7 s" in text
    assert "plan $" in text and "IVV $" in text
    redacted = "\n".join(report_lines(world.repo, date(2026, 12, 3), days=3, redact=True))
    assert "$-" in redacted and "IVV $" not in redacted
    assert "power minus own cash" in redacted
    assert str(world.broker.account.acc_id) not in text + redacted


def test_report_of_an_empty_ledger(world: CycleWorld) -> None:
    assert report_lines(world.repo, date(2026, 12, 3), days=5, redact=False) == [
        "No cycle in the period."
    ]


# --- WP-06: backups, integrity, migrations --------------------------------------------------------


def test_a_backup_restores_to_an_identical_ledger(world: CycleWorld, tmp_path: Path) -> None:
    world.repo.set_fact("probe", "value", NOW)
    made = world.repo.backup_daily(date(2026, 12, 3))
    assert made is not None and made.name == "mammon-20261203.sqlite3"
    assert mode(made) == 0o600 and mode(made.parent) == 0o700
    assert world.repo.backup_daily(date(2026, 12, 3)) is None  # once a day
    copy = SqliteRepo(made)
    try:
        assert copy.get_fact("probe") == "value"
        assert copy.schema_version == SCHEMA_VERSION
    finally:
        copy.close()


def test_backups_keep_the_newest_14(world: CycleWorld) -> None:
    first = date(2026, 11, 1)
    for offset in range(BACKUPS_KEPT + 3):
        world.repo.backup_daily(first + timedelta(days=offset))
    folder = world.settings.db_path.parent / "backups"
    names = sorted(p.name for p in folder.iterdir())
    assert len(names) == BACKUPS_KEPT
    assert names[0] == "mammon-20261104.sqlite3"
    assert world.repo.newest_backup() == folder / "mammon-20261117.sqlite3"
    latest = world.repo.backup_latest()
    assert world.repo.newest_backup() == latest == folder / "mammon-latest.sqlite3"
    assert len([p for p in folder.iterdir() if p.name != latest.name]) == BACKUPS_KEPT


def test_quick_check_passes_a_sound_ledger(world: CycleWorld) -> None:
    assert world.repo.quick_check() is None


def test_a_damaged_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "broken.sqlite3"
    path.write_bytes(b"this is not a database at all" * 100)
    with pytest.raises(sqlite3.DatabaseError):
        SqliteRepo(path)


def test_an_older_schema_is_refused_without_migrating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one migration so far, an older ledger is simulated by a build with one more."""
    import mammon.adapters.persistence as persistence

    path = tmp_path / "m.sqlite3"
    SqliteRepo(path).close()
    original = persistence.MIGRATIONS
    monkeypatch.setattr(
        persistence, "MIGRATIONS", (*original, "CREATE TABLE extra (x TEXT) STRICT;")
    )
    monkeypatch.setattr(persistence, "SCHEMA_VERSION", len(original) + 1)
    with pytest.raises(RepoError, match="stop the bot"):
        SqliteRepo(path, migrate=False)
    migrated = SqliteRepo(path)  # `run` migrates, after a copy
    try:
        assert migrated.schema_version == len(original) + 1
    finally:
        migrated.close()
    copies = list((tmp_path / "backups").iterdir())
    assert len(copies) == 1 and copies[0].name.startswith(f"m-v{len(original)}-")


# --- the command line ---------------------------------------------------------------------------


def write_env(folder: Path) -> None:
    lines = ["MAMMON_STAGE=DEV", f"MAMMON_DB_PATH={folder / 'data' / 'm.sqlite3'}"]
    (folder / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def in_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)  # the test's own .env, never the owner's
    write_env(tmp_path)
    return tmp_path


def test_backup_and_report_commands(in_folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status"]) == 0  # creates the DEV ledger
    capsys.readouterr()
    assert main(["backup"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Backup: ") and "m-manual-" in out
    assert main(["report", "--days", "3", "--redact"]) == 0
    assert "No cycle in the period." in capsys.readouterr().out


def test_report_refuses_a_bad_day_count(in_folder: Path) -> None:
    with pytest.raises(SystemExit):
        main(["report", "--days", "0"])


def test_the_daily_backup_runs_on_the_loop(world: CycleWorld) -> None:
    import asyncio

    from mammon.app import daily_backup

    world.clock.now = datetime(2026, 12, 3, 16, 5, tzinfo=UTC)  # 00:05 Malaysia, the 4th
    made = asyncio.run(daily_backup(world.deps, world.repo))
    assert made is not None and made.name == "mammon-20261204.sqlite3"
