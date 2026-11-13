"""`python -m mammon <command>`: the command line (plan 6.1).

Phase 4 adds `discord-smoke`. The other commands of plan 6.1 (run, doctor, status, cycle,
approve, arm) come with the workflows in phase 5.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence


def _minutes(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 60:
        raise argparse.ArgumentTypeError("between 1 and 60 minutes")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mammon", description="Mammon, the buy-only DCA bot")
    commands = parser.add_subparsers(dest="command", required=True)
    smoke = commands.add_parser(
        "discord-smoke",
        help="post a test card to #log and check who may press its buttons",
    )
    smoke.add_argument("--minutes", type=_minutes, default=10, help="how long to listen (1-60)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    from mammon.config.settings import SettingsError, load_settings

    try:
        settings = load_settings()
    except SettingsError as error:
        print(error, file=sys.stderr)
        return 2
    if args.command == "discord-smoke":
        from mammon.adapters.discord_bot.smoke import missing_settings, run_smoke

        missing = missing_settings(settings)
        if missing:
            print(f"discord-smoke needs these settings: {', '.join(missing)}", file=sys.stderr)
            return 2
        return asyncio.run(run_smoke(settings, args.minutes))
    return 2  # pragma: no cover - argparse refuses unknown commands


if __name__ == "__main__":
    raise SystemExit(main())
