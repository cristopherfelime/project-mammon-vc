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
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sys
from collections.abc import Callable, Sequence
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
    commands.add_parser("run", help="run the bot until stopped")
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
    return parser


# A button id with its approval token. Blanked from every log line (Phase 4 L7, Phase 5
# review L1): discord.py names asyncio tasks after the id, and asyncio may print them.
TOKEN_IN_ID: Final = re.compile(
    r"(mammon:(?:approve|abort|confirm):[0-9]{8}-[0-9a-f]{4}:)[A-Za-z0-9_-]{12,64}"
)


class RedactTokens(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        cleaned = TOKEN_IN_ID.sub(r"\1[token]", message)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        return True


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("discord").setLevel(logging.INFO)  # never DEBUG: ids carry tokens
    for handler in logging.getLogger().handlers:
        handler.addFilter(RedactTokens())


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
        from mammon.app import run

        return asyncio.run(run(settings))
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

    print(f"Stage: {settings.stage.value}")
    print(f"Ledger: {ledger_path(settings)}")
    print(f"Discord settings: {'complete' if discord_ready(settings) else 'incomplete'}")
    app = build_app(settings, use_discord=False)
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
    from mammon.app import AlreadyRunning, acquire_lock, build_app, lock_path
    from mammon.workflows.interactions import cycle_text, status_text, terminal_approve

    if command == "approve":
        try:
            handle = acquire_lock(lock_path(settings))  # never beside a running bot
        except AlreadyRunning:
            print("Mammon is running: approve in Discord, or stop the bot first.", file=sys.stderr)
            return 3
        app = build_app(settings, use_discord=False)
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
    app = build_app(settings, use_discord=False)
    try:
        if command == "status":
            print(status_text(app.deps))
        else:
            print(cycle_text(app.deps, cycle_id))
    finally:
        app.repo.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
