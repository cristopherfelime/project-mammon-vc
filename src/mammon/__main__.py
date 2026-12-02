"""`python -m mammon <command>`: the command line (plan 6.1).

| Command | What it does |
|---|---|
| `run` | the bot: Discord, the scheduler, the workflows (one process at a time) |
| `doctor` | checks the settings, the ledger, Discord settings and OpenD (read-only) |
| `status` | the open cycle and the pause or halt, from the ledger |
| `cycle <id>` | one cycle in detail, from the ledger |
| `approve <id>` | approve a brief from the terminal when Discord cannot be reached (A3) |
| `arm` | create the LIVE_API armed file (plan 6.2); needs stage LIVE_API |
| `discord-smoke` | post a test card and check who may press its buttons |
| `report` | one line per recent session from the ledger (read-only; `--redact` for pasting) |
| `backup` | a checked copy of the ledger in `backups/` beside it, now |

`run` also writes its log to `logs/mammon.log` beside the ledger (rotated at midnight UTC,
30 files kept, folder 700, files 600), except under systemd, whose journal keeps it
(`JOURNAL_STREAM` is set there). Only `run` migrates the ledger; the other commands refuse
an older schema.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import logging.handlers
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final

from mammon.config.settings import Settings


def _minutes(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 60:
        raise argparse.ArgumentTypeError("between 1 and 60 minutes")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mammon", description="Mammon, the buy-only DCA bot")
    commands = parser.add_subparsers(dest="command", required=True)
    run_cmd = commands.add_parser("run", help="run the bot until stopped")
    run_cmd.add_argument(
        "--rehearse",
        action="store_true",
        help="DEV only: auto-fill approved legs after 1 min and sweep 1 min later",
    )
    commands.add_parser("doctor", help="check settings, ledger, Discord settings and OpenD")
    commands.add_parser("status", help="the open cycle, from the ledger")
    cycle = commands.add_parser("cycle", help="one cycle in detail")
    cycle.add_argument("cycle_id")
    approve = commands.add_parser("approve", help="approve a brief from the terminal")
    approve.add_argument("cycle_id")
    commands.add_parser("arm", help="create the LIVE_API armed file")
    smoke = commands.add_parser(
        "discord-smoke",
        help="post a test card to #log and check who may press its buttons",
    )
    smoke.add_argument("--minutes", type=_minutes, default=10, help="how long to listen (1-60)")
    report = commands.add_parser("report", help="one line per recent session, from the ledger")
    report.add_argument("--days", type=_days, default=14, help="sessions to show (1-90)")
    report.add_argument(
        "--redact", action="store_true", help="amounts as differences and percentages only"
    )
    commands.add_parser("backup", help="a checked copy of the ledger, now")
    return parser


def _days(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 90:
        raise argparse.ArgumentTypeError("between 1 and 90 days")
    return value


# A button id with its approval token. Blanked from every log line (Phase 4 L7, Phase 5
# review L1): discord.py names asyncio tasks after the id, and asyncio may print them.
TOKEN_IN_ID: Final = re.compile(
    r"(mammon:(?:approve|abort|confirm):[0-9]{8}-[0-9a-f]{4}:)[A-Za-z0-9_-]{12,64}"
)


class RedactTokens(logging.Filter):
    """Blanks approval tokens from the message and from an attached traceback."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        cleaned = TOKEN_IN_ID.sub(r"\1[token]", message)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        if record.exc_info and not record.exc_text:
            # The formatter reuses exc_text, so the traceback is written redacted.
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = TOKEN_IN_ID.sub(r"\1[token]", record.exc_text)
        return True


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    logging.getLogger("discord").setLevel(logging.INFO)  # never DEBUG: ids carry tokens
    for handler in logging.getLogger().handlers:
        handler.addFilter(RedactTokens())


LOG_FILE: Final = "mammon.log"
LOG_FILES_KEPT: Final = 30
LOG_FORMAT: Final = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class PrivateRotatingFile(logging.handlers.TimedRotatingFileHandler):
    """Rotated at midnight UTC; every file it opens is readable by the owner only."""

    def _open(self):  # type: ignore[no-untyped-def]
        previous = os.umask(0o077)  # created 600, never briefly world-readable
        try:
            stream = super()._open()
        finally:
            os.umask(previous)
        os.chmod(self.baseFilename, 0o600)
        return stream


def add_file_logging(
    folder: Path, *, environ: Mapping[str, str] = os.environ
) -> logging.Handler | None:
    """The `run` command's log file (second plan WP-01). None under systemd, whose journal
    already keeps the log, and when the file handler is already there."""
    if environ.get("JOURNAL_STREAM"):
        return None
    root = logging.getLogger()
    if any(isinstance(h, PrivateRotatingFile) for h in root.handlers):
        return None
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    handler = PrivateRotatingFile(
        folder / LOG_FILE, when="midnight", utc=True, backupCount=LOG_FILES_KEPT, encoding="utf-8"
    )
    formatter = logging.Formatter(LOG_FORMAT.replace("%(asctime)s", "%(asctime)sZ"))
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    handler.addFilter(RedactTokens())
    root.addHandler(handler)
    return handler


def main(argv: Sequence[str] | None = None, *, ask: Callable[[str], str] = input) -> int:
    args = build_parser().parse_args(argv)
    setup_logging()
    from mammon.config.settings import SettingsError, load_settings

    try:
        settings = load_settings()
    except SettingsError as error:
        print(error, file=sys.stderr)
        return 2
    command: str = args.command
    if command == "discord-smoke":
        from mammon.adapters.discord_bot.smoke import missing_settings, run_smoke

        missing = missing_settings(settings)
        if missing:
            print(f"discord-smoke needs these settings: {', '.join(missing)}", file=sys.stderr)
            return 2
        return asyncio.run(run_smoke(settings, args.minutes))
    if command == "run":
        from mammon import __version__
        from mammon.app import ledger_path, run
        from mammon.domain.contracts import Stage

        if args.rehearse and settings.stage is not Stage.DEV:
            print(
                f"--rehearse is only allowed at stage DEV; the stage is {settings.stage.value}.",
                file=sys.stderr,
            )
            return 2
        add_file_logging(ledger_path(settings).parent / "logs")
        logging.getLogger("mammon").info(
            "Mammon %s starting: stage %s, ledger %s",
            __version__,
            settings.stage.value,
            ledger_path(settings),
        )
        if args.rehearse:
            logging.getLogger("mammon").info(
                "DEV rehearsal mode active: approved legs auto-fill after 1 min "
                "and sweep 1 min after fills"
            )
        try:
            return asyncio.run(run(settings, rehearse=args.rehearse))
        except KeyboardInterrupt:  # Ctrl-C, or systemd's stop (KillSignal=SIGINT)
            logging.getLogger("mammon").info("Mammon stopped")
            return 0
    if command == "report":
        from mammon.reporting import report_command

        return report_command(settings, days=args.days, redact=args.redact)
    if command == "backup":
        return backup_command(settings)
    if command == "arm":
        return arm(settings, ask)
    if command == "doctor":
        return asyncio.run(doctor(settings))
    return asyncio.run(ledger_command(settings, command, getattr(args, "cycle_id", ""), ask))


def arm(settings: Settings, ask: Callable[[str], str]) -> int:
    """Plan 6.2: LIVE_API also needs this file, created by the owner on purpose."""
    if not settings.stage.may_place_orders:
        print(
            f"arm needs MAMMON_STAGE=LIVE_API; the stage is {settings.stage.value}.",
            file=sys.stderr,
        )
        return 2
    answer = ask("Type ARM to let Mammon place orders through OpenD after your approval: ")
    if answer.strip() != "ARM":
        print("Not armed.")
        return 1
    path = settings.live_api_armed_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    print(f"Armed: {path}. Delete that file to disarm.")
    return 0


async def doctor(settings: Settings) -> int:
    from mammon.app import build_app, discord_ready, ledger_path
    from mammon.ports.errors import RepoError

    print(f"Stage: {settings.stage.value}")
    print(f"Ledger: {ledger_path(settings)}")
    print(f"Discord settings: {'complete' if discord_ready(settings) else 'incomplete'}")
    try:
        app = build_app(settings, use_discord=False, migrate=False)
    except RepoError as error:
        print(f"Ledger: {error}", file=sys.stderr)
        return 1
    try:
        health = await app.deps.call(app.deps.broker.health)
        print(
            f"Broker: reachable={health.reachable} quote={health.quote_logged_in} "
            f"trade={health.trade_logged_in} status={health.program_status}"
        )
        return 0 if health.usable else 1
    finally:
        app.repo.close()


async def ledger_command(
    settings: Settings, command: str, cycle_id: str, ask: Callable[[str], str]
) -> int:
    from mammon.adapters.discord_bot.fake_notifier import RecordingNotifier
    from mammon.app import AlreadyRunning, App, acquire_lock, build_app, lock_path
    from mammon.ports.errors import RepoError
    from mammon.workflows.interactions import cycle_text, status_text, terminal_approve

    def open_ledger() -> App | None:
        try:
            return build_app(settings, use_discord=False, migrate=False)
        except RepoError as error:
            print(f"Ledger: {error}", file=sys.stderr)
            return None

    if command == "approve":
        try:
            handle = acquire_lock(lock_path(settings))  # never beside a running bot
        except AlreadyRunning:
            print("Mammon is running: approve in Discord, or stop the bot first.", file=sys.stderr)
            return 3
        opened = open_ledger()
        if opened is None:
            handle.close()
            return 2
        app = opened
        app.deps.record_alerts = False  # a one-off run: the bot's alerts stay unsent
        try:
            stored = app.deps.repo.get_interrogation(cycle_id)
            if stored is None:
                print("No such brief. Nothing was changed.")
                return 1
            for leg in stored.report.orders:
                print(f"  {leg.code.split('.')[1]:<6} ${leg.target_notional_usd}")
            print(f"  Total ${stored.report.total_notional_usd}")
            if ask(f"Type the cycle id again to approve it ({cycle_id}): ").strip() != cycle_id:
                print("Not approved.")
                return 1
            print(await terminal_approve(app.deps, cycle_id))
            notifier = app.deps.notifier
            if isinstance(notifier, RecordingNotifier):
                for posted in notifier.posted:
                    print(posted.text)
        finally:
            app.repo.close()
            handle.close()
        return 0
    opened = open_ledger()
    if opened is None:
        return 2
    app = opened
    try:
        if command == "status":
            print(status_text(app.deps))
        else:
            print(cycle_text(app.deps, cycle_id))
    finally:
        app.repo.close()
    return 0


def backup_command(settings: Settings) -> int:
    """A checked copy of the ledger now (WP-06). Safe beside a running bot."""
    import sqlite3
    from datetime import UTC, datetime

    from mammon.adapters.persistence import SqliteRepo
    from mammon.app import ledger_path
    from mammon.ports.errors import RepoError

    path = ledger_path(settings)
    if not path.exists():
        print(f"No ledger at {path}. Nothing was copied.", file=sys.stderr)
        return 1
    try:
        repo = SqliteRepo(path, migrate=False)
    except RepoError as error:
        print(f"Ledger: {error}", file=sys.stderr)
        return 2
    try:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        made = repo.backup_to(path.parent / "backups" / f"{path.stem}-manual-{stamp}.sqlite3")
    except (OSError, sqlite3.Error) as error:
        print(f"Backup failed: {error}", file=sys.stderr)
        return 1
    finally:
        repo.close()
    print(f"Backup: {made}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
